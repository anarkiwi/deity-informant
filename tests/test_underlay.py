"""RAM below memory-mapped devices (``docs/underlay.md``): which of the two an access reaches,
from the bank port, each translation replayed against the synthetic banked machine."""

from dataclasses import replace

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant_evidence import runfacts, synth
from deity_informant import cgen, underlay, wholeprog
from deity_informant.cgen import harness
from deity_informant.smc import machines

pytestmark = T.pytestmark

#: The banked machine's port: its devices are at IO where bit 2 is set.
IO = (machines.IO_WINDOW[0], machines.IO_WINDOW[1] + 1)
PORT = underlay.Port(
    frozenset(v for v in range(8) if machines.banked_view(v, IO[0]) == "io"),
)
CALLS = 12
IN, OUT = max(PORT.io), min(set(range(8)) - PORT.io)

#: A shadow of two registers, kept below them, is stepped and then written to them.
SHADOW = f"""
play:   LDA #${OUT:02X}
        STA $01
        LDX #$01
step:   LDA $C010,X
        ADC #$07
keep:   STA $C010,X
        DEX
        BPL step
        LDA $C010
        STA copy
        LDY $C011
        LDA #${IN:02X}
        STA $01
        LDA copy
dev:    STA $C010
        STY $C011
        RTS
copy:   .byte 0
end:
"""
#: The same shadow through a zero page pointer, which then takes the device.
POINTER = f"""
play:   LDA #$10
        STA $FB
        LDA #$C0
        STA $FC
        LDA #${OUT:02X}
        STA $01
        LDY #$01
step:   LDA ($FB),Y
        ADC #$07
keep:   STA ($FB),Y
        DEY
        BPL step
        LDX $C011
        LDA #${IN:02X}
        STA $01
        TXA
        INY
dev:    STA ($FB),Y
        RTS
end:
"""
#: One store under both mappings.
BOTH = f"""
play:   INC count
        LDA #${OUT:02X}
        STA $01
        LDA count
        JSR put
        LDA $C010
        ASL A
        LDX #${IN:02X}
        STX $01
put:    STA $C010
        RTS
count:  .byte 0
end:
"""
#: A side the runs do not take makes the port any value, and one load reaches what it maps.
ANY_PORT = f"""
play:   LDX count
        INC count
        LDA tab,X
        BNE other
        LDA #${OUT:02X}
        STA $01
        STX $C010
        LDA #${IN:02X}
        STA $01
        STX $C010
        RTS
other:  TXA
        AND #$07
        STA $01
at:     LDA $C010
        LDY #${IN:02X}
        STY $01
        STA $C020
        RTS
count:  .byte 0
tab:    .byte {", ".join(["0"] * CALLS)}
end:
"""
#: A side the certified calls do not take sets the port from a cell and stores to a device's
#: address.
HIDDEN = f"""
play:   LDA #${IN:02X}
        STA $01
        INC count
        LDA count
        CMP #$20
        BEQ other
        STA $C010
        RTS
other:  LDA value
        STA $01
at:     STA $C010
        RTS
value:  .byte {IN}
count:  .byte 0
end:
"""


#: Three parallel tables below the registers, between the code and a routine past them, read at
#: the same indices: the first four entries of each, none of the next four, and one of the
#: table after it.
GAPPED = f"""
play:   JSR ${IO[1]:04X}
        LDX count
        INC count
        LDY order,X
        LDA #${OUT:02X}
        STA $01
        LDA $C040,Y
        STA vals
        LDA $C048,Y
        STA vals+1
        LDA $C050,Y
        STA vals+2
        LDA #${IN:02X}
        STA $01
        LDA vals
        STA $C010
        LDA vals+1
        STA $C011
        LDA vals+2
        STA $C012
        RTS
order:  .byte {", ".join(str((0, 1, 2, 3, 9)[i % 5]) for i in range(CALLS))}
vals:   .byte 0, 0, 0
count:  .byte 0
end:
"""


def program(src, port=IN, patch=None, ram=None):
    """``(image, labels, loaded range)`` of ``src`` entered with ``port``, the bytes ``ram``
    (``(address, bytes)``) past its code loaded with it."""
    img, labels, loaded = T.assemble(src, patch=patch)
    img[0], img[1] = 0xFF, port
    if ram is not None:
        at, data = ram
        img[at : at + len(data)] = data
        loaded = loaded[0], at + len(data)
    return bytes(img), labels, loaded


