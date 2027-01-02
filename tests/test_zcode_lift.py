"""A Z-machine story lifted to C plays scripted input like the dezorkify machine."""

import sys
from pathlib import Path

import pytest

pytest.importorskip("deity_informant_zcode.reference")
# pylint: disable=wrong-import-position
from deity_informant_zcode.corpus import Case, Ref, V, ins, label, routine, story, zchars, ztext

sys.path.insert(0, str(Path(__file__).parents[1] / "tools"))
import zcode_lift  # pylint: disable=wrong-import-order

DATA = Ref("data", "byte")


def _words(version):
    size = 6 if version <= 3 else 9
    words = b"".join(
        zchars([*(ord(c) - 91 for c in word), *[5] * (size - len(word))]) + b"\0"
        for word in ("go", "undo")
    )
    return bytes([1, ord(","), size // 3 * 2 + 1, 0, 2]) + words


def _story(version):
    """Text, a call, a draw, lines of input divided into words, and the host's states."""
    read = ("sread", {}) if version < 5 else ("aread", {"store": 20})
    items = [
        label("main"),
        ins("print", text=ztext("Hello, sailor!\n")),
        ins("call" if version <= 3 else "call_vs", Ref("twice"), 21, store=16),
        ins("print_num", V(16)),
        ins("random", 6, store=17),
        ins("add", DATA, 24, store=18),
        label("turn"),
        *([ins("save_undo", store=19), ins("je", V(19), 2, to="done")] * (version >= 5)),
        ins(read[0], DATA, V(18), **read[1]),
        *([ins("storeb", DATA, 1, 0)] * (version >= 5)),
        ins("loadw", V(18), 1, store=19),
        ins("jz", V(19), to="turn"),
        *([ins("restore_undo", store=19)] * (version >= 5)),
        ins("loadb", 0x11, 0, store=19),
        ins("test", V(19), 1, to="done"),
        *([ins("output_stream", 2)] * (version >= 3)),
        ins("restart"),
        label("done"),
        ins("print", text=ztext("Bye")),
        ins("quit"),
        routine("twice", 0),
        ins("add", V(1), V(1), store=0),
        ins("ret_popped"),
    ]
    return story(version, items, data=bytes([16, *bytes(23), 2, *bytes(15)]), words=_words(version))


@pytest.mark.parametrize("version", [1, 2, 3, 5])
def test_story_lifts_to_c_that_plays_its_script(version, capsys, tmp_path):
    case = Case(
        f"v{version}", _story(version), lines=("look", "go, undo", "go"), draws=(9, 3, 5, 2, 7, 1)
    )
    program, calls = zcode_lift.lift(case, progress=False)
    kinds = {edge.transfer for edge in program.graph().edges}
    assert {"repeat", "return"} <= kinds and kinds & {"call", "callind"}
    assert any(call.before != before.after for before, call in zip(calls, calls[1:]))
    path = tmp_path / "story.z5"
    path.write_bytes(case.story.data)
    script = tmp_path / "script"
    script.write_text("go\n", encoding="utf8")
    output = tmp_path / "story.c"
    zcode_lift.main([str(path), "--script", str(script), "-o", str(output)])
    assert "di_run" in output.read_text() and output.with_suffix(".ram").stat().st_size
    assert "runs" in capsys.readouterr().out
