# Server setup

The code lives in `/home/ubuntu/markov/code` and runs as one systemd service,
`neuraljohnson`, for every bot and channel. If your paths or user differ, edit the top
of `installSystemd.sh`.

    sudo bash util/installSystemd.sh

Logs: `journalctl -u neuraljohnson -f`. If something's wrong, see Troubleshooting in the
[main README](../README.md#troubleshooting).

The server needs outgoing connections to `irc.chat.twitch.tv` on port 6697 (chat, over TLS)
and to `id.twitch.tv` on port 443 (tokens), plus up-to-date root certificates
(the `ca-certificates` package).

To deploy new code, update `/code` (e.g. `git pull`),
then `sudo systemctl restart neuraljohnson`. Adding or changing bots and channels with
`nj.py` never needs a restart.

Data lives next to the code: `../data/neuraljohnson.db` (everything) and `../tokens`
(the Twitch app and each bot account's tokens). Back up the database while the bot runs with:

    sqlite3 ../data/neuraljohnson.db ".backup /some/where/neuraljohnson-backup.db"

## Moving from one folder and service per bot

The old bots keep running while you do this. Their folders hold hard links to the old
code, so `git pull` in `/code` doesn't change what they run.

1. Update `/home/ubuntu/markov/code` to this version.
2. Import every old bot's settings, blacklist, ignored users and mods (not its chat
   history), disabled for now so it doesn't talk alongside the old service. The bot's name
   comes from the `conf.py` in each folder, and its tokens in `../tokens` are reused.

       cd /home/ubuntu/markov/code
       for db in ../*/database.db; do python3 nj.py channel import "$db" --disabled; done
       python3 nj.py status

3. Start the new service: `sudo bash util/installSystemd.sh`
4. One bot at a time, stop the old service (named after its folder) and enable its channel:

       sudo systemctl disable --now <folder name>
       python3 nj.py channel enable <channel>

5. Once everything works, delete the old unit files (`/lib/systemd/system/<folder name>.service`,
   then `sudo systemctl daemon-reload`) and the old folders.
