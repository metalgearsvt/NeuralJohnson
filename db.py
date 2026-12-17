"""The one database that every bot and channel shares.

Two kinds of tables:
- The registry: bot accounts, channels (each assigned to one bot), and global admins.
  Changed by nj.py, read by the service every Conf.pollSeconds.
- Channel data: chat log, settings, blacklist, ignored users, mods, generated messages.
  Every row carries its channel_id.

Channel data is read and written only through ChannelStore, which is made for one channel
and puts that channel's id into every query. Keep it that way: a query on those tables
without a channel_id would mix channels, e.g. a timeout in one channel wiping the user's
messages in every channel.

Compatible with Python 3.6 and SQLite 3.22 (Ubuntu 18.04): no UPSERT, no RETURNING.
"""
from conf import Conf
import os
import re
import sqlite3
import time

# Wait this long for another writer (the CLI, another bot thread) before giving up.
BUSY_TIMEOUT = 15

# -------------------------------------------------
# Per-channel settings.

# key: (default, kind, help)
SETTINGS = {
    "GENERATE_ON": ("25", "count", "Send a generated message after this many saved chat messages."),
    "CULL_OVER": ("1500", "count", "Most chat messages to keep. Past it, the oldest are dropped down to half."),
    "ALLOW_MENTIONS": ("true", "bool", "Keep @mentions in saved messages."),
    "UNIQUE": ("true", "bool", "Don't send the same generated message twice."),
    "SEND_MESSAGES": ("true", "bool", "Learn and talk. When false the bot only answers commands."),
    "PREFIX": ("-", "char", "The character that starts a chat command."),
    "OWNER": ("", "login", "One more user who can use commands, besides the channel's mods."),
}

DEFAULT_IGNORED = ["moobot", "streamlabs", "nightbot", "fossabot", "streamelements"]

_loginPattern = re.compile(r"^[a-z0-9_]{1,25}$")


def normalizeLogin(value):
    """A Twitch login or channel name, lower case, without # or @. Raises ValueError."""
    login = str(value).strip().lstrip("#@").lower()
    if not _loginPattern.match(login):
        raise ValueError(f"'{value}' is not a Twitch name (letters, digits and _ only).")
    return login


def normalizeSetting(key, value):
    """Returns (KEY, value as stored). Raises ValueError with a message for the user."""
    key = str(key).strip().upper()
    if key not in SETTINGS:
        raise ValueError(f"Unknown setting {key}. Settings: {', '.join(SETTINGS)}.")
    kind = SETTINGS[key][1]
    value = str(value).strip()
    if kind == "count":
        try:
            number = int(value)
        except ValueError:
            number = 0
        if number <= 0:
            raise ValueError(f"{key} must be a whole number above 0.")
        return key, str(number)
    if kind == "bool":
        if value.lower() in ("true", "yes", "on", "1"):
            return key, "true"
        if value.lower() in ("false", "no", "off", "0"):
            return key, "false"
        raise ValueError(f"{key} must be true or false.")
    if kind == "char":
        if len(value) != 1 or value.isspace():
            raise ValueError(f"{key} must be a single character.")
        return key, value
    if kind == "login":
        return key, normalizeLogin(value) if value else ""
    raise AssertionError(kind)


# -------------------------------------------------
# Schema. To change it, append a list of statements: it runs once, in order, on every
# copy of the database, the next time the service or nj.py opens it. Never edit an
# entry that has already shipped.

