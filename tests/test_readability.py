"""Structural evidence from synthetic generated and hand-written C."""

import pytest

from deity_informant.smc.structure import analyze


def test_io_roles_and_operands():
    counts = analyze("""
        #define PORT 0x1234u
        void transfer(uint8_t i) {
            io_read(42);
            (void)(io_read(PORT));
            io_bus_read((PORT + i) & 0x12ffu);
            io_bus_write(42, i+1);
            io_write(PORT+i, io_read(PORT));
        }
    """)
    assert counts["c_io_addresses"] == 6
    assert counts["c_io_reads"] == 3
    assert counts["c_discarded_io_reads"] == counts["c_named_io_reads"] == 2
    assert counts["c_io_bus_reads"] == counts["c_named_io_bus_reads"] == 1
    assert counts["c_io_bus_writes"] == 1
    assert counts["c_named_io_bus_writes"] == 0
    assert counts["c_io_writes"] == counts["c_named_io_writes"] == 1
    assert counts["c_io_address_ops"] == 3
    assert counts["c_max_io_address_ops"] == 2


def test_temp_definitions_and_helper_fan_in():
    functions = [
        "static int one(int x) { return x; }",
        "static int repeated(void) { return 4; }",
        "static int shared(void) { return repeated()+repeated(); }",
        "int alt(void) { return shared(); }",
        """int entry(void) {
            uint8_t mlir_v0, mlir_v1 = shared();
            mlir_v0 = one(mlir_v1);
            ++mlir_v0;
            mlir_v0 -= 4;
            { uint8_t mlir_v0 = 5; consume(mlir_v0); }
            return mlir_v0;
        }""",
    ]
    source = "/* λ */\n" + "\n".join(functions) + "\n"
    counts = analyze(source)
    assert counts["c_source_bytes"] == len(source.encode())
    assert counts["c_function_bytes"] == sum(map(len, functions))
    assert counts["c_helper_functions"] == 3
    assert counts["c_single_caller_helpers"] == 2
    assert counts["c_single_call_helpers"] == 1
    assert counts["c_temporaries"] == 3
    assert counts["c_temp_definitions"] == 5
    assert counts["c_reused_temporaries"] == 1
    assert counts["c_temp_redefinitions"] == 2
    assert counts["c_max_temp_definitions"] == 3


def test_storage_access_roles():
    counts = analyze("""
        void emit(int i, Record *r) {
            io_data_1234[i] = state.memory_3[i];
            r->control = voices[i].attack + pair.field0;
        }
    """)
    assert counts["c_array_accesses"] == 3
    assert counts["c_generic_array_accesses"] == 2
    assert counts["c_io_data_accesses"] == 1
    assert counts["c_field_accesses"] == 4
    assert counts["c_named_field_accesses"] == 2


def test_redundancy_respects_width_and_boolean_context():
    counts = analyze("""
        int compare(uint8_t x, uint16_t y, bool flag) {
            x = (uint8_t)x;
            y = (uint16_t)(uint16_t)x;
            if ((x & 128u) != 0u) x &= 255u;
            if (flag == 1) return y & 255;
            return ((y & 7u) & 15u) + ((x & 128u) != 0u);
        }
    """)
    assert counts["c_casts"] == 3
    assert counts["c_redundant_casts"] == 2
    assert counts["c_masks"] == 6
    assert counts["c_redundant_masks"] == 2
    assert counts["c_redundant_flag_tests"] == 2
    assert counts["c_expressions"] > counts["c_masks"] + counts["c_casts"]


def test_word_continuity():
    split = analyze("""
        static uint16_t pack(uint8_t hi, uint8_t lo) {
            return ((unsigned)hi << 8) | lo;
        }
        void f(uint8_t lo, uint8_t hi, uint16_t step, int n) {
            while (n--) {
                uint16_t sum = pack(hi, lo) + step;
                hi = sum >> 8;
                lo = (uint8_t)sum;
            }
        }
    """)
    intact = analyze("""
        void f(uint16_t word, uint16_t step, int n) {
            while (n--) word += step;
            send((uint8_t)word, word >> 8);
        }
    """)
    assert split["c_word_arithmetic"] == intact["c_word_arithmetic"] == 1
    assert split["c_word_locals"] == 1
    assert split["c_word_join_calls"] == 0
    for name in ("word_joins", "word_splits", "word_rejoins", "loop_word_rejoins"):
        assert split["c_" + name] == 1
        assert intact["c_" + name] == 0


