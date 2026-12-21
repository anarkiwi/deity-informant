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


def _additions(f):
    """Separate word additions from byte sums linked through a computed operand."""
    chains, serial = {}, set()
    for op in f.walk():
        if op.name != "arith.addi" or f.types[op.res[0]] != "i8":
            continue
        result = op.res[0]
        match = _addition(f, result)
        if not match:
            continue
        chains[result] = match
        lo, hi, left, right = match
        if _depends(f, hi, lo):
            serial.update((result, lo))
            for term in (left[1], right[1]):
                pair = _less(f, _extended(f, term, "i1"))
                if pair and f.types[pair[0]] == "i8" and pair[1] in _args(f, pair[0], "arith.addi"):
                    serial.add(pair[0])
    return chains, serial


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


def _overflow(f, op, sums):
    """Carry of the high sum or of adding the carry-in to it."""
    negate = op.name == "arith.andi"
    checks = [_less(f, v, negate) for v in op.args]
    for first, second in (checks, checks[::-1]):
        if first and second and second[0] in sums:
            hi, word, x = sums[second[0]]
            if first[0] == hi and first[1] in _args(f, hi, "arith.addi") and second[1] == hi:
                return word, x, negate
    return None


def recover(f):
    """Pack values at their use. Keep every earlier use of a low byte in place."""
    words, sums, changes, before = {}, {}, {}, {}
    chains, serial = _additions(f)
    differences = defaultdict(list)
    for op in f.walk():
        if op.name == "arith.subi" and f.types[op.res[0]] == "i8":
            differences[tuple(op.args)].append(op)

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

        if result in serial:
            a, b = site.args
            if result in chains:
                _, hi, left, right = chains[result]
                a, b = left[0], right[0]
            wide = emit("addi", emit("extui", a), emit("extui", b))
            if result in chains:
                z = site.args[1 - site.args.index(hi)]
                wide = emit("addi", wide, emit("extui", z))
                sums[result] = hi, emit("constant", props="value = 255 : i16"), wide
            else:
                for use in f.users.get(result, ()):
                    if use.name != "arith.cmpi":
                        continue
                    check = _less(f, use.res[0])
                    if check and check[0] == result and check[1] in site.args:
                        shift = emit("constant", props="value = 8 : i16")
                        high = emit("shrui", wide, shift)
                        changes[use.res[0]] = site, emit("trunci", high, ty="i1")
            value = emit("trunci", wide, ty="i8")
        elif t == "i8" and site.name in ("arith.addi", "arith.subi"):
            if site.name == "arith.addi":
                match = chains.get(result)
                if not match:
                    return
                lo, hi, left, right = match
                x = pack(left)
                word = emit("addi", x, pack(right))
                sums[result] = hi, word, x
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
            else:
                match = _overflow(f, site, sums)
                if match:
                    a, b, negate = match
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
