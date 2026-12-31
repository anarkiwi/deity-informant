"""Resolve storage contributors to optimized MLIR payloads."""

from .provenance import Provenance


class Contributors(Provenance):
    """Find (load, role) pairs for sinks using finite local operand roles."""

    def __init__(self, mod, inputs):
        super().__init__(mod.funcs)
        self.inputs = inputs

    def _local(self, name, value, role, symbolic, link):
        fn = self.funcs[name]
        if op := fn.defs.get(value):
            if op.name == "memref.load":
                return op, role
            for arg, kind in self.inputs(fn, value, role):
                link((name, arg, kind, symbolic))
        return None

    def __call__(self, fn, value):
        return self.trace(fn.name, value)
