"""Bounded CPU batches for independent lifts and measurements."""

import argparse
from pathlib import Path

from tqdm import tqdm
import gateburner as gb


def _positive(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def add_arguments(parser, default=None):
    """Use one worker by default for tools measuring wall time."""
    parser.add_argument(
        "--workers",
        "--jobs",
        type=_positive,
        default=default,
        help=f"maximum concurrent workers (default {default or 'available CPUs'})",
    )
    parser.add_argument(
        "--window", type=_positive, help="maximum outstanding jobs (default twice the worker count)"
    )
    parser.add_argument(
        "--profile-dir", type=Path, help="keep Gateburner diagnostics under this directory"
    )


def run(
    fn, jobs, *, args, unit, ordered=True, process=False, progress=True, total=None, label=None
):
    """Yield one result per job. Use process=True for worker-local measurements."""
    if args is None:
        args = argparse.Namespace(workers=1, window=None, profile_dir=None)
    workers = args.workers or gb.capacity()
    if total is None:
        total = len(jobs) if hasattr(jobs, "__len__") else None
    if total is not None:
        workers = min(workers, total)
    if not workers:
        return
    if args.window:
        workers = min(workers, args.window)
    if workers == 1 and not process and not args.profile_dir:
        for job in tqdm(jobs, unit=unit, total=total, disable=not progress):
            yield fn(job)
        return
    with gb.Session(
        workers, native_threads=1, profile_dir=args.profile_dir, transient=not args.profile_dir
    ) as session:
        yield from gb.run(
            jobs,
            fn,
            session=session,
            window=args.window,
            unit=unit,
            ordered=ordered,
            progress=progress,
            total=total,
            label=label,
        )
