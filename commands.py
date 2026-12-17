"""Commands a channel's mods can type in its chat, starting with its PREFIX (default -),
or whisper to the bot with the channel's name as the last word: -toggle somechannel

Each takes (ctx, args), args being the words typed with the command first, and returns
True if it handled the message. ctx (bot.CommandContext) has:
    ctx.channel   the channel's settings and caches (bot.Channel)
    ctx.store     the channel's data (db.ChannelStore)
    ctx.reply(text)
    ctx.refresh() reload ctx.channel after changing ctx.store
"""


def ping(ctx, args):
    ctx.reply("Yeah, I'm alive and learning.")
    return True


def _toggle(ctx, key, onText, offText):
    turnOn = not ctx.channel.flag(key)
    ctx.store.setConfig(key, "true" if turnOn else "false")
    ctx.refresh()
    ctx.reply(onText if turnOn else offText)
    return True


def toggle(ctx, args):
    return _toggle(ctx, "SEND_MESSAGES", "Messages will now be sent.", "Messages will no longer be sent.")


def unique(ctx, args):
    return _toggle(ctx, "UNIQUE", "Messages will now be unique.", "Messages will no longer be unique.")


def mentions(ctx, args):
    return _toggle(ctx, "ALLOW_MENTIONS", "I will now mention people.",
                   "I will no longer mention people. (A wipe may be necessary to stop this immediately.)")


def _number(ctx, args, key, doneText, usage):
    if len(args) > 1:
        try:
            _, value = ctx.store.setConfig(key, args[1])
        except ValueError:
            pass
        else:
            ctx.refresh()
            ctx.reply(doneText.format(value))
            return True
    ctx.reply(f"Current value: {ctx.channel.config[key]}. To set, use: {ctx.channel.config['PREFIX']}{usage}")
    return True


def logmax(ctx, args):
    return _number(ctx, args, "CULL_OVER", "Max logfile size set to: {}.", "logmax [number of messages]")


def number(ctx, args):
    return _number(ctx, args, "GENERATE_ON", "Messages will now be sent after {} chat messages.",
                   "number [number of messages]")


def wipe(ctx, args):
    if len(args) > 1:
        user = args[1].replace("@", "")
        ctx.store.deleteUserMessages(user.lower())
        ctx.reply("Deleted chat records for " + user)
    else:
        ctx.store.deleteAllMessages()
        ctx.reply("Deleted all chat records. I am dumb now.")
    return True


def blacklist(ctx, args):
    word = " ".join(args[1:]).strip()
    if not word:
        ctx.reply(f"To add a blacklisted word, use: {ctx.channel.config['PREFIX']}blacklist [word]")
        return True
    ctx.store.addBlacklist(word)
    ctx.refresh()
    ctx.reply("Added a blacklisted word.")
    return True


def unblacklist(ctx, args):
    word = " ".join(args[1:]).strip()
    if not word:
        ctx.reply(f"To remove a blacklisted word, use: {ctx.channel.config['PREFIX']}unblacklist [word]")
        return True
    ctx.store.removeBlacklist(word)
    ctx.refresh()
    ctx.reply("Removed a blacklisted word.")
    return True


def wipemods(ctx, args):
    ctx.store.clearMods()
    ctx.refresh()
    ctx.reply("Mod cache cleared.")
    return True


COMMANDS = {
    "ping": ping,
    "toggle": toggle,
    "unique": unique,
    "mentions": mentions,
    "logmax": logmax,
    "number": number,
    "wipe": wipe,
    "blacklist": blacklist,
    "unblacklist": unblacklist,
    "wipemods": wipemods,
}
