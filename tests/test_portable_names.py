"""Register slots and storage accessors retain their semantics across C linkage."""

from types import SimpleNamespace

from deity_informant_6502.call_layout import REGS
from deity_informant_emitc import Flow, Semantics

import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import emit as cpu
from deity_informant.cgen import (
    mlir,
    portable_cost,
    portable_names,
    portable_units,
    portable_views,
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
    semantics = Semantics(flow=Flow())
    portable_names.hints([exported], [], semantics, mod=mod)
    assert semantics.flow.weak == {("sub", 0), ("sub", 1)}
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


def test_register_write_survives_promotion(prefix, tmp_path):
    """A value used by two stores keeps the register it was computed into."""
    source = """
entry: EOR #$3c
       STA $C000
       STA $C001
       RTS
end:
"""
    code, _, _ = cg.check(prefix, tmp_path, source, cg.entry_calls(range(256)))
    assert "uint8_t reg_a_1000 =" in code, code
    assert code.count("reg_a_1000") == 3


def test_only_unambiguous_register_producers(prefix):
    """A caller's location and a changed operation cannot identify a destination."""
    (fn,) = _ops(
        prefix,
        """
        func.func @sub(%a:i8, %b:i8) -> (i8,i8,i8,i8) {
          %x = arith.addi %a, %b : i8 loc("site:1"("register:1:arith.addi"("0x1234"("1:0"))))
          %y = arith.subi %a, %b : i8 loc("site:2"("register:2:arith.addi"("0x1235"("1:1"))))
          %z = arith.muli %a, %b : i8 loc("site:3"(
              callsite("callee" at "register:2:arith.muli"("0x1236"("1:2")))))
          %w = arith.ori %a, %b : i8 loc("site:4"(
              fused["register:0:arith.ori"("0x1237"("1:3")), "other"]))
          return %x, %y, %z, %w : i8,i8,i8,i8
        }
    """,
    )
    semantics = Semantics(flow=Flow())
    portable_names.hints([fn], [], semantics)
    assert semantics.values == {"site:1": "reg_x_1234"}
    assert not semantics.flow.origins


def test_register_from_pruned_load_copy(prefix, tmp_path):
    """The load's COPY to A can disappear while both uses of the byte survive."""
    source = """
entry: LDA $2000
       STA $C000
       STA $C001
       RTS
end:
"""
    code, _, _ = cg.check(prefix, tmp_path, source, cg.entry_calls([0]))
    assert "reg_a_1000" in code, code


def test_split_join_proof_and_local_origins(prefix, monkeypatch):
    """The definition proves a join for both callers, each with its own location hints."""
    src = portable_views._join("pack") + """
        func.func @one(%x:i8) -> i16 {
          %idx = arith.addi %x,%x:i8 loc("field_index")
          %a = func.call @pack(%x,%idx):(i8,i8)->i16
          return %a:i16
        }
        func.func @two(%x:i8) -> i16 {
          %b = func.call @pack(%x,%x):(i8,i8)->i16
          return %b:i16
        }
    """
    text = mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], src)
    units = {}
    hints = portable_names.hints

    def capture(ops, entries, semantics, *, mod):
        hints(ops, entries, semantics, mod=mod)
        for fn in ops:
            if fn.regions[0]:
                units[fn.prop("sym_name")] = semantics.flow

    monkeypatch.setattr(portable_names, "hints", capture)
    portable_units.compile_units(
        [{"module": text, "state": 0}],
        ["one", "two"],
        None,
        "t.h",
        True,
        portable_cost.Sites(SimpleNamespace(marks=None, lifted=())),
        semantics=Semantics(flow=Flow()),
    )
    assert units["one"].joins == units["two"].joins == {"pack"}
    assert units["one"].origins == {"field_index"}
    assert not units["two"].origins
