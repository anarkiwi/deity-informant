"""Table identity follows copies, calls and recursive forwarding."""

import pytest
from pycparser import CParser
from wayward_eagle.c import text
from deity_informant.cgen import reader, semantic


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
