"""Regression and eligibility checks for the lift scorecard."""

import csv
import hashlib
import json
from collections import Counter
from dataclasses import asdict
from types import SimpleNamespace

from deity_informant_evidence.facts import Facts
from pypsid import write_psid
import pytest

from deity_informant import wholeprog
from deity_informant.cgen import harness, inventory
from deity_informant.cgen.access import AccessFacts
from deity_informant.smc import audit, exercise, quality, scorecard
from deity_informant.smc.asm import assemble
from deity_informant.smc.playroutine import Case, cases


def test_paired_population():
    def record(key, edges, hits, jumps):
        return {
            "sha256": key,
            "song": 1,
            "plays": 10,
            "player": "A" if key < 3 else "B",
            "metrics": {
                "edges": edges,
                "edges_covered": hits,
                "checked_calls": 11,
                "c_gotos": jumps,
                "c_statements": 20,
            },
        }

    rows = [record(1, 10, 9, 0), record(2, 2, 0, 2), record(3, 0, 0, 8)]
    before = [record(3, 4, 4, 4), record(1, 10, 8, 0), record(2, 2, 1, 4)]
    data = scorecard.summarize(rows, before)["metrics"]
    edges = data["edge_coverage"]
    assert edges["n"] == edges["paired"] == 2
    assert edges["rate"] == 0.75 and edges["mean"] == 0.45
    assert edges["improved"] == edges["regressed"] == 1
    assert edges["worst_input"] == [2, 1, 10]
    jumps = data["c_gotos"]
    assert jumps["median"] == 2 and jumps["p95"] == pytest.approx(7.4)
    assert jumps["zero"] == 1 and jumps["total"] == 10
    assert jumps["player_mean"] == 4.5 and jumps["players"] == 2
    assert jumps["improved"] == jumps["regressed"] == jumps["unchanged"] == 1
    assert data["gotos_per_statement"]["rate"] == pytest.approx(1 / 6)
    with pytest.raises(ValueError, match="duplicate"):
        scorecard.summarize(rows + rows)
    with pytest.raises(ValueError, match="mismatch"):
        scorecard.summarize(rows, [*before[:-1], dict(before[-1], song=2)])
    with pytest.raises(ValueError, match="empty"):
        scorecard.summarize([])
    with pytest.raises(ValueError, match="nonfinite"):
        scorecard.summarize([record(1, 10, 9, float("nan"))])


def test_incomplete_rows(tmp_path):
    row = {"sha256": "a", "song": 1, "plays": 2, "metrics": {"checked_calls": 2}}
    with pytest.raises(ValueError, match="call count"):
        scorecard.summarize([row])
    row["metrics"].update(checked_calls=3, unmapped_live_bytes=1)
    with pytest.raises(ValueError, match="incomplete"):
        scorecard.summarize([row])
    row.update(error="state mismatch", failure="ram_mismatch", songs=3)
    saved = tmp_path / "saved.jsonl"
    saved.write_text(json.dumps(row))
    assert scorecard.main(["--input", str(saved), "--out", str(tmp_path)]) == 1
    data = json.loads((tmp_path / "summary.json").read_text())
    assert data["failure_counts"] == {"ram_mismatch": 1}
    assert data["states_checked"] == data["passed"] == 0
    assert data["failed"] == [["a", 1, 2]] and not data["metrics"]


def test_address_projections():
    proof = Facts(
        accesses={(0, False): {2, 3, 8}, (1, True): {4}, (2, False): {0}, (3, False): set()}
    )
    access = AccessFacts(bytes(4))
    counts = inventory._projection(
        access, proof, {(0, False): [(2, 3), (7, 9)], (1, True): [(4, 5)]}
    )
    assert counts["address_sites"] == 3
    assert counts["projected_sites"] == 2 and counts["exact_address_sites"] == 1
    assert counts["omitted_targets"] == counts["excess_targets"] == 1
    assert counts["certified_targets_compared"] == counts["projected_targets"] == 4


