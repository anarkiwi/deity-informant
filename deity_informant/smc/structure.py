"""Structural and expression counters for a standalone generated C translation unit."""

from bisect import bisect_left
from collections import Counter, defaultdict

import networkx as nx
import tree_sitter_c
from tree_sitter import Language, Parser, Query, QueryCursor

_C = Language(tree_sitter_c.language())
_HEADER_MACROS = Query(
    _C, '([(type_identifier) (identifier)] @macro (#any-of? @macro "CGEN_STORAGE" "CGEN_IO_INIT"))'
)
_IF = Query(_C, "(if_statement) @branch")
_LOOPS = {"while_statement", "for_statement", "do_statement"}
_CONTROL = _LOOPS | {"if_statement", "switch_statement"}
_DIGITS, _LOWER = frozenset(b"0123456789"), frozenset(b"abcdefghijklmnopqrstuvwxyz")
_HEX, _LOWER_HEX = _DIGITS.union(b"abcdefABCDEF"), _DIGITS.union(b"abcdef")
_ORDINALS = {
    name + tail
    for name in (b"arg", b"v", b"tmp", b"temp", b"var", b"value", b"param", b"local")
    for tail in (b"", b"_")
}
_BYTE_NAMES = {b"byte", b"byte_", b"field", b"field_", b"memory", b"memory_"}
_ARRAYS = {b"data", b"state", b"table", b"io_data"}
_PLACES = _ARRAYS | {b"literal", b"global", b"records"}


def _numbered(name, stems):
    """Whether ``name`` is one of ``stems`` and a decimal number."""
    stem = name.rstrip(b"0123456789")
    return stem != name and stem in stems


def _addressed(name, stems):
    """Whether ``name`` is one of ``stems`` and a 16-bit address, as ``data_d400``."""
    stem, _, address = name.rpartition(b"_")
    return stem in stems and len(address) == 4 and _HEX.issuperset(address)


def _single(name):
    """``name`` without the number a repeated one ends in."""
    stem, _, number = name.rpartition(b"_")
    return stem if number and _DIGITS.issuperset(number) else name


def _placeholder(name):
    return _numbered(name, _BYTE_NAMES) or _addressed(name, _PLACES)


def _anonymous(name):
    bare = name.removeprefix(b"mlir_load_")
    ordinal = bare[4:].lstrip(b"_") if bare.startswith(b"mlir_") else bare
    return _numbered(ordinal, _ORDINALS) or _placeholder(bare) or _placeholder(_single(bare))


def _register(name):
    """Whether ``name`` is a register's at an instruction, as ``reg_a_1f20``."""
    stem, _, pc = name.removeprefix(b"reg_").rpartition(b"_")
    return bool(
        name.startswith(b"reg_")
        and pc
        and _LOWER_HEX.issuperset(pc)
        and _LOWER.issuperset(stem[:1] or b"_")
        and (_LOWER | _DIGITS | {ord("_")}).issuperset(stem)
    )


def _raw(name):
    return _numbered(name, {b"memory_"}) or _addressed(name, _ARRAYS)


def _plain_field(name):
    return _numbered(name, {b"field", b"field_", b"byte_"}) or _addressed(name, {b"records"})


def _ordered(name):
    """Whether ``name`` is a helper's writing the bytes of a word in one order."""
    return name.startswith(b"write_") and _single(name)[6:].endswith((b"_hi_lo", b"_lo_hi"))


