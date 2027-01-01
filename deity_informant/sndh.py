"""SNDH files: Atari ST music routines with their titles, play rate and lengths."""

from dataclasses import dataclass, field
import re

__all__ = ["Song", "parse"]

_TEXT = {b"TITL": "title", b"COMM": "composer"}
_TAG = re.compile(
    rb"(?P<text>TITL|COMM|RIPP|CONV|YEAR|FLAG)(?P<value>[^\0]*)\0"
    rb"|(?P<timer>T[ABCD]|!V)(?P<rate>\d+)"
    rb"|##(?P<count>\d\d)|#!(?P<default>\d\d)|(?P<names>#!SN)"
    rb"|(?P<lengths>FRMS|TIME)|(?P<end>HDNS)"
)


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


def parse(data):
    """Read an unpacked SNDH file."""
    data = bytes(data)
    if data[:4].upper() == b"ICE!":
        raise ValueError("the SNDH file is packed")
    if data[12:16] != b"SNDH":
        raise ValueError("not an SNDH file")
    found, count, rate, at = {}, 1, 50, 16
    while tag := _TAG.search(data, at):
        at = tag.end()
        if tag["end"]:
            break
        if text := tag["text"]:
            value = tag["value"].decode("latin-1").strip()
            if key := _TEXT.get(text):
                found[key] = value
            elif text == b"FLAG":
                found["flags"] = value.removeprefix("~")
        elif tag["rate"]:
            rate = int(tag["rate"]) or rate
        elif tag["count"]:
            count = int(tag["count"]) or 1
        elif tag["default"]:
            found["default"] = int(tag["default"]) or 1
        elif tag["names"]:
            at += 2 * count
        elif tag["lengths"] == b"FRMS":
            found["lengths"] = _numbers(data, at, 4, count)
            at += 4 * count + (at & 1)
        else:
            found["lengths"] = tuple(rate * n for n in _numbers(data, at, 2, count))
            at += 2 * count + (at & 1)
    else:
        raise ValueError("the SNDH header has no end")
    return Song(**{"lengths": (0,) * count, **found}, rate=rate, data=data)
