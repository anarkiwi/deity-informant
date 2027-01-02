import pytest
from deity_informant_emitc import locations
from deity_informant.cgen import mlir


@pytest.mark.parametrize(
    "name",
    [
        "register:3:arith.addi",
        "tables:1",
        "words:2",
        "site:4",
        "field_index",
        "bus:7",
        "transfer:0",
    ],
)
def test_location(name):
    text = f'"{name}"'
    loc = locations.decode(text + '("0x1200")')
    assert locations.encode(loc.kind, *loc.fields) == text


def test_inlined_location():
    origin = locations.address(1, locations.encode(4, 2), 4)
    where = f'"register:1:add"({origin})'
    assert locations.destination(where) == (1, "add", "0001")
    assert locations.chain(where) == ((1, "4:2"),)
    assert locations.instruction(where) == 1
    assert locations.decode(locations.position(4)) is None


def test_repeated_inline_fact_is_diagnosed():

    module = """module {
      func.func private @again()
      func.func @entry() {
        func.call @again() {no_inline} : () -> () loc("0x1234")
        return
      }
    }"""

    class Stale:
        @staticmethod
        def read(*_args, **_kwargs):
            return mlir.parse(module)

    with pytest.raises(RuntimeError, match="inlining did not settle at 4660 calling @again"):
        mlir.optimize(module, Stale())
