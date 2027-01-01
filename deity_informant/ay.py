"""AY/EMUL files (:mod:`retrochipformat.ay`) as the memory their Z80 music starts in."""

from dataclasses import fields

from retrochipformat import ay

__all__ = ["Song", "parse"]


class Song(ay.Song):
    """A :class:`retrochipformat.ay.Song` that can be placed in memory."""

    __slots__ = ()

    def image(self):
        """RAM as the format's player leaves it before init."""
        memory = bytearray(b"\xc9" * 0x100 + b"\xff" * 0x3F00 + bytes(0xC000))
        memory[0x38:0x3A] = b"\xfb\xc9"
        for start, data in self.blocks:
            memory[start : start + len(data)] = data
        return bytes(memory)


def parse(data):
    """Read every song of an AY/EMUL file."""
    names = [f.name for f in fields(Song)]
    return tuple(Song(*(getattr(song, n) for n in names)) for song in ay.read(data))
