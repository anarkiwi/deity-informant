"""``tools/gen_pcode.py`` and ``tools/gen_sem.py``: the checked-in files are current, and
each tool's ``--check`` (``tools/gencheck.py``) finds a stale one."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gen_pcode  # noqa: E402  pylint: disable=wrong-import-position
import gen_sem  # noqa: E402  pylint: disable=wrong-import-position


def test_checked_in_templates_are_current():
    assert gen_pcode.main(["--check"]) == 0


@pytest.mark.parametrize("tool", [gen_pcode, gen_sem])
def test_check_reports_stale_and_write_refreshes(tool, tmp_path, monkeypatch):
    out = tmp_path / "gen.rs"
    monkeypatch.setattr(tool, "OUT", out)
    assert tool.main(["--check"]) == 1
    out.write_text("stale")
    assert tool.main(["--check"]) == 1
    assert tool.main([]) == 0
    assert tool.main(["--check"]) == 0
