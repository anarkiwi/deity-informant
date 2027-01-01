"""Generated C read by tree-sitter, for the tools that measure it."""

import tree_sitter_c
from tree_sitter import Language, Parser

_C = Language(tree_sitter_c.language())


def parse(source):
    """The root node of C ``source``."""
    return Parser(_C).parse(source.encode()).root_node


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
