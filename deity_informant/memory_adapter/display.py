"""VIC-II memory selections for snapshots and cycle-aligned CPU bus accesses."""

import numpy as np


def _ram(addr):
    return (addr & 0x7000) != 0x1000


def _regions(vic, cia, read):
    """Yield (enabled, base, size, role, pointer) for scalar or vector registers."""
    bank = (~cia(0) & cia(2) & 3) << 14
    ctrl, sprites, layout = vic(0x11), vic(0x15), vic(0x18)
    screen = bank + ((layout & 0xF0) << 6)
    extended = (ctrl & 64) != 0
    bitmap = (ctrl & 32) != 0
    valid = ((ctrl & 16) != 0) & ((extended == 0) | ((bitmap == 0) & ((vic(0x16) & 16) == 0)))
    text = valid & (bitmap == 0)
    yield text & _ram(screen), screen, 1000, "screen text", None
    yield valid & bitmap & _ram(screen), screen, 1000, "bitmap colours", None
    start = bank + ((layout & 8) << 10)
    yield valid & bitmap, start, 4096 + 3904 * _ram(start + 4096), "bitmap", None
    start = bank + ((layout & 14) << 10)
    yield text & _ram(start), start, 2048 - 1536 * extended, "character set", None
    for i in range(8):
        ptr = screen + 1016 + i
        active = ((sprites & (1 << i)) != 0) & _ram(ptr)
        if np.any(active):
            yield active, ptr, 1, f"sprite {i} pointer", None
            base = bank + read(ptr) * 64
            yield active & _ram(base), base, 63, f"sprite {i} data", ptr


def snapshot(mem, state):
    """RAM extents selected at a single machine state."""
    for active, start, size, role, ptr in _regions(
        lambda a: int(state.vic[a]), lambda a: int(state.cia2[a]), mem.__getitem__
    ):
        if active:
            if ptr is not None:
                name = f"{role} via ${ptr:04X}"
            elif role.endswith("pointer"):
                name = role
            elif role in ("screen text", "bitmap colours"):
                name = f"screen matrix at ${start:04X} ({role})"
            else:
                name = f"{role} at ${start:04X}"
            yield start, start + size, name, role == "screen text"


def accesses(address, ram, colour, read):
    """Return role masks aligned with CPU addresses and RAM/colour selection masks.

    read(device, offset) supplies pre-access bytes at each row, with scalar VIC
    and CIA2 register offsets and per-row RAM addresses for sprite pointers.
    """
    addr = np.asarray(address, dtype=np.int64)
    if addr.ndim != 1:
        raise ValueError("expected a vector of addresses")

    def values(device, offset):
        return np.broadcast_to(np.asarray(read(device, offset), dtype=np.int64), addr.shape)

    regions = _regions(
        lambda a: values("vic", a),
        lambda a: values("cia2", a),
        lambda a: values("ram", a),
    )
    roles = {"colour": np.broadcast_to(np.asarray(colour, dtype=bool), addr.shape)}
    for active, base, size, role, _ in regions:
        roles[role] = active & ram & (addr >= base) & (addr < base + size)
    return {name: mask for name, mask in roles.items() if mask.any()}
