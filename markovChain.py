from conf import Conf
import auth
import util
import datalayer
import socket
import time
import traceback
import sqlite3
import markovify

# Wake up from recv at least this often to check the connection's health.
RECV_TIMEOUT = 30
# If Twitch has been silent this long, send our own PING...
IDLE_BEFORE_PING = 240
# ...and if nothing at all comes back within this long after it, the connection is dead.
PONG_TIMEOUT = 60
# Wait between reconnect attempts: starts here, doubles on each failure, capped at the max.
BACKOFF_START = 2
BACKOFF_MAX = 300
# A connection that lasted this long counts as healthy, so the backoff starts over.
STABLE_AFTER = 60
# Twitch asks apps to check their token this often.
VALIDATE_EVERY = 3600


class Reconnect(Exception):
    pass


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def send(sock, text):
    sock.sendall((text + "\r\n").encode('utf-8'))


# Open the socket and authenticate with the server.
def connect(channel):
    # Fetch (and refresh if needed) before opening the socket, so a token problem
    # doesn't leave a half-open connection behind.
    token = auth.getToken(Conf.nickname)
    sock = socket.create_connection((Conf.server, Conf.port), timeout=RECV_TIMEOUT)
    sock.settimeout(RECV_TIMEOUT)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # Ask for capabilities first so every message after JOIN carries them.
    # We want to see when something is deleted.
    send(sock, "CAP REQ :twitch.tv/commands")
    # We want to see user tags.
    send(sock, "CAP REQ :twitch.tv/tags")
    send(sock, f"PASS oauth:{token}")
    send(sock, f"NICK {Conf.nickname}")
    send(sock, f"JOIN #{channel}")
    return sock


# Read from the socket until the connection fails. Always ends by raising.
def runConnection(sock, conn, confDict, ignoredUsers, channel, state):
    buffer = b""
    lastHeard = time.monotonic()
    pingSentAt = None
    lastValidated = time.monotonic()
    while True:
        if time.monotonic() - lastValidated > VALIDATE_EVERY:
            lastValidated = time.monotonic()
            try:
                auth.validate(Conf.nickname)
            except auth.AuthError as e:
                # The open connection keeps working; the next connect will try again.
                log("Token check failed:", e)
        try:
            data = sock.recv(4096)
        except socket.timeout:
            now = time.monotonic()
            if pingSentAt is not None:
                if now - pingSentAt > PONG_TIMEOUT:
                    raise Reconnect(f"No reply to PING in {PONG_TIMEOUT}s, connection is dead.")
            elif now - lastHeard > IDLE_BEFORE_PING:
                send(sock, "PING :tmi.twitch.tv")
                pingSentAt = now
            continue

        if len(data) == 0:
            raise Reconnect("Socket closed by server.")
        lastHeard = time.monotonic()
        pingSentAt = None

        # recv can stop mid-line (or mid-character), so only handle complete lines
        # and keep the unfinished rest for the next read.
        buffer += data
        lines = buffer.split(b"\r\n")
        buffer = lines.pop()
        for raw in lines:
            line = raw.decode('utf-8', errors='replace')
            if len(line) > 0:
                handleLine(line, sock, conn, confDict, ignoredUsers, channel, state)


# Handle one IRC line.
def handleLine(line, sock, conn, confDict, ignoredUsers, channel, state):
    # Keepalive code.
    if line.startswith('PING'):
        send(sock, "PONG" + line[4:])
        return
    # Twitch is about to restart this server; it wants us on a new connection.
    if util.isReconnect(line):
        raise Reconnect("Twitch asked us to reconnect.")
    if util.isLoginFailure(line):
        # Twitch closes the connection after this. Get a new token for the next try.
        log("Twitch rejected the login for", Conf.nickname + ". Refreshing the token.")
        try:
            auth.refresh(Conf.nickname)
        except auth.AuthError as e:
            log(e)
        raise Reconnect("Login rejected.")

    try:
        handleMessage(line, sock, conn, confDict, ignoredUsers, channel, state)
    except OSError:
        # Socket problems mean the connection is gone: let the caller reconnect.
        raise
    except Exception:
        log("Error handling line:", line)
        traceback.print_exc()


def handleMessage(resp, sock, conn, confDict, ignoredUsers, channel, state):
    chatMessageDict = util.getChatDict(resp)
    # If we have a chat message.
    if chatMessageDict != None:
        badgeMap = util.parseBadges(chatMessageDict["badge"])
        message = chatMessageDict["message"].strip()
        username = chatMessageDict["username"]

        if username.strip().lower() == Conf.nickname.lower():
            return

        if util.isUserIgnored(username, ignoredUsers):
            return

        if util.isAdminCommand(badgeMap, username, message, sock, conn, confDict):
            return

        if not util.getConfBool(confDict, "SEND_MESSAGES"):
            return

        if util.hasBlacklistedWord(conn, message):
            return

        if not util.listMeetsThresholdToSave(message):
            return

        if not util.getConfBool(confDict, "ALLOW_MENTIONS"):
            message = util.removeMentions(message)

        datalayer.insertChatRecord(conn, badgeMap["id"], chatMessageDict["username"], message)
        state["message_count"] += 1
        # Generate Markov.
        if state["message_count"] >= int(confDict["GENERATE_ON"]):
            # Generate message.
            markovString = util.generateMessage(conn, confDict)
            if markovString != None and util.getConfBool(confDict, "SEND_MESSAGES"):
                util.sendMessage(sock, channel, markovString)
            # Check if messages exceed threshold.
            util.cleanLogsIfNeeded(conn, confDict)
            # Reset count.
            state["message_count"] = 0
        return

    # Check if it's a whisper.
    whisperInfo = util.isWhisper(resp)
    if whisperInfo != None:
        util.handleWhisper(sock, conn, confDict, whisperInfo)
        return

    # Check for deleted messages.
    deletedMessageId = util.getDeleteAction(resp)
    if deletedMessageId != None:
        datalayer.deleteChatRecord(conn, deletedMessageId)
        return

    # Check for user being timed out.
    timedOutUser = util.getTimeoutAction(resp)
    if timedOutUser != None:
        datalayer.deleteChatRecords(conn, timedOutUser)
        return


def main():
    conn = sqlite3.connect(Conf.database)
    conn.row_factory = sqlite3.Row
    confDict = datalayer.fillConfigDict(conn)
    ignoredUsers = datalayer.getIgnoredUsers(conn)
    channel = confDict["CHANNEL"]

    state = {"message_count": 0}
    backoff = BACKOFF_START
    # Main loop: stay connected, reconnecting with a growing wait when it fails.
    while True:
        sock = None
        connectedAt = None
        try:
            sock = connect(channel)
            connectedAt = time.monotonic()
            log("Connected", Conf.nickname + ".")
            runConnection(sock, conn, confDict, ignoredUsers, channel, state)
        except Reconnect as e:
            log("Disconnected:", e)
        except auth.AuthError as e:
            # No token: keep retrying slowly, so adding one with auth.py brings the bot up.
            log("Can't log in:", e)
        except OSError as e:
            # Covers DNS failures, refused/reset connections and socket timeouts.
            log("Connection error:", repr(e))
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

        if connectedAt is not None and time.monotonic() - connectedAt > STABLE_AFTER:
            backoff = BACKOFF_START
        log(f"Reconnecting in {backoff}s.")
        time.sleep(backoff)
        backoff = min(backoff * 2, BACKOFF_MAX)


if __name__ == "__main__":
    main()
