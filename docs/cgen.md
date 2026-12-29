# Machine code as C

See [MLIR experiments](mlir-experiments.md) for capture, schedule search and paired validation.
See [decompilation evidence](planner.md) for recording and querying planner checkpoints.

`deity_informant.cgen` translates the entry points of a 6502/6510 program to C99, structured
with a `goto` exactly at each edge that has no structured form (*Structuring*): a `.c` holding only the code and a `.h` holding the data (each memory region's origin,
length and initial bytes). The `.c` names nothing by address or content, nor any value init
leaves (*Init*), so two programs with the same code and different data, or the same program at
another origin, give a byte-identical `.c`. Every path the static lift reaches is translated; one it cannot express calls `trap(k)`.

## LLVM tools

C generation requires the [native extension](native.md) from a wheel or checkout.
It runs `mlir-opt`, `mlir-translate`, `opt` and `di-state` from `PATH`. If any
are missing, the runner uses Docker and builds the `di-mlir:llvm22-feedback` image on first use.
The wheel and source distribution include the Docker build context and the C++ source
of `di-state`, the LLVM memory optimizer and ScalarEvolution analyzer.

For a local installation with the [LLVM apt repository](https://apt.llvm.org/) enabled,
run these commands in the Python environment where you installed deity-informant.

```bash
sudo apt-get install g++ llvm-22-dev llvm-22 mlir-22-tools
mkdir -p "$HOME/.local/bin"
src=$(python -c 'from importlib.resources import files; print(files("deity_informant") / "_llvm")')
sh "$src/build-di-state.sh" "$HOME/.local/bin/di-state"
export PATH="$HOME/.local/bin:/usr/lib/llvm-22/bin:$PATH"
```

Rebuild the executable after upgrading deity-informant. From a checkout the same script
is `docker/build-di-state.sh`. Set `LLVM_CONFIG` and `CXX` to override `llvm-config-22` and
`g++`.

## Translation

```python
from deity_informant import cgen
from awhbitahl.provenance import State

states = [State(k, memory, io, stored) for k, (memory, io, stored) in enumerate(runs)]
c, h, info = cgen.translate(image, [(0x1003, "tick")],
                            volatile=[(0xC000, 0xC020)], sensitive_reads=(),
                            facts=None, loaded=(0x1000, 0x1B5F), header="prog.h",
                            states=states, prologue="init")
```

```bash
python -c "from pathlib import Path; from awhbitahl import provenance; \
from deity_informant.cgen.__main__ import write_states; \
img = bytearray(0x10000); img[0x1000:0x1B5F] = Path('prog.bin').read_bytes(); \
write_states(provenance.starts(img, 0x1000, [(0xC000, 0xC020)], [0, 1, 2]), Path('out/states'))"
python -m deity_informant.cgen prog.bin --org 0x1000 --entry 0x1003:tick \
    --state out/states/0.json --state out/states/1.json --state out/states/2.json \
    --prologue init --volatile 0xC000-0xC020 -o prog.c --header prog.h
python tools/cgenplay.py prog.bin --org 0x1000 --entry 0x1000:init --entry 0x1003:tick \
    --init init --calls init:0,tick:0*3000 --volatile 0xC000-0xC020 -o out/   # translate + check
```

| Input | Meaning |
|---|---|
| `image` | the 64 KiB memory every entry starts from (the load image over power-on RAM) |
| `entries` | `(pc, name)`: each becomes `void name(uint8_t a)`, `a` the accumulator, or `void name(uint8_t a, uint8_t p)` where its code reads a flag before writing it (`info["status"]`) |
| `volatile` | `[(lo, hi)]` I/O ranges (`hi` exclusive): their writes are kept in order |
| `sensitive_reads` | I/O addresses whose reads are kept, throw-away reads included |
| `facts` | `awhbitahl.trace.Facts`, used only for targets of computed jumps the code does not resolve (below) |
| `loaded` | the `[lo, hi)` bytes the program was loaded to (default: its code span) |
| `header` | the name the `.c` includes |
| `states` | `awhbitahl.provenance.State`s (a label, the 64 KiB memory, the volatile accesses `(addr, value, write)` to replay first, the addresses written to leave it): the entries are lifted from every one, one `.h` each by its label (*Init*; none: from `image`) |
| `prologue` | the name of the `void` function replaying a state's volatile accesses (none: no such function) |
| `devices` | what the volatile addresses answer (*Devices*; default `None`: any byte) |
| `lines` | mark the `.c` with `#line` directives naming what each line's code comes from (*Translation cost*; CLI `--lines`) |
| `proof` | the certified run facts of every start state (`awhbitahl.facts.Facts`; default none) ([certified](certified.md)) |
| `synthetic` | play's synthetic facts (`awhbitahl.synth.Synthesized`; default none): joined to `proof` for the code's paths only, its unreachable sides folded ([certified](certified.md)) |
| `under` | the bank port that maps the devices, and where runs show it to (`underlay.Under`; default none: `volatile` addresses are always the devices'; needs `proof`) ([underlay](underlay.md)) |
| `live` | `[(lo, hi)]` bytes the caller reads between calls: their stores are kept though no entry reads them back (*Live bytes*; default none; not with `proof`; CLI `--live LO-HI`) |
| `layout` | what the caller knows the program's data to be: `cgen.layout.Table` each, or tuples of its fields (*Layout names*, *Named values*; default none) |

`info` holds the stage times (`lift`, and of it `lift.tables` the table layout, `lift.synthetic`
a callable giving the synthetic facts and `lift.native` the native lifts, `lifts` of them: one
along the proof's runs, one along the joined paths, and one more where a store only synthetic
runs make is lowered as unrun; `mlir`, `layout`,
`structure`, `print`), the native lift's
phase times (`phase_times`: `{phase: seconds}` for `discover`, `vsa`, `inst.find`, `plan`,
`emit`, `opt` and others, each summed over its runs and threads and including
the phases it runs, as `discover` holds `vsa`), how many arithmetic idioms were read as
one operation (`idioms`: `{"add", "sub", "shl", "shr", "store"}`, [arithmetic](arithmetic.md)),
the regions
`[(origin, length)]`, the code span, the traps in the `.c` (`{k: ("deopt", pc)}` or `("ind", pc,
...)` for a computed jump with no target) and what each stands for (`trap_info`, *Trap
metadata*), the traps the runtime's access helpers may take (`runtime_traps`: `{OOB_TRAP:
"unheld"}`, a byte no array holds that would not keep its value), the accesses past their
table's extent (`overruns`, *Table extents*), the pointer accesses no address set bounds
(`unbounded`, *Memory*), the computed jumps resolved from the code (`jumps`),
per `(zp),Y` access the words its pointer may hold where the lift finds a set of them
(`ptr_sets`, `{pc: [word]}`, every lift's), the fact edges used, the lift's `stats`, whether
some access has an unknown address and the
`structure` counts: C `functions` (and the identical ones `folded` into them) and the
`gotos` printed, the `provenance` of the printed constructs in the machine code (below), the instruction
starts translated (`starts`), the cells held as C variables (`state`, *State*) and, with
start states, `"replayed"` (`prologue`, with a prologue) and each state's `.h` by its label (`headers`), and what the `.c` prints per
original instruction and per check (`emission`, *Translation cost*).

The host supplies `uint8_t io_read(uint16_t)`, `void io_write(uint16_t, uint8_t)` and
`void trap(uint16_t k)`, which must not return (`longjmp`, or abort the call). A call that
traps has made every device access before the trap, in order; what it leaves in memory is not
specified, as a store it would have overwritten later may be gone. Each entry
starts as `wholeprog`'s `Program.call` does: `X = Y = 0`, `I` and `D` clear, `SP = $FD`
below the caller's return address. `C`, `Z`, `V` and `N` are what the host's code before the
call leaves: an entry whose code reads one before writing it takes the status byte `p` (bit
0 `C`, 1 `Z`, 6 `V`, 7 `N`; `info["status"]` lists those entries), the others take `a`
alone. `deity_informant/cgen/harness.c` is a host harness; it passes `p = 0`, the flags `Program.call`
starts with.

### Live bytes

The `.c` keeps what its own entries observe, so a store no entry's code reads back is dropped
([step 4](#pipeline)). A routine translated without the code that reads its results loses
them: `STA $4000` / `RTS` alone is an empty function. Either translate the readers too, as
entries of the same call, or name the bytes with `live`:

```python
c, h, info = cgen.translate(image, [(0xB4B8, "routine")], volatile=[(0xD000, 0xE000)],
                            live=[(0x0000, 0x0100), (0x0200, 0xD000), (0xE000, 0x10000)])
```

The caller finds a live byte in the arrays the header lists (`CGEN_REGIONS`, with
`CGEN_REGIONS_ORG` and `CGEN_REGIONS_LEN`) or, where the byte is a variable, by its name in
`info["state"]["vars"]`. Leave page 1 out unless the stack bytes themselves matter: the
return addresses `JSR` pushes are not in the C. The registers and flags a routine leaves
are not memory: to observe them, enter it through a stub that calls it and stores them in
live bytes.

The memory a routine starts from is `image`, so a byte no entry stores is a constant of the
code: a repeat count another routine sets prints as the image's count, and tests of it fold.
Give such an input as `states` (*Init*): memories holding two or more of its values, each
naming its address in `stored`.

## Pipeline

1. **Lift.** `wholeprog.lift(image, entries, volatile, facts, entry_sp=0xFD, loaded)`,
   static: no facts but the targets of computed jumps the code does not resolve; the entry SP
   is the calling convention below and `loaded` ends every table
   ([wholeprog](wholeprog.md#static-proofs), *Table extents*, *Stack extent*), with `fold=True`
   ([wholeprog](wholeprog.md#pipeline), *Tail calls*, *Instances*): a routine fallen or jumped
   into is a tail call of it, code two functions share at their entry height is a function, and
   copies of one routine, whole blocks that differ only in their operands (unrolled
   per-voice code), are one function of the copy's index, its operands
   `base + stride * k`. Functions are
   named by ascending entry PC, deopts become `trap(k)` with `k` numbered in the order the
   lift's functions and blocks meet them; a deopt of an instance function is one trap for every
   copy (`("deopt", pc, function)`, the first copy's start). With start states the entries
   are lifted from them (*Init*).
2. **MLIR** (`emit.py`). Each lifted function is a private `func.func` taking and returning the
   register file as values; its registers, stack slots and block-crossing temporaries are
   rank-0 `memref.alloca`s, memory one global `@M`, volatile accesses `io_read`/`io_write`
   calls. Each entry is a public function calling its body with the entry registers. A call of
   a function the lift calls from more than one site carries `no_inline`, unless it is a
   continuation function (handed its return address, [wholeprog](wholeprog.md#pipeline)): each
   call is then specialized to its constant return address, so the inline arguments it reads
   through it are constant code bytes and its return a branch; a trap returns `ub.poison`, as
   `trap` does not return.
3. **Optimize** (`mlir.py`). Upstream passes only: `canonicalize`, `mem2reg`, `inline`,
   `symbol-dce`, `cse`, `sccp`, printed in generic form as a `cf` CFG (`cf.br`, `cf.cond_br`,
   `cf.switch` with block arguments). The inliner honours `no_inline`, so a callee with one
   call site is inlined and the others stay functions; when optimization leaves a `no_inline`
   callee with one call site the pipeline runs again with that call inlinable.
   Scalar optimization is LLVM's (`llvmopt.py`), a round trip in one
   `mlir-opt | mlir-translate | opt | mlir-translate` pipeline the printer's module runs
   (`printer.Module.combine`) on its functions printed back to generic form (`mlir.generic`),
   once it has read each result a lifted function returns unchanged from a parameter as the
   argument its call passes. Lowering makes each `memref`
   access a call of an external `@__ld.G`/`@__st.G`, numbers every location `loc("o":N:1)` (carried through LLVM IR
   as debug lines) and keeps each location's text, operation and discardable attributes in a
   table. A load of an opcode cell calls `@__ld.G.rLO_HI`, whose result's `range` is the hull
   of the opcodes the code stores in the cell; the lift's other value sets (registers, cells,
   tables) are of the program's data, which the `.c` does not depend on, so no pass is given
   them. Before the first trip each flag of the processor is put in one form (`flags.py`): the
   lift's bytes that are 0 or 1 are tested, inverted and subtracted as the `i1` they were made
   from, a tested bit of a byte is that byte shifted, and a branch decides on the flag itself,
   its sides swapped where it tested the inverse (`cgen.swapped` keeps the machine code's order
   for the structuring), so LLVM knows the flag on either side. LLVM's memory passes run first and alone (`MEMORY`: SCCP and
   CVP for the no-wrap flags that tell two offsets of one index apart, EarlyCSE over MemorySSA,
   GVN for what an equality decides, dead store elimination), on the calls as real loads and
   stores (`expose`, `hide`): a byte already loaded or stored on every way is not loaded again,
   and a store overwritten before anything reads it goes. GVN forwards no load: across a join
   or around a loop that makes a value the join must carry, a register where the byte is one.
   The native helper runs these passes per function and reuses LLVM's analysis managers.
   It repeats the group while loads and stores remain and their combined count decreases.
   The group only drops accesses, so each one left keeps its instruction. An access that may reach a
   volatile byte and a store made only inside the array it is bounded to stay calls there
   (`Module.optimize`), with what they do to memory declared (`EFFECTS`) and not that they return,
   since they may trap; every other pass sees
   calls, since InstCombine would merge accesses of different instructions. A load of bytes no
   store of the lift reaches is marked `!invariant.load`. Carries are then still spelled as the
   lift made them, and the words are read from the bytes
   ([words through LLVM](arithmetic.md#words-through-llvm)). On a second trip `opt` runs
   InstCombine (fixpoint unverified, as in the standard pipelines), EarlyCSE,
   CVP (`correlated-propagation`), `sink`, constraint elimination and InstCombine again: the
   facts of dominating conditions fold the carries and compares they decide (a value sunk to
   its one use there). When every multi-entry cycle in a function has two entries,
   `fix-irreducible` gives each cycle one head with a predicate selecting the entry.
   For wider cycles the C structurer keeps direct edges to avoid forwarding every entry's
   values through a chain of guards. LLVM's pass fails on a `switch` into such a
   cycle and on a block that enters it twice, so `break-crit-edges` runs before it, over these
   functions alone (`headed`). None of the passes duplicates, merges or reorders the lift's blocks, so the CFG
   keeps the machine code's layout the structuring reads. `ipsccp` is not run: the ranges it
   gives parameters turn compares into ones against odd constants (`(int8_t)x > -2`).
   `mlir-translate --import-llvm` brings the module back. Recovery rebuilds
   `func`/`cf`/`arith`/`memref`/`ub`: struct returns are multi-result `func.return`s and
   `func.call`s again (struct values, block arguments and selects split into fields), `i64`
   is `index`, compares keep their predicate numbers, flags (`nuw`, `nsw`, `exact`, `nneg`,
   `samesign`) are dropped, an `or disjoint` where the lift had an add (or xor) is that
   operation, a `cond_br` InstCombine swapped (a negated or non-canonical condition) gets its
   original successor order back, identified by the terminators' numbers, a commutative
   operation whose operands InstCombine reordered gets the original order back, by the
   numbers of the operands' definitions, and intrinsics
   become `arith` (`smax`/`smin`/`umax`/`umin` as `maxsi`/`minsi`/`maxui`/`minui`; `abs`,
   `fshl`/`fshr`, the saturating and overflow arithmetic, `ctpop`, `ctlz`, `cttz`, `bswap`,
   `bitreverse`, `ucmp`/`scmp` expanded). Every operation takes its number's location and
   attributes; one with no number (a merged location) takes the nearest numbered operation's
   in its def-use graph, users first. `mlir-opt --canonicalize --cse` verifies and tidies the
   result. The printer reads the new forms at their meaning: signed compares on `intN_t`
   casts, `min`/`max` as a compare and select of operands it names when not cheap, a
   select of a literal and zero as the product of its condition and the literal, a
   truncation below a byte as a mask.
4. **Liveness** (`printer.Module.prune`). MLIR's `--remove-dead-values` keeps what something
   observable needs, over the whole module (`unused.py`); what it has to be told is what is
   observable. After MLIR removes unused values, `unread_stores` checks every remaining
   store against reads in all entries and the caller's `Program.live` ranges. Stores to
   constant code remain checks. Removing a store can leave the value it takes unused,
   so the printer reruns dead-value elimination and recomputes the memory facts until
   no more stores disappear. A read that may meet no read-sensitive address and a table over the copies
   stand as `arith` operations while it runs, so an unused one goes. An entry returns nothing.
   Each parameter and result carries its place in the register file as an attribute
   (`cgen.at`), which names those left. In LLVM 22 the pass rewrites a `cf.cond_br` passing one
   value to both successors into an invalid branch, and drops the operands of calls in blocks
   it finds unreachable: a branch passes copies made for it alone and decides on an operation
   the pass cannot evaluate, both undone after.
   Before the LLVM round trip and after each dead-value pass, the printer checks
   every return of each private function. It substitutes the caller's argument for
   an unchanged parameter, follows forwarded parameters through calls and block
   arguments, shares identical results and materializes constant results in the
   caller. Each substitution exposes unused results to the next dead-value pass.
   Calls with unused results can disappear if the callee has no effects or loops.
   A function with no remaining results returns `void`. A single result uses its
   scalar type. Multiple results share a C record returned by value, with a local
   at each call site so the call executes once. A trap ends the path even if
   the IR has a placeholder return after it. After C function splitting, the
   printer drops unused field copies while preserving the call. A caller that
   returns all fields unchanged in order forwards the record directly.
   The arithmetic pass ([arithmetic](arithmetic.md)) reads byte operations joined by a carry
   as one word operation: an `ADC` or `SBC` chain, a carry branch that steps the high byte, a
   two-byte shift, and a store the next store to its byte overwrites.
   For example, `lo = a - b` and `hi = d - (e + (a < b))` give the two bytes
   of `(d:a) - (e:b)`, and `d < e + (a < b)` becomes `(d:a) < (e:b)`.
   When the low sum computes a high operand, for example by indexing a
   table, the sums stay separate. Each sum uses a 16-bit intermediate.
   Its low byte supplies byte consumers and its upper bit carries into
   the next operation. This preserves wraparound at the table index.
   A three-term sum can overflow at either addition. A single widened sum
   supplies both the truncated result and the test against 255, including
   the inverted test used by a following subtract-with-borrow.
   A constant byte addend can leave just a comparison with the remaining
   headroom. The pass checks the exact unsigned boundary, including when
   only the equality case depends on the incoming carry.
   The printer shares word readers across functions for adjacent promoted
   fields with the same immutable index. It renders XOR with one as logical
   negation when every definition and incoming call proves a Boolean value.
   The C printer also recognizes a signed byte added to a split word. Decrementing
   the high byte for a negative delta sign-extends it. Incrementing that byte when
   the new low byte falls below the unsigned delta adds the carry. With separate
   nonvolatile byte arrays at the same stable index, the printer adds the signed
   delta to one `uint16_t` and stores its two bytes.
   A truth value (an `i1`, its zero extension, or a block argument every edge gives one) an
   operation reads as data, a carry or borrow the code leaves for an `ADC` or `SBC` without
   `CLC` or `SEC`, is the constant it is when its values over every combination of the values
   it is computed from (each over every value of its type) are one (an add that never
   carries, a fact of modular arithmetic no LLVM pass proves); this runs before the round
   trip, whose passes fold the constant forward and the carries a dominating branch decides
   (a `CMP` the `BCC` before the `SBC` decides).
   A carry left varying is a variable of its own (`cN`), set where its producer makes it,
   so the value reading it does not share the producer's operands.
5. **Layout** (darc-cyty's `cells`, `regions.py`): the cells held as C variables (*State*), then the
   memory partition of the other bytes (*Memory*).
6. **Structure** (`structure.py`): the dominator-tree translation below, each function whole.
   First each compare that tests one bit of a byte is a test of that bit, `(v & 0x40) != 0`
   (`flags.bits`), which LLVM leaves as the sign of the byte shifted: tabulating the compare over
   the values of the one byte it is computed from decides it, where nothing else reads what lies
   between. A compare of the byte itself keeps its form: its sign's (`(int8_t)v < 0`) or a
   bound's.
7. **Print** (`rendering.py`; the module in `printer.py`, its functions in `func.py`, printed by
   `cfunc.py` with `exprs.py`, `statements.py`, `cnodes.py`, `ssa.py` and `recompute.py`; the runtime in
   `runtime.py`, the `.h` in `header.py`; `units.py`). The generic
   text is parsed for the operations the pipeline leaves (`func`, `cf`, `arith`, `memref`,
   `ub.poison`; anything else raises). The structured statements are built as pycparser
   `c_ast` nodes, each expression with its exact range so a cast is printed only where C's
   conversions with a 16-bit `int` need it (a conversion another reduces modulo its width
   subsumes, an assignment's to a byte object too but on a constant). Each function goes to
   wayward-eagle's `reduce_function` (given the file-scope state and the host's functions as
   its `outer`), which declares each variable at the innermost scope
   holding its uses and defines the helpers its rewrites call (`asr8`), each once in the `.c`
   however many functions call it; wayward-eagle's generator and its pinned clang-format
   print the C. A piece the reduction cuts a function into is named for the function and its
   role: `write_<reg>`/`read_<reg>` for the first named device register it writes or reads,
   `write_io`/`read_io` for other I/O, `loop`, `step` (it returns an exit code), `value` or
   `update`; the second and later pieces of one role are numbered (`f_update_2`).
   - *Out of SSA*: the variables are congruence classes of SSA values (Boissinot et al., CGO
     2009): a block argument shares the variable of a value its edges pass where their live
     ranges do not intersect or they hold one value, back edges first; only values a copy
     connects merge. Liveness is over the blocks, uses through the values printed inline; a
     condition uses the value it is printed as a comparison of (`Func.tested`). Every edge
     between two blocks passes its own values: a `switch`'s cases may share a successor.
     The copies left are a parallel assignment, sequenced through a temporary where a
     destination is read by another's source; an argument an edge passes `ub.poison` is not set.
   - *Positions*: a block argument moved on by a constant, passed on and used in an address, is
     stepped by an assignment (`v = v + 1; ... t[v]`), not an expression at each use, where the
     stepped value can share its variable.
   - *Recomputation*: a load of one fixed, non-volatile cell prints at each use (one use
     included, a check that traps between them) when no operation that may write the cell (a store whose address interval
     holds it, a call) lies on a path from the load to a use.
   - *Units*: with `split`, the `.c` is several translation units by reachability in the call
     graph (`units.py`): `<stem>_state.c` the state's definitions (`CGEN_STORAGE`), one unit
     per entry (`cgen_` dropped from its name) holding it and the functions only it reaches,
     `static`, and `<stem>_shared.c` those several reach, external, their prototypes and the
     state's `extern` declarations (`CGEN_EXTERN`) in the `.h`.

The printer reads `mlir-opt --mlir-print-op-generic` output: the image the tools come from
(`docker/mlir.Dockerfile`, apt.llvm.org LLVM 22) has no Python bindings, the bindings are not
published as a pinned wheel for that release, and the generic form is one regular syntax for
every operation, so a small line parser replaces a native dependency.

## Init

`translate` runs nothing: the caller gives the start states (`states`, `awhbitahl.provenance.State`),
each what a run of init (or any prologue) left, with the volatile accesses to replay and the
addresses that run stored to, and the `.c` holds no code of the prologue's but a function
(`prologue`) replaying a state's accesses. The entries are lifted once from all of them, so
the `.c` is the same for
every state and only the `.h` differs: `info["headers"]` holds each by its label, `h_text`
the first's. A byte a run stored (where a state gives no addresses, one differing from the
image) is a variable whose value is the state's, the `.h`'s initial data. awhbitahl's [provenance](https://github.com/anarkiwi/awhbitahl/blob/main/docs/provenance.md) produces states by running an init routine once per
value of `A` (`awhbitahl.provenance.starts`), which the tests and tools use, and gathers them
(`gather`); its `Run` tags each byte an entry writes with its provenance.

The bytes the states hold **constant** are the exception (wholeprog `hold`): a byte a run
stored holding one value in every start state given that
no store of the other entries' lift may write (`Program.stored`, a store's address set, else
its address interval) is a byte of the image their lift starts from (`Program.held`). The lift
settles them in its discovery's fixpoint (`analysis::Hold`): it starts with every such byte
held and lets go of those a round finds a store may write, a round of its constant set's
loop, so the program it plans is the one whose stores the held bytes were checked against. A pair of bytes an
instruction reads as one address is constant as a whole or not at all: a variable byte keeps
the other a variable. A byte whose value differs between states, or one the other entries may
write, stays a variable: state data, read from the `.h` like any other byte, never a set of
values the code switches over. `info["fixed"]` lists the constant bytes. A byte init stores
that the entries write too, holding one value in every state, is the value the driver head
starts from (`driven`, [wholeprog](wholeprog.md#driver-loop)) and every value init leaves it
(`known`), so a cursor init zeroes and the entries wrap is bounded at every call.

The song data is `info["song_data"]`, inclusive runs `[(lo, hi)]`: the bytes the certified runs of the song set load,
minus those they may store, minus the bytes of the instructions they run
(awhbitahl's `facts.song_data`).

The constants' values are data: the other entries' functions read each as `K_<offset>`, the
`.h`'s `#define`, named by the offset its variable would have (`S_<offset>`, *State*), and the
`.c` holds no value computed from them. The lift loads a data operand of them from memory as
it does a cell's (wholeprog `held`), so an operand init relocated is the word `W_336` (the
`.h` defines it as the bytes `K_336` and `K_337` would be, low first: a constant byte pair
the code reads as `lo | hi << 8` is one word, `MEM_W00FB` and `CODE_W1F` alike), a pointer
pair of them alike, a patched immediate or count
`K_15`; the analysis takes their values, so the access through such an address is direct where
its value lies in one region or span (`R2[(uint16_t)(K_... + y - R2_ORG)]`, `CGEN_IX(C0, K_...
- C0_ORG, y)`), and an index guard of the instruction reading them (its bounds the lift draws
from them) is `G_<offset>` (`if (G_1C < y) trap(k);`). Which region or span such an access goes
through, whether a store through it needs `codechk`, and the code of an opcode or a branch's,
jump's or call's target init leaves are decided by the values, which every state shares. A byte
is held only where an access other than a read by name reaches it; a byte read only by name is
in no array.