MIGRATIONS = [
    # 1: the shared schema.
    [
        '''CREATE TABLE bot (
            login TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL DEFAULT 'new',
            state_detail TEXT NOT NULL DEFAULT '',
            state_at INTEGER NOT NULL DEFAULT 0
        )''',
        # AUTOINCREMENT: an id is never reused, so a removed channel's id can't come back
        # as someone else's channel.
        '''CREATE TABLE channel (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            bot_login TEXT NOT NULL REFERENCES bot(login),
            enabled INTEGER NOT NULL DEFAULT 1,
            revision INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL
        )''',
        'CREATE INDEX channel_bot ON channel(bot_login)',
        '''CREATE TABLE global_admin (
            username TEXT PRIMARY KEY
        )''',
        '''CREATE TABLE channel_config (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (channel_id, key)
        )''',
        '''CREATE TABLE message (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            message_id TEXT NOT NULL,
            username TEXT NOT NULL,
            value TEXT NOT NULL,
            time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (channel_id, message_id)
        )''',
        'CREATE INDEX message_time ON message(channel_id, time)',
        'CREATE INDEX message_user ON message(channel_id, username)',
        '''CREATE TABLE generated_message (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            value TEXT NOT NULL,
            PRIMARY KEY (channel_id, value)
        )''',
        '''CREATE TABLE blacklist (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            word TEXT NOT NULL,
            PRIMARY KEY (channel_id, word)
        )''',
        '''CREATE TABLE ignored_user (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            username TEXT NOT NULL,
            PRIMARY KEY (channel_id, username)
        )''',
        '''CREATE TABLE moderator (
            channel_id INTEGER NOT NULL REFERENCES channel(id) ON DELETE CASCADE,
            username TEXT NOT NULL,
            PRIMARY KEY (channel_id, username)
        )''',
    ],
]


# -------------------------------------------------
# Connections.

def path():
    p = Conf.database
    if not os.path.isabs(p):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), p)
    return os.path.normpath(p)


def connect():
    """A new connection, with the schema brought up to date. One per thread."""
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # isolation_level=None: no hidden transactions; `transaction` below makes them explicit.
    conn = sqlite3.connect(p, timeout=BUSY_TIMEOUT, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL: building a Markov chain (a read) doesn't block other channels' inserts.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    migrate(conn)
    return conn


class transaction:
    """with transaction(conn): ... runs the block as one write transaction.
    Nested uses join the outer one."""

    def __init__(self, conn):
        self.conn = conn
        self.outer = False

    def __enter__(self):
        self.outer = not self.conn.in_transaction
        if self.outer:
            self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, excType, exc, tb):
        if self.outer:
            self.conn.execute("COMMIT" if excType is None else "ROLLBACK")
        return False


def _version(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn):
    if _version(conn) == len(MIGRATIONS):
        return
    with transaction(conn):
        version = _version(conn)  # Again: another process may have just done it.
        if version > len(MIGRATIONS):
            raise RuntimeError(f"{path()} is from a newer version of this code (schema {version}). Update the code.")
        for number in range(version, len(MIGRATIONS)):
            for statement in MIGRATIONS[number]:
                conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")


def now():
    return int(time.time())


def _column(rows, name):
    return [row[name] for row in rows]


# -------------------------------------------------
# Bots.

def getBot(conn, login):
    return conn.execute("SELECT * FROM bot WHERE login = ?", (login,)).fetchone()


def requireBot(conn, login):
    bot = getBot(conn, login)
    if bot is None:
        raise ValueError(f"No bot named {login}. Add it with: nj.py bot add {login}")
    return bot


def listBots(conn):
    return conn.execute('''
        SELECT b.*, (SELECT COUNT(*) FROM channel c WHERE c.bot_login = b.login) AS channels
        FROM bot b ORDER BY b.login''').fetchall()


def addBot(conn, login):
    try:
        conn.execute("INSERT INTO bot(login) VALUES (?)", (login,))
    except sqlite3.IntegrityError:
        raise ValueError(f"Bot {login} is already added.")


def removeBot(conn, login):
    with transaction(conn):
        requireBot(conn, login)
        names = _column(conn.execute("SELECT name FROM channel WHERE bot_login = ? ORDER BY name", (login,)), "name")
        if names:
            raise ValueError(f"{login} still has channels: {', '.join(names)}. Move or remove them first.")
        conn.execute("DELETE FROM bot WHERE login = ?", (login,))


def setBotEnabled(conn, login, enabled):
    with transaction(conn):
        requireBot(conn, login)
        conn.execute("UPDATE bot SET enabled = ? WHERE login = ?", (int(enabled), login))


def setBotState(conn, login, state, detail=""):
    """What the service is doing with this bot, for `nj.py bot list`."""
    conn.execute("UPDATE bot SET state = ?, state_detail = ?, state_at = ? WHERE login = ?",
                 (state, str(detail)[:300], now(), login))


def activeBots(conn):
    """Bots the service should be running: enabled, with at least one enabled channel."""
    return _column(conn.execute('''
        SELECT login FROM bot b WHERE b.enabled = 1
        AND EXISTS (SELECT 1 FROM channel c WHERE c.bot_login = b.login AND c.enabled = 1)'''), "login")