def test_overlap_live_check(tmp_path):
    member = {
        "kind": "field",
        "mutable": True,
        "address": 10,
        "role_addresses": {"selector": [10]},
        "backing": "data",
        "offset": 0,
    }
    storage = {
        "dense": dict(member, access_runs=[(10, 11), (12, 14)], padding=[(13, 13)]),
        "packed": dict(member, addresses=[11, 15], offset=4),
        "data": {"kind": "struct", "mutable": True, "bytes": 6},
        "fixed": dict(member, mutable=False, backing="fixed", bytes=2, runs=[(10, 12)]),
    }
    bindings, stats = audit.bindings(storage, {10, 11, 12, 13, 15})
    assert stats["checked_live_bytes"] == 4 and stats["unmapped_live_bytes"] == 1
    assert stats["classified_live_bytes"] == 1
    assert stats["immutable_live_bytes"] == 2
    source = tmp_path / "live.c"
    source.write_text("unsigned char data[6]={1,99,3,42,2,4}; const unsigned char fixed[2]={1,2};")
    lib = harness.build(source, tmp_path / "live.so")
    with pytest.raises(audit.AuditError, match="missing") as absent:
        audit.Boundaries(lib, {"missing": (1, [(0, 10)])})
    assert absent.value.category == "missing_symbol"
    observer = audit.Boundaries(lib, bindings)
    memory = bytearray(range(16))
    memory[10:13] = bytes([1, 2, 3])
    memory[15] = 4
    result = {"halt": "return", "pcs": [0, 1, 2, 1, 2]}
    observer(0, memory, result, [])
    observer(1, memory, result, [(1, 3, 0), (2, 1, 1)])
    assert observer.visits == {0: 1, 1: 2, 2: 2}
    assert observer.totals["reference_instructions"] == 10
    memory[11] = 5
    with pytest.raises(AssertionError, match=r"call 2, RAM \$000b: got 2, expected 5"):
        observer(2, memory, result, [])
    with pytest.raises(AssertionError, match="cycles"):
        observer(1, memory, {"halt": "cycles"}, [])


def test_weighted():
    report = {
        "semantic": {
            "tables": [
                {"pcs": [1, 1, 2], "recovered": True},
                {"pcs": [3], "recovered": False},
                {"pcs": [], "recovered": True},
            ]
        },
        "io": [{"form": "raw", "pcs": [1]}],
    }
    counts = quality.weighted(report, Counter({1: 4, 2: 2, 3: 9}))
    assert counts["tables_visits"] == 15 and counts["tables_recovered_visits"] == 6
    assert counts["tables_without_pc"] == 1 and counts["io_raw_visits"] == 4


def test_trace_and_synthetic(monkeypatch):
    replay = harness.translate_and_replay

    def periodic_replay(*args, **kwargs):
        result = replay(*args, **kwargs)
        assert result.info["iterator"]
        return result

    monkeypatch.setattr(harness, "translate_and_replay", periodic_replay)
    case = list(cases())[1]
    image, labels = assemble(case.source)
    assert "pcs" not in wholeprog.reference_call(image, labels["init"])
    trace = wholeprog.reference_call(image, labels["play"], trace=True)["pcs"]
    assert trace.count(labels["voice"]) == 3
    row = scorecard._run((case, {"sha256": "array", "song": 1, "plays": case.plays}))
    assert "error" not in row, row.get("error")
    m = row["metrics"]
    assert m["checked_live_bytes"] == m["live_bytes"] == 4
    assert m["checked_calls"] == m["sanitized_calls"] == case.plays + 1
    assert m["play_instructions"] == len(trace) * case.plays
    assert m["io_writes_checked"] == 3 * case.plays
    assert m["c_stored_smc_bytes"] == m["c_unrepresented_smc_bytes"] == 0
    assert m["c_named_io_writes"] == m["c_io_writes"] > 0
    assert m["blocks"] >= m["blocks_covered"] > 0
    assert m["edges"] >= m["edges_covered"]
    assert m["c_statements"] and m["movement_counter"]
    assert m["cpu_ns"] > 0 and m["translation_seconds"] > 0


def test_smc_score_includes_instruction_and_immediate():
    case = Case(
        "patch",
        "init: RTS\nplay: LDA op\nEOR #$40\nSTA op\nINC op+1\n"
        "LDA #1\nop: EOR #0\nSTA $D400\nRTS\nend:\n",
        ("opcode", "operand"),
        4,
    )
    data = exercise.exercise(case, score=True)["metrics"]
    assert data["smc_opcodes"] == data["smc_operands"] == 1
    assert data["c_stored_smc_bytes"] == 2
    assert data["c_unresolved_smc_bytes"] == 0
    assert data["c_unrepresented_smc_bytes"] == 0


def test_score_manifest(tmp_path):
    path = tmp_path / "case.sid"
    image, labels = assemble("init: STA $20\nRTS\nplay: INC $20\nLDA $20\nSTA $D400\nRTS\nend:\n")
    path.write_bytes(
        write_psid(
            load=4096,
            init=4096,
            play=labels["play"],
            songs=2,
            image=bytes(image[4096 : labels["end"]]),
        )
    )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = tmp_path / "set.csv"
    with manifest.open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["path", "sha256", "song", "plays", "player"])
        writer.writerow([path.name, digest, 2, 4, "test"])
    dest = tmp_path / "report"
    assert (
        scorecard.main(["--manifest", str(manifest), "--root", str(tmp_path), "--out", str(dest)])
        == 0
    )
    report = json.loads((dest / "summary.json").read_text())
    assert report["states_available"] == 2 and report["states_checked"] == 1
    assert report["metrics"]["checked_calls"]["total"] == 5
    assert report["metrics"]["c_named_io_writes"]["total"] == 1
    row = json.loads((dest / "measurements.jsonl").read_text())
    assert "digest" in scorecard._run((path, dict(row, sha256="bad")))["error"]
    with pytest.raises(ValueError, match="valid song"):
        scorecard._psid(path, dict(row, song=3))