The runs of bytes the runs stored are data the host holds (`holds`, `Program.written`): the
entries' reads of them past the image are regions. The entries start from given states
(wholeprog `started`): the accesses the run facts keep in its data block are plain
accesses into it (*Certified facts*). The prologue of the `.c` replays, in order, the state's volatile writes and its reads of the
`sensitive_reads` addresses, whose reads have effects (the `.h`'s `CGEN_IO_INIT` statements;
`CGEN_IO_N`, `CGEN_IO_AT`, `CGEN_IO_VAL`, `CGEN_IO_W` 1 for a write, 0 for a read), and
nothing else: a poll with no
effect is not replayed, the state's memory is the `.h`'s data, and the host calls the
prologue once, first.

### Devices

A device model (`devices.Model`, a machine's; `tests/synthdev.py` is a synthetic one) describes
registers by address, mirrors as one register. A read answers a
value set over the abstract device state (`devices.State`): the value each register's writes
hold and when. Kinds: a *latch* reads its bits `latch` as written, `ones` as 1, `live` any; a
*write-only* register its `live` bits any; a *counter* recurs at every value of its live
bits; a *status* register answers a set per state, may be acknowledged by a read (`ack`:
such reads are sensitive, never merged, dropped or duplicated) and says which sets a read
eventually hits (`recur`); a *derived* register's set is computed from the registers it
depends on (a waveform output from its control register). An address the model does not
describe answers any byte. A machine's sets over-approximate every chip revision and timing it
covers, an access's cycle within its instruction and any DMA stalls (`Model.elapsed`). The
static lift takes the lowered model (`Model.lower`, [wholeprog](wholeprog.md),
*Devices*) with time unknown.

The device model supplies register names through `names(addr)`. The printer uses
`TONE_MODE_VOL` for a fixed register and `TONE_V_CTRL(voice)` for a voice number.
When the routine already carries a byte displacement such as 0, 7 or 14,
`TONE_V_CTRL_AT(offset)` keeps that displacement. An access spanning several
fields uses `TONE_REG(offset)`. The wider `TONE_BUS_REG(offset)` preserves
addresses across mirrors. Accesses without a supported view keep their address.

The planner combines address analysis with recorded targets and chooses the
narrowest bank covering them. A field view requires every target to select the
same field. The generated C uses `offsetof` on a volatile byte and record
layout to express the origin without allocating storage. The full dynamic
address still reaches `io_read` or `io_write`, preserving bus effects.

For additional chips, pass `model.with_banks(primary, size, extras)` as the
device model, with the canonical base, bank size in bytes and extra base
addresses from the input. Each extra bank overrides mirrors in its range
and has independent device state.

## Structuring

Each function's blocks become a graph whose nodes hold statements. An edge carrying block
arguments gets a node of copies (the arguments are C variables assigned on the edge, a
parallel assignment); an edge to a block that only returns (its other operations dropped,
as a result no caller reads) is a `return`, and the function owns that block.

A shared tail is a function only where the machine code makes it one: a `JSR` target (a
computed `JSR`'s arm included), or code that several functions reach at the entry height by
their own jumps, fall-through and instance calls' exits (no computed jump's arm), which a jump
or fall-through into it at the entry height reaches by a tail call; an instance call stands
for no instruction of its caller, its copy's instructions printed once in the instance
function. Code procedures enter only by jumps and fall-through is code of each
procedure reaching it, held once per procedure (its lift holds each instruction once per stack
height); a dispatch's handlers and the tails they share are arms of its function's switch.

**The goto rule.** The structured forms are exactly: a fall-through (the machine code's next
instruction), an if/else whose arms rejoin at the branch's immediate post-dominator, a
short-circuit condition, a loop's `continue` (to its head, or to its latch when the latch is
the loop's `do`/`while` condition) and `break` (to its one follow), a switch arm's `break` (to
what follows the switch) and fall-through (into the next arm), a tail call (`return f(...)`)
and `return`. Every other edge is a `goto` to a label; no structuring variables are made but LLVM's. A
block calling `trap`, which does not return, ends its path. Each function goes through these
steps in order, each deciding on the graph the earlier ones leave:

1. *Decided edges.* An edge whose condition contradicts every path to its branch (a `BCS`
   after a `BCC` on the same carry) is no edge: the round trip's passes (EarlyCSE, CVP,
   constraint elimination) decide the branch and `canonicalize` makes it a `cf.br`.
