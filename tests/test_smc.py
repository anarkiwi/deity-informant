"""SMC scenario framework: space derivation, feasibility, completeness and lift outcomes, over
the shipped machine descriptions (flat and banked) and a custom one."""

import json
import sys
from pathlib import Path

import pytest

from jennings.memory import NATIVE as JENNINGS_NATIVE
from jennings.opcodes import OPCODES as OPS

from deity_informant import NATIVE, records
from deity_informant.smc import banked, feasible, generate, machines, space
from deity_informant.smc.classify import Classifier, expected_writes, insn_reads
from deity_informant.smc.expect import (
    GAP_REASONS,
    LIFT_REASONS,
    feasible_sids,
    gap_reason,
    lift_reason,
    machine_cell,
)
from deity_informant.smc.machines import BANKED, FLAT, MACHINES, Machine
from deity_informant.smc.outcomes import classify, parse_cell
from deity_informant.smc.space import Cell
from deity_informant.smc.witnesses import MachineWitness, base_image, witnesses

HERE = Path(__file__).resolve().parent
CORPUS = json.loads((HERE / "smc_corpus.json").read_text(encoding="utf-8"))
EXPECT = json.loads((HERE / "smc_expect.json").read_text(encoding="utf-8"))
EXACT = ("exact_nodeopt", "exact_deopt")
BYSID = {name: {c.sid: c for c in space.cells(m)} for name, m in MACHINES.items()}

native = pytest.mark.skipif(not NATIVE, reason="needs the native extension")
cpu_native = pytest.mark.skipif(not JENNINGS_NATIVE, reason="needs jennings' native core")

#: DMA on its own channel, CPU-only device registers, an NMI and a pointer ROM code reads.
CUSTOM = Machine(
    "custom",
    roles={**machines.CPU_ROLES, "dev_reg": (0xC000, 0xC0FF), "rom_ptr": (0x0300, 0x0301)},
    interrupts=("nmi",),
    devices={"dma": "dma"},
    device_roles=("dev_reg",),
    rom_vectors={"rom_ptr": (0x0300, 0x0301)},
)


def _program(rec):
    return generate.Program(rec["name"], rec["source"], rec["entries"], rec["calls"], rec["init"])


def _covered():
    out = {name: {} for name in MACHINES}
    for rec in CORPUS:
        for name, m in MACHINES.items():
            if rec["oracle"] == "cpu" or m.port is not None:
                for sid in rec["cells"]:
                    out[name].setdefault(sid, set()).add(rec["outcome"])
    return out


COVERED = _covered()
CPU_CORPUS = [r for r in CORPUS if r["oracle"] == "cpu"]
BANKED_CORPUS = {r["name"]: r for r in CORPUS if r["oracle"] == "banked"}


def test_every_opcode_store_classifies():
    for op in OPS:
        sc = space.store_channel(op)
        if sc is not None:
            assert sc[0] in space.CHANNELS, (hex(op), sc)


def test_every_opcode_load_classifies():
    for op in OPS:
        for rc in space.load_class(op):
            assert rc in space.READ_CLASSES, (hex(op), rc)


def test_writer_channels_follow_the_machine():
    """A machine's writers are the CPU's, its interrupt pushes, BRK's, its devices' and, with
    a port, the port's."""

    def writers(m):
        return {w for w, _, _ in space.writer_channels(m)}

    assert writers(FLAT) == {"cpu", "brk_push"}
    assert writers(BANKED) == {"cpu", "cpu_port", "irq_push", "nmi_push", "brk_push"}
    assert writers(CUSTOM) == {"cpu", "nmi_push", "brk_push", "dma"}
    assert ("dma", "dma") in {(w, c) for w, c, _ in space.writer_channels(CUSTOM)}
    assert FLAT.mappings == ("flat",) and BANKED.mappings[0] == "flat"
    assert CUSTOM.pushers == {"nmi_push"} and not FLAT.pushers


def test_space_product_is_deterministic():
    for m in (FLAT, BANKED, CUSTOM):
        assert [c.sid for c in space.cells(m)] == [c.sid for c in space.cells(m)]
    assert len(space.cells(FLAT)) < len(space.cells(BANKED))


