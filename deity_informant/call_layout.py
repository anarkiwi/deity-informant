"""Project the native backend's call convention from its instruction provider."""

from functools import lru_cache

from deity_informant_6502 import isa
from deity_informant_6502.provider import Nmos
from deity_informant_6502.vm import PcodeMPU, PcodeVM, run_sub
from deity_informant_ir import Address, Site

REGS = {name.lower(): offset for offset, name in isa.REGISTER_NAMES.items() if name != "B"}
DATA = tuple(REGS[key] for key in ("a", "x", "y", "sp"))
INITIAL = tuple(PcodeVM(b"").reg)
ENCODING = {key: code for code, key in isa.OPCODES.items() if code not in isa.ILLEGAL_OPCODES}
_SIZE = 1 << PcodeMPU.ADDR_WIDTH
BRK_VECTOR = range(PcodeMPU.IRQ, _SIZE)
MAX_INSTRUCTION = max(isa.MODE_LEN.values())
BYTE_MAX = (1 << PcodeMPU.BYTE_WIDTH) - 1
_CALL = ENCODING["JSR", "abs"]
_RETURN = ENCODING["RTS", "impl"]
_CALL_BYTES = bytes([_CALL]) + bytes(isa.length(_CALL) - 1)


def _stack_effects():
    site = Site(Address("m", 0), "flat", 0)
    for code in isa.OPCODES:
        data = bytes([code]) + bytes(MAX_INSTRUCTION - 1)
        if isa.addresses(data, 0, 0, 0, 0, 0)["stack"]:
            yield code, Nmos.effects(site, data)


_STACK_OPS = dict(_stack_effects())
PUSHES = frozenset(
    op
    for op, ins in _STACK_OPS.items()
    if any(a.role == "stack" and a.direction == "write" for a in ins.accesses)
)
RETURNS = frozenset(op for op, ins in _STACK_OPS.items() if ins.operations[-1].opcode == "RETURN")
STACK_OPS = frozenset(_STACK_OPS)
_FRAME = tuple(
    a for a in _STACK_OPS[_CALL].accesses if a.role == "stack" and a.direction == "write"
)
SP = _FRAME[0].index.offset
_BASE = _FRAME[0].base.offset
STACK = range(_BASE, _BASE + _FRAME[0].modulus)
ENTRY_FLAGS = {reg: bit for reg, bit in isa.STATUS_BITS if reg not in (REGS["i"], REGS["d"])}


def _returns():
    """Resolve a zero frame and the provider's host-call sentinel with its own VM."""
    vm = PcodeVM(bytes(_SIZE))
    vm.mem[0] = _RETURN
    bias = vm.step(0, {}, isa.lift)
    vm.reg[:] = INITIAL
    return bias, run_sub(vm, 0, {}, isa.lift)


RETURN_BIAS, DUMMY_RETURN = _returns()


@lru_cache(maxsize=256)
def frame(sp, resume):
    """Stack writes and callee SP for a call continuing at resume."""
    vm = PcodeVM(bytes(_SIZE))
    vm.reg[SP] = sp
    pc = (resume - len(_CALL_BYTES)) % _SIZE
    vm.mem[pc] = _CALL
    vm.step(pc, {}, isa.lift)
    slots = isa.addresses(_CALL_BYTES, 0, 0, 0, sp)["stack"]
    return tuple((addr, vm.mem[addr]) for addr in slots), vm.reg[SP]


ENTRY_SP = frame(INITIAL[SP], DUMMY_RETURN)[1]


def return_slots(sp):
    """Stack addresses in the order a return reads them."""
    return isa.addresses(bytes([_RETURN, 0, 0]), 0, 0, 0, sp)["stack"]


def unused_stack(registers):
    """The inactive part of the caller's stack after a return."""
    return slice(STACK.start, STACK[registers[SP]] + 1)
