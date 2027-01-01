# Z-machine programs

Install `deity-informant[zcode]` and the [backend prerequisites](https://github.com/anarkiwi/deity-informant-zcode).
Generate a bundle with `deity-informant-zcode story.z3 recovered --z /path/to/z.so`.
Reading the saved bundle requires only core Deity Informant and the LLVM 22
`irbridge-read` executable on PATH.

```python
from pathlib import Path
from deity_informant.zcode import load

program = load("recovered", image=Path("story.z3").read_bytes())
for name, function in program.functions.items():
    print(name, program.metadata["functions"][name]["address"], len(function.regions[0]))
```

The reader checks the story digest when supplied, the function and runtime
inventories, the entry when present and the poison count. These checks cannot
authenticate the MLIR or prove the semantics of runtime calls. Keep the two
files from a trusted export together. Omit image for p-code exports without a digest.