def botChannels(conn, login):
    """The enabled channels a bot should be in: id, name, revision."""
    return conn.execute('''SELECT id, name, revision FROM channel
        WHERE bot_login = ? AND enabled = 1 ORDER BY name''', (login,)).fetchall()


# -------------------------------------------------
# Channels.

def getChannel(conn, name):
    return conn.execute("SELECT * FROM channel WHERE name = ?", (name,)).fetchone()


def requireChannel(conn, name):
    channel = getChannel(conn, name)
    if channel is None:
        raise ValueError(f"No channel named {name}. See: nj.py channel list")
    return channel


def listChannels(conn):
    return conn.execute('''
        SELECT c.*, (SELECT COUNT(*) FROM message m WHERE m.channel_id = c.id) AS messages
        FROM channel c ORDER BY c.name''').fetchall()


def addChannel(conn, name, botLogin, settings=None, ignored=None, mods=None, blacklist=(), enabled=True):
    """Creates a channel with every setting filled in. settings: {KEY: value}, already
    normalized. ignored defaults to DEFAULT_IGNORED. The channel itself and its OWNER are
    always added as mods. Returns the new channel's id."""
    config = {key: spec[0] for key, spec in SETTINGS.items()}
    config.update(settings or {})
    ignored = DEFAULT_IGNORED if ignored is None else ignored
    mods = set(mods or ()) | {name}
    if config["OWNER"]:
        mods.add(config["OWNER"])
    with transaction(conn):
        requireBot(conn, botLogin)
        if getChannel(conn, name) is not None:
            raise ValueError(f"Channel {name} already exists.")
        cur = conn.execute("INSERT INTO channel(name, bot_login, enabled, created_at) VALUES (?,?,?,?)",
                           (name, botLogin, int(enabled), now()))
        channelId = cur.lastrowid
        conn.executemany("INSERT INTO channel_config(channel_id, key, value) VALUES (?,?,?)",
                         [(channelId, k, v) for k, v in config.items()])
        conn.executemany("INSERT OR IGNORE INTO ignored_user(channel_id, username) VALUES (?,?)",
                         [(channelId, u) for u in ignored])
        conn.executemany("INSERT OR IGNORE INTO moderator(channel_id, username) VALUES (?,?)",
                         [(channelId, u) for u in mods])
        conn.executemany("INSERT OR IGNORE INTO blacklist(channel_id, word) VALUES (?,?)",
                         [(channelId, w) for w in blacklist if w])
    return channelId


def removeChannel(conn, name):
    """Deletes the channel and all its data (through ON DELETE CASCADE)."""
    with transaction(conn):
        requireChannel(conn, name)
        conn.execute("DELETE FROM channel WHERE name = ?", (name,))


def moveChannel(conn, name, botLogin):
    with transaction(conn):
        requireChannel(conn, name)
        requireBot(conn, botLogin)
        conn.execute("UPDATE channel SET bot_login = ?, revision = revision + 1 WHERE name = ?", (botLogin, name))


def setChannelEnabled(conn, name, enabled):
    with transaction(conn):
        requireChannel(conn, name)
        conn.execute("UPDATE channel SET enabled = ?, revision = revision + 1 WHERE name = ?", (int(enabled), name))


# -------------------------------------------------
# Global admins: can use commands in every channel.

def admins(conn):
    return _column(conn.execute("SELECT username FROM global_admin ORDER BY username"), "username")


def addAdmin(conn, username):
    conn.execute("INSERT OR IGNORE INTO global_admin(username) VALUES (?)", (username,))


def removeAdmin(conn, username):
    return conn.execute("DELETE FROM global_admin WHERE username = ?", (username,)).rowcount > 0


# -------------------------------------------------
# One channel's data.

