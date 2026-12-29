"""Check device claims against machine addresses, the model and emitted expressions."""

from types import SimpleNamespace

import numpy as np
import pytest

import test_cgen as T
from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import cnodes as cn, deviceplan as dp, func, harness, mlir
from deity_informant.cgen.exprs import var
from deity_informant.devices import Model, Named


def _names(a):
    if a == 0xD418:
        return Named("SID_VOL", None, a)
    voice, offset = divmod(a - 0xD400, 7)
    if 0 <= voice < 3 and offset in (0, 6):
        return Named("SID_V_SR" if offset else "SID_V_FREQ_LO", voice, 0xD400 + offset, 7)
    return None


def test_fixed_register_and_mirror():
    names = {}
    fixed = dp.fixed(_names, 0xD418)
    assert cn.key(dp.emit(fixed, names, None).node) == cn.key(cn.ident("SID_VOL"))
    assert names == {"SID_VOL": _names(0xD418)}
    mirror = dp.fixed(lambda _: _names(0xD418), 0xD438)
    assert isinstance(mirror, dp.Raw) and dp.emit(mirror, names, None) is None


def test_group_definition_is_shared():
    names = {}
    for address in (0xD406, 0xD40D, 0xD414):
        dp.emit(dp.fixed(_names, address), names, None)
    assert list(names) == ["SID_V_SR"]
    other = dp.fixed(lambda a: Named("SID_V_SR", 0, a, 7), 0xD426)
    with pytest.raises(ValueError, match="inconsistent definition"):
        dp.emit(other, names, None)
    assert names["SID_V_SR"].base == 0xD406


def test_misleading_register_offset():
    """An offset outside a named register changes the claimed operation."""
    form = dp.fixed(_names, 0xD406)
    sr = dp.emit(form, {}, None).node
    assert dp.matches(sr, form)
    assert not dp.matches(cn.binop("+", sr, cn.ident("offset")), form)
    assert not dp.matches(cn.call("SID_V_SR", cn.const(1)), form)


def _indexed(targets):
    fn = func.Func(
        mlir.parse(""""func.func"() <{function_type = (i8) -> (), sym_name = "play"}> ({
            ^bb0(%voice: i8):
            %step = "arith.constant"() <{value = 7 : i8}> : () -> i8
            %offset = "arith.muli"(%voice, %step) : (i8, i8) -> i8
            %wide = "arith.extui"(%offset) : (i8) -> i16
            %base = "arith.constant"() <{value = 54278 : i16}> : () -> i16
            %addr = "arith.addi"(%base, %wide) : (i16, i16) -> i16
            "func.call"(%addr, %voice) <{callee = @io_write}> : (i16, i8) -> ()
            "func.return"() : () -> ()
            }) : () -> ()"""),
        None,
    )
    fn.mod = SimpleNamespace(names=_names, io_set=lambda *_: targets, compact=False)
    fn.ivs["%voice"] = (0, 2)
    return fn, fn.blocks[0].ops[-2]


def test_check_against_original_address():
    targets = [0xD406, 0xD40D, 0xD414]
    fn, op = _indexed(targets)
    form = dp.choose(fn, op)
    assert isinstance(form, dp.Indexed) and form.selector == "%voice"
    got = dp.emit(form, {}, lambda _: var("v", 8))
    assert dp.matches(got.node, form, cn.ident("v"))
    assert (got.lo, got.hi) == (targets[0], targets[-1])
    assert not dp.verify(fn, op, form._replace(sign=-1, bias=2), targets)
    assert not dp.verify(fn, op, form._replace(hi=0xD40D), targets)
    fn.ivs["%voice"] = (0, 255)
    assert isinstance(dp.choose(fn, op), dp.Raw)


@pytest.mark.parametrize(
    "offsets, function",
    [([14, 7, 0], ("-", cn.const(2), cn.ident("k"))), ([7, 14], ("+", cn.ident("k"), cn.const(1)))],
)
def test_copy_family_offset(offsets, function):
    """The macro argument must account for direction and a nonzero starting voice."""
    fn, op = _indexed([0xD406 + offset for offset in offsets])
    offset = fn.defs["%offset"]
    offset.name, offset.args = "arith.kfam", ["%voice"]
    fn.kparam, fn.kvals = "%voice", np.arange(len(offsets))
    fn.ktabs["%offset"] = np.asarray(offsets)
    plan = dp.choose(fn, op)
    assert isinstance(plan, dp.Indexed)
    value = dp.emit(plan, {}, lambda _: var("k", 8))
    assert cn.key(value.node) == cn.key(cn.call("SID_V_SR", cn.binop(*function)))
    assert not dp.matches(cn.call("SID_V_SR", cn.ident("k")), plan, cn.ident("k"))


def test_constant_io_and_missing_names():
    fn, op = _indexed([])
    op.args[0] = "%base"
    assert dp.choose(fn, op) == dp.Fixed(_names(0xD406))
    fn.mod.names = None
    assert isinstance(dp.choose(fn, op), dp.Raw)


def test_wrong_register_family():
    fn, op = _indexed([0xD406, 0xD407])
    assert isinstance(dp.choose(fn, op), dp.Raw)
    fn.mod.names = lambda a: Named("SID_V_SR", 0, a, 7)
    assert isinstance(dp.choose(fn, op), dp.Raw)


@pytest.mark.parametrize(
    "offsets,compact,expected",
    [
        ("14,7,0", False, "SID_V_SR(2 - a)"),
        ("14,7,0", True, "0xD406 + "),
        ("0,1,7", False, "0xD406 + "),
    ],
)
def test_replay_device_order(prefix, tmp_path, offsets, compact, expected):
    """A guarded table selects one voice family or crosses into frequency registers."""
    source = f"""
entry:  CMP #3
        BCS done
        TAY
        LDX offsets,Y
        LDA $D418
        STA $D406,X
        STA $D418
done:   RTS
offsets: .byte {offsets}
end:
"""
    img, labels, loaded = T.assemble(source)
    io = [(0xD400, 0xD420)]
    c, h, _ = T.cgen.translate(
        img,
        [(labels["entry"], "entry")],
        io,
        loaded=loaded,
        prefix=prefix,
        header="t.h",
        devices=Model({}, names=_names),
        compact=compact,
    )
    calls = T.entry_calls([0, 1, 2, 3])
    assert harness.replay(
        T.compiled(tmp_path, c, h), img, {"entry": labels["entry"]}, calls, io
    ) == len(calls)
    assert f"io_write({expected}" in c and "SID_V_SR(0) +" not in c
    assert "io_read(SID_VOL)" in c and "io_write(SID_VOL," in c