def test_schema(tmp_path):
    args = SimpleNamespace(manifest=None, suite=None)
    default = next(scorecard._jobs(args))
    args.suite = tmp_path / "suite.json"
    args.suite.write_text(json.dumps({"schema": 3, "retained": [{"case": asdict(default[0])}]}))
    assert next(scorecard._jobs(args))[1] == default[1]
    args.suite.write_text('{"schema":2}')
    with pytest.raises(ValueError, match="schema"):
        list(scorecard._jobs(args))


def test_instrumented_failure(tmp_path):
    source = tmp_path / "incorrect.c"
    source.write_text(
        "#include <stdint.h>\nuint8_t data;\nvoid init(void) {}\n"
        "void play(uint8_t a) { data = a + 1; }\n"
    )
    cell = {
        "kind": "scalar",
        "mutable": True,
        "address": 32,
        "bytes": 1,
        "backing": "data",
        "offset": 0,
        "access_runs": [(32, 33)],
    }
    layout = {"storage": {"data": cell}}
    result = SimpleNamespace(path=source, info={"status": [], "inventory": {"layouts": [layout]}})
    proof = Facts(certificates=({"own": {"live": [32, 33]}},))
    image, labels = assemble("init: RTS\nplay: RTS\n")
    with pytest.raises(audit.AuditError, match=r"call 1, RAM \$0020") as mismatch:
        audit.replay(
            result,
            image,
            [(labels[name], name) for name in ("init", "play")],
            [("init", 0), ("play", 0)],
            [],
            proof,
            [],
            set(),
        )
    assert mismatch.value.category == "ram_mismatch"
    assert result.info["inventory"]["unmapped_live_addresses"] == [33]


def test_coverage_excludes_headers(tmp_path):
    src = tmp_path / "lift.c"
    files = [
        {"file": str(tmp_path / "lift.h")},
        {
            "file": str(src),
            "functions": [{"blocks": 4, "blocks_executed": 3}],
            "lines": [
                {"line_number": 6, "count": 3, "branches": [{"count": 3}, {"count": 0}]},
                {"line_number": 9, "count": 0, "branches": []},
            ],
        },
    ]
    assert audit.coverage(files, src, {6, 9}) == {
        "blocks": 4,
        "blocks_covered": 3,
        "edges": 2,
        "edges_covered": 1,
        "guard_lines": 2,
        "guard_lines_covered": 1,
    }
    with pytest.raises(ValueError, match="gcov"):
        audit.coverage(files[:1], src, set())


def test_batch_failure_and_resummary(tmp_path):
    manifest = tmp_path / "inputs.csv"
    manifest.write_text(
        "path,sha256,song,plays\nmissing.sid,a,1,2\nmissing.sid,b,1,2\nmissing.sid,c,1,2\n"
    )
    dest = tmp_path / "batch"
    command = ["--manifest", str(manifest), "--root", str(tmp_path), "--out", str(dest)]
    assert scorecard.main([*command, "--workers", "2", "--window", "2"]) == 1
    rows = dest / "measurements.jsonl"
    assert {json.loads(line)["sha256"] for line in rows.read_text().splitlines()} == set("abc")
    summary = json.loads((dest / "summary.json").read_text())
    assert summary["failure_counts"] == {"FileNotFoundError": 3}
    replay = tmp_path / "summary"
    profile = tmp_path / "profile"
    assert (
        scorecard.main(["--input", str(rows), "--out", str(replay), "--profile-dir", str(profile)])
        == 1
    )
    assert not profile.exists() and json.loads((replay / "summary.json").read_text()) == summary
    with pytest.raises(FileExistsError):
        scorecard.main(command)


def test_c64_registers():
    names = exercise._C64.names
    assert names(0xD412).name == "SID_V_CTRL" and names(0xD412).index == 2
    assert names(0xD418).name == "SID_MODE_VOL"
    assert names(0xD012).name == "VIC_RASTER"
    assert names(0xDC04).name == "CIA1_TALO"
    assert names(0xDD04).name == "CIA2_TALO"
    assert names(0xD424) is None


