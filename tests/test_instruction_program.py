"""Check flat instruction lifting independently of the native NMOS pipeline."""

from hashlib import sha256
import shutil

import deity_informant_ir as ir
from deity_informant_6502.provider import Nmos
from jennings.devices.mpu6502 import NativeMPU
import pytest

from deity_informant import call_layout, wholeprog
from deity_informant.portable import Program
from deity_informant.portable_replay import compiled
from deity_informant.smc.asm import assemble


def _native():
    if not shutil.which("mlir-opt"):
        pytest.skip("LLVM 22 is required to compile the MLIR")


def _routine():
    return assemble(
        """
entry: LDA #254
       JSR increment
       BCS done
       LDA #1
       JMP done
increment: CLC
       ADC #2
       RTS
done:  NOP
""",
        0x1000,
    )


def _program():
    return wholeprog.PortableProgram(Nmos)


def test_provider_slots_call_and_snapshot():
    memory, labels = _routine()
    start, stop = labels["entry"], labels["done"]
    program = _program()
    graph = program.discover(memory, [start], stops=[stop])
    kinds = {e.transfer for e in graph.edges}
    assert {"continuation", "return", "call", "cbranch", "fall"} <= kinds
    assert all(e.target is None for e in graph.edges if e.transfer == "return")
    digest = sha256(memory).hexdigest()
    scope = ir.Scope(
        "nmos",
        digest,
        (ir.State("start", digest),),
        (ir.Entry(ir.Address("m", start), ()),),
        (),
        (),
        "flat",
        "none",
        "entry",
        "disabled",
        ir.Finite((1,)),
    )
    snap = ir.Snapshot(
        version=ir.VERSION, scope=scope, graph=graph, evidence=(), results=(), correspondence=()
    )
    assert ir.decode(ir.encode(snap)) == snap
    state = (memory, call_layout.INITIAL, start, stop)
    result = program.run(*state, limit=6)
    cpu = NativeMPU(memory=list(memory), pc=start)
    cpu.sp = call_layout.INITIAL[call_layout.SP]
    for _ in range(result.steps):
        cpu.step()
    assert result.steps == 6
    assert result.pc == cpu.pc == stop
    assert result.memory == bytes(cpu.memory)
    assert result.registers[call_layout.REGS["a"]] == cpu.a == 0
    assert result.registers[call_layout.SP] == cpu.sp
    assert result.registers[call_layout.REGS["c"]] == 1
    _native()
    with compiled(program) as runner:
        assert runner.run(*state, limit=6) == result
        with pytest.raises(TimeoutError):
            runner.run(*state, limit=5)
        changed = bytearray(memory)
        changed[start + 1] = 1
        with pytest.raises(ValueError, match="unlifted"):
            runner.run(changed, *state[1:], limit=6)


def test_layout_and_bounds():
    slots, new_sp = call_layout.frame(0, 0x1235)
    assert list(slots) == [(0x100, 0x12), (0x1FF, 0x34)]
    assert new_sp == 0xFE
    memory, labels = _routine()
    entry = labels["entry"]
    program = _program()
    assert (program.register_bytes, program.fetch_bytes, program.stride) == (
        len(call_layout.INITIAL),
        call_layout.MAX_INSTRUCTION,
        8,
    )
    with pytest.raises(TypeError, match="Provider"):
        Program(type("Duck", (), {"effects": Nmos.effects, "register_bytes": 8}))
    with pytest.raises(ValueError, match="layout"):
        Program(Nmos, memory_bytes=1)
    with pytest.raises(ValueError, match="address width"):
        Program(_tiny((), address_bits=32))
    with pytest.raises(ValueError, match="image"):
        program.discover(b"", [0])
    with pytest.raises(ValueError, match="outside"):
        program.discover(memory, [-1])
    with pytest.raises(ValueError, match="register"):
        program.run(memory, b"", entry, entry, limit=1)
    with pytest.raises(ValueError, match="boundary"):
        program.run(memory, call_layout.INITIAL, entry, 65536, limit=1)
    with pytest.raises(ValueError, match="unlifted"):
        program.run(memory, call_layout.INITIAL, entry, 0, limit=1)
    with pytest.raises(TimeoutError):
        program.run(memory, call_layout.INITIAL, entry, 0, limit=1, discover=True)
    with pytest.raises(ValueError, match="unused"):
        program.run(memory, call_layout.INITIAL, entry, entry, limit=1, inputs=b"x")
    with pytest.raises(NotImplementedError, match="external"):
        program.discover(bytes([2]) * 65536, [0])


