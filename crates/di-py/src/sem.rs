//! di-sem's tables for Python: each opcode's dependences, roles and bit rules in the symbols
//! `deity_informant.flow.semantics` speaks.

use di_sem::{register_name, Bitwise, Sem, Stack, Tree, Value, LOAD0, O1, PC_OUT, STORE0};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFrozenSet, PyTuple};

/// A source symbol as `semantics` names it.
fn sym<'py>(py: Python<'py>, s: u8) -> PyResult<Bound<'py, PyAny>> {
    Ok(match s {
        r if r < O1 => register_name(r).into_pyobject(py)?.into_any(),
        o if o < LOAD0 => ("O", o - O1 + 1).into_pyobject(py)?.into_any(),
        l => ("L", l - LOAD0).into_pyobject(py)?.into_any(),
    })
}

/// An output as `semantics` names it.
fn dst<'py>(py: Python<'py>, d: u8) -> PyResult<Bound<'py, PyAny>> {
    Ok(match d {
        PC_OUT => "PC".into_pyobject(py)?.into_any(),
        r if r < STORE0 => register_name(r).into_pyobject(py)?.into_any(),
        s => ("S", s - STORE0).into_pyobject(py)?.into_any(),
    })
}

fn syms<'py>(py: Python<'py>, m: u32) -> PyResult<Bound<'py, PyFrozenSet>> {
    let v = (0..32u8)
        .filter(|b| m & 1 << b != 0)
        .map(|b| sym(py, b))
        .collect::<PyResult<Vec<_>>>()?;
    PyFrozenSet::new(py, v)
}

fn names<'py>(py: Python<'py>, m: u32) -> PyResult<Bound<'py, PyFrozenSet>> {
    let v: Vec<String> = (0..16u8)
        .filter(|b| m & 1 << b != 0)
        .map(register_name)
        .collect();
    PyFrozenSet::new(py, v)
}

fn tree<'py>(py: Python<'py>, t: &Tree) -> PyResult<Bound<'py, PyAny>> {
    Ok(match t {
        Tree::R(r) => ("r", register_name(*r)).into_pyobject(py)?.into_any(),
        Tree::O(o) => ("O", PyTuple::new(py, o)?).into_pyobject(py)?.into_any(),
        Tree::C(v) => ("c", *v).into_pyobject(py)?.into_any(),
        Tree::L(k) => ("L", *k).into_pyobject(py)?.into_any(),
        Tree::Unknown => PyTuple::new(py, ["?"])?.into_any(),
        Tree::Loads(k) => {
            let mut v = vec!["LOAD".into_pyobject(py)?.into_any()];
            for l in k {
                v.push(("L", *l).into_pyobject(py)?.into_any());
            }
            PyTuple::new(py, v)?.into_any()
        }
        Tree::Op(o, k) => {
            let mut v = vec![o.name().into_pyobject(py)?.into_any()];
            for c in k {
                v.push(tree(py, c)?);
            }
            PyTuple::new(py, v)?.into_any()
        }
    })
}

fn bitwise(b: Bitwise) -> &'static str {
    match b {
        Bitwise::And => "and",
        Bitwise::Or => "or",
        Bitwise::Xor => "xor",
    }
}

