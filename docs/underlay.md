# RAM below memory-mapped devices

A machine with a bank port shows a device or the RAM below it at the same address. The
`volatile` ranges of a translation name the addresses; `deity_informant.underlay` tells which of
the two each instruction reaches, so that a program using both keeps its RAM at its own
addresses: arrays, names and `.h` entries as for any other memory, beside `io_read` and `io_write`
of the device.

## Interface

For a program that uses RAM below a device, supply the port mapping and original
post-init states. This example takes a single play entry and one call count
per state in `calls`. Use `None` for an unbounded run when the entry reads
no device.

```python
from deity_informant import cgen, underlay

images = [state.memory for state in states]
port = underlay.Port(io=frozenset({5, 6, 7}))
ran = underlay.runs(images, entry, port, calls)
facts = underlay.certify(images, entry, volatile, port, calls)
under = underlay.Under(port, {entry: {port.value(m) for m in images}}, ran)
inputs = cgen.Translation(states=states, proof=facts, under=under)
c, header, info = cgen.translate(image, [(entry, "play")], volatile, translation=inputs)
```

| name | meaning |
|---|---|
| `Port(io, dir=0, data=1, mask=7)` | the port `(data \| ~dir) & mask` of its two cells, and its values `io` that map the devices in; deity-informant-evidence maps memory by the default cells and mask only |
| `runs(images, entry, port, calls)` | deity-informant-evidence's banked run facts of flat memory, each call entered with its image's port |
| `uses_ram(ran, port, volatile)` | whether they reach a volatile address as RAM |
| `certify(images, entry, volatile, port, calls)` | the run facts of memory mapped by the port, for a program that does; its entry sets the port itself where it stores to it |
| `Under(port, entered, runs)` | the `under` field of `cgen.Translation` holds the port's values where the program is entered, and the `runs` |

A program that uses RAM below a device needs `proof` from `certify`: facts of flat memory hold the
device's registers for that RAM, and are refused (`underlay.Unmapped`). One that does not has
flat facts, and its C is what it is without `under`.

## What an instruction reaches

`below` gives each instruction the port values it runs with. Those of the runs are the banked
facts' own. `follow` carries them along the transfers into code only synthetic facts reach: a
store to the data cell leaves the constant loaded just before it, one more or less for `INC`
and `DEC`, a value the run facts prove, or else any; a store to the direction cell leaves any.
What a synthetic run finds in the port is one example and proves nothing.

| space | the port there | the C |
|---|---|---|
| `io` | maps the devices in | `io_read`, `io_write` |
| `ram` | maps them out | a memory access; a throw-away read is dropped |
| `either` | both, by the run | a test of the port where it runs: the device or memory |
| none | not proven | a trap where the address is volatile (`("unmapped", pc)`), else a memory access |

The test reads the port's cells, which the C keeps as state: the host leaves them as the machine
would find them at each call, or the entry sets them itself. Under facts of flat memory they are not
proven to hold the port, and such an instruction traps as one with no proven port does.

An instruction folded from several copies reaches what all of them do. A path no run takes that
goes on into code of the runs with a port those never have there traps before it does (`unrun`),
where that code uses a device's address.

The lowering checks whether an access that may select RAM under a device
has a proven address set. An unresolved overlap with a device range raises
`underlay.Unmapped` with the instruction address. Overlapping accesses to
RAM share the same initialized storage, including reads that span a table
boundary.
