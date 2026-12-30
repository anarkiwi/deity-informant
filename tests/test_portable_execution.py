"""Execute captured MLIR with stock LLVM tools and observe its I/O calls."""

import subprocess

from cloudchaymber import masks
import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import cgen
from deity_informant.cgen import mlir, planner, portable, printer, regions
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
    with planner.capture(boundary=True) as checkpoints:
        exercise(case)
    (state,) = checkpoints[0]["boundary"]["portable"]
    expected = []
    total = 0
    for tick in range(1, case.plays + 1):
        total += tick % 8
        expected.extend((0xD400 + 7 * i, total + 2 - i) for i in range(3))
    assert _writes(prefix, state["module"], ["play"] * case.plays) == expected


def test_shared_entry_state_and_distinct_initializers(prefix):
    img, labels, loaded = cg.assemble(cg.SHAREDOUT)
    entries, states, name = cg.starts(img, labels, ("init", "play", "poke"), 0, range(2))
    with planner.capture(boundary=True) as checkpoints:
        cgen.translate(
            img, entries, [cg.W.IO], loaded=loaded, prefix=prefix, states=states, prologue=name
        )
    modules = checkpoints[0]["boundary"]["portable"]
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
    mem = regions.Memory(image, masks.mask(at=[257]), [(256, 257)], (255, 512))
    top = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], MIXED))
    mod = printer.Module(top, mem)
    mod.symbols = [(0, 201)]
    mod.prefix = prefix
    mod.addr_sets = {(0x1000, True): [(255, 257)], (0x1001, False): [(256, 258)]}
    rows = [(256, 3, True), (256, 42, False), (256, 4, True)]
    state = portable.materialize(mod, [(0, image, rows)], "init")[0]
    text = state["module"]
    assert "memref<1xi8>" in text and "memref<257xi8>" not in text
    assert all(s not in text for s in ("@M", "@G", "@codechk", "cgen.", "arith.kfam"))
    assert _writes(prefix, text, ["init", "play"]) == [(256, v) for v in (3, 4, 201, 42, 1)]
