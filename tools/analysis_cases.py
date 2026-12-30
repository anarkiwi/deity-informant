"""Synthetic inputs and observable execution for analysis snapshots."""

import _ctypes
import ctypes
import tempfile
from pathlib import Path

from deity_informant_evidence import provenance, runfacts, synth

from deity_informant import cgen, underlay, wholeprog
from deity_informant.cgen import harness
from deity_informant.smc import machines
from deity_informant.smc.asm import assemble

IO = (0xC000, 0xC100)
ORIGIN = 0x1000


def _flat(source, accs, *, sensitive=(), inputs=b"", live_labels=()):
    image, labels = assemble(source, ORIGIN)
    image[IO[0] : IO[0] + len(inputs)] = inputs
    live = tuple((labels[k], labels[k] + 1) for k in live_labels)
    settings = cgen.Translation(loaded=(ORIGIN, labels["end"]), live=live)
    args = (bytes(image), [(labels["play"], "play")], [IO])
    kw = {"translation": settings, "sensitive_reads": sensitive}
    return args, kw, [("play", a) for a in accs]


def masked_indices():
    return _initialized(
        """
init:   STA input
        RTS
play:   LDA input
        INC input
        AND #127
        TAX
        CPX #21
        BEQ done
        LDA table,X
        STA $C000
done:   RTS
input:  .byte 0
table:  .byte """ + ",".join(map(str, range(128))) + "\nend:",
        256,
        finite=True,
    )


def lookup_tables():
    return _initialized(
        """
init:   STA input
        RTS
play:   LDA input
        INC input
        AND #3
        TAX
        LDA offsets,X
        TAX
        LDA data,X
        STA $C000
        RTS
input:  .byte 0
offsets: .byte 2,7,11,2
data:   .byte 0,0,19,0,0,0,0,37,0,0,0,83
end:
""",
        4,
        finite=True,
    )


def unknown_stores():
    return _flat(
        """
play:   LDX $C000
        STX $FB
        LDX $C001
        STX $FC
        LDY #0
        STA ($FB),Y
        LDA cell
        STA $C002
        RTS
        .org $1800
cell:   .byte 0
end:
""",
        (17, 93),
        sensitive=(0xC000, 0xC001),
        inputs=b"\x00\x18",
        live_labels=("cell",),
    )


def _initialized(
    source, count, *, accs=(0,), certified=True, expand=False, finite=False, name="play"
):
    image, labels = assemble(source, ORIGIN)
    image = bytes(image)
    states = tuple(provenance.starts(image, labels["init"], [IO], accs))
    pc = labels["play"]
    facts = extra = None
    if certified:
        facts = runfacts.certify(
            [s.memory for s in states], pc, [IO], calls=count if finite else None
        )
    if expand:
        syn = synth.synth(states, pc, [IO], facts, quiet=True)
        extra = syn._replace(time={}, sides=tuple(s._replace(time={}) for s in syn.sides))
    settings = cgen.Translation(
        loaded=(ORIGIN, labels["end"]),
        states=states,
        prologue="init",
        proof=facts,
        synthetic=extra,
    )
    return (image, [(pc, name)], [IO]), {"translation": settings}, [(name, 0)] * count


def pointer_pairing():
    """Each init selects a distinct pair. Advancing one pair crosses a page."""
    return _initialized(
        """
init:   TAX
        LDA lows,X
        STA $FB
        LDA highs,X
        STA $FC
        RTS
play:   JSR read
        INC $FB
        BNE done
        INC $FC
done:   RTS
read:   LDY #0
        LDA ($FB),Y
        STA $C000
        RTS
lows:   .byte lo(left),lo(right)
highs:  .byte hi(left),hi(right)
        .org $11FF
left:   .byte 7,8,9
        .org $1303
right:  .byte 41,42,43
end:
""",
        3,
        accs=(0, 1),
        finite=True,
    )


def patched_opcodes():
    return _flat(
        """
play:   LDA site
        EOR #$80
        STA site
        LDA #$10
        CLC
site:   ADC #$03
        STA $C001
        RTS
end:
""",
        [0] * 4,
        live_labels=("site",),
    )


def banked_ram():
    """The same address is RAM on the increment and I/O on the final write."""
    io = (machines.IO_WINDOW[0], machines.IO_WINDOW[1] + 1)
    port = underlay.Port(frozenset(i for i in range(8) if machines.banked_view(i, io[0]) == "io"))
    enabled, disabled = max(port.io), min(port.values() - port.io)
    image, labels = assemble(
        f"""
play:   LDA #{disabled}
        STA $01
        INC $C010
        LDX $C010
        LDA #{enabled}
        STA $01
        TXA
        ORA #$80
        STA $C010
        RTS
end:
""",
        ORIGIN,
    )
    image[:2] = (255, enabled)
    image = bytes(image)
    pc = labels["play"]
    count = (4,)
    under = underlay.Under(port, {pc: {enabled}}, underlay.runs([image], pc, port, count))
    proof = underlay.certify([image], pc, [io], port, count)
    settings = cgen.Translation(loaded=(ORIGIN, labels["end"]), proof=proof, under=under)
    return (image, [(pc, "play")], [io]), {"translation": settings}, [("play", 0)] * count[0]


