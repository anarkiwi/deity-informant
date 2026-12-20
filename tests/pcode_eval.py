"""A small evaluator for pypcode translations: one 6510 instruction over many machine states.

Each byte of a space holds one value per lane (a numpy array); a lane runs the ops its own
branches take. Branches within an instruction go forward, so one pass over the ops in order
runs every lane, each op writing only the lanes standing at it. A lane leaving the instruction
by a branch, call or return stops there with its target in ``Machine.next_pc``.
"""

from collections import defaultdict

import numpy as np


def MASK(size):
    return np.uint64((1 << (8 * size)) - 1)


def signed(x, size):
    """``x`` (``size`` bytes) as a signed int64 array."""
    x = np.asarray(x, np.uint64)
    top = np.uint64(1 << (8 * size - 1))
    return (x ^ top).astype(np.int64) - np.int64(top)


_BINARY = {
    "INT_ADD": np.add,
    "INT_SUB": np.subtract,
    "INT_MULT": np.multiply,
    "INT_AND": np.bitwise_and,
    "INT_OR": np.bitwise_or,
    "INT_XOR": np.bitwise_xor,
    "BOOL_AND": np.bitwise_and,
    "BOOL_OR": np.bitwise_or,
    "BOOL_XOR": np.bitwise_xor,
    "INT_EQUAL": np.equal,
    "INT_NOTEQUAL": np.not_equal,
    "INT_LESS": np.less,
    "INT_LESSEQUAL": np.less_equal,
}


def _bin(name, x, y, insize):
    if name in _BINARY:
        result = _BINARY[name](x, y)
    elif name in ("INT_LEFT", "INT_RIGHT", "INT_SRIGHT"):
        shift = np.minimum(y, np.uint64(63))
        if name == "INT_SRIGHT":
            result = signed(x, insize) >> shift.astype(np.int64)
        else:
            result = np.where(y < 64, x << shift if name == "INT_LEFT" else x >> shift, 0)
    elif name == "INT_CARRY":
        result = x + y >= 1 << (8 * insize)
    else:
        sx, sy = signed(x, insize), signed(y, insize)
        if name == "INT_SLESS":
            result = sx < sy
        elif name == "INT_SLESSEQUAL":
            result = sx <= sy
        elif name in ("INT_SCARRY", "INT_SBORROW"):
            limit = 1 << (8 * insize - 1)
            value = sx + sy if name == "INT_SCARRY" else sx - sy
            result = (value < -limit) | (value >= limit)
        else:
            raise KeyError(name)
    return np.asarray(result, np.uint64)


class Image(dict):
    """One space's bytes, each address's lanes holding the byte of ``base`` there until written."""

    def __init__(self, base, lanes):
        super().__init__()
        self.base, self.lanes = base, lanes

    def __missing__(self, addr):
        self[addr] = np.full(self.lanes, np.uint64(self.base[addr]))
        return self[addr]


class Machine:
    """Byte-addressed spaces of ``lanes`` states; ``run`` executes the ops of one translated
    instruction on each."""

    def __init__(self, lanes):
        self.lanes = lanes
        self.next_pc = None
        self.spaces = defaultdict(lambda: defaultdict(lambda: np.zeros(lanes, np.uint64)))

    def read(self, vn):
        space, off, size = vn.space.name, vn.offset, vn.size
        if size >= 8:
            raise NotImplementedError("varnodes of 8 bytes or more")
        if space == "const":
            return np.full(self.lanes, np.uint64(off) & MASK(size))
        mem = self.spaces[space]
        out = np.zeros(self.lanes, np.uint64)
        for i in range(size):
            out |= np.asarray(mem[off + i], np.uint64) << np.uint64(8 * i)
        return out

    def write(self, vn, value, act):
        mem = self.spaces[vn.space.name]
        value = np.asarray(value, np.uint64)
        for i in range(vn.size):
            byte = value >> np.uint64(8 * i) & np.uint64(0xFF)
            mem[vn.offset + i] = np.where(act, byte, mem[vn.offset + i])

    def _space(self, sp):
        """The space a LOAD or STORE's first input names."""
        return self.spaces[sp.getSpaceFromConst().name]

    def load(self, sp, addr, size):
        """Per lane the ``size`` bytes at ``addr`` of space ``sp``."""
        mem, out = self._space(sp), np.zeros(self.lanes, np.uint64)
        for i in range(size):
            at = (addr + np.uint64(i)) & np.uint64(0xFFFF)
            for a in np.unique(at):
                hit = at == a
                out[hit] |= np.asarray(mem[int(a)], np.uint64)[hit] << np.uint64(8 * i)
        return out

    def store(self, sp, addr, value, size, act):
        """Store value in the active lanes of the addressed space."""
        mem = self._space(sp)
        for i in range(size):
            at = (addr + np.uint64(i)) & np.uint64(0xFFFF)
            byte = value >> np.uint64(8 * i) & np.uint64(0xFF)
            for a in np.unique(at[act]):
                hit = act & (at == a)
                mem[int(a)] = np.where(hit, byte, mem[int(a)])

    def leave(self, at, act, target, end):
        """Stop the lanes ``act`` at ``target``."""
        self.next_pc[act] = target[act] if np.ndim(target) else target
        at[act] = end

    def run(self, ops):
        at = np.zeros(self.lanes, np.int64)
        self.next_pc = np.full(self.lanes, -1, np.int64)
        for i, op in enumerate(ops):
            act = at == i
            if not act.any():
                continue
            name = op.opcode.name
            ins = op.inputs
            at[act] = i + 1
            if name in ("BRANCHIND", "CALLIND", "RETURN"):
                self.leave(at, act, self.read(ins[0]).astype(np.int64), len(ops))
                continue
            if name in ("BRANCH", "CBRANCH", "CALL") and ins[0].space.name != "const":
                take = act & (name != "CBRANCH" or self.read(ins[1]) != 0)
                self.leave(at, take, ins[0].offset, len(ops))
                continue
            if name in ("BRANCH", "CBRANCH"):
                to = i + int(signed(ins[0].offset, 4))
                if to <= i:
                    raise NotImplementedError("a backward branch")
                at[act & (name == "BRANCH" or self.read(ins[1]) != 0)] = to
                continue
            if name == "IMARK":
                continue
            if name == "STORE":
                self.store(ins[0], self.read(ins[1]), self.read(ins[2]), ins[2].size, act)
                continue
            out = op.output
            if name == "LOAD":
                self.write(out, self.load(ins[0], self.read(ins[1]), out.size), act)
                continue
            if name in ("COPY", "INT_ZEXT"):
                v = self.read(ins[0])
            elif name == "INT_SEXT":
                v = signed(self.read(ins[0]), ins[0].size).astype(np.uint64)
            elif name == "BOOL_NEGATE":
                v = self.read(ins[0]) ^ np.uint64(1)
            elif name == "INT_NEGATE":
                v = ~self.read(ins[0])
            elif name == "INT_2COMP":
                v = np.uint64(0) - self.read(ins[0])
            elif name == "SUBPIECE":
                v = self.read(ins[0]) >> (np.uint64(8) * self.read(ins[1]))
            else:
                v = _bin(name, self.read(ins[0]), self.read(ins[1]), ins[0].size)
            self.write(out, v & MASK(out.size), act)
        return at
