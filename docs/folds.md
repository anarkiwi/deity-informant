# Folds

The native lift can merge copies of a routine into one instance function.
Fold records explain which sets it considered, which rule decided each outcome
and which run facts distinguish the copies.

## Info on disk

Pass the JSON path in the output options.

```python
from deity_informant import cgen

output = cgen.Output(info_path="program.info.json")
c, header, info = cgen.translate(image, entries, volatile, output=output)
classes = info["provenance"]["classes"]
```

`cgen.info_json(info)` returns the same schema 1 data in memory.
It serializes tuples and arrays as lists, sets as sorted lists and mapping
keys as strings. A tuple key joins its elements with commas.

## Fold records

`info["provenance"]["classes"]` has one record for each set of at least three copies that the
fold considered:

```
{"class": [5453, 5600, 5747],          # the copies' entries, ascending
 "folded": false,
 "rule": "folded|walk|faults|branches|indexed|unrolled|one-field|heights|saving|overlap|pairs|class",
 "function": "f_154d" | null,          # the instance function, when folded
 "pair": {"copies": [5453, 5747], "rule": "branches"},   # with "pairs" only
 "copies": [{"entry": 5453,
             "only": {"executed": [5490], "edges": [[5488, 5490]],
                      "sides": [{"side": [5488, 5490], "outcome": "closed"}]},
             "facts": [{"kind": "executed|edge|side", "element": {...},
                        "origin": "song|synthetic|none",
                        "side": [5488, 5490] | null, "source": "0" | null,
                        "call": 0 | null, "round": null}]}],
 "why": "pairs ($1004,$101E branches): copy $1004 side $1007->$100C closed, by synthetic (state 0, call 0)"}
```

`rule` is the first check the set failed, in the fold's order:

- `walk`: the lockstep walk from the entries fails.
- `faults`: the walk fails once it leaves out the starts that are entered from outside.
- `branches`: the copies are neither one straight run nor whole regions.
- `indexed`: the operands are not affine in the copy's index.
- `unrolled`: the copies have a per-copy constant but are not an unrolled body.
- `one-field`: a cell lies in different fields across the copies.
- `heights`: the copies' stack heights differ.
- `saving`: merging the copies saves no instructions.
- `overlap`: a class that saved more took some of the copies' instructions.

Three more rules describe the set rather than a failed check:

- `pairs`: all the copies together form a class, but the search grows a class from pairs and
  never reached this set. `pair` names one pair and the check that pair failed.
- `class`: the set formed a class in some pass but no instance function came of it.
- `folded`: the set is an instance function, `function`.

The fold runs once on each graph the run facts cut. The record keeps the reason that says the
most: a class first, then a failed check, then `pairs`, `faults` and `walk`.

`only` lists what one copy has that a sibling lacks:

- the starts it runs;
- the edges it takes;
- the synthetic sides whose outcome differs (`deity_informant_evidence.synth.Synthesized.sides`).

A start is matched to its siblings' through the walk's merged instruction, or else through its
offset from the copy's entry.

`facts` gives the origin of each element in `only`:

- `song` when the song set's facts give it;
- `synthetic` when only the joined facts give it, or for a side's outcome, together with the
  first synthetic run that took that side (its source state and call class);
- `none` otherwise.

`why`, present when the set did not fold, puts the rule and the first such element on one line.

## Source locations

Use `info["source_maps"]` to look up the MLIR locations that contributed to a
line of generated C. Select the code file by name for split output or by
`None` for a single source file. The nested keys are line numbers starting at
one. JSON converts both levels of keys to strings. A line can have multiple
locations when an expression incorporates several operations.
`info["trap_info"]` describes trap sites, and `info["emission"]` records
instruction and check costs. See [C generation](cgen.md).

## Tool

```
python tools/folds.py INFO.json [--json]           # one line per set of copies; exit 0
python tools/folds.py A.json B.json [--json]       # the sets whose fold state differs; exit 1 if any
```

The two-lift form gives each changed set as
`{"class", "from", "to", "rule": {"a", "b"}, "why": {"a", "b"}, "copies"}`. `from` and `to` are each one of
`folded`, `apart` or `absent`, and `copies` comes from B, or from A where B lacks the set.
Unreadable input, or more than two files, exits 2.
