"""Register slots and storage accessors retain their semantics across C linkage."""

from types import SimpleNamespace

from deity_informant_6502.call_layout import REGS
from deity_informant_emitc import Semantics, emit

import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import emit as cpu
from deity_informant.cgen import (
    mlir,
    portable,
    portable_names,
    portable_units,
    portable_views,
    relocations,
)

pytestmark = cg.pytestmark


def _ops(prefix, source):
    text = mlir.invoke(prefix, ["mlir-opt", "--canonicalize", *mlir.PRINT], source)
    return mlir.parse(text).regions[0][0].ops


def test_entry_and_pruned_call(prefix, tmp_path):
    """Pruning unused inputs leaves the shared subroutine's X register in slot zero."""
    code, _, _ = cg.check(prefix, tmp_path, cg.SUBS, cg.entry_calls([0, 6, 255]))
    assert "void entry(uint8_t a)" in code
    assert "(uint8_t x) {" in code
    assert "uint8_t x = a &" in code


def test_status_input(prefix, tmp_path):
    source = """
entry: ADC #7
       STA $C000
       RTS
end:
"""
    code, _, _ = cg.check(prefix, tmp_path, source, cg.entry_calls([0, 255]))
    assert "void entry(uint8_t a, uint8_t status)" in code


def test_exported_registers(prefix):
    """Only the optimizer's original argument positions identify a private ABI."""
    (fn,) = _ops(
        prefix,
        """
        func.func private @sub(%a:i8, %b:i8, %c:i8, %d:i8, %e:i16) {
          return
        }
    """,
    )
    original = SimpleNamespace(private=True, op=fn, takes=[1, 2, 3, 5, 4])
    mod = SimpleNamespace(
        lifted={"sub": (0x2000, [])},
        by_name={"sub": original},
        regfile=[REGS["a"], REGS["y"], REGS["c"], cpu.KREG, cpu.EXIT_THRESHOLD, cpu.SCRATCH + 0xFA],
    )
    exported = portable_units._export(fn)
    semantics = Semantics()
    portable_names.hints([exported], [], semantics, mod=mod)
    assert semantics.parameters["sub"] == (
        "y",
        "c",
        "instance",
        "scratch_00fa",
        "exit_threshold",
    )
    for unknown in ([], [cpu.SCRATCH - 1] * len(mod.regfile)):
        mod.regfile = unknown
        semantics = Semantics()
        portable_names.hints([exported], [], semantics, mod=mod)
        assert not semantics.parameters


def test_indexed_storage(prefix):
    """Recognize both helper shapes from their operands, even under renamed symbols."""
    obj = portable.Storage("data", 0x1234, 0x1250, True)
    read = portable_views._indexed("look", obj, False)
    write = portable_views._indexed("put", obj, True)
    bad = read.replace("@look", "@read_data_at").replace("%base, %position", "%base, %base")
    other = read.replace("@look", "@other").replace("%address, %origin", "%address, %position")
    ops = _ops(prefix, f"memref.global @data : {obj.typ}\n{read}\n{write}\n{bad}\n{other}")
    semantics = Semantics()
    portable_names.hints(ops, [], semantics)
    assert semantics.parameters == {
        "look": ("base", "position"),
        "put": ("base", "position", "value"),
    }
    code = emit(portable_units._module(ops), semantics=semantics).source
    assert "look(uint16_t base, uint16_t position)" in code
    assert "put(uint16_t base, uint16_t position, uint8_t value)" in code
    relocated = Semantics()
    portable_names.hints(relocations.separate(ops, None), [], relocated)
    assert relocated.parameters == semantics.parameters
