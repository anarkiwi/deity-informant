# Machine code as C

DI lifts 6502/6510 entry points, applies the machine's memory and I/O rules and
produces executable MLIR. [deity-informant-emitc](https://github.com/anarkiwi/deity-informant-emitc)
compiles each module to C99. DI supplies MLIR and optional names for address
operands and storage views. DI owns run facts, initialization, device behavior,
traps and the division into compilation units.

## LLVM tools

Install the [native extension](native.md) and put LLVM 22's `mlir-opt` on
`PATH` for emission. MLIR is read through `irbridge-read`. The lift also uses
`mlir-translate` and `di-state`. The Docker fallback covers all four except for
emission, which needs `irbridge-read` on `PATH`.
[llvm-irbridge](https://github.com/anarkiwi/llvm-irbridge) checks the compiler versions
and supplies the MLIR reader, SSA index and branch operations. `cgen.mlir.runner()` resolves
its one `Toolchain`. Every pass is named in a `Pipeline` and every tool runs through the
toolchain's `read`, `stream` and `run`. DI decodes
instruction provenance on import and applies machine-specific memory rules.

For a local installation with the [LLVM apt repository](https://apt.llvm.org/) enabled,
run these commands in the Python environment where you installed deity-informant.

```bash
sudo apt-get install g++ libmlir-22-dev llvm-22-dev mlir-22-tools
mkdir -p "$HOME/.local/bin"
src=$(python -c 'from importlib.resources import files; print(files("deity_informant") / "_llvm")')
sh "$src/build-di-state.sh" "$HOME/.local/bin/di-state"
sh "$(python -c 'from llvm_irbridge.reader import BUILD; print(BUILD)')" "$HOME/.local/bin/irbridge-read"
export PATH="$HOME/.local/bin:/usr/lib/llvm-22/bin:$PATH"
```

Rebuild both executables after upgrading deity-informant. Check the installation with
`irbridge resolve --tool mlir-opt --tool mlir-translate --tool di-state`.
They must all report the same LLVM major version. From a checkout the same script
is `docker/build-di-state.sh`. Set `LLVM_CONFIG` and `CXX` to override `llvm-config-22` and
`g++`.

## SSA and call results

MLIR promotes registers, inlines eligible calls and folds expressions.
Its `remove-dead-values` pass removes unused arguments and results. DI
tags each remaining position with its register identity.

Return forwarding, byte origins and storage names share a traversal of
MLIR block arguments and direct calls. Each callee result has a summary
in terms of its formal parameters. Applying that summary at the requesting
call keeps different callers separate, including across recursion. Edges
after a nonreturning `trap` provide no evidence. Forwarding requires one
unchanged argument on every returning path. Naming can also follow
arithmetic operands, casts and the data arms of a select.

Late word and device rewrites can leave unused lane extractions and
device address helpers. Only expressions identified as discardable by
the rewrite are eligible for cleanup. An unused load retains its
original position and source location.

## Translation

Load a raw binary at its origin. Address ranges in the inputs exclude the upper bound.

```bash
python -m deity_informant.cgen program.bin --org 0x1000 --entry 0x1000:tick \
  --volatile 0xd000-0xe000 --source-map program.json -o program.c
cc -std=c99 -c program.c
```

The Python equivalent takes the full address space.

```python
from pathlib import Path
from deity_informant import cgen

data = Path("program.bin").read_bytes()
image = bytearray(65536)
end = 0x1000 + len(data)
image[0x1000:end] = data
inputs = cgen.Translation(loaded=(0x1000, end))
args = (bytes(image), [(0x1000, "tick")], [(0xd000, 0xe000)])
code, header, info = cgen.translate(
    *args, translation=inputs, output=cgen.Output(header="program.h")
)
Path("program.c").write_text(code)
Path("program.h").write_text(header)
```

Pass sensitive I/O addresses via `sensitive_reads` and computed jump facts via
`facts`. A device model in `Translation.devices` adds its sensitive reads.
Use `Translation.live` for RAM ranges the host observes between calls. A run
proof supplies its own scope and excludes explicit live ranges. Keep the image,
states, device model and proof consistent with the execution being compiled.
Flat keywords for supported options are accepted when the corresponding group is omitted.

## Periodic entry calls

By default, C generation analyzes each entry without a periodic driver, even
when you supply post-initialization states. Use `--playroutine-iterator` when the host
invokes a routine once per tick and the entries alone update the tracked
RAM between calls. For example, a cursor initialized to zero and advanced
modulo four can then be bounded to the four reachable positions.

```bash
python -m deity_informant.cgen program.bin --org 0x1000 --entry 0x1003:tick \
  --state initialized.json --prologue init --playroutine-iterator -o program.c
```

Use `cgen.Translation(iterator=True, states=states, prologue="init")` with
`translate` or `translate_portable`, or pass `iterator=True` to `cgen.lift`.
The replay tool accepts `--playroutine-iterator` alongside `--init`. The tune scorecard
and Gravity Inversion request this mode explicitly. The `translate` result
records the setting in `info["iterator"]`.

The [driver analysis](wholeprog.md#driver-loop) joins the initial values
with values at returns to the host. With no initialization evidence the
driver starts with unknown values. Proofs still apply only within their
declared scope. The host remains responsible for scheduling interrupts
and calling each entry. The entry ABI, init replay and folding of duplicate
routine bodies are independent of this option.

## Calling the code

Link the object with a host providing the external functions referenced by the program.

```c
#include <stdint.h>
uint8_t io_read(uint16_t address);
void io_write(uint16_t address, uint8_t value);
void trap(uint16_t id);
```

The trap handler must transfer control away from the translated path. Look up
the ID in `info["traps"]`. Ordinary entry points return void and receive the
accumulator as a `uint8_t`. Entries in `info["status"]` also take a second
`uint8_t` with the incoming processor status. A replayed prologue takes no
arguments and reproduces initialization I/O.

The default header **defines** initialized storage. Include it once, as the
generated code does. `info["memory"]` maps each storage name to inclusive
logical bounds. `info["regions"]` uses (origin, length) pairs. For ordinary
arrays, address `a` indexes element `a - low`. The optimizer may remove
unobserved writes. Declare observable RAM before lifting.

Certified storage may have a more compact representation. To interpret a
generated name, check the following maps before using the ordinary formula.

- `info["state"]["cells"]` covers instruction bytes and
  `info["state"]["span"]` covers the remaining bytes of the code span.
  `info["state"]["members"]` lists objects grouped in the state structure.
- `info["state"]["vars"][name]` is the address of a scalar byte.
- `info["state"]["fields"][name][i]` is the address of writable
  state promoted to a field of instance `i`. Each use selects an instance
  through its selector, an aligned induction variable or a constant element.
- `info["state"]["smc_operands"]` counts distinct mutable instruction bytes,
  excluding opcode starts even when instructions overlap. The counts span
  all initial states of one translation. `scalars` and `fields` count
  promoted bytes. `unread` counts operands absent from the remaining memory
  operations. `unlifted` is the sum of the residual counts in `bytes`.
  A retained byte counts once, using the most general access to it. In
  increasing order these are fixed members of shared storage (`family`),
  byte indexing (`indexed`), computed addresses (`pointer`) and mixed or
  runtime accesses (`unknown`). Allocation gaps alone never count as uses.
  `tools/cgenplay.py` prints the unlifted count and its breakdown.
- `info["memory"][name]` gives the inclusive bounds of an allocation in the
  program's memory. A flat allocation covers the whole of every layout table
  its accesses touch, so a byte at address `a` is element `a - low`.
- `info["strides"][name]` is the distance between adjacent elements of a
  packed field. Element `i` corresponds to `low + i * stride`. Different
  fields can have overlapping bounds and disjoint address sets.
  Rows sharing a byte selector with an adjacent dense array spanning complete
  groups keep its original byte displacement. An adjacent group of the same
  width and count with both end columns present can also share this layout.
  The access certificate must establish every missing interior column as padding.
- `info["indices"][name][i]` gives the original address of element `i`
  when packed copies have unequal spacing.
- `info["windows"][name][label]` gives the inclusive bounds of immutable
  data retained for that state. Index relative to the window's low address.
  High below low means no data. Trailing zero padding to a shared array
  length has no logical address.
  `info["window_origins"][name]` names the scalar holding that low address.
- `info["padding"][name]` lists inclusive address ranges of zero-filled
  holes. No load or store of this object reaches those ranges. A second
  object may occupy the corresponding logical addresses.
- `info["table_accesses"][i]` gives the store flag and instruction PCs of a
  memory operation. Match `"tables:i"` in the line map to identify emitted
  uses. A folded operation can represent several PCs.
- `info["places"]` gives the rows of the [layout check](layout-check.md): the
  original address of every element of each emitted object, per start state.
- `info["slices"][i]` gives the unwrapped byte-index base and inclusive
  access runs for operation `"tables:i"` in the source maps. It only
  describes indexing into an ordinary array. These origins can name
  subarrays while preserving aliasing with wider accesses.

For each surviving function, `info["provenance"]["functions"]` includes
the incoming `calls` as pairs of source PC and callee entry, preserving
the lifted sites when calls share an optimized tail. Folded function
records also supply `copy_pcs` where instruction rows are available.
`pieces` lists any outlined C helpers belonging to the function. A
terminal indexed device write and return may be shared by overlapping
procedures when both PCs and operations agree. Its helper belongs to
each of the participating functions. Count it once when measuring code
across functions.

`info["structure"]` counts function definitions and goto statements in the
emitted C files. Its `folded` count reports additional procedure copies that
share one indexed body according to the fold records. EmitC does no further
whole-function deduplication after lowering.

## Inspecting recovery

Collect the [storage inventory](portable-inventory.md) during translation
to relate decisions to emitted locations. Pass the returned inventory to
the same counter used by the synthetic replay suite.

```python
from deity_informant.cgen import inventory
from deity_informant.smc.metrics import recovery

with inventory.collect():
    code, header, info = cgen.translate(*args, translation=inputs)
counts = recovery(info["inventory"])
```

`info["provenance"]["semantic"]` holds the individual word, table, cursor
and position decisions. Check `info["unmirrored"]`, `info["unbounded"]`,
`info["unknown_access"]` and `info["overruns"]` separately for memory risks.

Mutable storage has the same layout across initial states. The recovery
counters count the common layout once. State-dependent immutable windows
are recorded for each state under `inventory["layouts"]`.

## Multiple states and files

Certified translations use `Output(compact=True)` by default. The code
includes its initialized data header. Use `Output(compact=False)` to retain
explicit external declarations. Split files always include the declarations
needed to compile each unit independently. Use `Output(outline=False)` to
keep each MLIR function together. Outlining is enabled by default.

`Model.names` supplies register names for constant I/O operands and bases
of indexed accesses. A grouped base names the starting register and the
expression adds a byte offset. Mirrors retain their actual bus addresses.
Certified RAM accesses can use views named for a storage role and the
hexadecimal address of the base. These macros refer to the original
storage, including when two views overlap. Use the memory mapping in
`info` for the physical layout.

Supply `Translation(states=states, prologue="init")` to share code across
initialized images. Select one value of `info["headers"]` by state label and
write it under the configured header name before compiling. The second return
value is the first header. The CLI writes that default and numbered headers
for multiple states. DI rejects incompatible code across states.

With `Output(split=True, header="program.h")`, the first return value maps
filenames to C text. Write every file, write the selected header and compile
and link all returned units. The state unit owns definitions, entry units own
their private helpers, and shared helpers can require an additional unit.

For an independent implementation per state, use `--standalone` (alias
`--emitc`, one state on the CLI) or
`cgen.translate_portable(*args, translation=inputs)`. The latter maps state
labels to compiler results. Compile each chosen `.source` separately. Its
`.header` contains declarations. Ordinary entries in this form always receive
both accumulator and status. Inspect `.source_map` and `.diagnostics` directly.

## Migration

The standalone compiler is required. The compact option controls
declarations independently of function outlining. Remove placement, custom storage
layouts, structure policies and printer-specific options from callers.
Generated names are consumed by callers, tests and the scorecard. Treat renames as API changes. Formatting, control flow and byte identity across relocations may vary. Replace region macros and promoted record
fields with the memory mapping above. Schema 3 replay checks both
machine access and emitted storage signatures. Preserve earlier results
for comparison when regenerating reports.

For lifted programs use `cgen.render(program)` for code, first header and
metadata, or `cgen.render_portable(program)` for code, headers and source maps.
Use `info["source_maps"]` for C locations, `info["provenance"]` for lifted
functions and classes and `info["emission"]` for emitted operations. These
replace printer-specific cost and construct reports. `Output(lines=True)`
adds line directives and adjusts physical line numbers. `Output(info_path=...)`
writes serializable metadata.

See [module capture](planner.md) for auditing word and table operations and
[MLIR experiments](mlir-experiments.md) for optimization experiments.

### Instrumenting reads

Use `Output(preserve_loads=True)` when instrumenting the generated C to
observe reads. EmitC retains explicit loads and passes loaded values into
outlined helpers. This exposes the reads still present in the lowered MLIR.
It does not recover reads eliminated earlier in lifting or make storage
volatile. Apply instrumentation before compiling the C.

### External data names

Pass a layout to the output stage when a format reader knows the data.
For example, two tables of interleaved bytes can describe a record.

```python
from deity_informant import cgen
from deity_informant.cgen.layout import Table

layout = [
    Table(0x3000, 32, "instruments", stride=2),
    Table(0x3001, 32, "envelopes", stride=2),
    Table(0x3200, 64, "pitch", before=1),
]
code, header, info = cgen.translate(
    image, entries, volatile, translation=inputs, output=cgen.Output(layout=layout)
)
```

The `layout=` keyword also works on `translate`, `render` and `render_portable`.
For standalone MLIR with `translate_portable`, the same keyword names
physical storage. Logical C views require the shared C output path.
Each entry may be a Table, a tuple in field order, a mapping, or an object
with the same attributes. A table describes `length` byte positions at
`address + n * stride`. The optional `before` permits an index base below
the first entry. An interior reference receives an offset suffix.
Use valid, distinct C identifiers and distinct table origins.

DI resolves overlapping declarations at the nearest covering origin.
A complete physical array or scalar can take its table name. Indexed
views and fields within a shared object need matching byte evidence.
Irregular or relocating storage retains its generated name when the
declaration cannot establish the same identity across states.
`info["layout"]["storage"]` maps original storage symbols to their new
names. `info["layout"]["views"]` maps caller-supplied field and view
names to base addresses. Data names leave execution proofs, the hardware
map, and `Translation.tables` unchanged. The optional `points`, `values`
and `index` fields are available to format-aware clients.

### Bus operations and control flow

`io_bus_read` and `io_bus_write` name explicitly identified bus cycles.
They use the same host callbacks as the ordinary data operations. Sensitive
reads retain their order even when no computation uses their result.

Use the default `sensitive_reads=()` on `translate` for a player when
the device model has no read-sensitive addresses. This permits unused
bus reads to disappear. The model's sensitive reads are always included.
To check an exact bus trace, pass every volatile address in
`sensitive_reads`. The full replay scorecard uses this mode.
A word can cross branches as a single value even when the high byte
has a mask. The output still performs each byte store in program order.
Record names such as `flags`, `packed_bits` and `shift_count` describe
observed operations. A supplied layout can provide format-specific names.
The default keeps structured branches in their original functions.
`Output(outline=None)` extracts shared continuations and
`Output(outline=True)` also permits separate branch helpers.

### Source registers in C

For a byte written directly to a register or copied there from the
immediately preceding result of the same instruction, DI retains the
destination alongside the producer's MLIR location. If the operation
and result width survive, EmitC can use a name such as `reg_a_1234`
for a local that holds the value written to A at $1234. Storage,
record and operand roles take precedence. A name refers to the source
operation, not to a register assignment in the compiled C. Fused or
ambiguous origins and unproven merges can leave ordinal names.

## Certified access bounds

When a translation supplies `proof`, the lift checks executed instruction variants
against their read and write facts. Missing addresses or indirect read slots and
unsupported range endpoints raise `ValueError` with the instruction PC.
`Translation(report_only=True)` keeps these diagnostics in `info["unbounded"]`.
`info["bound_reasons"]` records sparse hulls, byte-index ranges backed by a
certified base and addresses contributed by synthetic paths.