@pytest.mark.parametrize(
    "middle,splits,rejoins",
    [
        ("lo = x & 255; hi = x >> 8;", 1, 1),
        ("lo = x; hi = x >> 8; ++lo;", 1, 0),
        ("lo = x; hi = y >> 8;", 0, 0),
        ("lo = x; ++x; hi = x >> 8;", 0, 0),
        ("if (x) lo = x; else hi = x >> 8;", 0, 0),
        ("if (x) {lo = x; hi = x >> 8;} else return 0;", 1, 1),
    ],
)
def test_lane_identity_and_reachability(middle, splits, rejoins):
    counts = analyze(f"""
        uint16_t combine(uint16_t x, uint16_t y) {{
            uint8_t lo = 0, hi = 0;
            {middle}
            return lo | ((uint16_t)hi << 8);
        }}
    """)
    assert counts["c_word_joins"] == 1
    assert counts["c_word_splits"] == splits
    assert counts["c_word_rejoins"] == rejoins
    assert not counts["c_loop_word_rejoins"]


def test_legacy_source_with_header_macros():
    source = """
        #include "lift.h"
        #define REGISTER(k) (0xB000 + 3 * (k))
        CGEN_STORAGE
        uint8_t counter = INITIAL;
        void init(void) { CGEN_IO_INIT }
        void play(void) { io_write(REGISTER(counter), 1); }
    """
    counts = analyze(source)
    assert counts["c_named_io_writes"] == 1
    assert counts["c_functions"] == 2
    assert counts["c_source_bytes"] == len(source)
    with pytest.raises(ValueError, match="syntax"):
        analyze(source + "void invalid( {")


def test_carry_requires_matching_unsigned_sum():
    counts = analyze("""
        bool f(uint16_t x, uint8_t y) {
            uint16_t a = (unsigned)x + y;
            bool carry = a < x;
            uint8_t b = y + 1;
            carry |= y > b;
            ++x;
            return carry || a < x || b < x;
        }
    """)
    assert counts["c_byte_carry_tests"] == counts["c_word_carry_tests"] == 1


def test_unnamed_fields_and_named_loads():
    counts = analyze("""
        int f(int i) {
            int mlir_load_control = ram.records_a120[i].control;
            return mlir_load_control | ram.records_a120[i].byte_1;
        }
    """)
    assert counts["c_temporaries"] == counts["c_named_loads"] == 1
    assert counts["c_field_accesses"] == 4
    assert counts["c_named_field_accesses"] == 1


def test_source_growth_due_to_names():
    program = "void f(void) { int a = 0; use(a); }"
    short = analyze(program)
    long = analyze(program.replace("a", "argument"))
    assert long["c_body_tokens"] == short["c_body_tokens"]
    assert long["c_identifier_bytes"] - short["c_identifier_bytes"] == 14


def test_masked_high_byte_and_loop_updates():
    counts = analyze("""
        uint16_t visit(uint16_t x, uint16_t y, uint8_t k) {
            uint8_t lo = x;
            uint8_t hi = (x >> 8) & 0x0fu;
            do {
                x = x >> 1;
                y <<= 1;
                x = y >> 2;
            } while (--k);
            x >>= 2;
            return lo | ((uint16_t)hi << 8);
        }
    """)
    assert counts["c_word_splits"] == counts["c_masked_word_splits"] == 1
    assert counts["c_word_rejoins"] == 1
    assert counts["c_in_place_loop_shifts"] == 2


def test_anonymous_storage_and_scoped_variables():
    counts = analyze("""
        #define literal_0100 (mlir_state.memory_0)
        #define pitch (mlir_state.memory_1)
        int f(int mlir_arg4, int voice) {
            int mlir_v1 = literal_0100, mlir_load_byte_7 = pitch;
            int mlir_load_memory_8 = 2, mlir_load_control = 1;
            { int mlir_v1 = voice; use(mlir_v1); }
            int sid_v_ctrl = mlir_load_control;
            return mlir_arg4 + sid_v_ctrl;
        }
    """)
    assert counts["c_temporaries"] == counts["c_locals"] == 6
    assert counts["c_anonymous_locals"] == 4
    assert counts["c_named_loads"] == 1
    assert counts["c_anonymous_parameters"] == counts["c_anonymous_state_views"] == 1
    assert counts["c_parameters"] == counts["c_state_views"] == 2