_MASK = {b"uint8_t": 255, b"uint16_t": 65535, b"bool": 1}
_IO = {b"io_read", b"io_write", b"io_bus_read", b"io_bus_write"}
_COUNTERS = """
source_bytes function_bytes body_tokens identifier_bytes expressions redundant_casts redundant_masks redundant_flag_tests
word_locals word_arithmetic byte_carry_tests word_carry_tests named_loads word_joins word_splits masked_word_splits word_rejoins loop_word_rejoins
helper_functions single_caller_helpers single_call_helpers
temporaries temp_definitions reused_temporaries temp_redefinitions max_temp_definitions
array_accesses generic_array_accesses io_data_accesses field_accesses named_field_accesses
io_bus_reads named_io_bus_reads io_bus_writes named_io_bus_writes discarded_io_reads
io_address_ops max_io_address_ops io_addresses
anonymous_locals register_locals anonymous_parameters anonymous_state_views state_views indexed_io_addresses ordered_word_write_calls
functions statements parameters locals max_parameters max_locals max_statements
cyclomatic max_cyclomatic max_nesting max_expression_depth
ifs switches trap_calls trap_branches mask_branches
loops in_place_loop_shifts counted_for literal_tests switch_loops forward_blocks natural_loop_headers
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
    parser = Parser(_C)
    text = source.encode()
    root = parser.parse(text).root_node
    if root.has_error and b"CGEN_STORAGE" in text:
        # Header-defined declaration and initializer lists occupy no source statements.
        buffer = bytearray(text)
        for macro in QueryCursor(_HEADER_MACROS).captures(root).get("macro", ()):
            buffer[macro.start_byte : macro.end_byte] = b" " * len(macro.text)
        root = parser.parse(bytes(buffer)).root_node
    if root.has_error:
        raise ValueError("invalid generated C syntax")
    return root


def guard_lines(source: str) -> set[int]:
    """Physical source lines of if statements with an arm starting in a trap."""
    branches = QueryCursor(_IF).captures(_parse(source)).get("branch", ())
    return {node.start_point.row + 1 for node in branches if _guard(node)}


def _flow(body, labels, counts, uses):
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

    def dominates(v, u):
        return order[v] <= order[u] < order[v] + size[v]

    back = {(u, v) for u, v in graph.edges if dominates(v, u)}
    uses.rejoins(graph, back, dominates)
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


def _uncast(node):
    node = _unwrap(node)
    while node.type == "cast_expression":
        node = _unwrap(_field(node, "value"))
    return node


def _packed(node):
    """Byte operands of a high-byte shift combined with a low byte."""
    node = _uncast(node)
    if node.type == "binary_expression" and _operator(node) in (b"|", b"+"):
        left, right = (_uncast(_field(node, k)) for k in ("left", "right"))
        for high, low in ((left, right), (right, left)):
            if _operator(high) == b"<<" and _integer(_field(high, "right")) == 8:
                return low, _uncast(_field(high, "left"))
    return None


def _packer(fn):
    """Recognize two-byte assembly helpers independently of identifier spelling."""
    body = [c for c in _field(fn, "body").named_children if c.type != "comment"]
    params = _field(_field(fn, "declarator"), "parameters").named_children
    if len(body) != 1 or body[0].type != "return_statement" or not body[0].named_child_count:
        return None
    if (
        len(params) == 2
        and _field(fn, "type").text == b"uint16_t"
        and all(_field(p, "declarator") and _field(p, "type").text == b"uint8_t" for p in params)
        and (parts := _packed(body[0].named_children[0]))
    ):
        names = [_field(p, "declarator").text for p in params]
        if {p.text for p in parts} == set(names):
            return tuple(names.index(p.text) for p in parts)
    return None


def _symbol(node, scope):
    node = _unwrap(node)
    return scope.get(node.text) if node.type == "identifier" else None


def _statement(node):
    while not node.type.endswith("_statement") and node.type != "declaration":
        node = node.parent
    return node


class _Uses:
    """Typed local accesses, with identities keyed by declaration to distinguish shadowing."""

    def __init__(self, counts, returns, packers, caller, calls):
        self.counts = counts
        self.returns = returns
        self.packers = packers
        self.caller = caller
        self.calls = calls
        self.types = {}
        self.temps = Counter()
        self.writes = defaultdict(set)
        self.parts = defaultdict(list)
        self.additions = defaultdict(set)
        self.comparisons = defaultdict(list)
        self.joins = defaultdict(Counter)

    def declare(self, node, decl, scope):
        if decl.type == "identifier":
            scope[decl.text] = decl
            self.types[decl] = _field(node, "type").text
            if node.type == "declaration":
                self.counts["word_locals"] += self.types[decl] == b"uint16_t"
                anonymous = _anonymous(decl.text)
                self.counts["anonymous_locals"] += anonymous
                self.counts["register_locals"] += _register(decl.text)
                self.counts["named_loads"] += decl.text.startswith(b"mlir_load_") and not anonymous
                self.temps[decl] = 0
            else:
                self.counts["anonymous_parameters"] += _anonymous(decl.text)

    def typeof(self, node, scope):
        node = _unwrap(node)
        if node.type == "cast_expression":
            return _field(node, "type").text
        if node.type == "call_expression":
            return self.returns.get(_field(node, "function").text)
        return self.types.get(_symbol(node, scope))

    def assign(self, node, scope):
        if node.type == "init_declarator":
            lhs, rhs = _field(node, "declarator"), _field(node, "value")
        elif node.type == "update_expression":
            lhs, rhs = _field(node, "argument"), None
        else:
            lhs = _field(node, "left")
            rhs = _field(node, "right") if _operator(node) == b"=" else None
        target = _symbol(lhs, scope)
        if not target:
            return
        if target in self.temps:
            self.temps[target] += 1
        stmt = _statement(node)
        self.writes[stmt].add(target)
        if not rhs or node.parent != stmt:
            return
        value = _unwrap(rhs)
        if value.type == "cast_expression" and _field(value, "type").text == self.types[target]:
            value = _unwrap(_field(value, "value"))
        if _operator(value) == b"+" and self.types[target] in (b"uint8_t", b"uint16_t"):
            for side in ("left", "right"):
                operand = _unwrap(_field(value, side))
                if (
                    operand.type == "cast_expression"
                    and _field(operand, "type").text == b"unsigned"
                ):
                    operand = _field(operand, "value")
                symbol = _symbol(operand, scope)
                if symbol != target and self.types.get(symbol) == self.types[target]:
                    self.additions[stmt].add((target, symbol))
        if self.types[target] != b"uint8_t":
            return
        value = _uncast(rhs)
        mask = _integer(_field(value, "right")) if _operator(value) == b"&" else None
        if mask is not None:
            value = _uncast(_field(value, "left"))
        high = _operator(value) == b">>" and _integer(_field(value, "right")) == 8
        if high:
            value = _uncast(_field(value, "left"))
        if mask is not None and not (mask == 255 or (high and 0 < mask < 255)):
            return
        word = _symbol(value, scope)
        if self.types.get(word) == b"uint16_t":
            self.parts[stmt].append((word, high, target, mask not in (None, 255)))

    def join(self, node, parts, scope):
        self.counts["word_joins"] += 1
        pair = tuple(_symbol(p, scope) for p in parts)
        if all(self.types.get(p) == b"uint8_t" for p in pair):
            self.joins[pair][_statement(node)] += 1

    def rejoins(self, graph, back, dominates):
        """Pair complementary stores in straight-line code, then follow unmodified lanes."""
        if not self.parts and not self.comparisons:
            return
        splits = defaultdict(set)
        for start in graph:
            if graph.in_degree(start) == 1:
                pred = next(iter(graph.pred[start]))
                if graph.out_degree(pred) == 1 and (pred, start) not in back:
                    continue
            pending = {}
            sums = set()
            stmt = start
            while True:
                for pair in self.comparisons.get(stmt, ()):
                    if pair in sums:
                        width = "word" if self.types[pair[0]] == b"uint16_t" else "byte"
                        self.counts[width + "_carry_tests"] += 1
                changed = self.writes.get(stmt)
                if changed:
                    sums = {pair for pair in sums if changed.isdisjoint(pair)}
                    sums.update(self.additions.get(stmt, ()))
                    pending = {
                        w: p for w, p in pending.items() if w not in changed and p[1] not in changed
                    }
                for word, high, lane, masked in self.parts.get(stmt, ()):
                    prev = pending.pop(word, None)
                    if prev and prev[0] != high and prev[1] != lane:
                        pair = (prev[1], lane) if high else (lane, prev[1])
                        splits[pair].add(stmt)
                        self.counts["word_splits"] += 1
                        self.counts["masked_word_splits"] += masked or prev[2]
                    else:
                        pending[word] = high, lane, masked
                if graph.out_degree(stmt) != 1:
                    break
                child = next(iter(graph[stmt]))
                if graph.in_degree(child) != 1 or (stmt, child) in back:
                    break
                stmt = child
        for pair in splits.keys() & self.joins.keys():
            reached, carried = set(), set()
            for split in splits[pair]:
                todo = [(split, False)]
                visited = set()
                while todo:
                    src, loop = todo.pop()
                    if (src, loop) in visited:
                        continue
                    visited.add((src, loop))
                    for dst in graph[src]:
                        crossed = loop or ((src, dst) in back and dominates(dst, split))
                        reached.add(dst)
                        if crossed:
                            carried.add(dst)
                        if dst not in self.writes or self.writes[dst].isdisjoint(pair):
                            todo.append((dst, crossed))
            for stmt, n in self.joins[pair].items():
                self.counts["word_rejoins"] += n * (stmt in reached)
                self.counts["loop_word_rejoins"] += n * (stmt in carried)


def _io(node, callee, counts, addresses):
    key = callee.decode() + "s"
    counts[key] += 1
    arg = _field(node, "arguments").named_children[0]
    counts["io_addresses"] += 1
    address = _unwrap(arg)
    counts["indexed_io_addresses"] += (
        address.type == "call_expression" and _field(address, "function").text in addresses
    )
    stack, size, named = [arg], 0, False
    while stack:
        term = stack.pop()
        if term.type == "identifier" and term.text in addresses:
            named = True
        size += term.type.endswith("_expression") and term.type != "parenthesized_expression"
        stack.extend(term.named_children)
    counts["named_" + key] += named
    counts["io_address_ops"] += size
    counts["max_io_address_ops"] = max(counts["max_io_address_ops"], size)
    if callee == b"io_read":
        parent = node.parent
        while parent.type == "parenthesized_expression":
            parent = parent.parent
        counts["discarded_io_reads"] += parent.type == "expression_statement" or (
            parent.type == "cast_expression" and _field(parent, "type").text == b"void"
        )


def _expression(node, counts, addresses, uses, scope):
    """Count the operators used by the emitter's unsigned arithmetic."""
    counts["expressions"] += 1
    if node.type == "cast_expression":
        counts["casts"] += 1
        typ = _field(node, "type").text
        counts["byte_casts"] += typ == b"uint8_t"
        counts["word_casts"] += typ == b"uint16_t"
        counts["redundant_casts"] += uses.typeof(_field(node, "value"), scope) == typ
    elif node.type == "call_expression":
        callee = _field(node, "function").text
        uses.calls[callee][uses.caller] += 1
        if callee in _IO:
            _io(node, callee, counts, addresses)
        named = callee == b"word_join" or callee.startswith(b"word_join_")
        counts["word_join_calls"] += named
        if named or callee in uses.packers:
            args = _field(node, "arguments").named_children
            if len(args) == 2:
                uses.join(node, [args[i] for i in uses.packers.get(callee, (0, 1))], scope)
    elif node.type == "update_expression":
        counts["updates"] += 1
    elif node.type == "field_expression":
        name = _field(node, "field").text
        counts["field_accesses"] += 1
        counts["named_field_accesses"] += not (_raw(name) or _plain_field(name))
    elif node.type == "subscript_expression":
        base = _unwrap(_field(node, "argument"))
        name = (_field(base, "field") or base).text
        counts["array_accesses"] += 1
        counts["generic_array_accesses"] += _raw(name)
        counts["io_data_accesses"] += name.startswith(b"io_data_")
        index = _unwrap(_field(node, "index"))
        if index.type == "cast_expression":
            counts["wrapped_indices"] += _field(index, "type").text in (b"uint8_t", b"uint16_t")
    elif node.type == "conditional_expression":
        counts["ternaries"] += 1
        counts["cyclomatic"] += 1
    elif node.type in ("binary_expression", "assignment_expression"):
        op = _operator(node)
        lhs, rhs = _unwrap(_field(node, "left")), _unwrap(_field(node, "right"))
        right = _integer(rhs)
        if op in (b"<", b">"):
            a, b = _symbol(lhs, scope), _symbol(rhs, scope)
            if a and b:
                uses.comparisons[_statement(node)].append((a, b) if op == b"<" else (b, a))
        if op in (b"+", b"-", b"*", b"+=", b"-=", b"*="):
            counts["word_arithmetic"] += any(
                uses.typeof(x, scope) == b"uint16_t"
                or uses.typeof(_uncast(x), scope) == b"uint16_t"
                for x in (lhs, rhs)
            )
        if op in (b"+", b"|") and uses.caller not in uses.packers and (parts := _packed(node)):
            if all(uses.typeof(p, scope) == b"uint8_t" for p in parts):
                uses.join(node, parts, scope)
        if op in (b"&", b"&="):
            counts["masks"] += 1
            counts["bit_tests"] += right is not None and right > 0 and right.bit_count() == 1
            mask = _MASK.get(uses.typeof(lhs, scope))
            if _operator(lhs) == b"&":
                mask = _integer(_field(lhs, "right"))
            counts["redundant_masks"] += (
                mask is not None and right is not None and mask & right == mask
            )
        elif (op, right) in ((b"!=", 0), (b"==", 1)):
            parent = node.parent
            while parent.type == "parenthesized_expression":
                parent = parent.parent
            boolean = uses.typeof(lhs, scope) == b"bool" or _operator(lhs) in (
                b"==",
                b"!=",
                b"<",
                b">",
                b"<=",
                b">=",
                b"!",
                b"&&",
                b"||",
            )
            counts["redundant_flag_tests"] += boolean or (
                right == 0
                and (
                    (
                        parent.type != "switch_statement"
                        and _unwrap(_field(parent, "condition")) == node
                    )
                    or _operator(parent) in (b"!", b"&&", b"||")
                )
            )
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


