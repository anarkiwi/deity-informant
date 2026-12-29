"""Construct provenance (docs/folds.md, *Constructs*) on routines of a few instructions."""

import json
from types import SimpleNamespace

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_certified import proof
from deity_informant import cgen
from deity_informant.cgen import constructs

#: Play counts its own immediate operand up, and stores to a device only on a flag no run sets.
COUNT = """
entry:
op:     LDA #$05
        STA $C010
        CLC
        ADC #$01
st:     STA op+1
        LDA flag
br:     BEQ skip
arm:    STA $C011
skip:   RTS
flag:   .byte 0
end:
"""


def lifted(prefix, tmp_path, src=COUNT):
    """``(labels, c, info, sidecar)`` of ``src`` translated with its run facts."""
    img, labels, loaded = T.assemble(src)
    facts = proof(img, labels, ("entry",))
    path = tmp_path / "count.info.json"
    c, _, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        (),
        loaded=loaded,
        prefix=prefix,
        proof=facts,
        info_path=path,
    )
    side = json.loads(constructs.sidecar(path).read_text(encoding="utf-8"))
    return labels, c, info, side


def test_the_operand_variable_resolves_to_its_store(prefix, tmp_path):
    """The immediate operand play stores into is a variable from the facts: its store's
    access, and the lines that name it."""
    labels, c, info, side = lifted(prefix, tmp_path)
    assert side["schema"] == constructs.SCHEMA
    assert side["constructs"] == info["provenance"]["constructs"]
    (var,) = [r for r in side["constructs"] if r["addrs"] == [labels["op"] + 1]]
    assert var["construct"] == "variable" and var["from"] == "facts"
    assert {"kind": "access", "pc": labels["st"], "store": True, "addr": labels["op"] + 1} in var[
        "facts"
    ]
    assert var["function"] == "entry"
    text = c.splitlines()
    assert var["lines"] and all(var["c"] in text[n - 1] for n in var["lines"])


def test_a_deopt_resolves_to_the_edge_no_run_takes(prefix, tmp_path):
    """The store no run makes is a deopt from its branch: the record names the untaken edge."""
    labels, c, _, side = lifted(prefix, tmp_path)
    (deopt,) = [r for r in side["constructs"] if r["construct"] == "deopt"]
    assert deopt["rule"] == "unrun" and deopt["edge"] == [labels["br"], labels["arm"]]
    assert deopt["from"] == "facts"
    assert deopt["facts"] == [
        {"kind": "edge", "pc": labels["br"], "to": labels["arm"], "taken": False}
    ]
    (n,) = deopt["lines"]
    assert f"trap({deopt['trap']})" in c.splitlines()[n - 1]


def test_functions_span_their_lines():
    """Each function's lines run from its definition to its closing brace; a statement is no
    function."""
    c = (
        "int x;\nvoid f(void) {\n  x = 1;\n}\nstatic void g(uint8_t v) { (void)v; }\n"
        "if (x) {\n}\nwhile (x) {\n}\n"
    )
    assert constructs.functions(c) == {"f": (2, 4), "g": (5, 5)}


def test_the_sidecar_sits_beside_the_info():
    """``X.info.json`` and ``X.json`` both have ``X.prov.json`` beside them."""
    for name in ("a.b.info.json", "a.b.json"):
        assert constructs.sidecar(f"d/{name}").as_posix() == "d/a.b.prov.json"


def test_an_object_check_names_its_range():
    """A guard checking an object gives its range, not an address."""
    t = {"kind": "zone", "pc": 5, "guards": [{"at": 5, "addr": [16, 31], "seen": None}]}
    traps = constructs._traps(  # pylint: disable=protected-access
        {"trap_info": {"3": t}}, None, {}, constructs._lines("trap(3);\n")
    )
    assert len(traps) == 1
    rec = traps[0]
    assert (rec["addrs"], rec["ranges"], rec["lines"]) == ([], [[16, 31]], [1])


def test_every_variable_and_goto_has_a_record(prefix):
    """With no facts the nested loops' goto comes from the instructions alone, on a line of its
    function, and every variable has a record."""
    img, labels, loaded = T.assemble(T.EXITS)
    c, _, info = cgen.translate(
        img, [(labels["entry"], "entry")], [T.W.IO], (), loaded=loaded, prefix=prefix
    )
    recs = info["provenance"]["constructs"]
    gotos = [r for r in recs if r["construct"] == "goto"]
    assert len(gotos) == len(info["provenance"]["gotos"]) == 1
    text = c.splitlines()
    for g in gotos:
        assert g["from"] == "instruction" and g["function"] == "entry"
        assert g["lines"] and all("goto" in text[n - 1] for n in g["lines"])
    named = {r["c"] for r in recs if r["construct"] == "variable"}
    assert named == set(info["state"]["vars"])