def test_ordered_accessor_requires_two_writes_and_word_parameter():
    counts = analyze("""
        #define PORT(i) (0x1200u + 2u * (i))
        static void write_pitch_hi_lo(int i, uint16_t pitch) {
            io_write(PORT(i), pitch >> 8);
            io_write(PORT(i) + 1, pitch);
        }
        static void write_fake_lo_hi(uint16_t x) { io_write(PORT(0), x); }
        void run(void) { write_pitch_hi_lo(1, 300); write_fake_lo_hi(1); }
    """)
    assert counts["c_indexed_io_addresses"] == 2
    assert counts["c_ordered_word_write_calls"] == 1


def test_register_provenance_separate_from_role_and_ordinal():
    counts = analyze("""
        int f(int voice) {
            int reg_a_5021 = voice, reg_x_512a_1 = voice;
            int mlir_v1 = reg_a_5021 + reg_x_512a_1;
            int pitch = mlir_v1;
            return pitch;
        }
    """)
    assert counts["c_locals"] == 4
    assert counts["c_register_locals"] == 2
    assert counts["c_anonymous_locals"] == 1


def test_scalar_globals_count_objects_with_and_without_views():
    member = {"mutable": True, "kind": "field", "backing": "mlir_state", "bytes": 1}
    storage = {
        "mlir_state": dict(member, kind="struct", bytes=6),
        "memory_0": dict(member, roles=["literal_store"]),
        "memory_1": member,
        "memory_2": member,
        "volume": member,
        "memory_3": dict(member, bytes=2),
        "memory_4": dict(member, mutable=False, backing="memory_4"),
        "memory_5": dict(member, kind="scalar", backing="memory_5"),
    }
    source = """
        #define global_abcd (mlir_state.memory_0)
        #define phase (mlir_state.memory_1)
        #define phase_copy (mlir_state.memory_1)
        #define offset (mlir_state.memory_2 + 1)
        #define global_4444 (memory_4)
        #define global_5555 (memory_5)
        void play(void) {
            global_abcd = 1;
            global_abcd = phase;
            mlir_state.memory_2 = mlir_state.volume;
            global_5555 = global_4444;
        }
    """
    counts = analyze(source, storage=storage)
    assert counts["c_scalar_globals"] == 5
    assert counts["c_unresolved_scalar_globals"] == 3
    assert counts["c_address_only_globals"] == 2
    assert analyze(source, storage={})["c_scalar_globals"] == 0
    assert "c_scalar_globals" not in analyze(source)


def test_smc_storage_uses_exact_bytes_and_whole_object_names():
    member = {"kind": "field", "mutable": True, "backing": "mlir_state", "bytes": 1}
    storage = {
        "mlir_state": dict(member, kind="struct", address=None, bytes=20),
        "memory_0": dict(member, address=10, bytes=3, addresses=[10, 13, 18]),
        "memory_1": dict(member, address=11, bytes=8, access_runs=[[11, 15]], padding=[[13, 14]]),
        "memory_2": dict(member, address=15),
        "memory_3": dict(member, address=16, mutable=False, backing="memory_3"),
        "memory_4": dict(member, address=17, access_runs=[]),
        "memory_5": dict(member, address=19, bytes=2, runs=[[20, 21]]),
    }
    source = """
        #define shifted (mlir_state.memory_0 + 1)
        #define opcode (mlir_state.memory_2)
        #define table_0010 (memory_3)
        #define operands (mlir_state.memory_1)
        void play(int i) {
            mlir_state.memory_0[i] = opcode;
            operands[i] = table_0010;
            opcode = mlir_state.memory_5[i];
        }
    """
    fetches = {a: (1, 2) for a in range(10, 21)}
    counts = analyze(source, storage=storage, fetches=fetches)
    assert counts["c_stored_smc_bytes"] == 8
    assert counts["c_scalar_smc_bytes"] == 2
    assert counts["c_unresolved_smc_bytes"] == 5
    assert counts["c_unresolved_scalar_smc_bytes"] == 1
    assert counts["c_unrepresented_smc_bytes"] == 3
    assert counts["c_scalar_globals"] == 2
    assert "c_stored_smc_bytes" not in analyze(source, storage=storage)


def test_smc_counts_copies_but_only_absent_addresses_are_unrepresented():
    row = {"kind": "scalar", "mutable": True, "bytes": 1, "address": 20}
    storage = {key: dict(row, backing=key) for key in ("memory_1", "pitch")}
    counts = analyze("", storage=storage, fetches={20, 21})
    assert counts["c_stored_smc_bytes"] == 2
    assert counts["c_unresolved_smc_bytes"] == 1
    assert counts["c_unrepresented_smc_bytes"] == 1