@pytest.mark.parametrize(
    "m,rules",
    [
        (FLAT, {"no-async-source", "push-targets-return", "same-insn-self-write-only"}),
        (BANKED, {"disjoint-address", "unbankable-role", "interrupt-is-async"}),
        (CUSTOM, {"device-reg-cpu-only", "interrupt-is-async"}),
    ],
    ids=["flat", "banked", "custom"],
)
def test_every_cell_decided_with_proof(m, rules):
    for c in space.cells(m):
        v = feasible.decide(m, c)
        assert v.feasible or v.rule
    assert rules <= {rule for _, rule in feasible.refuted_cells(m, space.cells(m))}


def test_flat_machine_has_no_async_or_banked_cells():
    """A flat machine with no interrupt source admits no async cell and maps every fetch
    flat; the banked machine admits both."""
    flat = [BYSID["flat"][s] for s in feasible_sids(FLAT)]
    assert flat and all(c.timing != "async" and c.mapping == "flat" for c in flat)
    bank = [BYSID["banked"][s] for s in feasible_sids(BANKED)]
    assert {c.mapping for c in bank} == set(BANKED.mappings)
    assert any(c.timing == "async" for c in bank)


def test_custom_machine_reasons():
    """A device's writes and registers are lift and gap reasons of their own; a pointer ROM
    code reads is read on the interrupt path."""
    cells = space.cells(CUSTOM)
    dma = next(c for c in cells if c.writer == "dma")
    reg = next(c for c in cells if c.role == "dev_reg" and c.writer == "cpu")
    ptr = next(c for c in cells if c.role == "rom_ptr" and c.writer == "cpu")
    assert lift_reason(CUSTOM, dma) == lift_reason(CUSTOM, reg) == "lift-no-dma"
    assert gap_reason(CUSTOM, dma, False) == "device-no-oracle"
    assert lift_reason(CUSTOM, ptr) == "lift-no-interrupts" and machine_cell(CUSTOM, ptr)
    assert gap_reason(CUSTOM, ptr, True) is None
    on_dma = next(c for c in cells if c.role == "dev_reg" and c.writer == "dma")
    assert feasible.decide(CUSTOM, on_dma).rule == "device-reg-cpu-only"


def test_expectation_table_matches_space():
    assert set(EXPECT) == set(MACHINES)
    for name, m in MACHINES.items():
        assert set(EXPECT[name]) == feasible_sids(m)


@pytest.mark.parametrize("name", sorted(MACHINES))
def test_feasible_cells_witnessed_or_explained(name):
    m, bad = MACHINES[name], []
    for sid in feasible_sids(m):
        rec, cell = EXPECT[name][sid], BYSID[name][sid]
        reason = lift_reason(m, cell)
        if reason is not None:
            if rec["lift"] != reason:
                bad.append((sid, "lift", rec["lift"], reason))
        elif rec["witnessed"]:
            if rec["lift"] not in EXACT + LIFT_REASONS:
                bad.append((sid, "witnessed-not-exact", rec["lift"]))
        elif rec["lift"] != "placement-not-synthesized":
            bad.append((sid, "unwitnessed-flat", rec["lift"]))
        if not rec["witnessed"] and gap_reason(m, cell, False) not in GAP_REASONS:
            bad.append((sid, "gap", rec["gap"]))
    assert not bad, bad[:10]


def test_lift_reasons_are_known():
    for table in EXPECT.values():
        for rec in table.values():
            assert rec["lift"] in EXACT + LIFT_REASONS + ("placement-not-synthesized",)


def test_witnessed_cells_have_a_corpus_program():
    for name, table in EXPECT.items():
        for sid, rec in table.items():
            if rec["witnessed"]:
                assert sid in COVERED[name], (name, sid)


@cpu_native
def test_classifier_closure_on_fuzz():
    feas = feasible_sids(FLAT)
    seen = 0
    for prog in generate.fuzz(seed=7, rounds=40):
        for cell in prog.cells:
            assert cell.channel in space.CHANNELS
            assert cell.sid in feas, cell.sid
            seen += 1
    assert seen


@cpu_native
def test_synthesized_witnesses_are_feasible():
    feas = feasible_sids(FLAT)
    progs = generate.synthesized()
    assert progs
    for prog in progs:
        assert prog.sids, prog.name
        assert prog.sids <= feas, (prog.name, sorted(prog.sids - feas))


