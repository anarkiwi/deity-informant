"""Compiled and certified measurements for synthetic replays."""

from dataclasses import replace

from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases


def test_replay_cost():
    case = next(cases())
    first, second = [exercise(replace(case, plays=n))["metrics"] for n in (16, 32)]
    assert first["plays"] == 16 and second["plays"] == 32
    assert second["text_bytes"] == first["text_bytes"] > 0
    assert second["block_visits"] > first["block_visits"] >= 17
    assert first["io_sites"] > 0
    assert first["memory_bytes"] >= first["memory_regions"] >= 1


def test_play_timing():
    metrics = exercise(next(cases()), timed=True)["metrics"]
    assert metrics["cpu_ns"] > 0
