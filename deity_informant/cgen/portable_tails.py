"""Share equivalent terminal indexed writes from overlapping machine procedures."""

from collections import defaultdict
from dataclasses import replace

from deity_informant_emitc.ir import Block

from . import mlir


def _terminal(block, values):
    if len(block.ops) < 3:
        return None
    add, write, ret = block.ops[-3:]
    if (add.name, write.name, ret.name) != ("arith.addi", "func.call", "func.return"):
        return None
    if not ret.pc or ret.args or not write.pc or add.pc != write.pc:
        return None
    if write.prop("callee") != "@io_write" or tuple(write.types[0]) != ("i16", "i8") or write.res:
        return None
    if add.res != [write.args[0]] or values.uses[add.res[0]] != 1:
        return None
    ext = values.defining(add.args[0], "arith.extui")
    base = values.defining(add.args[1], "arith.constant")
    if not ext or tuple(ext.types[0]) != ("i8",) or not base:
        return None
    move = len(block.ops) >= 4 and block.ops[-4] is ext and values.uses[ext.res[0]] == 1
    if not move and ext.pc == write.pc:
        return None
    key = write.pc, ret.pc, tuple((op.props, op.attrs) for op in (base, ext, add, write, ret))
    return key, (ext, base, add, write, ret), move


def _combine(block, ops):
    first = ops[0]
    origins = list(dict.fromkeys(op.where for op in ops if op.where))
    if len(origins) > 1:
        return replace(first, parent=block, where="fused[" + ", ".join(origins) + "]")
    return replace(first, parent=block)


def _redirect(fn, block, tail, move, helper, frames):
    """Transfer a forwarding block straight to its helper when every input is direct."""
    args = [tail[0].args[0], tail[3].args[1]]
    call = mlir.Op(
        "func.call",
        [],
        args,
        f"callee = @{helper}",
        [],
        (("i8", "i8"), ()),
        parent=block,
    )
    done = mlir.Op("func.return", [], [], "", [], parent=block)
    block.ops[-3 - int(move) :] = [call, done]
    preds = [b for b in fn if block.name in b.ops[-1].succs]
    if len(block.ops) != 2 or not preds or any(b.ops[-1].name != "cf.br" for b in preds):
        frames.update((call, done))
        return
    for pred in preds:
        branch = pred.ops[-1]
        subst = {v: arg for (v, _), arg in zip(block.args, branch.args, strict=True)}
        edge = replace(
            branch,
            name="func.call",
            args=[subst.get(v, v) for v in args],
            props=call.props,
            types=call.types,
            succs=[],
        )
        ret = replace(done, parent=pred)
        pred.ops[-1:] = [edge, ret]
        frames.add(ret)
        if not edge.pc:
            frames.add(edge)
    fn.remove(block)


def _helper(helper, rows):
    body = Block(args=[("%index", "i8"), ("%value", "i8")])
    columns = list(zip(*(r[2] for r in rows), strict=True))
    moved = [r[2][0] for r in rows if r[3]]
    if moved:
        columns[0] = moved
    body.ops = [_combine(body, ops) for ops in columns]
    ext, base, add, write, _ = body.ops
    ext.res, ext.args = ["%wide"], ["%index"]
    base.res = ["%base"]
    add.res, add.args = ["%address"], ["%wide", "%base"]
    write.args = ["%address", "%value"]
    props = f'function_type = (i8, i8) -> (), sym_name = "{helper}", sym_visibility = "private"'
    return mlir.Op("func.func", [], [], props, [[body]])


def share(ops, sites):
    """Share one instruction and its return only for matching unaliased lifted PCs.

    Only a constant and unsigned byte widening may be rematerialized. Each
    caller computes both byte operands before the transfer, retaining loads
    and side effects in their original blocks. Return the new frame operations.
    """
    frames = set()
    funcs = defaultdict(list)
    bodies = {}
    reserved = {f.prop("sym_name") for f in ops}
    for fn in ops:
        if fn.name != "func.func" or not fn.regions[0]:
            continue
        name = fn.prop("sym_name")
        if name not in sites.mod.lifted or sites.mod.copy_pcs.get(name):
            continue
        blocks = fn.regions[0]
        bodies[name] = blocks
        values = mlir.Values(blocks)
        for b in blocks:
            if row := _terminal(b, values):
                key, tail, move = row
                funcs[key].append((name, b, tail, move))
    for (pc, *_), rows in funcs.items():
        if len({name for name, *_ in rows}) < 2:
            continue
        helper = f"tail_{pc:04x}"
        while helper in reserved:
            helper += "_"
        reserved.add(helper)
        ops.append(_helper(helper, rows))
        for name, b, tail, move in rows:
            _redirect(bodies[name], b, tail, move, helper, frames)
        for owner in dict.fromkeys(row[0] for row in rows):
            sites.pieces.setdefault(owner, []).append(helper)
    return frames