2. *Short-circuit conditions.* A conditional branch entered only from another two-way branch
   that shares one of its targets is composed into it (a multiway branch keeps its edges'
   conditions as its selector's atoms, which a `switch` is rebuilt from): its edges become the first branch's under both
   tests, joined with the first branch's edge to the same target (two edges to returns of the
   same values, or to copies of the same values into one block, are one target), to a
   fixpoint. Its operations either have no effect and read only data regions or code (so they
   may run before the first test), or are stores (none bounds-checked or picked among regions:
   those print as `if`/`else`) and I/O accesses whose values only the block reads: then they
   are its test literal's effects, a comma expression before the literal
   (`a || (R0[x] = v - 1, v != 1)`), kept only where the composed conditions, printed as sums
   of products with no don't-cares and evaluated left to right, read the literal once and
   exactly where the machine code ran the block, and only where the block's other way on meets
   the shared target's (one that ends leaves the target after a nested `if`). The condition prints as `a && b` / `a || b`
   (Minato-Morreale ISOP of the composed BDD).
3. *Tail calls.* A node that only copies and calls lifted functions and returns, or continues
   into such a node, gets a copy per incoming edge, so each jump into a procedure prints in
   place as a call then return (its provenance site is the instruction taking the edge),
   unless every path from its immediate dominator reaches it or calls `trap`, some calling
   it: those are noreturn exits, so the node is the join of the others and prints once after
   them.
4. *Loops* (natural loops of the depth-first back edges, every cycle being one). A
   back edge is `continue`; a loop's follow, placed after it, is of the exits it dominates that
   do not end the procedure the one all the others reach, else the one most loop edges leave
   to, else the first; an edge to it is `break`. A loop whose one back edge leaves (through
   copies) a branch with no effect, entered by two or more forward edges and whose other edge
   leaves the loop, prints as `do` ... `while` with that latch as its condition (its
   computations, its test and the back edge's copies as one expression): an edge to the latch
   is `continue`, the latch's label (a `goto`'s, from a loop nested in the body) ends the body
   before the condition, and the latch's exit follows the loop.
5. *Placement* after Ramsey, "Beyond Relooper: recursive translation of unstructured control
   flow to structured control flow" (ICFP 2022): each node is followed by the joins it
   immediately dominates (nodes with two or more forward edges in) and, heading a loop, the
   loop's follow, in a topological order of the forward edges that takes the ready node first
   in the machine code. A case of a multiway branch it immediately dominates stays in place as
   its arm (arms in machine-code order). An edge to a node not placed so is that node's code in
   place.
7. *Jumps.* An edge to a placed node or a back edge is a jump: to the innermost loop's head (or
   latch) `continue`, to its follow `break`, to the statement that runs next nothing when the
   edge is the machine code's fall-through or the end of an arm of the nearest branch whose
   paths all meet there (no path from the branch reaches what follows the target without
   passing it, a back edge, a loop latch, an exit of its loop and a jump to a node placed after
   the target ending a path), else a `goto`. In a switch arm a `goto` to what follows the
   switch is `break`, and one ending the arm to the case the next arm starts with is a
   fall-through (`__attribute__((fallthrough))`). A jump every arm of an `if`/`else` or of a
   `switch` with a default ends with is printed once after it.
8. *Shared code in place.* A `goto` to a node whose instruction two or more functions hold and
   whose code ends the procedure with no cycle and no other entry (no node of it but the first
   entered from outside it) is a copy of that code; one to a tail call continuing into code
   that does not reach it a copy of the call, the `goto` leaving it. Steps 5-7 run again until
   no `goto` has a copy to take. A call only the `goto` leads to is not copied, nor one the
   chain of copies the `goto` ends already holds, so a cycle of tail calls is not unrolled
   further.

