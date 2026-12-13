//! `deity_informant.flow.solve`'s worklist on di-flow: the fixpoint of a Python transfer over a
//! `flow.graph.Graph`, its states, lattice and transfers Python's, joined and stepped here.

use di_flow::{Order, Worklist};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

/// `map[key]` of a dict or any mapping with `get`, None where it has no `key`.
fn get<'py>(
    map: &Bound<'py, PyAny>,
    key: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    match map.cast::<PyDict>() {
        Ok(d) => d.get_item(key),
        Err(_) => {
            let v = map.call_method1("get", (key, map.py().None()))?;
            Ok((!v.is_none()).then_some(v))
        }
    }
}

/// The Python callables of one solve.
struct Fns<'py> {
    join: Bound<'py, PyAny>,
    widen: Option<Bound<'py, PyAny>>,
    transfer: Bound<'py, PyAny>,
    refine: Bound<'py, PyAny>,
    calls: Option<Bound<'py, PyAny>>,
}

/// One solve: `_Run` of `flow/solve.py`.
struct Run<'py> {
    py: Python<'py>,
    graph: Bound<'py, PyAny>,
    nodes: Bound<'py, PyAny>,
    succ: Bound<'py, PyAny>,
    calls: Bound<'py, PyAny>,
    rets: Bound<'py, PyAny>,
    callers: Bound<'py, PyDict>,
    heads: Option<Bound<'py, PyAny>>,
    index: Option<(Bound<'py, PyAny>, u32)>,
    fns: Fns<'py>,
    tag: Bound<'py, PyString>,
    ids: Bound<'py, PyDict>,
    objs: Vec<Bound<'py, PyAny>>,
    steps: Vec<u64>,
    stepped: Vec<u32>,
    work: Worklist<u32>,
    inn: Bound<'py, PyDict>,
    exit: Bound<'py, PyDict>,
}

impl<'py> Run<'py> {
    /// The id of node `n`, given on first sight, with its rank in the graph's `rpo`.
    fn id(&mut self, n: &Bound<'py, PyAny>) -> PyResult<u32> {
        if let Some(i) = self.ids.get_item(n)? {
            return i.extract();
        }
        let i = self.objs.len() as u32;
        self.ids.set_item(n, i)?;
        self.objs.push(n.clone());
        self.steps.push(0);
        Ok(i)
    }

    fn rank(&self, n: &Bound<'py, PyAny>) -> PyResult<u32> {
        match &self.index {
            Some((ix, len)) => get(ix, n)?.map_or(Ok(*len), |r| r.extract()),
            None => Ok(0),
        }
    }

    /// Join `s` into node `n`'s state, queueing it on a change.
    fn put(&mut self, n: &Bound<'py, PyAny>, s: Bound<'py, PyAny>) -> PyResult<()> {
        if s.is_none() || !self.nodes.contains(n)? {
            return Ok(());
        }
        let old = self.inn.get_item(n)?;
        let new = match &old {
            None => s,
            Some(old) => {
                let mut new = self.fns.join.call1((old, s))?;
                if let (Some(w), Some(h)) = (&self.fns.widen, &self.heads) {
                    if h.contains(n)? {
                        new = w.call1((old, new))?;
                    }
                }
                if new.eq(old)? {
                    return Ok(());
                }
                new
            }
        };
        self.inn.set_item(n, new)?;
        let (i, rank) = (self.id(n)?, self.rank(n)?);
        self.work.push(i, rank);
        Ok(())
    }

    /// The state at call `n`'s return node from the state `s` before it.
    fn returned(
        &self,
        n: &Bound<'py, PyAny>,
        s: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let summaries = self.summaries()?;
        let callees = get(&self.calls, n)?.expect("a call").get_item(0)?;
        let mut known = callees.is_truthy()?;
        for f in callees.try_iter()? {
            known &= self.nodes.contains(f?)?;
        }
        if !known {
            return summaries.getattr("unknown")?.call1((s,));
        }
        let (leave, mut got) = (summaries.getattr("leave")?, None::<Bound<'py, PyAny>>);
        for f in callees.try_iter()? {
            let f = f?;
            if let Some(e) = self.exit.get_item(&f)? {
                let r = leave.call1((s, e, f))?;
                got = Some(match got {
                    None => r,
                    Some(g) => self.fns.join.call1((g, r))?,
                });
            }
        }
        Ok(got.unwrap_or_else(|| self.py.None().into_bound(self.py)))
    }

    fn summaries(&self) -> PyResult<&Bound<'py, PyAny>> {
        self.fns
            .calls
            .as_ref()
            .ok_or_else(|| PyValueError::new_err("a graph with calls needs Summaries"))
    }

    /// Join `s` into callee `f`'s exit; only on a change requeue its callers' returns.
    fn leave(&mut self, f: &Bound<'py, PyAny>, s: Bound<'py, PyAny>) -> PyResult<()> {
        let old = self.exit.get_item(f)?;
        let new = match &old {
            None => s,
            Some(old) => {
                let new = self.fns.join.call1((old, s))?;
                if new.eq(old)? {
                    return Ok(());
                }
                new
            }
        };
        self.exit.set_item(f, new)?;
        let Some(callers) = self.callers.get_item(f)? else {
            return Ok(());
        };
        for q in callers.try_iter()? {
            let q = q?;
            if let Some(s) = self.inn.get_item(&q)? {
                let ret = get(&self.calls, &q)?.expect("a call").get_item(1)?;
                let r = self.returned(&q, &s)?;
                self.put(&ret, r)?;
            }
        }
        Ok(())
    }

