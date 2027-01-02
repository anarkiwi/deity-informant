"""The layout check on certified 6502 translations, from every start state."""

from importlib import import_module

import numpy as np
import pytest

pytest.importorskip("elftools")
# pylint: disable=wrong-import-position
import layout_sweep
import test_cgen as T
from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import
from deity_informant import layout_check
from deity_informant.cgen import places
from deity_informant.cgen.portable import Storage
from deity_informant.cgen.portable_storage import Lane

pytestmark = T.pytestmark

#: Sources whose C keeps the layout: a strided read over code, scratch, a vector, the stack.
KEPT = [
    "test_extents.REACH",
    "test_extents.STORES",
    "test_extents.CODED",
    "test_certified.SCRATCH",
    "test_certified.JUMPS",
    "test_certified_scope.FRAMED",
    "test_portable_operands.PACKED",
]
PR = "PR #812 keeps this layout: "
BETWEEN = PR + "neighbouring variables and tables are separate C objects"
#: Sources whose C breaks the rule, why, and per start state the addresses that break each rule.
OPEN = {
    "test_certified.WRAP": (BETWEEN, [{"split": [0x101A]}] * 2),
    "test_extents.PARALLEL": (BETWEEN, [{"split": [0x1020]}] * 2),
    "test_portable_storage.WINDOW": (BETWEEN, [{"split": [0x1025, 0x1026]}, {"split": [0x1025]}]),
    "test_portable_storage.LANES": (
        PR + "interleaved records are packed into one array per field",
        [
            {
                "packed": [0x102E, 0x102F, 0x1035, 0x1036],
                "split": [0x102A, 0x102D, 0x102E, 0x1035, 0x103C],
            }
        ]
        * 2,
    ),
    "test_extents.RECORD": (
        PR + "interleaved records are packed into one array per field",
        [
            {
                "packed": [0x102C, 0x102D, 0x102F, 0x1030],
                "split": [0x102B, 0x102C, 0x102F, 0x1032, 0x1033],
            }
        ]
        * 2,
    ),
    "test_certified.RECORDS": (
        PR + "record fields are packed and reordered in one array",
        [{"moved": [0x102C, 0x1033, 0x103A], "packed": [0x102C, 0x102D, 0x1033, 0x1034]}] * 2,
    ),
    "test_certified.THROUGH": (
        PR + "two arrays hold the same zero-page bytes",
        [
            {
                "copied": [0xAA, 0xAB],
                "mirrored": [0xAC, 0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3],
                "moved": [0xA9, 0xB3],
                "split": [0x101C],
            }
        ]
        * 2,
    ),
    "test_held_bytes.BELOW": (
        "open: a constant lane repeats a byte of a writable array",
        [{"mirrored": [0x103D], "moved": [0x1033], "packed": [0x1035], "split": [0x1032, 0x1034]}]
        * 2,
    ),
    "test_certified.OVERLAID_SIDE": (
        "open: a header holds the image's value of bytes init overlays and the state never reads",
        [
            {
                "running": [0x1029, 0x102A, 0x102C, 0x102D],
                "split": [0x1020, 0x1021, 0x1022, 0x1025, 0x1029, 0x102C],
                "start": [0x1029, 0x102A, 0x102C, 0x102D],
            },
            {
                "running": [0x1025, 0x1026],
                "split": [0x1020, 0x1021, 0x1022, 0x1025, 0x1029, 0x102C],
                "start": [0x1025, 0x1026],
            },
        ],
    ),
}


def _source(name):
    module, constant = name.split(".")
    return getattr(import_module(module), constant)


@pytest.fixture(name="reports", scope="module")
def fixture_reports(tmp_path_factory, tools):  # pylint: disable=unused-argument
    """Reports by source name, from the states ``init`` leaves for A of 0 and 1."""
    made = {}

    def reports(name):
        if name not in made:
            work = tmp_path_factory.mktemp("layout")
            made[name] = layout_sweep.reports(_source(name), work, (0, 1), 12)
        return made[name]

    return reports


@pytest.mark.timeout(120)
@pytest.mark.parametrize("name", KEPT)
def test_translation_keeps_the_layout(reports, name):
    for report, differs in reports(name).values():
        report.verify()
        assert report.boundaries == 14 and not differs
        assert not report.compiler and not report.elided
        assert set(report.exempt) <= {"lookup_0"} and report.omitted["code"]


