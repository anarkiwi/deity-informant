# Table extents

`deity_informant.extents` decides, from certified run facts ([certified](certified.md)), the
table each indexed access reads or writes and where that table ends, with a proof of each end.
`cgen.translate(..., proof=facts)` lifts with it ([cgen](cgen.md#table-extents)).

## Sites and tables

A site is an indexed absolute access (`abs,X`, `abs,Y`, `zp,X`, `zp,Y`) whose instruction the
facts give one base (`Facts.bases`), outside the volatile ranges and the stack page. Its run
index values are the facts'. Sites whose bases lie less than one stride apart, the stride the
gcd of the gaps between their index values, are one table of records (its fields the bases'
offsets).

A table starts at the least byte its sites' code index ranges ([below](#index-ranges)) reach
from their bases: its base (`begin` `base`), or above it where every site's range starts above
zero (`range`: `tab-1,Y` over one and up starts at `tab`), past executed bytes below its first
access (`executed`). A table whose start lies in the bytes a lower table claims, where its own
sites' value flow reads none of them, starts past them (`claimed`): a lower table claims the
bytes its sites' value flow reaches inside its index families' domains, and each domain. Its
families' other arrays above it move as many entries where their value flow allows.

`layout(facts, images, entries, volatile, names)` gives the `Layout`; `names` (a device model's
register at an address) types device stores.

## Dataflow

`Program` decodes each executed instruction in each form its fetches held
(`flow.semantics.instance`), with its accesses at the locations the facts give, and finds
reaching definitions over the executed edges as bitsets ([flow](https://github.com/anarkiwi/cloudchaymber/blob/v0.2.0/docs/flow.md#solving)), an exit
reaching each entry through memory only. A branch on a register's zero takes the edge where it is zero with that register a
literal zero.

Values are typed by the sinks they reach (`Flow`, `classes`): a device register (its name, of
kind `lo`, `hi` or control by the name's `_LO`/`_HI` half), the low or high byte of an address
(a pointer, a patched operand, a jump), an index, an opcode, a branch offset. A copy carries its
source's type; an operation deriving a new value (`AND`, a shift, ...) does not. Each table field
is the value its sites load or store.

## Ends

The code's evidence bounds each table: its anchors, its sites' code index ranges and, for an
index the song loads, the values it loads. What one run reached never bounds a table.

- **Anchors.** Every table start is an anchor, and so is every `(zp),Y` or `(zp,X)` pointer's
  base the facts give. A byte the code names only as an absolute operand is none: it may lie
  inside a table.
- **Objects.** A table holds each table starting at its start, and each starting inside the
  bytes its sites' value flow reaches before a cut (`joined`), but a table the code starts
  above its base, or an array of an index family whose starts no other table lies between
  that the flow does not read through into a further table, unless an array holding the table
  holds it too. Arrays of one family at different starts
  are never one object. A table it does not hold ends the bytes it reaches, so an object's
  tables are consecutive and every record field lies in one object.
- **Own end.** An object ends at the earliest of: the next object's start or a pointer's base
  (`anchor`); a volatile byte, the stack page or the end of memory; an executed byte
  (`executed`) or, where its sites store none, a byte another table's indexed store writes
  (`written`), each at one of its fields or past its last record's last field, cut back to its
  last record's fields; and the end of its sites' code index ranges, whole records (`range`).
  Where the code range ends it or bounds some site's index on neither side, the value flow of
  its sites' indexes ends it where that comes first (`flow`).
- **Index families.** Sites sharing the definitions of their index register form an index
  family. Within a family, bases a stride or less apart, or whose index values are disjoint,
  are one array (fields, next-entry views, offset views). The arrays of a family of one-byte
  stride share one index domain: as many entries as the shortest of the members' own extents
  and the gap between consecutive arrays' bases no other table starts between. A table ends
  one domain past its start where that comes before its own end (`parallel`).

An object's end is its tables' latest. A site whose code range ends past its table's end, as
far as the code lets it read, is a diagnostic (`disagreements`), not a choice between them.

**Value flow.** `ranges.of_facts(P)` gives a load from memory the values the bytes it
reads hold over every song's certified orbit: a byte play may write the values the facts' cells
give it, any other byte its value in the start state's image, the volatile ranges and the stack
page every byte; each start state's own, then joined. An index loaded from a table and the
arithmetic on it thus take the table's values. A register an indexed load fills remembers its
index register and the load: a branch on its value (`N`/`Z` after the load or a transfer, a
compare with an immediate) keeps the index register to the indexes whose entries take that edge
(an index the runs never read the table at keeps every value), through a call that leaves the
index register too, and a register one of several such loads by one index register fills keeps
it to the indexes whose entries of any take the edge. A store of a register keeps the register
to the bytes the facts' cells give the bytes it writes: the byte it stores is one of them. Sites at the same position of copies of one
straight-line block (`copies`: the same opcodes, `COPY` or more, the same kind of access)
share their value flow. These bounds are song data: they set extents and `.h` constants, never
the `.c`, whose clamps come from the code ranges alone.

A loop-bounded site sweeping every byte of its range across another table's start is a block
operation over the tables it covers, not an overrun: it belongs to no table.

## Index ranges

`cloudchaymber.ranges` finds, from the code alone, the bytes each indexed instruction's index
may hold (`index_ranges`, a `Range`: the values, their stride and why). It is a forward value-set
analysis of `A`, `X`, `Y`, the flags and the decimal mode over every path from the entries,
each instruction in each form its opcode cell may hold:

- every opcode maps its inputs' value sets by its P-Code's value tables
  ([flow](https://github.com/anarkiwi/cloudchaymber/blob/v0.2.0/docs/flow.md#values)): an immediate gives its byte, transfers copy, steps, logic, shifts
  and rotates through the carry, `ADC`/`SBC` in either mode and the undocumented opcodes of
  modelled value are exact over the values they take; a value from a byte the code does not
  model is any byte;
- the edges of a branch keep the values taking them: the preimages of the flag it tests give
  each register the flag's setter relates to it (`CPX #n` + `BCC`, `DEX` + `BPL`, `LDY` +
  `BEQ`, `TXA` + `SBX #n` + `BMI`, ...), and a call's return keeps the relations its callee
  leaves. An edge no value takes is not taken: an instruction only such edges reach has no
  range and runs never;
- a byte at a constant address the code stored on every path since the entry gives what it
  stored there, an immediate a store patches included, a read-modify-write's result too; a
  byte of an instruction no store writes gives its value. Any other load gives every byte:
  song data and what init leaves are no bound. An indexed store forgets the bytes its index
  reaches, an indirect one every byte; the volatile ranges and the stack page are never known;
- `PHA`/`PLA` within a routine carry the value; a pull past what the routine pushed is any byte;
- values derived from one stay related ([flow](https://github.com/anarkiwi/cloudchaymber/blob/v0.2.0/docs/flow.md#lattices), `Links`): a register an
  instruction reads with more than one value is a root, and each register, pushed item and
  stored byte derived from it per root value its image (a table load by an index related to a
  root takes its entries'); narrowing one, on a branch edge, a store or a call's return,
  narrows the others. A jump or branch whose operand a store patched takes an edge only with
  the operand bytes the code stored there holding the target's (a branch to other than its next
  instruction is taken), so the values that selected the target are kept on its edge;
- a `JSR` is a call: the callee starts from every call's state, and a call returns the
  callee's values (joined over its returns) of the registers its lifted function's `maydef`
  says it may write, the caller's of the others. A computed transfer goes where the lift
  resolves it; an instruction no modelled edge reaches starts knowing nothing.

`ranges.of_lift` reads a lift (its instruction starts, constant bytes, opcode cells, resolved
transfers and functions): its ranges are the only code ranges. `ranges.of_facts` reads the
certified runs' executed instructions and edges with the value flow of [Ends](#ends). The lift
computes the code's ranges first (`cgen.Program.ranges`) and builds the layout from them
(`layout(..., code)`, `Layout.code_ranges`): each site's in `json()["ranges"]` (`lo`, `hi`,
`count`, `stride`, `why`), and each site a run indexes outside its range in
`json()["contradicted"]` (`flow.memory.check`), a lift error; `counts()` has `ranged` (the
sites the code bounds) and `contradicted`. The ranges decide where the `.c` clamps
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

An access of a site past its object's end overruns it. A store past it does nothing. A read
past it reads what the original reads there: the object's *overrun entries*, from its end to
the furthest byte its read sites' proven indexes reach (`Layout.reach`: the base plus the
greatest index of the code's range or, where less, the value flow's over its copies; the
latter is song data). Each overrun entry has a kind by the run facts (`Layout.kind`,
`ENTRIES`):

| Kind | Byte |
| --- | --- |
| `data` | song data: no run executes or writes it (another table's bytes) |
| `code` | unchanging code: executed, never written |
| `variable` | written by play |
| `smc` | self-modified code: executed and written |
| `volatile` | I/O or the stack page: a diagnostic, likely a wrong fact |

`Layout.entries(o)` gives an object's overrun entries as runs `[lo, hi, kind]`; data and code
are the table's initial bytes, a variable or self-modified byte the lift mirrors
([In the lift](#in-the-lift)). `Layout.extent(pc, store)` gives a site's object start, end,
stride and reach; `Layout.overruns()` every overrunning site (its `past` the addresses the
runs access past the end, its `reach`); `Layout.counts()` the objects per proof kind
(`anchor`, `parallel`, `range`, `flow`, `executed`, `written`, `volatile`, `none`) and start
kind (`begin_<kind>`), the joined tables, the overruns and block operations, the overrun
entries per kind (`entries_<kind>`) and the objects some of whose entries are volatile
(`volatile_entries`). `json()` gives each object's `proof`, `begin`, `joined` and `entries`,
each table's `start` and `end`, and the `volatile_entries`.

A store past its object may be made or not, so no load takes the value it stores: the lift is
given every overrunning store (`wholeprog.lift`'s `guarded`), and a later load of its address,
by another site or the same index, reads memory.

## In the lift

With run facts, a site printed in its object reads and writes it by name: `table<n>` where no
store may write it, else `array<n>`, from the object's start, its `_LEN` the proven extent with
its overrun entries in every state's header ([cgen](cgen.md#table-extents)). A read is a plain
index, `table0[i]`: the view holds the overrun entries in memory order, and wherever play
stores a byte of them the `.c` holds apart (a promoted variable or self-modified operand) a
redundant assign writes the view's entry too, so reads stay plain and the changing state of
overrun memory is explicit. An overrunning store is made only inside,
`if (i < N) array0[i] = v;`, and is an `info["overruns"]` site marked `extent`, its object the
run `ok`, so a reference applying the sites does what the C does; a read is none, as it reads
what the original reads. An object is packed in a state's header only where that state's runs
read it. `info["extents"]` holds the objects with their proofs, the
overruns, the overrunning sites no extent object prints (`unenforced`: these keep the
original's reads, the target zero) and those the `.c` makes no access for (`unprinted`), and
`counts`.

## Against the original

Under the trap rule the reference is the unmodified original (`harness.rules` is None), and the
extent sites are the accepted ones (`harness.accepted`): a store past a proven end is none (a
read past it reads the overrun entries). `harness.attribute` replays the translation against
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
read reads the object's overrun entries, a store does nothing.

`Layout.json()["diagnostics"]` (counted in `counts()["diagnostics"]`) reports, never drops:

- `unplaced`: a site neither whose base nor whose lowest access lies in a declared table (it
  indexes no object);
- `contradicted`: a declared overrun of no indexed site, of a block operation, of no table, of
  a site with no access past its table, or of a site overrunning another table;
- `undeclared`: where overruns are declared, an overrunning site that is not.
