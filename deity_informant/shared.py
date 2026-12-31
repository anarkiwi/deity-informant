"""Build and unload C translation units for replay."""

import _ctypes
import ctypes
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


def fresh(out):
    """A new file named after ``out`` in its directory: the dynamic loader hands back the
    library it already loaded from a path, whatever the file there holds now."""
    out = Path(out)
    fd, path = tempfile.mkstemp(prefix=f"{out.stem}-", suffix=out.suffix, dir=out.parent)
    os.close(fd)
    return Path(path)


#: The compiler flags of :func:`build`.
CFLAGS = ("-std=c99", "-O2", "-Wall", "-Wextra", "-Werror", "-shared", "-fPIC")


def build(src, out, flags=CFLAGS):
    """Compile one or more translation units and load a fresh shared library."""
    out = fresh(out)
    srcs = [str(x) for x in (src if isinstance(src, list) else [src])]
    subprocess.run(["gcc", *flags, "-o", str(out), *srcs], timeout=120, check=True)
    return ctypes.CDLL(str(out))


@contextmanager
def library(src, out, flags=CFLAGS):
    """Keep a generated library mapped only while its functions and data are in use."""
    lib = build(src, out, flags)
    try:
        yield lib
    finally:
        _ctypes.dlclose(lib._handle)  # pylint: disable=protected-access
