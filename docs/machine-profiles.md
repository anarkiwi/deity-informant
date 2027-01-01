# Machine profiles

A profile describes static address decoding. DI uses the C64 profile for
the PSID scorecard. A flat program can use any profile as an access observer.
The CPU provider determines the access direction, address, value and order.
The observer adds register names and preserves the original bus address.

```python
from deity_informant.profiles import builtin, load

profile = builtin("c64").with_banks("SID", [0xd420, 0xde00])
memory = profile.spaces["memory"]
devices, volatile = memory.model, memory.volatile
part = profile.resolve("memory", 0xd423, "write").part
assert (part.name, part.width, part.shift, part.mask) == ("SID2_V_PW", 12, 8, 15)

events = []
observe = builtin("spectrum48").observe(events.append)
# program.run(memory_image, registers, entry, stop, limit=100, observe=observe)
```

Pass `devices` to `cgen.Translation` and the same volatile ranges to lifting
and certification. The PSID scorecard uses the chip bases supplied by
`pypsid`. An explicit extra bank takes priority over mirrors. The first
bank retains its name and extras are numbered in declaration order.
Machine callbacks, bank-switching logic and dynamic timing remain with
the host. The static model has no read-side effects of its own.

## Packaged profiles

| Key | Scope and source |
|---|---|
| `c64` | Canonical names, repeated registers, volatile windows, mirrors and SID field packing from [Vagrant Moses](https://github.com/anarkiwi/vagrant-moses/releases/tag/v0.72.0) |
| `spectrum48` | [ZX Spectrum 48K](https://worldofspectrum.org/faq/reference/48kreference.htm) screen and attribute regions, even ULA ports with separate read and write names |
| `spectrum128` | [ZX Spectrum 128K](https://worldofspectrum.org/faq/reference/128kreference.htm) regions, ULA, memory bank port and the AY-3-8912's registers by selection. The chip and bank ports are matched at odd addresses only, as an access that selects two devices has one name. |
| `vectrex` | [Vectrex](http://www.playvectrex.com/designit/chrissalo/bios.asm) cartridge, RAM and system ROM regions and the memory-mapped VIA with its mirrors |
| `atari2600` | [TIA, RIOT](https://www.atariage.com/2600/programming/2600_101/docs/stella.html) and principal RAM with partial address decoding |
| `atari7800` | [Native 7800](https://7800.8bitdev.org/index.php/7800_Software_Guide) TIA, MARIA, RIOT and principal RAM windows, including the conventional INPTCTRL setup address |

The fixtures use flat memory and scripted input. They exercise lifting,
named access traces and compiled execution. Video timing, DMA, cartridge
banking, the 7800 mode latch and RAM alias emulation require a machine host.

## External files

`load(path)` reads JSON. Version 1 requires a source string and one or
both of the independent `memory` and `port` spaces. All numbers are
unsigned. Ranges include their start and exclude their end. Names must
be identifiers. See the [Spectrum example](https://github.com/anarkiwi/deity-informant/blob/main/deity_informant/data/spectrum48.json).

| Optional entry | Row format |
|---|---|
| `volatile` | `[start, end]` |
| `regions` | `[start, end, name]` for `space.region(address)` |
| `registers` | `[address, name]` |
| `fixed` | Names of hardware registers that retain their identity in scalar storage, such as a CPU bank port |
| `groups` | `[base, stride, count, selector, field_names]` with consecutive byte fields per item |
| `parts` | `[register_name, logical_name, width, shift, mask]`, contributing `(byte & mask) << shift` |
| `fields` | `[register_name, field_name, mask]` for disjoint masks in bus bit positions |
| `mirrors` | `[start, end, period]` mapping onto the first period |
| `banks` | Object mapping a device key to `[primary, size]` |
| `decode` | `[mask, match, read_name, write_name]` matches `address & mask == match`. A null name disables that direction. |
| `latches` | `[select_name, data_name, names]` where the value last written to the select register picks the name of a data access. A value beyond the names leaves `data_name`. |

Only `observe` applies latches, as a name then depends on earlier writes. An observer keeps its
selections, so use one observer for consecutive calls. On a board with two AY chips, a write
that switches chips leaves `data_name` until the next register selection, and both chips'
registers have the same names.

Use `profile.resolve(space, address, direction)` for direction-dependent
rules. Named canonical registers have priority. The generic
`devices.Model` contains only direction-independent register identities.
Masked rules also contribute to the volatile ranges.

## Refreshing the C64 data

Run `uv run --script tools/export_c64.py` to regenerate the profile and
`uv run --script tools/export_c64.py --check` to compare it byte for byte.
The exporter pins the source package. Vagrant Moses is only needed for
regeneration and the optional dejennings commands.
