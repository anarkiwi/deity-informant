"""Independent expectations for the analysis checkpoint programs."""

import json
import shutil

import pytest

import analysis_cases as cases
from test_cgen import fixture_prefix  # pylint: disable=unused-import
from deity_informant import NATIVE, cgen

pytestmark = pytest.mark.skipif(not NATIVE or not shutil.which("gcc"), reason="native lift and gcc")


@pytest.fixture(scope="module", name="run_case")
def fixture_run_case(prefix):
    def run(name):
        args, kw, calls = cases.CASES[name]()
        assert (args, kw, calls) == cases.CASES[name]()
        code, _, info = cgen.translate(*args, **kw, output=cgen.Output(prefix=prefix))
        results = cases.execute(args, kw, calls, code, info)
        assert json.loads(json.dumps(results)) == results
        return kw["translation"], info, [state["calls"] for state in results]

    return run


def writes(rows):
    return [value for row in rows for _, value, store in row["io"] if store]


def test_masked_indices(run_case):
    settings, _, (rows,) = run_case("masked_indices")
    assert settings.proof
    assert len(rows) == 257
    for acc, row in enumerate(rows[1:]):
        index = acc & 127
        assert row["io"] == ([] if index == 21 else [[0xC000, index, 1]])


def test_lookup_tables(run_case):
    settings, _, (rows,) = run_case("lookup_tables")
    assert settings.proof
    assert writes(rows) == [19, 37, 83, 19]


def test_pointer_pairing(run_case):
    _, _, (left, right) = run_case("pointer_pairing")
    assert writes(left) == [7, 8, 9]
    assert writes(right) == [41, 42, 43]
    assert left[0]["live"] == [[0xFB, 255], [0xFC, 17]]
    assert left[1]["live"] == [[0xFB, 0], [0xFC, 18]]


def test_unknown_stores(run_case):
    _, _, (rows,) = run_case("unknown_stores")
    for value, row in zip((17, 93), rows, strict=True):
        assert row["io"] == [[0xC000, 0, 0], [0xC001, 24, 0], [0xC002, value, 1]]
        assert row["live"] == [[0x1800, value]]


def test_patched_opcodes(run_case):
    _, _, (rows,) = run_case("patched_opcodes")
    assert writes(rows) == [12, 19] * 2
    assert [row["live"][0][1] for row in rows] == [0xE9, 0x69] * 2


def test_banked_ram(run_case):
    settings, _, (rows,) = run_case("banked_ram")
    assert settings.proof.bank_accesses
    assert len(rows) == 4
    for step, row in enumerate(rows, 1):
        assert row["live"] == [[0xC010, step]]
        assert row["io"] == [[0xC010, step | 128, 1]]


def test_guard_failure(run_case):
    _, info, (ok, fail) = run_case("guard_failure")
    assert writes(ok) == [4]
    assert not writes(fail)
    assert info["traps"][fail[1]["trap"]] == ("deopt", cases.ORIGIN + 22)


def test_retained_branch(run_case):
    settings, info, (rows,) = run_case("retained_branch")
    (side,) = settings.synthetic.sides
    assert side.outcome == "closed"
    assert side.target not in settings.proof.executed
    assert side.target in info["paths"]["executed"]
    assert writes(rows) == [1, 2, 42]


def test_unreachable_branch(run_case):
    settings, info, (rows,) = run_case("unreachable_branch")
    (side,) = settings.synthetic.sides
    assert side.outcome == "unreachable"
    assert info["unreachable"] == [[side.branch, side.target, side.why]]
    assert writes(rows) == [0, 0]


def test_missing_state_rejected():
    args, kw, calls = cases.pointer_pairing()
    with pytest.raises(ValueError, match="state labels"):
        cases.execute(args, kw, calls, "", {"headers": {0: ""}})


def test_reference_difference(prefix):
    args, kw, calls = cases.unknown_stores()
    code, _, info = cgen.translate(*args, **kw, output=cgen.Output(prefix=prefix))
    image = bytearray(args[0])
    image[args[1][0][0]] = 0x60
    with pytest.raises(ValueError, match="I/O"):
        cases.execute((bytes(image), *args[1:]), kw, calls, code, info)
