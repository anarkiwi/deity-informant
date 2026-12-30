"""Project flat and banked execution evidence into layouts."""

from dataclasses import replace

from deity_informant_evidence import banked, runfacts
from jennings import acme

from deity_informant.memory_adapter import extents
from deity_informant.memory_adapter.cells import cells


def test_executed_start_and_declared_view():
    """Resolve differing fetched opcodes and retain the original dispatch images."""
    body, lb = acme.assemble("""
        * = $1000
play:   LDX #$02
at:     LDA tab,X
        STA $C002
        RTS
tab:    !byte 1,2,3
""")
    play, pc, tab = lb["play"], lb["at"], lb["tab"]
    io = [(0xC000, 0xC100)]
    image = bytearray(65536)
    image[play : play + len(body)] = body
    second = bytes(image)
    image[pc : pc + 3] = bytes([0xEA]) * 3
    facts = replace(runfacts.certify([second], play, io), fetches={pc: frozenset({0xBD})})
    images = [bytes(image), second]
    assert extents.executed_image(facts, images) == second
    args = (facts, images, [play], io, None)
    lay = extents.layout(*args)
    assert lay.context.memories == images
    assert lay.extent(pc, False) == (tab + 2, tab + 3, 1, tab + 3, tab)
    assert not cells(lay).mask().any()
    checked = extents.declared(*args, lay.code, {"tables": [{"start": tab, "end": tab + 2}]})
    assert [r.past for r in checked.overruns()] == [[tab + 2]]


def test_banked_access_backing():
    image = bytearray(65536)
    image[:2] = b"\x2f\x35"
    body, labels = acme.assemble("""
        * = $e000
play:   ldx #1
next:   lda table,x
        sta $d400,x
        dex
        bpl next
        rts
table:  !byte $34,$12
""")
    play, table = labels["play"], labels["table"]
    image[play : play + len(body)] = body
    machine = banked.Map({(7, play): bytes(8192)}, {(5, 0xD400): 32})
    assert extents.space(machine, 5, 1) == "port"
    assert extents.space(machine, 7, table) == "rom"
    assert extents.space(machine, 7, table, True) == "ram"
    io = [(0xD400, 0xD420)]
    facts = runfacts.certify([bytes(image)], play, io, machine=machine)
    lay = extents.layout(facts, [bytes(image)], [play], io, None, machine=machine)
    assert facts.slots is None and not lay.code
    assert lay.context.f is facts
    assert lay.P.code == set(range(play, table))
    assert [lay.kind(a) for a in range(table, table + 3)] == ["data", "data", "unread"]
    assert [(r["space"], r["start"], r["end"]) for r in lay.mapped] == [
        ("ram", table, table + 2),
        ("io", 0xD400, 0xD402),
    ]
