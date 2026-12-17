#!/usr/bin/env python3
"""NeuralJohnson: run the service, and manage bot accounts and channels.

    python3 nj.py run                     the service itself (what systemd runs)
    python3 nj.py status                  every bot and channel at a glance
    python3 nj.py <group> --help          e.g. nj.py channel --help

The running service picks up every change made here within Conf.pollSeconds: nothing
needs a restart. Run this as the same user as the service, so the files stay theirs.
"""
import argparse
import getpass
import os
import re
import sqlite3
import sys
import time

import auth
import db


class UserError(Exception):
    pass


def out(text=""):
    print(text, flush=True)


def table(rows, headers):
    rows = [[str(c) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    out("  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip())
    for row in rows:
        out("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def ago(timestamp):
    if not timestamp:
        return "never"
    seconds = int(time.time()) - int(timestamp)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return f"{max(seconds, 0)}s ago"


def login(value):
    try:
        return db.normalizeLogin(value)
    except ValueError as e:
        raise UserError(str(e))


def store(conn, name):
    return db.ChannelStore(conn, db.requireChannel(conn, login(name))["id"])


# -------------------------------------------------
# Service and Twitch app.

def cmdRun(args):
    import bot
    bot.main()


def cmdApp(args):
    out("From https://dev.twitch.tv/console/apps (Category: Chat Bot, Client Type: Confidential).")
    clientId = input("Client ID: ")
    clientSecret = getpass.getpass("Client Secret (not shown): ")
    auth.saveApp(clientId, clientSecret)
    out(f"Saved in {os.path.join(auth.tokenDir(), 'app.json')}.")


def cmdStatus(args):
    cmdBotList(args)
    out()
    cmdChannelList(args)


# -------------------------------------------------
# Bots.

def authorize(name, force):
    """Reuses working saved tokens unless force; otherwise runs the Device Code Flow."""
    if not force and auth.hasTokens(name):
        try:
            auth.validate(name)
            out(f"{name} already has working tokens: reusing them.")
            return
        except auth.AuthError as e:
            out(f"{name}'s saved tokens don't work ({e}). Authorizing again.")
    auth.authorize(name, say=out)


def cmdBotAdd(args):
    name = login(args.login)
    conn = db.connect()
    if db.getBot(conn, name) is not None:
        raise UserError(f"Bot {name} is already added. To log it in again: nj.py bot auth {name}")
    authorize(name, force=False)
    db.addBot(conn, name)
    out(f"Added bot {name}. Give it a channel with: nj.py channel add <channel> {name}")


def cmdBotAuth(args):
    name = login(args.login)
    db.requireBot(db.connect(), name)
    authorize(name, force=True)
    out("The service will use the new tokens on its next connection attempt.")


def cmdBotCheck(args):
    conn = db.connect()
    names = [login(args.login)] if args.login else [b["login"] for b in db.listBots(conn)]
    failed = False
    for name in names:
        try:
            auth.validate(name)
            info = auth.tokenInfo(name)
            left = (info["expires_at"] - time.time()) / 3600
            out(f"{name}: token works, {left:.1f}h left (refreshes by itself), scopes: {' '.join(info['scopes'])}")
        except auth.AuthError as e:
            failed = True
            out(f"{name}: {e}")
    if failed:
        sys.exit(1)


def cmdBotList(args):
    bots = db.listBots(db.connect())
    if not bots:
        out("No bots yet. Add one with: nj.py bot add <login>")
        return
    table([(b["login"], "yes" if b["enabled"] else "no", b["channels"], b["state"], ago(b["state_at"]),
            b["state_detail"]) for b in bots],
          ["BOT", "ENABLED", "CHANNELS", "STATE", "SINCE", "DETAIL"])


def cmdBotEnable(args):
    name = login(args.login)
    db.setBotEnabled(db.connect(), name, args.enable)
    out(f"{name} {'enabled' if args.enable else 'disabled: it leaves all its channels'}.")


def cmdBotRemove(args):
    name = login(args.login)
    db.removeBot(db.connect(), name)
    if not args.keep_tokens and auth.forget(name):
        out(f"Deleted {name}'s saved tokens.")
    out(f"Removed bot {name}.")


# -------------------------------------------------
# Channels.

def parseSettings(pairs):
    settings = {}
    for pair in pairs or ():
        if "=" not in pair:
            raise UserError(f"Settings look like KEY=value, not '{pair}'.")
        key, value = db.normalizeSetting(*pair.split("=", 1))
        settings[key] = value
    return settings


def cmdChannelAdd(args):
    name, botName = login(args.channel), login(args.bot)
    settings = parseSettings(args.set)
    if args.owner:
        settings["OWNER"] = login(args.owner)
    db.addChannel(db.connect(), name, botName, settings, enabled=not args.disabled)
    out(f"Added #{name} to {botName}." + (" It is disabled: enable it with nj.py channel enable " + name
                                         if args.disabled else " The service joins it within seconds."))


def cmdChannelList(args):
    channels = db.listChannels(db.connect())
    if not channels:
        out("No channels yet. Add one with: nj.py channel add <channel> <bot>")
        return
    table([(c["name"], c["bot_login"], "yes" if c["enabled"] else "no", c["messages"]) for c in channels],
          ["CHANNEL", "BOT", "ENABLED", "MESSAGES"])


def cmdChannelShow(args):
    conn = db.connect()
    channel = db.requireChannel(conn, login(args.channel))
    s = db.ChannelStore(conn, channel["id"])
    out(f"#{channel['name']}  bot: {channel['bot_login']}  enabled: {'yes' if channel['enabled'] else 'no'}"
        f"  messages: {s.messageCount()}")
    out()
    config = s.config()
    table([(k, repr(config[k]) if config[k] == "" else config[k], spec[2]) for k, spec in db.SETTINGS.items()],
          ["SETTING", "VALUE", ""])
    out()
    out("Blacklist:     " + (", ".join(s.blacklist()) or "(none)"))
    out("Ignored users: " + (", ".join(s.ignored()) or "(none)"))
    out("Mods:          " + (", ".join(s.mods()) or "(none)"))


def cmdChannelSet(args):
    key, value = store(db.connect(), args.channel).setConfig(args.key, " ".join(args.value))
    out(f"#{login(args.channel)}: {key} = {value}")


def cmdChannelMove(args):
    name, botName = login(args.channel), login(args.bot)
    db.moveChannel(db.connect(), name, botName)
    out(f"#{name} now uses {botName}. The old bot leaves and the new one joins within seconds.")


def cmdChannelEnable(args):
    name = login(args.channel)
    db.setChannelEnabled(db.connect(), name, args.enable)
    out(f"#{name} {'enabled' if args.enable else 'disabled: the bot leaves it but keeps its data'}.")


def cmdChannelRemove(args):
    name = login(args.channel)
    conn = db.connect()
    s = store(conn, name)
    if not args.yes:
        raise UserError(f"This deletes #{name} and all its data ({s.messageCount()} chat messages, settings, "
                        f"blacklist...) for good. To keep the data, use: nj.py channel disable {name}\n"
                        f"To delete it, run again with --yes.")
    db.removeChannel(conn, name)
    out(f"Removed #{name} and its data.")


def _oldRows(old, sql, column):
    try:
        return [row[column] for row in old.execute(sql)]
    except sqlite3.OperationalError:
        return []  # Table missing in an old database.


def cmdChannelImport(args):
    """Settings, blacklist, ignored users and mods from an old one-bot-per-folder database.db."""
    if not os.path.isfile(args.database):
        raise UserError(f"No file {args.database}.")
    old = sqlite3.connect(f"file:{os.path.abspath(args.database)}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    oldConfig = {row["key"]: row["value"] for row in old.execute("SELECT key, value FROM config")}

    name = login(args.channel or oldConfig.get("CHANNEL") or "")
    botName = args.bot
    if not botName:
        # The old bot's login was in the conf.py next to its database.
        confPath = os.path.join(os.path.dirname(os.path.abspath(args.database)), "conf.py")
        try:
            with open(confPath, encoding="utf-8") as f:
                match = re.search(r'^\s*nickname\s*=\s*["\']([^"\']+)["\']', f.read(), re.MULTILINE)
        except OSError:
            match = None
        if not match:
            raise UserError(f"Couldn't find the bot's name in {confPath}. Pass it with --bot.")
        botName = match.group(1)
    botName = login(botName)

    settings = {}
    for key in db.SETTINGS:
        if oldConfig.get(key) not in (None, ""):
            try:
                key, value = db.normalizeSetting(key, oldConfig[key])
                settings[key] = value
            except ValueError as e:
                out(f"Skipping old setting: {e}")

    conn = db.connect()
    if db.getBot(conn, botName) is None:
        if not auth.hasTokens(botName):
            raise UserError(f"Bot {botName} isn't added and has no saved tokens. Add it first: nj.py bot add {botName}")
        db.addBot(conn, botName)
        out(f"Added bot {botName}, with its saved tokens.")
    db.addChannel(conn, name, botName, settings,
                  ignored=[u.lower() for u in _oldRows(old, "SELECT username FROM ignored_users", "username")],
                  mods=[u.lower() for u in _oldRows(old, "SELECT username FROM mods", "username") if u],
                  blacklist=_oldRows(old, "SELECT word FROM blacklist", "word"),
                  enabled=not args.disabled)
    old.close()
    out(f"Imported #{name} for {botName} (settings, blacklist, ignored users, mods; no chat history).")
    if args.disabled:
        out(f"It is disabled. Once the old service for it is stopped: nj.py channel enable {name}")


# -------------------------------------------------
# Per-channel lists.

def cmdListEdit(kind):
    """blacklist / ignore: add, remove and list one channel's entries."""
    methods = {
        "blacklist": ("blacklist", "addBlacklist", "removeBlacklist"),
        "ignore": ("ignored", "addIgnored", "removeIgnored"),
    }[kind]

    def run(args):
        s = store(db.connect(), args.channel)
        if args.action == "list":
            out("\n".join(getattr(s, methods[0])()) or "(none)")
            return
        if kind == "blacklist":
            values = [" ".join(args.values).strip()]  # One word or phrase.
        else:
            values = [login(v) for v in args.values]
        if not values or not values[0]:
            raise UserError(f"Give what to {args.action}.")
        method = getattr(s, methods[1] if args.action == "add" else methods[2])
        for value in values:
            changed = method(value)
            verb = "Added" if args.action == "add" else "Removed"
            out(f"{verb} {value!r}." if changed else f"{value!r} was already {'there' if args.action == 'add' else 'absent'}.")
    return run


def cmdMods(args):
    s = store(db.connect(), args.channel)
    if args.action == "clear":
        s.clearMods()
        out("Cleared. Mods are added back when they next use a command in chat.")
    else:
        out("\n".join(s.mods()) or "(none)")


def cmdAdmin(args):
    conn = db.connect()
    if args.action == "list":
        out("\n".join(db.admins(conn)) or "(none)")
        return
    if not args.username:
        raise UserError(f"Give the username to {args.action}.")
    name = login(args.username)
    if args.action == "add":
        db.addAdmin(conn, name)
        out(f"{name} can now use commands in every channel.")
    else:
        out(f"Removed {name}." if db.removeAdmin(conn, name) else f"{name} wasn't an admin.")


# -------------------------------------------------

def parser():
    p = argparse.ArgumentParser(prog="nj.py", description="Run and manage the NeuralJohnson bots.")
    groups = p.add_subparsers(dest="group", metavar="command")
    groups.required = True

    groups.add_parser("run", help="run the service (systemd does this)").set_defaults(func=cmdRun)
    groups.add_parser("status", help="list every bot and channel").set_defaults(func=cmdStatus)
    groups.add_parser("app", help="save the Twitch app's Client ID and Secret (once)").set_defaults(func=cmdApp)

    # bot
    botParser = groups.add_parser("bot", help="bot accounts")
    bots = botParser.add_subparsers(dest="action", metavar="action")
    bots.required = True
    a = bots.add_parser("add", help="add a bot account and log it in (reuses working saved tokens)")
    a.add_argument("login")
    a.set_defaults(func=cmdBotAdd)
    a = bots.add_parser("auth", help="log a bot account in again")
    a.add_argument("login")
    a.set_defaults(func=cmdBotAuth)
    a = bots.add_parser("check", help="check a bot's token, or every bot's")
    a.add_argument("login", nargs="?")
    a.set_defaults(func=cmdBotCheck)
    bots.add_parser("list", help="bots and what the service is doing with them").set_defaults(func=cmdBotList)
    for action, enable in (("enable", True), ("disable", False)):
        a = bots.add_parser(action, help=f"{action} a bot in all its channels")
        a.add_argument("login")
        a.set_defaults(func=cmdBotEnable, enable=enable)
    a = bots.add_parser("remove", help="remove a bot that has no channels, and its tokens")
    a.add_argument("login")
    a.add_argument("--keep-tokens", action="store_true", help="keep its saved tokens")
    a.set_defaults(func=cmdBotRemove)

    # channel
    channelParser = groups.add_parser("channel", help="channels")
    channels = channelParser.add_subparsers(dest="action", metavar="action")
    channels.required = True
    a = channels.add_parser("add", help="add a channel to a bot")
    a.add_argument("channel")
    a.add_argument("bot")
    a.add_argument("--owner", help="one more user who can use commands")
    a.add_argument("--set", nargs="+", metavar="KEY=VALUE", help="initial settings, e.g. GENERATE_ON=40")
    a.add_argument("--disabled", action="store_true", help="add it without joining it yet")
    a.set_defaults(func=cmdChannelAdd)
    channels.add_parser("list", help="every channel").set_defaults(func=cmdChannelList)
    a = channels.add_parser("show", help="a channel's settings and lists")
    a.add_argument("channel")
    a.set_defaults(func=cmdChannelShow)
    a = channels.add_parser("set", help="change a setting: " + ", ".join(db.SETTINGS))
    a.add_argument("channel")
    a.add_argument("key")
    a.add_argument("value", nargs="+")
    a.set_defaults(func=cmdChannelSet)
    a = channels.add_parser("move", help="give a channel to another bot (keeps its data)")
    a.add_argument("channel")
    a.add_argument("bot")
    a.set_defaults(func=cmdChannelMove)
    for action, enable in (("enable", True), ("disable", False)):
        a = channels.add_parser(action, help=f"{action} a channel (keeps its data)")
        a.add_argument("channel")
        a.set_defaults(func=cmdChannelEnable, enable=enable)
    a = channels.add_parser("remove", help="delete a channel and all its data")
    a.add_argument("channel")
    a.add_argument("--yes", action="store_true", help="really delete")
    a.set_defaults(func=cmdChannelRemove)
    a = channels.add_parser("import", help="import an old bot folder's database.db (settings and lists, no chat)")
    a.add_argument("database", help="path to the old database.db")
    a.add_argument("--bot", help="bot account (default: nickname in the conf.py next to it)")
    a.add_argument("--channel", help="channel name (default: CHANNEL in the old database)")
    a.add_argument("--disabled", action="store_true", help="import without joining yet")
    a.set_defaults(func=cmdChannelImport)

    # blacklist / ignore
    for kind, what in (("blacklist", "words that stop a message being learned"),
                       ("ignore", "users whose messages aren't learned")):
        listParser = groups.add_parser(kind, help=f"a channel's {what}")
        actions = listParser.add_subparsers(dest="action", metavar="action")
        actions.required = True
        for action in ("add", "remove", "list"):
            a = actions.add_parser(action)
            a.add_argument("channel")
            if action != "list":
                a.add_argument("values", nargs="+", metavar="word" if kind == "blacklist" else "user")
            a.set_defaults(func=cmdListEdit(kind))

    a = groups.add_parser("mods", help="mods the bot has seen use commands (they may whisper commands)")
    a.add_argument("action", choices=["list", "clear"])
    a.add_argument("channel")
    a.set_defaults(func=cmdMods)

    a = groups.add_parser("admin", help="users who can use commands in every channel")
    a.add_argument("action", choices=["add", "remove", "list"])
    a.add_argument("username", nargs="?")
    a.set_defaults(func=cmdAdmin)
    return p


def main(argv):
    args = parser().parse_args(argv)
    try:
        args.func(args)
    except (UserError, ValueError, auth.AuthError) as e:
        out(f"Error: {e}")
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
