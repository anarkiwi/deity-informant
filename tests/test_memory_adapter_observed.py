"""Presentation of accesses in an observed run."""

from deity_informant_evidence.facts import Facts

from deity_informant.memory_adapter.extents import observed


def test_observed():
    """Overlapping sweeps join, adjacent sites and unobserved bytes separate."""
    facts = Facts(accesses={(1, False): {8, 9, 10}, (2, True): {10, 11, 13}, (3, False): {14}})
    rows = observed(facts, bytes(65536))
    assert [(r["start"], r["end"]) for r in rows] == [(8, 12), (13, 14), (14, 15)]


def test_exclusions():
    """Instruction forms, stack, volatile ranges and address-space edges."""
    facts = Facts(
        accesses={(8, True): {0, 7, 8, 9, 10, 11, 256, 511, 512, 513, 514, 65535}},
        executed=frozenset({8}),
        fetches={8: {0xAD}},
    )
    rows = observed(facts, bytes(65536), [(513, 514)])
    assert [r["start"] for r in rows] == [0, 7, 11, 512, 514, 65535]
    assert rows[-1]["end"] == 65536
    assert not observed(Facts(), bytes(65536))
