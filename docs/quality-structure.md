# Generated C structure

`deity_informant.smc.structure.analyze(source)` parses a standalone EmitC
translation unit with Tree-sitter C. It returns integer counters prefixed
`c_`. Parse errors fail the measurement. The input is the emitted text
before preprocessing. Counts cover function definitions at file scope.
Data definitions and function bodies in included headers are outside this
measurement.

## Function and expression counts

`functions`, `parameters` and `locals` count definitions, named formal
parameters and local declarators. `statements` counts expression, jump
and control statements. It excludes declarations, compound blocks,
labels and case labels. `cyclomatic` sums one per function plus one per
if, non-default case, loop test other than a numeric literal, ternary
and short-circuit operator. Each of these totals except `functions` has
a corresponding `max_` value over functions. `max_nesting` counts nested
if, loop and switch constructs, including else-if chains and forward
blocks. `max_expression_depth` counts nested expression operators, including
assignments, casts, calls and subscripts. Parentheses add no depth.

| Counter | Syntax measured |
| --- | --- |
| `casts`, `byte_casts`, `word_casts` | All casts and the subsets to uint8_t and uint16_t |
| `wrapped_indices` | Array indices whose outer operator is one of those two casts |
| `masks`, `bit_tests` | Bitwise AND operations, including compound assignment, and the subset with a single-bit literal on the right |
| `shifts`, `byte_shifts` | Left and right shifts, including compound assignment, and the subset by eight bits |
| `byte_limits` | Relational comparisons against 255 or 256 on the right |
| `ternaries` | Conditional expressions |
| `word_join_calls` | Calls of word_join or a helper beginning with word_join_ |

These patterns can implement machine operations or ordinary arithmetic.
A byte-limit comparison alone cannot establish carry semantics.

## Control flow

`ifs` and `switches` count syntax sites. `mask_branches` counts if
conditions with an outer bitwise AND. `trap_calls` counts standalone trap
calls. `trap_branches` counts if statements with a true or false arm
beginning directly with a trap. `guard_lines(source)` returns their
one-based physical lines, coalescing sites on the same line.

`forward_blocks` counts do-while-zero blocks separately from `loops`.
Overlapping loop subsets include `counted_for` with both a condition and
an update, `literal_tests` using equality or inequality with an integer
literal on the right, and `switch_loops` containing a switch for which
they are the innermost loop. These identify syntax candidates for counters,
sentinels and dispatch. They do not establish algorithmic intent.

The statement graph tracks switch fallthrough, breaks, continues, jumps,
returns and nonreturning traps. It treats numeric loop conditions as
constants and keeps both outcomes of if statements. Expressions are
atomic. `natural_loop_headers` counts distinct reachable targets of
edges whose destination dominates their source. After removing those
edges, `irreducible_regions` counts remaining nontrivial strongly
connected components.

`forward_gotos` and `backward_gotos` partition `gotos` by label position.
Other subsets overlap. `return_gotos` target a labeled return.
`unreachable_gotos` have no graph path from function entry.
`shared_target_gotos` reach a label with multiple reachable predecessors.
`irreducible_gotos` connect nodes within one irreducible region.

## Repetition

`duplicate_functions` and `duplicate_blocks` count copies beyond the first
with identical body tokens, ignoring comments, whitespace and line
directives. The block count covers nonempty nested compound statements.
`specialized_functions` counts repeated body shapes after replacing
numeric literals with a placeholder and mapping generated parameter
and local names to declaration order. It includes exact repeats with
the same normalized shape. Matching shapes suggest specialization and
do not establish behavioral equivalence.

## Reading the structural scorecard

The [lift scorecard](lift-quality.md) uses `smc.structure.analyze(source)` on
the generated C translation unit. All counter names below have the prefix
`c_`. Counts are static. They do not measure execution frequency or certify
replay. The parser uses tree-sitter C without expanding included headers.
Install `deity-informant[quality]` for it.
For legacy input, the standalone `CGEN_STORAGE` and `CGEN_IO_INIT` header
placeholders occupy their original byte positions and contribute no body
statements. Other parse errors fail measurement.

## Device calls and storage

