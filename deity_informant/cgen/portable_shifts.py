"""Collapse pure shift loops controlled by a wrapping byte decrement."""

from dataclasses import replace

from . import arithmetic, mlir, portable_views, portable_words

# (cmpi predicate, i8 bound) -> backedge taken after decrement.
_BACK = {
    (0, 0): False,  # eq 0
    (1, 0): True,  # ne 0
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
            or _BACK.get(predicate) != back[2]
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


def _branch(term, edge):
    dest, indices, _ = edge
    return replace(
        term,
        name="cf.br",
        args=[term.args[i] for i in indices],
        types=([term.types[0][i] for i in indices], []),
        succs=[dest],
        props="",
        attrs="",
    )


def _guard(f, shift, step, done):
    """A single nonzero entry with the unshifted word on the bypass edge."""
    block = shift.parent
    inputs = [(op, i) for op, i, _ in f.arg_src[step.args[0]] if op.parent is not block]
    if len(inputs) != 1 or len(done[1]) != 1 or block.ops[-1].args[done[1][0]] != shift.res[0]:
        return None
    term, count = inputs[0]
    if term.name != "cf.cond_br":
        return None
    enter, skip = term.edges()
    if enter[0] != block.name:
        enter, skip = skip, enter
    condition = f.defining(term.args[0], "arith.cmpi")
    (value,) = (i for i in enter[1] if i != count)
    if skip[0] != done[0] or len(skip[1]) != 1 or term.args[skip[1][0]] != term.args[value]:
        return None
    if (
        condition
        and condition.args[0] == term.args[count]
        and f.const_of(condition.args[1]) == 0
        and condition.int_prop("predicate") == int(enter[2])
    ):
        return condition, term, enter
    return None


def _distance(mode):
    if mode == "countdown":
        return """
  %one = "arith.constant"() <{value = 1 : i8}> : () -> i8
  %sign = "arith.constant"() <{value = -128 : i8}> : () -> i8
  %high = "arith.cmpi"(%n, %sign) <{predicate = 8 : i64}> : (i8, i8) -> i1
  %extra = "arith.select"(%high, %zero, %n) : (i1, i8, i8) -> i8
  %times = "arith.addi"(%extra, %one) : (i8, i8) -> i8"""
    if mode == "wrapping":
        return """
  %wrap = "arith.cmpi"(%n, %zero) <{predicate = 0 : i64}> : (i8, i8) -> i1
  %times = "arith.select"(%wrap, %width, %n) : (i1, i8, i8) -> i8"""
    return ""


def _helper(name, kind, typ, mode):
    """Clamp the distance to the original width and shift in a wider unsigned type."""
    width = mlir.WIDTH[typ]
    wide = f"i{2 * width}"
    signature = f"function_type = ({typ}, i8) -> {typ}"
    return mlir.parse(f"""
"func.func"() <{{{signature}, sym_name = "{name}", sym_visibility = "private"}}> ({{
^bb0(%x: {typ}, %n: i8):
  %zero = "arith.constant"() <{{value = 0 : i8}}> : () -> i8
  %width = "arith.constant"() <{{value = {width} : i8}}> : () -> i8
{_distance(mode)}
  %distance = "arith.minui"({"%times" if mode else "%n"}, %width) : (i8, i8) -> i8
  %count = "arith.extui"(%distance) : (i8) -> {wide}
  %word = "arith.extui"(%x) : ({typ}) -> {wide}
  %shifted = "{kind}"(%word, %count) : ({wide}, {wide}) -> {wide}
  %result = "arith.trunci"(%shifted) : ({wide}) -> {typ}
  "func.return"(%result) : ({typ}) -> ()
}}) : () -> ()
""")


def _lower(f, loop, helpers):
    shift, step, test, done = loop
    block = shift.parent
    term = block.ops[-1]
    typ = shift.types[1][0]
    direction = "right" if shift.name == "arith.shrui" else "left"
    mode = "countdown"
    origins = [step.where, test.where]
    if test.int_prop("predicate") in (0, 1):
        mode = "wrapping"
        if guard := _guard(f, shift, step, done):
            condition, branch, enter = guard
            branch.parent.ops[-1] = _branch(branch, enter)
            if f.uses[condition.res[0]] == 1:
                condition.parent.ops.remove(condition)
            origins.extend([condition.where, branch.where])
            mode = ""
    name = helpers.helper_name(
        f"shift_{direction}_{mode}{mlir.WIDTH[typ]}",
        _helper,
        shift.name,
        typ,
        mode,
        parameters=("value", "count"),
    )
    call = replace(
        shift,
        name="func.call",
        props=f"callee = @{name}",
        args=[shift.args[0], step.args[0]],
        types=([typ, "i8"], [typ]),
    )
    portable_words.fuse(call, origins)
    block.ops = [call, _branch(term, done)]


def fold(ops):
    """Replace proven shift loops in place before partitioning executable MLIR."""
    helpers = portable_views.Views({op.prop("sym_name") for op in ops})
    for fn in ops:
        if fn.name == "func.func" and any(map(_candidate, fn.regions[0])):
            f = mlir.Values(fn.regions[0])
            for loop in list(_loops(f)):
                _lower(f, loop, helpers)
    ops.extend(helpers.definitions())
    return helpers.parameters