def test_reasons_seen_in_kept_translations(reports):
    scratch, _ = reports("test_certified.SCRATCH")[0]
    assert scratch.omitted["promoted"] == 257 and scratch.stored == 1
    vector, _ = reports("test_certified.JUMPS")[0]
    assert vector.stored == 1 and vector.omitted["folded"] == 4
    assert vector.omitted["promoted"] == 256 + 2


@pytest.mark.timeout(120)
@pytest.mark.parametrize("name", OPEN)
def test_open_case_breaks_exactly_these_places(reports, name):
    _, expected = OPEN[name]
    for (label, (report, differs)), want in zip(sorted(reports(name).items()), expected):
        assert {rule: report.where(rule) for rule in report.rules} == want, label
        assert not differs


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "name",
    [pytest.param(k, marks=pytest.mark.xfail(strict=True, reason=v[0])) for k, v in OPEN.items()],
)
def test_open_case_keeps_the_layout(reports, name):
    for report, _ in reports(name).values():
        report.verify()


def test_sweep_reports_a_stride_info_leaves_out(reports):
    """The sweep's comparison of ``info`` with the rows finds a stride ``info`` leaves out."""
    image, labels, c, info = layout_sweep.translated(_source("test_portable_storage.LANES"))
    assert image[labels["field"]] == 1 and "play" in c
    assert not layout_sweep.disagreements(info, 0)
    name = next(iter(info["strides"]))
    info["strides"].pop(name)
    stated, rows = layout_sweep.disagreements(info, 0)[name]
    assert len(stated) > len(rows) and rows[1] - rows[0] == 7
    with pytest.raises(layout_check.LayoutError, match="split"):
        reports("test_portable_storage.LANES")[0][0].verify()


def test_rows_follow_the_declaration_of_each_storage_form():
    """Dense, strided, listed and windowed objects, with padding and a shorter window."""
    dense = places.elements(Storage("d", 0x20, 0x25, True), 0, [(0x22, 0x23)])
    assert dense.tolist() == [0x20, 0x21, -1, -1, 0x24, 0x25]
    assert places.runs(dense) == ([(0, 0x20, 2, 1), (4, 0x24, 2, 1)], [(2, 2)])
    lane = places.elements(Storage("l", 0x30, 0x3E, False, Lane(7, 3)), 0)
    assert places.runs(lane) == ([(0, 0x30, 3, 7)], [])
    listed = Storage("p", 0x40, 0x50, False, Lane(0, 5, (0x40, 0x41, 0x42, 0x50, 0x48)))
    rows, padded = places.runs(places.elements(listed, 0))
    assert rows == [(0, 0x40, 3, 1), (3, 0x50, 1, 1), (4, 0x48, 1, 1)] and not padded
    window = Storage("w", 0x60, 0x6F, False, origins=((0x60, 0x63), (0x68, 0x69)), origin="b")
    assert places.runs(places.elements(window, 1)) == ([(0, 0x68, 2, 1)], [(2, 2)])
    assert places.runs(np.array([5], np.int64)) == ([(0, 5, 1, 1)], [])
    back = places.runs(np.array([9, 8, 7], np.int64))[0]
    assert back == [(0, 9, 1, 1), (1, 8, 1, 1), (2, 7, 1, 1)]
    image = bytearray(0x10000)
    image[0x1000:0x1003] = 0x6C, 0xFF, 0x20
    assert places.vectors(image, [0x1000]).tolist() == [0x20FF, 0x2000]


def test_window_rows_are_the_true_addresses_of_each_state(reports):
    """A window is judged as any object: true addresses per state, and no exemption."""
    _, labels, _, info = layout_sweep.translated(_source("test_portable_storage.WINDOW"), (0, 1))
    (name,) = info["windows"]
    start = labels["bytes"]
    for label, first in ((0, start), (1, start + 8)):
        rows = [row for row in info["places"]["rows"][label] if row[0] == name]
        assert rows == [[name, 0, first, 4, 1]] and info["windows"][name][label][0] == first
        report, _ = reports("test_portable_storage.WINDOW")[label]
        assert report.rules == ["split"] and report.exempt == {f"{name}_base": ("derived", 2)}