* `io_reads`, `io_writes`, `io_bus_reads` and `io_bus_writes` count direct
  calls to the corresponding APIs. `discarded_io_reads` counts direct
  expression statements and casts to void. A discarded value gives no
  evidence that the read was bus-only.
* The `named_` subset for each API requires an identifier in the address
  operand defined in this file as a hexadecimal constant or an indexed
  macro beginning with a hexadecimal constant. Register names passed
  through wrappers or defined only in headers may be missed. A wrapper
  calling `io_write` contributes one site even if called many times.
* `indexed_io_addresses` counts addresses expressed directly as a call
  of a named address macro. `ordered_word_write_calls` counts direct
  calls to static `write_*_hi_lo` or `write_*_lo_hi` helpers with a
  uint16_t parameter and exactly two direct writes. Execution and bus
  order require separate replay checks.
* `io_addresses` counts all four kinds of address operand.
  `io_address_ops` sums expression nodes excluding parentheses inside
  those operands. `max_io_address_ops` is the largest per-site count.
* `array_accesses` counts subscripts. `generic_array_accesses` counts
  ordinal memory objects and address-tagged data, state, table and I/O
  data views. `io_data_accesses` counts the `io_data_` views specifically.
  `field_accesses` counts member selections with either dot or arrow.
  `named_field_accesses` excludes ordinal fields and the generic storage
  names above, including address-only record names and ordinal byte fields.
  These naming conventions do not prove a role is correct.

## Word continuity and expressions

* `word_locals` counts scalar 16-bit unsigned locals. `word_arithmetic`
  counts additions, subtractions and multiplications, including compound
  assignments, with a directly recognized unsigned word operand.
* `byte_carry_tests` and `word_carry_tests` count unsigned sums compared
  to an input of the same width with `sum < input` or `input > sum`.
  Both locals must survive in the same straight-line region. A comparison
  can be necessary when the program consumes the carry.
* `word_join_calls` counts calls using the emitter's word-join name.
  `word_joins` also recognizes two-byte helpers returning a high byte
  shifted by eight plus or ORed with a low byte, and direct assembly from
  typed byte operands. Recognized helper bodies count at their call sites.
* `word_splits` pairs writes to two different byte locals or parameters
  from the same word in straight-line code. The source and first lane
  must survive to the second write. Low-byte truncation and masking by
  255 are recognized, as is the high byte shifted right by eight.
  `masked_word_splits` counts the subset with a further nonzero mask
  narrower than 255 on that high byte. Extracting individual bytes for
  separate stores can be necessary even when the computation stays wide.
* `in_place_loop_shifts` counts assignments in structured loops that
  shift a scalar local or parameter back into itself. It includes
  compound shifts. This measures a syntactic pattern, and other effects
  may require the loop.
* `word_rejoins` counts join sites reachable from a split with both
  lanes in order and no intervening direct write to either lane.
  `loop_word_rejoins` requires a path crossing a backedge to a header
  dominating the split. This is path evidence in the statement CFG.
  It does not prove path feasibility, track aliasing through pointers or
  infer whether a split was necessary across an ABI boundary.
* `expressions` counts expression nodes except parentheses.
  `redundant_casts` compares directly known types. `redundant_masks`
  counts masks retaining every bit of the operand width or inner mask.
  `redundant_flag_tests` recognizes boolean identities and explicit
  nonzero tests in truth contexts. These are structural indicators.
  C promotions can still constrain legal rewrites.

## Size, functions and temporaries

* `source_bytes` measures UTF-8 source bytes including comments, global
  declarations and whitespace. `function_bytes` sums function definition
  spans, including signatures. `body_tokens` counts syntax leaves within
  the bodies after removing comments and preprocessor calls.
  `identifier_bytes` sums identifier and field name bytes in those bodies.
* `helper_functions` counts static definitions. `single_caller_helpers`
  requires one distinct direct caller, while `single_call_helpers`
  requires one direct call site in the entire file.
* `anonymous_locals` and `anonymous_parameters` count ordinal and
  address-only identifiers, including load snapshots of unnamed fields.
  Fractions use all local declarators and parameters respectively.
  `anonymous_state_views` applies the same test to the `state_views`
  macros rooted in `mlir_state`. A role or external name can be
  ambiguous even if it passes this test.