def test_load_sites(prefix, tmp_path):
    """Two reads of one table retain their own PC and their own set of addresses."""
    labels, c, _, side = lifted(
        prefix,
        tmp_path,
        """
entry:  LDX cnt
first:  LDA tab,X
port:   STA $C000
        INX
second: LDA tab,X
        STA $C001
        TXA
        AND #$03
update: STA cnt
save:   STA tab,X
        RTS
cnt:    .byte 0
tab:    .byte 7,1,3,6,9
end:
""",
    )
    reads = [r for r in side["constructs"] if r["construct"] == "table-read"]
    assert len(reads) == 2
    for offset, label in enumerate(("first", "second")):
        (r,) = [r for r in reads if r["pcs"] == [labels[label]]]
        assert r["addrs"] == list(range(labels["tab"] + offset, labels["tab"] + offset + 4))
        assert r["exact_runs"] == [[labels["tab"] + offset, labels["tab"] + offset + 3]]
        assert c.splitlines()[r["lines"][0] - 1][r["column"] - 1 :].startswith(r["c"] + "[")
    (counter,) = [
        r
        for r in side["constructs"]
        if r["construct"] == "variable" and r["addrs"] == [labels["cnt"]]
    ]
    assert counter["facts"] == [
        {"kind": "access", "pc": labels["entry"], "store": False, "addr": labels["cnt"]},
        {"kind": "access", "pc": labels["update"], "store": True, "addr": labels["cnt"]},
    ]
    for label, kind, lo, hi in [
        ("port", "io-write", 0xC000, 0xC000),
        ("save", "table-write", labels["tab"] + 1, labels["tab"] + 4),
    ]:
        (rec,) = [
            r for r in side["constructs"] if r["pcs"] == [labels[label]] and r["construct"] == kind
        ]
        assert rec["exact_runs"] == [[lo, hi]]
        assert rec["facts"] == [
            {"kind": "access", "pc": labels[label], "store": True, "addr": addr}
            for addr in range(lo, hi + 1)
        ]
        assert c.splitlines()[rec["lines"][0] - 1][rec["column"] - 1 :].startswith(rec["c"])


def test_subscript_alignment():
    """Keep nested references distinct, excluding comments, literals and untagged reads."""

    text = """/* a[
0] */ const char *s = "a[0]";
void run(void) { a[0] = a[a[1]]; } // a[2]
"""
    sites = {("run", "a"): [((), False), ((5,), False), ((6,), False)]}
    facts = SimpleNamespace(accesses={})
    reads = constructs.access_records(text, sites, facts, None, None)
    assert [(r["pcs"], r["lines"], r["column"]) for r in reads] == [([5], [3], 25), ([6], [3], 27)]
    assert not constructs.access_records(text.replace("a[1]", "a[a[1]]"), sites, facts, None, None)


def test_only_unique_certified_sites_have_exact_ranges():
    text = """void entry(void) { io_write(1, x[0]); y[0] = y[1]; z[0] = 2; }"""
    sites = {
        ("entry", "x"): [((7,), False)],
        ("entry", "y"): [((3, 4), True), ((7,), False)],
        ("entry", "z"): [((9,), True)],
        ("entry", "io_write"): [((5,), True)],
    }
    facts = SimpleNamespace(accesses={(7, False): {1}, (3, True): {8}, (9, True): {6, 2, 3}})
    facts.banks = None
    facts.slots = {(*key, 0): values for key, values in facts.accesses.items()}
    paths = SimpleNamespace(accesses={**facts.accesses, (9, True): {2, 3, 4, 6}, (5, True): {1}})
    recs = constructs.access_records(text, sites, paths, facts, {(9, True): [(2, 7)]})
    assert len(recs) == 5
    (write,) = [r for r in recs if "exact_runs" in r]
    assert write["pcs"] == [9] and write["exact_runs"] == [[2, 3], [6, 6]]
    assert write["addrs"] == [2, 3, 4, 6] and write["may_runs"] == [[2, 6]]

    facts.banks = {9: {1, 2}}
    assert not any(
        "exact_runs" in r for r in constructs.access_records(text, sites, paths, facts, {})
    )
    facts.banks = None
    facts.slots[9, True, 1] = {3}
    assert not any(
        "exact_runs" in r for r in constructs.access_records(text, sites, paths, facts, {})
    )


def test_wrapped_definition_owns_accesses():
    """Align each function separately even when it shares a base or has a prototype."""
    text = """#define W(x) { x; }
static void drive(uint8_t a,
                  uint8_t b);
static __attribute__((noinline))
void drive(uint8_t a,
           uint8_t b)
{
  if (a) {
    io_write(a, tab[b]); /* } */
  }
  log("}");
}
void other(void) { io_write(0, tab[1]); }
"""
    assert constructs.functions(text) == {"drive": (4, 12), "other": (13, 13)}
    sites = {
        ("drive", "tab"): [((7,), False)],
        ("drive", "io_write"): [((9,), True)],
        ("other", "tab"): [((11,), False)],
    }
    facts = SimpleNamespace(accesses={})
    records = constructs.access_records(text, sites, facts, None, None)
    assert [(r["function"], r["lines"], r["column"], r["pcs"]) for r in records] == [
        ("drive", [9], 17, [7]),
        ("drive", [9], 5, [9]),
        ("other", [13], 32, [11]),
    ]
    broken = text.replace("tab[b]", "tab[tab[b]]")
    records = constructs.access_records(broken, sites, facts, None, None)
    assert [r["pcs"] for r in records] == [[9], [11]]


def test_access_alignment_is_scoped_to_the_body():
    """Parameter declarators and neighboring definitions on a line are outside a body."""
    text = "void f(int x[]) { use(x[0]); } void g(void) { use(x[1]); }"
    sites = {("f", "x"): [((1,), False)], ("g", "x"): [((2,), False)]}
    records = constructs.access_records(text, sites, SimpleNamespace(accesses={}), None, None)
    assert [(r["pcs"], r["column"]) for r in records] == [
        ([1], text.index("x[0]") + 1),
        ([2], text.index("x[1]") + 1),
    ]