def _shift_update(node, scope):
    """A shift assigned back to its scalar operand inside a structured loop."""
    target = _symbol(_field(node, "left"), scope)
    if not target:
        return False
    if _operator(node) in (b">>=", b"<<="):
        return True
    value = _uncast(_field(node, "right"))
    return (
        _operator(node) == b"="
        and _operator(value) in (b">>", b"<<")
        and _symbol(_uncast(_field(value, "left")), scope) == target
    )


def _function(fn, counts, seen, addresses, uses):
    params = _field(_field(fn, "declarator"), "parameters")
    names, scope = {}, {}
    for param in params.named_children:
        decl = _field(param, "declarator")
        if decl:
            names[decl.text] = len(names)
            uses.declare(param, decl, scope)
    counts["parameters"] = len(names)
    counts["cyclomatic"] = 1
    body = _field(fn, "body")
    labels, dispatch = {}, set()
    tokens, shape, blocks = [], [], []
    pending = [(body, 0, 0, None, scope)]
    while pending:
        node, depth, expr, active, scope = pending.pop()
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
            if kind in ("identifier", "field_identifier"):
                counts["identifier_bytes"] += len(text)
            tokens.append(text)
            blocks.append(text)
            shape.append(None if kind == "number_literal" else names.get(text, text))
            continue
        if kind in ("compound_statement", "for_statement"):
            scope = scope.copy()
        if kind == "compound_statement":
            if node != body:
                pending.append((len(blocks), 0, 0, None, scope))
        elif kind == "declaration":
            for decl in node.children_by_field_name("declarator"):
                var = _field(decl, "declarator") if decl.type == "init_declarator" else decl
                names[var.text] = len(names)
                uses.declare(node, var, scope)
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
        if kind in ("assignment_expression", "init_declarator", "update_expression"):
            uses.assign(node, scope)
            if active and kind == "assignment_expression":
                counts["in_place_loop_shifts"] += _shift_update(node, scope)
        if kind.endswith("_expression") and kind != "parenthesized_expression":
            _expression(node, counts, addresses, uses, scope)
            expr += 1
            counts["max_expression_depth"] = max(counts["max_expression_depth"], expr)
        pending.extend((c, depth, expr, active, scope) for c in reversed(node.children))
    counts["body_tokens"] = len(tokens)
    counts["temporaries"] = len(uses.temps)
    counts["temp_definitions"] = uses.temps.total()
    counts["reused_temporaries"] = sum(n > 1 for n in uses.temps.values())
    counts["temp_redefinitions"] = sum(max(n - 1, 0) for n in uses.temps.values())
    counts["max_temp_definitions"] = max(uses.temps.values(), default=0)
    counts["switch_loops"] = len(dispatch)
    counts["duplicate_functions"] = _repeated(seen, "body", tokens)
    counts["specialized_functions"] = _repeated(seen, "shape", shape)
    if labels or counts["loops"] or uses.parts or (uses.additions and uses.comparisons):
        _flow(body, labels, counts, uses)


