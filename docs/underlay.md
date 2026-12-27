# RAM below memory-mapped devices

A machine with a bank port shows a device or the RAM below it at the same address. The
`volatile` ranges of a translation name the addresses; `deity_informant.underlay` tells which of
the two each instruction reaches, so that a program using both keeps its RAM at its own
addresses: arrays, names and `.h` entries as for any other memory, beside `io_read` and `io_write`
of the device.

## Interface

What a port value means is the caller's:

```python
port = underlay.Port(io=frozenset({5, 6, 7}))           # the values that map the devices in
ran = underlay.runs(images, entry, port, calls)         # what the port maps, over some calls
if underlay.uses_ram(ran, port, volatile):
    facts = underlay.certify(images, entry, volatile, port, calls)
    synthetic = synth.synth(states, entry, (), facts, machine=port.machine(volatile))
under = underlay.Under(port, {entry: {port.value(m) for m in images}}, ran)
cgen.translate(..., volatile, proof=facts, synthetic=synthetic, under=under)
```

| name | meaning |
|---|---|
| `Port(io, dir=0, data=1, mask=7)` | the port `(data \| ~dir) & mask` of its two cells, and its values `io` that map the devices in; awhbitahl maps memory by the default cells and mask only |
| `runs(images, entry, port, calls)` | awhbitahl's banked run facts of flat memory, each call entered with its image's port |
| `uses_ram(ran, port, volatile)` | whether they reach a volatile address as RAM |
| `certify(images, entry, volatile, port, calls)` | the run facts of memory mapped by the port, for a program that does; its entry sets the port itself where it stores to it |
| `Under(port, entered, runs)` | what `translate` takes as `under`: the port's values where the program is entered, and the `runs` |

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

`Unmapped` also refuses, by its address, an instruction whose RAM access no fact bounds: the
helpers that find memory at run time (`rd`, `wr`) take a volatile address for the device's.

A table read below a device is one array over its extent and overrun entries: the bytes between
them that no run reads are its RAM too, not the device's.
