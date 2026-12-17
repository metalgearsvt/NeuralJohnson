"""Parsing Twitch IRC lines."""

_tagEscapes = {":": ";", "s": " ", "\\": "\\", "r": "\r", "n": "\n"}


def _unescapeTag(value):
    if "\\" not in value:
        return value
    out = []
    i = 0
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value):
            out.append(_tagEscapes.get(value[i + 1], value[i + 1]))
            i += 2
        else:
            if c != "\\":
                out.append(c)
            i += 1
    return "".join(out)


class Line:
    """One IRC line: @tags :prefix COMMAND params... :trailing"""

    def __init__(self, tags, prefix, command, params):
        self.tags = tags
        self.prefix = prefix
        self.command = command
        self.params = params

    @property
    def nick(self):
        """Login of the sender, lower case ('' for server messages)."""
        return self.prefix.split("!", 1)[0].lower() if "!" in self.prefix else ""

    @property
    def channel(self):
        """Channel name without '#', for lines that have one, else None."""
        if self.params and self.params[0].startswith("#"):
            return self.params[0][1:].lower()
        return None

    @property
    def text(self):
        """The last parameter (the message text), or '' if there is only the target."""
        return self.params[-1] if len(self.params) > 1 else ""


def parse(line):
    tags = {}
    rest = line
    if rest.startswith("@"):
        tagPart, _, rest = rest[1:].partition(" ")
        for item in tagPart.split(";"):
            key, _, value = item.partition("=")
            tags[key] = _unescapeTag(value)
    prefix = ""
    if rest.startswith(":"):
        prefix, _, rest = rest[1:].partition(" ")
    middle, hasTrailing, trailing = rest.partition(" :")
    params = middle.split()
    if hasTrailing:
        params.append(trailing)
    command = params.pop(0).upper() if params else ""
    return Line(tags, prefix, command, params)


def badges(tags):
    """{'broadcaster': '1', 'subscriber': '12', ...} from the badges tag."""
    result = {}
    for badge in tags.get("badges", "").split(","):
        if badge:
            name, _, version = badge.partition("/")
            result[name] = version
    return result


def isLoginFailure(line):
    """Twitch rejected our PASS/NICK."""
    return (line.command == "NOTICE" and line.params[:1] == ["*"]
            and ("Login authentication failed" in line.text or "Improperly formatted auth" in line.text))
