"""Track correlated byte pairs from record returns and direct loads across control flow."""

from collections import defaultdict
from itertools import permutations

from pycparser import c_ast as c
from wayward_eagle.c import flow, query, text

from . import cnodes as cn


def _loads(analysis, i, low, high):
    """Two bytes loaded from matching entries, in the order used."""
    _, changed, operands, _ = analysis
    x, y, lo, hi, _ = operands(low, high, i, ())
    if not hasattr(lo, "matches") or not hasattr(hi, "matches"):
        return None
    held = isinstance(x, c.ID) and isinstance(y, c.ID)
    if lo.matches(hi, held) and not changed[i] & (
        query.reads(x) | query.reads(y) | query.reads(lo.subscript)
    ):
        return lo.name, hi.name
    return None


def _returns(analysis, fields):
    """Intersect ordered field pairs by source across all reachable return sites."""
    cfg = analysis[0]
    common = None
    indices = [j for j, (_, typ) in enumerate(fields) if typ == "uint8_t"]
    for i in cfg.order:
        st = cfg.nodes[i]
        if not isinstance(st, c.Return):
            continue
        if not isinstance(st.expr, c.CompoundLiteral):
            return set()
        args = st.expr.init.exprs
        if len(args) != len(fields):
            return set()
        pairs = {
            (fields[a][0], fields[b][0], source)
            for a, b in permutations(indices, 2)
            if (source := _loads(analysis, i, args[a], args[b]))
        }
        common = pairs if common is None else common & pairs
        if not common:
            break
    return common or set()


def _projections(cfg, i, name, own):
    """Field copies in the straight-line sequence following one record declaration."""
    copied = {}
    while len(cfg.succ[i]) == 1:
        j = cfg.succ[i][0]
        target, value = cn.definition(cfg.nodes[j])
        if cfg.pred[j] != [i] or target not in own or target in copied.values():
            break
        if (
            not isinstance(value, c.StructRef)
            or value.type != "."
            or not isinstance(value.name, c.ID)
            or value.name.name != name
        ):
            break
        copied[value.field.name] = target
        i = j
    return i, copied


def _sites(fn, analysis, summaries):
    """Generate at a complete pair and kill on either byte's next write."""
    cfg, changed, _, _ = analysis
    _, decls = cn.local_decls(fn)
    own = {d.name for d in decls if cn.is_byte(d.type)}
    bits = {}
    gen = [0] * len(cfg.nodes)
    stop = defaultdict(int)
    for i in cfg.order:
        st = cfg.nodes[i]
        if not isinstance(st, c.Decl) or not isinstance(st.init, c.FuncCall) or st not in decls:
            continue
        if not (pairs := summaries.get(query.callee(st.init))):
            continue
        end, copied = _projections(cfg, i, st.name, own)
        for a, b, source in pairs:
            if a in copied and b in copied:
                low, high = copied[a], copied[b]
                bit = bits.setdefault((low, high, source), 1 << len(bits))
                gen[end] |= bit
                stop[low] |= bit
                stop[high] |= bit
    if not bits:
        return
    kill = [0] * len(cfg.nodes)
    for i in cfg.order:
        for name in changed[i]:
            kill[i] |= stop.get(name, 0)
        if not kill[i]:
            continue
        target, value = cn.definition(cfg.nodes[i])
        if value is None:
            continue
        for (low, high, source), bit in bits.items():
            if target == low or target == high:
                x = value if target == low else cn.ident(low)
                y = value if target == high else cn.ident(high)
                if _loads(analysis, i, x, y) == source:
                    gen[i] |= bit
    into, _ = flow.solve(cfg, gen, kill, universe=(1 << len(bits)) - 1)
    for i in cfg.order:
        if into[i] and cfg.nodes[i] is not None:
            reads = query.reads(cfg.nodes[i]) - changed[i]
            for (low, high, source), bit in bits.items():
                if into[i] & bit and low in reads and high in reads:
                    yield (fn.decl.name, i, low, high), source


def recover(nodes, analyse, result_types=None):
    """Sources of byte pairs at uses reached by matching loads or return projections."""
    records = {tag: fields for fields, tag in (result_types or {}).items()}
    if not records:
        return {}
    functions = [fn for fn in nodes if isinstance(fn, c.FuncDef)]
    summaries = {
        fn.decl.name: pairs
        for fn in functions
        if (fields := records.get(text(fn.decl.type.type)))
        and (pairs := _returns(analyse(fn), fields))
    }
    if not summaries:
        return {}
    return dict(
        site
        for fn in functions
        if any(query.callee(call) in summaries for call in query.calls(fn.body))
        for site in _sites(fn, analyse(fn), summaries)
    )
