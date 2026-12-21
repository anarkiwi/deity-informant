"""Reuse little-endian pointer reads only across disjoint promoted field stores."""

import pytest
from pycparser import c_ast, c_parser
from pycparser.c_generator import CGenerator

from deity_informant.cgen import pointers, printer

WORD = "R0[0] | ((uint16_t)R0[1] << 8)"


def _render(store, pairs=("R0",), name="p"):
    src = f"typedef unsigned short uint16_t; void f(void) {{ {store} uint16_t {name} = {WORD}; }}"
    fn = c_parser.CParser().parse(src).ext[-1]
    printer._reuse_pointer_reads([fn], pairs, {"voice"})
    return CGenerator().visit(fn)


def test_adjacent_pointer_read():
    text = _render(f"voice[i] = bytes[7 + ({WORD})];")
    assert text.count("R0[0]") == 1
    assert text.index("uint16_t p") < text.index("voice[i] = bytes[7 + p]")


@pytest.mark.parametrize(
    "store",
    [
        f"R0[i] = bytes[{WORD}];",
        f"other[i] = bytes[{WORD}];",
        f"voice[i] = read({WORD});",
        f"voice[i++] = bytes[{WORD}];",
        f"voice[i] = bytes[{WORD}]; call();",
        f"voice[p] = bytes[{WORD}];",
    ],
)
def test_unsafe_store(store):
    assert _render(store).count("R0[0]") == 2


def test_unproven_pair():
    assert _render(f"voice[i] = bytes[{WORD}];", ()).count("R0[0]") == 2


def _flow(body, helper=""):
    src = f"""
    typedef unsigned short uint16_t;
    unsigned char R0[2], voice[3];
    uint16_t sink;
    {helper}
    void f(int i, unsigned char *alias) {{ {body} }}
    """
    functions = [n for n in c_parser.CParser().parse(src).ext if isinstance(n, c_ast.FuncDef)]
    pointers.propagate(functions, {"R0"}, {"voice"})
    return CGenerator().visit(functions[-1])


@pytest.mark.parametrize(
    "body",
    [
        f"if (i) voice[0] = {WORD}; else voice[1] = {WORD};",
        f"if (i) voice[0] = 1; else voice[1] = 2; sink = {WORD};",
        f"while (i > 0) {{ voice[0] = {WORD}; i--; }} sink = {WORD};",
    ],
)
def test_pointer_dominates_reads(body):
    text = _flow(f"uint16_t p = {WORD}; {body}")
    assert text.count("R0[0]") == 1
    assert text.count("= p;") == body.count(WORD)


@pytest.mark.parametrize("effect", ["return;", "voice[0] = 1;"])
def test_known_helper_preserves_pointer(effect):
    text = _flow(
        f"uint16_t p = {WORD}; helper(); sink = {WORD};",
        f"static void helper(void) {{ {effect} }}",
    )
    assert text.count("R0[0]") == 1
    assert "sink = p;" in text


@pytest.mark.parametrize(
    "effect",
    [
        "R0[1] = i;",
        "R0[i] = 0;",
        "if (i) R0[1] = 0;",
        "unknown();",
        "*alias = 1;",
    ],
)
def test_possible_clobber_invalidates_pointer(effect):
    text = _flow(f"uint16_t p = {WORD}; {effect} sink = {WORD};")
    assert text.count("R0[0]") == 2


def test_loop_backedge_invalidates_pointer():
    text = _flow(f"uint16_t p = {WORD}; while (i > 0) {{ sink = {WORD}; R0[1] = --i; }}")
    assert text.count("R0[0]") == 2


def test_goto_can_bypass_pointer_definition():
    text = _flow(f"if (i) goto skip; uint16_t p = {WORD}; skip: sink = {WORD};")
    assert text.count("R0[0]") == 2


def test_shadowed_pointer_cannot_replace_read():
    text = _flow(f"uint16_t p = {WORD}; if (i) {{ uint16_t p = 0; sink = {WORD}; }}")
    assert text.count("R0[0]") == 2


def _split(low="a+b", shift=8):
    body = f"""
    unsigned char a=1,b=2;
    R0[0]={low};
    uint16_t w=(((uint16_t)i << 8) | a) + (((uint16_t)i << 8) | b);
    uint16_t h=w >> {shift};
    R0[1]=h;
    if(i) voice[0]=0;
    uint16_t p={WORD};
    sink=p;
    """
    return _flow(body)


def test_reuse_stored_word():
    text = _split()
    assert "sink = w;" in text and text.count("R0[0]") == 1
    assert "R0[1] = h;" in text


def test_stores_must_agree_with_both_bytes():
    assert _split("a+a").count("R0[0]") == 2
    assert _split(shift=7).count("R0[0]") == 2


def test_transitive_call_effects():
    helper = "static void leaf(void) { R0[0]=3; } static void wrapper(void) { leaf(); }"
    assert _flow(f"uint16_t p={WORD}; wrapper(); sink={WORD};", helper).count("R0[0]") == 2


def test_nested_pointer_does_not_escape():
    assert _flow(f"{{ uint16_t p={WORD}; voice[0]=p; }} sink={WORD};").count("R0[0]") == 2


@pytest.mark.parametrize("effect", ["p++;", "p=0;", "escape(&p);", "R0[i]++;"])
def test_mutable_word_not_reused(effect):
    assert _flow(f"uint16_t p={WORD}; {effect} sink={WORD};").count("R0[0]") == 2


def test_repeated_reads_after_reload():
    text = _flow(f"uint16_t a={WORD}; R0[1]=i; uint16_t b={WORD}; uint16_t d={WORD}; sink=a+d;")
    assert text.count("R0[0]") == 2
    assert "sink = a + b;" in text


def test_jump_back_into_expired_scope():
    body = f"{{ uint16_t p={WORD}; goto out; use: sink={WORD}; return; }} out: goto use;"
    assert _flow(body).count("R0[0]") == 2