def translated(
    prefix, src, port=IN, mapped=True, syn=False, calls=CALLS, sensitive=(), ram=None, edit=None
):
    """``(c, h, info, image, labels)`` of ``play`` of ``src`` (``ram``: :func:`program`): its
    facts of ``calls`` calls ``mapped`` by the port or of flat memory, with synthetic ones where
    ``syn``."""
    img, labels, loaded = program(src, port, ram=ram)
    pc = labels["play"]
    count = None if calls is None else (calls,)
    under = underlay.Under(PORT, {pc: {port}}, underlay.runs([img], pc, PORT, count))
    if mapped:
        facts = underlay.certify([img], pc, [IO], PORT, count)
        volatile, kw = (), {"machine": PORT.machine([IO])}
    else:
        facts = runfacts.certify([img], pc, [IO], calls=calls)
        volatile, kw = [IO], {}
    more = synth.synth([img], pc, volatile, facts, quiet=True, **kw) if syn else None
    p, _ = cgen.lift(
        img,
        [(pc, "play")],
        [IO],
        sensitive=sensitive,
        loaded=loaded,
        proof=facts,
        synthetic=more,
        under=under,
    )
    if edit:
        img = bytearray(img)
        edit(img, labels)
        p = replace(p, image=bytes(img))
    c, h, info = cgen.render(p, "t.h", prefix)
    return c, h, info, img, labels


def replay(tmp_path, c, h, img, labels, trap=None, sensitive=()):
    """Play the translation beside the banked machine from ``img``, to call ``trap[0]``, which
    traps with ``trap[1]``, where given."""
    return played(T.compiled(tmp_path, c, h), img, labels, trap, sensitive)


def played(lib, img, labels, trap=None, sensitive=()):
    """The calls of the translation ``lib`` that match the banked machine's from ``img``."""
    pcs, calls = {"play": labels["play"]}, [("play", 0)] * (trap[0] + 1 if trap else CALLS)
    bank = machines.banked_map()
    return harness.replay(lib, img, pcs, calls, [IO], sensitive, trap=trap, bank=bank)


def statements(text, call):
    """The statements of C ``text`` that start with ``call``."""
    return sum(line[:1] == " " and line.lstrip().startswith(call) for line in text.splitlines())


@pytest.mark.parametrize("src, writes", [(SHADOW, 2), (POINTER, 1)], ids=["shadow", "pointer"])
def test_a_shadow_below_the_registers_is_memory(prefix, tmp_path, src, writes):
    """The accesses with the devices mapped out are of a state array at its true address, the
    others are the only device accesses."""
    c, h, info, img, labels = translated(prefix, src)
    body = c[: c.index("#ifndef CGEN_HOST")] if "#ifndef CGEN_HOST" in c else c
    assert statements(body, "io_write(") == writes
    assert "= io_read(" not in body
    assert any(lo <= 0xC010 < lo + n for lo, n in info["regions"])
    assert not info["traps"]
    assert replay(tmp_path, c, h, img, labels) == CALLS


def test_a_table_below_the_registers_is_one_array(prefix, tmp_path):
    """The entries of a table no run reads, between its own and those a read past its end takes,
    are RAM of its array too, at their place in it."""
    data = bytes(range(0x40, 0x40 + 0x18)).ljust(IO[1] - 0xC040) + b"\x60"
    c, h, info, img, labels = translated(prefix, GAPPED, ram=(0xC040, data))
    assert replay(tmp_path, c, h, img, labels) == CALLS
    assert any(lo <= 0xC040 and 0xC049 < lo + n for lo, n in info["regions"])


def test_every_call_may_be_certified(prefix, tmp_path):
    """Facts of every call, not of a count of them, map the port too."""
    src = SHADOW.replace("ADC #$07", "EOR #$07")
    c, h, _, img, labels = translated(prefix, src, calls=None)
    assert replay(tmp_path, c, h, img, labels) == CALLS


def test_flat_facts_do_not_prove_ram_below_a_device(prefix):
    """Facts that take the shadow for device registers are refused."""
    with pytest.raises(underlay.Unmapped, match="its proof has to map it"):
        translated(prefix, SHADOW.replace("LDA $C010,X", "LDA copy"), mapped=False)