@cpu_native
def test_targeted_witnesses_are_feasible():
    feas = feasible_sids(FLAT)
    for prog in generate.targeted():
        assert prog.sids <= feas, prog.name


@cpu_native
def test_synthesizer_covers_its_domain():
    covered = set()
    for prog in generate.synthesized() + generate.targeted():
        covered |= prog.sids
    domain = {
        c.sid
        for c in space.cells(FLAT)
        if feasible.decide(FLAT, c).feasible
        and c.writer == "cpu"
        and c.role in ("opcode", "operand", "ptr_indirect", "ret_addr")
        and c.timing in ("pre_lift", "earlier_call", "same_call_earlier", "same_insn")
    }
    assert len(covered & domain) >= 100


@native
def test_banked_programs_lift_or_classify_to_gap():
    """Banking lifts exactly through the bank map; interrupts classify to their gap."""
    progs = generate.banked()
    assert progs
    for prog in progs:
        assert prog.oracle == "banked" and prog.sids
        outcome, _ = classify(prog)
        reasons = {lift_reason(BANKED, BYSID["banked"][s]) for s in prog.sids} - {None}
        assert outcome in (LIFT_REASONS if reasons else EXACT), (prog.name, outcome)
        assert outcome == BANKED_CORPUS[prog.name]["outcome"]


def test_banked_oracle_sees_banking_and_interrupts():
    covered = set()
    for prog in generate.banked():
        cells = [BYSID["banked"][s] for s in prog.sids]
        covered |= {(c.mapping, c.writer, c.timing) for c in cells}
    assert {"ram_under_rom", "ram_under_io", "rom_vs_ram"} <= {m for m, _, _ in covered}
    assert {"irq_push", "nmi_push"} <= {w for _, w, _ in covered}
    assert any(t == "async" for _, _, t in covered)


def test_banked_witnesses_reproduce():
    feas = feasible_sids(BANKED)
    for wit in witnesses():
        run = wit.run()
        assert run.returned, wit.name
        assert not run.unclassified, (wit.name, run.unclassified[:3])
        assert {c.sid for c in run.cells} <= feas, wit.name
        assert sorted(c.sid for c in run.cells) == BANKED_CORPUS["banked." + wit.name]["cells"]


@cpu_native
def test_generation_reaches_fixpoint():
    corpus_cov = {sid for rec in CORPUS for sid in rec["cells"]}
    fresh = set()
    for seed in (11, 22, 33):
        for prog in generate.fuzz(seed=seed, rounds=60):
            fresh |= prog.sids
    assert fresh <= corpus_cov, sorted(fresh - corpus_cov)


@cpu_native
def test_cpu_oracle_uses_jennings_not_pcode():
    import deity_informant.smc.oracle as oracle_mod  # pylint: disable=import-outside-toplevel

    text = Path(oracle_mod.__file__).read_text(encoding="utf-8")
    assert "NativeMPU" in text and "PcodeVM" not in text and "wholeprog" not in text


@cpu_native
@pytest.mark.parametrize("rec", CPU_CORPUS, ids=[r["name"] for r in CPU_CORPUS])
def test_corpus_labels_reproduce(rec):
    assert sorted(_program(rec).sids) == rec["cells"]


@native
@pytest.mark.parametrize("rec", CPU_CORPUS, ids=[r["name"] for r in CPU_CORPUS])
def test_lift_outcome_matches_table(rec):
    outcome, _deopts = classify(_program(rec))
    assert outcome == rec["outcome"] and outcome in EXACT


def _gap_params():
    """Each machine's feasible cells; one the lifter cannot yet reproduce is a strict xfail,
    which XPASSes once the lifter grows."""
    params = []
    for name in sorted(MACHINES):
        for sid in sorted(feasible_sids(MACHINES[name])):
            lift = EXPECT[name][sid]["lift"]
            marks = () if lift in EXACT else pytest.mark.xfail(strict=True, reason=lift)
            params.append(pytest.param(name, sid, marks=marks, id=f"{name}-{sid}"))
    return params


@pytest.mark.parametrize("name,sid", _gap_params())
def test_cell_lifts_exactly(name, sid):
    outs = COVERED[name].get(sid, set())
    assert outs and outs <= set(EXACT)


