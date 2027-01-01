"""Execute captured MLIR with stock LLVM tools and observe its I/O calls."""

import subprocess
from types import SimpleNamespace

import pytest

from deity_informant_analysis import masks
import test_cgen as cg
from test_certified import proof
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import (
    mlir,
    planner,
    portable,
    optimizer,
    regions,
    portable_cost,
    portable_units,
)
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases

pytestmark = cg.pytestmark

DRIVER = r"""
@fmt = private constant [7 x i8] c"%u %u\0A\00"
declare i32 @printf(ptr, ...)
define zeroext i8 @io_read(i16 zeroext %address) {
  ret i8 42
}
define void @io_write(i16 zeroext %address, i8 zeroext %data) {
  %a = zext i16 %address to i32
  %v = zext i8 %data to i32
  call i32 (ptr, ...) @printf(ptr @fmt, i32 %a, i32 %v)
  ret void
}
"""


def _writes(prefix, module, entries):
    lowered = mlir.invoke(
        prefix, ["mlir-opt", "--convert-to-llvm", "--reconcile-unrealized-casts"], module
    )
    llvm = mlir.invoke(prefix, ["mlir-translate", "--mlir-to-llvmir"], lowered)
    for line in llvm.splitlines():
        if "call void @io_write(" in line:
            assert "i16 zeroext" in line and "i8 zeroext" in line
    driver = "\n".join(
        [
            DRIVER,
            *(
                f"declare void @{name}({'' if name == 'init' else 'i8, i8'})"
                for name in sorted(set(entries))
            ),
            "define i32 @main() {",
            *(f"call void @{name}({'' if name == 'init' else 'i8 0, i8 0'})" for name in entries),
            "ret i32 0",
            "}",
        ]
    )
    result = subprocess.run(
        [*prefix, "bash", "-ec", 'exec lli-22 --extra-module=<(printf "%s" "$1") -', "lli", driver],
        input=llvm,
        text=True,
        stdout=subprocess.PIPE,
        check=True,
        timeout=30,
    )
    return [tuple(map(int, line.split())) for line in result.stdout.splitlines()]


def test_indirect_state_updates(prefix):
    case = next(x for x in cases() if x.name == "pointer")
    with planner.capture() as checkpoints:
        exercise(case)
    (state,) = checkpoints[0]
    expected = []
    total = 0
    for tick in range(1, case.plays + 1):
        total += tick % 8
        expected.extend((0xD400 + 7 * i, total + 2 - i) for i in range(3))
    assert _writes(prefix, state["module"], ["play"] * case.plays) == expected


def test_shared_entry_state_and_distinct_initializers(prefix):
    img, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(img, labels, ("init", "play", "poke"), 0, range(2))
    with planner.capture() as checkpoints:
        cgen.translate(
            img, entries, [cg.W.IO], loaded=loaded, prefix=prefix, states=states, prologue=name
        )
    modules = checkpoints[0]
    assert len(modules) == 2
    for initial, state in enumerate(modules):
        writes = _writes(prefix, state["module"], ["play", "poke", "play", "poke"])
        assert writes == [(0xC000, initial + delta) for delta in (0, 1, 1, 2)]


MIXED = """module {
  memref.global "private" @G : memref<1xi8>
  memref.global "private" @M : memref<65536xi8>
  func.func private @io_write(i16, i8)
  func.func private @io_read(i16) -> i8
  func.func private @codechk(i16, i8) -> i8
  func.func @play(%arg: i8, %p: i8) {
    %g = memref.get_global @G : memref<1xi8>
    %m = memref.get_global @M : memref<65536xi8>
    %zero = arith.constant 0 : index
    %v = memref.load %g[%zero] : memref<1xi8>
    %i = arith.extui %arg : i8 to i16
    %base = arith.constant 255 : i16
    %a = arith.addi %base, %i : i16
    %port = arith.constant 256 : i16
    %rom = arith.constant 257 : i16
    %index = arith.constant 255 : index
    func.call @io_write(%a, %v) : (i16, i8) -> () loc("0x1000"("0:0"))
    %x = memref.load %m[%index] : memref<65536xi8>
    func.call @io_write(%port, %x) : (i16, i8) -> ()
    %b = arith.addi %port, %i : i16
    %y = func.call @io_read(%b) : (i16) -> i8 loc("0x1001"("0:1"))
    func.call @io_write(%port, %y) : (i16, i8) -> ()
    %z = func.call @codechk(%rom, %v) : (i16, i8) -> i8
    func.call @io_write(%port, %z) : (i16, i8) -> ()
    return
  }
}"""


