"""The service: every bot account and channel in one process. Started by `nj.py run`.

- One IRC connection per bot account, each in its own thread (BotConnection), joined to
  every enabled channel assigned to that account.
- Each connection checks the database every Conf.pollSeconds for its channels: it joins
  new ones, leaves removed, moved or disabled ones, and reloads changed settings.
- The Supervisor, in the main thread, starts and stops connections as bots get or lose
  their last channel, are enabled or disabled, and restarts any that crash.

Each Channel is used only by its bot's thread, and each thread has its own database
connection, so nothing here is shared between threads except the stop flags.
"""
from conf import Conf
import auth
import commands
import db
import irc
import markov
import collections
import signal
import socket
import ssl
import sqlite3
import threading
import time
import traceback

# Wake up from recv at least this often, to check for stop requests and channel changes.
RECV_TIMEOUT = 5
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
# TLS with the system's root certificates, checking that the server really is Twitch.
# If this fails with CERTIFICATE_VERIFY_FAILED, see Troubleshooting in README.md.
TLS_CONTEXT = ssl.create_default_context()
# Twitch allows an account 20 JOINs per 10 seconds; stay under it.
JOINS_PER_SYNC = 15
# Twitch allows an account 20 chat messages per 30 seconds, across all its channels
# (more in channels where it is a mod). Past this, messages are dropped, not queued.
SEND_LIMIT = 20
SEND_WINDOW = 30


class Reconnect(Exception):
    pass


class Stopping(Exception):
    pass


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


class Channel:
    """One channel's settings and caches, owned by its bot's thread."""

    def __init__(self, conn, channelId, name):
        self.id = channelId
        self.name = name
        self.store = db.ChannelStore(conn, channelId)
        self.revision = None
        self.messageCount = 0

    def reload(self, revision):
        # Note the revision before reading, so a change made meanwhile triggers another reload.
        self.revision = revision
        self.config = self.store.config()
        self.ignored = set(self.store.ignored())
        self.blacklist = markov.compileBlacklist(self.store.blacklist())
        self.mods = set(self.store.mods())
        self.generated = set(self.store.generated())

    def refresh(self):
        self.reload(self.store.revision())

    def flag(self, key):
        return self.config[key].lower() == "true"

    def number(self, key):
        return int(self.config[key])


class CommandContext:
    def __init__(self, connection, channel):
        self.connection = connection
        self.channel = channel
        self.store = channel.store

    def reply(self, text):
        self.connection.say(self.channel, "Maintenance Message: " + text)

    def refresh(self):
        self.channel.refresh()


