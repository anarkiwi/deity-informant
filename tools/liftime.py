"""Profile DI's certified C lift of flat PSIDs, by input, table mode and phase."""

import argparse
import cProfile
import functools
import importlib
import json
import pathlib
import subprocess
import sys
import time
from contextlib import ExitStack
from unittest.mock import patch

import cgenplay
import liftref
from pypsid import SidFile
from tqdm import tqdm

from deity_informant import batch, cgen
from deity_informant.cgen import infojson
from deity_informant.smc import scorecard

MODES = ("detected", "oracle", "none")
#: ``(label, module, attribute)`` timed, inclusive; ``Class.method`` names a method.
PHASES = (
    ("states", "deity_informant_evidence.provenance", "starts"),
    ("certify", "deity_informant_evidence.runfacts", "certify"),
    ("synth", "deity_informant_evidence.synth", "synth"),
    ("state.save", "jennings.devices.mpu6502", "MPU.save_state"),
    ("state.load", "jennings.devices.mpu6502", "MPU.load_state"),
    ("translate", "deity_informant.cgen", "translate"),
    ("lift", "deity_informant.cgen", "lift"),
    ("lift.tables", "deity_informant.memory_adapter.extents", "layout"),
    ("lift.declared", "deity_informant.memory_adapter.extents", "declared"),
    ("lift.wholeprog", "deity_informant.wholeprog", "lift"),
    ("lift.of_lift", "deity_informant_analysis.ranges", "of_lift"),
    ("lift.index_ranges", "deity_informant_analysis.ranges", "index_ranges"),
    ("flow.solve", "deity_informant_analysis.solve", "solve"),
    ("render", "deity_informant.cgen", "render"),
)
#: The phase whose every call is followed by its native phases' times.
NATIVE = "lift.wholeprog"
#: The phase whose every result's run facts and certificates are kept.
CERTIFY = "certify"
#: The counts summed over each certification's per-state cost records (deity_informant_evidence
#: docs/cost.md).
COST = ("calls", "situations", "compositions", "restored")


def cost_of(facts):
    """``{count: total}`` over ``facts``' per-state cost records (:data:`COST`, and
    ``"repeated"``'s calls); empty where no record keeps one."""
    recs = [r["cost"] for r in getattr(facts, "certificates", ()) if "cost" in r]
    if not recs:
        return {}
    out = {k: sum(r.get(k, 0) for r in recs) for k in COST}
    out["repeated"] = sum(r.get("repeated", {}).get("calls", 0) for r in recs)
    out["states"] = len(recs)
    return out


def plain(v):
    """``v`` as JSON-ready values in a canonical order: mappings and sets sorted."""
    if isinstance(v, dict):
        return sorted(([plain(k), plain(x)] for k, x in v.items()), key=repr)
    if isinstance(v, (set, frozenset)):
        return sorted((plain(x) for x in v), key=repr)
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    return v


class Clock(ExitStack):
    """Inclusive seconds and calls per phase label, of the functions it wraps."""

    def __init__(self):
        super().__init__()
        self.extents = None
        self.spent, self.calls, self.native, self.lifts, self.facts = {}, {}, [], [], []
        self.cost = []

    def wrap(self, label, module, attr):
        """Time ``module.attr`` under ``label``, a missing one left out; each module holding
        a function by name is given the wrapper too."""
        try:
            owner = importlib.import_module(module)
        except ImportError:
            return
        *path, name = attr.split(".")
        for part in path:
            owner = getattr(owner, part, None)
        inner = getattr(owner, name, None)
        if inner is None or getattr(inner, "_liftime", False):
            return

        @functools.wraps(inner)
        def timed(*a, **k):
            t, got = time.perf_counter(), None
            try:
                got = inner(*a, **k)
                return got
            finally:
                self.spent[label] = self.spent.get(label, 0.0) + time.perf_counter() - t
                self.calls[label] = self.calls.get(label, 0) + 1
                if label == CERTIFY and got is not None:
                    self.facts.append(plain(vars(got)))
                    self.cost.append(cost_of(got))
                if label in ("lift.tables", "lift.declared") and got is not None:
                    self.extents = got.json()
                if label == NATIVE:
                    self.native.append(native_phases())
                    self.lifts.append(None if got is None else liftref.snapshot(got))

        timed._liftime = True  # pylint: disable=protected-access
        self.enter_context(patch.object(owner, name, timed))
        if not path:
            for mod in list(sys.modules.values()):
                if mod is not None and vars(mod).get(name) is inner:
                    self.enter_context(patch.object(mod, name, timed))

    def changed(self):
        """The attributes in which each whole-program lift differs from the one before it."""
        pairs = zip(self.lifts, self.lifts[1:])
        return [sorted(k for k in b if a.get(k) != b[k]) for a, b in pairs if a and b]

    def report(self):
        """``{label: {"s": seconds, "n": calls}}`` in ``PHASES`` order."""
        return {
            label: {"s": round(self.spent[label], 3), "n": self.calls[label]}
            for label, _, _ in PHASES
            if label in self.spent
        }


