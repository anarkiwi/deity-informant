"""Source text as the words of C-like languages and what separates them."""

from itertools import groupby

__all__ = ["rename", "words"]


def _inner(char):
    return char.isalnum() or char == "_"


def words(text):
    """The identifiers, numbers and runs of other characters whose concatenation is ``text``."""
    return ["".join(run) for _, run in groupby(text, _inner)]


def rename(text, names):
    """``text`` with each whole word that ``names`` maps replaced."""
    return "".join(names.get(word, word) for word in words(text))
