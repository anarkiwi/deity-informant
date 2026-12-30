# Machine code as C

DI lifts 6502/6510 entry points, applies the machine's memory and I/O rules and
produces executable MLIR. [deity-informant-emitc](https://github.com/anarkiwi/deity-informant-emitc)
compiles each module to C99. The compiler receives only MLIR text. DI owns run
facts, initialization, device behavior, traps and the division into compilation units.

## LLVM tools

Install the [native extension](native.md) and put LLVM 22's `mlir-opt` on
`PATH` for emission. The lift also uses `mlir-translate`, `opt` and `di-state`.
Its Docker fallback covers the LLVM optimization pipeline only.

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
generated code does. `info["memory"]` maps each physical array name to its
inclusive low and high addresses. Address `a` indexes element `a - low`.
`info["regions"]` uses (origin, length) pairs. The optimizer may remove
unobserved writes. Declare observable RAM before lifting.

## Multiple states and files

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

The standalone compiler is required. Remove compact mode, placement, custom
storage layouts, structure policies and printer-specific options from callers.
Generated names, formatting, control flow and byte-for-byte equality across
relocations are outside the API. Replace region macros and promoted record
fields with the memory mapping above. Regenerate self-modifying code reports
using schema 3.

For lifted programs use `cgen.render(program)` for code, first header and
metadata, or `cgen.render_portable(program)` for code, headers and source maps.
Use `info["source_maps"]` for C locations, `info["provenance"]` for lifted
functions and classes and `info["emission"]` for emitted operations. These
replace printer-specific cost and construct reports. `Output(lines=True)`
adds line directives and adjusts physical line numbers. `Output(info_path=...)`
writes serializable metadata.

See [module capture](planner.md) for auditing word and table operations and
[MLIR experiments](mlir-experiments.md) for optimization experiments.