    /// Propagate node `n`'s state along its edges.
    fn step(&mut self, i: u32) -> PyResult<()> {
        if self.steps[i as usize] == 0 {
            self.stepped.push(i);
        }
        self.steps[i as usize] += 1;
        let n = self.objs[i as usize].clone();
        let s = self.inn.get_item(&n)?.expect("a reached node");
        if let Some(call) = get(&self.calls, &n)? {
            let (callees, ret) = (call.get_item(0)?, call.get_item(1)?);
            let enter = self.summaries()?.getattr("enter")?;
            for f in callees.try_iter()? {
                let f = f?;
                self.put(&f, enter.call1((&s,))?)?;
            }
            let r = self.returned(&n, &s)?;
            return self.put(&ret, r);
        }
        let outs = self.fns.transfer.call1((&n, &s))?;
        for form in outs.try_iter()? {
            let form = form?;
            let (tag, out) = (form.get_item(0)?, form.get_item(1)?);
            if tag.eq(&self.tag)? {
                let fs = get(&self.rets, &n)?
                    .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err(n.clone().unbind()))?;
                for f in fs.try_iter()? {
                    self.leave(&f?, out.clone())?;
                }
                continue;
            }
            let Some(qs) = get(&self.succ, &n)? else {
                continue;
            };
            for q in qs.try_iter()? {
                let q = q?;
                let e = self.fns.refine.call1((&n, &tag, &q, &out, &s))?;
                self.put(&q, e)?;
            }
        }
        Ok(())
    }

    /// Step to the fixpoint from `init`; then, while some node no reached node leads to is
    /// unreached, again from `orphan` at each such node.
    fn run(&mut self, init: &Bound<'py, PyDict>, orphan: &Bound<'py, PyAny>) -> PyResult<()> {
        for (n, s) in init.iter() {
            self.put(&n, s)?;
        }
        loop {
            while let Some(i) = self.work.pop() {
                self.step(i)?;
            }
            if orphan.is_none() {
                return Ok(());
            }
            let pred = self.graph.getattr("pred")?;
            let mut got = Vec::new();
            for n in self.graph.getattr("nodes")?.try_iter()? {
                let n = n?;
                if self.inn.contains(&n)? {
                    continue;
                }
                let mut fed = false;
                if let Some(ps) = get(&pred, &n)? {
                    for p in ps.try_iter()? {
                        if self.inn.contains(p?)? {
                            fed = true;
                            break;
                        }
                    }
                }
                if !fed {
                    got.push(n);
                }
            }
            if got.is_empty() {
                return Ok(());
            }
            for n in got {
                self.put(&n, orphan.clone())?;
            }
        }
    }
}

/// `(IN, exit, steps)`: the fixpoint of `transfer` over `graph` from `init`, as
/// `flow.solve.solve` gives it (`steps` per node in the order first stepped); `lattice` joins
/// (and widens at `graph.heads` where `widen`), `callers` names each callee's call nodes.
#[pyfunction]
#[pyo3(signature = (graph, lattice, transfer, init, refine, calls, widen, order, orphan, callers))]
#[allow(clippy::too_many_arguments)]
pub fn solve<'py>(
    py: Python<'py>,
    graph: &Bound<'py, PyAny>,
    lattice: &Bound<'py, PyAny>,
    transfer: Bound<'py, PyAny>,
    init: &Bound<'py, PyDict>,
    refine: Bound<'py, PyAny>,
    calls: Option<Bound<'py, PyAny>>,
    widen: bool,
    order: &str,
    orphan: &Bound<'py, PyAny>,
    callers: Bound<'py, PyDict>,
) -> PyResult<(Bound<'py, PyDict>, Bound<'py, PyDict>, Bound<'py, PyList>)> {
    let order = Order::named(order)
        .ok_or_else(|| PyValueError::new_err(format!("no solver order {order:?}")))?;
    let index = match order {
        Order::Rpo => {
            let ix = graph.getattr("index")?;
            let len = ix.len()? as u32;
            Some((ix, len))
        }
        _ => None,
    };
    let mut run = Run {
        py,
        nodes: py
            .import("builtins")?
            .getattr("frozenset")?
            .call1((graph.getattr("nodes")?,))?,
        succ: graph.getattr("succ")?,
        calls: graph.getattr("calls")?,
        rets: graph.getattr("rets")?,
        callers,
        heads: if widen {
            Some(graph.getattr("heads")?)
        } else {
            None
        },
        index,
        fns: Fns {
            join: lattice.getattr("join")?,
            widen: if widen {
                Some(lattice.getattr("widen")?)
            } else {
                None
            },
            transfer,
            refine,
            calls,
        },
        graph: graph.clone(),
        tag: PyString::new(py, "return"),
        ids: PyDict::new(py),
        objs: Vec::new(),
        steps: Vec::new(),
        stepped: Vec::new(),
        work: Worklist::new(order),
        inn: PyDict::new(py),
        exit: PyDict::new(py),
    };
    run.run(init, orphan)?;
    let steps = PyList::empty(py);
    for &i in &run.stepped {
        steps.append(PyTuple::new(
            py,
            [
                run.objs[i as usize].clone(),
                run.steps[i as usize].into_pyobject(py)?.into_any(),
            ],
        )?)?;
    }
    Ok((run.inn, run.exit, steps))
}

/// `_native.flow`.
pub fn module<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyModule>> {
    let m = PyModule::new(py, "flow")?;
    m.add_function(wrap_pyfunction!(solve, &m)?)?;
    Ok(m)
}
