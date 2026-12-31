"""Collapse pure shift loops controlled by a wrapping byte decrement."""

from dataclasses import replace

from . import arithmetic, mlir, portable_views, portable_words

# (cmpi predicate, i8 bound) -> edge taken for a nonnegative decremented byte.
_NONNEGATIVE = {
    (2, 0): False,  # slt 0
    (3, -1): False,  # sle -1
    (4, -1): True,  # sgt -1
    (5, 0): True,  # sge 0
    (6, -128): True,  # ult 128
    (7, 127): True,  # ule 127
    (8, 127): False,  # ugt 127
    (9, -128): False,  # uge 128
}


def _candidate(block):
    return (
        len(block.args) == 2
        and len(block.ops) == 4
        and block.ops[-1].name == "cf.cond_br"
        and block.ops[-1].succs.count(block.name) == 1
    )


def _loops(f):
    """Only the shifted value may be live on exit from the recurrence."""
    for block in f.blocks:
        if not _candidate(block):
            continue
        term = block.ops[-1]
        back, done = term.edges()
        if done[0] == block.name:
            back, done = done, back
        update = {v: term.args[i] for (v, _), i in zip(block.args, back[1], strict=True)}
        test = f.defining(term.args[0], "arith.cmpi")
        step = test and f.defining(test.args[0], "arith.addi", "arith.subi")
        if not step or step.types[1][0] != "i8":
            continue
        n, delta = step.args
        predicate = test.int_prop("predicate"), f.const_of(test.args[1])
        if (
            update.pop(n, None) != step.res[0]
            or f.const_of(delta) != (-1 if step.name == "arith.addi" else 1)
            or _NONNEGATIVE.get(predicate) != back[2]
            or f.uses[step.res[0]] != 2
            or f.uses[test.res[0]] != 1
        ):
            continue
        ((value, result),) = update.items()
        shift = f.defining(result, *arithmetic.SHIFTS)
        if not shift or set(block.ops[:-1]) != {shift, step, test}:
            continue
        if not all(
            op.props in ("", "overflowFlags = #arith.overflow<none>") for op in (shift, step)
        ):
            continue
        if (
            shift.args[0] == value
            and f.types[value] in ("i8", "i16")
            and f.const_of(shift.args[1]) == 1
            and f.uses[value] == 1
            and f.uses[n] == 1
        ):
            yield shift, step, test, done


def counts(f):
    """Yield the byte arguments of proven shift recurrences in a function."""
    for _, step, _, _ in _loops(f):
        yield step.args[0]


def _helper(name, kind, typ):
    """The loop runs n+1 times for n <= 128, once otherwise. Widen so a
    shift by the original width is defined and truncates to zero."""
    width = mlir.WIDTH[typ]
    wide = f"i{2 * width}"
    signature = f"function_type = ({typ}, i8) -> {typ}"
    return mlir.parse(f"""
"func.func"() <{{{signature}, sym_name = "{name}", sym_visibility = "private"}}> ({{
^bb0(%x: {typ}, %n: i8):
  %zero = "arith.constant"() <{{value = 0 : i8}}> : () -> i8
  %one = "arith.constant"() <{{value = 1 : i8}}> : () -> i8
  %width = "arith.constant"() <{{value = {width} : i8}}> : () -> i8
  %sign = "arith.constant"() <{{value = -128 : i8}}> : () -> i8
  %high = "arith.cmpi"(%n, %sign) <{{predicate = 8 : i64}}> : (i8, i8) -> i1
  %extra = "arith.select"(%high, %zero, %n) : (i1, i8, i8) -> i8
  %times = "arith.addi"(%extra, %one) : (i8, i8) -> i8
  %distance = "arith.minui"(%times, %width) : (i8, i8) -> i8
  %count = "arith.extui"(%distance) : (i8) -> {wide}
  %word = "arith.extui"(%x) : ({typ}) -> {wide}
  %shifted = "{kind}"(%word, %count) : ({wide}, {wide}) -> {wide}
  %result = "arith.trunci"(%shifted) : ({wide}) -> {typ}
  "func.return"(%result) : ({typ}) -> ()
}}) : () -> ()
""")


def _lower(shift, step, test, done, helpers):
    block = shift.parent
    term = block.ops[-1]
    typ = shift.types[1][0]
    direction = "right" if shift.name == "arith.shrui" else "left"
    name = helpers._name(
        f"shift_{direction}_countdown{mlir.WIDTH[typ]}",
        _helper,
        shift.name,
        typ,
        parameters=("value", "count"),
    )
    call = replace(
        shift,
        name="func.call",
        props=f"callee = @{name}",
        args=[shift.args[0], step.args[0]],
        types=([typ, "i8"], [typ]),
    )
    portable_words._fuse(call, [step.where, test.where])
    dest, indices, _ = done
    block.ops = [
        call,
        replace(
            term,
            name="cf.br",
            args=[term.args[i] for i in indices],
            types=([term.types[0][i] for i in indices], []),
            succs=[dest],
            props="",
            attrs="",
        ),
    ]


def fold(ops):
    """Replace proven shift loops in place before partitioning executable MLIR."""
    helpers = portable_views.Views({op.prop("sym_name") for op in ops})
    for fn in ops:
        if fn.name == "func.func" and any(map(_candidate, fn.regions[0])):
            for loop in _loops(mlir.Values(fn.regions[0])):
                _lower(*loop, helpers)
    ops.extend(helpers.definitions())
    return helpers.parameters
