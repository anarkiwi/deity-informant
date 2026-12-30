"""Provide stack space for recursive SSA traversal."""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

#: The stack and recursion limit :func:`deep` runs SSA traversal under: it recurses once per
#: level of the dominator tree, which a long chain of branches makes deep.
STACK, DEPTH = 1 << 28, 100_000


def deep(fn, *args, **kw):
    """``fn(*args, **kw)`` on a thread of a :data:`STACK`-byte stack under a recursion limit of at
    least :data:`DEPTH`."""
    limit, stack = sys.getrecursionlimit(), threading.stack_size()
    sys.setrecursionlimit(max(limit, DEPTH))
    threading.stack_size(STACK)
    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(copy_context().run, fn, *args, **kw).result()
    finally:
        threading.stack_size(stack)
        sys.setrecursionlimit(limit)
