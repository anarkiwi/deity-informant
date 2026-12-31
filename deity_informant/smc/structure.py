"""Structural and expression counters for a standalone generated C translation unit."""

from collections import Counter

import networkx as nx
import tree_sitter_c
from tree_sitter import Language, Parser, Query, QueryCursor

_C = Language(tree_sitter_c.language())
_IDENTIFIERS = Query(_C, "(identifier) @id")
_IF = Query(_C, "(if_statement) @branch")
_LOOPS = {"while_statement", "for_statement", "do_statement"}
_CONTROL = _LOOPS | {"if_statement", "switch_statement"}
_COUNTERS = """
functions statements parameters locals max_parameters max_locals max_statements
cyclomatic max_cyclomatic max_nesting max_expression_depth
ifs switches trap_calls trap_branches mask_branches
loops counted_for literal_tests switch_loops forward_blocks natural_loop_headers
irreducible_regions gotos forward_gotos backward_gotos shared_target_gotos
return_gotos irreducible_gotos unreachable_gotos
casts byte_casts word_casts masks shifts byte_shifts bit_tests byte_limits
io_writes named_io_writes io_reads named_io_reads updates word_join_calls wrapped_indices ternaries duplicate_functions duplicate_blocks specialized_functions
""".split()


def _field(node, name):
    return node.child_by_field_name(name)


def _unwrap(node):
    while node and node.type == "parenthesized_expression":
        node = node.named_children[0]
    return node


def _integer(node):
    node = _unwrap(node)
    if node and node.type == "number_literal":
        digits = node.text.rstrip(b"uUlL")
        return int(digits, 8 if digits.startswith(b"0") and digits.isdigit() else 0)
    return None


def _operator(node):
    op = _field(node, "operator")
    return op.text if op else None


def _trap(node):
    if node.type != "expression_statement" or not node.named_child_count:
        return False
    call = node.named_children[0]
    return call.type == "call_expression" and _field(call, "function").text == b"trap"


def _guard(node):
    for arm in ("consequence", "alternative"):
        branch = _field(node, arm)
        while branch and branch.type in ("compound_statement", "else_clause"):
            branch = next(
                (n for n in branch.named_children if n.type not in ("comment", "preproc_call")),
                None,
            )
        if branch and _trap(branch):
            return True
    return False


def _parse(source):
    root = Parser(_C).parse(source.encode()).root_node
    if root.has_error:
        raise ValueError("invalid generated C syntax")
    return root


def guard_lines(source: str) -> set[int]:
    """Physical source lines of if statements with an arm starting in a trap."""
    branches = QueryCursor(_IF).captures(_parse(source)).get("branch", ())
    return {node.start_point.row + 1 for node in branches if _guard(node)}


