"""Read standard MLIR without the decoder or dialect plugin."""

import json
from hashlib import sha256

import pytest

from deity_informant.zcode import load


@pytest.fixture(name="bundle")
def make_bundle(tmp_path):
    (tmp_path / "program.mlir").write_text(
        """module {
          func.func private @input()
          func.func @main() -> i16 {
            func.call @input() : () -> ()
            %u = ub.poison : i16
            return %u : i16
          }
        }""",
        encoding="utf8",
    )
    meta = {
        "entry": "@main",
        "functions": {"main": {}},
        "runtime": ["input"],
        "poison": 1,
        "sha256": sha256(b"story").hexdigest(),
    }
    (tmp_path / "program.json").write_text(json.dumps(meta), encoding="utf8")
    return tmp_path


def test_load(bundle):
    program = load(bundle, image=b"story")
    assert program.functions["main"].regions[0][0].ops[0].prop("callee") == "@input"
    with pytest.raises(ValueError, match="digest"):
        load(bundle, image=b"other")


@pytest.mark.parametrize(
    "key,value", [("entry", "@input"), ("runtime", []), ("functions", {"other": {}}), ("poison", 0)]
)
def test_mismatch(bundle, key, value):
    path = bundle / "program.json"
    meta = json.loads(path.read_bytes())
    meta[key] = value
    path.write_text(json.dumps(meta), encoding="utf8")
    with pytest.raises(ValueError, match=key.rstrip("s")):
        load(bundle)
