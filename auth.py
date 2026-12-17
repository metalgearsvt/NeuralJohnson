"""Twitch login for the bot accounts, using OAuth Device Code Flow with a Confidential app.

One-time setup, from a shell on the server (see nj.py):
    python3 nj.py app               # save the Twitch app's Client ID and Client Secret (once, shared by all bots)
    python3 nj.py bot add <login>   # authorize one bot account (once per account)
    python3 nj.py bot check         # show whether each account's token works

After that the service calls getToken(login), which refreshes the access token by itself.
The server only makes outbound HTTPS calls: you approve the login in any browser.

Tokens are kept per bot account (not per channel) in Conf.tokenDir, one file each, so
every channel a bot is in shares them. Every call is blocking and thread-safe.
"""
from conf import Conf
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl  # Linux: lets the service and nj.py share an account's tokens safely.
except ImportError:
    fcntl = None

# chat:read/chat:edit for IRC chat, whispers:read so mods can still whisper commands.
SCOPES = "chat:read chat:edit whispers:read"
DEVICE_URL = "https://id.twitch.tv/oauth2/device"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
VALIDATE_URL = "https://id.twitch.tv/oauth2/validate"
# Refresh when the access token has less than this many seconds left.
REFRESH_MARGIN = 600
HTTP_TIMEOUT = 15


class AuthError(Exception):
    """Getting a token failed. May be temporary (Twitch down) or not."""


class NeedsAuthorization(AuthError):
    """No usable tokens for this account: someone has to authorize it again."""

    def __init__(self, login, reason):
        super().__init__(f"{reason} Run on the server: python3 nj.py bot auth {login}")
        self.login = login


# -------------------------------------------------
# Files.

def tokenDir():
    # Default: a "tokens" folder next to the bot folders (/home/ubuntu/markov/tokens).
    path = getattr(Conf, "tokenDir", "../tokens")
    if not os.path.isabs(path):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
    return os.path.normpath(path)


def _path(name):
    return os.path.join(tokenDir(), name)


def _readJson(name):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _writeJson(name, data):
    # Readable by the owner only, and swapped in whole so a crash never leaves half a file.
    os.makedirs(tokenDir(), mode=0o700, exist_ok=True)
    final = _path(name)
    tmp = final + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, final)


def _tokenFile(login):
    return f"{login.lower()}.json"


def _app():
    app = _readJson("app.json")
    if not app or not app.get("client_id") or not app.get("client_secret"):
        raise AuthError(f"No Twitch app saved in {tokenDir()}. Run on the server: python3 nj.py app")
    return app


_threadLocks = {}
_threadLocksGuard = threading.Lock()


