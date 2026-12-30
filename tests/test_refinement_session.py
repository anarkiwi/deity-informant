"""Verify the solver reuse boundary at the two native calls of a certified lift."""

from concurrent.futures import ThreadPoolExecutor
import shutil
from threading import Barrier

import pytest

import analysis_cases as cases
import analysis_snapshot as snapshot
import test_cgen as T
from test_certified import lifted
from test_cgen import fixture_prefix  # pylint: disable=unused-import
from test_extents import RELOAD
from test_overlaid import COUNTS, PATCHES, overlaid
from deity_informant_evidence import trace
from deity_informant import NATIVE, _native, cgen, wholeprog
from deity_informant.cgen import program

pytestmark = pytest.mark.skipif(not NATIVE, reason="native lift")


@pytest.mark.skipif(not shutil.which("gcc"), reason="compiled execution snapshots")
@pytest.mark.parametrize("name", cases.CASES)
def test_checked_snapshot(prefix, monkeypatch, name):
    """The full cold and checked records agree, including discovery and replay."""
    monkeypatch.setattr(program, "_lift_session", lambda: None)
    cold = snapshot.capture(name)
    sessions = []

    def checked():
        session = _native.LiftSession(verify=True)
        sessions.append(session)
        return session

    monkeypatch.setattr(program, "_lift_session", checked)
    warm = snapshot.capture(name)
    assert snapshot._diff(cold, warm, name) is None
    if name in {"masked_indices", "lookup_tables", "pointer_pairing", "banked_ram"}:
        assert len(sessions) == 1
        stats = sessions[0].stats
        assert stats["lifts"] == 2
        assert stats["hits"] == stats["recomputations"]
        assert stats["reused"] > 0
        assert stats["invalidations"] == 0
    else:
        assert not sessions


def _lift(case, **options):
    args, kw, _ = case
    settings = kw["translation"]
    fields = {k: v for k, v in vars(settings).items() if k != "live"}
    return cgen.lift(*args, **{**fields, **options})[0]


def test_independent_lifts(monkeypatch):
    """Both first passes finish before either thread refines its own image."""
    inputs = [cases.masked_indices(), cases.lookup_tables()]

    def solve(case):
        result = _lift(case)
        return snapshot.freeze((result.funcs, result.addr_sets, result.ranges))

    with monkeypatch.context() as cold:
        cold.setattr(program, "_lift_session", lambda: None)
        expected = list(map(solve, inputs))
    assert expected[0] != expected[1]
    barrier = Barrier(len(inputs), timeout=10)
    sessions = []
    original = wholeprog.lift

    def overlap(*args, **kwargs):
        result = original(*args, **kwargs)
        if not kwargs["runs"].fields:
            sessions.append(kwargs["_session"])
            barrier.wait()
        return result

    monkeypatch.setattr(wholeprog, "lift", overlap)
    with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
        assert list(pool.map(solve, inputs)) == expected
    assert len(sessions) == 2
    assert sessions[0] is not sessions[1]
    assert all(session.stats["lifts"] == 2 for session in sessions)


@pytest.fixture(name="passes")
def fixture_passes(monkeypatch):
    original = wholeprog.lift
    calls = []

    def record(image, *args, **kwargs):
        calls.append((image, kwargs["runs"], kwargs.get("_session")))
        return original(image, *args, **kwargs)

    monkeypatch.setattr(wholeprog, "lift", record)
    return calls


def test_guarded_store(passes):
    """A shorter declaration guards the store whose forwarded value is reloaded."""
    _, labels, _ = T.assemble(RELOAD)
    tables = {
        "tables": [
            {"start": labels["src"], "end": labels["dst"]},
            {"start": labels["dst"], "end": labels["after"]},
        ]
    }
    lifted(RELOAD, tables=tables)
    (_, initial, session), (_, refined, second) = passes
    assert not initial.guarded
    assert list(refined.guarded) == [labels["wr"]]
    assert session.stats["lifts"] == 1 and second is None


def test_adjusted_code(passes):
    """Instructions unique to one overlay replace the other image's padding."""
    case = cases._initialized(overlaid(COUNTS, PATCHES), 3, accs=(0, 1), finite=True)
    _lift(case)
    (before, _, session), (after, refined, second) = passes
    assert before != after and not refined.guarded
    assert session.stats["lifts"] == 1 and second is None


def test_delayed_synthesis(passes):
    case = cases.unreachable_branch()
    synthetic = case[1]["translation"].synthetic
    _lift(case, synthetic=lambda layout: synthetic)
    (_, initial, first), (_, refined, second) = passes
    assert not initial.unreachable and refined.unreachable
    assert first is None and second is None


def test_disabled_layout(passes):
    _lift(cases.lookup_tables(), tables="none")
    ((_, _, session),) = passes
    assert session is None


def test_write_order():
    """A new insertion order in the host's write map leaves the solve scope intact."""
    image, labels = T.W.assemble(T.W.GEN)
    entries = [labels["gen"], labels["run"]]

    def driver(machine):
        for a in (0, 1):
            machine.call(entries[0], a)
            machine.call(entries[1], 0)

    writes = trace.collect(image, driver).writes
    assert len(writes) > 1
    session = _native.LiftSession(verify=True)
    for ordered in (writes, dict(reversed(writes.items()))):
        wholeprog.lift(image, entries, [T.W.IO], trace.Facts(writes=ordered), _session=session)
    assert session.stats["invalidations"] == 0
    assert session.stats["reused"] > 0
