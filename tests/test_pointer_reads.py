"""Reuse little-endian pointer reads only across disjoint promoted field stores."""

import subprocess

import pytest
from pycparser import c_ast, c_parser
from pycparser.c_generator import CGenerator

from wayward_eagle.c import query as q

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


def _forward(source, **kwargs):
    prelude = (
        "typedef unsigned char uint8_t; typedef unsigned short uint16_t; "
        "unsigned char R0[2], voice[3]; uint16_t sink; enum { bias = 7, base = 263 };"
    )
    parsed = c_parser.CParser().parse(prelude + source)
    nodes = [
        n for n in parsed.ext if isinstance(n, c_ast.FuncDef) or isinstance(n.type, c_ast.FuncDecl)
    ]
    pointers.propagate(nodes, {"R0"}, {"voice"}, **kwargs)
    text = CGenerator().visit(c_ast.FileAST(nodes))
    subprocess.run(
        ["gcc", "-std=c99", "-Werror", "-fsyntax-only", "-x", "c", "-"],
        input=prelude + text,
        text=True,
        check=True,
    )
    return text


LEAF = f"static void leaf(void) {{ uint16_t d = {WORD}; sink = d; }}"


def test_pointer_argument_updates_prototype_and_all_callers():
    text = _forward(
        "static void leaf(void);"
        f"void a(void) {{ uint16_t p = {WORD}; leaf(); }}"
        f"void b(void) {{ uint16_t q = {WORD}; leaf(); }}" + LEAF
    )
    assert text.count("R0[0]") == 2
    assert "leaf(p);" in text and "leaf(q);" in text


def test_pointer_argument_crosses_forwarder():
    text = _forward(
        LEAF + "static void middle(void) { leaf(); }"
        f"void caller(void) {{ uint16_t p = {WORD}; middle(); }}"
    )
    assert text.count("R0[0]") == 1
    assert "middle(p);" in text and "leaf();" not in text


def test_existing_word_argument_is_reused():
    text = _forward(
        f"static void leaf(uint16_t value) {{ uint16_t d = {WORD}; sink = value + d; }}"
        f"void caller(void) {{ uint16_t p = {WORD}; leaf(p); }}"
    )
    assert text.count("R0[0]") == 1
    assert "leaf(p);" in text


@pytest.mark.parametrize(
    "extra",
    [
        "void another(void) { leaf(); }",
        "void take(void) { void (*callback)(void) = &leaf; callback(); }",
        f"void write(void) {{ uint16_t p = {WORD}; R0[1] = 0; leaf(); }}",
    ],
)
def test_every_direct_caller_must_supply_a_valid_word(extra):
    source = LEAF + f"void caller(void) {{ uint16_t p = {WORD}; leaf(); }}" + extra
    text = _forward(source)
    assert text.count("R0[0]") == source.count(WORD)
    assert "leaf();" in text


@pytest.mark.parametrize(
    "helper",
    [
        LEAF.removeprefix("static "),
        f"static void leaf(void) {{ R0[1] = 0; uint16_t d = {WORD}; sink = d; }}",
    ],
)
def test_public_or_clobbering_helper_keeps_read(helper):
    text = _forward(helper + f"void caller(void) {{ uint16_t p = {WORD}; leaf(); }}")
    assert text.count("R0[0]") == 2
    assert "leaf();" in text


def test_inline_word_sum():
    source = """
        void start(unsigned char x, unsigned char y) {
            R0[0] = x+y;
            R0[1] = (uint16_t)((((uint16_t)y << 8) | x) + y) >> 8;
            leaf();
        }
        """
    text = _forward(LEAF + source)
    assert text.count("R0[0]") == 1
    assert "leaf(word_R0);" in text


def test_recombined_word_uses_existing_argument():
    source = f"""
        static void leaf(uint16_t base) {{ uint16_t d={WORD}; sink=d+base; }}
        void entry(unsigned char a, unsigned char b) {{
            R0[0] = a+b;
            uint16_t ptr=(((uint16_t)b<<8)|a)+b;
            uint16_t hi=ptr>>8;
            R0[1]=hi;
            uint16_t combined=(hi<<8)|(uint8_t)ptr;
            leaf(combined);
        }}"""
    text = _forward(source)
    assert "leaf(ptr);" in text and "combined" not in text


def test_forwarding_uses_runtime_contract():
    text = _forward(
        "void trap(void); void device(void);"
        + LEAF
        + f"void start(int i) {{ uint16_t p={WORD}; if (i) trap(); device(); leaf(); }}",
        preserves={"device"},
        noreturn={"trap"},
    )
    assert "leaf(p);" in text


