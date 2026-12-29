# Decompilation evidence

Install the development dependencies for Stoneburner checkpoint encoding.

`deity_informant.cgen.planner.capture` collects a decision checkpoint per
translation in the current context. It also enables the storage inventory.
A checkpoint is an offline record of the evidence and representation choices.
It contains no executable snapshot of the compiler.

```python
import json
from pathlib import Path
from deity_informant.cgen import planner
from deity_informant.smc.exercise import exercise
from deity_informant.smc.playroutine import cases

case = next(c for c in cases() if c.name == "pointer")
with planner.capture() as checkpoints:
    exercise(case)
Path("build/plan.json").write_text(json.dumps(checkpoints[0]))
```

For a real program wrap the existing checked translation in the same context.
Use `capture(explain_addresses=[...])` to retain full darc-cyty object
boundaries and deciding fact keys for particular bytes. Keep private captures
local. Query saved evidence without another optimizer run.

```sh
python -m deity_informant.cgen.planner build/plan.json --address 0x20
python -m deity_informant.cgen.planner build/plan.json --pc 0x1000
python -m deity_informant.cgen.planner build/plan.json --name array0
```

The filters intersect. Each result contains an original instruction and bus
slot, target evidence, supporting byte classifications and the operations that
share its origin. The name filter covers marked emitted accesses and promoted
lvalues. Unmarked expressions remain unresolved. Machine records use canonical
names before optional presentation renames. No slot evidence is inferred from
an emitted name.

## Contract

- `facts` separates certified, synthetic and admitted targets. It preserves
  source IDs, bank context when available, original copy identity and the
  difference between pointer and data slots. A length-limited certificate
  covers only its declared calls. An uncertified translation has no certified
  site obligations.
- `stages` records access origins after direct MLIR optimization, after LLVM,
  after storage partitioning, at the structured C plan and at marked C uses.
  Indices are local to the checkpoint. The origin join uses original PC and
  direction. Multiple bus slots can share the same origin. Links are candidate
  correspondences and cannot on their own prove which slot a folded operation
  implements. A missing marker does not prove dead code.
- `decisions` records one disposition per source access. `storage` keeps the
  per-state logical objects and physical owners. `updates` retains SSA-derived
  state roles, while `io`, `operands`, `scratch` and `variables` preserve
  the corresponding translation evidence.
- `planner.verify(checkpoint)` recomputes links, checks site and object
  uniqueness, writable ownership and the saved digest. The separate output
  digest binds the C and headers. Run the replay harness for semantic checks.

Missing origins, ambiguous links and missing emission markers are diagnostic
results. Do not use them to justify storage promotion or access deletion.
