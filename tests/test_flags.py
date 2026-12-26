"""The processor's flags in one form before LLVM (``cgen/flags.py``)."""

from types import SimpleNamespace

import pytest

from deity_informant.cgen import flags, mlir, printer


@pytest.fixture(name="prefix", scope="module")
def fixture_prefix():
    """The command prefix running ``mlir-opt``; skips without it."""
    prefix = mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


def settled(prefix, body, args="%a: i8, %b: i8"):
    """The function of ``body`` after :func:`flags.settle`, as MLIR verifies it."""
    text = "module {\n  func.func private @io_write(i16, i8)\n"
    text += f"  func.func @f({args}) {{\n    %io = arith.constant -16384 : i16\n{body}  }}\n}}\n"
    top = mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], text))
    flags.settle(func(top))
    return func(mlir.parse(mlir.run(prefix, ["mlir-opt", *mlir.PRINT], mlir.generic(top))))


def func(top):
    ops = [o for o in top.regions[0][0].ops if o.regions and o.regions[0][0].ops]
    mod = SimpleNamespace(found=printer.Found(), forget=lambda *_: None)
    return printer.Func(ops[0], mod)


def written(f):
    """The operation making each byte ``f`` writes to a device."""
    return [f.defs.get(o.args[1]) for o in f.walk() if o.name == "func.call"]


CARRY = """
    %s = arith.addi %a, %b : i8
    %c = arith.cmpi ult, %s, %a : i8
    %f = arith.extui %c : i1 to i8
    %zero = arith.constant 0 : i8
    %one = arith.constant 1 : i8
"""


@pytest.mark.parametrize("made", ["subi %one, %f : i8", "cmpi eq, %f, %zero : i8"])
def test_an_inverted_flag_is_one_xor(prefix, made):
    wide = "    %w = arith.extui %n : i1 to i8\n" if "cmpi" in made else ""
    body = f"{CARRY}    %n = arith.{made}\n{wide}"
    body += (
        f"    func.call @io_write(%io, {'%w' if wide else '%n'}) : (i16, i8) -> ()\n    return\n"
    )
    f = settled(prefix, body)
    flag = f.defs[written(f)[0].args[0]]
    while flag.name == "arith.ori" and flag.args[0] == flag.args[1]:
        flag = f.defs[flag.args[0]]
    assert flag.name == "arith.xori" and f.defs[flag.args[0]].name == "arith.cmpi"


def test_a_byte_that_is_no_flag_is_left(prefix):
    body = "    %one = arith.constant 1 : i8\n    %n = arith.subi %one, %a : i8\n"
    f = settled(prefix, body + "    func.call @io_write(%io, %n) : (i16, i8) -> ()\n    return\n")
    assert written(f)[0].name == "arith.subi"


@pytest.mark.parametrize("n", range(8))
def test_a_tested_bit_is_the_byte_shifted(prefix, n):
    """Every byte gives its bit ``n``, by a shift and a mask alone."""
    f = settled(
        prefix,
        f"""
    %k = arith.constant {(1 << n) - (n == 7) * 256} : i8
    %zero = arith.constant 0 : i8
    %m = arith.andi %a, %k : i8
    %t = arith.cmpi ne, %m, %zero : i8
    %f = arith.extui %t : i1 to i8
    func.call @io_write(%io, %f) : (i16, i8) -> ()
    return
""",
    )
    made = written(f)[0]
    assert made.name in ("arith.shrui", "arith.andi")
    for x in (0, 1 << n, 255 - (1 << n), 255):
        assert int(f.values(made.res[0], {f.blocks[0].args[0][0]: x})) & 255 == x >> n & 1


BRANCH = f"""{CARRY}
    %t = arith.cmpi eq, %f, %zero : i8
    cf.cond_br %t, ^clear(%a : i8), ^set
  ^set:
    func.call @io_write(%io, %f) : (i16, i8) -> ()
    cf.br ^clear(%b : i8)
  ^clear(%x: i8):
    func.call @io_write(%io, %x) : (i16, i8) -> ()
    return
"""


def test_a_branch_decides_on_the_flag_itself(prefix):
    """Its sides swap with what they pass, and the side the flag is set on widens it itself,
    where its value is known."""
    f = settled(prefix, BRANCH)
    entry, set_, clear = f.blocks
    term = entry.ops[-1]
    assert f.defs[term.args[0]].name == "arith.cmpi" and term.succs == [set_.name, clear.name]
    assert [idx for _, idx, _ in term.edges()] == [[], [1]]
    assert term.args[1] == entry.args[0][0] and flags.SWAPPED in term.attrs
    wide = written(f)[0]
    assert wide.name == "arith.extui" and wide.parent is set_
    assert wide.args[0] == term.args[0]
