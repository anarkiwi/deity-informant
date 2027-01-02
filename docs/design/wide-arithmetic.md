# Multi-byte arithmetic

An 8-bit CPU computes a 16-bit value one byte at a time and passes a carry
between the bytes. DI tries to give the C one 16-bit operation instead. This
document describes how that works on `main` at `ca9e8873`, where the treatment
is pattern-based, what a sound treatment has to satisfy, and what else in DI
depends on the answer.

A peer is redesigning this area. This document does not prescribe that design.
It states the current state and the constraints a redesign meets. Two pieces of
related work were in flight on 2027-01-02 and are described as such, not as
`main`:

- PR #812, branch `original-layout` ("Keep interleaved records where the
  program has them"), open. It changes `cgen/portable.py`,
  `portable_storage.py` and `inventory.py`; it does not touch
  `arithmetic.py`, `carries.py` or `portable_words.py`. It interacts with
  words through layout: which bytes are adjacent in the output.
- Local branch `doubled-carry-terms` (one commit, 2026-12-27, not merged,
  85 commits behind `main`): "Add a byte twice where a carry's sum holds it
  twice", in `carries.py`. Its message describes `x + x + carry` being read as
  `x + carry`. Whether `main` still has that behaviour was not verified here.

[arithmetic.md](../arithmetic.md) documents the recognition rules in detail
and is accurate to the code as far as I checked it. This document does not
repeat the rules; it classifies them.

## Where multi-byte values exist

| Stage | Form of a 16-bit value |
|---|---|
| P-Code from the native lift | Addresses are 16-bit varnodes. A 16-bit `LOAD`/`STORE` is a little-endian word. Data arithmetic is 8-bit ops with an explicit carry flag bit. |
| MLIR from `emit.emit` | Addresses are `i16` (`emit.py:129`), cast to `index` at each access. Data bytes are `i8`. A carry is an `i1` produced by a comparison. Pointer reads join two `i8` loads with `shli`/`ori`. |
| After `arithmetic.recover` | Recognized word operations are `i16` `addi`/`subi`/`shli`/`shrui` on `ori(shli(extui hi, 8), extui lo)`, with the bytes recovered by `trunci`. Values it created are named `%w…`. |
| Through LLVM (`simplify`) | Each join is an opaque call `@__word(i8, i8) -> i16`; each byte of a stored word is `@__high`/`@__low` (`cgen/arithmetic.py:552`). |
| Standalone lowering | A join that survives becomes a call of the helper `word_join` (`portable_views.py:71`). A low/high pair of `i8` block arguments may become one `i16` argument `%diword{i}` (`portable_words.py:232`). |
| emitc | `uint16_t` locals and `word_join(lo, hi)` calls. Names for word locals come from `flow.py`; see below. |
| C | `uint16_t v = …; lo = v; hi = v >> 8;` where placement allowed, else byte operations with `(a + b) >> 8` carries. |

A value wider than 16 bits (24-bit accumulators, 32-bit counters) has no
representation above `i16` anywhere. *Inferred*: a three-byte chain is read as
a word plus a byte with a carry, or as bytes.

## Stages that recognize words

There are five, in two packages, each with its own criteria.

| # | Where | Runs | Recognizes | Basis |
|---|---|---|---|---|
| 1 | `cgen/carries.py` | in `arithmetic.recover` | A truth value as bit 8 of an integer sum of bytes | Algebra |
| 2 | `cgen/arithmetic.py` `_pairs`, `_Words` | `Module.prune`, before LLVM scalar passes | Which bytes form the halves of one word; add, sub, compare, shifts | Algebra, then a ranking heuristic |
| 3 | `cgen/arithmetic.py` `hide`/`show` | `Module.simplify` | Already-joined words, to protect them from LLVM | Syntactic match of the join |
| 4 | `cgen/portable_words.py`, `portable_pairs.py`, `portable_masked.py`, `portable_origins.py`, `composition.py` | `compile_units`, per state module | Low/high pairs crossing block edges; composition classes for the inventory | Syntactic match plus profitability rules |
| 5 | `deity_informant_emitc/flow.py` `_paired` | emitc | That two storage names are halves of one word | Name suffixes `_lo`/`_hi` |

Plus a sixth outside the family: sidlifter re-derives pairs from names
(`sidlifter/recovery/layout_locals.py:31`, `recovery/cells.py:46`, both testing
`_lo`/`_hi`), and defines its own `word_join` macro
(`sidlifter/mosviews.py:112`).

## What is algebra and what is pattern

### Sound by construction

- **Carry as a sum** (`carries.py:21`, `Sum`; `:55`, `carries`). Every carry or
  borrow is bit 8 of an integer sum of signed byte terms and a constant, in
  0..511. Subtraction, comparison, complement and negation are the same form
  with other signs. This is a normal form, not a pattern list: any expression
  that is such a sum is recognized however it is spelled, provided
  `_readings` (`:67`) can read its comparison.
