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
| `store` | a store the next store to the same byte overwrites, nothing reading between (`INC x; INC x`) | the last store |

A word counts once however many of its bytes and tests read it. `compact` output keeps the
bytes of everything but a chained addition whose low sum has no other use.

## How a carry is recognised

Processor flags do not survive the lift: each is forwarded to its uses as an SSA truth value,
and LLVM rewrites those freely (`a + b < a`, `b > (a ^ 0xFF)`, `v > 0xFD`, conjunctions,
sign-extended negations). The pass therefore does not match their spelling. It classifies
each by what it computes:

1. **Cut.** The value's expression is read down to at most two bytes and one truth value
   (`_reads`): through logic, compares, masks with constants, and the sums of bytes.
2. **Table.** `Func.evaluate` computes the value for every assignment of the cut,
   256 x 256 x 2 points, as one numpy expression (`_table`).
3. **Fit.** The table is compared with the carry (or borrow, or low byte) of `a + b + c` and
   `a - b - c` over the same grid, for either operand order, either polarity of the carry in,
   and the constants the expression holds (`_fits`). A fit is exact: every point agrees.

A byte `R` that fits the low byte of `x ± y ± g`, with `g` fitting the carry of `a ± b`, is
the high byte of `(x:a) ± (y:b)`; the values that fit the low byte of `a ± b` are its low
byte. A test that fits the carry out of `x ± y ± g` is the word's carry, a comparison.

## Which bytes make a word

A fit is algebra, and algebra pairs any two bytes. A word is read only where the program
shows the bytes belong together (`_Words.low`, `_sound`):

- the carry is read as the kind of operation whose result is computed with it, where one
  is: the carry of a computed sum is never taken as the borrow of a difference nobody
  computed;
- with no computed result (a compare), the low operation takes no carry in;
- a high byte with no second operand (`INC hi`, `ADC #0`) is read beside its low byte, at
  the same index from a different base, unless the low byte's result is computed;
- a byte is not paired with itself, nor a value with a constant.

Where a byte joins more than one truth value, each is tried as the carry and the rest are
its bytes (`_Words.link`).

Commuting high addends are ordered by the low byte each is read beside (adjacent addresses,
or the two halves of an earlier word).

## Placement

The word is computed where its low byte was, so both bytes read one value
(`uint16_t v = ...; lo = v; hi = v >> 8;`). The high operands move up to it when they are
nonvolatile reads in the same block that no store between writes (`_hoist`); otherwise the
word is computed at the high byte and the low byte keeps its own operation. Only uses the new
operation dominates read it.

A carry branch that steps the high byte (`_unbranch`) is first made unconditional: the block
holding the `± 1` runs always and adds the carry instead, and a value the join takes
differently from the two sides becomes a select. It then links as any chain. The stepped
byte is a value the block only passes on (a register), or the byte its one store writes
back where the stored-to byte provably still holds it: read from it or stored to it
earlier, on the way every path takes to the branch, with nothing between that could write
it (`_stepped`).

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
