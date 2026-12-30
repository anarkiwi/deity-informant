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
