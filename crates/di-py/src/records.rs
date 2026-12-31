//! The packed machine-record format ``Program.check`` reads (``docs/records.md``).
//!
//! A run's records arrive as seven byte strings, one record per init or call: ``origin`` (the
//! RAM the first starts from), ``meta`` (7 bytes each: phase, halt, A, X, Y, SP, P), ``log``
//! (4 bytes per I/O access: address LE, value, write) ending at ``log_end`` (u64 LE each),
//! and the RAM changes ``idx`` (u16 LE) and ``vals`` ending at ``delta_end`` (u64 LE each).

use crate::wholeprog::{halt_name, start_reg};
use di_lift::analysis::PAGE1;
use di_pcode::{reg as R, Halt};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// Packed machine records (:class:`deity_informant.records.Records`) as Python passes them.
#[derive(FromPyObject)]
pub(crate) struct Records<'py> {
    pub(crate) origin: Bound<'py, PyBytes>,
    meta: Bound<'py, PyBytes>,
    log: Bound<'py, PyBytes>,
    log_end: Bound<'py, PyBytes>,
    idx: Bound<'py, PyBytes>,
    vals: Bound<'py, PyBytes>,
    delta_end: Bound<'py, PyBytes>,
}

pub(crate) struct RecView<'a> {
    pub(crate) meta: &'a [u8],
    log: &'a [u8],
    log_end: Vec<usize>,
    idx: &'a [u8],
    vals: &'a [u8],
    delta_end: Vec<usize>,
}

fn ends(b: &[u8]) -> Vec<usize> {
    b.as_chunks::<8>()
        .0
        .iter()
        .map(|&c| u64::from_le_bytes(c) as usize)
        .collect()
}

impl Records<'_> {
    pub(crate) fn view(&self) -> PyResult<RecView<'_>> {
        let r = RecView {
            meta: self.meta.as_bytes(),
            log: self.log.as_bytes(),
            log_end: ends(self.log_end.as_bytes()),
            idx: self.idx.as_bytes(),
            vals: self.vals.as_bytes(),
            delta_end: ends(self.delta_end.as_bytes()),
        };
        let n = r.meta.len() / 7;
        let ok = r.meta.len() == 7 * n
            && r.log_end.len() == n
            && r.delta_end.len() == n
            && r.log_end.last().map_or(0, |&e| 4 * e) == r.log.len()
            && r.delta_end.last().map_or(0, |&e| e) == r.vals.len()
            && 2 * r.vals.len() == r.idx.len()
            && r.log_end.windows(2).all(|w| w[0] <= w[1])
            && r.delta_end.windows(2).all(|w| w[0] <= w[1]);
        if !ok {
            return Err(PyValueError::new_err("malformed records"));
        }
        Ok(r)
    }
}

impl RecView<'_> {
    pub(crate) fn len(&self) -> usize {
        self.meta.len() / 7
    }
    fn span(ends: &[usize], k: usize) -> std::ops::Range<usize> {
        (if k > 0 { ends[k - 1] } else { 0 })..ends[k]
    }
    pub(crate) fn log(&self, k: usize) -> impl Iterator<Item = (u16, u8, bool)> + '_ {
        Self::span(&self.log_end, k).map(|i| {
            let e = &self.log[4 * i..4 * i + 4];
            (u16::from_le_bytes([e[0], e[1]]), e[2], e[3] != 0)
        })
    }
    pub(crate) fn delta(&self, k: usize) -> impl Iterator<Item = (u16, u8)> + '_ {
        Self::span(&self.delta_end, k).map(|i| {
            (
                u16::from_le_bytes([self.idx[2 * i], self.idx[2 * i + 1]]),
                self.vals[i],
            )
        })
    }
    /// The ``Program.call`` register file of record ``k``.
    fn reg(&self, k: usize) -> [u8; 16] {
        start_reg(&self.meta[7 * k + 2..7 * k + 7])
    }
}

/// The register-file indices a check compares: A X Y SP and C Z I D V N.
pub(crate) const REGS: [usize; 10] = [R::A, R::X, R::Y, R::SP, R::C, R::Z, R::I, R::D, R::V, R::N];
const HALTS: [&str; 3] = ["return", "cycles", "jam"];

/// A mismatch's fields after its call index, as ``Program.check`` gives them.
#[derive(IntoPyObject)]
pub(crate) enum Bad {
    Halted((&'static str, &'static str)),
    Halt((&'static str, &'static str, &'static str)),
    Log((&'static str, usize)),
    Reg((&'static str, Vec<u32>, Vec<u32>)),
    Memory((&'static str, usize)),
    Boundary((&'static str, usize)),
}

/// The mismatch of a lifted call (halt, log, registers, memory ``m``) against record
/// ``k`` with machine RAM ``refm``.
pub(crate) fn mismatch(
    r: &RecView<'_>,
    k: usize,
    (halt, frame): (Halt, bool),
    log: &[(u16, u8, u64, bool)],
    reg: &[u8; 16],
    m: &[u8; 0x10000],
    refm: &[u8; 0x10000],
) -> Option<Bad> {
    let (want, got) = (HALTS[r.meta[7 * k + 1] as usize], halt_name(halt));
    let n = r.log_end[k] - RecView::span(&r.log_end, k).start;
    let same = r
        .log(k)
        .zip(log)
        .take_while(|(e, &(a, v, _, w))| *e == (a, v, w));
    let i = same.count();
    if want == "cycles" {
        return Some(if i < n.min(log.len()) {
            Bad::Log(("log", i))
        } else if log.len() > n || got == "cycles" {
            Bad::Halted(("halted", want))
        } else {
            Bad::Halt(("halt", want, got))
        });
    }
    if got != want {
        return Some(Bad::Halt(("halt", want, got)));
    }
    if i < n.max(log.len()) {
        return Some(Bad::Log(("log", i)));
    }
    let want_reg = r.reg(k);
    if REGS.iter().any(|&i| want_reg[i] != reg[i]) {
        let pick = |x: &[u8; 16]| REGS.iter().map(|&i| x[i] as u32).collect();
        return Some(Bad::Reg(("reg", pick(&want_reg), pick(reg))));
    }
    let dead = if frame {
        PAGE1.1 as usize
    } else {
        PAGE1.0 as usize + 1 + want_reg[R::SP] as usize
    };
    [0..PAGE1.0 as usize, dead..m.len()]
        .into_iter()
        .find(|s| m[s.clone()] != refm[s.clone()])
        .and_then(|s| s.into_iter().find(|&a| m[a] != refm[a]))
        .map(|a| Bad::Memory(("memory", a)))
        .or((want != "return").then_some(Bad::Halted(("halted", want))))
}