@cpu_native
def test_generate_and_coverage_helpers():
    kept, covered, feas = generate.generate(seed=3, fuzz_rounds=20)
    assert kept and covered <= feas
    cov2, feas2 = generate.coverage(kept)
    assert cov2 == covered and feas2 == feas
    flat_cov, flat_feas = generate.coverage(kept, FLAT)
    assert flat_cov <= flat_feas and flat_cov < covered
    assert all(generate.applies(p, BANKED) for p in kept)
    assert not any(generate.applies(p, FLAT) for p in kept if p.oracle == "banked")


def test_parse_cell_round_trips():
    for c in space.cells(BANKED)[:50]:
        assert parse_cell(c.sid) == c


def test_page_view_banking():
    """The port registers read as a device; each window follows its port bit; a flat machine
    sees RAM everywhere."""
    view = BANKED.page_view
    every = machines.PORT_MASK
    assert view(every, 0xF010) == "rom" and view(every & ~machines.ROM_HI, 0xF010) == "ram"
    assert view(every, 0x8010) == "rom" and view(0, 0x8010) == "ram"
    assert view(every, 0xC010) == "io" and view(every & ~machines.IO_ON, 0xC010) == "ram"
    assert view(every, 0x1000) == "ram" and view(0, 0x0001) == "io"
    assert FLAT.page_view(every, 0xF010) == "ram"


def test_insn_reads_roles():
    mem = bytearray(0x10000)
    mem[0x1000:0x1003] = bytes([0x6C, 0x34, 0x12])  # JMP ($1234)
    roles = dict(insn_reads(mem, 0x1000, 0, 0xFF))
    assert roles[0x1000] == "opcode" and roles[0x1234] == "ptr_indirect"
    mem[0x2000] = 0x60  # RTS
    assert any(role == "ret_addr" for _, role in insn_reads(mem, 0x2000, 0, 0xFC))


def test_expected_writes_forms():
    mem = bytearray(0x10000)
    mem[0x1000:0x1003] = bytes([0x9D, 0x00, 0x20])  # STA $2000,X
    assert expected_writes(mem, 0x1000, 5, 0, 0xFF) == {0x2005}
    mem[0x1000] = 0x48  # PHA
    assert 0x1FF in expected_writes(mem, 0x1000, 0, 0, 0xFF)


def test_classifier_timing_and_pre_lift():
    cls = Classifier(bytearray(0x10000), FLAT)
    cls.write(0x1001, "cpu", "abs", False, 0x1000)
    cls.start_calls()
    cls.fetch(0x1001, 0x55, "operand", 0x1000)
    assert any(c.timing == "pre_lift" for c in cls.cells)
    cls.write(0x1002, "cpu", "abs", False, 0x2000)
    cls.fetch(0x1002, 0x66, "opcode", 0x1000)
    assert any(c.timing == "same_call_earlier" for c in cls.cells)


def test_classifier_rom_vector_role():
    """A pointer ROM code reads takes the machine's ROM vector role."""
    cls = Classifier(bytearray(0x10000), CUSTOM)
    cls.start_calls()
    cls.write(0x0300, "cpu", "abs", False, 0x1000)
    cls.fetch(0x0300, 0x10, "ptr_indirect", 0xE000, from_rom=True)
    cls.fetch(0x0300, 0x10, "ptr_indirect", 0x1000)
    assert {c.role for c in cls.cells} == {"rom_ptr", "ptr_indirect"}


def test_banked_memory_follows_the_port():
    """ROM reads where paged in and writes there reach the RAM under it; I/O data accesses
    are logged and indexing is not; an input port bit reads its pull."""
    img = base_image()
    img[0xF000] = 0x11
    img[0xC010] = 0x22
    mem = banked.BankedMemory(img)
    assert mem[0xF000] == machines.banked_rom()[0xF000] and mem.view(0xF000) == "rom"
    mem[0xF000] = 0x33
    assert mem.ram[0xF000] == 0x33 and mem.writes == [(0xF000, 0x33, "rom")]
    mem.ram[1] = 0
    assert mem.bits == 0 and mem[0xF000] == 0x33 and mem[0xC010] == 0x22
    mem.ram[1] = machines.PORT_MASK
    mem[0xC010] = 0x44
    assert mem.read(0xC010) == 0x44 and mem[0xC010] == 0x44
    assert mem.log == [(0xC010, 0x44, True), (0xC010, 0x44, False)]
    mem.ram[1] = 0x01
    assert mem[1] == 0xF9 and mem.bits == machines.ROM_LO
    mem.ram[0] = 0x03
    assert mem[1] == 0xFD and mem.bits == machines.ROM_LO | machines.IO_ON


