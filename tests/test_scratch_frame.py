"""Entry-owned scratch for recursive call paths."""

import ctypes
import subprocess

from pycparser import CParser

from deity_informant.cgen import cnodes as cn, frame, scratch


def test_crossing_only_in_recursive_component():
    def fn(*ops):
        return {"blocks": [{"ops": ops}]}

    cell = ["c", 42, 2]
    value = ["r", 0, 1]
    read = ["LOAD", value, [cell]]
    write = ["STORE", None, [cell, value]]

    def call(i):
        return ["CALL", None, [], i]

    funcs = [fn(write, call(1)), fn(call(2)), fn(call(0), call(3)), fn(read)]
    assert scratch.cyclic_scratch(funcs, {42}, {}) == {42}
    assert not scratch.cyclic_scratch(funcs, {42}, {41: 42})
    assert not scratch.cyclic_scratch(funcs, set(), {})
    funcs[3] = fn(write, read)
    assert not scratch.cyclic_scratch(funcs, {42}, {})
    funcs[2] = fn(call(3))
    funcs[3] = fn(read)
    assert not scratch.cyclic_scratch(funcs, {42}, {})


def test_frame_recursion_and_entry_abi(tmp_path):
    nodes = CParser().parse("""
        static unsigned read_byte(void);
        static unsigned recurse(unsigned n) {
            if (n) { saved += 1; return recurse(n - 1); }
            return read_byte();
        }
        static unsigned read_byte(void) { return saved; }
        unsigned run(unsigned n) { saved = n; return recurse(n); }
        unsigned other(void) { return 13; }
    """).ext
    nodes.insert(0, nodes[1].decl)
    frame.scope(nodes, {"run", "other"}, {"saved"})
    source = tmp_path / "scope.c"
    source.write_text("struct cgen_scratch { unsigned saved; };\n" + cn.render(nodes, [])[0])
    lib = tmp_path / "scope.so"
    subprocess.run(["gcc", "-shared", "-fPIC", "-Wall", "-Werror", "-o", lib, source], check=True)
    unit = ctypes.CDLL(str(lib))
    assert unit.run(5) == 10 and unit.run(2) == 4 and unit.other() == 13
