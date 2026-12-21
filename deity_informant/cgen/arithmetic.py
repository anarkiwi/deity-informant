"""Recover word arithmetic from unsigned byte operations on SSA values."""

from collections import defaultdict


def _args(f, value, kind):
    op = f.defining(value, kind)
    return op.args if op else ()


def _less(f, value, negate=False):
    """Operands of the unsigned strict inequality equivalent to the flag."""
    op = f.defining(value, "arith.cmpi")
    if op:
        pred = op.int_prop("predicate")
        if pred == (9 if negate else 6):
            return op.args
        if pred == (7 if negate else 8):
            return op.args[::-1]
    return ()


def _terms(f, value, kind="arith.addi"):
    args = _args(f, value, kind)
    if args:
        a, b = args
        yield a, b
        yield b, a


def _extended(f, v, t):
    args = _args(f, v, "arith.extui")
    return args[0] if args and f.types[args[0]] == t else None


def _borrow(f, amount):
    for other, z in _terms(f, amount):
        low = _less(f, _extended(f, z, "i1"))
        if low and f.types[low[0]] == "i8":
            yield other, low


def _addition(f, value):
    """(low sum, high sum, packed operands) for a pair of linked byte additions."""
    for hi, z in _terms(f, value):
        carry = _less(f, _extended(f, z, "i1"))
        parts = _args(f, hi, "arith.addi")
        if carry and parts and f.types[carry[0]] == "i8":
            lo, a = carry
            for x, b in _terms(f, lo):
                if x == a:
                    return lo, hi, (parts[0], a), (parts[1], b)
    return None


def _depends(f, value, source):
    """Whether the high operand computation consumes the low result."""
    seen, todo = set(), [value]
    while todo:
        v = todo.pop()
        if v == source:
            return True
        op = f.defs.get(v)
        if op and v not in seen and f.after(f.defs[source], op):
            seen.add(v)
            todo.extend(op.args)
    return False


def _boundary(f, flag, negate):
    """Recover x + k overflow from (255 - k) < x or (256 - k) <= x."""
    for inclusive in (False, True):
        pair = _less(f, flag, negate != inclusive)
        if pair and f.types[pair[0]] == "i8":
            limit, x = pair[::-1] if inclusive else pair
            k = f.const_of(limit)
            if k is not None:
                yield x, 255 + inclusive - (k & 255)


def _boundary_only(f, op):
    """x > limit or (x == limit and carry) is x + carry > limit."""
    negate = op.name == "arith.andi"
    inner = "arith.ori" if negate else "arith.andi"
    for flag, extra in _terms(f, op.res[0], op.name):
        for x, amount in _boundary(f, flag, negate):
            for test, incoming in _terms(f, extra, inner):
                eq = f.defining(test, "arith.cmpi")
                if eq and eq.int_prop("predicate") == int(negate) and x in eq.args:
                    k = f.const_of(eq.args[1 - eq.args.index(x)])
                    if k is not None and k & 255 == 255 - amount:
                        return x, incoming, 255 - amount, negate
    return None


def _partial(f, checks, flag, total, negate):
    """Which operand of the final sum supplied the initial carry test."""
    args = f.defs[total].args
    if flag in checks:
        value, inverted = checks[flag]
        if inverted == negate and value in args:
            return value
    for x, amount in _boundary(f, flag, negate):
        for partial in args:
            for a, b in _terms(f, partial):
                if x == a and (k := f.const_of(b)) is not None and k & 255 == amount:
                    return partial
    return None


def _carries(f):
    """Index unsigned overflow predicates by their sum and optional partial sum."""
    checks = {}
    carries = defaultdict(lambda: defaultdict(list))
    for op in f.walk():
        if op.name != "arith.cmpi" or f.types[op.args[0]] != "i8":
            continue
        flag = op.res[0]
        for negate in (False, True):
            pair = _less(f, flag, negate)
            if pair and pair[1] in _args(f, pair[0], "arith.addi"):
                checks[flag] = pair[0], negate
                carries[pair[0]][None].append((flag, negate))
    for op in f.walk():
        if op.name not in ("arith.andi", "arith.ori"):
            continue
        negate = op.name == "arith.andi"
        for first, second in _terms(f, op.res[0], op.name):
            if second not in checks or checks[second][1] != negate:
                continue
            total = checks[second][0]
            if partial := _partial(f, checks, first, total, negate):
                carries[total][partial].append((op.res[0], negate))
    chained = {
        checks[flag][0]
        for total in carries
        for operand in f.defs[total].args
        if (flag := _extended(f, operand, "i1")) in checks
    }
    return {
        total: tests
        for total, tests in carries.items()
        if total in chained or any(key is not None for key in tests)
    }


def _compare(f, op):
    """A nonwrapping high subtrahend plus low borrow compared to the high minuend."""
    if f.types[op.args[0]] != "i16":
        return None
    for negate in (False, True):
        pair = _less(f, op.res[0], negate)
        if pair:
            ah = _extended(f, pair[0], "i8")
            for other, (a, b) in _borrow(f, pair[1]):
                bh = _extended(f, other, "i8")
                if ah and bh:
                    return (ah, a), (bh, b), negate
    return None


