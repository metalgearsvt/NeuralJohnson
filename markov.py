"""Turning a channel's chat log into new messages, and deciding what is worth learning."""
import re
import markovify

UNIQUE_TRIES = 20


def generate(messages, alreadySent, unique):
    """Returns (sentence or None, whether to remember it as sent).
    With unique, tries a few times for a sentence not in alreadySent."""
    if not messages:
        return None, False
    model = markovify.NewlineText("\n".join(messages), state_size=2)
    if not unique:
        return model.make_sentence(tries=1000), False
    sentence = None
    for _ in range(UNIQUE_TRIES):
        sentence = model.make_sentence(tries=1000)
        if sentence not in alreadySent:
            return sentence, sentence is not None
    # Every try was a repeat: same as before the rewrite, send the last one anyway.
    return sentence, False


def removeMentions(message):
    return re.sub(r"@\S+", "", message)


def compileBlacklist(words):
    """One case-insensitive pattern matching any word at a word start, or None if no words."""
    words = [w for w in words if w]
    if not words:
        return None
    return re.compile("|".join(r"\b" + re.escape(w) for w in words), re.IGNORECASE)


def worthSaving(message):
    """False for empty messages and spam: more than half the words are repeats."""
    words = message.split()
    if not words:
        return False
    return len(set(words)) / len(words) > 0.5
