"""Truth values read as the carry of a byte sum (``cgen/carries.py``), over every input."""

from types import SimpleNamespace

import numpy as np
import pytest

from deity_informant.cgen import arithmetic, carries, mlir, printer

HEAD = """module {
  func.func @f(%a: i8, %b: i8, %c: i1) {
    %zero = arith.constant 0 : i8
    %one = arith.constant 1 : i8
    %max = arith.constant 255 : i8
    %five = arith.constant 5 : i8
    %top = arith.constant 128 : i8
    %yes = arith.constant true
    %cb = arith.extui %c : i1 to i8
    %aw = arith.extui %a : i8 to i16
    %bw = arith.extui %b : i8 to i16
    %cw = arith.extui %c : i1 to i16
"""
#: The bytes and the flag, every value of each.
A, B, C = np.ogrid[:256, :256, :2]


@pytest.fixture(name="prefix", scope="module")
def fixture_prefix():
    """The command prefix running ``mlir-opt``; skips without it."""
    prefix = mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


def read(prefix, body, count=1):
    """``(function, truth values, sums)`` of the last ``count`` results ``body`` computes."""
    text = f"{HEAD}{body}\n    return\n  }}\n}}\n"
    top = mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], text))
    mod = SimpleNamespace(found=printer.Found(), forget=lambda *_: None)
    f = printer.Func(next(o for o in top.regions[0][0].ops if o.name == "func.func"), mod)
    made = [o.res[0] for o in f.walk() if o.res and f.types[o.res[0]] == "i1"][-count:]
    forms = arithmetic._Forms(f)  # pylint: disable=protected-access
    return f, made, carries.carries(f, forms, tuple((v, False) for v in made))


def over(f, v):
    """The values of ``v`` for every input of ``f``."""
    env = {name: x for (name, _), x in zip(f.blocks[0].args, (A, B, C))}
    return np.broadcast_to(np.asarray(f.values(v, env)), (256, 256, 2)).astype(int)


CARRIES = {
    "add": "%s = arith.addi %a, %b : i8\n %r = arith.cmpi ult, %s, %a : i8",
    "add, the other operand": "%s = arith.addi %a, %b : i8\n %r = arith.cmpi ugt, %b, %s : i8",
    "add a constant": "%s = arith.addi %a, %five : i8\n %r = arith.cmpi ult, %s, %a : i8",
    "add to a constant": "%s = arith.addi %a, %five : i8\n %r = arith.cmpi ult, %s, %five : i8",
    "no carry": "%s = arith.addi %a, %b : i8\n %r = arith.cmpi uge, %s, %a : i8",
    "inverted": "%s = arith.addi %a, %b : i8\n %t = arith.cmpi ult, %s, %a : i8\n"
    " %r = arith.xori %t, %yes : i1",
    "chain": "%s = arith.addi %a, %b : i8\n %p = arith.cmpi ult, %s, %a : i8\n"
    " %t = arith.addi %s, %cb : i8\n %q = arith.cmpi ult, %t, %s : i8\n"
    " %r = arith.ori %p, %q : i1",
    "no chain": "%s = arith.addi %a, %b : i8\n %p = arith.cmpi uge, %s, %a : i8\n"
    " %t = arith.addi %s, %cb : i8\n %q = arith.cmpi uge, %t, %s : i8\n"
    " %r = arith.andi %p, %q : i1",
    "compare": "%r = arith.cmpi ule, %b, %a : i8",
    "compare less": "%r = arith.cmpi ult, %a, %b : i8",
    "compare a constant": "%r = arith.cmpi uge, %a, %five : i8",
    "borrow": "%s = arith.addi %bw, %cw : i16\n %r = arith.cmpi ule, %s, %aw : i16",
    "no borrow": "%s = arith.addi %bw, %cw : i16\n %r = arith.cmpi ugt, %s, %aw : i16",
    "step up": "%s = arith.addi %a, %one : i8\n %r = arith.cmpi eq, %s, %zero : i8",
    "step up, not": "%s = arith.addi %a, %one : i8\n %r = arith.cmpi ne, %s, %zero : i8",
    "step down": "%r = arith.cmpi eq, %a, %zero : i8",
    "stepped down": "%s = arith.subi %a, %one : i8\n %r = arith.cmpi eq, %s, %max : i8",
    "sign": "%r = arith.cmpi slt, %a, %zero : i8",
    "sign bit": "%s = arith.andi %a, %top : i8\n %r = arith.cmpi ne, %s, %zero : i8",
    "no sign bit": "%s = arith.andi %a, %top : i8\n %r = arith.cmpi eq, %s, %zero : i8",
}


def exact(f, sums, want):
    """Whether bit 8 of each of ``sums``, from 0 to 511, is ``want`` for every input."""
    for s in sums:
        total = s.k + sum(n * over(f, v) for v, n in s.terms)
        total = np.broadcast_to(total, want.shape)
        assert total.min() >= 0 and total.max() <= 511, s
        assert np.array_equal(total >> 8, want), s
    return bool(sums)


@pytest.mark.parametrize("body", CARRIES.values(), ids=CARRIES)
def test_a_carry_is_bit_eight_of_each_sum_read(prefix, body):
    f, (r,), sums = read(prefix, body)
    assert exact(f, sums, over(f, r))


def test_two_steps_carry_once(prefix):
    """The carries of a byte stepped twice add up to that of the sum by two, though the
    value between is not computed."""
    body = """%s = arith.addi %a, %one : i8
    %two = arith.constant 2 : i8
    %t = arith.addi %a, %two : i8
    %p = arith.cmpi eq, %s, %zero : i8
    %q = arith.cmpi eq, %t, %zero : i8"""
    f, made, sums = read(prefix, body, 2)
    assert exact(f, sums, sum(over(f, v) for v in made))
    assert [s.k for s in sums] == [2]


UNREAD = {
    "equal bytes": "%r = arith.cmpi eq, %a, %b : i8",
    "a middle value": "%r = arith.cmpi eq, %a, %five : i8",
    "signed order": "%r = arith.cmpi slt, %a, %b : i8",
    "unrelated carries": "%p = arith.cmpi ult, %a, %b : i8\n %q = arith.cmpi eq, %b, %zero : i8\n"
    " %r = arith.ori %p, %q : i1",
}


@pytest.mark.parametrize("body", UNREAD.values(), ids=UNREAD)
def test_what_no_sum_carries_is_not_read(prefix, body):
    assert not read(prefix, body)[2]


def test_a_sums_carry_is_no_borrow(prefix):
    """A comparison that is an addition's carry is read as that alone."""
    _, _, sums = read(prefix, CARRIES["no carry"])
    assert len(sums) == 1 and all(n < 0 for _, n in sums[0].terms)