def test_one_store_reaches_both_by_the_port(prefix, tmp_path):
    """It tests the port where it runs: one device access beside one of memory."""
    c, h, info, img, labels = translated(prefix, BOTH)
    assert statements(c, "io_write(") == 1
    assert not info["traps"]
    assert replay(tmp_path, c, h, img, labels) == CALLS


def test_a_throw_away_read_reaches_what_the_port_maps(prefix, tmp_path):
    """An indexed store reads its address first: a device's, where a read of it counts, only
    with the devices mapped in."""
    src = BOTH.replace("play:", "play: LDA #$05\n STA $C010\n")
    src = src.replace("put:    STA $C010", "put:    LDX #$00\n STA $C010,X")
    c, h, _, img, labels = translated(prefix, src, sensitive=(0xC010,))
    assert statements(c, "io_bus_read(") >= 1
    assert replay(tmp_path, c, h, img, labels, sensitive=(0xC010,)) == CALLS


def test_one_load_reaches_both_by_a_port_nothing_proves(prefix, tmp_path):
    """Mapped facts prove the port's cells hold it, so no value of it needs a trap: the side is
    taken with every mapping once the bytes that choose it are changed in both memories."""

    def choose_other(image, symbols):
        start = symbols["tab"]
        image[start + 2 : start + CALLS] = bytes([1]) * (CALLS - 2)

    c, h, info, img, labels = translated(prefix, ANY_PORT, syn=True, edit=choose_other)
    assert sum("io_read(" in line.partition("= ")[2] for line in c.splitlines()) == 1
    assert not any(key[0] == "unmapped" for key in info["traps"].values())
    lib = T.compiled(tmp_path, c, h)
    assert {n & 7 for n in range(2, CALLS)} >= {IN, OUT}
    assert played(lib, bytes(img), labels) == CALLS


def test_ram_no_fact_bounds_is_refused(prefix):
    """A path no run takes reaches RAM through a pointer made of the call's
    count: a reader chosen at run time would take a device's address for the device's."""
    src = ANY_PORT.replace("LDA tab,X", "TXA\n ORA #$20\n STA $FC\n LDA tab,X")
    src = src.replace("at:     LDA $C010", f"LDA #${OUT:02X}\n STA $01\n LDY count\n LDA ($FB),Y")
    with pytest.raises(underlay.Unmapped, match="no run fact places"):
        translated(prefix, src, syn=True)


def test_an_unproven_mapping_traps(prefix, tmp_path):
    """A path no run takes reaches a device's address with a port nothing proves: it traps
    there and makes no device access."""
    c, h, info, img, labels = translated(prefix, HIDDEN, mapped=False, syn=True)
    [(k, key)] = [(k, key) for k, key in info["traps"].items() if key[0] == "unmapped"]
    assert key[1] == labels["at"] and f"trap({k}u)" in c
    assert info["trap_info"][k]["kind"] == "unmapped"
    assert replay(tmp_path, c, h, img, labels, trap=(0x1F, k)) == 0x1F


def facts_of(text, calls=CALLS):
    """``(image, flat run facts, Under of the entry's port alone)`` of ``play`` of ``text``."""
    img, labels, _ = program(f"play:\n{text}\n RTS\nend:\n")
    pc = labels["play"]
    return img, runfacts.certify([img], pc, [IO], calls=calls), underlay.Under(PORT, {pc: {IN}})


@pytest.mark.parametrize(
    "text",
    [
        f"LDA #${IN - 1:02X}\n STA $01\n STA $C000\n LDA #${IN:02X}\n STA $01",
        f"LDX #${OUT:02X}\n STX $01\n INC $3000\n LDY #${IN:02X}\n STY $01\n STY $C000",
        f"LDA #${IN:02X}\n STA $01\n DEC $01\n STA $C000\n INC $01",
    ],
    ids=["another value", "constants", "steps"],
)
def test_a_port_the_facts_follow_shows_the_devices(text):
    """The transfers carry the port from the entry to every use of a device."""
    img, facts, under = facts_of(text)
    assert underlay.below([img], facts, under, [IO]) is None


