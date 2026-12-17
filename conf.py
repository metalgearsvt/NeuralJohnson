class Conf:
    # Hard conf
    server = 'irc.chat.twitch.tv'
    port = 6667

    # Bot account conf: its Twitch login name, lower case.
    # Its tokens come from `python auth.py add <nickname>`, not from this file.
    nickname = ""

    # Where the Twitch app and the bot accounts' tokens are kept, shared by all bots.
    # Relative paths are from the code's folder: by default /home/ubuntu/markov/tokens.
    tokenDir = "../tokens"

    # Probs don't change this unless you change the name of the file.
    database = "database.db"