def guard_failure():
    """The second state patches the guarded ADC into SBC (test_cgen.DATAOP)."""
    return _initialized(
        """
init:   TAY
        LDA plo,Y
        STA $FB
        LDA phi,Y
        STA $FC
        RTS
play:   LDY #0
        LDA ($FB),Y
        STA dir
        LDA #3
        CLC
dir:    ADC #1
        STA $C001
        RTS
plo:    .byte lo(s0),lo(s1)
phi:    .byte hi(s0),hi(s1)
s0:     .byte $69
s1:     .byte $E9
end:
""",
        1,
        accs=(0, 1),
        certified=False,
        name="guarded",
    )


def retained_branch():
    """A call just past the finite proof takes the arm absent from the prefix."""
    args, kw, calls = _initialized(
        """
init:   STA counter
        RTS
play:   INC counter
        LDA counter
        CMP #3
        BNE send
        LDA #42
send:   STA $C000
        RTS
counter: .byte 0
end:
""",
        2,
        finite=True,
        expand=True,
    )
    return args, kw, calls + [("play", 0)]


def unreachable_branch():
    """The initialized gate is invariant (test_certified.GATED)."""
    return _initialized(
        """
init:   LDA #0
        STA gate
        RTS
play:   LDA gate
        BEQ done
        INC lo
        BNE done
        INC hi
done:   STA $C000
        RTS
gate:   .byte 0
lo:     .byte 0
hi:     .byte 0
end:
""",
        2,
        expand=True,
    )


CASES = {
    case.__name__: case
    for case in (
        masked_indices,
        lookup_tables,
        pointer_pairing,
        unknown_stores,
        patched_opcodes,
        banked_ram,
        guard_failure,
        retained_branch,
        unreachable_branch,
    )
}


def _addresses(info, var):
    low, high = info["memory"][var]
    return info["indices"].get(var, range(low, high + 1, info["strides"].get(var, 1)))


def _live(lib, info, settings):
    """Live ranges supplied by the host and allocated bytes written by the proof."""
    explicit = {a for lo, hi in settings.live for a in range(lo, hi)}
    selected = explicit.copy()
    if settings.proof:
        for (_, store), addresses in settings.proof.accesses.items():
            if store:
                selected.update(addresses)
    cells = {}
    members = info["state"]["members"]
    offsets = {}
    size = 0
    for var in members:
        offsets[var] = size
        size += len(_addresses(info, var))
    state = (ctypes.c_uint8 * size).in_dll(lib, "mlir_state") if members else None
    for var in info["memory"]:
        addresses = _addresses(info, var)
        matches = [(a, i) for i, a in enumerate(addresses) if a in selected]
        if not matches:
            continue
        if var in offsets:
            data, offset = state, offsets[var]
        else:
            data, offset = (ctypes.c_uint8 * len(addresses)).in_dll(lib, var), 0
        for a, i in matches:
            cells[a] = data, offset + i
    if missing := explicit - cells.keys():
        raise ValueError(f"missing live bytes {sorted(missing)}")
    return dict(sorted(cells.items()))


def _replay(lib, args, kwargs, calls, info, state):
    image, entries, volatile = args
    settings = kwargs["translation"]
    sensitive = kwargs.get("sensitive_reads", ())
    bank = machines.banked_map() if settings.under else None
    ref, dev = bytearray(state.memory), bytearray(image)
    logs = harness._bind(lib, image, sensitive)
    cells = _live(lib, info, settings)
    pcs = {name: pc for pc, name in entries}
    init = settings.prologue
    if init:
        calls = [(init, state.label), *calls]
    fns = {name: ctypes.cast(getattr(lib, name), ctypes.c_void_p) for name, _ in calls}
    rows = []
    for index, call in enumerate(calls):
        name, a = call
        trap, got = harness._made(lib, fns, logs, call, (init,), info["status"])
        if name == "guarded" and state.label == 1:
            if info["traps"].get(trap, (None,))[0] != "deopt" or got:
                raise ValueError(f"expected guard failure before output, got {trap} {got}")
            rows.append({"entry": name, "a": a, "io": [], "live": [], "trap": trap})
            break
        if trap >= 0:
            raise ValueError(f"{call} trapped at call {index} with {trap}")
        if name == init:
            want = harness._wanted(state.io, sensitive)
        else:
            result = wholeprog.reference_call(
                ref,
                pcs[name],
                a=a,
                reg=harness.entry_regs(a),
                volatile=volatile,
                log=True,
                bank=bank,
                dev=dev,
            )
            if result["halt"] != "return":
                raise ValueError(f"reference failed to return from {call}")
            want = harness._wanted(((addr, v, w) for addr, v, _, w in result["log"]), sensitive)
        if got != want:
            raise ValueError(f"call {index} {call} I/O {got} expected {want}")
        live = []
        for addr, (data, i) in cells.items():
            if data[i] != ref[addr]:
                raise ValueError(f"call {index} RAM at {addr:#x}: {data[i]} expected {ref[addr]}")
            live.append([addr, data[i]])
        rows.append({"entry": name, "a": a, "io": list(map(list, got)), "live": live, "trap": None})
    return {"state": state.label, "calls": rows}


def execute(args, kwargs, calls, code, info):
    """Compile each initialized header separately and check the complete call sequence."""
    states = kwargs["translation"].states or (provenance.State(None, args[0]),)
    if [s.label for s in states] != list(info["headers"]):
        raise ValueError("initialized headers do not match state labels")
    results = []
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "program.c"
        source.write_text(code)
        for state in states:
            (source.parent / "cgen.h").write_text(info["headers"][state.label])
            lib = harness.build(source, source.with_suffix(".so"))
            try:
                results.append(_replay(lib, args, kwargs, calls, info, state))
            finally:
                _ctypes.dlclose(lib._handle)
    return results