* `temporaries` counts all local identifiers. `named_loads` counts
  explicitly prefixed load snapshots with a non-placeholder name.
  Declarations in nested scopes remain distinct.
  `temp_definitions` counts initializations, assignments, compound
  assignments and updates. `reused_temporaries` counts temporaries with
  more than one definition. `temp_redefinitions` counts definitions
  after the first for each temporary. `max_temp_definitions` gives the
  largest count for one temporary. Branch alternatives and legitimate
  counter updates can both contribute.

## Register provenance

`register_locals` counts local declarations using the generated
`reg_<register>_<hexadecimal PC>` convention, including collision suffixes.
It is disjoint from `anonymous_locals`. A known register destination gives
a debugger a source instruction to inspect. It does not establish the
application role of the value. The count measures syntax and can include
an external layout name if it uses that convention.

## Scalar global names

The scorecard passes the inventory's storage mapping to
`structure.analyze(source, storage=storage)`. Without it the scalar
measurements are absent. An empty mapping gives zero objects and no rate.

* `c_scalar_globals` counts writable one-byte storage objects once each,
  including state members and standalone objects. Aggregate containers,
  constants and slices of larger arrays are excluded.
* `c_unresolved_scalar_globals` counts these objects whose emitted name
  is a placeholder. A direct object macro supplies the name for a member
  or standalone object. With no macro the storage name itself counts,
  including a name from an external layout. Multiple references and
  aliases of one object contribute at most once.
* `c_address_only_globals` counts the `global_XXXX` subset. A bare
  `memory_N` or a `literal_XXXX` alias still counts as unresolved.
* `unresolved_scalar_global_fraction` divides unresolved objects by
  eligible objects. Both the count and rate are lower-is-better.

Semantic roles and source names are independent. A literal store can
classify a field whose purpose remains unknown. A caller can also supply
a name for a field with no recovered role. Array views and record members
have separate counters.

### Scalar name evidence

For certified lifts, the C emitter traces storage loads through SSA block
arguments, direct calls and individual return values. Return dependencies
are substituted at each call site. Copies propagate a known storage role
back to its sources. For example, a byte copied into a cursor can be
`cursor_source` without being a cursor itself. Direct device uses take
priority. A conflicting destination blocks a destination-specific name.
A word join can independently establish the high or low byte position.
An explicit layout has priority over all inferred names.

A register's [machine profile](machine-profiles.md) can identify packed
fields. A bit contribution must have a nonzero union of certified values
contained in one mask. Arithmetic inputs retain their operation or common
destination. The proof bounds these descriptions to its execution scope.

When optimization removes a load, the certificate can still show that the
load feeds the following instruction's branch condition. DI checks the
provider's dependencies for every admitted instruction form. A live byte
with no surviving accesses, no alias and one certified value matching
all initializers can retain the inventory role `constant_state`. This
role alone gives no credit toward the C identifier metric.

## Modified instruction bytes

Pass the inventory storage and the certificate's modified fetch addresses to
`structure.analyze(source, storage=storage, fetches=fetches)` to score
the C names of operand and opcode bytes. The scorer uses the same placeholder
rules as scalar globals. It includes immutable storage and every element of
an indexed field with a matching address. Explicit lane points, access runs
and padding determine which bytes belong to each physical object.

* `c_stored_smc_bytes` counts stored copies of modified bytes.
  `c_unresolved_smc_bytes` counts copies with placeholder names.
  Their ratio is `unresolved_smc_fraction`.
* `c_scalar_smc_bytes`, `c_unresolved_scalar_smc_bytes` and
  `unresolved_scalar_smc_fraction` restrict that population to byte objects.
* `c_unrepresented_smc_bytes` counts distinct fetch addresses with no
  corresponding storage. An instruction can be folded away. The separate
  `unlifted_smc_operands` measure tracks promotion failures.

The ratios are absent for empty populations. A decoded operand name can
identify the exact instruction input without establishing its higher-level
purpose. These counters detect placeholders and cannot certify musical intent.
