"""CPU batch limits, worker lifetime and per-file reports."""

import argparse
import json
import os

import cclones
import cmetrics
import pytest

from deity_informant import batch


def _observe(value):
    return value, os.getpid()


def test_profile_and_reuse(tmp_path):
    parser = argparse.ArgumentParser()
    batch.add_arguments(parser)
    args = parser.parse_args(["--jobs", "4", "--window", "2", "--profile-dir", str(tmp_path)])
    jobs = range(7)
    values, pids = zip(*batch.run(_observe, jobs, args=args, unit="case"))
    assert list(values) == list(jobs)
    assert os.getpid() not in pids and len(set(pids)) <= 2
    (report,) = tmp_path.glob("run-*/job.json")
    job = json.loads(report.read_text())
    assert job["status"] == "finished" and job["control"]["window"] == 2
    assert job["stages"][0]["completed"] == len(jobs)


def test_empty_and_invalid_limits(tmp_path):
    parser = argparse.ArgumentParser()
    batch.add_arguments(parser)
    args = parser.parse_args(["--profile-dir", str(tmp_path)])
    assert not list(batch.run(_observe, [], args=args, unit="case"))
    assert not list(tmp_path.iterdir())
    for flag in ("--workers", "--jobs", "--window"):
        with pytest.raises(SystemExit):
            parser.parse_args([flag, "0"])


def test_c_reports(tmp_path, capsys):
    files = [tmp_path / name for name in ("z.c", "a.c")]
    files[0].write_text("void f1(void) {\n  goto end;\n}\n")
    files[1].write_text("void f2(void) {\n  v1 = 1;\n  v2 = 2;\n}\n")
    paths = list(map(str, files))
    assert cmetrics.main([*paths, "--workers", "2"]) == 0
    table = capsys.readouterr().out
    assert table == cmetrics.table(paths) + "\n"
    assert table.index("z.c") < table.index("a.c")
    assert cmetrics.main([*paths, "--labels", "--workers", "1"]) == 1
    assert capsys.readouterr().out == f"{files[0]}: goto end has no label\n"
    assert cclones.main([*paths, "--workers", "2", "-k", "1"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert rows[2].startswith("| z.c |") and rows[2].endswith("| 0 | 0% |")
    assert rows[3].startswith("| a.c |") and "| 20 |" in rows[3]
