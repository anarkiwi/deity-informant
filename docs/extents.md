# Table extents

`deity_informant.extents` decides, from certified run facts ([certified](certified.md)), the
table each indexed access reads or writes and where that table ends, with a proof of each end.
`cgen.translate(..., proof=facts)` lifts with it ([cgen](cgen.md#table-extents)).

## Sites and tables

A site is an indexed absolute access (`abs,X`, `abs,Y`, `zp,X`, `zp,Y`) whose instruction the
facts give one base (`Facts.bases`), outside the volatile ranges and the stack page. Its index
values are the facts'. Sites whose bases lie less than one stride apart, the stride the gcd of
the gaps between their index values, are one table of records (its fields the bases' offsets);
a table starts at its lowest accessed byte, or at its base where every byte below that is data
only tables starting lower reach.

`layout(facts, images, entries, volatile, names)` gives the `Layout`; `names` (a device model's
register at an address) types device stores.

## Dataflow

`Program` decodes each executed instruction in each form its fetches held (jennings
`dataflow.flow`), with its accesses at the locations the facts give, and finds reaching
definitions over the executed edges as bitsets, an exit reaching each entry through memory
only. A branch on a register's zero takes the edge where it is zero with that register a
literal zero.

Values are typed by the sinks they reach (`Flow`, `classes`): a device register (its name, of
kind `lo`, `hi` or control by the name's `_LO`/`_HI` half), the low or high byte of an address
(a pointer, a patched operand, a jump), an index, an opcode, a branch offset. A copy carries its
source's type; an operation deriving a new value (`AND`, a shift, ...) does not. Each table field
is the value its sites load or store.

## Ends

Each table's end is the earliest of these, its proof the kind that gives it:

- `parallel`: sites sharing the definitions of their index register form an index family.
  Within a family, bases a stride or less apart, or whose index values are disjoint, are one
  array (fields, next-entry views, offset views); the arrays of every family sharing a base
  are one. An array starts at its first accessed byte. The others are separate arrays over one
  index domain, its length the shortest gap between them: each ends at the next array's
  start, or one domain past its own where no access reaches further, and the last one domain
  past its start, unless a next array of another family ends it;
- `type`: the first byte past the table's start whose value another access takes as one kind
  where the table's field is one other kind;
- `code`: the first byte past its start an executed instruction holds, or a constant operand;
- `store`: the first byte past its start another table's indexed store writes where the
  table's field is never stored;
- `guard`: for a table no other proof ends, every site's index limited by the code
  (`guards`: the [index ranges](#index-ranges) over the executed edges), where the guarded end
  meets the sites' reach. A guarded site of a table another proof ends elsewhere is a
  diagnostic (`disagreements`), not a choice between them.

A `type`, `code` or `store` end is cut back to the last table start or code end at or before
it, else to the record holding it. Tables starting inside another's extent are one object with
it, its end the earliest. Then `loop`: an object whose first record a loop-bounded site starts
(its index a loop induction stepped by constants from immediates around a cycle, its exit
tested on it) ends past that site's last record where another site of its base indexes
further. An object no proof ends ends past the last byte its sites reach (`none`).

A loop-bounded site sweeping every byte of its range across another table's start is a block
operation over the tables it covers, not an overrun: it belongs to no table.

## Index ranges

`deity_informant.ranges` finds, from the code alone, the bytes each indexed instruction's index
may hold (`index_ranges`, a `Range`: the values, their stride and why). It is a forward value-set
analysis of `A`, `X` and `Y` over every path from the entries, each instruction in each form
its opcode cell may hold:

- an immediate gives its byte; transfers copy; `INX`/`DEX` and the like step; `AND`, `ORA` and
  `EOR` with an immediate, the shifts and rotates (through the carry) and `ADC`/`SBC` with an
  immediate (the carry `CLC`/`SEC` or a branch leaves, else either; any byte in decimal mode)
  map each value;
- the edges of a branch keep the values taking them: a compare with an immediate (`CPX #n`,
  `CPY #n`, `CMP #n`) for `BCC`/`BCS`/`BEQ`/`BNE`/`BMI`/`BPL`, or the register whose value set
  `N` and `Z` (`DEX` + `BPL`, `LDY` + `BEQ`, ...). An edge no value takes is not taken: an
  instruction only such edges reach has no range and runs never;
- a byte at a constant address the code stored on every path since the entry gives what it
  stored there, an immediate a store patches included; a byte of an instruction no store writes
  gives its value. Any other load gives every byte: song data and what init leaves are no
  bound. An indexed store forgets the bytes its index reaches, an indirect one every byte;
  the volatile ranges and the stack page are never known;
- `PHA`/`PLA` within a routine carry the value; a pull past what the routine pushed is any byte;
- a `JSR` is a call: the callee starts from every call's state, and a call returns the
  callee's values (joined over its returns) of the registers its lifted function's `maydef`
  says it may write, the caller's of the others. A computed transfer goes where the lift
  resolves it; an instruction no modelled edge reaches starts knowing nothing.

`ranges.of_lift` reads a lift (its instruction starts, constant bytes, opcode cells, resolved
transfers and functions), `ranges.of_facts` the certified runs' executed instructions and edges
(the `guard` proof). With a layout the lift computes the code's ranges
(`cgen.Program.ranges`) and gives them to it (`Layout.code_ranges`): each site's in
`json()["ranges"]` (`lo`, `hi`, `count`, `stride`, `why`), and each site a run indexes outside
its range in `json()["contradicted"]`, a lift error; `counts()` has `ranged` (the sites the code
bounds) and `contradicted`. The ranges decide where the `.c` clamps
([cgen](cgen.md#table-extents)), so the run facts only check them.

## Record types

An index family's arrays of one byte stride are the fields of a record type stored as a struct
of arrays, the index choosing the record; consecutive arrays are fields of one type only where
no other object starts between them, and families sharing an array are one type
(`Layout.types`). Each field runs from its array's start to the next field's (the last to its
object's end); the type's records are its families' shortest domain, at most its longest
field; `unequal` lists the fields of another length. A field whose accesses take values only
as low halves and another taking those values' high halves are one word (`words`, from the
device register tags, `stem`, and for address halves the instruction taking both, so only one
pointer's or operand's bytes), fields taken as one half only paired first, then the nearest.
Families of a wider stride index arrays of records already and make no type.
`info["extents"]["types"]` lists each type's fields (first, last, tags), records and words.

## Overruns

An access of a site past its object's end overruns it. A read takes the last valid entry, the
same field of the object's last record holding it (`Layout.last`); a store does nothing. `Layout.extent(pc,
store)` gives a site's object start, end, stride and last valid entry; `Layout.overruns()` every
overrunning site; `Layout.counts()` the objects per proof kind, the overruns and block
operations.

A store past its object may be made or not, so no load takes the value it stores: the lift is
given every overrunning store (`wholeprog.lift`'s `guarded`), and a later load of its address,
by another site or the same index, reads memory.

## In the lift

With run facts, a site printed in its object reads and writes it by name: `table<n>` where no
store may write it, else `array<n>`, from the object's start, its `_LEN` the proven extent in
every state's header ([cgen](cgen.md#table-extents)). An overrunning read indexes the last valid
entry past the end, `table0[upto(i, K)]` (`upto` returns `i` up to `K`, else `K`); an
overrunning store is made only inside, `if (i < N) array0[i] = v;`. Each overrunning site is
an `info["overruns"]` site marked `extent`, its object the run `ok` and, for a read, `last` the
address it reads past it, so a reference applying the sites reads what the C reads. An object is packed in a
state's header only where that state's runs read it. `info["extents"]` holds the objects with their proofs, the
overruns, the overrunning sites no extent object prints (`unenforced`: these keep the
original's reads, the target zero) and those the `.c` makes no access for (`unprinted`), and
`counts`.

## Against the original

Under the trap rule the reference is the unmodified original (`harness.rules` is None), and the
extent sites are the accepted ones (`harness.accepted`): a read past a proven end takes the
last valid entry, a store past it is none. `harness.attribute` replays the translation against
the original, each difference traced to them:

- the translation makes exactly what the original makes with every accepted site's rule;
  a call where it does not is a failure, a difference no accepted site makes;
- `hits`: per accepted site the first call in which the original accesses past its object
  (the sites it never overruns are absent);
- `differ`: the calls and the volatile addresses whose accesses differ from the original's;
- `by_site`: per difference the sites whose rule alone, applied to the original, makes it;
  `joint` those only the rules together make, with the sites the original hit by then.

`translate_and_replay` does so under the trap rule wherever accepted sites exist
(`Replayed.attributed`).

## Declared tables

`declared(facts, images, entries, volatile, names, tables)` gives a `Layout` (`Declared`) over
tables given from outside instead of detected, so a lift can be compared detected, declared
and with none (`cgen.translate`'s `tables`, [cgen](cgen.md#table-extents)). `tables` is a
`Declaration` or its JSON form; `declaration(layout)` gives a layout's own.

```json
{
  "tables": [
    {"start": 4132, "end": 4153, "stride": 7, "name": "voice",
     "fields": [{"offset": 0, "name": "freq_lo"}, {"offset": 1, "name": "freq_hi"}],
     "views": [{"start": 4139, "end": 4153, "name": "rest"}]}
  ],
  "blocks": [{"start": 3174, "end": 3216}],
  "overruns": [{"pc": 4480, "store": false, "table": 4132}]
}
```

| Field | Meaning |
| --- | --- |
| `start`, `end` | the table's bytes, `end` exclusive |
| `stride` | its record size (default 1; a view's default its table's) |
| `name`, `fields` | names, carried into `info["extents"]` |
| `views` | spans inside the table, each its own extent: a site based in one indexes it |
| `blocks` | ranges a site sweeping across a table's end inside is a block operation over |
| `overruns` | sites (`pc`, `store`) declared to pass the end of the table or view starting at `table` |

The sites are the facts' (*Sites and tables*). A site of a declared overrun whose accesses
start in its declared table and pass its end indexes it; any other site indexes the table
holding its lowest access, else its base, in the narrowest view of it holding its base where
the table does, else its lowest access. Each such table or view is one object, its proof
`declared`. A site's accesses past its object's end overrun it, by the rule of *Overruns*: a
read takes the same field of the object's last record holding it, a store does nothing.

`Layout.json()["diagnostics"]` (counted in `counts()["diagnostics"]`) reports, never drops:

- `unplaced`: a site neither whose base nor whose lowest access lies in a declared table (it
  indexes no object);
- `contradicted`: a declared overrun of no indexed site, of a block operation, of no table, of
  a site with no access past its table, or of a site overrunning another table;
- `undeclared`: where overruns are declared, an overrunning site that is not.