class _AccountLock:
    """Only one thread, and one process, refreshes an account's tokens at a time."""

    def __init__(self, login):
        with _threadLocksGuard:
            self.threadLock = _threadLocks.setdefault(login.lower(), threading.Lock())
        self.login = login.lower()
        self.file = None

    def __enter__(self):
        self.threadLock.acquire()
        if fcntl is not None:
            os.makedirs(tokenDir(), mode=0o700, exist_ok=True)
            self.file = open(_path(self.login + ".lock"), "a")
            fcntl.flock(self.file, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.file is not None:
            self.file.close()  # Also releases the flock.
            self.file = None
        self.threadLock.release()


# -------------------------------------------------
# HTTP. Every request to Twitch goes through here.

def _request(url, fields=None, headers=None):
    """Returns (status, json body). Only raises for network problems, as AuthError."""
    data = urllib.parse.urlencode(fields).encode() if fields is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except (urllib.error.URLError, OSError) as e:
        raise AuthError(f"Could not reach Twitch: {e}")
    try:
        return status, json.loads(body or b"{}")
    except ValueError:
        return status, {"message": body[:200].decode("utf-8", "replace")}


def _saveTokens(login, userId, body):
    _writeJson(_tokenFile(login), {
        "login": login.lower(),
        "user_id": userId,
        "access_token": body["access_token"],
        "refresh_token": body["refresh_token"],
        "expires_at": int(time.time()) + int(body.get("expires_in", 0)),
        "scopes": body.get("scope", []),
    })


# -------------------------------------------------
# What the bot uses.

def getToken(login):
    """A working access token for this account, refreshed first if it is about to expire."""
    with _AccountLock(login):
        tokens = _readJson(_tokenFile(login))
        if tokens is None:
            raise NeedsAuthorization(login, f"No tokens saved for {login}.")
        if tokens["expires_at"] - time.time() > REFRESH_MARGIN:
            return tokens["access_token"]
        return _refreshLocked(login, tokens)


def refresh(login):
    """Get a new access token now, e.g. after Twitch rejected the current one."""
    with _AccountLock(login):
        tokens = _readJson(_tokenFile(login))
        if tokens is None:
            raise NeedsAuthorization(login, f"No tokens saved for {login}.")
        return _refreshLocked(login, tokens)


def _refreshLocked(login, tokens):
    app = _app()
    status, body = _request(TOKEN_URL, {
        "client_id": app["client_id"],
        "client_secret": app["client_secret"],
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
    })
    if status == 200:
        _saveTokens(login, tokens.get("user_id"), body)
        return body["access_token"]
    if status in (400, 401):
        # The refresh token was revoked: password change, app disconnected, new client secret...
        raise NeedsAuthorization(login, f"Twitch refused to refresh {login}'s token ({body.get('message')}).")
    raise AuthError(f"Refreshing {login}'s token failed: HTTP {status} {body.get('message')}")


def validate(login):
    """Twitch asks apps to check their tokens hourly. Returns True if the token works,
    refreshes it if Twitch says it doesn't. Raises AuthError if that fails too."""
    tokens = _readJson(_tokenFile(login))
    if tokens is None:
        raise NeedsAuthorization(login, f"No tokens saved for {login}.")
    status, body = _request(VALIDATE_URL, headers={"Authorization": "OAuth " + tokens["access_token"]})
    if status == 200:
        return True
    if status == 401:
        refresh(login)
        return False
    raise AuthError(f"Validating {login}'s token failed: HTTP {status} {body.get('message')}")


# -------------------------------------------------
# One-time setup, run by hand.

def saveApp(clientId, clientSecret):
    _writeJson("app.json", {"client_id": clientId.strip(), "client_secret": clientSecret.strip()})


def authorize(login, say=print):
    """Device Code Flow: show a code, wait for someone to approve it as `login`, save the tokens."""
    app = _app()
    status, body = _request(DEVICE_URL, {"client_id": app["client_id"], "scopes": SCOPES})
    if status != 200:
        raise AuthError(f"Twitch would not start the login: HTTP {status} {body.get('message')}")

    say("")
    say(f"  1. In any browser, log in to Twitch as {login} (not your own account).")
    say(f"  2. Open {body['verification_uri']}")
    say(f"     and check that the code shown is {body['user_code']}, then approve.")
    say(f"  This code expires in {int(body['expires_in']) // 60} minutes.")
    say("")

    interval = int(body.get("interval", 5))
    deadline = time.time() + int(body["expires_in"])
    while time.time() < deadline:
        time.sleep(interval)
        status, tokenBody = _request(TOKEN_URL, {
            "client_id": app["client_id"],
            "scopes": SCOPES,
            "device_code": body["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })
        if status == 200:
            break
        message = str(tokenBody.get("message", ""))
        if message == "authorization_pending":
            continue
        if message == "slow_down":
            interval += 5
            continue
        raise AuthError(f"Login was not approved: {message or 'HTTP ' + str(status)}")
    else:
        raise AuthError("The code expired before it was approved. Run this again.")

    # Make sure the browser was logged in as the bot, not as you.
    status, who = _request(VALIDATE_URL, headers={"Authorization": "OAuth " + tokenBody["access_token"]})
    if status != 200:
        raise AuthError(f"Twitch gave a token that does not validate: HTTP {status} {who.get('message')}")
    if who["login"].lower() != login.lower():
        raise AuthError(f"That approval was for {who['login']}, not {login}. Log in as {login} and run this again.")

    with _AccountLock(login):
        _saveTokens(login, who.get("user_id"), tokenBody)
    say(f"Saved tokens for {login} in {tokenDir()}.")


def hasTokens(login):
    return _readJson(_tokenFile(login)) is not None


def tokenInfo(login):
    """The saved token file's contents (with the tokens themselves left out), or None."""
    tokens = _readJson(_tokenFile(login))
    if tokens is None:
        return None
    return {k: v for k, v in tokens.items() if k not in ("access_token", "refresh_token")}


def forget(login):
    """Delete an account's saved tokens. Returns whether there were any."""
    with _AccountLock(login):
        try:
            os.remove(_path(_tokenFile(login)))
            return True
        except FileNotFoundError:
            return False
