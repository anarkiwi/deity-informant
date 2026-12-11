# Machine records

A host that runs a program on its own machine (an emulator, an oracle) records each init and
call of the run, and `Program.check` replays the records against a lifted program: each call
of the lift runs from the machine's state before the record, its device reads answered from
the record's log, and is compared with the record. The layout is deity-informant's own:
`deity_informant/records.py` packs and unpacks it, `crates/di-py/src/records.rs` reads it.

## Record

One record per init or call, in run order, as a dict:

| Key | Meaning |
|---|---|
| `phase` | `init` or `call` (inits come first) |
| `halt` | how the record ended: `return` (to the caller), `cycles` (its cycle budget ran out) or `jam` |
| `reg` | the register file after it, as `Program.call` gives one (A, X, Y, SP and the flags) |
| `log` | its I/O accesses in order, `(addr, value, write)` |
| `ram` | the 64 KiB of RAM after it |

## Packed layout

`records.pack(origin, records)` packs a run's records, `origin` the RAM the first starts from,
into `records.Records`, seven byte strings:

| Field | Bytes | Content |
|---|---|---|
| `origin` | 65536 | the RAM the first record starts from |
| `meta` | 7 per record | phase code (`records.PHASES`: 1 init, 2 call), halt code (`records.HALTS` index), A, X, Y, SP, P |
| `log` | 4 per access | address (u16, little-endian), value, 1 for a write |
| `log_end` | 8 per record | one past the record's last access in `log` (u64, little-endian) |
| `idx` | 2 per change | the address (u16) of each RAM byte the record changed |
| `vals` | 1 per change | the value each byte of `idx` holds after the record |
| `delta_end` | 8 per record | one past the record's last change in `idx` (u64) |

A record's RAM is `origin` with every earlier record's changes and its own applied.
`records.unpack` restores the dicts.

## Checking

`records.check(prog, image, reg, records, port, max_cycles, accs, ret)` runs `prog`'s entry 0
once per call record (from `records.first_call`), from `image` and `reg`, with A from `accs`,
`port` (when given) stored to `$01` first, and `ret` the return address `Program.call` pushes.
It gives `[call, *mismatch]` for the first call the lift differs in, or None. A mismatch is,
in order of the checks:

| Mismatch | Meaning |
|---|---|
| `halt, want, got` | the lift ended otherwise than the record |
| `halted, want` | the record ran out of cycles (or jammed) and the lift ran on as far |
| `log, i` | the first access `i` of the lift's I/O log that differs from the record's |
| `reg, want, got` | A, X, Y, SP and the flags C Z I D V N differ |
| `memory, addr` | the first RAM byte that differs (the free stack, `$0100` up to SP, not compared) |

For interrupts recorded as records of their own, `Program.check` also takes `starts`
(`records.starts(rows)`, 7 bytes per record: entry u16, A, X, Y, SP, P: the record is an
interrupt entered with those registers) and `nested` (`records.nested(rows)`, 20 bytes per
interrupt taken inside a record: record u32, instruction count u32, log position u32, entry
index u16, A, X, Y, SP, P, depth).

The banked SMC oracle (`deity_informant.smc.banked`, [smc-scenarios](smc-scenarios.md))
records its runs this way; `banked.lift_check` checks a lift against them.