def _flow(body, labels, counts):
    """Build a statement CFG backwards, threading fallthrough, break and continue."""
    graph = nx.DiGraph()
    jumps = {}
    end = "exit"

    pending = [(body, end, None, None)]
    graph.add_edge("entry", body)
    while pending:
        node, after, leave, resume = pending.pop()
        kind = node.type
        if kind in ("compound_statement", "else_clause", "case_statement"):
            value = _field(node, "value")
            for child in reversed(node.named_children):
                if child != value and child.type not in ("comment", "preproc_call"):
                    pending.append((child, after, leave, resume))
                    after = child
        elif kind == "if_statement":
            for arm in ("consequence", "alternative"):
                branch = _field(node, arm)
                if branch:
                    pending.append((branch, after, leave, resume))
                graph.add_edge(node, branch or after)
            continue
        elif kind == "switch_statement":
            target, default = after, False
            for case in reversed(_field(node, "body").named_children):
                if case.type == "case_statement":
                    pending.append((case, target, after, resume))
                    target = case
                    graph.add_edge(node, case)
                    default |= _field(case, "value") is None
            if default:
                continue
        elif kind in _LOOPS:
            cond = _field(node, "condition")
            first = _field(node, "body")
            test = node
            if kind == "do_statement":
                graph.add_edge(node, first)
                test = cond
            pending.append((first, test, after, test))
            if _integer(cond) != 0:
                graph.add_edge(test, first)
            if cond and _integer(cond) in (None, 0):
                graph.add_edge(test, after)
            continue
        elif kind == "goto_statement":
            after = labels[_field(node, "label").text]
            jumps[node] = after
        elif kind == "labeled_statement":
            stmt = node.named_children[-1]
            pending.append((stmt, after, leave, resume))
            after = stmt
        elif kind == "break_statement":
            after = leave
        elif kind == "continue_statement":
            after = resume
        elif kind == "return_statement" or _trap(node):
            after = end
        graph.add_edge(node, after)

    dom = nx.immediate_dominators(graph, "entry")
    graph.remove_nodes_from(set(graph) - dom.keys() - {"entry"})
    tree = nx.DiGraph((p, n) for n, p in dom.items() if n != p)
    order = {v: i for i, v in enumerate(nx.dfs_preorder_nodes(tree, "entry"))}
    size = Counter()
    for v in reversed(order):
        size[v] += 1
        if v != "entry":
            size[dom[v]] += size[v]
    back = [(u, v) for u, v in graph.edges if order[v] <= order[u] < order[v] + size[v]]
    counts["natural_loop_headers"] += len({v for _, v in back})
    for src, dst in jumps.items():
        counts["gotos"] += 1
        counts["forward_gotos" if src.start_byte < dst.start_byte else "backward_gotos"] += 1
        counts["return_gotos"] += dst.named_children[-1].type == "return_statement"
        if src in graph:
            counts["shared_target_gotos"] += graph.in_degree(dst) > 1
        else:
            counts["unreachable_gotos"] += 1
    graph.remove_edges_from(back)
    for region in nx.strongly_connected_components(graph):
        if len(region) > 1:
            counts["irreducible_regions"] += 1
            counts["irreducible_gotos"] += sum(jumps.get(src) in region for src in region)


def _expression(node, counts, addresses):
    """Count the operators used by the emitter's unsigned arithmetic."""
    if node.type == "cast_expression":
        counts["casts"] += 1
        typ = _field(node, "type").text
        counts["byte_casts"] += typ == b"uint8_t"
        counts["word_casts"] += typ == b"uint16_t"
    elif node.type == "call_expression":
        callee = _field(node, "function").text
        if callee in (b"io_write", b"io_read"):
            key = callee.decode() + "s"
            counts[key] += 1
            arg = _field(node, "arguments").named_children[0]
            counts["named_" + key] += any(
                name.text in addresses
                for name in QueryCursor(_IDENTIFIERS).captures(arg).get("id", ())
            )
        counts["word_join_calls"] += callee == b"word_join" or callee.startswith(b"word_join_")
    elif node.type == "update_expression":
        counts["updates"] += 1
    elif node.type == "subscript_expression":
        index = _unwrap(_field(node, "index"))
        if index.type == "cast_expression":
            counts["wrapped_indices"] += _field(index, "type").text in (b"uint8_t", b"uint16_t")
    elif node.type == "conditional_expression":
        counts["ternaries"] += 1
        counts["cyclomatic"] += 1
    elif node.type in ("binary_expression", "assignment_expression"):
        op = _operator(node)
        right = _integer(_field(node, "right"))
        if op in (b"&", b"&="):
            counts["masks"] += 1
            counts["bit_tests"] += right is not None and right > 0 and right.bit_count() == 1
        elif op in (b">>", b"<<", b">>=", b"<<="):
            counts["shifts"] += 1
            counts["byte_shifts"] += right == 8
        elif op in (b"<", b">", b"<=", b">="):
            counts["byte_limits"] += right in (255, 256)
        elif op in (b"&&", b"||"):
            counts["cyclomatic"] += 1


