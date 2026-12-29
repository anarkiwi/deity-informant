"""Compare concrete backing choices through a checked pointer read."""

import pytest

import test_cgen as T
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from test_certified import WORDPTR, started, proof
from deity_informant.cgen import harness, storage_study, Output


@pytest.mark.usefixtures("prefix")
def test_storage_study(tmp_path):
    image, labels, loaded = T.assemble(WORDPTR)
    names = ("init", "play")
    _, states, _ = started(image, labels, names, [0])
    facts = proof(image, labels, names, accs=[0])
    calls = [("init", 0)] + [("play", 0)] * 32

    def run(storage):
        return harness.translate_and_replay(
            image,
            [(labels[n], n) for n in names],
            [T.W.IO],
            calls,
            tmp_path / storage,
            init="init",
            loaded=loaded,
            states=states,
            proof=facts,
            progress=False,
            storage=storage,
        )

    result = storage_study.compare(run, image, 32, pairs=1)
    rows = result["layouts"]
    assert rows[result["selected"]]["text_bytes"] <= rows["shared"]["text_bytes"]
    for row in rows.values():
        assert row["tables_recovered"] == 1
        assert len(row["samples"]) == 2 and min(row["samples"]) > 0
    baseline = dict(rows["shared"], samples=[100, 100])
    candidate = dict(baseline, text_bytes=baseline["text_bytes"] - 1, samples=[80, 110])
    assert storage_study.select({"shared": baseline, "separate": candidate}) == "shared"
    candidate["samples"] = [80, 90]
    assert storage_study.select({"shared": baseline, "separate": candidate}) == "separate"
    candidate["raw_region_uses"] += 1
    assert storage_study.select({"shared": baseline, "separate": candidate}) == "shared"
    with pytest.raises(ValueError, match="incomplete"):
        storage_study.compare(run, image, 1)


def test_storage_options():
    with pytest.raises(ValueError, match="storage policy"):
        Output(storage="unknown")
    with pytest.raises(ValueError, match="positive"):
        storage_study.compare(None, None, 0)