def native_phases():
    """``{phase: seconds}`` of the native lift since the last call, and ``{phase#: runs}`` of
    a phase run more than once."""
    from deity_informant import _native  # pylint: disable=import-outside-toplevel,import-error

    out = {}
    for name, secs, runs in _native.phase_times():
        out[name] = round(secs, 3)
        if runs > 1:
            out[f"{name}#"] = runs
    return out


def psid_of(tune):
    """Parse PATH or NAME=PATH without opening the input in the parent process."""
    label, sep, path = tune.partition("=")
    path = pathlib.Path(path if sep else tune)
    name = label if sep else path.stem
    if not name or name in (".", "..") or name != pathlib.Path(name).name:
        raise ValueError(f"invalid output name {name!r}")
    return name, path


def translate(psid, tables, song, calls):
    """Certify one song and lift the same init and play entries as the scorecard."""
    sid = SidFile.parse(psid)
    if song is None:
        song = sid.header.start_song
    image, init, play, loaded, profile = scorecard.psid_image(sid, song)
    entries = [(init, "init"), (play, "play")]
    states, proof = cgenplay.start(
        image, entries, profile.volatile, [("init", song - 1)], "init", True, length=calls
    )
    return cgen.translate(
        image,
        [(play, "play")],
        profile.volatile,
        translation=cgen.Translation(
            loaded=loaded,
            states=states,
            proof=proof,
            tables=tables,
            prologue="init",
            devices=profile.model,
            iterator=True,
        ),
        output=cgen.Output(header="gen.h"),
    )


@functools.lru_cache(maxsize=1)
def _lengths(root):
    from pysidtracker import songlength  # pylint: disable=import-outside-toplevel,import-error

    return songlength.read_songlengths(root / songlength.SONGLENGTHS)


def _calls(psid, args):
    if args.calls is not None or args.scope != "length":
        return args.calls
    from pysidtracker import songlength  # pylint: disable=import-outside-toplevel,import-error

    song = args.song or SidFile.parse(psid).header.start_song
    count = songlength.song_calls(psid, song, _lengths(args.hvsc))
    if not count:
        raise ValueError(f"no documented length for song {song}")
    return count


def one(name, psid, mode, args, clock):
    """Collect a translation, phase costs and reproducible comparison files."""
    tables = None
    if mode == "oracle":
        tables = json.loads((args.oracle / f"{name}.json").read_text(encoding="utf-8"))
    elif mode == "none":
        tables = "none"
    calls = _calls(psid, args)
    native_phases()
    prof = cProfile.Profile() if args.cprofile else None
    t = time.perf_counter()
    if prof:
        prof.enable()
    try:
        c, h, info = translate(psid, tables, args.song, calls)
    finally:
        if prof:
            prof.disable()
    if prof:
        prof.dump_stats(str(args.cprofile / f"{name}-{mode}.pstats"))
    out = {"wall": round(time.perf_counter() - t, 3), **clock.report()}
    out["times"] = {k: round(v, 3) for k, v in info.get("times", {}).items()}
    for i, phases in enumerate(clock.native):
        out[f"native{i}"] = phases
    for i, counts in enumerate(clock.cost):
        out[f"cost{i}"] = counts
    out["relift"] = clock.changed()
    folds = info.get("provenance", {}).get("classes")
    return (
        out,
        c,
        h,
        *(json.dumps(infojson.plain(value)) for value in (clock.extents, clock.facts, folds)),
    )


#: The files of a lift :func:`same` writes and compares.
OUTPUTS = ("gen.c", "gen.h", "extents.json", "facts.json", "folds.json")


def same(texts, out, against):
    """Write ``texts`` (one per :data:`OUTPUTS`) into ``out`` where given; whether they are
    byte-identical to ``against``'s (None without one)."""
    if out:
        out.mkdir(parents=True, exist_ok=True)
        for f, text in zip(OUTPUTS, texts):
            (out / f).write_text(text, encoding="utf-8")
    if not against:
        return None
    old = [(against / f).read_text(encoding="utf-8") for f in OUTPUTS]
    return old == list(texts)


