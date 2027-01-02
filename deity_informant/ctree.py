"""Generated C read by tree-sitter, for the tools that measure it."""

from collections import Counter

import tree_sitter_c
from tree_sitter import Language, Parser, Query, QueryCursor

C = Language(tree_sitter_c.language())


def parse(source):
    """The root node of C ``source``."""
    return Parser(C).parse(source.encode()).root_node


def walk(node):
    """``node`` and all its descendants in source order."""
    todo = [node]
    while todo:
        node = todo.pop()
        yield node
        todo += reversed(node.children)


def text(node, name=None):
    """The source of ``node`` or of its field ``name``, "" without one."""
    node = node.child_by_field_name(name) if name else node
    return node.text.decode() if node else ""


def declared(node):
    """The name a declaration or definition gives its (first) declarator."""
    while inner := node.child_by_field_name("declarator"):
        node = inner
    return text(node)


def functions(root):
    """``{name: node}`` of the functions defined in ``root``, in order."""
    found = (n for n in walk(root) if n.type == "function_definition")
    return {declared(n): n for n in found}


def line(node):
    """The number of the first line of ``node``, from 1."""
    return node.start_point.row + 1


def unwrap(node):
    while node and node.type == "parenthesized_expression":
        node = node.named_children[0]
    return node


def integer(node):
    node = unwrap(node)
    if node and node.type == "number_literal":
        digits = node.text.rstrip(b"uUlL")
        return int(digits, 8 if digits.startswith(b"0") and digits.isdigit() else 0)
    return None


_FLOW = Query(
    C,
    """
(function_definition) @functions
(goto_statement) @gotos
(if_statement) @ifs
(switch_statement) @switches
[(for_statement) (while_statement) (do_statement)] @loops
""",
)


def control(root):
    """Control constructs in a unit or function, excluding single-pass do blocks."""
    nodes = QueryCursor(_FLOW).captures(root)
    counts = Counter({name: len(group) for name, group in nodes.items()})
    counts["loops"] -= sum(
        n.type == "do_statement" and integer(n.child_by_field_name("condition")) == 0
        for n in nodes.get("loops", ())
    )
    return counts
