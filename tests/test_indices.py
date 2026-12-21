"""Byte offsets propagated between generated functions."""

from pycparser import c_ast
from wayward_eagle.c import query as cq

from deity_informant.cgen import cnodes as cn, indices
from deity_informant.devices import Named


def _player(inputs, extra=()):
    leaf = cn.define(
        cn.function("leaf", "void", [("x", "uint8_t")], ("static",)),
        [
            *extra,
            cn.call(
                "write",
                cn.binop("+", cn.call("REG", cn.const(0)), cn.ident("x")),
                cn.index("V0_f01", cn.binop("/", cn.ident("x"), cn.const(5))),
            ),
            cn.call("use", cn.ident("x")),
        ],
    )
    relay = cn.define(
        cn.function("relay", "void", [("z", "uint8_t")], ("static",)),
        [cn.call("leaf", cn.ident("z"))],
    )
    main = cn.define(cn.function("main", "void", []), [cn.call("relay", x) for x in inputs])
    return main, relay, leaf


REGS = {"REG": Named("REG", 0, 0x2000, 5)}


def test_closed_parameter_group():
    nodes = _player(map(cn.const, (0, 5, 10)))
    records = indices.normalize(nodes, REGS)
    assert [r["inputs"] for r in records] == [[0, 5, 10]] * 2
    main, relay, leaf = nodes
    assert [call.args.exprs[0].value for call in cq.calls(main)] == ["0", "1", "2"]
    assert cq.calls(relay)[0].args.exprs[0].name == "index_z"
    scale, write, use = leaf.body.block_items
    assert scale.name == "x" and scale.init.op == "*" and scale.init.left.value == "5"
    reg, access = cq.arguments(write)
    assert cq.callee(reg) == "REG" and reg.args.exprs[0].name == access.subscript.name == "index_x"
    assert use.args.exprs[0].name == "x"


def test_refuse_unproven_or_mutable_offsets():
    for inp in (cn.const(9), cn.ident("unknown"), cn.const(260)):
        assert not indices.normalize(_player([cn.const(5), inp]), REGS)
    for op in ("p++", "&"):
        assert not indices.normalize(
            _player([cn.const(5)], [c_ast.UnaryOp(op, cn.ident("x"))]), REGS
        )
    assert not indices.normalize(_player([cn.const(5)]), {})


def test_field_names_follow_shared_hardware_prefix():
    nodes = _player(map(cn.const, (0, 5, 10)))
    records = indices.normalize(nodes, REGS)
    assert not indices.field_names(nodes, records, {"V0_f01"})
    for rec in records:
        rec["registers"] = ["CHIP_V_HIGH", "CHIP_V_LOW"]
    assert indices.field_names(nodes, records, {"V0_f01"}) == {"V0_f01": "chip_v_state0_f01"}


def test_shared_field_readers_use_declared_layout():
    def reader(name, index, flipped=False):
        low = cn.index("fine", cn.ident("i"))
        high = cn.binop("<<", cn.cast("uint16_t", cn.index("coarse", cn.ident(index))), cn.const(8))
        expr = cn.binop("|", high, low) if flipped else cn.binop("|", low, high)
        return cn.define(
            cn.function(name, "uint16_t", [("i", "uint8_t")], ("static",)), [c_ast.Return(expr)]
        )

    nodes = [reader("read_fine_word", "i"), reader("right", "j"), reader("reverse", "i", True)]
    left, other, reverse = nodes
    assert not indices.field_words(nodes, {"fine": "other"})
    assert not indices.field_words(nodes[:2], {"fine": "coarse"})
    records = indices.field_words(nodes, {"fine": "coarse"})
    assert len(records) == 1 and records[0]["reads"] == 2
    helper = nodes[0]
    assert helper.decl.name != left.decl.name
    assert [base.name for _, base, _ in cq.subscripts(helper.body)] == ["fine", "coarse"]
    assert not cq.calls(other.body)
    for fn in (left, reverse):
        (call,) = cq.calls(fn.body)
        assert cq.callee(call) == helper.decl.name
        assert cq.arguments(call)[0].name == "i"
