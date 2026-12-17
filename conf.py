import os


class Conf:
    # Twitch chat, over TLS (6697). Twitch's plain-text port, 6667, would send the bots'
    # tokens unencrypted, so the code doesn't support it.
    server = 'irc.chat.twitch.tv'
    port = 6697

    # Relative paths are from the code's folder. With the code in /home/ubuntu/markov/code,
    # the defaults are /home/ubuntu/markov/data/neuraljohnson.db and /home/ubuntu/markov/tokens.
    # The environment variables override them, e.g. to try things out on a copy.
    database = os.environ.get("NJ_DATABASE", "../data/neuraljohnson.db")
    # Where the Twitch app and the bot accounts' tokens are kept (see `nj.py app` and `nj.py bot add`).
    tokenDir = os.environ.get("NJ_TOKEN_DIR", "../tokens")

    # How often the running service looks for changes made with nj.py, in seconds.
    pollSeconds = 10
