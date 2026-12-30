# Inspecting the compiler boundary

Capture the initialized MLIR that DI hands off for compilation. Each translation
adds one list of modules to the active capture. Each module contains a state
label, MLIR text and the SHA-256 digest of the UTF-8 text. Treat the capture as
program data because it includes initialized memory.

Using the inputs from [the translation example](cgen.md), save one translation
and recompile its first state independently.

```python
import json
from pathlib import Path
from deity_informant.cgen import planner, portable_origins
from deity_informant_emitc import emit

with planner.capture() as records:
    code, header, info = cgen.translate(*args, translation=inputs)
modules = records[0]
Path("modules.json").write_text(json.dumps(modules))
module = modules[0]["module"]
unit = emit(module)
origins = portable_origins.Origins(module).report()
print(planner.view_coverage(modules))
```

Run the same check on a saved capture with
`python -m deity_informant.cgen.planner modules.json`. It verifies each digest,
recompiles the module and reports the number of word joins and indexed accesses
considered, identities missing from generated C locations and word identities
whose byte composition is unknown. Counts cover operations represented in the
module. To detect losses before capture, compare against an independent list
of expected operations. Check execution separately against the interpreter.

The origins report keys each operation by its integer location identity.
Word rows describe the low and high producers, composition and paired source
evidence. Table rows identify the physical memory object and whether the
operation writes. Locations such as `"words:17"` are opaque to the compiler.

The independent result's `source_map` uses one-based C line numbers. For DI's
common code use `info["source_maps"][None]`, or index by filename for split
code. Splitting changes declarations and line numbers. Match by location
identity within the translation.
