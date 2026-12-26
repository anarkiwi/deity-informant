# Arithmetic idioms

The 6502 has no word operations, so a program spells one byte by byte and passes the carry
between the bytes. `deity_informant/cgen/arithmetic.py` reads such byte operations as the one
word operation they are, after LLVM's passes and before liveness (`Module.prune`). Output is
unchanged wherever the proof below does not hold, and `info["idioms"]` counts what was read:

| key | idiom | printed as |
| --- | --- | --- |
| `add` | `ADC` chain; `BCC skip; INC hi`; `INC lo; BNE skip; INC hi`; a final carry test | `(hi:lo) + (h:l)`, `sum < operand` |
| `sub` | `SBC` chain; `BCS skip; DEC hi`; `CMP lo; SBC hi` compare | `(hi:lo) - (h:l)`, `(hi:lo) < (h:l)` |
| `shl` | `ASL lo; ROL hi`, repeated or not; a byte shifted into two | `(hi:lo) << n`, `b << n` |
| `shr` | `LSR hi; ROR lo`, repeated or not, of bytes or of a word already read | `(hi:lo) >> n` |
| `store` | a store another overwrites before anything reads it (`INC x; INC x`), dropped by LLVM | the last store |

A word counts once however many of its bytes and tests read it. `compact` output keeps the
bytes of everything but a chained addition whose low sum has no other use.

## Words through LLVM

LLVM sees the lift's bytes before the words are read, so it simplifies no arithmetic of theirs.
Once they are, the functions go through its scalar passes again (`printer.Module.simplify`,
`llvmopt.combined`), and stores overwritten before anything reads them go (`OVERWRITTEN`):
GVN is not run again, since it reads a named constant as the value found equal to it.
For that trip each word joined of two bytes of memory is the 16-bit result of a call, and each
byte of a word that is stored or written to a device is a call's of the word
(`arithmetic.hide`); LLVM knows only that the calls touch no memory, so it neither takes a word apart into
bytes nor moves its halves. Afterwards they are the operations on the bytes again
(`arithmetic.show`). `compact` output takes no such trip.

## How a carry is recognised

Processor flags do not survive the lift: each is forwarded to its uses as an SSA truth value,
and LLVM rewrites those freely (`a + b < a`, `b > (a ^ 0xFF)`, `v > 0xFD`, conjunctions,
sign-extended negations). The pass therefore does not match their spelling. Every carry or
borrow is bit 8 of an integer sum `S` of bytes, and the pass finds the sum (`Sum`):

1. **Cut.** The value's expression is read down to at most two bytes and one truth value
   (`_reads`): through logic, compares, masks with constants, and the sums of bytes, a
   complement among them (`~x` is `-1 - x`).
2. **Table.** `Func.evaluate` computes the value for every assignment of the cut,
   256 x 256 x 2 points, as one numpy expression (`_table`).
3. **Threshold.** Each term has the sign the table grows with, and the constant puts the
   least sum the table holds for at 256 (`_threshold`). The reading is exact: every point
   must agree, and `S` stays in 0 to 511.

A subtracted carry is one less plus its inverse, and several carries of one byte added
together are one sum's where their total is (`_under`, `_carries`), as where a word is
stepped twice. No kind of operation is told apart: subtraction, comparison and negation are
sums with other signs.

A byte `H + (S >> 8)`, `H` any sum of bytes, is the high byte of the word `256 * H + S`, and
the values computed as `S` modulo 256 (`_Forms.lows`) are its low byte. A test that is bit 8
of `H + (S >> 8)` compares the word (`_Words.compare`).

## Which bytes make a word

The sum is algebra, and algebra pairs any two bytes. A word is read only where the program
shows the bytes belong together (`_pairs`):

- each high byte has a low byte of its sign;
- a lone high byte (`INC hi`, `ADC #0`) is read beside its low byte, at the same index from a
  different base, unless the low byte's result is computed;
- with no computed result (a compare), the low sum takes no carry in;
- two low bytes leave no constant but a carry in;
- a byte taking its own carry (`x + (x >> 8)`) is a byte (`_Forms.around`).

Of several pairings the one whose bytes lie closest is taken (adjacent addresses or the
halves of an earlier word, then one index from two bases, both stored back or neither), then
the one in operand order, since programs add both halves in one order.

A branch on a byte's sign that steps the high byte before the byte is added is the byte sign
extended (`_signed`).

## Placement

The word is computed where its low byte was, so both bytes read one value
(`uint16_t v = ...; lo = v; hi = v >> 8;`). The high operands move up to it when they are
nonvolatile reads that no store on a path between may write (`_hoist`), across blocks too.
Otherwise an addition's low byte is computed as a nine-bit sum and the high byte adds its bit
8, and any other word is computed at the high byte while the low byte keeps its own
operation. Only uses the new
operation dominates read it.

A carry branch that steps the high byte (`_unbranch`) is first made unconditional: the block
holding the `± 1` runs always and adds the carry instead, and a value the join takes
differently from the two sides becomes a select. It then links as any chain. The stepped
byte is a value the block only passes on (a register), or the byte its one store writes
back where the stored-to byte provably still holds it: every path to the branch last read
it from the byte or stored it there, with nothing between that could write it, around a loop
by induction (`_holds`). Two bytes a loop passes on, each changed on the way back, belong
together as two read at one index do (`_looped`).

A carry with no word to join (a sum indexing a table, a carry added to an unrelated byte)
is read as bit 8 of its nine-bit sum, `(a + b) >> 8`, where the sum is computed anyway.

## Shifts

A byte that joins bits by shifts, masks and casts is read down to what it joins
(`_bits`): two bytes, or one word. It is tabled over them (`_Words.shift`), and where the
table is that of the high byte of the word shifted left by `n`, or of the low byte of the
word shifted right by `n`, it is that byte of the shift. Two bytes are taken as a word only
where the other half of the shift (`lo << n`, `hi >> n`) is computed too, they are read
beside each other, or they are the halves of an earlier word. The rotate's carry never
appears, since LLVM has already folded it into the join.

A word packed from two bytes that hold the bits of one byte `b`, `b >> (8 - n)` over
`b << n`, is `b << n` (`_Words.spread`).
