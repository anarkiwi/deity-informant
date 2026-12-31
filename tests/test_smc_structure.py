"""Statement graphs and syntax of emitted C."""

import sys

import pytest

from deity_informant.smc.structure import analyze, guard_lines


def test_flow():
    counts = analyze("""
        void f(int x) {
            do { if(x) break; x++; } while (0);
            for (int i = 0; i < x; ++i) {
                switch (i) {
                    case 1: case 2: continue;
                    case 3: x--; break;
                    default: goto done;
                }
            }
            do { x--; } while (x != 32u);
            done: return;
        }
    """)
    assert counts["c_loops"] == counts["c_natural_loop_headers"] == 2
    assert counts["c_forward_blocks"] == counts["c_counted_for"] == 1
    assert counts["c_literal_tests"] == counts["c_switch_loops"] == 1
    assert counts["c_return_gotos"] == counts["c_shared_target_gotos"] == 1
    assert counts["c_cyclomatic"] == 7
    assert counts["c_max_nesting"] == 2


def test_multi_entry():
    counts = analyze("""
        void f(int x) {
            if(x) goto a;
            b: x--; if(x) goto a; return;
            a: x++; goto b;
        }
        void g(int x) {
            a: if(x--) goto a;
            trap(2); goto a;
        }
    """)
    assert counts["c_gotos"] == 5
    assert counts["c_backward_gotos"] == 3
    assert counts["c_forward_gotos"] == 2
    assert counts["c_irreducible_regions"] == 1
    assert counts["c_irreducible_gotos"] == 2
    assert counts["c_unreachable_gotos"] == 1
    assert counts["c_natural_loop_headers"] == 1


def test_traps_and_expressions():
    counts = analyze("""
        #include "lift.h"
        uint8_t a[256];
        void f(void) {
            uint16_t x, y;
            /* if (x) goto here; */
            x = word_join_0(1, 2);
            if ((x & 4u)) trap(1);
            else if (x > 255 && y) trap(2);
            a[(uint8_t)x] = y ? (uint16_t)(x >> 8) : word_join(x, y);
        }
    """)
    assert counts["c_parameters"] == 0
    assert counts["c_locals"] == 2
    assert counts["c_statements"] == 6
    assert counts["c_ifs"] == counts["c_trap_branches"] == 2
    assert counts["c_gotos"] == 0
    assert counts["c_word_join_calls"] == 2
    assert counts["c_ternaries"] == counts["c_byte_limits"] == 1
    assert counts["c_mask_branches"] == counts["c_bit_tests"] == 1
    assert counts["c_byte_shifts"] == counts["c_wrapped_indices"] == 1
    assert counts["c_casts"] == 2
    assert counts["c_max_expression_depth"] == 4
    assert counts["c_cyclomatic"] == 5


def test_duplicates():
    counts = analyze("""
        void f(int x) { if(x) { a(x, 4); } }
        void g(int x) { if (x) { a(x, 4); /* copy */ } }
        void h(int y) { if(y) { a(y, 5); } }
        void k(int y) { if(y) { b(y, 5); } }
    """)
    assert counts["c_functions"] == counts["c_parameters"] == 4
    assert counts["c_max_parameters"] == 1
    assert counts["c_max_statements"] == 2
    assert counts["c_duplicate_functions"] == counts["c_duplicate_blocks"] == 1
    assert counts["c_specialized_functions"] == 2


def test_no_false_cycles():
    counts = analyze("""
        void f(int x) {
            for(;;) {
                switch(x) { case 0: x++; }
                return;
            }
        }
        void g(void) {while (0) { continue; }}
    """)
    assert counts["c_loops"] == 2
    assert counts["c_natural_loop_headers"] == 0
    with pytest.raises(ValueError, match="syntax"):
        analyze("void f() {")


def test_guard_lines():
    code = """void f(int x) {
        if (x) { /* guard */ trap(1); }
        if (x) return; else {trap(2);}
        if (x) {
            if (x > 3) trap(3);
        }
        if (x) { x++; trap(4); }
    }"""
    assert guard_lines(code) == {2, 3, 5}
    assert analyze(code)["c_trap_branches"] == 3


def test_deep_branches():
    n = sys.getrecursionlimit() + 1
    code = "void f(int x) {" + "if(x) goto end; else " * n + "return; end:return;}"
    counts = analyze(code)
    assert counts["c_shared_target_gotos"] == counts["c_max_nesting"] == n


def test_named_operands_and_countdown():
    counts = analyze("""
        #define MODE 0xd418u
        #define DATA 0xd400u
        #define counter (state[0])
        void f(void) {
            for (uint8_t i = 3; i-- > 0u;) {
                io_write(DATA + i, io_read(MODE));
                io_write(counter, MODE);
                io_write(54272u, DATA);
            }
        }
    """)
    assert counts["c_counted_for"] == counts["c_updates"] == 1
    assert counts["c_io_writes"] == 3
    assert counts["c_named_io_writes"] == counts["c_named_io_reads"] == 1