def _repeated(seen, kind, seq):
    key = (kind, tuple(seq))
    if key in seen:
        return 1
    seen[key] = len(seen)
    return 0


def _direct_names(root, storage):
    """Resolve whole-object aliases, retaining physical names for bare accesses."""
    objects = {}
    for name, row in storage.items():
        if row["kind"] != "struct":
            owner = row["backing"]
            target = name if owner == name else f"{owner}.{name}"
            objects[target.encode()] = name
    names = {name: name for name in objects.values()}
    for macro in root.named_children:
        if macro.type != "preproc_def" or not (value := _field(macro, "value")):
            continue
        name = objects.get(value.text.strip(b" ()\t"))
        if name is not None:
            alias = _field(macro, "name").text.decode()
            if names[name] == name or _anonymous(names[name].encode()):
                names[name] = alias
    return names


def scalar_global_names(root, storage):
    """Resolve direct EmitC aliases for writable byte objects in one inventory layout."""
    return {
        key: name
        for key, name in _direct_names(root, storage).items()
        if storage[key]["mutable"] and storage[key]["bytes"] == 1
    }


def smc_names(root, storage, fetches):
    """Map each stored copy of a modified instruction byte to its visible object name."""
    if not fetches:
        return {}
    targets = sorted(fetches)
    copies = {}
    for key, name in _direct_names(root, storage).items():
        row = storage[key]
        start = row["address"]
        if start is None:
            continue
        if "addresses" in row:
            points = set(row["addresses"]).intersection(fetches)
        else:
            runs = row.get("runs", ((start, start + row["bytes"]),))
            points = (
                a
                for lo, stop in runs
                for a in targets[bisect_left(targets, lo) : bisect_left(targets, stop)]
            )
        for a in points:
            if "access_runs" in row and not any(lo <= a < stop for lo, stop in row["access_runs"]):
                continue
            if not any(lo <= a <= hi for lo, hi in row.get("padding", ())):
                copies[key, a] = name
    return copies