- *Branch conditions* are BDDs (CUDD through `dd`, variables declared in order of first use,
  sifted by CUDD's dynamic reordering as the diagram grows). A
  comparison of a value with a constant (after stripping zero extensions and constant
  additions, subtractions and exclusive-ors) and a `cf.switch` case are atoms `x == k` of a
  selector family whose atoms exclude each other.
- *Tests an enclosing test decides* are dropped, and each condition prints as an irredundant
  sum of products where its enclosing tests are don't-cares.
- *Switches*: a chain of three or more `if`/`else` tests of one selector family against sets of
  its constants is a `switch`; one whose arm would `break` a loop stays an `if` chain. Its arms
  (the default among them) print in the order of their targets in the machine code, each
  labelled by the constants its edge takes, so an arm running into the next falls through.
- *Loops* print as `while` when the body starts with its exit test, as `do` ... `while` when it
  ends with one and has no other `continue`, else `for (;;)`.

**Provenance.** `info["provenance"]` names, by original machine-code addresses (not in the
`.c`, which stays relocation-invariant), where each printed construct comes from:

| Key | Value |
|---|---|
| `functions` | `{C name: {"entry", "index", "calls", "copies", "pcs", "pieces", "file"}}`: the entry pc, whether it takes an instance index, `[site, target]` of each call and tail call of it (a tail call printed in place names the instruction taking the edge), the entries of the copies folded into it, the instructions (every copy's) its operations were emitted for, the C functions the cognitive-complexity reduction split it into (sections, tails, extracted blocks), and the unit defining it with `split` (else `None`) |
| `gotos` | `[from, to]` per printed `goto`: the instruction taking the edge (a branch, or the `JMP` the lift threaded into it, or a branch the flag the edge into it decides; each branch of a short-circuit condition with an edge to the target) and where it lands (before instructions the target block translates to nothing) |
| `reduced` | `[from, to]` per `goto` the structuring placed and the cognitive-complexity reduction (wayward-eagle) expressed without one: a call of a tail, or a return |
| `loops` | the head of each printed loop an instruction starts (an instance call's: its copies' entries) |
| `conditions` | the branch addresses composed into each short-circuit condition |
| `switches` | the dispatch, or the first compare of the chain, of each printed `switch` |
| `cells` | the code bytes the lift treats as variables (*State* classifies them) |

In an instance function each construct names every copy's instruction (`Program.functions`'
`copy_pcs`).

Each lifted op carries the instruction it was emitted for ([wholeprog](wholeprog.md#python));
the MLIR carries it as the op's location (`--mlir-print-debuginfo`), which the printer reads.

Names come from structure alone: C functions are `f1, f2, ...` in the order they are first
called when printing (entries first), variables `v1, v2, ...` in order of first use. Callees
are defined before callers; only recursive functions need prototypes. Functions whose
definitions are the same up to their names and the functions they call (those merged so
far) are kept once, until none is left (`info["structure"]["folded"]`), as per-voice
routines often are; the rest are renumbered in order.

## State

The cells (the bytes of reached instructions the program stores: operands and opcodes it
patches) and the other variable bytes of the code span are the candidates; darc-cyty decides
which are cells from the certified facts
([cells](https://github.com/anarkiwi/darc-cyty/blob/main/docs/cells.md)), and the printer keeps
those every lifted access reaches as one scalar or one field, by the rules below. A cell it
cannot keep stays a byte of memory, except a byte of a reached instruction (a patched operand
or opcode): the lift fails (`promotion.UnexpressedCell`, naming each) rather than leave code
the facts decided is a variable in memory.

For operands left outside those cells, the printer classifies the surviving lifted
accesses as scalars or fields when all initial states agree on the byte. A pointer
load that also reads other data can read the promoted byte through the address
dispatcher. This includes pointers whose targets lie close together, such as an
indexed load whose patched operand selects several nearby bases. An operand
only fetched as code, never touched as data on any proven
path and absent from the mutable fetches, can use its initial value from the
header. This also requires that it is neither volatile nor live at the boundary.

The code span is the hull of the constant bytes and of the reached instructions' bytes, each
instruction as long as the opcodes lifted at it make it (`Program.opcodes`).

- A byte every access of which has one constant address is a **scalar**. Its fallback name is `S_<offset>` (hex,
  from `CODE_ORG`; `S_I<offset>` from the loaded image's origin outside the code span). With
  run facts, a load or store through self-modified operand bytes, no index added, that takes
  one address on every certified run, and no other on a synthetic one, has that address
  (`printer.Module.fixed_address`).
- An access whose certified and synthetic paths take only self-modified instruction bytes of one
  scalar or one field reaches that cell alone, whatever other bytes its interval, its index or
  another copy's address names (`printer.Module.proven_cell`): code patching one voice's
  operands of several alike. So does an access of a scalar or field some certified store
  takes past the end of the table it indexes (`printer.Module.path_cells`), as each voice's
  state between the voices' code is. A field one of whose elements is such an instruction
  byte is taken so at every element, its copies' code run or not, as it is kept whole or not at
  all; an access whose interval holds one element alone reaches that one.
- A pointer reaching only separate mutable operands can select a field. Where the address
  comes from tables indexed by the same byte, `Func.field_selector` evaluates the address
  for every possible index at the access. If all table values it uses are known and the
  addresses are the field's elements in order, the index selects the element directly,
  offset by its first value. Otherwise the pointer still selects by address.
- A **family** is the accesses reaching one address per copy: an instance function's access
  at a per-copy offset (the copy index's table), or a counted loop's at a constant plus a
  byte block argument whose values (enumerated to their fixpoint) step by a constant, every
  edge into its block passing a constant of them or itself plus a multiple of the step that
  cannot wrap. Families alike up to a translation, largest first, are the fields of one
  **struct**: its copies are the first family's addresses, a field the offset of a family
  less than the least distance between copies past the first copy's (a family reaching some
  copies of a field's bytes is that field). Each field is an array over the copies,
  `V<struct>_f<offset>[copy]` (structs by ascending first copy): an instance indexes it by its
  copy index (or a table of the copies it reaches), a loop by the element number the layout
  adds as a block argument beside the index (stepped as the index steps), a constant address
  by its copy.
  With several fields, the state unit defines one `struct cgen_fields` containing
  a byte array per field. Each array has its own name, initializer and element
  count. Header macros expose the arrays as lvalues in every translation unit.
  This lets generated code share a base address and index each array by one byte.
  A lone array keeps its standalone definition. The storage inventory records
  original addresses on each field and its byte offset within the allocation.
  `unclassified_fields` counts fields without roles even if another field
  in the same record has a known role.
- **Records.** A data byte outside the code span (not volatile, the stack page or a table) is
  a candidate too where an access reaches it at a stride of at least 2 for each value of its
  index: a counted loop's block argument (above), or a byte whose values the lift bounds to
  `n >= 2` addresses `k >= 2` apart (`Program.addr_sets`, loads and stores from a constant
  base plus an index register), the per-object state a program lays out at a fixed stride and
  addresses `abs,X`. Where an access lacks a recorded address set, the offsets
  of a private byte parameter can come from the call sites if every caller passes
  a constant for it. A byte-indexed load at a field's base may use the same
  stride where its certified and synthetic reads all select that field and
  the index stays in bounds. It retains the runtime index even where the
  proof shows only one element. Its families are a struct's fields as above (bases within one stride are
  fields of one record, `V0_f00`, `V0_f01`); such an access's element is `(w - base) / k`
  of the byte `w`. Any access that may reach a record byte otherwise (an interval, a pointer,
  an unknown address) keeps all of them bytes of a region.
- **Per-copy data.** With run facts (*Certified facts*), a data byte outside the code span (not
  volatile, the stack page or a table) is a candidate too where an instance function's access
  reaches one byte per copy and at least two over the copies: each voice's own byte of state
  (a zero-page pointer pair a copy reads through, its pair at a stride of 2, is two fields of
  one struct). Its families are a struct's fields as above, indexed by the copy index:
  `V3_f00[v1]` and `V3_f01[v1]`, not `R0[v3]` and `R0[1 + v3]` with `v3 = K1[v1]`.
- Any other byte stays a byte of its region (*Memory*), with the reason
  (`info["state"]`): an access touches it by an interval (`indexed`: an index, a copy's
  range, the run a bounded store writes), through a pointer whose address set holds it
  (`pointer`), at an unknown address (`unknown`), as a source of init's copies (`init`), or a
  family reaching it also reaches a byte that stays one or another struct's (`family`); a
  byte no other access reaches is `unaccessed`. With run facts an access, an
  `io_read` or `io_write` that may reach memory among them, touches the addresses its
  certified runs take, not its interval (`printer.Module.certified`). A throw-away read (an
  `io_read` whose value nothing uses, kept for a read-sensitive register) touches no byte.
- A load through a pointer whose hull the lift bounds and no address set does (*Memory*),
  an access of unknown address, or one of self-modified instruction bytes that are no one
  scalar or field (copies of one store patching a different operand each, a voice's patched
  operand read beside another's constant one) keeps no byte of the code span a byte: what it reads or writes there goes through
  `cgen_var`, the promoted byte at an address (a `switch` on its offset from `CODE_ORG`,
  after one range test), so its reader (`rdCj`, `rd`) reads the variable and `wr` writes it.
  Its cases are the union of the promoted cells reachable by those indirect accesses.
  An unknown address keeps the full set. A direct-only cell needs no lookup case.

A promoted byte no load reads is dropped with its stores (`unread`): darc-cyty counts the
machine's fetch of an operand byte as a read, so a cell whose every read is a fetch the lift
replaces (a dispatch's jump operand, an immediate folded into a switch) and that no lifted load
reads joins `unread` in the printer (`promotion.read_in_c`); and a store into cells
left bytes no load may read is dead too (`Module.unread_stores`: only the constant bytes of the
code span count as read, a store there being a code check): a computed jump switching on its
index reads its operand cells no more, so their stores go and no array holds them. The `.c` defines the
variables (`uint8_t S_23 = S_23_INIT;`, `uint8_t V0_f0A[3] = {V0_f0A_INIT};`) and the `.h`
their initial values from the state it holds (init's copies write them by address, `&S_23`),
so the `.c` is the same for every state and placement. Promoted bytes are in no region unless
another access's interval spans them; `oob_rd` under `CGEN_OOB_EXACT` (`cgen_rd`) finds the
code span's promoted bytes through `cgen_var` first, so a read past the hull the lift assumed
reads the variable. Patched immediates are then plain variables: a compare or loop bound reads
one (`while (v < S_15)`), a patched opcode is a test of its state.

**Opcode states.** At a patched instruction with certified fetches the decoder takes the
opcodes the runs fetched. A store can write a transient value that another store replaces
before the next instruction fetch. Such a value can still be read as data. The lift checks
the full set of possible stored values before treating an opcode cell as closed.
Without fetch facts, the decoder retains its static alternatives.

A scalar opcode cell whose values the lift bounds is an enumerated state:
each value is named by the cell's variable and the mnemonic of the instruction it makes there
(with its mode where the mnemonic repeats, and its value where both do), the enumerator's
value its byte, so the `.h`'s initial values and `cgen_var` hold as for any scalar
(`enum { S_27_RTS = 0x60, S_27_LDA = 0xA9 };`). A test computed by arithmetic from the cell's
load alone is the set of states it holds for (`S_4 == S_4_ADC`, `v3 != S_27_LDA`); a store
into the cell of a constant, or of a value computed from one such cell's load alone that
stays among the states, assigns the state, as a choice over the states loaded
(`S_27 = v3 == S_27_RTS ? S_27_LDA : S_27_RTS;`). Each state's instruction is lifted with its
own control (an `RTS` state returns). `info["state"]["opcodes"]` lists each opcode cell
whose values the lift bounds: `{address: {"values", "name", "enum"}}`, its values ascending,
its variable (None when not promoted) and its enumerators by value (empty when it has none).

`info["state"]` gives per state `{"cells": counts, "span": counts, "vars": at}`, each
count `{"scalars", "fields", "unread", "bytes": {reason: n}}`, over the cells and the other
bytes of the span, and `at` each promoted byte's lvalue and original address (`{"S_23": 0x1023,
"V0_f0A[1]": 0x1129}`), by which a tool maps the variables back to the original's memory.

`info["state"]["smc_operands"]` counts distinct mutable instruction bytes excluding
instruction starts, including when code overlaps. A two-byte operand can contribute two.
`scalars` and `fields` count promoted bytes, including address-named variables such as
`S_27D`. `unread` counts bytes eliminated because the C never reads them.
`unlifted` sums the remaining bytes by reason in `bytes`. The counts exclude ordinary
data in the code span. `tools/cgenplay.py` prints the unlifted count and reasons.

## Memory

- **What an access may touch** is decided in one place (`Module.extent`): the first bound that
  holds of an I/O call's bytes, its data block, its copies' own bytes, an interval narrower
  than 256 addresses, its address set, its pointer's hull and the array a store is bounded to.
  Promotion, the regions and the bytes a store may write all read it. The array of a store and
  the hull of a pointer are where the lift expects the access, which may leave them: they shape
  the regions, but no access is unchecked by them (`proven`).
- **How an access reaches memory** is decided once per function, before it is structured
  (`CFunc.decide`): it lies in the region or held span holding every byte of its proven bounds
  (`Module.holder`), asked of the code's own bound first, then the certified runs', the lift's
  and its instruction's address set. An access none of them places is checked.
- **Constant code** is the bytes of the planned instructions (`Program.starts`) that the lift
  treats as constant
  (no store's address set holds them) and that no constant-address store writes, and the
  bytes of the tables the lift read as constant (jump targets, cell values, loads given their
  bytes' hull). `CODE_ORG` is the first of them (constants into code print relative to it).
  Only the tables and the constant bytes a bounded access may reach are held in memory (all
  of them when a store of unknown address may need them for its code check): their runs,
  joined across gaps of data region bytes only (any other byte between them would be held as
  data the program never reads; the addresses of an instance's copies are one span, every
  non-volatile byte between the lowest and the highest any copy takes held: the hull of the
  copies' own ranges, not the interval found over all of them) and widened over the data
  regions they overlap or abut (one array, so `rd`/`wr` test one range for both), are the spans `C0, C1, ...`; those
  regions are their slices (`#define R2 (C0 + (R2_ORG - C0_ORG))`), so each byte is held
  once, and `Cj_DATA` marks a span's data bytes up to its last constant byte (`Cj_BITS`;
  every byte past it is data). A load of unknown address
  reaching other code reads `oob_rd`.
- **Data regions** `R0, R1, ...` (ascending address, those only init's stores, block copies
  or the sources of init's copies touch after the others, so the `.c` names the same regions
  whatever start states it is given) are the maximal runs of other bytes that some access may touch, outside volatile
  ranges. An access's interval comes from its address
  expression (constants, an 8-bit index adds `[0, 255]`, masks, shifts, the hull of what flows
  into a block argument or a function's parameter from its call sites, a loop-carried value
  enumerated to its fixpoint or keeping its initial interval, a load of a closed cell the
  hull of its values (`Program.sets`) and of a byte with bounded stores its bound
  (`Program.bounds`: its entry value, for a code cell init leaves its values over init's runs,
  with the stored values), a mask or an or-ed constant that keeps the interval in one block);
  wider than `$200` is unknown. A lifted function's parameter takes the hull its call sites
  pass met with the values the lift finds its register holding at its entry on every run
  (`Program.regs`, every copy's entry), a call's result the hull over the callee's returns of
  those at each `RTS`, and a byte an `LDA`/`LDX`/`LDY`/`LAX` loads those its register holds
  after it: a voice index a routine saves in an operand and reloads keeps its values. The
  intervals found (every function's and result's) are dropped whenever an operation is
  rewritten or a fact they read is set, so each is the module's as it is when asked. Those an
  instance's copy index or a block's branches imply are kept per context (copy, block); what
  is kept across contexts (another function's intervals, a call's result, the constant a load
  reads) is found in no context, whichever context asks for it. A load
  the lift proves inside a hull (`Program.proven`) touches that hull alone. An access into
  the state's data block (`Program.data`, [wholeprog](wholeprog.md#static-proofs), *Certified
  accesses*) touches the block's runs alone, each a region whatever the lift read of it, and
  reaches them through the region holding its address; where they are several, through the
  block's one array over its hull (`Bb[Bb_IX(a)]`, *Data objects*: the regions and held spans in it are
  its slices; its other bytes are padding, zero, `info["blocks"][b]["padding"]`, which no
  valid run reads). `sensitive_reads` also goes to the lift, which makes no
  throw-away read that cannot reach one of them.
  An unknown access may touch every byte of `loaded`, so then every non-code byte of it is in a
  region. An access of an instance whose copies' addresses are each narrower than a bounded
  access, however far apart, is no unknown access: it touches each copy's bytes, one span
  holding them all. Zero page, the stack page and RAM below the image are regions when accessed; a byte
  past the image is one only when a bounded store or a store with an address set writes it (the bytes between an instance's copies' bytes stay in
  their array): a read of any other byte past the image is out of bounds, but one at a constant
  address reads the machine's byte (below). A load whose bytes
  in the image lie in one region or held span (all its bytes when none is), every one held,
  tests its address against it and reads `oob_rd` outside (`(uint16_t)(a - R2_ORG) < R2_LEN ?
  ... : oob_rd(a)`); from a constant base plus a byte inside one held span, through the span's
  bounds-checked reader `rdCj(base, index)`. One the lift proves (`Program.proven`,
  [wholeprog](wholeprog.md#static-proofs), *Pointer reach*, *Certified accesses*) inside one region or held span
  indexes it unchecked.
  Every byte a store with an address set may write (`Program.written`: a block copy's
  destinations past the image) is in a region, which pointer reads find through `rd` or a
  held span; the stack page
  is accessed only by a load that may read it, since a store through a pointer is kept out of
  page 1 ([wholeprog](wholeprog.md#static-proofs), *Zones*).
- An access through a pointer with an address set (`Program.addr_sets`: a block copy's
  loads and stores) that lies in the regions and held spans indexes them directly, testing
  only those it spans (the last untested); a 16-bit base plus a byte index is the base's
  element indexed by the byte, as `(zp),Y` is. When the bases that reach each tested part of
  the set (its addresses less the index's interval) are disjoint intervals, the test reads the
  base alone, the same for every index (a block copy's loop over a page tests its pointer, not
  each byte). One at a constant base plus an index whose set
  spans several regions (operand cells of several copies) goes through `rd`/`wr`. A run of
  a set as wide as an access of unknown address touches its bytes alone.
- An access whose 16-bit address is computed from one byte index (a loop's progression, the
  instance index, or the values the lift finds `X` holding at a `(zp,X)` instruction, every
  copy's) through loads of bytes holding one value whenever its function runs (a pointer pair
  init leaves, `Module.known`) is that address for each value of the index; where it is a
  constant plus the index for every value, the access is rewritten to address that constant
  plus the index (`Func.fold_known_addresses`): it indexes what the pointers address (the
  records `($40,X)` reaches, `V0_f00[e]`, or `R4[x]`), no 16-bit address subscript, and the
  pairs, read no more, are neither held nor stored.
- A store the lift bounds to the array holding its base (`Program.bounded`: an index any byte,
  the store reaching code past the array) writes the region holding its base inside it and
  calls `oob_wr` past it: `if ((uint16_t)(a - Rk_ORG) < Rk_LEN) Rk[...] = v; else oob_wr(a,
  v);`, the write-side counterpart of `rdCj`.
- An access's address interval is met with what the branches on every path to it imply
  (`func.Func.context`): each block of its dominator chain entered by one edge, a
  `cond_br` on an unsigned or equality compare of a value (offset by a constant, extended)
  with a constant, its negation, an `||` false or an `&&` true, or a `switch` case, bounds
  that value and the pure values computed from it there. A store past an index guard and the
  loads of its index the guard dominates lie in the guard's range, so inside one region they
  index it with no run test and no `oob_*` arm; an access the guard does not dominate, or at
  an index whose range leaves the region, keeps its test.
- A load of unknown address through a pointer whose hull the lift bounds (`Program.reach`,
  [wholeprog](wholeprog.md#static-proofs), *Pointer reach*: bases from tables read inside their
  extents, constants, a relocation constant added with carry, an offset in `Y`, a pointer
  advanced from them by the lengths it reads, a table byte tested before its pointer uses it, a
  pointer read through one or from state data, a return stack's pop of what its push stored, a
  pointer a state holds into the data its prologue unpacked (an idle voice's null taken not to
  be read through), data offsets plus the origin a relocating prologue leaves)
  reads one span: from the first non-code byte of the hull inside `loaded` (and the bytes past it,
  below the volatile ranges, a block copy writes, `Program.written`) to its last, every base
  inside `loaded` in it, held as one array `Cj` (code bytes and the bytes between the program
  and those inside it held too) and printed
  `rdCj(base, y)`, the address as a 16-bit base plus a byte (`(zp),Y`'s pointer and index, a
  constant offset below 256, else 0): `noinline`, it reads `Cj` where the address lies in it,
  else `oob_rd`, so a pointer below the program (zero page, a pointer still 0) or walked past
  it reads what the 6502 would. Where the hull the
  lift proves on every run (`Program.proven`: no table taken to be read inside its extent) lies inside `loaded` and the
  bytes past it a block copy writes, the span is that hull and the
  load indexes it unchecked: `CGEN_IX(Cj, base - Cj_ORG, y)`. Not taken when the
  hull meets a volatile range inside `loaded`, or holds no data byte of it; then `rd`.
  Where the certified runs give the load addresses (*Certified facts*), those decide instead,
  whether the lift bounds its hull or not: one span from the first to the last, indexed
  unchecked, where the program (`loaded` and `Program.written`) holds every byte between them,
  else their own runs alone. A load no run takes keeps the lift's address set, and with none
  its hull.
- What the lift finds of an instruction (its address set, its pointer hull, its runs of the
  data block) is of its data access. An operation of that instruction takes it met with the
  interval of its own address, copy by copy (`printer.Module.copy_ivs`), so a load of the
  instruction's patched operand bytes takes none of it. An instance's copies each inside a
  bounded span touch those spans, whatever hull the lift gives the instruction.
- An I/O call (`io_read`, `io_write`) touches the bytes of its address set outside the
  volatile ranges, and none where its interval or its set lies inside them; it is an access
  of unknown address only where neither bounds it.
  `oob_rd` and the regions only it reaches are left out when no load needs it.
- In an instance function (unrolled copies folded into one function of the copy's index `k`,
  every call passing a constant), a value computed from `k` alone (not a branch condition: a
  condition of `k` alone tests such a value) has one definition at the function's entry per
  distinct set of per-copy values: `base + k` (or `base - k`) where they step by one with `k`,
  else an element of a `static const` table `Kn` indexed by `k`, in 8 bits where the offsets
  from the least value fit (one indexed load, where a stride would be a multiplication the
  6502 does not have); an address keeps its least value as a constant, so it prints relative
  to its region. Each copy's own cells are fields (*State*). An access to other bytes is
  placed per copy: its interval for each value of `k` lying in one region (or held span)
  indexes it directly; the interval over all copies is then held in one span with the
  regions it touches. Per-copy data whose offsets do not fit 8 bits (copies further apart
  than that over all copies) is reached through per-copy pointers: the accesses at one table's offsets from constants
  that lie in one region or held span for every copy are grouped, their constants covered by
  the fewest windows of 256 bytes, and each window is a `static uint8_t *const Kn[]` of the
  copies' addresses of its least constant (`C1 + 0x13`, read once per call); each access is
  that pointer indexed by a byte (`v3[0x3C]`), as `(zp),Y` reads a field at a base held per
  copy, with no 16-bit index.
- A value a block of an instance function receives on edges the index alone chooses (every
  branch from the block's immediate dominator decided by `k`, no back edge into it), alike on
  those edges up to per-copy values, is the operation of the values `k` chooses, placed in
  the block: a compare that only some copies have (`CMP #k`, the first copy testing its load
  against zero) is one compare of the value with the index or a constant table (`v == k`,
  `v == Kn[k]`), not a choice of compares on `k`. An equality of a difference with zero reads
  as the equality of its operands.
- An access whose interval lies in one region is `Rk[off + index]`, `off` relative to the
  region and the address taken modulo its width (16 bits, 8 for a zero-page one) as the 6502
  wraps it (a fixed address in a region whose origin moves with the loaded image, one
  starting in it or where it ends, is `Rk[addr + index - Rk_ORG]`, so relocating the
  image leaves the `.c` unchanged); a load of constants in one span is `Cj[off + index]`
  alike. One in volatile memory (its interval, or every address of the set the code gives
  it) is `io_read`/`io_write`. A throw-away read whose address may
  lie outside the volatile ranges is `io_touch(a)`, which reads in them alone: it needs no
  array and traps on no byte. One wholly in other constant code is `oob_rd`/`oob_wr`. Any
  other goes through `rd(a)` or `wr(a, v)`: the volatile ranges and the arrays (by the `Rk_ORG`
  symbols, so data pointers holding original addresses resolve), then the unheld write below; each finds the
  array by tables of their origins and lengths (`OOB_*` over the regions outside the spans and
  the spans for `rd` (`cgen_rd`), `WR_*` over every region for `wr`). They and
  `codechk` are `noinline`, as llvm-mos would otherwise copy them into every caller.
- The arrays' definitions are the `.h`'s, as where a state puts its data decides them: the
  `.c` defines them by `CGEN_STORAGE` (the held spans, the regions not inside one, a span's
  data bits); a region inside a held span is a `#define` of its slice there; `cgen_rd` and
  `wr` loop over the `CGEN_ARRAYS` and `CGEN_REGIONS` lists (`wr` writes a span's data bytes
  through its slices). An access's offset into a held span, where some byte from the span's
  origin to its constant is no instruction's (a table of state data, or code past it), is a name
  the `.h` defines by the first instruction reading it (`C1_AT1A3` for the one at
  `CODE_ORG + 0x1A3`, `_1`, `_2` for its further constants). The constant is taken from every
  addition printed in the address, as an instance's table base plus its copy's offset and an
  index: `C1[C1_AT134 + v7 + v50]`, as is the offset a proven pointer read indexes (`CGEN_IX`).
  Programs of one code that differ in their data and its placement give the same `.c`.
- A load of a constant byte (constant code or a table the lift read as constant) at a fixed
  address prints as a name the `.h` defines, relative to the origin that places the byte
  (`CODE_KA3` for `CODE_ORG + 0xA3`; `K_A3` for a byte init leaves constant, *Init*): the `.c`
  holds neither its value nor its address, and the compiler folds it. It is no access: no array
  holds the byte for it. So is a load of a byte outside `loaded`, the volatile ranges and the
  stack page that no store may write (no address set or interval of one holds it, init stores
  none there, and no store's address is unknown): the machine's byte at entry, `image`'s
  (power-on RAM), named by its address (`MEM_K31F0`), as a different machine model changes
  the `.h` alone.
- `oob_rd`, a read outside every array its site may address, calls `trap(0xFFFF)`
  (`OOB_TRAP`). A read the certified runs take past its array to a volatile address is
  `rd`'s, which reads both. Where the `.h`'s `CGEN_OOB_EXACT` (0 unless the build defines it) holds it is `cgen_rd`, the byte the 6502 reads there:
  a region's or span's live byte, an I/O register, and where no array holds the byte either a
  trap (`OOB_TRAP`: a byte of `loaded` or one init stores, data of the program the lift holds
  none of for the read, the `.h`'s `CGEN_PROG_ORG`/`_LEN` runs) or the machine's entry byte
  (`image`'s: the machine model defines it, so reading it is valid input), from the `.h`'s
  background table: runs (`CGEN_BG_ORG`, the last at or below the address) each reading
  `CGEN_BG_INIT[(CGEN_BG_AT + (a & CGEN_BG_M)) & 0xFFFF]`, a unit repeating every power of two
  bytes or a literal, the period the smallest table's (power-on RAM: one 8-byte unit and its
  inverse, a run per 16 KiB). `rd` is `cgen_rd` too. Pushes are stored where a load may reach
  the stack page (*Traps and computed jumps*), so its other bytes read their entry bytes.
- `oob_wr`, a write outside every array its site may address, is exact under the read rule:
  `wr`'s dispatch (a promoted cell first), then, where no array holds the byte
  (`cgen_unheld_wr`), the bytes stores may write are known statically: each store's address
  set, else its interval (each copy's in an instance) met with the run the lift bounds it to
  (`printer.Module.stored`). Exactly those of them no array holds are held, from the
  machine's entry bytes (`CGEN_RAM_ORG`/`_LEN`/`_AT` runs into `CGEN_RAM_INIT`, `CGEN_RAM_N`
  bytes, at least one; `cgen_ram`), which the write sets and `cgen_rd` reads before the background table.
  Any other byte, a constant byte of a held span or of the program (`CGEN_PROG_*`: the read
  traps, so its write does) included, keeps its value or traps (`OOB_TRAP`, invalid input).
  A store of unknown address may write every byte, so then every byte outside the arrays and
  the program is held: that store is residue to bound in the lift, not a cache's to absorb.
  `oob_rd` and `oob_wr` are weak: a host linking its own replaces them. The `.c` holds no
  preprocessor conditional: what a song or a target decides is the `.h`'s (`CGEN_IO_INIT`,
  `CGEN_OOB_EXACT`, `CGEN_IX` and `word_at` by the target's pointer width). `trap` is declared `noreturn`
  and `leaf`: a host compiles it apart from the `.c`, and it calls back into nothing there.
  A store the lift found may hit constant code or a table it read is followed by `codechk`,
  which traps when a constant byte of a span would change.
- `info["unbounded"]` lists `(pc, "no set")` for each pointer access no address set bounds
  (`Program.addr_sets`, `Program.data`): it reads through a bounds-checked reader and writes
  through `wr`, each exact.

Address constants print relative to the region holding them, or to the code span or loaded image when the program holds them (any other, a device's or a vector's, prints as it is).
(`R2_ORG + 0x10`, `CODE_ORG + 0x21`, `IMG_ORG + ...`): a constant reaching an access address
through additions, casts, selects and block arguments, the cases of a computed-jump switch, and a
pair of constant byte stores into a pointer pair (the zero-page pointer of a `(zp),Y`/`(zp,X)`,
a `JMP (ind)` vector, a three-byte operand, or two stack bytes at one SP value and that
value less one, as a `JSR`'s return address when the stack is kept in memory) whose 16-bit value lies in the program: `LDA #<tab` then
prints `(uint8_t)(R3_ORG + 4)`. A constant or-ed into a computed jump's target (the high byte of a
`JMP` whose low operand byte is a cell) prints so too: `S_2F9 | CODE_ORG`. Not covered: an
address half stored without its partner in the same block, or used other than as an address
(compared, added to data). What is added to a pointer the code computes is a displacement, a
number whatever region starts at that address (`data_at(O0_0, 1 + v2)`), unless relocation moves
it.

An access to an array never holds a code or image address: its constant is an offset
(*Memory*). `CODE_ORG` and `IMG_ORG` stay in the `.c` only where the value is a 6502 address:
the cases of a switch over code addresses (a computed jump the switch over its table index
does not cover, *Traps and computed jumps*) and the relocated high byte of a stored code pointer it switches on (`S_2F9 |
CODE_ORG`); a pointer the program stores (the pair stores above), whose bytes hold the
address its reads take apart; the address argument of `rd`, `wr`, `oob_*`, `rdCj`, `io_*` and
`codechk`, which find the byte by it; and `cgen_var`'s switch over the promoted bytes'
addresses.

### What a call does to its state

Every lift with one entry besides init is also read as an endless loop, each call an iteration.
`llvmopt.endless` shows LLVM a copy of the functions so: the calls inlined, the loops over state
unrolled as far as a byte index counts, and each byte that only accesses at constant addresses
store made a value of the loop, in turn until no more bytes are found, since a byte made a value
may be the index another loop unrolls by. Two bytes the lift's words
([arithmetic](arithmetic.md)) are joined of or split into are one 16-bit value there, each
access of a byte one of the whole word, so that no pass splits it. What the
way back passes for a value is what one call makes of it (`deity_informant/cgen/playloop.py`).
The LLVM 22 helper `di-state` walks the flattened function's instructions. ScalarEvolution
separates each pointer into its base and integer offset. Its unsigned offset range bounds
an indexed store even when LLVM merges source locations. Exact store targets from the
certified and synthetic paths preserve gaps in a range. Each certified store has an
LLVM alias scope. A merged store inherits the union of the target sets represented by
its scopes. A load that selects between two fixed RAM addresses becomes a selection
of the two byte values in the analysis copy. A write with no bound keeps
every byte in memory. LLVM alias analysis checks whether other calls can modify memory.

A data access with a single certified RAM target across copies can become a fixed
access in the analysis copy. This excludes volatile targets, guarded stores and
reads that can also fetch an indirect pointer. Stores visible to indirect reads
are mirrored in memory. LLVM's IR builder rewrites the fixed accesses and initializes
their slots with `cell` calls before LLVM promotes the slots to SSA.

LLVM has no closed form for most of these: a position that starts again is no recurrence to its
scalar evolution. So the sums are read by the algebra the words are found by.

`info["state_moves"]` has the `cells`, bytes by address, the `words`, by their low byte's with
the `high` one's, and how many have each role (`roles`). A row holds the constants added, on
every call or on a condition (`steps`), the signs of the other amounts added (`rates`), the
constants stored (`sets`) and exclusive-ored (`flips`), whether it is `loads`ed anew, whether a
read's address takes it (`reads`) or the whole word (`base`), the SID registers it reaches
(`regs`, a voice's by the register a table offsets), whether a comparison decides a step
(`tests`), whether a word's bytes also move one by one (`apart`; the high one's constants count
in units of 256), what a call may leave in it for each value it finds (`after`), the addresses of the state
bytes and arrays that the other amounts (`by`) and the values loaded (`source`) are computed
from, none for a read through a pointer, and its `role`:

| role | moves |
| --- | --- |
| `cursor` | by constants, and a read goes through it; a word that is a read's address, one way |
| `counter` | by constants, no read through it |
| `accumulator` | by a variable amount, one way |
| `sweep` | the same, both ways |
| `flag` | flipped |
| `latch` | stored only |

`after` is given of a byte that only ever takes constants. LLVM folds the loop once for each of
them, the byte that constant whenever a call starts (`llvmopt.entered`), and the constants left on
the way back are what may follow, whatever the other bytes hold: a transition no run takes may be
among them, one a run takes from a value listed is.

A byte an index picks has no constant address, so no value of the loop stands for it. What is
stored to an array at an index is therefore read against what the same element, at the same sum
of index and base, held when it was read (`playloop.elements`): `elements` has a row of the same
kind for each array stored to so, by the address the index adds to. Two arrays the program reads
as the halves of a word at one index have one row, with the `high` one's address.

`moves` lists each move of a row with the condition a call makes it `when`
(`deity_informant/cgen/conditions.py`):

```json
[{"seq": 1, "step": -1, "when": [[]]},
 {"seq": 7, "load": {"source": [4186], "streams": [], "value": {"cell": 4186}},
  "when": [[[{"cell": 4185, "seq": 1}, "in", 128, 255]]]}]
```

This byte is stepped by every call, and loaded again where the step took it below zero.

`seq` orders the moves of one call, of every row alike; moves no call makes both of may share
one. A move is of the value the moves before it left. It is one of `set`, `step`, `flip` and
`rate`, with its constant or sign, or `load`, with the `source` the value is computed from, the
`streams` of the reads through a pointer among it and, where it can be said, the `value`. A move of
a word that is of one of its bytes has `half`, `"low"` or `"high"`.
`when` is a list of alternatives, one of which holds; an alternative is a list of terms, all of
which do; `[[]]` is every call.

| term | what holds |
| --- | --- |
| `[place, "in", low, high, ...]` | the byte is in one of the runs from `low` up to `high`, modulo 256: `129, 0` is 129 to 255 and 0 |
| `[place, "&", mask, value]`, `[place, "!&", mask, value]` | the byte under `mask` is `value`, or is not |
| `[place, how, place]` | the bytes compare, unsigned, as `how`, `==`, `!=`, `<` or `>=`, says |
| `{"of": [address, ...]}`, null | something more that is not named, of the state and arrays at the addresses, or of none known |

| place | the byte |
| --- | --- |
| `{"cell": a}` | at address `a`, as the call found it |
| `{"cell": a, "seq": n}` | at address `a`, once every move of it with a `seq` of at most `n` is made |
| `{"element": b}` | of the array at `b`, at the index of the element that moves |
| `{"element": b, "at": a, "plus": k}` | of the array at `b`, at the byte at `a`, an address or a place, plus `k`, modulo 256 |
| `{"byte": place, "add": k}` | at the place, plus `k`, modulo 256 |
| `{"stream": [lo, hi], "from": [...], "at": a, "plus": k, "pc": p}` | the instruction at `p` reads through the pointer at `lo` and `hi`, whose bytes come from the state and arrays `from`, an address or a `cell` with its `seq`, at the position in the byte at `a` (null: none) plus `k`; `plus` null: at a position with no name |

| value | what is loaded |
| --- | --- |
| `k` | a constant |
| a place | the byte there |
| `{"add": [v, w]}`, `sub`, `and`, `or`, `xor` | of two values, modulo 256, or 65536 with `"bits": 16` |
| `{"shift": [v, k]}` | `v` shifted left by `k`, right by `-k` where that is below 0 |
| `{"word": [v, w]}` | the word of the low byte `v` and the high byte `w` |
| `{"low": v}`, `{"high": v}` | a byte of the word `v` |
| `{"element": b, "at": v, "plus": k}` | the byte of the array at `b`, at any value `v` |
| `{"either": [v, ...]}` | one of the values, by the way the call takes |
| `{"turn": n, "carry": i, "from": [v, ...]}` | value `i` of those a loop inside the call, a turn of which starts at `seq` `n`, carries from one turn to the next, on the turn it is used or the last: one of the values `from` on the first |
| `{"stream": ..., "at": v, "base": [v, w]}` | a `stream` place at any value, whose pointer has the low byte `v` and the high byte `w` where that is said |

An `element` or a `stream` with a `seq` is read once the moves until then are made, where the call
may store to it before; in a loop inside, on the turn it is read, those of the turns before all
made.

`loops` has what each loop inside a call carries, by the `seq` a turn of it starts at: a list, by
`carry`, of `{"from": [v, ...], "next": [v, ...]}`, one of the values `from` on the first turn and,
on every other, one of `next` as the turn before has them; null where that is not said.

Every other byte is as the call found it. Under an alternative that ends with something unnamed
the move may be made, under any other it is. A move under no alternative that may hold is not
made. So making the moves in order, from the state a call found, gives the state it leaves,
but for what is loaded and what is unnamed.

The values a byte takes are those the flattened loop makes of it by choices, steps and flips. One
a way passes over for a value before it, as where a sum is made before it is known to be wanted,
is none of them: its move is the one that chooses it. Inside a loop left in the call none is.

A condition is a BDD over the bits of these bytes, relative to the last block every way to it
takes; what has no name is quantified out of it where it is written. One too large to follow is
known by fewer of its places; one of more than sixteen alternatives keeps eight of those that are
sure, the rest written by fewer of theirs. On another turn of a loop left in the call only what is fixed for
the whole call is taken to hold.

It is empty where a call cannot be inlined, and leaves out a byte that a store at an index no
loop fixes may reach. A load through a pointer that may be anything is taken to read no byte of
the state. Two bytes the lift computes no word of, as a carry of an inverted amount
into a byte incremented, are two cells. The C is not printed from this view but for the names of
its arrays.

### Words in the C

A 6502 program keeps an array of words as two byte arrays. Where the finished C joins two
arrays, of data or of a field over the state's copies, only with each other, at one index, they are the halves `<w>_lo` and `<w>_hi` of word
array `w` (`deity_informant/cgen/lookaside.py`), and the C reads an entry as `word(w, i)` and
writes one as `word_set(w, i, x)`, macros of the header; an access of one half stays
`<w>_hi[i]`. No byte moves: each half is a data object of its own at its own address, so
song data, extents and overruns are as they are without it. The compact form has none.

A word joined of two neighbours in one array, low byte first, reads as `word_at(a, i)`, in the
compact form too: a pointer in zero page is `word_at(R0, 2)`. The second index has to be the
first plus one with no wrap between, and the array memory no device answers in.

A byte read or stored at a 16-bit address, as one through a pointer, is `data_at(O1_0, a)`: the
byte of the array at the program's own address `a`, the macro taking the origin off.

### Rows in the C

Bytes read at one offset into a table of interleaved rows print as the fields of one,
`row0(v3)->f05` (`deity_informant/cgen/rows.py`): `f05` is the byte 5 into the row, in hex as a
state's fields are, and the header holds `struct row0` and the accessor. It takes the byte offset the
code computes, so the address is the one the code takes and nothing is multiplied. A table is one
of `k`-byte rows where every value the offset takes is a multiple of `k`, their greatest common
difference, and it is read at two or more constants less than `k` apart. The code decides the
values: those of the one byte the offset is computed from, followed through arguments, calls and
the stores of the bytes it is kept in, with what the start states leave there. A byte of the
program's data may be any, so rows that only the data spaces, as where one gives the next one's
offset, stay arrays (`table1[1 + v2]`). So do rows the program writes every byte of, its state,
and those with an array the layout names or whose name
says what a call does to it. A row's fields have to lie as far apart in the C as in the program.
So a row is one only where a single array of the C, a region or a data block, holds its first byte
and all its fields, and each state's header keeps every byte of that array from a row's first to
the last any of its fields takes in the state's run, bytes nothing reads among them
(`_row_views`). `info["rows"]` gives each row's `stride`, the `array` nearest its first byte and
the byte's `offset` there.

Bytes read at several constants from one pointer are the fields of the row it is at,
`row_at(O1_0, v19)->f07`, of `struct O1_0_row`. A pointer also read at a byte the code computes is
at a program, the byte a position in it, and keeps `data_at(O1_0, v8 + v10)`. The compact form has
no rows.

### Updates in the C

A byte of memory given what it holds and more is updated in place, `++x`, `--t[v1]` or
`acc0[v1] += table0[v1]` (`deity_informant/cgen/updates.py`). A byte loaded, stepped by a constant
and stored back is a counter where nothing reads it before the step and one other operation reads
what it steps to: a test is then of the stepped byte, for the number the program tests it for, and
holds a step by one where it evaluates it first (`if ((int8_t)--t[v1] < 0)`). A variable given the
sum a place is stepped to takes the update's value (`uint8_t v4 = acc0[v1] += table0[v1]`). A byte
read before its step too, or read by several after, stays in a variable, a number with it. A step
of a variable is an assignment, `v1 = v1 - 1`, and nothing volatile is updated.
`info["provenance"]["constructs"]` lists the read and the write of an update at its one place.

### Reading a lift

A program that reads the C calls `deity_informant.cgen.reader` and depends on no name or
accessor's spelling. `Lift(c, info)` takes the `.c` and the `info`, or its JSON:

| | |
| --- | --- |
| `kind(name)` | `state`, `table`, `word`, `variable`, `function`, `constant`, `region`, `held`, `reader`, `block` or `object`, "" for any other name |
| `arrays` | `{name: Array(address, state, role, word, half)}` |
| `words` | `{name: Word(lo, hi)}`, the arrays of each |
| `moves` | `{name: Move(role, steps, rates, by, sets, loads, source, after, registers)}` of the arrays stored to, words and variables (*What a call does to its state*), a place as `(name, offset)` |
| `patterns` | `{name: Pattern}` of common state updates and how their results are used |
| `place(address)` | the `(name, offset)` of an address |
| `constants` | `{name: Constant(enum, value)}`, the named values and the states of patched opcodes |
| `bytewise` | the same C, line for line, with each word read and written as its two bytes and each row's field as a byte of its array |

`info["objects"]`, `info["words"]` and `info["block_objects"]` hold what these answer from.

### State patterns

`Lift.patterns` summarizes the same state as `Lift.moves`. For every address, including
those without a C name, use `deity_informant.cgen.patterns.recover(info["state_moves"])`.
It accepts the in-memory data and its JSON round trip. Both halves of a word share a pattern.

A cursor advances a read position. A counter advances a value. For a uniform
increment, `stride` and `modulus` describe the advance and `orbit` gives the number
of distinct residues under that advance alone. For example, `(position + 6) & 1023`
has stride 6, modulus 1024 and orbit 512. A call may skip, repeat or replace an
advance. The original moves retain the order and branch conditions.

`operations` lists the distinct whole-value operations. A step includes its signed
increment and modulus. Bit latches clear, set or toggle a mask. A shift register
shifts by a constant and a sign flip negates the previous value. `reloads` separates
constant writes, copies, indexed table reads and stream reads. An unknown expression
or an update to only half of a word prevents claiming a uniform stride.

A modulator is a counter, accumulator or sweep whose value reaches a SID frequency,
pulse width or filter cutoff register without indexing a read. `outputs` lists the
register families. The movement alone does not establish a waveform or an audible
effect. A rate latch contributes to a variable step and `consumers` lists the affected
addresses. Selectors index reads. Other latches can hold register inputs, values
with a finite transition table, or direct stream, table or copy inputs. When no
more specific form follows from the data, `kind` retains the original role.

### Data objects

Where a state's data lies, and how long it is, is in the header and never changes the `.c`:
two programs that differ only in song data give the same `.c`
([certified](certified.md#song-data)). An indexed access at a constant base plus a byte index
(an `abs,X`/`abs,Y` operand, a constant address plus a byte the code computes) is a view of
the region or held span its code reach lies in, at its base where that holds it, else at the
span's origin, numbered by first use in the code: `table3[v]`, not `R7[0x7E + v]`. It is a
`table<n>` where no store takes that base, else named for what a call does to its first byte
(*What a call does to its state*, `playloop.kind`): the SID register a moved value reaches
(`pw_lo0`), else `pos`, `counter`, `acc`, `sweep` or `flag`, else `array`; `info["arrays"]` gives
the address of each by name. A store takes a base wherever the view
starts in the region its runs reach, whichever span the site that names it first reads
through. The header defines `<name>_ORG`,
`<name>_LEN` and `<name>` as a pointer into the storage holding it (a pointer to constant
bytes for a `table<n>`). An access through a 16-bit address (a patched operand, a pointer)
keeps the address the code computes, less its region's origin. One that a pointer pair's constant
bytes make a constant plus a byte (`(zp),X`, *Memory*) is such a view too, not an access of its
data block.

With run facts (*Certified facts*, `Facts.states`: each state's accesses), each state's
header holds of a data block only the bytes that state needs, packed in address order
(`deity_informant/cgen/packing.py`): every byte the `.c` names otherwise than by a read
site's offset, each read site's object from its origin to the last byte it reaches in that
state's run, each array from its origin to an operand of its sites it holds (no access of
the run records an instruction's fetch), or to the one address the other states' runs take a
site at that this state does not run, as the `.c` names it, and every other byte the state's
run accesses there.
An array so held and named
at an access that is none of its recorded sites is an error. The `.c` reads a block as
`Bb[Bb_IX(a)]`. Packed, `Bb_IX` is `cgen_ixb(a)`, which finds the part holding `a` by
`CGEN_Bb_LO` and places it by `CGEN_Bb_POS`. Without the facts, or where the `.c` has a helper
that finds an array by an address alone (`rd`, `wr`, `oob_*`, `cgen_var`, `codechk`), a block
is whole and `Bb_IX(a)` is the address less `Bb_ORG`.

A block's array is defined in section `.data`, and so is each region or held span the `.c`
indexes, by a variable offset, from more than 32 bytes below its start or from an address less
its origin: llvm-mos reduces such a place to a byte for an array it puts in zero page. The 32
bytes are its imaginary registers, which lie there below any array.

With run facts, the reader sites of a block that go through one *stream* read one object,
numbered in code order (`Ob_j[(uint16_t)(p - Ob_j_ORG)]`), whatever packing saves: each
state's header gives it `Ob_j_ORG` and `Ob_j_LEN` (the hull of its sites' proven addresses in
that state, its first byte where it has none) and `Ob_j` as a view into the packed `Bb`. A
stream is what the pointer comes from: the tables and cells its two bytes are loaded from,
whatever byte is added as the position (`Func.stream`), so a pattern read at several sites or
in several functions is one object. A site's offset is always 16-bit: how far a state's read
reaches is song data. Where pointers are 16-bit the header folds the origin into `Ob_j` and
defines `Ob_j_ORG` as 0, so a read adds one constant to its pointer. The index byte of a `(zp),Y` read is reduced to a byte
(`(uint8_t)(v1 + 1)`) unless the index values of the certified runs (of the synthetic ones, for a
read no certified run takes) show that it never wraps.

`translate(..., placed=True)` prints each read of a block object as `Ob_j_AT(X, K)` (`K` the
address's constant, `X` the rest) and gives each state's header a place per block whose objects
the `.c` reads: `Bb_ADDR`, the address where the object most sites read lies at its origin.
Built with `CGEN_PLACED`, `Bb` is `((uint8_t *)Bb_ADDR)` in place of the array (`CGEN_STORAGE`
and `CGEN_EXTERN` leave it out; `Bb_LEN` and `Bb_INIT` are for the loader) and that object's
`_AT` reads the byte at `X + K` itself, any other object's that less its `unfolded` offset.
Built without it, every `_AT` is the read without `placed`, so one lift builds either way.
`info["placed"]` gives per state and block `addr`, `object` and `unfolded`, each other object's
origin less where it then lies (the constant its reads still add). A block that would run past
`$FFFF` raises `ValueError`. Without `placed` nothing changes.

### Layout names

A caller that knows a program's data, a player's format for one, names it with `layout`:

```python
from deity_informant.cgen.layout import Table

layout = [
    Table(0x1A00, 128, "pattern_ptr_lo", points="pattern"),
    Table(0x1A80, 128, "pattern_ptr_hi", points="pattern"),
    Table(0x1019, 3, "slide", stride=49),
    Table(0x1C00, 96, "pitch", before=1),
]
c, h, info = cgen.translate(image, entries, volatile, layout=layout, ...)
```

A `Table` is `length` bytes `stride` apart from `address`, so a record's field, a voice's
variable and half of a word kept as two arrays or as pairs are each one. `before` is how many
bytes below `address` the code may index it from (`pitch-1,X`). `points` is what the pointers
it holds lead to. A length may be only a bound: tables may overlap, and an address belongs to
the table that starts nearest, a field to that of its first byte.

The names are put on the finished C (`deity_informant/cgen/layout.py`): with them mapped back,
the `.c` and every header are those translated without a layout, up to line breaks and the arrays
kept for a name where they are [rows](#rows-in-the-c) without it. They go by
what the code names, which every start state and song shares:

| in the C | takes |
| --- | --- |
| a scalar, a field over the state's copies, an array of data | the name of the table it starts in; `slide_at1` from element 1, `pitch_less1` one byte below |
| the halves of a word | `pattern_ptr_lo` and `pattern_ptr_hi`, read as `word(pattern_ptr, i)`; an offset goes before the ending |
| a block object, `O1_0` | the `points` of the tables its pointer is loaded from, never the table at its own address, which is song data; a second object is `pattern_2` |

What is made from a name follows it: `slide_INIT`, `pitch_ORG`, the states of a patched opcode.
Regions, blocks and held spans, and the constants of the `.h`, keep theirs. So does, with the
reason in `info["layout"]`:

- a field whose elements are not the table's in order, one after another;
- half of a word whose other half the layout does not call the same with the other ending;
- an array the runs index and never reach the table by: it starts below another, in this one's
  bytes. This alone goes by the runs, so two song sets lifted apart may differ in it where only
  one reads the table so. Without run facts it is not known, and the name says only where the
  array starts;
- an object whose pointers do not all come from tables with one `points`;
- anything whose name the C has already (a local, a function, a register, another array).

`info["layout"]` has a row per table: `name`, `address`, the C names that start in it (`used`),
those its pointers lead to (`points`), those that keep theirs (`kept`, `{name: reason}`) and,
where it names nothing, `why`: no run accesses it, the C reads its bytes as a region's or held
span's, or the C has no byte of it. The rest of `info` uses the names of the C, and `Lift`
answers for them.

`ValueError` refuses an extent outside the address space, two tables with one name or one
address, a `points` that is a table's name, and a name that is no C identifier starting with
a letter, is a word of C, the header or the runtime, or is of a kind the translation makes:
a part in capitals (`x_ORG`, `S_1F`, `MEM_K12`), one or two letters and a number (`v1`), a role
or register and a number (`table3`, `pw_lo0`), or an ending `_t`, `_x`, `_at<n>` or `_less<n>`.

### Named values

A `Table` may also say what its bytes are (`values`) and what the program indexes it by
(`index`), each an `Enum` of the numbers' names:

```python
from deity_informant.cgen.layout import Enum, Table

command = Enum("command", {0: "CMD_NONE", 1: "CMD_UP", 2: "CMD_DOWN", 3: "CMD_GLIDE"})
layout = [
    Table(0x13A1, 3, "voice_command", stride=7, values=command),
    Table(0x1A00, 3, "command_code_lo", stride=2, before=2, index=command),
]
```

With `index`, number `n` reads the byte at `address - before + n * stride`: a table of words that
starts with effect 1 and is read as `LDA words-2,Y` has `stride=2, before=2`, one indexed by a
high nibble from 2 `before=2`. The `.h` defines the names the `.c` has (`enum command { CMD_NONE =
0, ... };`), which prints them as `case CMD_UP:`, `== CMD_UP` and `voice_command[v1] = CMD_NONE`.

Names replace constants alone, in `deity_informant/cgen/enums.py`; with the numbers put back the
C is that without them. A constant has a name where it is proven to be that value:

- it is a `case` of a `switch`, or compared by `==` or `!=`, with a byte that every path to it
  (through locals, parameters and results) loads from the table's bytes;
- or with a byte that has indexed the table before, at every test the instruction makes, as a
  dispatch does: also what the byte is after arithmetic, `v >> 4`, where that is the number the
  table was read by;
- or it is stored in the table.

Every other constant stays a number: one tested by `<`, or as `!x`; one the byte is tested for
after arithmetic that changes it; a `default`; one of a byte several tables give under different
names, or that another source gives too; one in code printed once for routines that differ in it;
a byte passed on without a load of the table, as where LLVM forwards what was just stored in it.

What a load or store reaches is what the proven runs access by it, else what the code bounds it to.
So, as with an array's name, two song sets lifted apart may differ in a constant's where only one
reads past the table.

`info["enums"]` is `{enum: {name: value}}` of those the C has (`Lift.constants`). A table's row in
`info["layout"]` has for `values` and `index` the `enum`, the names `used`, and the `unused` with
why. `ValueError` refuses an enumerator that is no C identifier, is the header's or the runtime's
(`x_ORG`, `R0_LEN`, `INT8_MAX`) or names two things, a number that is no byte, and two
enumerations of one name.

### Certified facts

`translate(..., proof=facts)` takes each instruction's data accesses over every run from the
caller ([certified](certified.md)): the union of the certified runs of every start state of
the song set. They are the lift's proof, the code only checks them. The instructions they
show ran and the transfers they record are the code: an instruction or a branch arm no run
takes is a deopt (`wholeprog.lift`'s `ran` and `ran_edges`), its bytes constant code, and
copies of one routine fold where the code's shapes of the cut discovery match. The joins
come from the cut discovery; with `synthetic`, the runs are the song set's joined with the
synthetic ones, and the sides they find unreachable fold. The facts bound every data access and give it the cells it
touches ([certified](certified.md#consumers)), so none has a zone check, and size the header (extents, lengths, packing, placement).

A byte the certified runs store is never held constant, whatever one value every start
state leaves it (`ran_accesses`' stores, `analysis::Hold`): play's entry sees any state of
the orbit, not only the start state. Of a byte init leaves at one value that the runs store,
the entry's values are every value the facts' `cells` give it (`known`, `orbit_values`).

### Table extents

With run facts, the tables indexed accesses read and write have the extents
[extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md) proves; the regions are those the code's accesses touch. Whether an
access is clamped is darc-cyty's (`printer.Module.clamped`): some copy of its instruction is
an overrun of the layout (`Layout.overruns`), its certified runs taking bytes outside the ones
it indexes. An index the runs keep inside its table object's extent reads and writes its view
plainly. The code's
[index ranges](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md#index-ranges) bound the layout's extents where they bound the
index, the certified reach where it is shorter, and check the facts: a run outside one is a
contradiction (`info["extents"]`). A detected object holds every byte its runs store, so only
over declared tables is a store clamped: it is made only inside,
`if (i < array0_END) array0[i] = v;`, the bound the header's (the proven extent, else the
certified reach, `printer.Module.run_reach`; a bound of a site at another base than the view's has
the offset as suffix, `_END_10`, `_END_M32` below it); such a store with addresses past its
extent is an `info["overruns"]` site with its object as `ok`.

A read is a plain index, `table3[i]`, clamped or not: its view holds its ordinary entries and
its *overrun entries*, the bytes past its extent its proven index reaches
([extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md#overruns)), in memory order (the view's `_LEN`; `<name>_OVERRUN` the
first overrun entry, where it has any). Song data and unchanging code there are the view's
initial bytes. A byte the `.c` holds apart from the view, a promoted cell (a variable or a
self-modified operand, [State](#state)), is *mirrored*: wherever play stores the cell, a
redundant assign writes its new value to the view at its address,
`V2_f00[v6] = v10 - 1; table5[0xD2 + v6] = V2_f00[v6];`, so a read past the extent reads what
the original reads. The mirrors are the cells play stores among the bytes each clamped read
may reach from its base, as darc-cyty decides them: within its interval in the lift, and
no further than its object's overrun entries reach, as the run facts of every start state of
the song set prove them, so the `.c` is one for every state; each is written through the view
of the nearest such read below it, whose length then holds it. A byte no proven index reaches
is never mirrored. Only a read of a view takes a store's mirror, and only where its certified
runs read a byte the store writes (`printer.Module.mirror_of`, `span_reads`): a read of
promoted cells (per-voice state in the operands of blocks among the code, read across the
blocks) reads their variables, and a view whose reads step over the stored bytes never reads
them, so neither needs one.
A mirror is made where the store's address may lie in the read's span: by the addresses the
certified runs give its instruction (every copy's, `printer.Module.run_addrs`), else its
interval where no copy runs. A store none of whose addresses does has no mirror, one all of
whose do an unguarded one; otherwise the guard is one comparison (`cfunc.CFunc.span_test`):
the bound that can fail where the other cannot and no address lies below the view's anchor,
else the 16-bit unsigned distance from the span's base within its length,
`if ((uint16_t)(0xFFF4 + v1 * 0x31) <= 0x62)`, as llvm-mos's 16-bit `int` wraps.
A store of such a cell whose offset into the view the lift cannot name is a lift error, listed
in `info["unmirrored"]` (its instruction), the target none.
`info["extents"]` reports the layout with each object's overrun entries by kind, each indexed
access's clamp (`clamps`), the counts of the clamped and unclamped, and each store printed
with a darc-cyty mirror (`mirrors`: the mirror's JSON, its `store` instruction and the `view`
written, null where none holds it).

`translate(..., tables=...)` chooses the layout: `None` (the default) the one
[extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md) detects; a declared layout (`darc_cyty.extents.Declaration` or its JSON form,
[extents](https://github.com/anarkiwi/darc-cyty/blob/main/docs/extents.md#declared-tables)) placed and checked by the same facts, the lift
consuming it unchanged; `darc_cyty.extents.NONE` (`"none"`) none, the lift with run facts making no
extent object, no clamp and no `info["extents"]`, as a layout of no tables. A declared
layout needs `proof`; its objects size the header as detected ones do, and the `.c` is the
same.

## Traps and computed jumps

The lift resolves a `JMP (ind)` whose pointer is stored from loads of a constant table (or
from constants, or is a constant word of the code span no store writes), a `JMP`/`JSR` whose
operand bytes a store writes so (in the same call, or earlier: then from the values every
store may leave in them), an `RTS`/`RTI` that returns through an address pushed so, a `BRK`
through the vector the program stores, and an `RTS` returning past a call's inline arguments,
from the code alone ([wholeprog](wholeprog.md#static-proofs), *Computed jumps*; one through a
vector no store writes is a call of the handler it holds, with no trap): the targets are
the table's words over the index values inside the table's extent, which no store may change.
An index the code does not bound, such as a command byte of state data, reads the table up to
where the layout ends it (*Table extents*: a split table's low column at its high column, any
column at the next object the code accesses, the first of the jump's targets past its first
byte, or the end of `loaded`), and an index guard
traps before a load past it. A store (or read-modify-write) to a constant base plus such an
index, whose base lies inside `loaded`, is guarded alike where it reaches past
`loaded`, and past every address the certified runs store to there, into bytes no store with an
address set writes: it traps before a store there, so its interval, and its region, ends with
`loaded` or the runs' last address. A load past `loaded` reads out of bounds
(`oob_rd`) and a store into code past its array writes out of bounds, as below. A transfer whose target bytes are each a constant or a column of one
table indexed by one value (`LDA lo,X; STA op+1; LDA hi,X; STA op+2; JMP op`: a `JMP (ind)`
pointer, an address pushed for `RTS`/`RTI`, a `JMP`/`JSR` operand or a branch offset written
so, the index itself possibly a byte read from data) is a switch over that value (`case 3:`,
the values selecting one target sharing its arm), the same for every origin: the register
holding it; where the register is written before the transfer, the byte of data it was read
from (read again, as no store may have written it), else a variable holding its value from
before that write, copied before each write (writes on paths that join, or of contexts the
transfer is reached in, share one variable, as their values do: `y = x` on one path, `y = b`
on the other, `switch (y)`): a local of the transfer's function where every path from its
entry to the transfer passes a write and none of its callees runs one (in an instance function
one write per merged instruction); else a parameter of the functions on the path from the
write's function (`f1(a, y)`) where the transfer's function is on no call cycle and calls no
function running a write, and no function running one is on a call cycle or an instance
function (at most eight such variables; else the switch is over addresses). Any other, as one whose index paths hold in unlike ways or a target computed by
arithmetic, is a switch over code addresses (`case CODE_ORG + 0x23:`); either has its last
target as the default, with no trap. A `JSR` through cells calls one function whose body is
the switch over its targets (the handlers its arms): over the index when every `JSR` it serves
selects by one, else over the operand it is handed, whose high byte relocates in it
(`switch (v2 | CODE_ORG)`). `info["jumps"]` lists them (`{pc: [target, ...]}`). Programs with the same
code and tables give the same `.c`; a table a store with known addresses may write leaves the
transfer unresolved. An unresolved one becomes a switch whose default traps; `facts` supplies
its targets: `jump_facts` keeps only the edges leaving those instructions, and the `.c` then
depends on the run that made the facts, which `info["facts_edges"]` reports.

Code cells come from the lift too: every byte of a reached instruction that a store's address
set holds (an indexed store's base plus each value of its bounded index, as code clearing
its own operands with `STA abs,X` in a counted loop) is data, so its stores and the
instruction's reads go to its region with no `codechk`. An opcode cell every store writes
with known values (constants, table bytes, or its own byte saved with `PHA` and restored with
`PLA`, or a byte the straight chain of instructions ending at the store computes from one
cell's byte alone, as `LDA gate; EOR #$C9; STA gate` does: its values are the cell's values
mapped through the chain, `dispatch::cell_maps`, closed to their least fixpoint) dispatches
over them with no trap. A store whose mapped values would make an instruction that runs on
past the cell end at another byte than the cell's other values (`LDA #imm` and `LDA abs`)
leaves the cell's values unknown. Other traps: a deopt the lift keeps (an index past
its table's extent or a store's past `loaded`, an opcode cell some store writes with unknown values holding a value
outside its set, a store whose address is unknown into constant code or a table that
changes it, a store that may hit the stack, a guard it could not prove).

The stack is the calling convention's: every entry starts at `SP = $FD`, so the stack bytes
the program can hold are known (*Stack extent*). A pointer access is not checked against
page 1 by its pointer's value: loads read the stack exactly (pushes and return addresses are
also stored where a load may reach page 1), and a store that may hit the stack bytes traps
before it does.

Flags saved through the stack (`PHP`/`PLP`, a `BRK` frame and its handler's `RTI`) are the
flags themselves: the status byte (`0x30 | c | z << 1 | ...`) is packed only where it is read
as data (`PLA`, a load from page 1 such as a handler's `TSX; LDA $0101,X`), with only the flags
that read keeps (`PHP; PLA; AND #$08` packs `D`), and a byte pulled into the status
(`PHA; PLP`) is unpacked only into the flags read after it ([wholeprog](wholeprog.md#pipeline),
*status lanes*).

### Trap metadata

`info["trap_info"]` holds, per trap `k` of `info["traps"]`, what it stands for: the guards of
the lift's deopts (and the defaults of the switches) the trap is reached by, as the lift
emitted them (`crate::why`: the emitter tags each deopt and `BRANCHIND` with the guards it
leaves by, and the tags survive optimization; one trap may stand for several guards, as a
store's zone and stack checks share one exit):

| key | value |
|---|---|
| `kind` | the kind of its guards, `"mixed"` when they differ (`kinds`: each) |
| `pc` | where it leaves for the reference (`info["traps"][k][1]`) |
| `fn`, `copies` | the function a trap keyed by one (`("deopt", pc, fn)`, `("ind", ...)`) is in; for an instance function each copy's `pc` |
| `guards` | one dict per guard (below) |
| `implied_by` | the union of the guards' `implied_by` when every guard is implied, else `None` |

`info["trap_kinds"]` counts those guards by kind, `{kind: n}` (a kind with none is absent): what a
consumer budgets, so that a data access that regains a static check (`opcode`, `codechk`,
`zone`) shows.

A guard has `kind`, `at` (the instruction it guards; in an instance function the start its
node is keyed by, `copies` each copy's), `fn`, `reg` (`"a"`, `"x"`, `"y"`, `"sp"`, a flag) and
`ok`, the values it lets pass as inclusive runs `[(lo, hi)]` (of the register, the opcode
cell, the pointer or the address), and as the kind has them:

| `kind` | guards |
|---|---|
| `entry` | an entry register outside its declared values |
| `entry_sp`, `port` | an entry's SP or bank port registers other than the ones it is lifted for |
| `index` | an index past its table's extent: `tables`, each `{of, base, end, by, store}`, `of` `"jump"` (a transfer's target words), `"branch"` (branch offsets), `"cell"` (values a store at `store` writes into a code cell), `"data"` (a pointer's seed words or other values) or `"store"` (a store's run inside `loaded`), the column at `base` ending at `end` (exclusive) at `by` `"object"` (the next object the code accesses), `"code"` (an instruction byte), `"loaded"` (the end of `loaded`), `"target"` (a target of the transfer), `"column"` (a byte another column reads) or `"wrap"` |
| `opcode` | an opcode cell holding a value outside its variants (`ok`) |
| `codechk` | a store (`addr` its interval) changing constant code |
| `stack`, `zone` | an access (`addr`) reaching page 1 outside the bytes it may, or a pointer store reaching a zone |
| `return`, `txs`, `decimal`, `sp`, `bank` | a callee returning elsewhere than its call pushed; a `TXS` off the saved height; a pulled status setting `D`; SP or the bank configuration at no planned node |
| `transfer`, `ind` | a computed transfer to an address its table lacks; an unresolved transfer's switch default (`targets` the table's, `resolved` whether the code resolves it) |
| `unmapped` | an access of a volatile address with a bank port nothing proves ([underlay](underlay.md)); it has no guard |
| `path`, `jam` | a successor the plan has no node for; a `JAM` |

`seen` is the runs of values the analysis finds the register holds at the guard (what the
lift proves). For `entry` and `index` guards on `A`, `X` or `Y`, `held` is what holds there on
every path through the function as emitted: `vals` (runs) left by the register guards and
constants before it (copies keep a register's fact; other writes and calls lose it), `by` the
guards that narrowed it and `src` the entry register it still holds; `implied_by` is then the
traps whose guards already keep the register inside `ok` (`[]`: constants alone), else
`None`. A guard the register guards before it imply on every
path is not emitted (wholeprog *Implied guards*), nor an index guard whose register holds only
values inside `ok` on every run (`proven`), so neither has a trap. `opcode`, `codechk` and `cell` guards list their
`writers`, `{pc, entry, exact}`: the stores that may write the byte, from the entries' lift
(`"entries"`), `exact` for a store with one address or an address set.

## Translation cost

Every printed statement and check carries a marker record of what it comes from
(`marks.py`) on its `c_ast` node (`cnodes.Prov`); what survives printing (folded functions,
unread statements dropped) is read back by the printer in text order, the functions the
cognitive-complexity reduction cut from one (`pieces`) read where each is first called, as
the function cut runs them, so `info["emission"]` counts what the `.c` holds (`cost.py`):

| key | value |
|---|---|
| `copies` | `{pc: n}`: the times each original instruction is printed, `n` at least 1 (below) |
| `checks` | one per printed check, in that order: `kind`, `at` (the access or guard's instruction) and `trap` (the `k` its failure takes, else `None`) |
| `traps` | `{k: n}`: the printed `trap(k)` calls |

An operation is printed once per visit of the blocks printing it: a block the structuring
prints in two places (a shared tail, a tail call printed in place) prints its operations
twice, a value printed at several uses of one visit once. An instruction's operations that one
lift node holds and the inliner places through one chain of call sites (its MLIR location,
`loc("pc"("function:block"))` and the `callsite` locations inlining adds; a location LLVM fused
is its first part's) are one emission;
`copies[pc]` sums, over its lift nodes and call chains, the most visits printing one of them.
An instance function's operation is printed for each copy's instruction.

The checks are `codechk`, the bounds-checked readers' calls (`rdCj`), the tests of a bounded
access before its `oob_*` arm, `rd`/`wr` and `oob_*` calls, and the `index`, `zone` and
`stack` guards a deopt tests with no call (one per printed `trap(k)`).

`cost.sites(emission)` lists the cost sites: `E1` for each printed copy of an instruction past
its first, and `E2` for each printed `trap(k)` past the checks leading to it.

With `lines`, the printer puts `#line N "file"` before each line it prints, naming the record
in force, and around each check, the enclosing record resuming after it; the lines are laid
out with no column limit, so each line keeps its directive:

| file | line | code |
|---|---|---|
| `6502` | the instruction's address | an original instruction's statements and conditions |
| `check` | the check's index in `checks` plus 1 | a check and its failure arm |
| `trap` | `k` plus 1 | `trap(k)` |
| `access` | 1 | the access helpers (`rd`, `wr`, `oob_*`, `rdCj`, `rdBj`, `codechk`, `cgen_var`) |
| `copy` | 1 | block arguments' copies |
| `frame` | 1 | function heads and closing braces |
| `runtime` | 1 | the prologue, init's replay and whatever follows the `.c` (the host's) |

`tools/csize.py`'s `owners` gives the bytes of each `(file, line)` of a build with `-g` from
its DWARF line table.

## Validation

`tests/test_cgen.py` compiles each output with gcc (`-std=c99 -Wall -Wextra -Werror`) against
`deity_informant/cgen/harness.c` (`cgen.harness.build`; each build a library of its own path, as the loader hands back one already
loaded from a path) and compares the volatile writes (and sensitive reads) of many consecutive
calls, memory persisting, with `wholeprog.reference_call`; it checks relocation and data
invariance, the gotos (a non-series-parallel join's edges, a
computed branch entering one run at three points), pointer reads from split tables an
unbounded byte indexes with a growing `Y` read through one bounds-checked span, a pointer pair
reused as scratch between its uses keeping `rd` only where its scratch values reach, and their
provenance (instruction starts of
the lift), short-circuit conditions, the structuring (a shared tail kept in each procedure,
multi-exit and two-entry loops, switches from compare chains and jump tables, kept callees' parameters, wrapping
addresses), computed jumps and calls through operands written from tables (in the same call
or an earlier one), computed transfers switching on their index (carried past its register's
write, pushed, a branch offset, read from data) and on the address where no one index
selects, an index past a split table's extent trapping, a split table at the end of the program stored
at an unbounded data byte held in arrays ending with the program and trapping past it, a cell reload forwarded from the register stored to it past such a guarded store, that store and a load of its index past it untested (one around the guard or
past the table tested), an opcode restored through
the stack, a pointer into zero page with no stack check, a jump's or-ed high byte under
relocation, determinism (repeated, with the blocks shuffled and under other hash seeds), the entries
lifted from the states init leaves, init replayed (a table-driven block copy with a
self-modified length overwriting a routine init ran, with no copy tables; an init polling or
reading the device, its writes replayed in order; a relocator's operands constants of the
header; init relocating by `A`, reading data, making I/O writes the data decides or copying a
block per value of `A`, the same `.c` for every state, each state played from its own `.h`;
an opcode init leaves per state a dispatch over the states' opcodes; a probe patching an opcode settled at the machine's value), each state from
a fresh image, each state's header packing only the block bytes its run facts read
(`tests/test_certified.py`, `tests/test_facts.py`, `tests/test_packing.py`), and an llvm-mos build.

`deity_informant.cgen.harness` does the same for any image: `build` compiles a translation
with the harness, `replay` makes `[(name, a)]` calls of the library and of the reference
(`Overruns`: the reference where a store past its declared table's extent does nothing) and stops at the first that
differs, and `translate_and_replay` translates, writes, builds and replays (its init called
once, first, for the one value of `A` its calls give, from the start states the caller gives,
with the run facts the caller certifies: the harness produces no facts). `tools/cgenplay.py` is its command line
(`--init`; `--proof --length N` certifies the facts of `N` calls of each entry only, awhbitahl's length mode, `certify(calls=N)`; `--loaded LO-HI` names the program's bytes in a raw 64 KiB state, as a memory dump
after an init routine) and prints `tools/cmetrics.py`'s table, the sizes, the computed jumps resolved from the code, the
traps and the stage times. It also checks the lift's tail calls (a routine fallen into for its
third voice is one function with three call sites) and instances (unrolled copies at a stride
are one function of the copy's index whose I/O register is `0xC000 + Kn[k]`, `Kn` the
offsets `{0, 7, 14}`, called for each copy in order; copies sharing one trap; determinism and
relocation invariance of a folded program; copies' operand cells as one field array indexed
by the copy, at uneven distances too; a patched operand as a scalar, a patched compare
immediate as a loop bound, cells a counted loop indexes as a field it steps an element number
through; per-copy immediates and
branches on them as constant tables; statements alike only in a prefix of their blocks not
folded; copies at a stride wider than 8 bits reach holding their cells as fields and data
indexed by a byte from per-copy pointer tables into a region; a
compare only some copies have one compare with the index or a table; copies entered at a
branch after loads they differ in one class entered at the branch), a voice loop's index bounding the throw-away read of the indexed I/O store in the
routine it calls through a `BRK` and through a stack switch, and return addresses as
continuations (inline arguments of one and two bytes read through the pulled return address
from several sites, each a constant code byte with no code address a value; one advanced by
an amount the code does not decide trapping; one a store writes a variable; `PHA`/`PHA`/`RTS`
to a constant; a `BRK` handler reading its signature byte through the pushed address; a
`BRK` through a constant vector; an `RTI` through a table frame choosing on its index; stores
no load reads dropped).

`tools/csize.py OUT.c OUT.elf --info info.json --image IMAGE --org ADDR [--header OUT.h]`
attributes a compiled translation's code (an ELF built with `-g`): per C function its bytes
from the line table (inlined code counted where it came from) against the original instruction
bytes of its `pcs` (the instructions code is left for after optimization), split by origin: `trap` (a `trap()` call and the test guarding it), `dispatch`
(`rd`/`wr`/`rdCj`/`oob_*`/`codechk` and the lines calling them), `cell` (a test of a code cell's byte),
`arith16` (16-bit values) and `other`.

`tools/cclones.py` measures how much of a `.c` repeats up to names and constants (and which
functions are near-identical).

Upstream LLVM does not recover the per-voice routines from cgen's code: lowered to LLVM IR
(`--convert-to-llvm`, `mlir-translate --mlir-to-llvmir`), `opt -passes=iroutliner,mergefunc`
removes almost none of the per-voice code (MergeFunctions
merges only identical functions; IROutliner outlines similar straight-line sequences of one
block whose cost model accepts them, while each voice copy is a multi-block region whose
blocks interleave with the other copies' in the layout), and without its cost model
(`-ir-outlining-no-cost`) the IR grows. The copies are recovered in the lift instead
([wholeprog](wholeprog.md#pipeline), *Instances*).

### Recorded reads

A volatile read is made in its place among the call's volatile accesses, and its value is
unknown. The claim is of the accesses: where each read answers what the original's did, the C
makes the same reads and writes in the same order. It is not that a device answers the C as it
answers the original, whose accesses it meets at other cycles. `info["reads"]` holds:

| key | |
|---|---|
| `dropped` | the instructions whose read the `.c` does not make: nothing uses its value (`Module.drop_unused`), and its address is not of `sensitive_reads` |
| `unsure` | those whose read it drops in some places and makes in others, or that an optimized read no longer names |
| `claim` | the claim above, where the lift has a volatile read |

`harness.replay_answers` holds a build to it: the original runs with each read of `inputs`
answered by the caller, the build's reads of them answer the same values in order, and the reads
and writes of each call are compared, address, value and order, but for the reads `dropped`. An
original that makes a read of `unsure` is an error. A comparison of the writes alone misses a read
of another register, of a stale value or in another place that happened to answer the same.

### Indices shared by callers and table views

A byte that indexes records apart in memory is an offset: 0, 7, 14 for three voices. An argument
of a block or of a private function that takes evenly spaced values counts records, whether its
sources are constants, itself stepped round a loop, or another such argument: its value is
`first + step * number`. `deity_informant/cgen/records.py` passes the number beside the offset,
through loops and calls alike. Fields and a chip's registers (`SID_V_CTRL(v2)`) go by the number,
and MLIR's dead-value pass drops an offset nothing else needs, so nothing divides. Where a
routine is passed an offset that serves more accesses of bytes than it has fields, those fields
stay bytes too (`Module.offset_fields`), so no routine takes both for a few fields' sake. A loop
whose end does not bound its counter still counts records: `offset = first + step * number` holds
modulo 256, and an odd step gives each offset one number. A byte whose low bits are never set
(`a & 6`) is shifted. Any other offset selects records only where the proven facts say so, and is
divided once, where it is made. The exported function interfaces stay
unchanged.

Two read-only indexed views with adjacent bases can share the lower base
when the code uses the same index value for both in one function and their
span and relocation agree. Each instruction keeps its original extent.
The higher view reads the following element.

The values an argument takes are those its sources pass, so they bound a store some of the
records' runs alone take: a branch only one record enters does not keep the records in memory.
The bytes between the addresses a certified store takes are in its region, constant or not, so
that it indexes one array. A field whose number also picks a voice's registers is named after them
(`sid_v_state0_f04`).

The lift's provenance records the parameters that are numbers and the offsets they stand for
in `indices`, paired byte arrays in `signed_words`, and the bases and names
of combined views in `shared_views`. For field candidates that stay in memory
or go unread, `field_reasons` maps the byte address to the exclusion reason.

Use `compact=True` with `translate` or `render` for byte-oriented targets.
It preserves byte arithmetic and
independent view bases, and divides no offset: the bytes one it would divide indexes stay arrays. A pointer read from two adjacent bytes is one
word (`word_at`), which the compiler adds to whole. This choice is independent of splitting
the generated source into translation units.

### Pointer reuse

A pointer or word read again with no store between that may reach its bytes is read once:
LLVM's memory passes find it before the bytes are joined, and its scalar passes share the word
([words through LLVM](arithmetic.md#words-through-llvm)). A call may write whatever the
functions it reaches store to; before the C is emitted those sets, closed over the call graph
as address intervals, let a fixed byte load be recomputed across a helper call when no
reachable store can touch it.

The `deity_informant.effects.Effects` API compares sets of disjoint storage
cells. `conflicts` identifies shared cells with a possible write and
`independent` additionally rejects barriers. Callers must establish
control independence and classify observable operations as barriers.
As in the device model, host I/O callbacks
must leave ordinary lifted RAM untouched. A trap cannot return.