class BotConnection(threading.Thread):
    """One bot account's connection to Twitch chat, in its own thread."""

    def __init__(self, login):
        super().__init__(name="bot-" + login, daemon=True)
        self.login = login
        self.stopEvent = threading.Event()
        self.conn = None
        self.sock = None
        self.channels = {}  # name: Channel, every enabled channel assigned to this bot
        self.joined = set()  # names JOINed on the current connection
        self.admins = set()
        self.sentAt = collections.deque()

    def stop(self):
        self.stopEvent.set()

    def log(self, *args):
        log(f"[{self.login}]", *args)

    def setState(self, state, detail=""):
        try:
            db.setBotState(self.conn, self.login, state, detail)
        except sqlite3.Error as e:
            self.log("Couldn't save state:", e)

    def send(self, text):
        self.sock.sendall((text + "\r\n").encode("utf-8"))

    def say(self, channel, text):
        now = time.monotonic()
        while self.sentAt and now - self.sentAt[0] > SEND_WINDOW:
            self.sentAt.popleft()
        if len(self.sentAt) >= SEND_LIMIT:
            self.log(f"Too many messages: dropped one for #{channel.name}.")
            return
        self.sentAt.append(now)
        self.send(f"PRIVMSG #{channel.name} :{text}")

    # -------------------------------------------------
    # Connection lifecycle.

    def run(self):
        try:
            self.conn = db.connect()
        except Exception:
            self.log("Can't open the database:")
            traceback.print_exc()
            return
        try:
            self.loop()
        finally:
            self.setState("stopped")
            self.conn.close()

    def loop(self):
        backoff = BACKOFF_START
        while not self.stopEvent.is_set():
            connectedAt = None
            try:
                self.setState("connecting")
                self.connect()
                connectedAt = time.monotonic()
                self.log("Connected.")
                self.setState("connected")
                self.runConnection()
            except Stopping:
                break
            except Reconnect as e:
                self.log("Disconnected:", e)
                self.setState("disconnected", e)
            except auth.AuthError as e:
                # No token: keep retrying slowly, so adding one with nj.py brings the bot up.
                self.log("Can't log in:", e)
                self.setState("login failed", e)
            except OSError as e:
                # Covers DNS failures, refused/reset connections, socket timeouts and TLS errors.
                self.log("Connection error:", repr(e))
                self.setState("disconnected", repr(e))
            except Exception as e:
                self.log("Unexpected error:")
                traceback.print_exc()
                self.setState("error", repr(e))
            finally:
                self.closeSocket()

            if self.stopEvent.is_set():
                break
            if connectedAt is not None and time.monotonic() - connectedAt > STABLE_AFTER:
                backoff = BACKOFF_START
            self.log(f"Reconnecting in {backoff}s.")
            self.stopEvent.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def connect(self):
        # Fetch (and refresh if needed) before opening the socket, so a token problem
        # doesn't leave a half-open connection behind.
        token = auth.getToken(self.login)
        raw = socket.create_connection((Conf.server, Conf.port), timeout=RECV_TIMEOUT)
        try:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # Encrypted, so the token below can't be read on the way. The handshake happens
            # here; its errors (ssl.SSLError) are OSErrors, so they're retried like any other.
            sock = TLS_CONTEXT.wrap_socket(raw, server_hostname=Conf.server)
        except BaseException:
            raw.close()
            raise
        sock.settimeout(RECV_TIMEOUT)
        self.sock = sock
        # Ask for capabilities first so every message after JOIN carries them.
        # commands: see deleted messages and timeouts. tags: see badges and message ids.
        self.send("CAP REQ :twitch.tv/commands twitch.tv/tags")
        self.send(f"PASS oauth:{token}")
        self.send(f"NICK {self.login}")

    def closeSocket(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.joined.clear()

    def runConnection(self):
        """Read from the socket until the connection fails or we're stopped. Always raises."""
        buffer = b""
        lastHeard = time.monotonic()
        pingSentAt = None
        lastValidated = time.monotonic()
        lastSync = None
        while True:
            if self.stopEvent.is_set():
                raise Stopping()
            now = time.monotonic()
            if lastSync is None or now - lastSync >= Conf.pollSeconds:
                lastSync = now
                self.sync()
            if now - lastValidated > VALIDATE_EVERY:
                lastValidated = now
                try:
                    auth.validate(self.login)
                except auth.AuthError as e:
                    # The open connection keeps working; the next connect will try again.
                    self.log("Token check failed:", e)
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                now = time.monotonic()
                if pingSentAt is not None:
                    if now - pingSentAt > PONG_TIMEOUT:
                        raise Reconnect(f"No reply to PING in {PONG_TIMEOUT}s, connection is dead.")
                elif now - lastHeard > IDLE_BEFORE_PING:
                    self.send("PING :tmi.twitch.tv")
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
                line = raw.decode("utf-8", errors="replace")
                if line:
                    self.handleLine(line)

    # -------------------------------------------------
    # Channels: match what the database says this bot should be in.

    def sync(self):
        try:
            rows = db.botChannels(self.conn, self.login)
            self.admins = set(db.admins(self.conn))
        except sqlite3.Error as e:
            self.log("Couldn't read channels:", e)
            return
        assigned = {row["name"]: row for row in rows}

        # Gone: removed, disabled, moved to another bot, or removed and added again (new id).
        for name, channel in list(self.channels.items()):
            row = assigned.get(name)
            if row is None or row["id"] != channel.id:
                del self.channels[name]
                if name in self.joined:
                    self.send(f"PART #{name}")
                    self.joined.discard(name)
                    self.log(f"Left #{name}.")

        for name, row in assigned.items():
            channel = self.channels.get(name)
            if channel is not None and channel.revision == row["revision"]:
                continue
            try:
                if channel is None:
                    channel = Channel(self.conn, row["id"], name)
                channel.reload(row["revision"])
            except sqlite3.Error as e:
                self.log(f"Couldn't load #{name}'s settings:", e)
                continue
            self.channels[name] = channel

        joins = 0
        for name in self.channels:
            if name not in self.joined and joins < JOINS_PER_SYNC:
                self.send(f"JOIN #{name}")
                self.joined.add(name)
                joins += 1

    def channelFor(self, line):
        """The Channel a line is for, only if this bot is assigned to it and has joined it."""
        name = line.channel
        if name is None or name not in self.joined:
            return None
        return self.channels.get(name)

    # -------------------------------------------------
    # Incoming lines.

    def handleLine(self, raw):
        # Keepalive.
        if raw.startswith("PING"):
            self.send("PONG" + raw[4:])
            return
        line = irc.parse(raw)
        # Twitch is about to restart this server; it wants us on a new connection.
        if line.command == "RECONNECT":
            raise Reconnect("Twitch asked us to reconnect.")
        if irc.isLoginFailure(line):
            # Twitch closes the connection after this. Get a new token for the next try.
            self.log("Twitch rejected the login. Refreshing the token.")
            try:
                auth.refresh(self.login)
            except auth.AuthError as e:
                self.log(e)
            raise Reconnect("Login rejected.")

        try:
            self.handleMessage(line)
        except OSError:
            # Socket problems mean the connection is gone: let the caller reconnect.
            raise
        except Exception:
            self.log("Error handling line:", raw)
            traceback.print_exc()

    def handleMessage(self, line):
        command = line.command
        if command == "PRIVMSG":
            channel = self.channelFor(line)
            if channel is not None:
                self.onChat(channel, line)
        elif command == "WHISPER":
            self.onWhisper(line)
        elif command == "CLEARMSG":
            # A mod deleted a message.
            channel = self.channelFor(line)
            messageId = line.tags.get("target-msg-id")
            if channel is not None and messageId:
                channel.store.deleteMessage(messageId)
        elif command == "CLEARCHAT":
            # A user was timed out or banned (without a user: the whole chat was cleared).
            channel = self.channelFor(line)
            if channel is not None and line.text:
                channel.store.deleteUserMessages(line.text.strip().lower())
        elif command == "JOIN" and line.nick == self.login and line.channel in self.channels:
            self.log(f"Joined #{line.channel}.")
        elif command == "NOTICE" and line.channel is not None:
            # e.g. the channel is suspended, or the bot is banned there.
            self.log(f"#{line.channel}: {line.text}")

    def isMod(self, channel, username, tags):
        return (tags.get("mod") == "1" or "broadcaster" in irc.badges(tags)
                or username == channel.config["OWNER"] or username in self.admins)

    def onChat(self, channel, line):
        username = line.nick
        message = line.text.strip()
        if username == self.login or username in channel.ignored:
            return

        if message.startswith(channel.config["PREFIX"]) and self.isMod(channel, username, line.tags):
            if username not in channel.mods and channel.store.addMod(username):
                channel.mods.add(username)
            if self.runCommand(channel, message):
                return

        if not channel.flag("SEND_MESSAGES"):
            return
        if channel.blacklist is not None and channel.blacklist.search(message):
            return
        if not markov.worthSaving(message):
            return
        if not channel.flag("ALLOW_MENTIONS"):
            message = markov.removeMentions(message)
        messageId = line.tags.get("id")
        if not messageId:
            return

        channel.store.addMessage(messageId, username, message)
        channel.messageCount += 1
        if channel.messageCount >= channel.number("GENERATE_ON"):
            channel.messageCount = 0
            self.speak(channel)

    def speak(self, channel):
        sentence, remember = markov.generate(channel.store.messages(), channel.generated, channel.flag("UNIQUE"))
        if remember:
            channel.store.addGenerated(sentence)
            channel.generated.add(sentence)
        if sentence is not None and channel.flag("SEND_MESSAGES"):
            self.say(channel, sentence)
        # Keep the log under CULL_OVER: past it, drop the oldest down to half.
        maxSize = channel.number("CULL_OVER")
        count = channel.store.messageCount()
        if count >= maxSize:
            channel.store.deleteOldestMessages(count - maxSize // 2)
            channel.store.clearGenerated()
            channel.generated.clear()

    def onWhisper(self, line):
        """Mods may whisper a command with the channel's name as the last word."""
        username = line.nick
        words = line.text.split()
        if len(words) < 2:
            return
        channel = self.channels.get(words[-1].lstrip("#").lower())
        if channel is None or channel.name not in self.joined:
            return
        allowed = (username in channel.mods or username in self.admins
                   or username == channel.config["OWNER"] or username == channel.name)
        if allowed and words[0].startswith(channel.config["PREFIX"]):
            self.runCommand(channel, " ".join(words[:-1]))

    def runCommand(self, channel, message):
        """Returns True if the message was a command and was handled."""
        args = message.split()
        handler = commands.COMMANDS.get(args[0][len(channel.config["PREFIX"]):].lower())
        if handler is None:
            return False
        try:
            return handler(CommandContext(self, channel), args)
        except OSError:
            raise
        except Exception:
            self.log(f"Command failed in #{channel.name}:", message)
            traceback.print_exc()
            return False


class Supervisor:
    """Keeps one BotConnection running for each bot that has an enabled channel."""

    def __init__(self):
        self.stopping = threading.Event()
        self.workers = {}

    def run(self):
        conn = db.connect()
        log("NeuralJohnson started. Database:", db.path())
        try:
            while not self.stopping.is_set():
                self.check(conn)
                self.stopping.wait(Conf.pollSeconds)
        finally:
            log("Shutting down.")
            for worker in self.workers.values():
                worker.stop()
            for worker in self.workers.values():
                worker.join(timeout=RECV_TIMEOUT + 5)
            conn.close()

    def check(self, conn):
        try:
            wanted = set(db.activeBots(conn))
        except sqlite3.Error as e:
            log("Couldn't read bots:", e)
            return
        for login, worker in list(self.workers.items()):
            if not worker.is_alive():
                if not worker.stopEvent.is_set():
                    log(f"[{login}] Stopped unexpectedly.")
                del self.workers[login]
            elif login not in wanted and not worker.stopEvent.is_set():
                log(f"[{login}] No enabled channels, or bot disabled: stopping.")
                worker.stop()
        for login in sorted(wanted):
            # A worker still shutting down is replaced on a later check, once it has exited.
            if login not in self.workers:
                log(f"[{login}] Starting.")
                worker = BotConnection(login)
                self.workers[login] = worker
                worker.start()


def main():
    supervisor = Supervisor()

    def onSignal(signum, frame):
        supervisor.stopping.set()

    signal.signal(signal.SIGTERM, onSignal)
    signal.signal(signal.SIGINT, onSignal)
    supervisor.run()
