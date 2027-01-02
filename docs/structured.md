# Serialized lifts as MLIR and C99

`tools/pcode2mlir.py` takes a pickle of [Program.functions](wholeprog.md#ir)
and the entry address. Use `-o FILE` to write the result to a file.

| Tool | Does |
|---|---|
| `tools/pcode2mlir.py FUNCS.pkl --entry PC` | MLIR with a `func.func` per lifted function |
| `tools/pcode2mlir.py FUNCS.pkl --entry PC --format c` | C99 with natural loops and labels for remaining transfers |
| `tools/pcode2mlir.py FUNCS.pkl --entry PC --format labels` | C99 with explicit labels |
| `tools/cslice.py IN.c` | Frama-C slice on bus writes, deopts and writes to `M` |
| `tools/cplay.py SRC.c --state IMAGE --meta META` | runs C from `A = X = Y = 0`, `SP = $FD` against `wholeprog.reference_call`: the bus writes must be equal (`--ram`: RAM too) |
| `tools/cmetrics.py A.c ...` | lines, statements, `if`, `goto`, `switch`, loops, `int32_t` variables; `--labels`: each `goto` its function has no label for (exit 1) |

The C output uses the [C generator](cgen.md)'s optimizer to promote temporary
cells, then `deity-informant-emitc` for both control-flow settings. The host
provides `M`, `io_read`, `io_write`, `deopt` and `codechk` as in `tools/cplay.c`.

## Semantics

- a 16-bit `LOAD`/`STORE` is a little-endian word; every result is cut to its varnode width;
- a shift by the operand's width or more is 0;
- `codechk(addr, value)` is a value-producing `CALLOTHER`; `deopt(pc)` reports and returns;
- a `LOAD` with no output is kept only when volatile, guarded by its second input;
- volatile accesses are `io_read`/`io_write` calls; `BRANCHIND` dispatches on its function's table, else deopts.

In MLIR, `M` is `memref.global @M : memref<65536xi8>`, a register or stack slot a `memref<1xiN>` global, and a temporary used outside its block a rank-0 `memref.alloca` (promoted by `--mem2reg`).

## Tests

`tests/test_pcode2mlir.py` checks both forms of C99 against the reference
interpreter, exercises arithmetic on edge values and replays the Frama-C
slices. The C paths need `irbridge-read` on `PATH` and MLIR tools on `PATH` or the `di-mlir` Docker image.
The slice test pulls `framac/frama-c:29.0` and skips without Docker.
