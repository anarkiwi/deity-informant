"""AY/EMUL files: Z80 music routines with their load map, stack and entry points."""

from dataclasses import dataclass, field
import struct

__all__ = ["Song", "parse"]

_SPACE = 65536
_SIGNATURE = b"ZXAYEMUL"


@dataclass(frozen=True, slots=True)
class Song:
    """One tune. ``length`` counts play calls, 0 where the file leaves it open. Without a
    ``play`` address the tune drives itself from init or its own interrupt handler."""

    name: str
    length: int
    register: int
    stack: int
    init: int
    play: int
    blocks: tuple[tuple[int, bytes], ...] = field(repr=False)

    def image(self):
        """RAM as the format's player leaves it before init."""
        memory = bytearray(b"\xc9" * 0x100 + b"\xff" * 0x3F00 + bytes(0xC000))
        memory[0x38:0x3A] = b"\xfb\xc9"
        for start, data in self.blocks:
            memory[start : start + len(data)] = data
        return bytes(memory)


class _Reader:
    def __init__(self, data):
        self.data = data

    def word(self, at):
        return struct.unpack_from(">H", self.data, at)[0]

    def follow(self, at):
        """Resolve a signed offset relative to its own position."""
        target = at + struct.unpack_from(">h", self.data, at)[0]
        if not 0 <= target < len(self.data):
            raise ValueError("AY pointer outside file")
        return target

    def text(self, at):
        start = self.follow(at)
        return self.data[start:].split(b"\0", 1)[0].decode("latin-1").strip()

    def blocks(self, at):
        while start := self.word(at):
            size, data = self.word(at + 2), self.follow(at + 4)
            yield start, self.data[data : data + min(size, _SPACE - start)]
            at += 6

    def song(self, at):
        data = self.follow(at + 2)
        points = self.follow(data + 10)
        blocks = tuple(self.blocks(self.follow(data + 12)))
        if not blocks:
            raise ValueError("AY song without code")
        return Song(
            name=self.text(at),
            length=self.word(data + 4),
            register=self.word(data + 8),
            stack=self.word(points),
            init=self.word(points + 2) or blocks[0][0],
            play=self.word(points + 4),
            blocks=blocks,
        )


def parse(data):
    """Read every song of an AY/EMUL file."""
    data = bytes(data)
    if not data.startswith(_SIGNATURE):
        raise ValueError("not an AY/EMUL file")
    reader = _Reader(data)
    try:
        table = reader.follow(18)
        return tuple(reader.song(table + 4 * i) for i in range(data[16] + 1))
    except (struct.error, IndexError) as error:
        raise ValueError("truncated AY file") from error
