"""Direct-call data flow from storage to payloads in optimized MLIR."""

from test_cgen import fixture_prefix, pytestmark  # noqa: F401  pylint: disable=unused-import
from deity_informant_analysis import masks
from deity_informant.cgen import mlir, optimizer, portable_calls, portable_operands, regions


def _module(prefix, helpers, body):
    source = f"""
    func.func private @sink(i8)
    {helpers}
    func.func @entry(%m: memref<3xi8>, %flag: i1, %unknown: i8) {{
      %i = arith.constant 0 : index
      %j = arith.constant 1 : index
      %k = arith.constant 2 : index
      %x = memref.load %m[%i] : memref<3xi8>
      %y = memref.load %m[%j] : memref<3xi8>
      %z = memref.load %m[%k] : memref<3xi8>
      {body}
      return
    }}
    """
    top = mlir.parse(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], source))
    mem = regions.Memory(bytes(65536), masks.mask(size=65536), [], (0, 3))
    mod = optimizer.Module(top, mem)
    mod.calls()
    return mod


def _inputs(fn, value, role):
    op = fn.defs[value]
    if op.prop("callee") == "@wrap":
        yield op.args[0], role
    else:
        yield from portable_operands._inputs(fn, value, role)


def _sinks(fn, contributors):
    return [contributors(fn, op.args[0]) for op in fn.walk() if op.prop("callee") == "@sink"]


def _loads(fn):
    return [op for op in fn.walk() if op.name == "memref.load"]


def test_result_position_and_call_site(prefix):
    mod = _module(
        prefix,
        """
        func.func private @wrap(i8) -> i8
        func.func private @pair(%a: i8, %b: i8) -> (i8, i8) {
          %delta = arith.subi %b, %a : i8
          call @sink(%b) : (i8) -> ()
          return %b, %delta : i8, i8
        }
        func.func private @relay(%a: i8, %b: i8) -> (i8, i8) {
          %u, %v = call @pair(%b, %a) : (i8, i8) -> (i8, i8)
          return %v, %u : i8, i8
        }
        """,
        """
        %p, %q = call @relay(%x, %y) : (i8, i8) -> (i8, i8)
        %r, %s = call @relay(%z, %unknown) : (i8, i8) -> (i8, i8)
        %w = call @wrap(%q) : (i8) -> i8
        call @sink(%p) : (i8) -> ()
        call @sink(%w) : (i8) -> ()
        call @sink(%r) : (i8) -> ()
        call @sink(%s) : (i8) -> ()
        """,
    )
    trace = portable_calls.Contributors(mod, _inputs)
    entry = mod.by_name["entry"]
    x, y, z = _loads(entry)
    assert _sinks(entry, trace) == [
        {(x, "minuend"), (y, "subtrahend")},
        {(x, "source")},
        {(z, "minuend")},
        {(z, "source")},
    ]
    assert _sinks(mod.by_name["pair"], trace) == [{(x, "source"), (z, "source")}]


def test_recursive_permutation_and_internal_load(prefix):
    mod = _module(
        prefix,
        """
        func.func private @rec(%a: i8, %b: i8, %flag: i1, %m: memref<3xi8>) -> (i8, i8) {
          %j = arith.constant 1 : index
          %v = memref.load %m[%j] : memref<3xi8>
          cf.cond_br %flag, ^again, ^done(%a: i8)
        ^again:
          %p, %q = call @rec(%b, %a, %flag, %m) : (i8, i8, i1, memref<3xi8>) -> (i8, i8)
          cf.br ^done(%p: i8)
        ^done(%t: i8):
          return %t, %v : i8, i8
        }
        """,
        """
        %p, %q = call @rec(%x, %y, %flag, %m) : (i8, i8, i1, memref<3xi8>) -> (i8, i8)
        %r, %s = call @rec(%y, %z, %flag, %m) : (i8, i8, i1, memref<3xi8>) -> (i8, i8)
        call @sink(%p) : (i8) -> ()
        call @sink(%r) : (i8) -> ()
        call @sink(%s) : (i8) -> ()
        call @sink(%p) : (i8) -> ()
        """,
    )
    entry = mod.by_name["entry"]
    x, y, z = _loads(entry)
    (v,) = _loads(mod.by_name["rec"])
    assert _sinks(entry, portable_calls.Contributors(mod, _inputs)) == [
        {(x, "source"), (y, "source")},
        {(y, "source"), (z, "source")},
        {(v, "source")},
        {(x, "source"), (y, "source")},
    ]


def test_nonreturning_paths_and_shared_actual(prefix):
    mod = _module(
        prefix,
        """
        func.func private @trap(i16)
        func.func private @cycle(%a: i8, %flag: i1) -> i8 {
          call @sink(%a) : (i8) -> ()
          cf.cond_br %flag, ^again, ^stop
        ^again:
          %v = call @cycle(%a, %flag) : (i8, i1) -> i8
          return %v : i8
        ^stop:
          %id = arith.constant 0 : i16
          call @trap(%id) : (i16) -> ()
          return %a : i8
        }
        """,
        """
        %p = call @cycle(%x, %flag) : (i8, i1) -> i8
        %q = call @cycle(%x, %flag) : (i8, i1) -> i8
        call @sink(%p) : (i8) -> ()
        """,
    )
    entry = mod.by_name["entry"]
    trace = portable_calls.Contributors(mod, _inputs)
    assert _sinks(entry, trace) == [set()]
    assert _sinks(mod.by_name["cycle"], trace) == [{(_loads(entry)[0], "source")}]


def test_trap_cannot_forward_to_a_reachable_join(prefix):
    mod = _module(
        prefix,
        """
        func.func private @trap(i16)
        func.func private @pick(%a: i8, %b: i8, %flag: i1) -> i8 {
          cf.cond_br %flag, ^bad, ^done(%a: i8)
        ^bad:
          %id = arith.constant 0 : i16
          call @trap(%id) : (i16) -> ()
          cf.br ^done(%b: i8)
        ^done(%v: i8):
          return %v : i8
        }
        """,
        """
        %p = call @pick(%x, %y, %flag) : (i8, i8, i1) -> i8
        call @sink(%p) : (i8) -> ()
        """,
    )
    entry = mod.by_name["entry"]
    trace = portable_calls.Contributors(mod, _inputs)
    assert _sinks(entry, trace) == [{(_loads(entry)[0], "source")}]
    assert mod.by_name["pick"].blocks[1].ops[-1].name == "cf.br"
    assert mod.forward()
    assert next(op for op in entry.walk() if op.prop("callee") == "@sink").args == [
        _loads(entry)[0].res[0]
    ]
