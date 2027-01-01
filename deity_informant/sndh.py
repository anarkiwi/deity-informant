"""SNDH files: Atari ST music routines with their titles, play rate and lengths."""

from dataclasses import dataclass, field

__all__ = ["Song", "parse"]

_TEXT = {b"TITL": "title", b"COMM": "composer"}
_STRINGS = (b"TITL", b"COMM", b"RIPP", b"CONV", b"YEAR", b"FLAG")
_TIMERS = (b"TA", b"TB", b"TC", b"TD", b"!V")
_COUNTS = (b"##", b"#!")
_MARKS = (b"#!SN", b"FRMS", b"TIME", b"HDNS")


@dataclass(frozen=True, slots=True)
class Song:
    """A file's tunes, numbered from 1. ``data`` is position-independent and is called at its
    start to init the tune in D0, at 4 to exit and at 8 to play, ``rate`` times a second.

    ``lengths`` counts each tune's play calls, 0 where the file leaves it open. ``flags`` are the
    hardware the file says it uses, None where it does not say.
    """

    title: str = ""
    composer: str = ""
    rate: int = 50
    default: int = 1
    lengths: tuple[int, ...] = (0,)
    flags: str | None = None
    data: bytes = field(default=b"", repr=False)


def _numbers(data, at, width, count):
    """``count`` big-endian numbers from the next even address."""
    at += at & 1
    if at + width * count > len(data):
        raise ValueError("SNDH lengths outside file")
    return tuple(
        int.from_bytes(data[i : i + width], "big") for i in range(at, at + width * count, width)
    )


def _tags(data, at):
    """``(tag, its text or number, the address past it)`` at ``at`` or the next one after it."""
    while at < len(data):
        four, two = data[at : at + 4], data[at : at + 2]
        if four in _MARKS:
            return four, None, at + 4
        if four in _STRINGS and (end := data.find(b"\0", at)) >= 0:
            return four, data[at + 4 : end].decode("latin-1").strip(), end + 1
        end = at + 2
        last = end + 2 if two in _COUNTS else len(data) if two in _TIMERS else end
        while end < last and data[end : end + 1].isdigit():
            end += 1
        if end > at + 2 and (two in _TIMERS or end == at + 4):
            return two, int(data[at + 2 : end]), end
        at += 1
    raise ValueError("the SNDH header has no end")


def parse(data):
    """Read an unpacked SNDH file."""
    data = bytes(data)
    if data[:4].upper() == b"ICE!":
        raise ValueError("the SNDH file is packed")
    if data[12:16] != b"SNDH":
        raise ValueError("not an SNDH file")
    found, count, rate, at = {}, 1, 50, 16
    while True:
        tag, value, at = _tags(data, at)
        if tag == b"HDNS":
            break
        if tag in _TEXT:
            found[_TEXT[tag]] = value
        elif tag == b"FLAG":
            found["flags"] = value.removeprefix("~")
        elif tag in _TIMERS:
            rate = value or rate
        elif tag == b"##":
            count = value or 1
        elif tag == b"#!":
            found["default"] = value or 1
        elif tag == b"#!SN":
            at += 2 * count
        elif tag == b"FRMS":
            found["lengths"] = _numbers(data, at, 4, count)
            at += 4 * count + (at & 1)
        elif tag == b"TIME":
            found["lengths"] = tuple(rate * n for n in _numbers(data, at, 2, count))
            at += 2 * count + (at & 1)
    return Song(**{"lengths": (0,) * count, **found}, rate=rate, data=data)