def test_mixed_io_and_constant_check(prefix):
    image = bytearray(65536)
    image[257] = 200
    mem = regions.Memory(image, masks.mask(at=[257], size=65536), [(256, 257)], (255, 512))
    top = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], MIXED))
    mod = optimizer.Module(top, mem)
    mod.symbols = [(0, 201)]
    mod.prefix = prefix
    mod.addr_sets = {(0x1000, True): [(255, 257)], (0x1001, False): [(256, 258)]}
    rows = [(256, 3, True), (256, 42, False), (256, 4, True)]
    state = portable.materialize(mod, [(0, image, rows)], "init")[0]
    text = state["module"]
    assert "memref<1xi8>" in text and "memref<257xi8>" not in text
    assert all(s not in text for s in ("@M", "@G", "@codechk", "cgen.", "arith.kfam"))
    assert _writes(prefix, text, ["init", "play"]) == [(256, v) for v in (3, 4, 201, 42, 1)]


@pytest.mark.parametrize(
    "runs, certified",
    [
        ([(2, 3)], None),
        ([(2, 3), (128, 129)], None),
        ([(2, 128)], [2]),
    ],
)
def test_indexed_word_wraps_before_storage_offset(prefix, monkeypatch, runs, certified):
    src = """module {
      memref.global "private" @M : memref<65536xi8>
      func.func private @io_write(i16, i8)
      func.func @word_join(%lo: i8, %hi: i8) -> i16 {
        %a = arith.extui %lo : i8 to i16
        %b = arith.extui %hi : i8 to i16
        %n = arith.constant 8 : i16
        %h = arith.shli %b, %n : i16
        %v = arith.ori %a, %h : i16
        return %v : i16
      }
      func.func @play(%arg: i8, %p: i8) {
        %m = memref.get_global @M : memref<65536xi8>
        %lo = arith.constant 254 : i8
        %hi = arith.constant 255 : i8
        %base = func.call @word_join(%lo, %hi) : (i8,i8) -> i16
        %k = arith.constant 4 : i8
        %inc = arith.addi %arg, %k : i8
        %offset = arith.extui %inc : i8 to i16
        %addr = arith.addi %base, %offset : i16
        %i = arith.index_castui %addr : i16 to index
        %v = memref.load %m[%i] : memref<65536xi8> loc("0x1000"("0:0"))
        %port = arith.constant 256 : i16
        func.call @io_write(%port, %v) : (i16, i8) -> ()
        memref.store %lo, %m[%i] : memref<65536xi8> loc("0x1001"("0:1"))
        return
      }
    }"""
    image = bytearray(65536)
    image[2] = 51
    mem = regions.Memory(image, masks.mask(size=65536), [(127, 128), (256, 257)], (0, 3))
    mod = optimizer.Module(mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], src)), mem)
    mod.prefix = prefix
    mod.addr_sets = {(0x1000, False): runs, (0x1001, True): runs}
    monkeypatch.setattr(mod, "certified", lambda _fn, _op: certified)
    text = portable.materialize(mod, [(None, image, None)], None)[0]["module"]
    assert mod.helper_parameters["word_join_"] == ("low", "high")
    assert "word_join" not in mod.helper_parameters
    assert mod.helper_parameters["read_data_0002_at"] == ("base", "position")
    assert mod.helper_parameters["store_data_0002_at"] == ("base", "position", "value")
    assert "callee = @word_join_" in text
    assert "callee = @read_data_0002_at" in text
    assert "callee = @store_data_0002_at" in text
    assert _writes(prefix, text, ["play", "play"]) == [(256, 51), (256, 254)]


def test_constant_index_from_an_edge_outside_the_run(prefix):
    src = """module {
      memref.global "private" @M : memref<65536xi8>
      func.func private @io_write(i16, i8)
      func.func @play(%arg: i8, %p: i8) {
        %zero = arith.constant 0 : i8
        %two = arith.constant 2 : i8
        %take = arith.cmpi eq, %arg, %zero : i8
        cf.cond_br %take, ^join(%two : i8), ^join(%arg : i8)
      ^join(%index: i8):
        %m = memref.get_global @M : memref<65536xi8>
        %base = arith.constant 512 : i16
        %offset = arith.extui %index : i8 to i16
        %addr = arith.addi %base, %offset : i16
        %i = arith.index_castui %addr : i16 to index
        %v = memref.load %m[%i] : memref<65536xi8> loc("0x1000"("0:0"))
        %port = arith.constant 256 : i16
        func.call @io_write(%port, %v) : (i16, i8) -> ()
        return
      }
    }"""
    image = bytearray(65536)
    image[514] = 73
    mem = regions.Memory(image, masks.mask(size=65536), [(256, 257)], (512, 515))
    mod = optimizer.Module(mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], src)), mem)
    mod.prefix = prefix
    mod.addr_sets = {(0x1000, False): [(512, 514)]}
    text = portable.materialize(mod, [(None, image, None)], None)[0]["module"]
    assert "memref<3xi8>" in text
    assert _writes(prefix, text, ["play"]) == [(256, 73)]

    mod.proof = SimpleNamespace(slots={})
    mod.path_accesses = {(0x1000, False): (512, 513)}
    fn = mod.funcs[0]
    load = next(op for op in fn.walk() if op.name == "memref.load")
    assert portable._ram_bounds(mod, fn, load, {}) == [(512, 515)]