class ChannelStore:
    """Everything stored for one channel. Every query is limited to self.id.

    Changes to what the service caches (settings, blacklist, ignored users, mods) bump the
    channel's revision, which is how the service notices them."""

    def __init__(self, conn, channelId):
        self.conn = conn
        self.id = channelId

    def _changed(self):
        self.conn.execute("UPDATE channel SET revision = revision + 1 WHERE id = ?", (self.id,))

    def _list(self, sql, column):
        return _column(self.conn.execute(sql, (self.id,)), column)

    def revision(self):
        row = self.conn.execute("SELECT revision FROM channel WHERE id = ?", (self.id,)).fetchone()
        return row["revision"] if row else None

    # Settings.
    def config(self):
        config = {key: spec[0] for key, spec in SETTINGS.items()}
        for row in self.conn.execute("SELECT key, value FROM channel_config WHERE channel_id = ?", (self.id,)):
            if row["key"] in config:
                config[row["key"]] = row["value"]
        return config

    def setConfig(self, key, value):
        """Validates and saves one setting. Returns (KEY, value as stored). Raises ValueError."""
        key, value = normalizeSetting(key, value)
        with transaction(self.conn):
            self.conn.execute("INSERT OR REPLACE INTO channel_config(channel_id, key, value) VALUES (?,?,?)",
                              (self.id, key, value))
            self._changed()
        return key, value

    # Chat log.
    def addMessage(self, messageId, username, text):
        self.conn.execute("INSERT OR IGNORE INTO message(channel_id, message_id, username, value) VALUES (?,?,?,?)",
                          (self.id, messageId, username, text))

    def deleteMessage(self, messageId):
        self.conn.execute("DELETE FROM message WHERE channel_id = ? AND message_id = ?", (self.id, messageId))

    def deleteUserMessages(self, username):
        return self.conn.execute("DELETE FROM message WHERE channel_id = ? AND username = ?",
                                 (self.id, username)).rowcount

    def deleteAllMessages(self):
        return self.conn.execute("DELETE FROM message WHERE channel_id = ?", (self.id,)).rowcount

    def messages(self):
        return self._list("SELECT value FROM message WHERE channel_id = ? ORDER BY time", "value")

    def messageCount(self):
        return self.conn.execute("SELECT COUNT(*) FROM message WHERE channel_id = ?", (self.id,)).fetchone()[0]

    def deleteOldestMessages(self, count):
        self.conn.execute('''DELETE FROM message WHERE channel_id = ? AND message_id IN (
            SELECT message_id FROM message WHERE channel_id = ? ORDER BY time ASC LIMIT ?)''',
                          (self.id, self.id, count))

    # Messages the bot has sent, for UNIQUE.
    def generated(self):
        return self._list("SELECT value FROM generated_message WHERE channel_id = ?", "value")

    def addGenerated(self, text):
        self.conn.execute("INSERT OR IGNORE INTO generated_message(channel_id, value) VALUES (?,?)", (self.id, text))

    def clearGenerated(self):
        self.conn.execute("DELETE FROM generated_message WHERE channel_id = ?", (self.id,))

    # Lists of names or words. add/remove return whether anything changed.
    def _add(self, table, column, value):
        with transaction(self.conn):
            added = self.conn.execute(f"INSERT OR IGNORE INTO {table}(channel_id, {column}) VALUES (?,?)",
                                      (self.id, value)).rowcount > 0
            if added:
                self._changed()
        return added

    def _remove(self, table, column, value):
        with transaction(self.conn):
            removed = self.conn.execute(f"DELETE FROM {table} WHERE channel_id = ? AND {column} = ?",
                                        (self.id, value)).rowcount > 0
            if removed:
                self._changed()
        return removed

    def blacklist(self):
        return self._list("SELECT word FROM blacklist WHERE channel_id = ? ORDER BY word", "word")

    def addBlacklist(self, word):
        return self._add("blacklist", "word", word)

    def removeBlacklist(self, word):
        return self._remove("blacklist", "word", word)

    def ignored(self):
        return self._list("SELECT username FROM ignored_user WHERE channel_id = ? ORDER BY username", "username")

    def addIgnored(self, username):
        return self._add("ignored_user", "username", username)

    def removeIgnored(self, username):
        return self._remove("ignored_user", "username", username)

    # Mods seen using commands in chat: they may also whisper commands.
    def mods(self):
        return self._list("SELECT username FROM moderator WHERE channel_id = ? ORDER BY username", "username")

    def addMod(self, username):
        return self._add("moderator", "username", username)

    def clearMods(self):
        with transaction(self.conn):
            self.conn.execute("DELETE FROM moderator WHERE channel_id = ?", (self.id,))
            self._changed()