NEST = """
entry:  SEI
        NOP
        NOP
        CLI
        NOP
        NOP
        RTS
irq:    INC $0300
        RTI
nmi:    INC $0301
        RTI
"""


def test_interrupts_wait_while_masked():
    """A scripted IRQ waits while I is set and is taken once ``CLI`` clears it; an NMI is
    taken at once; each handler's pushes are its own writer's."""
    hooks = ((machines.IRQ_HOOK, "irq"), (machines.NMI_HOOK, "nmi"))
    wit = MachineWitness("nest", NEST, interrupts=((1, "irq"), (2, "nmi")), hooks=hooks)
    img, _, calls = wit.oracle_calls()
    oracle = banked.BankedOracle(img)
    run = oracle.run(calls, interrupts=wit.interrupts)
    assert run.returned and not run.unclassified
    ram = oracle.records[-1]["ram"]
    assert ram[0x0300] == 1 and ram[0x0301] == 1
    assert {"irq_push", "nmi_push"} <= {c.writer for c in run.cells}


def test_frame_indices_and_timeouts():
    """Per-frame IRQs from the MPU's cycle count index each cell by the frame it was first
    seen in; a call that never returns halts at its cycle budget."""
    wit = next(w for w in witnesses() if w.name == "frame_patch")
    img, _, calls = wit.oracle_calls()
    run = banked.BankedOracle(img).run(calls, frames=4, index_frames=True)
    cell = Cell("cpu", "abs", True, "operand", "async", "flat")
    assert run.returned and run.first[cell] == 0
    assert set(run.first.values()) <= set(range(4))
    hang = base_image()
    hang[0x2000:0x2003] = bytes.fromhex("4c0020")
    loop = banked.BankedOracle(hang)
    stuck = loop.run([(0x2000, 0)], call_cycles=5_000)
    assert not stuck.returned and loop.timeout
    assert loop.records[-1]["halt"] == "cycles"


@native
def test_banked_lift_check_records_round_trip():
    """The banked oracle's records pack and unpack unchanged, and the lift's check of them
    reports the call whose record is tampered with."""
    wit = next(w for w in witnesses() if w.name == "ram_under_rom")
    img, _, calls = wit.oracle_calls()
    res = banked.lift_check(img, calls)
    assert res.bad is None
    rows = records.unpack(res.records)
    assert [r["phase"] for r in rows] == ["call"] * len(calls)
    assert records.pack(res.init["ram"], rows) == res.records
    rows[-1]["reg"] = (rows[-1]["reg"][0] ^ 1, *rows[-1]["reg"][1:])
    packed = records.pack(res.init["ram"], rows)
    accs = [a for _, a in calls]
    ret = banked.SENTINEL - 1
    bad = records.check(res.prog, res.init["ram"], res.init["reg"], packed, accs=accs, ret=ret)
    assert bad is not None and bad[0] == len(rows) - 1


def test_smcgen_writes_a_table_per_machine(tmp_path):
    """``tools/smcgen.py`` writes the corpus and one expectation table per shipped machine."""
    sys.path.insert(0, str(HERE.parent / "tools"))
    import smcgen  # pylint: disable=import-outside-toplevel

    assert smcgen.main(["--fuzz", "0", "--out-dir", str(tmp_path)]) == 0
    expect = json.loads((tmp_path / "smc_expect.json").read_text(encoding="utf-8"))
    assert set(expect) == set(MACHINES)
    for name, m in MACHINES.items():
        assert set(expect[name]) == feasible_sids(m)
    corpus = json.loads((tmp_path / "smc_corpus.json").read_text(encoding="utf-8"))
    assert {r["oracle"] for r in corpus} == {"cpu", "banked"}
