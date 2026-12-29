"""Table identity follows copies, calls and recursive forwarding."""

import pytest
from pycparser import CParser
from wayward_eagle.c import text
from deity_informant.cgen import cnodes as cn, exprs, reader, semantic


def plan(statements):
    defs = """
    int step(int p, int i) {
        if (i) return step(p, i-1);
        return data_at(bytes, i + p);
    }
    """
    nodes = CParser().parse(defs + "void play(int i) {" + statements + "}").ext
    result, rows = semantic.recover(nodes, {"play"})
    return text(result[0]), rows["tables"]


def test_recursive_copy():
    src, (row,) = plan("int a = word(song,i); int b = a; step(b,i);")
    assert row["table"] == "song"
    assert "sequence_at(bytes, p, i)" in src


@pytest.mark.parametrize(
    "extra", ["a++;", "a += i;", "step(i,i);", "step(word(other,i),i);", "touch(&a);"]
)
def test_conflict(extra):
    src, (row,) = plan("int a = word(song,i);" + extra + "step(a,i);")
    assert not row["recovered"] and "data_at(bytes, i + p)" in src


def test_direct_and_cursor():
    _, rows = plan("""
        int base = word(song,i);
        step(base,i);
        i = data_at(bytes,base+i) ? i : 0;
        use(data_at(bytes,word_at(other,i)+i));
        use(data_at(bytes,base+word(other,i)));
        use(data_at(bytes,i));
    """)
    assert [r["table"] for r in rows] == ["song", "song", "other", None]
    assert rows[-1]["reason"] == "ambiguous"


def test_reader():
    src = "x = word_join(sequence_at(o, a, i), h);\ny = cursor_next(o, a, i + 1, 0, 0);"
    result = reader.Lift(src, {"words": {}}).bytewise
    assert result.count("o_ORG") == 2
    assert "<< 8" in result and "? (0) :" in result
    assert result.count("\n") == 1


def test_fragmented_base():
    src = """
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    int play(uint8_t i) {
        uint8_t low = lo[i];
        if (!i) return 0;
        uint8_t high = hi[i];
        uint16_t base = ((uint16_t)high << 8) | low;
        return data_at(bytes, base + i);
    }
    """
    result, rows = semantic.recover(CParser().parse(src).ext, {"play"})
    assert rows["tables"][0]["table"] == ("lo", "hi")
    assert "sequence_at(bytes, base, i)" in text(result[-1])


def test_sources_at_each_use():
    _, rows = plan("""
        int p = 0;
        use(data_at(bytes, p+i));
        p = word(first, i);
        use(data_at(bytes, p+i));
        int saved = p;
        p = word(second, i);
        use(data_at(bytes, p+i));
        step(saved, i);
        saved = 0;
    """)
    assert [row["table"] for row in rows] == ["first", None, "first", "second"]


@pytest.mark.parametrize(
    "assign, expected",
    [
        ("if (i) p = word(song,i); else p = word(song,0);", "song"),
        ("if (i) p = word(song,i);", None),
        ("if (i) p = word(song,i); else p = word(other,i);", None),
        ("p = word(song,i); while (i--) { step(p,i); p = 0; }", None),
        ("p = word(song,i); if (i) { int p = 0; step(p,i); }", None),
        ("p = word(song,i); if (i) p++;", None),
        ("p = word(song,i); if (i) touch(&p);", None),
        ("p = word(song,i); if (i) use((p = 0, p));", None),
    ],
)
def test_sources_on_all_paths(assign, expected):
    _, (row,) = plan("int p = 0;" + assign + "step(p,i);")
    assert row["table"] == expected


def test_loop_carried_recursive_forwarding():
    src, (row,) = plan("""
        int p = word(song, i);
        while (i > 1) {
            int next = p;
            p = next;
            i--;
        }
        step(p, i);
        p = word(other, i);
    """)
    assert row["table"] == "song"
    assert "sequence_at(bytes, p, i)" in src


@pytest.mark.parametrize("decl", ["volatile int", "static int", "unsigned char"])
def test_untracked_storage(decl):
    _, (row,) = plan(f"{decl} p = word(song,i); step(p,i);")
    assert not row["recovered"]