def _carry_only(f, op):
    """Overflow of high bytes, or their sum is full and low bytes overflow."""
    negate = op.name == "arith.andi"
    inner = "arith.ori" if negate else "arith.andi"
    for carry, extra in _terms(f, op.res[0], op.name):
        high = _less(f, carry, negate)
        if not high or f.types[high[0]] != "i8":
            continue
        total, ah = high
        bh = next((y for x, y in _terms(f, total) if x == ah), None)
        if bh is None:
            continue
        for test, incoming in _terms(f, extra, inner):
            eq = f.defining(test, "arith.cmpi")
            if not eq or eq.int_prop("predicate") != int(negate):
                continue
            if total not in eq.args or f.const_of(eq.args[1 - eq.args.index(total)]) not in (
                -1,
                255,
            ):
                continue
            low = _less(f, incoming, negate)
            if low and f.types[low[0]] == "i8":
                for a, mask in _terms(f, low[0], "arith.xori"):
                    if f.const_of(mask) in (-1, 255):
                        return (ah, a), (bh, low[1]), negate
    return None


def _adjustment(f, op):
    """An added sign-extended truth bit contributes minus one when set."""
    for x, mask in _terms(f, op.res[0]):
        args = _args(f, mask, "arith.extsi")
        if args and f.types[args[0]] == "i1":
            return x, args[0]
    return None


def _adjacent(f, low, high):
    """Direct byte reads at successive addresses with the same SSA offset."""
    a, b = (f.defining(v, "memref.load") for v in (low, high))
    if not a or not b or a.args[0] != b.args[0] or a.args[0] not in f.globals:
        return False
    start, i = f.split(f.address(a))
    end, j = f.split(f.address(b))
    return j == i and end == start + 1


def _align(f, left, right):
    """Prefer a proven adjacent pair when both high addends commute."""
    (x, a), (y, b) = left, right
    if not (_adjacent(f, a, x) or _adjacent(f, b, y)) and (
        _adjacent(f, a, y) or _adjacent(f, b, x)
    ):
        return (y, a), (x, b)
    return left, right


def _advance(f, low, site, read):
    """Move an adjacent high read to the low operation across disjoint writes."""
    if f.after(read, site):
        return True
    block, i = f.where[id(site)]
    other, j = f.where[id(read)]
    if block is not other:
        return False
    lo, hi = f.addr_iv(read)
    if f.mod.mem.vol[lo : hi + 1].any():
        return False
    need = set(read.args)
    moving = [read]
    for op in reversed(block.ops[i:j]):
        if op.name == "memref.store":
            if op.args[1:] != low.args:
                return False
        elif op.name == "func.call":
            if op.prop("callee") != "@io_write":
                return False
        elif not op.name.startswith("arith.") and op.name != "memref.load":
            return False
        if need.intersection(op.res):
            if op is site or op.name not in ("arith.addi", "arith.index_castui", "arith.constant"):
                return False
            moving.append(op)
            need.update(op.args)
    moved = {id(op) for op in moving}
    block.ops[i : j + 1] = moving[::-1] + [op for op in block.ops[i:j] if id(op) not in moved]
    for k in range(i, j + 1):
        f.where[id(block.ops[k])] = block, k
    return True


def _delta(f, op, differences):
    """Match high +/- zero-extended carry or borrow from low +/- byte."""
    for high, bit in _terms(f, op.res[0]):
        for kind in ("arith.extsi", "arith.extui"):
            args = _args(f, bit, kind)
            if not args or f.types[args[0]] != "i1" or not (pair := _less(f, args[0])):
                continue
            x, a = pair
            if kind == "arith.extsi":
                for sub in differences.get((x, a), ()):
                    if f.after(sub, op):
                        yield sub, high, x, a
            elif (total := f.defining(x, "arith.addi")) and a in total.args:
                b = total.args[1 - total.args.index(a)]
                yield total, high, a, b
                yield total, high, b, a


def _deltas(f, differences):
    found = {}
    adds = [op for op in f.walk() if op.name == "arith.addi" and f.types[op.res[0]] == "i8"]
    for op in adds:
        for site, high, low, delta in _delta(f, op, differences):
            if id(site) in found or id(op) in found or f.types[low] != "i8":
                continue
            if (
                f.where[id(site)][0] is f.where[id(op)][0]
                and _adjacent(f, low, high)
                and _advance(f, f.defs[low], site, f.defs[high])
            ):
                found[id(site)] = id(op), high, low, delta
                found[id(op)] = None
                break
    return found