def table(results):
    """A markdown table of ``results`` (``{run: {phase: ...}}``): seconds (calls) per phase."""
    results = {run: r for run, r in results.items() if "error" not in r}
    runs = list(results)
    labels = ["wall"] + [p for p, _, _ in PHASES if any(p in r for r in results.values())]
    parts = sorted({k for r in results.values() for k in r if k.startswith(("native", "cost"))})
    for part in ("times", *parts):
        names = {k for r in results.values() for k in r.get(part, {})}
        labels += [f"{part}.{k}" for k in sorted(names)]
    lines = ["| phase | " + " | ".join(runs) + " |", "|---" * (len(runs) + 1) + "|"]
    for label in labels:
        cells = []
        for run in runs:
            part, _, key = label.partition(".")
            v = results[run].get(label, results[run].get(part, {}).get(key) if key else None)
            if v is None:
                cells.append("")
            elif isinstance(v, dict):
                cells.append(f"{v['s']:.2f} ({v['n']})" if v["n"] > 1 else f"{v['s']:.2f}")
            elif isinstance(v, int):
                cells.append(str(v))
            else:
                cells.append(f"{v:.2f}")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _sample(args, path, name, mode):
    out = args.pyspy / f"{name}-{mode}.txt"
    cmd = ["py-spy", "record", "--native", "--format", "raw", "--rate", str(args.rate)]
    cmd += ["-o", str(out), "--", sys.executable, __file__, f"{name}={path}"]
    cmd += ["--modes", mode, "--workers", "1"]
    for key in ("song", "oracle", "scope", "calls", "hvsc"):
        if (value := getattr(args, key)) is not None:
            cmd += ["--" + key, str(value)]
    spy = subprocess.run(cmd, check=False, capture_output=True)
    if spy.returncode:
        return f"py-spy exited {spy.returncode}: {spy.stderr.decode()[-200:]}"
    return None


def _measure(job, *, args):
    """Keep tune bytes, clock snapshots and generated files in the lifting process."""
    (name, path), mode = job
    run = f"{name}/{mode}"
    try:
        psid = path.read_bytes()
        with Clock() as clock:
            for label, module, attr in PHASES:
                clock.wrap(label, module, attr)
            got, *texts = one(name, psid, mode, args, clock)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        return run, {"error": f"{type(exc).__name__}: {exc}"}, None
    where = [d / name / mode if d else None for d in (args.out, args.against)]
    got["identical"] = same(texts, *where)
    return run, got, _sample(args, path, name, mode) if args.pyspy else None


def _destinations(args, jobs):
    for (name, _), mode in jobs:
        if args.out:
            yield (args.out / name / mode).resolve()
        if args.cprofile:
            yield (args.cprofile / f"{name}-{mode}.pstats").resolve()
        if args.pyspy:
            yield (args.pyspy / f"{name}-{mode}.txt").resolve()


def main(argv=None):
    """Time each tune's lift in each mode; print the table."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("tunes", nargs="+", type=psid_of, metavar="[NAME=]PATH")
    ap.add_argument("--song", type=int, help="one-based song number (default: PSID start song)")
    ap.add_argument("--oracle", type=pathlib.Path, help="directory of NAME.json table declarations")
    ap.add_argument("--modes", default="detected", help=f"comma-separated, of {MODES}")
    ap.add_argument("--json", type=pathlib.Path, help="write the results as JSON")
    ap.add_argument("--cprofile", type=pathlib.Path, help="a pstats file per lift into DIR")
    ap.add_argument("--pyspy", type=pathlib.Path, help="each lift under py-spy into DIR")
    ap.add_argument("--rate", type=int, default=250, help="py-spy samples per second")
    ap.add_argument("--out", type=pathlib.Path, help="write DIR/<tune>/<mode>/ OUTPUTS")
    ap.add_argument("--against", type=pathlib.Path, help="compare with DIR/<tune>/<mode>")
    ap.add_argument("--scope", choices=("length", "forever"), help="the calls the facts hold over")
    ap.add_argument("--calls", type=int, help="the calls played from each start state")
    ap.add_argument(
        "--hvsc", type=pathlib.Path, help="HVSC root, for the songs' documented lengths"
    )
    batch.add_arguments(ap, default=1)
    args = ap.parse_args(argv)
    modes = args.modes.split(",")
    if not set(modes).issubset(MODES):
        ap.error(f"expected modes from {MODES}")
    if "oracle" in modes and args.oracle is None:
        ap.error("oracle mode requires --oracle DIR")
    if args.scope == "length" and args.calls is None and args.hvsc is None:
        ap.error("length scope requires --calls or --hvsc")
    if args.calls is not None and args.calls < 1:
        ap.error("--calls must be positive")
    if args.song is not None and args.song < 1:
        ap.error("--song must be positive")
    jobs = [(t, m) for t in args.tunes for m in modes]
    del args.tunes
    for d in (args.cprofile, args.pyspy):
        if d:
            d.mkdir(parents=True, exist_ok=True)
    if args.workers != 1:
        paths = list(_destinations(args, jobs))
        if len(paths) != len(set(paths)):
            tqdm.write("Repeated output paths, running lifts serially", file=sys.stderr)
            args.workers = 1
    results = {}
    measure = functools.partial(_measure, args=args)
    for run, got, warning in batch.run(measure, jobs, args=args, unit="lift"):
        results[run] = got
        if "error" in got:
            tqdm.write(f"{run}: {got['error']}")
            continue
        tqdm.write(
            f"{run}: {got['wall']:.2f}s, identical {got['identical']}, relift {got['relift']}"
        )
        if warning:
            tqdm.write(f"{run}: {warning}")
    print(table(results))
    if args.against:
        differ = [run for run, r in results.items() if not r.get("identical")]
        print(f"identical to {args.against}: {len(results) - len(differ)}/{len(results)}", differ)
    if args.json:
        args.json.write_text(json.dumps(results, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