def test_shared_call_nodes_get_caller_local_values():
    source = f"""
        void a(void) {{ uint16_t p={WORD}; leaf(); }}
        void b(void) {{ uint16_t q={WORD}; leaf(); }}"""
    parsed = c_parser.CParser().parse("typedef unsigned short uint16_t;" + LEAF + source)
    leaf, a, b = parsed.ext[1:]
    b.body.block_items[-1] = a.body.block_items[-1]
    pointers.propagate([leaf, a, b], {"R0"}, {"voice"})
    assert "leaf(p);" in CGenerator().visit(a)
    assert "leaf(q);" in CGenerator().visit(b)


def test_shared_boundary_read_after_clobber():
    text = _forward(
        LEAF
        + LEAF.replace("leaf", "second")
        + "static void both(void) { leaf(); second(); }"
        + "void run(void) { R0[1]=1; both(); }"
    )
    assert text.count("R0[0]") == 1
    assert text.index("R0[1] = 1;") < text.index("R0[0]")


def test_no_speculative_read_when_cost_is_equal():
    text = _forward(LEAF + "void run(void) { leaf(); }")
    assert "leaf();" in text


def test_promoted_constant_in_split_word():
    source = """
    void start(unsigned char a) {
        R0[0] = a + bias;
        R0[1] = (uint16_t)((((uint16_t)a << 8) | a) + base) >> 8;
        leaf();
    }
    """
    lows = {"bias": "bias", "base": "bias"}
    assert "leaf(word_R0);" in _forward(LEAF + source, scalars=lows)
    assert "leaf();" in _forward(LEAF + source, scalars=dict(lows, base="other"))


@pytest.mark.parametrize(
    "change, preserved", [("return 1;", True), ("return 0;", False), ("return x;", False)]
)
def test_conditional_clobber(change, preserved):
    helper = f"static int step(int x) {{ if(x) {{ R0[0]=1; {change} }} return 0; }}"
    text = _flow(f"uint16_t p={WORD}; if(step(i)) return; sink={WORD};", helper)
    assert ("sink = p;" in text) == preserved


def test_loop_outcome_and_common_store():
    helper = "static int step(int x) { R0[1]=1; if(x) return 0; return 1; }"
    text = _flow(f"uint16_t p={WORD}; while(step(i)) {{ sink={WORD}; break; }}", helper)
    assert "sink = p;" not in text


def test_transitive_effects_are_per_region():
    other = WORD.replace("R0", "other")
    src = f"""
    typedef unsigned short uint16_t;
    unsigned char R0[2], other[2];
    uint16_t sink;
    static void change(int i) {{ if (i) change(i-1); other[0]=1; }}
    static void step(void) {{ change(3); }}
    void run(void) {{
        uint16_t a={WORD};
        uint16_t b={other};
        step();
        sink={WORD};
        sink={other};
    }}
    """
    funcs = [n for n in c_parser.CParser().parse(src).ext if isinstance(n, c_ast.FuncDef)]
    pointers.propagate(funcs, {"R0", "other"}, set())
    text = CGenerator().visit(funcs[-1])
    assert "sink = a;" in text
    assert text.count("other[0]") == 2


def test_helper_store_on_trapping_path_does_not_escape():
    src = (
        "void trap(void);"
        "static void check(int i) { if(i) { R0[1]=1; trap(); } }"
        f"void run(int i) {{ uint16_t p={WORD}; check(i); sink={WORD}; }}"
    )
    assert "sink = p;" in _forward(src, noreturn={"trap"})
    assert "sink = p;" not in _forward(src)


def test_a_word_read_moved_to_the_caller_keeps_its_recorded_access():
    """The argument that replaces a callee's read is that read, with what its nodes record."""
    prelude = "typedef unsigned char uint8_t; typedef unsigned short uint16_t; uint8_t R0[2];"
    parsed = c_parser.CParser().parse(
        prelude
        + "uint16_t sink; static void leaf(int i) {"
        + f"if (i) {{ uint16_t d = {WORD}; sink = d; }}"
        + f"else {{ uint16_t e = {WORD}; sink = e + 1; }} }}"
        + "void a(void) { leaf(1); }"
    )
    marks = set()
    for n in q.walk(parsed):
        if isinstance(n, c_ast.ArrayRef):
            n.coord = object()
            marks.add(n.coord)
    pointers.propagate([n for n in parsed.ext if isinstance(n, c_ast.FuncDef)], {"R0"}, {"voice"})
    calls = [n for n in q.walk(parsed) if isinstance(n, c_ast.FuncCall)]
    refs = [n for n in q.walk(parsed) if isinstance(n, c_ast.ArrayRef)]
    assert [len(q.arguments(c)) for c in calls] == [2] and len(refs) == 2
    assert all(n.coord in marks for n in refs)
