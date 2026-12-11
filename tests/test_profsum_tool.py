"""tools/profsum.py: profile summaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
# pylint: disable=wrong-import-position,import-error
import profsum  # noqa: E402


def test_profsum(tmp_path, capsys):
    p = tmp_path / "prof.txt"
    p.write_text(
        "main (a.py:1);run (b.py:3);step (c.so) 6\n"
        "main (a.py:1);run (b.py:4);snap (c.so) 3\n"
        "main (a.py:1);load (d.py:9) 1\n"
        "garbage\n"
    )
    assert profsum.main([str(p), "--top", "2", "--match", "run (", "--under", "run ("]) == 0
    out = capsys.readouterr().out
    assert "samples 10" in out and " 60.0% self  step (c.so)" in out and "snap" in out
    assert " 90.0% incl  run (" in out and " 60.0% under step (c.so)" in out
    assert profsum.main([str(p), "--within", "load", "--top", "1"]) == 0
    assert "100.0% self  load (d.py)" in capsys.readouterr().out
