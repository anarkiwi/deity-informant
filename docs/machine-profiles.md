# Machine profiles

[retrochipmap](https://github.com/anarkiwi/retrochipmap) describes machines: their registers and
mirrors, volatile windows, regions, banking and what device reads answer. DI takes one to name
the accesses of a lift or of a run. The CPU provider determines each access's direction, address,
value and order. Names never replace the bus address.

## Lifting

```python
from retrochipmap import machine

target = machine("c64").with_labels("ram", "vectors").with_banks("SID", [0xD420, 0xDE00])
memory = target.spaces["memory"]
devices, volatile = memory.model, memory.volatile
```

Pass `devices` to `cgen.Translation`, and the same `volatile` ranges to lifting and certification.

- `memory.model` names registers only, so a device read may be any byte. `memory.devices` also
  says what the reads answer. The lift then holds each read to its register's values, and keeps
  the reads that change a chip ([Devices](wholeprog.md#static-proofs)).
- `with_labels` also names memory the firmware uses. Leave it out where the program keeps data of
  its own there.
- `with_banks` adds chips at more addresses. They take priority over mirrors and are numbered in
  order from 2.

The [synthetic replay suite](lift-quality.md) uses the C64 with these labels. A host supplies the
addresses of any extra chips.

## Observing a flat program

`Machine.observe` builds the observer that [`Program.run`](instruction-programs.md) takes. Each
access to a register becomes an `Event` of its address space, address, direction, value, name and
index.

```python
events = []
observe = machine("spectrum48").observe(events.append)
# program.run(memory_image, registers, entry, stop, limit=100, observe=observe)
```

An observer keeps the selections of indexed registers such as the AY-3-8912's, so use one observer
for consecutive calls.

For memory-mapped devices, such as the Vectrex's VIA, also give `Program` the `volatile` ranges of
the machine's `memory` space.

A flat program has flat memory and scripted input. Video timing, DMA, cartridge banking, the
7800's mode latch and RAM aliases require a machine host.

## Machines and files

The [packaged machines](https://github.com/anarkiwi/retrochipmap#readme), the
[TOML files](https://github.com/anarkiwi/retrochipmap/blob/main/docs/files.md) that
`retrochipmap.load` reads for other boards, and
[what reads answer](https://github.com/anarkiwi/retrochipmap/blob/main/docs/reads.md) are
documented there.
