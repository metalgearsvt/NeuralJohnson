# NeuralJohnson

A Twitch chat bot that learns from a channel's chat and talks back with Markov chains.
One process runs every bot account and every channel. Each channel has its own settings,
blacklist, ignored users and mods, and the bot only ever learns from that channel's chat.
One bot account can serve many channels.

Everything is managed with `nj.py`, and the running service picks up each change within
about 10 seconds: no restarts, folders or systemd units per bot.
Server setup and moving from the old one-folder-per-bot layout: see [util/README.md](util/README.md).
Something not working: see [Troubleshooting](#troubleshooting).

## Twitch login (once)
The bots log in with OAuth Device Code Flow: no password is stored, the server needs
no open ports, and tokens renew themselves. Chat runs over TLS (port 6697), so tokens are
never sent unencrypted.

1. Create one Twitch app at https://dev.twitch.tv/console/apps (it serves every bot):
   - OAuth Redirect URL: `http://localhost` (not used, but the form needs one)
   - Category: Chat Bot
   - Client Type: **Confidential**
2. Save its Client ID and a new Client Secret on the server:
   > python3 nj.py app

## Bots and channels

Add a bot account. In any browser logged in **as that bot account**, open the link it
prints and approve the code:
> python3 nj.py bot add <botname>

Give it a channel (repeat for as many channels as it should be in):
> python3 nj.py channel add <channel> <botname> --owner <someone>

That's it: the bot joins within seconds. Other useful commands:

| Command | What it does |
| --- | --- |
| `nj.py status` | every bot (connected or not, and why) and channel |
| `nj.py channel show <channel>` | a channel's settings, blacklist, ignored users, mods |
| `nj.py channel set <channel> GENERATE_ON 40` | change a setting |
| `nj.py channel move <channel> <otherbot>` | switch bot accounts, keeping the channel's data |
| `nj.py channel disable <channel>` / `enable` | leave a channel / come back, keeping its data |
| `nj.py channel remove <channel> --yes` | delete a channel and all its data |
| `nj.py blacklist add <channel> <word>` | also `remove`, `list` |
| `nj.py ignore add <channel> <user>` | also `remove`, `list` |
| `nj.py admin add <user>` | a user who can use commands in every channel |
| `nj.py bot check` | check every bot's token |
| `nj.py bot auth <botname>` | log a bot in again |

`python3 nj.py --help` and `python3 nj.py <command> --help` list the rest.

### Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| GENERATE_ON | 25 | Send a generated message after this many saved chat messages. |
| CULL_OVER | 1500 | Most chat messages to keep. Past it, the oldest are dropped down to half. |
| ALLOW_MENTIONS | true | Keep @mentions in saved messages. |
| UNIQUE | true | Don't send the same generated message twice. |
| SEND_MESSAGES | true | Learn and talk. When false the bot only answers commands. |
| PREFIX | - | The character that starts a chat command. |
| OWNER | | One more user who can use commands, besides the channel's mods. |

## Chat commands
The channel's broadcaster, mods, OWNER and global admins can type these in chat (with the
channel's PREFIX), or whisper them to the bot with the channel's name as the last word.

`ping`, `toggle` (SEND_MESSAGES), `unique`, `mentions`, `number [n]` (GENERATE_ON),
`logmax [n]` (CULL_OVER), `wipe [user]`, `blacklist <word>`, `unblacklist <word>`, `wipemods`.

## Troubleshooting
Start with `python3 nj.py status` (what each bot is doing, and why it isn't connected) and the
service's log, `journalctl -u neuraljohnson -f`. Failed connections are retried by themselves,
waiting up to 5 minutes between tries, so fixing the cause is enough: no restart needed.

### A bot shows `login failed`
Run `python3 nj.py bot auth <botname>`. You only need to if the bot account's password
changes, the app is disconnected from it in Twitch's Connections settings, or Twitch
revokes the token. The service keeps retrying, so the bot comes back by itself afterwards.

### `Connection error` with `CERTIFICATE_VERIFY_FAILED`
The bots check Twitch's TLS certificate against the server's root certificates. That fails if:
- **The root certificates are out of date.** Update them:
  > sudo apt update && sudo apt install --only-upgrade ca-certificates
- **The server's clock is wrong**, which makes valid certificates look expired or not yet valid.
  Check that `timedatectl` shows the right time and `System clock synchronized: yes`.

To test the connection the way the bots make it, without the service:
> python3 -c "import socket, ssl; ssl.create_default_context().wrap_socket(socket.create_connection(('irc.chat.twitch.tv', 6697), timeout=10), server_hostname='irc.chat.twitch.tv'); print('TLS OK')"

### `Connection error` with a timeout or `Connection refused`
The server can't reach Twitch on port 6697. Check its firewall, or the hosting provider's,
allows outgoing connections to port 6697 (the test above shows it too).

### `attempt to write a readonly database` or `Permission denied`
`nj.py` was run as a different user than the service (e.g. with `sudo`), and the files it
created belong to that user. Give them back, and run `nj.py` as the service's user from then on:
> sudo chown -R ubuntu: /home/ubuntu/markov/data /home/ubuntu/markov/tokens

### A bot is connected but quiet in a channel
Check `python3 nj.py channel show <channel>`: the channel must be enabled, SEND_MESSAGES true,
and it only speaks once every GENERATE_ON saved messages. The log shows Twitch's notices for
the channel, e.g. if the bot is banned there.