@pytest.mark.parametrize(
    "text",
    [
        f"LDA #${OUT:02X}\n NOP\n STA $01\n STA $C000\n LDA #${IN:02X}\n STA $01",
        "LDA #$FF\n STA $00\n STA $C000",
        f"LDA #${OUT:02X}\n STA $01\n STA $C000\n LDA #${IN:02X}\n STA $01",
    ],
    ids=["through a register", "direction", "mapped out"],
)
def test_a_port_the_facts_do_not_follow_shows_no_device(text):
    """Any value a store may leave counts, and one of the direction leaves any."""
    img, facts, under = facts_of(text)
    found = underlay.below([img], facts, under, [IO])
    [(pc, _)] = [k for k, at in facts.accesses.items() if 0xC000 in at]
    assert found.space([pc]) != "io"


def test_each_call_is_entered_with_the_images_port():
    """An entry that leaves the devices mapped out finds them in again at its next call."""
    img, labels, _ = program(f"play: STA $C000\n LDA #${OUT:02X}\n STA $01\n RTS\nend:\n")
    ran = underlay.runs([img], labels["play"], PORT, (CALLS,))
    assert ran[0].banks[labels["play"]] == {IN}
    assert min(ran[0].executed) == labels["play"]
    assert not underlay.uses_ram(ran, PORT, [IO])


#: Loads every byte from $0200 up, then maps the devices out.
SWEEP = f"""
play:   LDY #$00
        STY $FB
        LDA #$02
        STA $FC
next:   LDA ($FB),Y
        INY
        BNE next
        INC $FC
        BNE next
        LDA #${OUT:02X}
        STA $01
        RTS
end:
"""


def test_no_memory_to_set_the_port_from_is_refused():
    """Code that sets the port needs bytes no call uses."""
    img, labels, _ = program(SWEEP)
    with pytest.raises(runfacts.Unproven, match="no memory is free"):
        underlay.runs([img], labels["play"], PORT, (1,))


@pytest.mark.parametrize("at, stops", [(0xC000, {0x3002}), (0x3100, None)])
def test_a_path_is_stopped_where_it_hands_the_runs_another_port(at, stops):
    """Code of no run that leaves the devices mapped out goes on into a store of the runs: it
    stops before it, unless nothing there uses a device's address."""
    img, labels, _ = program(f"play: NOP\nuse: STA ${at:04X}\n RTS\nend:\n")
    pc, use = labels["play"], labels["use"]
    ran = underlay.runs([img], pc, PORT, (1,))
    facts = runfacts.certify([img], pc, [IO], calls=1)
    more = replace(
        facts,
        executed=facts.executed | {0x3000, 0x3002},
        edges=facts.edges | {(pc, 0x3000), (0x3000, 0x3002), (0x3002, use)},
        accesses={**facts.accesses, (0x3000, True): frozenset({1})},
    )
    found = underlay.below([img], more, underlay.Under(PORT, {pc: {IN}}, ran), [IO], facts)
    assert (found and found.stops) == stops
    assert found is None or found.space([use]) == "io"


def test_the_ports_bits_are_its_lowest():
    """No other mask is a port's."""
    with pytest.raises(ValueError, match="lowest"):
        underlay.Port(frozenset({5}), mask=5)
    with pytest.raises(ValueError, match="deity_informant_evidence"):
        underlay.Port(frozenset({1}), data=2).machine()


def test_a_port_needs_run_facts(prefix):
    """What a port maps is known by runs alone."""
    img, labels, loaded = program(SHADOW)
    with pytest.raises(ValueError, match="needs proof"):
        cgen.translate(
            img,
            [(labels["play"], "play")],
            [IO],
            (),
            loaded=loaded,
            prefix=prefix,
            under=underlay.Under(PORT),
        )


def test_a_device_keeps_its_bytes_from_call_to_call():
    """What one call stores to a device the next loads from it, not from the RAM below."""
    img, labels, _ = T.assemble(f"""
play:   LDA #${IN:02X}
        STA $01
        LDA $C010
        STA seen
        INC $C010
        LDA #${OUT:02X}
        STA $01
        LDA #$40
        STA $C010
        RTS
seen:   .byte 0
end:
""")
    img[PORT.dir] = PORT.mask
    mem, dev = bytearray(img), bytearray(img)
    dev[0xC010], got = 7, []
    for _ in range(3):
        kw = {"volatile": [IO], "bank": machines.banked_map(), "dev": dev}
        assert wholeprog.reference_call(mem, labels["play"], **kw)["halt"] == "return"
        got.append(mem[labels["seen"]])
    assert got == [7, 8, 9] and (dev[0xC010], mem[0xC010]) == (10, 0x40)
