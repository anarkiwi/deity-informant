"""The lift's ``info`` as JSON (docs/folds.md, *Info on disk*): every value JSON can hold, sets
and tuples as lists (sets sorted), mapping keys as strings, arrays as lists."""

import dataclasses
import json
import pathlib

import numpy as np

SCHEMA = 1


def _key(k):
    if isinstance(k, (tuple, list)):
        return ",".join(str(_key(x)) for x in k)
    return k if isinstance(k, str) else str(int(k) if isinstance(k, np.integer) else k)


def plain(v):
    """``v`` as values JSON holds."""
    if isinstance(v, dict):
        return {_key(k): plain(x) for k, x in v.items()}
    if isinstance(v, (set, frozenset)):
        got = [plain(x) for x in v]
        try:
            return sorted(got)
        except TypeError:
            return sorted(got, key=json.dumps)
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, np.ndarray):
        return v.tolist()
    if isinstance(v, np.generic):
        return v.item()
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return {"type": type(v).__name__, **plain(dataclasses.asdict(v))}
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def info_json(info):
    """The lift's ``info`` (:func:`deity_informant.cgen.translate`) as JSON values, with
    ``"schema"``."""
    return {"schema": SCHEMA, **plain(info)}


def write(info, path):
    """Write :func:`info_json` of ``info`` to ``path``."""
    pathlib.Path(path).write_text(json.dumps(info_json(info)), encoding="utf-8")