def test_uninitialized_path():
    _, (row,) = plan("int p; if (i) p = word(song, i); step(p,i);")
    assert not row["recovered"]


@pytest.mark.parametrize(
    "low_width, high_width, joined", [(8, 8, True), (16, 8, False), (8, 16, False)]
)
def test_computed_address_requires_disjoint_bytes(low_width, high_width, joined):
    fn = (
        CParser()
        .parse("int play(int a, int b, int i) { int p = 0; return data_at(buf, p+i); }")
        .ext[0]
    )
    up = exprs.binary("<<", exprs.var("b", high_width), exprs.lit(8, 8), 16)
    word = exprs.binary("|", up, exprs.var("a", low_width), 16)
    fn.body.block_items[0].init = cn.marked(word.node, 0)
    (result,), rows = semantic.recover([fn], {"play"})
    assert len(rows["words"]) == 1
    row = rows["words"][0]
    (access,) = rows["tables"]
    assert row["computed"] == row["recovered"] == access["recovered"] == joined
    assert row["pair_rejection"] == "missing array origin"
    if joined:
        assert access["kind"] == "computed"
        assert "word_join(a, b)" in text(result)
        assert "indexed_at(buf, p, i)" in text(result)
    else:
        assert "data_at(buf, p + i)" in text(result)


def test_relocated_store_keeps_offset():
    fn = CParser().parse("void play(int i) { data_at(o, (base + 3) + i) = 7; }").ext[0]
    address = fn.body.block_items[0].lvalue.args.exprs[1]
    cn.prov(address.left).word_kind = "relocated"
    (result,), rows = semantic.recover([fn], {"play"})
    assert rows["tables"][0]["kind"] == "relocated"
    assert "indexed_at(o, base + 3, i) = 7" in text(result)
    expanded = reader.Lift(text(result), {"words": {}}).bytewise
    assert "o_ORG" in expanded and "base + 3" in expanded and "] = 7" in expanded


def test_spelling_is_not_address_evidence():
    _, rows = plan("step(W_0,i);")
    assert not rows[0]["recovered"]


@pytest.mark.parametrize("value", ["base + i", "i + base", "(base + i) + 4"])
def test_displaced_base_across_a_call(value):
    src = f"""
    int step(int p, int i) {{ return data_at(bytes, p + i); }}
    void play(int i) {{ int p = {value}; step(p, i); }}
    """
    nodes = CParser().parse(src).ext
    for node in cn.walk(nodes[1]):
        if getattr(node, "name", None) == "base":
            cn.prov(node).word_kind = "fixed"
    result, rows = semantic.recover(nodes, {"play"})
    assert rows["tables"][0]["kind"] == "displaced"
    assert "indexed_at(bytes, p, i)" in text(result[0])


@pytest.mark.parametrize(
    "page,width,known", [(0x1000, 8, True), (0x1001, 8, False), (0x1000, 16, False)]
)
def test_page_address(page, width, known):
    fn = CParser().parse("int play(int i) { return data_at(o, base+i); }").ext[0]
    addr = fn.body.block_items[0].expr.args.exprs[1]
    addr.left = exprs.binary("|", exprs.var("lo", width), exprs.lit(page, 16), 16).node
    (out,), rows = semantic.recover([fn], {"play"})
    assert rows["tables"][0]["recovered"] == known
    assert ("indexed_at(" in text(out)) == known


def _helper_pair(*, before="", between="", after="", second="", exposed=False):
    src = f"""
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    static uint8_t step(uint8_t low, uint8_t high, uint8_t pos) {{
        {before}
        uint16_t base = ((uint16_t)high << 8) | low;
        return data_at(bytes, base + pos);
    }}
    uint8_t play(uint8_t i, uint8_t j) {{
        uint8_t a = lo[i];
        {between}
        uint8_t b = hi[i];
        {after}
        return step(a, b, j);
    }}
    """
    entries = {"play"}
    if exposed:
        entries.add("step")
    if second:
        src += f"uint8_t other(uint8_t j) {{ {second} }}"
        entries.add("other")
    result, rows = semantic.recover(CParser().parse(src).ext, entries)
    (access,) = rows["tables"]
    return text(result[2]), access


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"before": "if (pos) return step(low, high, pos - 1);"},
        {"second": "uint8_t x = lo[j]; uint8_t y = hi[j]; return step(x, y, 0);"},
    ],
)
def test_helper_byte_pair(options):
    code, row = _helper_pair(**options)
    assert row["table"] == ("lo", "hi") and row["recovered"]
    assert "sequence_at(bytes, base, pos)" in code


