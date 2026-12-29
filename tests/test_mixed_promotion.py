"""An indexed patch can span multiple storage decisions."""

from types import SimpleNamespace

import numpy as np
from darc_cyty.cells import Cells
import pytest

from test_certified import plays, spaced_voices, translated
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import printer


@pytest.mark.parametrize("mixed", [True, False])
def test_one_access_patches_distinct_operands(prefix, tmp_path, monkeypatch, mixed):
    src = spaced_voices(
        """        LDA v0+1,X
        CLC
        ADC t0,X
        STA v0+1,X""",
        (1, 1, 1),
    )

    def layout(labels):
        addresses = [labels[f"v{i}"] + 1 for i in range(3)]
        field = addresses[::2] if mixed else addresses
        cells = Cells(scalars=addresses[1:2] if mixed else [], structs=[(np.array(field), [0])])
        monkeypatch.setattr(printer, "decide_cells", lambda *_: cells)
        return {"synthetic": True}

    labels, img, *variants = translated(prefix, src, layout)
    c, _, info = variants[0]
    operands = info["state"]["smc_operands"]
    assert operands["unlifted"] == 0 and operands["fields"] == (2 if mixed else 3)
    assert ("cgen_var_at" in c) == mixed
    plays(tmp_path, img, labels, c, info, 10)


@pytest.mark.parametrize("operand", [True, False])
def test_io_read_overlapping_promoted_instruction(operand):
    """An indirect jump can fetch its vector from a patched operand or ordinary RAM."""
    address = 0x1042
    cells = Cells(scalars=[address])
    module = SimpleNamespace(
        mem=SimpleNamespace(code_span=(0x1000, 0x1200)),
        cells=cells.mask(),
        decided=cells,
    )
    patched = cells.mask()
    patched[address] = operand
    op = SimpleNamespace(name="func.call", prop=lambda _: "@io_read")
    hit = printer.Module.mapped(module, None, op, [(0x1000, 0x11FF)], printer.INDEXED, patched)
    if operand:
        np.testing.assert_array_equal(hit, [address])
    else:
        assert hit is None