def _smc_counts(copies, storage, fetches):
    scalar = {k for k in copies if storage[k[0]]["bytes"] == 1}
    unresolved = {k for k, name in copies.items() if _anonymous(name.encode())}
    return {
        "stored_smc_bytes": len(copies),
        "scalar_smc_bytes": len(scalar),
        "unresolved_smc_bytes": len(unresolved),
        "unresolved_scalar_smc_bytes": len(unresolved & scalar),
        "unrepresented_smc_bytes": len(set(fetches) - {a for _, a in copies}),
    }


def _global_counts(names):
    unresolved = [s for s in names.values() if _anonymous(s.encode())]
    return {
        "scalar_globals": len(names),
        "unresolved_scalar_globals": len(unresolved),
        "address_only_globals": sum(s.startswith("global_") for s in unresolved),
    }


def analyze(source: str, *, storage=None, fetches=None) -> dict[str, int]:
    """Count C structure, inventory names and certificate-backed SMC storage."""
    root = _parse(source)
    addresses = {
        _field(node, "name").text
        for node in root.named_children
        if node.type in ("preproc_def", "preproc_function_def")
        and _field(node, "value")
        and _field(node, "value").text.lstrip(b" (\t").startswith((b"0x", b"0X"))
    }
    totals, seen = Counter(dict.fromkeys(_COUNTERS, 0)), {}
    totals["source_bytes"] = root.end_byte
    if storage is not None:
        totals.update(_global_counts(scalar_global_names(root, storage)))
        if fetches is not None:
            totals.update(_smc_counts(smc_names(root, storage, fetches), storage, fetches))
    for macro in root.named_children:
        if macro.type == "preproc_def" and (value := _field(macro, "value")):
            if value.text.lstrip(b" (\t").startswith(b"mlir_state."):
                totals["state_views"] += 1
                totals["anonymous_state_views"] += _anonymous(_field(macro, "name").text)
    functions = {
        _field(_field(fn, "declarator"), "declarator").text: fn
        for fn in root.named_children
        if fn.type == "function_definition"
    }
    helpers = {
        name
        for name, fn in functions.items()
        if any(
            c.type == "storage_class_specifier" and c.text == b"static" for c in fn.named_children
        )
    }
    returns = {name: _field(fn, "type").text for name, fn in functions.items()}
    packers = {name: parts for name, fn in functions.items() if (parts := _packer(fn))}
    calls = defaultdict(Counter)
    for caller, fn in functions.items():
        counts = Counter(functions=1, function_bytes=fn.end_byte - fn.start_byte)
        _function(fn, counts, seen, addresses, _Uses(counts, returns, packers, caller, calls))
        for name in ("parameters", "statements", "locals", "cyclomatic"):
            counts["max_" + name] = counts[name]
        for key, value in counts.items():
            totals[key] = max(totals[key], value) if key.startswith("max_") else totals[key] + value
    totals["ordered_word_write_calls"] = sum(
        calls[name].total()
        for name in helpers
        if calls[b"io_write"][name] == 2
        and _ordered(name)
        and any(
            _field(param, "type").text == b"uint16_t"
            for param in _field(_field(functions[name], "declarator"), "parameters").named_children
            if param.type == "parameter_declaration"
        )
    )
    totals["helper_functions"] = len(helpers)
    totals["single_caller_helpers"] = sum(len(calls[name]) == 1 for name in helpers)
    totals["single_call_helpers"] = sum(calls[name].total() == 1 for name in helpers)
    return {"c_" + k: v for k, v in totals.items()}