@pytest.mark.parametrize(
    "options",
    [
        {"second": "uint8_t x = lo[j]; uint8_t y = alt[j]; return step(x, y, 0);"},
        {"second": "uint8_t x = lo[j]; uint8_t y = hi[j]; return step(y, x, 0);"},
        {"second": "uint8_t x = lo[j]; uint8_t y = hi[j + 1]; return step(x, y, 0);"},
        {"before": "if (pos) return step(high, low, pos - 1);"},
        {"before": "if (pos) high = 0;"},
        {"before": "touch(&low);"},
        {"between": "++i;"},
        {"after": "if (j) a++;"},
        {"after": "touch(&b);"},
        {"exposed": True},
        {"after": "register_callback(step);"},
        {"after": "if (j) return step(b, a, j);"},
        {"after": "if (j) return step(a, a, j);"},
    ],
)
def test_helper_byte_pair_requires_consensus(options):
    code, row = _helper_pair(**options)
    assert not row["recovered"] and row["table"] is None
    assert "data_at(bytes, base + pos)" in code


@pytest.mark.parametrize("args", ["lo[i], hi[i]", "low_cell, high_cell"])
def test_pair_through_forwarding_and_saved_arguments(args):
    src = f"""
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    static uint8_t get(uint8_t hi_arg, uint8_t lo_arg) {{
        uint8_t saved = lo_arg;
        lo_arg = 0;
        return data_at(bytes, (((uint16_t)hi_arg << 8) | saved) + 1);
    }}
    static uint8_t forward(uint8_t a, uint8_t b) {{ return get(b, a); }}
    uint8_t play(uint8_t i) {{ return forward({args}); }}
    """
    pair = ("low_cell", "high_cell")
    nodes, rows = semantic.recover(CParser().parse(src).ext, {"play"}, {pair})
    expected = ("lo", "hi") if "[" in args else pair
    assert rows["tables"][0]["table"] == expected
    assert "sequence_at(bytes, word_join(saved, hi_arg), 1)" in text(nodes[2])


@pytest.mark.parametrize(
    "first,second,index,expected",
    [
        ("lo[x]", "hi[i]", "i", ("lo", "hi")),
        ("tbl[2+x]", "tbl[3+i]", "i", ("tbl", "tbl")),
        ("tbl[2+x]", "tbl[4+i]", "i", None),
        ("lo[x]", "hi[i]", "j", None),
        ("lo[x]", "hi[i]", "i+1", None),
        ("lo[x]", "hi[i+1]", "i", None),
        ("lo[x]", "hi[i]", "i++", None),
    ],
)
def test_mixed_argument_and_local_load(first, second, index, expected):
    nodes = CParser().parse(f"""
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    static int step(uint8_t x, uint8_t b) {{
        uint8_t a = {first};
        return data_at(buf, (((uint16_t)b << 8) | a) + 1);
    }}
    int play(uint8_t i,uint8_t j) {{
        uint8_t v = {second};
        return step({index},v);
    }}
    """).ext
    _, rows = semantic.recover(nodes, {"play"})
    assert rows["tables"][0]["table"] == expected


def test_mixed_low_argument():
    nodes = CParser().parse("""
    typedef unsigned char uint8_t;
    typedef unsigned short uint16_t;
    static int step(uint8_t a, uint8_t x) {
        uint8_t b = buf[x+1];
        return data_at(obj, (((uint16_t)b << 8) | a) + 1);
    }
    int play(uint8_t i) { uint8_t v = buf[i]; return step(v,i); }
    """).ext
    _, rows = semantic.recover(nodes, {"play"})
    assert rows["tables"][0]["table"] == ("buf", "buf")
