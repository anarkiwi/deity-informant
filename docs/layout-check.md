# Layout check

`deity_informant.layout_check` checks that generated C keeps every byte of the original program
where the program has it: the [lifting rule](stack.md#lifting-deity-informant) on tables and
variables. It is the counterpart for storage of a round trip through source: the C's memory is
read back by original address and compared with the original machine, and the placement of the
C objects is judged from their compiled addresses. The tracking issue is
[#813](https://github.com/anarkiwi/deity-informant/issues/813).

It needs GCC and the `quality` extra, for pyelftools.

## The place table

The lift states, for the C of one start state, which bytes of which C object stand for which
bytes of the program. A `Place` is `count` bytes of the C object `expr` from its byte `offset`,
standing for `address + i * stride` of `bank` in `space`. A `Filler` is bytes of a C object that
stand for no byte of the program and hold zero.

`table(program)` renders the rows as a C file that includes one generated unit and defines
`di_places`, whose first member is `(const unsigned char *)&(expr) + offset`. The compiler
resolves every object, static ones included. The file is built only for the check and is not
part of the shipped C. Rows are per start state: a C array that stands for another range of the
program in another state has other rows there.

The check never reads names back. What exists comes from the object files, and where it is
comes from the pointers.

## What is checked

`check(program, drive, work)` builds in the directory `work` and returns a `Report`. Its
`findings` name the rule each breaks, and `verify()` raises `LayoutError` if there are any.

| Rule | Fails when |
|---|---|
| `undescribed` | a C object of the generated units has no row and no exemption |
| `uncovered` | rows cover only part of a C object, as for storage wider than a byte |
| `anonymous` | a data section of a unit holds bytes that belong to no object, such as a string literal |
| `symbols` | the shipped build sizes an object otherwise, or the unit changes once the table is compiled into it |
| `writable`, `described` | an exempt constant is writable, or an exempt object has rows |
| `table` | a row points outside every C object or names an address outside its space |
| `start` | before any call, a byte read through its pointer differs from the reference's memory |
| `running` | after a call it differs, and no verified reason lets it be stale |
| `filler` | a filler byte is not zero |
| `copied`, `mirrored` | one place has two pointers; the bytes differed at some boundary, or stayed equal |
| `aliased` | one pointer stands for two places |
| `split` | places `a` and `a + 1` are both stored and lie in different ELF symbols |
| `moved` | they lie in one symbol and their pointers do not differ by one, or the next byte of an object is an earlier place |
| `packed` | consecutive bytes of one object skip addresses that are not all instruction bytes |
| `unlisted` | a byte the C lacks has no reason |
| a reason's name | the reference run denies the reason stated for a byte the C lacks |

Objects are counted in a build of each unit with `ACCOUNTING` flags, in which every C object
keeps a symbol and its own section and the compiler makes no tables of its own. The shipped
build must give the same objects the same sizes. `Report.compiler` lists data only the shipped
build has and `Report.elided` the objects it dropped. Pointers are compared as integers.

Adjacency is over stored places. Two stored neighbours must be neighbours in one C object. A
byte between two stored runs that the C lacks needs a reason like any other, and then bounds two
objects legitimately. A strided object is legal exactly when the bytes it skips are instruction
bytes.

### Reasons for a missing byte

`claims` derives one reason per address from the lift's own facts: its instruction bytes, the
device ranges and the bytes its accesses read and write. The check tests each against the
accesses of the reference run.

| Reason | The lift's facts | The reference run must show |
|---|---|---|
| `code` | an instruction byte no access takes | no read or write of it |
| `untouched` | nothing takes it | no fetch, read or write |
| `folded` | read, never written | no write |
| `promoted` | read and written | no read in a call before that call wrote it |
| `dead` | written, never read | no read |
| `device` | in a device range | the machine has a device there |

A byte the C does hold may differ from the reference only under `promoted` or `dead`, verified
the same way: the lift drops a store nothing reads. `Report.omitted` and `Report.stale` count
bytes by reason.

### Exempt objects

`Program.exempt` maps a C object to one of four reasons: `state` (machine state with no address,
such as CPU registers), `host` (storage of the host interface), `derived` (a constant the lift
computed, such as an index map or the base of a window, which must be read-only) and `table`.

## Driving a check

`drive(library, trace)` is a generator. It yields a `Boundary` with the reference's memory by
`(space, bank)` before any call, then calls an entry of the library and of the reference and
yields again. It calls `trace.call()` before each call and reports the reference's accesses with
`trace.fetch`, `trace.load` and `trace.store`.

```python
from deity_informant import layout_check

program = layout_check.Program(
    units=[unit], table=unit, places=places, spaces={("m", 0): 65536},
    claims={("m", 0): stated}, code={("m", 0): code}, device={("m", 0): device},
)
layout_check.check(program, drive, work).verify()
```

## Targets

| Target | Entry point | Rows | Reference |
|---|---|---|---|
| 6502 translations | `cgen.layout_harness.check` | `info["places"]` of `cgen.translate`, per start state | `deity_informant_6502.vm.PcodeVM` with its data accesses traced |
| Flat programs (Z80, 6809, 68000, Z-machine) | `portable_layout.check` | `ram` is the whole RAM at its own addresses | `portable.Program.run` with `observe` |

`info["places"]` holds, per state label, `rows` of `[expr, element, address, count, stride]`
and `filler` of `[expr, element, count]` for the storage the state's module keeps, the `derived`
constants, and runs of instruction bytes and of the bytes the certified facts read and write.
The header holds what `init` leaves, so the reference runs `init` before the first comparison.
The rows come from the storage objects as they are after every storage decision and from the
globals each state's module still declares, which is what is rendered to C.

An array that holds a window of a table, a different one in each start state, gets no special
treatment. Its rows give each byte its true address in that state, the rules hold within the
state, and the bytes of the table outside the window are missing bytes that need a reason the
state's reference run bears out. Zero padding up to the longest window is filler.
The stack page is claimed as `promoted`, which certification requires of it. The return
addresses of calls are control state and are not traced.

A flat program's RAM is loaded by the host, so its start comparison follows the load and shows
that `ram` is one object at the program's own offsets. Its register file is exempt as `state`.
A provider that keeps a stack in the RAM, as the Z-machine's does past the story, has it
compared with the rest. Code a program writes is data like any other: the check covers it where
a data access takes it.

`tools/layout_sweep.py` runs the 6502 check over assembly sources defined in Python files and
writes each source's findings, and where `info["memory"]`, `info["strides"]`,
`info["indices"]`, `info["windows"]` and `info["padding"]` disagree with the rows.

```sh
python tools/layout_sweep.py tests/test_extents.py --accs 0 1 --report build/layout.json
```
