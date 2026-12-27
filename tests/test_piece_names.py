"""The names of the pieces wayward-eagle cuts a printed function into."""

from pycparser import c_parser

from deity_informant.cgen import statements

HEAD = "typedef unsigned char uint8_t;\nvoid io_write(int a, int v);\nint io_read(int a);\n"


def piece(src):
    """The function definition of C ``src`` (after :data:`HEAD`)."""
    return c_parser.CParser().parse(HEAD + src).ext[-1]


def test_a_piece_is_named_by_its_role():
    """A piece is its function's name and what it does: the first named register it writes
    or reads, else I/O, else a loop, else an exit code, a value or an update."""
    hw = {"TONE_MODE_VOL": None, "TONE_V_CTRL": None}
    cases = [
        (
            "static void f(void) { io_write(TONE_V_CTRL(1), 2); io_write(TONE_MODE_VOL, 1); }",
            "f_write_tone_mode_vol",
        ),
        ("static int f(void) { return io_read(TONE_V_CTRL(0)); }", "f_read_tone_v_ctrl"),
        ("static void f(void) { io_write(0xD400, 1); }", "f_write_io"),
        ("static int f(void) { return io_read(0xD400); }", "f_read_io"),
        ("static void f(uint8_t a) { while (a) { a = a - 1; } }", "f_loop"),
        ("static int f(uint8_t a) { if (a) { return 1; } return 0; }", "f_step"),
        ("static int f(uint8_t a) { return a + 1; }", "f_value"),
        ("static void f(uint8_t a) { if (a) { a = 2; } }", "f_update"),
    ]
    for src, want in cases:
        assert (
            statements.namer(hw)("f", piece(src)) == want
        ), src  # pylint: disable=protected-access


def test_pieces_of_one_role_are_numbered_from_the_second():
    """The second and later pieces of one role take a number; another function's count
    afresh, and a name is the same each time."""
    update = piece("static void g(void) { }")
    name = statements.namer({})  # pylint: disable=protected-access
    assert [name("f", update) for _ in range(3)] == ["f_update", "f_update_2", "f_update_3"]
    assert name("h", update) == "h_update"
    assert statements.namer({})("f", update) == "f_update"  # pylint: disable=protected-access
