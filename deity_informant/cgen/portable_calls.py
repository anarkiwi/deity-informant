"""Trace payloads through direct calls with symbolic summaries of each return."""

from collections import defaultdict, deque


class Contributors:
    """Find (load, role) pairs for sinks in one fixed module.

    inputs(fn, value, role) yields local (operand, role) dependencies,
    including modeled external calls. Roles must come from a finite set.
    """

    def __init__(self, mod, inputs):
        self.mod = mod
        self.inputs = inputs
        self.params = {
            (fn, value): i for fn in mod.funcs for i, (value, _) in enumerate(fn.blocks[0].args)
        }
        self.columns = {}
        self.memo = {}

    def _step(self, fn, value, role, symbolic, link):
        """Link dependencies or return a load or symbolic formal position."""
        if value in fn.arg_src:
            for branch, i, _ in fn.arg_src[value]:
                link((fn, branch.args[i], role, symbolic))
        elif (fn, value) in self.params:
            i = self.params[fn, value]
            if symbolic:
                return i, role
            for caller, call in self.mod.sites[fn.name]:
                link((caller, call.args[i], role, False))
        elif op := fn.defs.get(value):
            if op.name == "memref.load":
                return op, role
            if op.name == "func.call" and (target := self.mod.by_name.get(op.prop("callee")[1:])):
                if target not in self.columns:
                    self.columns[target] = target.return_columns()
                if columns := self.columns[target]:
                    for result in columns[op.res.index(value)]:
                        link((target, result, role, True), op)
            else:
                for arg, kind in self.inputs(fn, value, role):
                    link((fn, arg, kind, symbolic))
        return None

    def __call__(self, fn, value):
        """Propagate each discovered leaf once per edge, including recursive calls."""
        root = (fn, value, "source", False)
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
                caller, _, _, symbolic = current
                link((caller, site.args[origin], kind, symbolic))
            elif leaf not in self.memo[current]:
                self.memo[current].add(leaf)
                pending.extend((user, call, leaf) for user, call in users[current])
        return self.memo[root]