def test_readability_pairing(tmp_path):
    def row(key, joins, splits, visits):
        return {
            "sha256": key,
            "song": 1,
            "plays": 1,
            "metrics": {
                "checked_calls": 2,
                "executed_instructions": visits,
                "c_word_joins": joins,
                "c_word_rejoins": splits,
            },
        }

    old = [row("a", 4, 1, 20), row("b", 1, 0, 2), row("c", 4, 0, 1)]
    new = [row("a", 3, 2, 20), row("b", 0, 0, 2), dict(old[2], error="mismatch", failure="ram")]
    result = scorecard.summarize(new, old)
    assert result["paired_passes"] == 2
    ratio = result["metrics"]["rejoin_fraction"]
    assert ratio["paired_before"] == 0.25 and ratio["paired_after"] == 2 / 3
    assert ratio["missing"] == 1 and ratio["worst_regression"] == ["a", 1, 1]
    assert ratio["denominator"] == 3 and ratio["numerator"] == 2
    left, right = tmp_path / "before", tmp_path / "after"
    for path, rows in ((left, old), (right, new)):
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert scorecard.main(["--input", str(right), "--baseline", str(left), "--out", str(tmp_path)])
    with (tmp_path / "regressions.csv").open(encoding="utf-8") as stream:
        changes = list(csv.DictReader(stream))
    assert [(r["sha256"], r["metric"]) for r in changes] == [
        ("a", "c_word_rejoins"),
        ("a", "rejoin_fraction"),
        ("c", "replay"),
    ]


def test_bus_site_attribution():
    forms = {1: [0x99], 2: [0xAD], 3: [0xBD], 4: [0xAD, 0x99]}
    sites = [
        {"operation": "io_read", "pcs": pcs} for pcs in ([1], [2], [3], [4], [], [1, 2], [1, 5])
    ]
    sites.append({"operation": "io_write", "pcs": [1]})
    sites.append({"operation": "io_bus_read", "access_role": "bus", "pcs": [3]})
    result = quality.io_roles(sites, forms)
    assert result["io_bus_read_sites"] == 2
    assert result["io_data_read_sites"] == 1
    assert result["io_unknown_read_sites"] == 5
    assert result["io_data_write_sites"] == 1


def test_header_selects_extra_banks(tmp_path):
    image, labels = assemble("""
init:   RTS
play:   LDA #1
        STA $D400
        STA $D427
        STA $DE03
        RTS
end:
""")
    path = tmp_path / "banks.sid"
    path.write_bytes(
        write_psid(
            load=4096,
            init=4096,
            play=labels["play"],
            version=4,
            second_sid=0x42,
            third_sid=0xE0,
            image=bytes(image[4096 : labels["end"]]),
        )
    )
    row = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "song": 1, "plays": 4}
    metrics = scorecard._psid(path, row)["metrics"]
    assert metrics["io_writes_checked"] == 12
    assert metrics["c_named_io_writes"] == 3


def test_scalar_global_names_are_scored_only_with_evidence():
    def result(key, fields, unresolved):
        return {
            "sha256": key,
            "song": 1,
            "plays": 1,
            "metrics": {
                "checked_calls": 2,
                "c_scalar_globals": fields,
                "c_unresolved_scalar_globals": unresolved,
            },
        }

    before = [result(1, 2, 1), result(2, 4, 2), result(3, 0, 0)]
    after = [result(1, 2, 2), result(2, 4, 0), result(3, 0, 0)]
    summary = scorecard.summarize(after, before)["metrics"]
    frac = summary["unresolved_scalar_global_fraction"]
    assert frac["n"] == frac["paired"] == 2
    assert frac["improved"] == frac["regressed"] == 1
    assert frac["rate"] == pytest.approx(2 / 6)
    assert summary["c_unresolved_scalar_globals"]["total"] == 2


def test_smc_name_rates_exclude_empty_populations():
    def result(key, stored, unresolved, scalar, anonymous):
        return {
            "sha256": key,
            "song": 1,
            "plays": 1,
            "metrics": {
                "checked_calls": 2,
                "c_stored_smc_bytes": stored,
                "c_unresolved_smc_bytes": unresolved,
                "c_scalar_smc_bytes": scalar,
                "c_unresolved_scalar_smc_bytes": anonymous,
            },
        }

    before = [result(1, 4, 3, 2, 1), result(2, 1, 0, 0, 0)]
    after = [result(1, 4, 1, 2, 0), result(2, 1, 1, 0, 0)]
    summary = scorecard.summarize(after, before)["metrics"]
    overall = summary["unresolved_smc_fraction"]
    assert overall["improved"] == overall["regressed"] == 1
    assert overall["rate"] == pytest.approx(2 / 5)
    scalar = summary["unresolved_scalar_smc_fraction"]
    assert scalar["paired"] == scalar["improved"] == scalar["missing"] == 1
    assert scalar["rate"] == 0
