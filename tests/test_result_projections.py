"""Field copies in restructured calls returning multiple values."""

from pycparser import c_ast

from deity_informant.cgen import cnodes as cn
from deity_informant.cgen.statements import prune_projections, result_pieces


def _field(name, member):
    return cn.decl(name, "uint8_t", c_ast.StructRef(cn.ident("result"), ".", cn.ident(member)))


def test_live_field_in_nested_use():
    result = cn.decl("result", "struct pair", cn.call("pair"))
    live = _field("value", "acc")
    branch = c_ast.If(
        cn.ident("enabled"), c_ast.Compound([cn.call("use", cn.ident("value"))]), None
    )
    items = prune_projections([result, _field("unused", "x"), live, branch])
    assert items[:2] == [result, live] and len(items) == 3
    assert isinstance(items[2], c_ast.If)


def test_discard_record_but_preserve_call():
    call = cn.call("pair")
    result = cn.decl("result", "struct pair", call)
    body = c_ast.Compound([result, _field("first", "acc"), _field("second", "y")])
    branch = c_ast.If(cn.ident("enabled"), body, None)
    (kept,) = prune_projections([branch])
    assert kept.iftrue.block_items == [call]


def test_keep_reassigned_local():
    result = cn.decl("result", "struct pair", cn.call("pair"))
    items = [
        result,
        _field("value", "acc"),
        cn.assign("value", cn.const(2)),
        c_ast.Return(cn.ident("value")),
    ]
    assert prune_projections(items) == items


def test_tail_return_needs_the_same_fields_in_order():
    types = {(("acc", "uint8_t"), ("y", "uint8_t")): "struct pair"}
    call = cn.call("pair")
    result = cn.decl("result", "struct pair", call)
    literal = c_ast.CompoundLiteral(cn.typename("struct pair"), cn.inits("a", "b"), [])
    items = [result, _field("a", "acc"), _field("b", "y"), cn.ret(literal)]
    kept = prune_projections(items, types)
    assert len(kept) == 1
    ret = kept[0]
    assert isinstance(ret, c_ast.Return) and ret.expr is call
    literal.init.exprs.reverse()
    assert prune_projections(items, types) == items


def test_returned_pieces_keep_the_parent_type_and_status_stays_scalar():
    def piece(name, result):
        return cn.define(cn.function(name, "uint8_t", []), [cn.ret(result)])

    leaf = piece("leaf", c_ast.CompoundLiteral(cn.typename("struct pair"), cn.inits("a", "b"), []))
    chain = piece("chain", cn.call("leaf"))
    status = piece("status", cn.const(1))
    parent = cn.define(
        cn.function("parent", "struct pair", []),
        [
            c_ast.If(cn.call("status"), c_ast.Compound([cn.ret(cn.call("chain"))]), None),
            cn.ret(cn.call("leaf")),
        ],
    )
    result_pieces([leaf, chain, status, parent], "struct pair")
    assert leaf.decl.type.type.type.names == chain.decl.type.type.type.names == ["struct", "pair"]
    assert status.decl.type.type.type.names == ["uint8_t"]