- **High byte** ([arithmetic.md](../arithmetic.md#how-a-carry-is-recognised)):
  a byte `H + (S >> 8)` is the high byte of `256 * H + S`. Given the sums, the
  word identity is an equation, and replacing the bytes by the word's halves is
  exact modulo 2^16.
- **`hide`/`show`** are inverse rewrites around an opaque call; `show`
  restores exactly what `joined_bytes` matched.

### Pattern or heuristic

| Where | What | Kind |
|---|---|---|
| `carries.py:62` | A sum is considered only with `len(s.terms) <= 3` | Fixed bound |
| `carries.py:67`–`:160` (`_readings`, `_compared`, `_less`, `_wrapped`) | Three comparison spellings are read as carries | Pattern list; a fourth spelling is not a carry |
| `cgen/arithmetic.py:227`–`:256` (`_pairs`) | Scores each candidate (high, low) pairing 3 (adjacent addresses, or halves of an earlier word), 2 or 1 (same index from two bases; both or neither stored back), 0; takes the highest total, then operand order | Ranking heuristic with tuned weights |
| `cgen/arithmetic.py:195` (`_adjacent`), `:205` (`_paired`) | "Belong together" means successive addresses with one SSA offset, or one index from different bases | Syntactic proxy for "is one variable" |
| `cgen/arithmetic.py:251` | Reject when more than one non-carry low term and the constant exceeds 1 in magnitude | Special case |
| `cgen/arithmetic.py:967` (`narrow`) | A low digit narrower than a byte: mask, add, shift by `n` | One idiom; its docstring and `arithmetic.md` name a sound chip's cutoff register as the motivating use |
| `cgen/arithmetic.py:540` (`joined_bytes`) | A join is exactly `ori(shli(extui hi, 8), extui lo)` in either operand order | Syntactic; `addi` or another shape is not a join |
| `cgen/arithmetic.py:1136` | Values this pass created are identified by `res[0].startswith("%w")` | Name as data |
| [arithmetic.md](../arithmetic.md#shifts) | Two bytes are a shifted word only where the other half is computed too, or they are read beside each other, or they are halves of an earlier word | Three-way condition |
| `portable_words.py:54`–`:105` (`_incoming`) | Promote a pair to an `i16` block argument when enough edges already hold a word: `seeds`, `dedicated`, `only_pack` | Profitability rules |
| `portable_words.py:13` (`_join`) | `word_join` is trusted only after re-verifying the helper's body | Checked, by re-matching the shape stage 4 itself emitted |
| `composition.py:4`–`:37` | Composition classes by producer-kind sets | Classification table for reporting; does not change code |
| emitc `flow.py:52` | `lo.endswith("_lo") and hi == lo[:-3] + "_hi"` | Name as data |

### What the heuristic protects

The algebra over-generates. Any two bytes and a carry between them are a word
algebraically, including a table index whose carry is added to an unrelated
byte. `_pairs` exists to answer a different question from the algebra: not "is
this a 16-bit sum" but "did the program mean these two bytes as one variable".
That question is about storage identity, and the code answers it with address
adjacency of the loads at that one site.

This is the central weakness. Whether `lo` and `hi` are one variable is a
whole-program fact about those two storage cells: every read and write of
either treats them as a pair, or not. `_pairs` decides it per operation from
local shape, and the other four stages decide it again, each from what is in
front of it. Nothing records the decision as a fact that later stages read.

## Requirements for a sound treatment

These are constraints, not a design.

1. **One decision, made once.** Which storage bytes form a word (or wider
   value) is a single fact with a single owner. Every stage above that
   currently re-derives it must read it. That includes emitc `flow.py` and the
   consumer.
2. **The decision is about storage, then about values.** "Cells `a` and `a+1`
   are a word" (or "`lo[i]` and `hi[i]` are a word for each `i`") is a layout
   fact. "This SSA value is the low half of word `w`" follows from it through
   loads, stores and copies. The current code starts from values.
3. **Correctness must not depend on the decision.** Treating two bytes as a
   word must be semantics-preserving whether or not the program "meant" it,
   so a wrong grouping costs readability only. The algebra already gives this
   for sums. It must also hold for volatile reads (each byte read exactly once,
   in the original order), for stores (both bytes written, in the original
   order when either is volatile or the order is observable), and for
   self-modified operands.
4. **A word is a view, not a relocation.** The
   [layout rule](layout.md#the-rule) says nothing is moved, copied, mirrored or
   split. A word whose halves live in two tables (`lo[i]`, `hi[i]`) must stay
   two tables in memory; the 16-bit value exists in SSA and in C locals only.
   A word at adjacent addresses may be read through a wider C element only
   under the conditions in [layout.md](layout.md#requirements-for-the-check).
5. **Order and atomicity of device writes.** A 16-bit device register written
   low then high is two bus events. A word value may be computed once, but the
   two writes stay two writes in program order. `portable_devices` outlines
   such pairs as `write_…_lo_hi`/`_hi_lo`; a redesign has to keep that order
   visible or provably irrelevant.
6. **Width is a parameter.** 16 is not special. A chain of `n` bytes with `n-1`
   carries is an `8n`-bit value. The `Sum` form generalizes (bit `8k` of a sum
   of terms weighted by powers of 256); the `i16`-only representation and
   `__word(i8, i8)` do not. `mlir.WIDTH` (`cgen/mlir.py:123`) would need the
   wider types.
7. **Partial words.** A value whose low part is narrower than a byte (the
   masked-digit case), or where only one half is ever updated (`INC hi`
   alone), or which is stored split across two tables, must be expressible
   without its own idiom.
8. **No dependence on spelling of comparisons.** After LLVM's scalar passes a
   carry can look like anything equivalent. Today recognition runs before
   those passes for that reason
   ([arithmetic.md](../arithmetic.md#words-through-llvm)), and `hide`/`show`
   exists to carry the result across them. A treatment that attaches word
   identity to storage does not need the carry to survive in a recognizable
   spelling.
9. **Stated limits.** Where a value is not recovered, the report says which
   site and why. `info["idioms"]` counts successes (`add`, `sub`, `shl`,
   `shr`, `store`); there is no count of carries that were seen and left as
   byte operations. `info["inventory"]` words carry a `composition` class
   including `unknown` (`cgen/planner.py:51`), which is the nearest thing.
10. **Exactness.** The owner's standard is that a recognizer which is right on
    most inputs is not right. For this area that means: every rewrite is
    justified by an equation plus side conditions that are checked, and the
    ranking heuristic can change which words are *named*, never what the code
    computes. Requirement 3 is what makes that true.

## Interactions

### Naming

Which words exist is an output of this subsystem and an input to naming. Today
the coupling runs the wrong way: names decide words.

- emitc `flow.py:52` infers a word from `_lo`/`_hi` suffixes on two storage
  names, so a caller's layout names determine whether a local is one
  `uint16_t` named by the stem.
- `cgen/layout.py:34` special-cases the same suffixes so that `_at{k}` goes
  before them.
- `portable_operands.py:16` has the roles `word_hi`, `word_lo`.

The [naming proposal](naming.md) needs word identity as a fact: an item of
kind word with a key, and `(part, key)` items for its halves. Until this
subsystem exports that, step one of the naming work has to carry the existing
suffix test forward as a named, isolated rule. See
[naming.md](naming.md#dependency-on-wide-arithmetic).

### Storage layout

Whether two bytes are adjacent in the C depends on the standalone lowering's
storage components and lanes ([layout.md](layout.md)). PR #812 changes which
records stay interleaved. Word recognition in `arithmetic.py` runs before
storage is decided and uses machine addresses, so it is unaffected; stage 4 and
emitc run after and see storage names.

### LLVM passes

`hide`/`show` and the `OVERWRITTEN`-instead-of-`MEMORY` choice in
`Module.simplify` exist only to stop LLVM from splitting words
([mlir-optimization.md](mlir-optimization.md#the-schedules)). A change in
representation changes what those passes may do.

### Flags

`flags.settle` runs before `arithmetic.recover` (`optimizer.py:186`) and puts
each flag in one form. Carry recognition reads that form.

### Quality metrics

`smc/structure.py` counts `word_locals`, `word_arithmetic`, `byte_carry_tests`,
`word_carry_tests`, `word_joins`, `word_splits`, `masked_word_splits`,
`word_rejoins`, `loop_word_rejoins`, `word_join_calls` from the C text, the
last by the callee name `word_join` (`smc/structure.py:503`). The scorecard
cost `rejoin_fraction` is `c_word_rejoins / c_word_joins`. These measure the
symptom (split then rejoin) that a storage-based treatment would remove at the
source. 13 lines in 5 test files assert the literal `word_join`.

### The flat backend

The flat backend has no word recovery at all. A provider with native 16-bit
registers (Z80 `HL`, 6809 `D`, 68000) presents them as byte ranges of
`regs[]`, per the provider contract. If the flat backend is ever optimized,
the same question arises with register halves instead of memory bytes.

## Standalone lowering

`portable_words.carry(ops)` (called from `portable_units._partition`,
`portable_units.py:66`) works on the executable MLIR of one state module:

1. Find private helpers whose body is the byte join (`_join`,
   `portable_words.py:13`).
2. For each block with a low and a high `i8` argument fed on every edge,
   decide whether each edge already holds the word (`_incoming`, `:54`).
3. Where the profitability rules pass, replace the pair by one `i16` argument
   and split it at uses (`_rewrite`, `:226`).
4. Return the names of verified join helpers, which become
   `Flow.joins` for emitc.

It also rewrites location tags from `"tables:N"` to `"lane"` (`:196`), which is
how later stages learn that a value came through a word.

## What was not verified

- That every rewrite in `arithmetic.py` preserves volatile read counts and
  order. `_hoist` and `_volatile` address it; I read their conditions but did
  not trace every caller.
- The behaviour of chains longer than two bytes.
- Anything on the peer's branches beyond their diffs' file lists and commit
  messages.
