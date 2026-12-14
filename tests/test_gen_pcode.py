"""``tools/gen_pcode.py`` and ``tools/gen_sem.py``: each writes and checks the file ``--out``
names (``tools/gencheck.py``); the templates cloudchaymber is built from are this lifter's."""

import sys
from pathlib import Path

import pytest
from cloudchaymber import isa

from deity_informant import lifter

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gen_pcode  # noqa: E402  pylint: disable=wrong-import-position
import gen_sem  # noqa: E402  pylint: disable=wrong-import-position


@pytest.mark.parametrize("op", range(256))
def test_cloudchaymber_templates_are_the_lifters(op):
    try:
        ours = lifter.template(op)
    except NotImplementedError:
        with pytest.raises(NotImplementedError):
            isa.template(op)
        return
    assert tuple(isa.template(op)) == tuple(ours)


@pytest.mark.parametrize("tool", [gen_pcode, gen_sem])
def test_check_reports_stale_and_write_refreshes(tool, tmp_path):
    out = ["--out", str(tmp_path / "gen.rs")]
    assert tool.main(["--check", *out]) == 1
    (tmp_path / "gen.rs").write_text("stale")
    assert tool.main(["--check", *out]) == 1
    assert tool.main(out) == 0 and (tmp_path / "gen.rs").read_text() == tool.generate()
    assert tool.main(["--check", *out]) == 0


@pytest.mark.parametrize("tool", [gen_pcode, gen_sem])
def test_out_is_required(tool):
    with pytest.raises(SystemExit):
        tool.main(["--check"])
