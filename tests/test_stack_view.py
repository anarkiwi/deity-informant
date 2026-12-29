"""Page-one storage needs an actual stack operation and a byte index."""

from types import SimpleNamespace

import numpy as np
import pytest
from pycparser.c_generator import CGenerator

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_unused import parsed
from test_cgen import assemble
from deity_informant.cgen import cfunc, header, inventory, layout, printer, regions
from deity_informant.cgen.fields import Fields
from deity_informant.smc.metrics import recovery


@pytest.fixture(name="stack")
def stack_access(prefix):
    """A push, with explicit address calculation, in the generic MLIR emitted by the lift."""
    top = parsed(
        prefix,
        """
    memref.global "private" @M : memref<65536xi8>
    func.func @entry(%sp: i8, %v: i8) {
      %m = memref.get_global @M : memref<65536xi8>
      %base = arith.constant 256 : i16
      %index = arith.extui %sp : i8 to i16
      %addr = arith.ori %base, %index : i16
      %i = arith.index_castui %addr : i16 to index
      memref.store %v, %m[%i] : memref<65536xi8>
      return
    }
    """,
    )
    image, labels, loaded = assemble("push: PHA\nother: STA $0100,X\nend:\n")
    code = np.zeros(65536, dtype=bool)
    code[slice(*loaded)] = True
    mem = regions.Memory(image, code, [], loaded)
    mem.regions = [(256, 256)]
    mod = printer.Module(top, mem)
    mod.proof = SimpleNamespace(accesses={}, scratch=set())
    f = mod.by_name["entry"]
    o = next(o for o in f.walk() if o.name == "memref.store")
    o.pc = labels["push"]
    return mod, f, o


def test_stack_byte_index_and_allocation_evidence(stack):
    mod, f, o = stack
    mod.stack_view(f, o, 0)
    sp, value = [v for v, _ in f.blocks[0].args]
    assert f.reads(o) == [value, sp]
    cf = cfunc.CFunc(f, SimpleNamespace(items={}))
    cf.names[sp] = "sp"
    access = cf.mem_ref(o, 0).node
    assert CGenerator().visit(access) == "machine_stack[sp]"
    rows = {}
    header.storage_h(mod.mem, set(), set(), [0], inventory=rows)
    header.objects_h(
        mod.mem, mod.dobjs, {}, {}, written=mod.arrays, proven=mod.ext_len, inventory=rows
    )
    text = SimpleNamespace(parts=[], helpers=set(), fields=Fields.plan(mod))
    info = {"state_moves": {}, "state": {"smc_operands": {"unlifted": 0}}}
    report = inventory.report(
        mod, text, {None: ("", None, rows)}, info, SimpleNamespace(proof=mod.proof)
    )
    assert rows["R0"]["roles"] == ["stack"] and rows["R0"]["stack_sites"] == [o.pc]
    assert recovery(report)["classified_bytes"] == 0


def test_page_one_is_insufficient(stack):
    mod, f, o = stack
    mod.copy_pcs = {f.name: {o.pc: [o.pc, o.pc + 1]}}
    mod.stack_view(f, o, 0)
    assert not mod.stack_sites
    mod.copy_pcs = {}
    mod.opcodes[o.pc] = [0x48, 0xEA]
    mod.stack_view(f, o, 0)
    assert not mod.stack_sites
    mod.opcodes = {}
    mod.dobjs[256] = "array0", 0, {o.pc + 1}
    mod.stack_view(f, o, 0)
    assert not f.stack_indices and mod.dobjs[256] == ("array0", 0, {o.pc + 1})
    with pytest.raises(ValueError, match="reserved"):
        layout.Layout([(0, 1, "machine_stack")])