def test_shared_code_compares_definitions_and_uses_across_initializers(prefix):
    """Changing local names preserves sharing, changing a subtraction operand breaks it."""
    src = """module {
      func.func private @io_write(i16, i8)
      func.func @play(%arg: i8, %p: i8) {
        %port = arith.constant 256 : i16
        %one = arith.constant 1 : i8
        %v = arith.subi %arg, %one : i8
        func.call @io_write(%port, %v)
          {arg_attrs = [{llvm.zeroext}, {llvm.zeroext}]} : (i16, i8) -> ()
        return
      }
    }"""
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], src)

    def compile_pair(other):
        modules = [{"module": module, "state": k} for k, module in enumerate([text, other])]
        return portable_units.compile_units(
            modules,
            ["play"],
            None,
            "t.h",
            False,
            portable_cost.Sites(SimpleNamespace(marks=None, lifted=())),
        )

    renamed = text.replace("%", "%local")
    assert _writes(prefix, renamed, ["play"]) == [(256, 255)]
    files, headers, _ = compile_pair(renamed)
    assert "play(" in files[None] and set(headers) == {0, 1}
    changed = mlir.invoke(
        prefix, ["mlir-opt", *mlir.PRINT], src.replace("subi %arg, %one", "subi %one, %arg")
    )
    assert _writes(prefix, changed, ["play"]) == [(256, 1)]
    with pytest.raises(ValueError, match="initial state changes executable code"):
        compile_pair(changed)


def test_direct_word_offset_uses_same_view_as_indexed(prefix):
    src = """module {
      memref.global "private" @M : memref<65536xi8>
      func.func private @io_write(i16, i8)
      func.func @play(%arg: i8, %p: i8) {
        %m = memref.get_global @M : memref<65536xi8>
        %lo = arith.extui %arg : i8 to i16
        %hi = arith.extui %p : i8 to i16
        %n = arith.constant 8 : i16
        %h = arith.shli %hi, %n : i16
        %v = arith.ori %lo, %h : i16
        %one = arith.constant 1 : i16
        %next = arith.addi %v, %one : i16
        %i = arith.index_castui %v : i16 to index
        %j = arith.index_castui %next : i16 to index
        %a = memref.load %m[%i] : memref<65536xi8> loc("0x1000"("0:0"))
        %b = memref.load %m[%j] : memref<65536xi8> loc("0x1001"("0:1"))
        %port = arith.constant 256 : i16
        func.call @io_write(%port, %a) : (i16, i8) -> ()
        func.call @io_write(%port, %b) : (i16, i8) -> ()
        return
      }
    }"""
    image = bytearray(65536)
    image[:2] = [37, 89]
    mem = regions.Memory(image, masks.mask(size=65536), [(256, 257)], (0, 3))
    mod = optimizer.Module(mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], src)), mem)
    mod.prefix = prefix
    mod.addr_sets = {(pc, False): [(0, 3)] for pc in (0x1000, 0x1001)}
    text = portable.materialize(mod, [(None, image, None)], None)[0]["module"]
    assert text.count("callee = @read_data_0000_at") == 2
    assert _writes(prefix, text, ["play"]) == [(256, 37), (256, 89)]


@pytest.mark.parametrize("certified", [False, True])
def test_read_instrumentation(prefix, certified):
    """Observe the storage access before the device write consumes it."""
    image, labels, loaded = cg.assemble("""
play:   LDA count
        STA $C000
        RTS
count:  .byte 7
end:
""")
    facts = proof(image, labels, ("play",)) if certified else None
    with planner.capture() as records:
        source, _, _ = cgen.translate(
            image,
            [(labels["play"], "play")],
            [cg.W.IO],
            translation=cgen.Translation(loaded=loaded, proof=facts),
            output=cgen.Output(prefix=prefix, preserve_loads=True),
        )
    ops = mlir.parse(records[0][0]["module"]).regions[0][0].ops
    (storage,) = [op for op in ops if op.name == "memref.global"]
    assert storage.prop("constant") is not None and storage.ints("initial_value") == [7]
    symbol = f"io_data_{labels['count']:04x}" if certified else "memory_"
    load = next(line for line in source.splitlines() if f" = {symbol}" in line)
    value = load.split()[1]
    assert source.index(load) < source.index(f"io_write(49152u, {value});")