def recover(f, *, compact=False):
    """Pack values at their use. Keep every earlier use of a low byte in place."""
    words, changes, before = {}, {}, {}
    carries = {} if compact else _carries(f)
    differences = defaultdict(list)
    for op in (() if compact else f.walk()):
        if op.name == "arith.subi" and f.types[op.res[0]] == "i8":
            differences[tuple(op.args)].append(op)

    deltas = {} if compact else _deltas(f, differences)
    upper_words = {}

    def rewrite(site):
        result = site.res[0]
        t = f.types[result]
        ops = {}

        def emit(kind, *args, ty="i16", props=""):
            return f.kop(ops, "arith." + kind, args, ty, site.pc, props, prefix=f"%w{len(before)}.")

        def pack(pair):
            if pair in words and f.after(words[pair][0], site):
                return words[pair][1]
            high, low = pair
            shift = emit("constant", props="value = 8 : i16")
            word = emit("ori", emit("shli", emit("extui", high), shift), emit("extui", low))
            words[pair] = site, word
            return word

        def flags(key, a, b):
            for flag, negate in carries.get(result, {}).get(key, ()):
                if key is None and not negate:
                    shift = emit("constant", props="value = 8 : i16")
                    test = emit("trunci", emit("shrui", b, shift), ty="i1")
                else:
                    test = emit(
                        "cmpi", b, a, ty="i1", props=f"predicate = {7 if negate else 8} : i64"
                    )
                changes[flag] = site, test

        def added():
            adjust = _adjustment(f, site)
            if adjust:
                x, flag = adjust
                return emit("subi", x, emit("extui", flag, ty="i8"), ty="i8")
            if result not in carries:
                return None
            partial = next((v for v in carries[result] if v is not None), None)
            a, b = site.args if partial is None else f.defs[partial].args
            wide = emit("addi", emit("extui", a), emit("extui", b))
            if partial is not None:
                z = site.args[1 - site.args.index(partial)]
                wide = emit("addi", wide, emit("extui", z))
            flags(partial, emit("constant", props="value = 255 : i16"), wide)
            return emit("trunci", wide, ty="i8")

        if id(site) in deltas:
            if deltas[id(site)]:
                upper, high, low, delta = deltas[id(site)]
                word = emit(
                    site.name.removeprefix("arith."), pack((high, low)), emit("extui", delta)
                )
                upper_words[upper] = word
                value = emit("trunci", word, ty="i8")
            else:
                shift = emit("constant", props="value = 8 : i16")
                value = emit("trunci", emit("shrui", upper_words[id(site)], shift), ty="i8")
            changes[result] = site, value
            before[id(site)] = list(ops.values())
            return
        if compact and (t != "i8" or site.name != "arith.addi"):
            return
        if t == "i8" and site.name in ("arith.addi", "arith.subi"):
            if site.name == "arith.addi":
                match = _addition(f, result)
                if compact and (not match or len(f.users[match[1]]) != 1):
                    return
                if not match or _depends(f, match[1], match[0]):
                    value = added()
                    if value:
                        changes[result] = site, value
                        before[id(site)] = list(ops.values())
                    return
                lo, hi, left, right = match
                if not compact:
                    left, right = _align(f, left, right)
                x = pack(left)
                word = emit("addi", x, pack(right))
                flags(hi, word, x)
            else:
                ah, amount = site.args
                borrow = next(_borrow(f, amount), None)
                if not borrow:
                    return
                bh, (a, b) = borrow
                lo = next((o.res[0] for o in differences[a, b] if f.after(o, site)), None)
                word = emit("subi", pack((ah, a)), pack((bh, b)))
            if lo:
                changes[lo] = site, emit("trunci", word, ty="i8")
                words[result, lo] = site, word
            shift = emit("constant", props="value = 8 : i16")
            value = emit("trunci", emit("shrui", word, shift), ty="i8")
        elif t == "i1" and site.name in ("arith.cmpi", "arith.andi", "arith.ori"):
            if site.name == "arith.cmpi":
                match = _compare(f, site)
                if not match:
                    return
                left, right, negate = match
                a, b = pack(left), pack(right)
            elif bound := _boundary_only(f, site):
                x, incoming, limit, negate = bound
                if negate:
                    bit = emit("constant", props="value = 1 : i1", ty="i1")
                    incoming = emit("xori", incoming, bit, ty="i1")
                a = emit("constant", props=f"value = {limit} : i16")
                b = emit("addi", emit("extui", x), emit("extui", incoming))
            else:
                pair = _carry_only(f, site)
                if not pair:
                    return
                mask = emit("constant", props="value = 65535 : i16")
                a, b, negate = emit("subi", mask, pack(pair[0])), pack(pair[1]), pair[2]
            value = emit("cmpi", a, b, ty="i1", props=f"predicate = {9 if negate else 6} : i64")
        else:
            return
        changes[result] = site, value
        before[id(site)] = list(ops.values())

    for site in f.walk():
        if site.name in ("arith.addi", "arith.subi", "arith.cmpi", "arith.andi", "arith.ori"):
            rewrite(site)
    if not before:
        return
    for block in f.blocks:
        new = []
        for site in block.ops:
            for op in [*before.get(id(site), ()), site]:
                op.parent = block
                for i, arg in enumerate(op.args):
                    if arg in changes and f.after(changes[arg][0], site):
                        op.args[i] = changes[arg][1]
                new.append(op)
        block.ops = new
    f.reindex()