/// `(value, arg)` of a role's value class.
fn value<'py>(py: Python<'py>, v: &Value) -> PyResult<(&'static str, Bound<'py, PyAny>)> {
    let none = py.None().into_bound(py);
    let name = |r: u8| -> PyResult<Bound<'py, PyAny>> {
        Ok(register_name(r).into_pyobject(py)?.into_any())
    };
    let opt = |r: Option<u8>| r.map_or(Ok(py.None().into_bound(py)), name);
    Ok(match v {
        Value::Load(r) => ("load", name(*r)?),
        Value::Move(a, b) => (
            "move",
            (register_name(*a), register_name(*b))
                .into_pyobject(py)?
                .into_any(),
        ),
        Value::Step(r, s) => (
            "step",
            (register_name(*r), *s).into_pyobject(py)?.into_any(),
        ),
        Value::Logic(b) => ("logic", bitwise(*b).into_pyobject(py)?.into_any()),
        Value::Anc(b) => ("anc", bitwise(*b).into_pyobject(py)?.into_any()),
        Value::Alr => ("alr", "and".into_pyobject(py)?.into_any()),
        Value::Shift { left, rotate } => ("shift", (*left, *rotate).into_pyobject(py)?.into_any()),
        Value::Arith(s) => ("arith", s.into_pyobject(py)?.into_any()),
        Value::Lax => ("lax", none),
        Value::Clobber(d) => (
            "clobber",
            PyTuple::new(py, d.iter().map(|r| register_name(*r)))?.into_any(),
        ),
        Value::Carry(t) => ("carry", tree(py, t)?),
        Value::Flags => ("flags", none),
        Value::Nz => ("nz", none),
        Value::Inert => ("inert", none),
        Value::Push(r) => ("push", opt(*r)?),
        Value::Pull(r) => ("pull", opt(*r)?),
        Value::Sp => ("sp", none),
        Value::Compare(r) => ("compare", name(*r)?),
    })
}

/// di-sem's table of opcode `op`: `deps`, `addrs` and `role` as `semantics.deps` and
/// `semantics.role` give them (`role` without its control, which `ctrl` names), `trees`,
/// the taint's `kind`, `len`, `outs`, `vals`, `load_addr` and `store_addr` as symbol masks,
/// and `bits` as `(dst, src, rows, gate)`.
#[pyfunction]
pub fn sem<'py>(py: Python<'py>, op: u8) -> PyResult<Bound<'py, PyDict>> {
    let s = Sem::of(op);
    let d = PyDict::new(py);
    let deps = PyDict::new(py);
    for &(o, m) in &s.deps {
        deps.set_item(dst(py, o)?, syms(py, m)?)?;
    }
    d.set_item("deps", deps)?;
    let addrs = s
        .accesses
        .iter()
        .map(|a| {
            let slot = (if a.store { "S" } else { "L" }, a.k);
            (a.store, slot, syms(py, a.inputs)?).into_pyobject(py)
        })
        .collect::<PyResult<Vec<_>>>()?;
    d.set_item("addrs", addrs)?;
    let trees = PyDict::new(py);
    for (o, t) in &s.trees {
        trees.set_item(dst(py, *o)?, tree(py, t)?)?;
    }
    d.set_item("trees", trees)?;
    let r = &s.role;
    let role = PyDict::new(py);
    let (v, arg) = value(py, &r.value)?;
    role.set_item("mn", r.mn)?;
    role.set_item("mode", r.mode)?;
    role.set_item("len", r.len)?;
    role.set_item("reads", names(py, r.reads)?)?;
    role.set_item("writes", names(py, r.writes)?)?;
    role.set_item("loads", r.loads)?;
    role.set_item("stores", r.stores)?;
    role.set_item("rmw", r.rmw)?;
    role.set_item(
        "stack",
        r.stack.map(|s| match s {
            Stack::Push => "push",
            Stack::Pull => "pull",
        }),
    )?;
    role.set_item("ctrl", r.ctrl.name())?;
    role.set_item("value", v)?;
    role.set_item("arg", arg)?;
    role.set_item("compares", r.compares)?;
    role.set_item("stored", r.stored.map(register_name))?;
    role.set_item("mstep", r.mstep)?;
    role.set_item("wild", r.wild)?;
    let consts: Vec<(String, u32)> = r
        .consts
        .iter()
        .map(|&(o, c)| (register_name(o), c))
        .collect();
    role.set_item("const", PyTuple::new(py, consts)?)?;
    d.set_item("role", role)?;
    d.set_item("kind", format!("{:?}", s.kind))?;
    d.set_item("len", s.len)?;
    d.set_item("outs", s.outs.clone())?;
    d.set_item("vals", s.vals.clone())?;
    d.set_item("load_addr", s.load_addr.clone())?;
    d.set_item("store_addr", s.store_addr.clone())?;
    let bits: Vec<(u8, u8, u64, u8)> = s
        .bits
        .iter()
        .map(|b| (b.dst, b.src, b.rows, b.gate))
        .collect();
    d.set_item("bits", bits)?;
    Ok(d)
}
