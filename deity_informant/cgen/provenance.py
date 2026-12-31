"""Trace payloads through direct calls with symbolic summaries of each return."""

from collections import defaultdict, deque
from dataclasses import replace

from . import mlir


def _reachable(blocks):
    """Follow only executable edges. The DI trap ABI cannot return to its caller."""
    by_name = {block.name: block for block in blocks}
    seen = {}
    todo = [blocks[0]]
    while todo:
        block = todo.pop()
        if block in seen:
            continue
        seen[block] = block
        for i, op in enumerate(block.ops):
            if op.name == "func.call" and op.prop("callee") == "@trap":
                seen[block] = replace(block, ops=block.ops[: i + 1])
                break
        todo.extend(by_name[s] for s in seen[block].ops[-1].succs)
    return [seen[b] for b in blocks if b in seen]


class Provenance:
    """Trace symbolic parameters and concrete leaves over a fixed SSA module."""

    def __init__(self, funcs=()):
        self.funcs = {}
        self.calls = defaultdict(list)
        self.returns = defaultdict(list)
        self.params = {}
        self.branches = set()
        self.memo = {}
        for fn in funcs:
            self.index(fn.name, fn.blocks, fn)

    def index(self, name, blocks, fn=None):
        """Index only executable edges, retaining the original optimizer operations."""
        live = _reachable(blocks)
        self.funcs[name] = fn if fn is not None else mlir.Values(live)
        for i, (value, _) in enumerate(blocks[0].args):
            self.params[name, value] = i
        for block in live:
            self.branches.add(block.ops[-1])
            for op in block.ops:
                if op.name == "func.call":
                    self.calls[op.prop("callee")[1:]].append((name, op))
                elif op.name == "func.return":
                    self.returns[name].append(op)

    def _local(self, name, value, role, symbolic, link):
        """Treat all local definitions as non-parameter leaves unless specialized."""
        return None, role

    def _step(self, name, value, role, symbolic, link):
        """Substitute a formal only at the call supplying its actual argument."""
        fn = self.funcs[name]
        if value in fn.arg_src:
            for branch, i, _ in fn.arg_src[value]:
                if branch in self.branches:
                    link((name, branch.args[i], role, symbolic))
        elif (name, value) in self.params and symbolic:
            return self.params[name, value], role
        elif (name, value) in self.params and self.calls[name] and self.follow(name):
            i = self.params[name, value]
            for caller, call in self.calls[name]:
                link((caller, call.args[i], role, False))
        elif (op := fn.defining(value, "func.call")) and (
            target := op.prop("callee")[1:]
        ) in self.funcs:
            i = op.res.index(value)
            for ret in self.returns[target]:
                link((target, ret.args[i], role, True), op)
        else:
            return self._local(name, value, role, symbolic, link)
        return None

    def follow(self, name):
        """Whether callers can supply an open parameter at a sink."""
        return True

    def trace(self, name, value, *, symbolic=False):
        """Propagate each discovered leaf once per edge, including recursive calls."""
        root = (name, value, "source", symbolic)
        if root in self.memo:
            return self.memo[root]
        self.memo[root] = set()
        users = defaultdict(set)
        pending = deque([(root, None, None)])

        def link(source, site=None):
            edge = current, site
            if edge in users[source]:
                return
            users[source].add(edge)
            if source in self.memo:
                pending.extend((current, site, item) for item in self.memo[source])
            else:
                self.memo[source] = set()
                pending.append((source, None, None))

        while pending:
            current, site, leaf = pending.popleft()
            if leaf is None:
                leaf = self._step(*current, link)
                if leaf is None:
                    continue
            origin, kind = leaf
            if site is not None and isinstance(origin, int):
                caller, _, _, mode = current
                link((caller, site.args[origin], kind, mode))
            elif leaf not in self.memo[current]:
                self.memo[current].add(leaf)
                pending.extend((user, call, leaf) for user, call in users[current])
        return self.memo[root]
