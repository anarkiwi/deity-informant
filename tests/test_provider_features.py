"""Skips, repeats, computed calls and inline data of a toy provider, interpreted and compiled."""

import shutil

import deity_informant_ir as ir
from deity_informant_ir.provider import Builder, Provider, const
import pytest

from deity_informant.portable import Program, Unlifted
from deity_informant.portable_replay import compiled

O = ir.Opcode
A, X, PHASE = (ir.Value("r", i, 1, ()) for i in range(3))
P = ir.Value("r", 4, 2, ())
REGISTERS = 6
STOP = 0x80


class _Builder(Builder):
    address_bits = 16
    pointer_bytes = 2

    def flag(self, opcode, left, right):
        return self.op(opcode, left, const(right, left.width))


def _sum(b):
    """Add X to A and count X down, one step for each value of X."""
    with b.unless(b.flag(O.INT_EQUAL, X, 0)):
        b.op(O.INT_ADD, A, X, dst=A)
        b.op(O.INT_SUB, X, 1, dst=X)
    b.repeat(X)


def _choose(b):
    """A becomes 9 where X is 0 and else 5 more than A, through a temporary and a register that
    the skipped operations change, then X becomes A."""
    picked = b.temp()
    b.move(picked, const(9))
    known = b.op(O.INT_ADD, A, 0)
    with b.unless(b.flag(O.INT_EQUAL, X, 0)):
        b.move(picked, b.op(O.INT_ADD, known, 5))
        b.op(O.INT_ADD, A, 1, dst=A)
        with b.unless(b.flag(O.INT_LESS, X, 2)):
            b.ops.append(ir.Op(O.BRANCH, (), aux=STOP))
    b.move(X, A)
    b.move(A, picked)


def _call(b):
    """Call the address in page zero that X holds."""
    return ir.Op(O.CALLIND, (b.op(O.INT_ZEXT, X, dst=b.temp(2)), const(b.fall, 2)))


def _say(b):
    """Send the inline bytes up to a zero to port 1, one in each step, and go on after them."""
    while b.peek(b.inline):
        b.inline += 1
    b.inline += 1
    with b.unless(PHASE):
        b.move(P, const(b.site.pc.offset + 1, 2))
        b.move(PHASE, const(1))
    char = b.temp()
    b.bus("read", P, char)
    b.op(O.INT_ADD, P, 1, dst=P)
    with b.unless(b.flag(O.INT_EQUAL, char, 0)):
        b.bus("write", const(1, 2), char, "port", base=ir.Address("io", 1))
    b.repeat(char)
    b.move(PHASE, const(0))
    return ir.Op(O.BRANCHIND, (P,))


class Toy(Provider):
    name = "toy"
    register_bytes = REGISTERS
    fetch_bytes = 2
    address_bits = 16
    codes = {1: _sum, 2: _choose, 3: _call, 4: _say, 0: lambda b: None}

    @staticmethod
    def effects(site, data):
        b = _Builder(site, data)
        return b.finish(Toy.codes[b.fetch("opcode").offset](b))


def _both(code, registers, *, at=0x100, stop=None, limit=99):
    """The results of the interpreter and of the compiled program, which must agree."""
    image = bytearray(1 << 16)
    image[at : at + len(code)] = code
    program = Program(Toy)
    stop = at + len(code) if stop is None else stop
    state = bytes(image), bytes(registers).ljust(REGISTERS, b"\0"), at, stop
    result = program.run(*state, limit=limit, discover=True)
    if shutil.which("mlir-opt"):
        with compiled(program) as runner:
            assert runner.run(*state, limit=limit) == result
    return program, result


def test_repeat_counts_one_instruction():
    program, result = _both(b"\x01", [1, 4])
    assert result.registers[:2] == bytes([11, 0]) and result.steps == 1
    with pytest.raises(TimeoutError):
        program.run(result.memory, bytes([1, 4, 0, 0, 0, 0]), 0x100, 0x101, limit=3)
    kinds = [edge.transfer for edge in program.graph().edges]
    assert kinds == ["repeat", "branch"]
    assert _both(b"\x01", [7, 0])[1].registers[:2] == bytes([7, 0])


@pytest.mark.parametrize("x,expected,steps", [(0, (9, 3), 1), (1, (8, 4), 1), (2, (4, 2), 1)])
def test_skip_merges_temporaries_and_registers(x, expected, steps):
    _, result = _both(b"\x02", [3, x], stop=STOP if x == 2 else None)
    assert (tuple(result.registers[:2]), result.steps) == (expected, steps)


def test_computed_call_continues_discovery():
    program = Program(Toy)
    image = bytearray(1 << 16)
    image[0x100:0x103] = b"\x03\x01\x00"
    graph = program.discover(bytes(image), [0x100], stops=[0x102])
    assert sorted(program.blocks) == [0x100, 0x101]
    assert [e.transfer for e in graph.edges[:2]] == ["callind", "continuation"]
    assert graph.edges[0].reason == "dynamic" and graph.edges[1].target.pc.offset == 0x101
    _, result = _both(b"\x03", [0, 0x40], stop=0x40)
    assert result.pc == 0x40 and result.steps == 1


def test_inline_data_is_read_and_not_guarded():
    text = b"inline text longer than the first fetch\0"
    other = bytearray(1 << 16)
    other[0x100:0x105] = b"\x04hi\0\0"
    program, result = _both(b"\x04" + text, [], stop=0x101 + len(text))
    assert bytes(v for _, _, v in result.ports) == text[:-1] and result.steps == 1
    (block,) = program.blocks[0x100]
    assert block.code == b"\x04" and block.fall == 0x101 + len(text)
    assert [e.transfer for e in program.graph().edges] == ["repeat", "branchind", "continuation"]
    state = bytes(other), bytes(REGISTERS), 0x100, 0x104
    shorter = program.run(*state, limit=9)
    assert shorter.ports == (("out", 1, ord("h")), ("out", 1, ord("i")))
    if shutil.which("mlir-opt"):
        with compiled(program) as runner:
            assert runner.run(*state, limit=9) == shorter
    other[0x100] = 0
    with pytest.raises(Unlifted):
        program.run(bytes(other), bytes(REGISTERS), 0x100, 0x104, limit=9)
    with pytest.raises(ValueError, match="truncated"):
        Program(Toy).discover(b"\x04" * (1 << 16), [0])


def _fixed(ops, length=1):
    class Fixed(Provider):
        name = "fixed"
        register_bytes = 1
        fetch_bytes = 2
        address_bits = 16

        @staticmethod
        def effects(site, data):
            at = const(site.pc.offset, 2)
            fetch = ir.Access(0, 0, "fetch", "opcode", 1, at)
            return ir.Instruction(site, (ir.Span(site.pc, length),), ops, (fetch,))

    return Program(Fixed)


@pytest.mark.parametrize(
    "ops,length,error",
    [
        ((ir.Op(O.BRANCH, (), aux=0),), 2, "inline"),
        ((ir.Op(O.BRANCH, (), aux=0), ir.Op(O.BRANCH, (), aux=0)), 1, "after unconditional"),
        (
            (
                ir.Op(O.SKIP, (A,), aux=1),
                ir.Op(O.COPY, (A,), ir.Value("u", 0, 1, ())),
                ir.Op(O.RETURN, (ir.Value("u", 0, 1, ()),)),
            ),
            1,
            "temporary",
        ),
    ],
)
def test_reject_invalid_structure(ops, length, error):
    with pytest.raises(ValueError, match=error):
        _fixed(ops, length).discover(bytes(1 << 16), [0])
