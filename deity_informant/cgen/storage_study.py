"""Compare verified init/play layouts using the host compiler and paired CPU times."""

from statistics import median

from tqdm import tqdm

from . import inventory
from ..smc import metrics


def select(rows):
    """Require non-increasing executable size, recovery gaps and time in both orders."""
    baseline = rows["shared"]
    costs = (
        "text_bytes",
        "raw_region_uses",
        "raw_io_sites",
        "unclassified_globals",
        "unclassified_fields",
        "unlifted_smc_operands",
        "fragmented_words",
        "unresolved_cursors",
        "unresolved_table_reads",
        "unbounded",
    )
    accepted = []
    for name, row in rows.items():
        if any(row[k] > baseline[k] for k in costs):
            continue
        ratios = [a / b for a, b in zip(row["samples"], baseline["samples"], strict=True)]
        worst = max(median(ratios[::2]), median(ratios[1::2]))
        if worst <= 1:
            accepted.append((row["text_bytes"], worst, name != "shared", name))
    return min(accepted)[-1]


def compare(replay, image, plays, *, pairs=3):
    """Run replay(policy) for each layout, checking one init then plays calls to play(0)."""
    if pairs < 1 or plays < 1:
        raise ValueError("expected positive play and pair counts")
    rows, timers = {}, {}
    for policy in tqdm(("shared", "isolated", "separate"), unit="layout"):
        with inventory.collect():
            result = replay(policy)
        if result.calls != plays + 1 or result.attributed and result.attributed.differ:
            raise ValueError(f"incomplete or different replay for {policy}")
        if result.info["state"]["storage_policy"] != policy:
            raise ValueError("replay ignored storage policy")
        timer = metrics.timer_library(result)
        timers[policy] = result, timer
        rows[policy] = dict(
            metrics.recovery(result.info["inventory"]),
            unbounded=len(result.info["unbounded"]),
            text_bytes=metrics.executable_size(result.path),
            samples=[],
        )
    for i in tqdm(range(2 * pairs), unit="round"):
        for policy in reversed(timers) if i % 2 else timers:
            result, timer = timers[policy]
            rows[policy]["samples"].append(metrics.play_time(result, image, plays, timer=timer))
    return {"selected": select(rows), "layouts": rows}