def _control(node, counts):
    kind = node.type
    cond = _unwrap(_field(node, "condition"))
    if kind == "if_statement":
        counts["ifs"] += 1
        counts["cyclomatic"] += 1
        if _operator(cond) == b"&":
            counts["mask_branches"] += 1
    elif kind == "switch_statement":
        counts["switches"] += 1
    elif kind == "do_statement" and _integer(cond) == 0:
        counts["forward_blocks"] += 1
    else:
        counts["loops"] += 1
        counts["counted_for"] += bool(
            kind == "for_statement"
            and cond
            and (
                _field(node, "update")
                or any(c.type == "update_expression" for c in cond.named_children)
            )
        )
        counts["cyclomatic"] += cond is not None and _integer(cond) is None
        if cond and _operator(cond) in (b"==", b"!="):
            counts["literal_tests"] += _integer(_field(cond, "right")) is not None


def _function(fn, counts, seen, addresses):
    params = _field(_field(fn, "declarator"), "parameters")
    names = {}
    for param in params.named_children:
        decl = _field(param, "declarator")
        if decl:
            names[decl.text] = len(names)
    counts["parameters"] = len(names)
    counts["cyclomatic"] = 1
    body = _field(fn, "body")
    labels, dispatch = {}, set()
    tokens, shape, blocks = [], [], []
    pending = [(body, 0, 0, None)]
    while pending:
        node, depth, expr, active = pending.pop()
        if isinstance(node, int):
            block = tuple(blocks[node:])
            if len(block) > 2:
                counts["duplicate_blocks"] += ("block", block) in seen
            blocks[node:] = [seen.setdefault(("block", block), len(seen))]
            continue
        kind = node.type
        if kind in ("comment", "preproc_call"):
            continue
        if not node.child_count:
            text = node.text
            tokens.append(text)
            blocks.append(text)
            shape.append(None if kind == "number_literal" else names.get(text, text))
            continue
        if kind == "compound_statement":
            if node != body:
                pending.append((len(blocks), 0, 0, None))
        elif kind == "declaration":
            for decl in node.children_by_field_name("declarator"):
                names[(_field(decl, "declarator") or decl).text] = len(names)
                counts["locals"] += 1
        elif kind == "labeled_statement":
            labels[_field(node, "label").text] = node
        elif kind == "case_statement":
            counts["cyclomatic"] += _field(node, "value") is not None
        elif kind.endswith("_statement"):
            counts["statements"] += 1
            if _trap(node):
                counts["trap_calls"] += 1
        if kind in _CONTROL:
            _control(node, counts)
            if kind == "if_statement":
                counts["trap_branches"] += _guard(node)
            elif kind == "switch_statement" and active:
                dispatch.add(active)
            elif kind in _LOOPS and not (
                kind == "do_statement" and _integer(_field(node, "condition")) == 0
            ):
                active = node
            depth += 1
            counts["max_nesting"] = max(counts["max_nesting"], depth)
        if kind.endswith("_expression") and kind != "parenthesized_expression":
            _expression(node, counts, addresses)
            expr += 1
            counts["max_expression_depth"] = max(counts["max_expression_depth"], expr)
        pending.extend((c, depth, expr, active) for c in reversed(node.children))
    counts["switch_loops"] = len(dispatch)
    counts["duplicate_functions"] = _repeated(seen, "body", tokens)
    counts["specialized_functions"] = _repeated(seen, "shape", shape)
    if labels or counts["loops"]:
        _flow(body, labels, counts)


def _repeated(seen, kind, seq):
    key = (kind, tuple(seq))
    if key in seen:
        return 1
    seen[key] = len(seen)
    return 0


def analyze(source: str) -> dict[str, int]:
    """Count static structure across emitted functions, ignoring global data."""
    root = _parse(source)
    addresses = {
        _field(node, "name").text
        for node in root.named_children
        if node.type == "preproc_def"
        and _field(node, "value")
        and _field(node, "value").text.startswith(b"0x")
    }
    totals, seen = Counter(dict.fromkeys(_COUNTERS, 0)), {}
    for fn in root.named_children:
        if fn.type != "function_definition":
            continue
        counts = Counter(functions=1)
        _function(fn, counts, seen, addresses)
        for name in ("parameters", "statements", "locals", "cyclomatic"):
            counts["max_" + name] = counts[name]
        for key, value in counts.items():
            totals[key] = max(totals[key], value) if key.startswith("max_") else totals[key] + value
    return {"c_" + k: v for k, v in totals.items()}
