# Arithmetic idioms

The 6502 has no word operations, so a program spells one byte by byte and passes the carry
between the bytes. `deity_informant/cgen/arithmetic.py` reads such byte operations as the one
word operation they are, after LLVM's memory passes and before its scalar ones (`Module.prune`). Output is
unchanged wherever the proof below does not hold, and `info["idioms"]` counts what was read:

| key | idiom | printed as |
| --- | --- | --- |
| `add` | `ADC` chain; `BCC skip; INC hi`; `INC lo; BNE skip; INC hi`; a final carry test | `(hi:lo) + (h:l)`, `sum < operand` |
| `sub` | `SBC` chain; `BCS skip; DEC hi`; `CMP lo; SBC hi` compare | `(hi:lo) - (h:l)`, `(hi:lo) < (h:l)` |
| `shl` | `ASL lo; ROL hi`, repeated or not; a byte shifted into two | `(hi:lo) << n`, `b << n` |
| `shr` | `LSR hi; ROR lo`, repeated or not, of bytes or of a word already read | `(hi:lo) >> n` |
| `store` | a store another overwrites before anything reads it (`INC x; INC x`), dropped by LLVM | the last store |

A word counts once however many of its bytes and tests read it. `compact` output keeps the
bytes of everything but a chained addition, whose own carry is then a comparison of words.

For a low digit of width `n` below eight, the comparison with `2^n` is a carry
when both addends are in `[0, 2^n)`. Their sum then fits in a byte and crosses the
boundary at most once. If the low result is masked to those bits, the lift can
add the two packed values, keep the masked result and shift the sum right by
`n` for the high byte. SID cutoff uses `n = 3`. Other users of the unmasked
sum still see the full byte. The operation counts as one `add`.

## Words through LLVM

LLVM's memory passes run on the lift's bytes: they forward what is stored and what a branch
decides, and leave a carry as the lift spells it. Once the words are read, its scalar passes
run on them (`printer.Module.simplify`, `llvmopt.combined`), and stores overwritten before
anything reads them go (`OVERWRITTEN`): GVN is not run again, since it reads a named constant as
the value found equal to it. A word joined of the two halves of one is that word (`hide`).
For that trip each word joined of two bytes of memory is the 16-bit result of a call, and each
byte of a word that is stored or written to a device is a call's of the word
(`arithmetic.hide`); LLVM knows only that the calls touch no memory, so it neither takes a word apart into
bytes nor moves its halves. Afterwards they are the operations on the bytes again
(`arithmetic.show`).

## How a carry is recognised

Every carry or borrow is bit 8 of an integer sum `S` of bytes, from 0 to 511 (`carries.Sum`),
and `carries.py` finds the sum a truth value is the carry of. The lift spells a carry as a
comparison, and LLVM's scalar passes have not run yet, so there are three to read:

- of a byte sum with a byte it adds, `a + b < a`: the carry of `a + b`;
- of integers that do not wrap, `x < y`: bit 8 of `y - x + 255`;
- of a byte with zero, as a step leaves it: `x + 1 == 0` is the carry of `x + 1`, `x == 0` the
  borrow of `x - 1`.

An inverse is the carry of the negated sum (`511 - S`). Two carries joined, or added together,
are one sum's where the second sum adds to the low byte of the first: a chain's addition of a
byte and a carry, or a word stepped twice. No kind of operation is told apart: subtraction,
comparison and negation are sums with other signs (a complement `~x` is `255 - x`).

A byte `H + (S >> 8)`, `H` any sum of bytes, is the high byte of the word `256 * H + S`, and
the values computed as `S` modulo 256 (`Forms.lows`) are its low byte. A test that is bit 8
of `H + (S >> 8)` compares the word (`_Words.compare`).

## Which bytes make a word

The sum is algebra, and algebra pairs any two bytes. A word is read only where the program
shows the bytes belong together (`_pairs`):

- each high byte has a low byte of its sign;
- a lone high byte (`INC hi`, `ADC #0`) is read beside its low byte, at the same index from a
  different base, unless the low byte's result is computed;
- with no computed result (a compare), the low sum takes no carry in;
- two low bytes leave no constant but a carry in;
- a byte taking its own carry (`x + (x >> 8)`) is a byte (`Forms.around`).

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
back where the stored-to byte provably still holds it: read from it or stored to it
earlier, on the way every path takes to the branch, with nothing between that could write
it (`_stepped`). The block's load may then stand for the later loads of its byte. Where
the certified runs of those read an address its own instruction, run on a carry alone, does
not, it takes the location of a load of that byte that runs wherever the branch does, and the
step stays where there is none (`_standing`).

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