def _tiny(ops, **facts):
    class Tiny(ir.Provider):
        name = "tiny"
        register_bytes = 2
        fetch_bytes = 1
        address_bits = facts.get("address_bits", 8)

        @staticmethod
        def effects(site, data):
            at = ir.Value("c", site.pc.offset, 1, ())
            fetch = ir.Access(0, 0, "fetch", "opcode", 1, at)
            return ir.Instruction(site, (ir.Span(site.pc, 1),), ops, (fetch,))

    return Tiny


def _program_of(ops):
    return Program(_tiny(ops))


def test_widened_arithmetic_and_wrapping_pc():
    byte = ir.Value("r", 0, 1, ())
    word = ir.Value("r", 0, 2, ())
    program = _program_of(
        (
            ir.Op(ir.Opcode.INT_MULT, (byte, byte), word),
            ir.Op(ir.Opcode.BRANCH, (), aux=0),
        )
    )
    state = (bytes(256), b"\xff\x00", 255, 0)
    program.discover(state[0], [255], stops=[0])
    result = program.run(*state, limit=1)
    assert result.registers == b"\x01\xfe"
    _native()
    with compiled(program) as runner:
        assert runner.run(*state, limit=1) == result


@pytest.mark.parametrize(
    "opcode,space,offset,width,error",
    [
        (ir.Opcode.BRANCHIND, "r", 0, 2, "transfer"),
        (ir.Opcode.RETURN, "r", -1, 1, "offset"),
        (ir.Opcode.RETURN, "r", 2, 1, "register"),
        (ir.Opcode.RETURN, "c", 256, 1, "offset"),
        (ir.Opcode.RETURN, "u", 0, 1, "temporary"),
        (ir.Opcode.LOAD, "c", 0, 1, "access"),
    ],
)
def test_reject_invalid_effects(opcode, space, offset, width, error):
    program = _program_of((ir.Op(opcode, (ir.Value(space, offset, width, ()),)),))
    with pytest.raises(ValueError, match=error):
        program.discover(bytes(256), [0])


def test_volatile_ranges():
    """Fixed and computed data addresses reach the device or the RAM by the same ranges."""
    _native()
    memory, labels = assemble(
        """
entry: LDX #2
loop:  LDA $D0FE,X
       STA $2FFE,X
       INX
       CPX #4
       BNE loop
       LDA $3010
       STA $2000
       STA $3011
done:  NOP
""",
        0x1000,
    )
    image = bytearray(memory)
    image[0xD0FE:0xD102] = bytes.fromhex("aa bb cc dd")
    program = wholeprog.PortableProgram(
        Nmos, volatile=((0x3000, 0x3002), (0x3010, 0x3012), (0xD101, 0xE000))
    )
    args = bytes(image), call_layout.INITIAL, labels["entry"], labels["done"]
    options = {"limit": 99, "inputs": b"\x11\x22"}
    result = program.run(*args, discover=True, **options)
    data = [p for p in result.ports if p[0] == "out" or p[1] in (0xD101, 0x3010)]
    assert data == [
        ("out", 0x3000, 0xCC),
        ("in", 0xD101, 0x11),
        ("out", 0x3001, 0x11),
        ("in", 0x3010, 0x22),
        ("out", 0x3011, 0x22),
    ]
    assert result.memory[0x2000] == 0x22 and result.memory[0x3000:0x3012] == bytes(18)
    with compiled(program) as runner:
        assert runner.run(*args, **options) == result
    with pytest.raises(ValueError, match="volatile range"):
        Program(Nmos, volatile=((5, 5),))
