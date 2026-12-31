"""Strict boundary checks for carried state after read elimination."""

from deity_informant_analysis import masks
from deity_informant_evidence.facts import Facts

from test_unused import fixture_prefix, parsed  # pylint: disable=unused-import
from deity_informant.cgen import mlir, optimizer, portable, regions
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import Case


def test_store_survives_a_dead_load():
    case = Case(
        "carried",
        """
        init: RTS
        play: LDA flag
        LDA #255
        STA flag
        LDA previous
        LDA counter
        STA previous
        INC counter
        LDA counter
        STA $D400
        RTS
        flag: .byte 255
        counter: .byte 1
        previous: .byte 0
        end:
        """,
        (),
        4,
    )
    metrics = exercise(case, score=True)["metrics"]
    assert metrics["live_bytes"] == metrics["checked_live_bytes"] == 3
    assert metrics["checked_calls"] == metrics["sanitized_calls"] == 5


def test_dead_load_preserves_group_layout(prefix):
    top = parsed(
        prefix,
        """
        memref.global "private" @M : memref<65536xi8>
        func.func @play(%value: i8) {
          %m = memref.get_global @M : memref<65536xi8>
          %a = arith.constant 32 : index
          %b = arith.constant 34 : index
          %unused = memref.load %m[%a] : memref<65536xi8>
          %zero = arith.subi %unused, %unused : i8
          %next = arith.addi %value, %zero : i8
          memref.store %next, %m[%b] : memref<65536xi8>
          return
        }
        """,
    )
    image = bytearray(65536)
    image[32] = 17
    mod = optimizer.Module(top, regions.Memory(image, masks.mask(size=65536), [], (32, 35)))
    mod.prefix, mod.proof = prefix, Facts(cells={32: (17,)})
    mod.live[32] = True
    text = portable.materialize(mod, [(None, image, None)], None)[0]["module"]
    assert '"memref.load"' not in text
    ops = mlir.parse(text).regions[0][0].ops
    storage = {op.prop("sym_name"): op for op in ops if op.name == "memref.global"}
    assert tuple(storage) == mod.group_state == ("data_0020", "data_0022")
    assert storage["data_0020"].ints("initial_value") == [17]


def test_redundant_write_preserves_constant_state():
    case = Case(
        "writeback",
        """
        init: LDA #37
        STA $4100
        RTS
        play: LDA $4100
        STA $4100
        INC counter
        LDA counter
        STA $D400
        RTS
        counter: .byte 1
        end:
        """,
        (),
        4,
    )
    report = exercise(case, score=True)
    rows = report["layouts"][0]["storage"].values()
    (held,) = (r for r in rows if r["address"] == 0x4100)
    assert not held["mutable"] and held["lifetime"] == "carried"
    assert held["role_addresses"] == {"constant_state": [0x4100]}
    assert {s[1] for s in held["sites"]} == {"read", "write"}
    metrics = report["metrics"]
    assert metrics["immutable_live_bytes"] == 1
    assert metrics["live_bytes"] == metrics["checked_live_bytes"] == 2
    assert metrics["checked_calls"] == metrics["sanitized_calls"] == 5


def test_constant_exports_require_matching_proof_in_every_state(prefix):
    top = parsed(prefix, "func.func @play() { return }")
    image = bytearray(65536)
    image[32:39] = bytes(range(7))
    other = image.copy()
    other[35] = 77
    mod = optimizer.Module(top, regions.Memory(image, masks.mask(size=65536), [(36, 37)], (32, 39)))
    mod.prefix = prefix
    mod.proof = Facts(cells={32: (0,), 33: (1,), 34: (2, 4), 35: (3,), 36: (4,), 38: (6,)})
    mod.live[32:38] = True
    modules = portable.materialize(mod, [(0, image, None), (1, other, None)], None)
    assert mod.allocations == {"carried_0020": (32, 33)}
    for unit in modules:
        ops = mlir.parse(unit["module"]).regions[0][0].ops
        (obj,) = (op for op in ops if op.name == "memref.global")
        assert obj.prop("sym_visibility") is None
        assert obj.prop("constant") is not None
        assert obj.ints("initial_value") == [0, 1]
        assert '"memref.load"' not in unit["module"] and '"memref.store"' not in unit["module"]
