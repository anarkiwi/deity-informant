"""Private compiler fixtures for auditing the gap between MLIR and C emission."""

import hashlib

from pycparser import c_ast

from . import cnodes as cn, infojson, mlirprofile

_NODES = {
    name: cls
    for name, cls in vars(c_ast).items()
    if isinstance(cls, type) and issubclass(cls, c_ast.Node) and cls is not c_ast.Node
}


def _encode(value):
    """Project only syntax and source markers, without retaining live analysis objects."""
    if isinstance(value, c_ast.Node):
        fields = {
            key: _encode(getattr(value, key))
            for key in value.__slots__
            if key not in ("coord", "__weakref__")
        }
        marker = cn.rec_of(value)
        return {
            "node": type(value).__name__,
            "fields": fields,
            "markers": None if marker is None else [marker, value.coord.inner],
        }
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    return value


def _decode(value):
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    cls = _NODES.get(value["node"])
    if cls is None:
        raise ValueError("unsupported C node")
    node = cls(**{k: _decode(v) for k, v in value["fields"].items()})
    if value["markers"] is not None:
        cn.prov(node).rec, node.coord.inner = value["markers"]
    return node


def capture(files, headers, records, lines):
    """Snapshot syntax, resolved runtime sections and headers before formatting."""
    return {
        "schema": 1,
        "files": [[name, _encode(parts)] for name, parts in sorted(files.items())],
        "headers": [[key, value] for key, value in headers.items()],
        "records": [row[0] for row in records],
        "lines": None if lines is None else {str(k): list(v) for k, v in lines.items()},
    }


def render(data):
    """Regenerate all compilation units and state headers without lifting or analysis."""
    if data.get("schema") != 1:
        raise ValueError("unsupported emission fixture")
    records = [(kind,) for kind in data["records"]]
    line = None if data["lines"] is None else lambda j: data["lines"][str(j)]
    files = {}
    for name, parts in data["files"]:
        nodes = [tuple(p) if isinstance(p, list) else _decode(p) for p in parts]
        files[name] = cn.render(nodes, records, line)[0]
    headers = {key: cn.format_h(value) for key, value in data["headers"]}
    return files[None] if None in files else files, headers


def evidence(profile, plan, fixture, modules):
    """Pair the optimizer and printer inputs for offline diagnostics."""
    return {
        "optimizer": profile.plain(),
        "storage_plan": infojson.plain(plan),
        "printer": fixture,
        "portable": infojson.plain(modules),
    }


def verify(data, accesses):
    """Check each initial access belongs to the recorded optimizer module."""
    module = data["optimizer"]
    mlirprofile.verify(module)
    if "portable" in data:
        states = data["portable"]
        if [m["state"] for m in states] != [k for k, _ in data["printer"]["headers"]]:
            raise ValueError("portable state mismatch")
        for state in states:
            if hashlib.sha256(state["module"].encode()).hexdigest() != state["sha256"]:
                raise ValueError("portable module differs")
    names = {op["id"]: op["name"] for op in module["operations"]}
    seen = set()
    for row in accesses:
        key = row["operation"]
        if key in seen or names.get(key) != row["opcode"]:
            raise ValueError("invalid optimizer access identity")
        seen.add(key)
