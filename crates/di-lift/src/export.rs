//! Program metadata derived from the final layout and run facts.

use super::layout::{Cx, Layout};
use super::stack::byte_bounds;
use super::{analysis, ir, runs, vsa};
use crate::analysis::{AccessKey, Iv, Vars};
use crate::ir::Program;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// The accesses `(pc, store, runs)` of `g` into the data block ([`analysis::Graph::data`]):
/// per instruction start and kind the runs its accesses lie in, ascending.
fn data_accesses(g: &analysis::Graph) -> Vec<ir::AddrSet> {
    let mut m: std::collections::BTreeMap<(u16, bool), std::collections::BTreeSet<(u32, u32)>> =
        Default::default();
    for (k, rs) in &g.data {
        m.entry((k.0, g.vars.access(*k).is_some_and(|a| a.store)))
            .or_default()
            .extend(rs);
    }
    m.into_iter()
        .map(|((pc, st), rs)| (pc, st, merged(rs)))
        .collect()
}

/// The runs `[lo, hi)` covering the ascending runs `rs`, overlapping or abutting ones merged.
fn merged(rs: impl IntoIterator<Item = (u32, u32)>) -> Vec<(u32, u32)> {
    let mut out: Vec<(u32, u32)> = Vec::new();
    for (a, b) in rs {
        match out.last_mut() {
            Some(r) if a <= r.1 => r.1 = r.1.max(b),
            _ => out.push((a, b)),
        }
    }
    out
}

/// Pointer-load hulls by `(pc, opcode, access index)` as sorted [`ir::Reach`]es.
pub(super) fn reaches(r: &vsa::Hulls) -> Vec<ir::Reach> {
    let mut v: Vec<ir::Reach> = (r.iter())
        .map(|(&(pc, _, _), (a, b))| (pc, a.lo, a.hi, b.lo, b.hi))
        .collect();
    v.sort_unstable();
    v
}

/// Per access of an instruction the facts give addresses for, the hull of those its own
/// interval holds (an indirect load's pointer bytes apart from its data).
pub(super) fn ran_hulls(
    g: &analysis::Graph,
    ran: &[(u16, bool, Vec<u16>)],
) -> FxHashMap<AccessKey, Iv> {
    let mut out = FxHashMap::default();
    for (pc, store, at) in ran {
        for v in g.vars.at(*pc) {
            for (i, a) in v.acc.iter().enumerate() {
                let of = g.ran_ops.get(&(*pc, v.op, *store));
                let xs =
                    (at.iter().filter(|x| of.is_none_or(|of| of.contains(x)))).map(|&x| x as u32);
                let xs: Vec<u32> = xs.filter(|x| a.addr.lo <= *x && *x <= a.addr.hi).collect();
                if let (true, false, Some(&lo), Some(&hi)) =
                    (a.store == *store, a.dummy, xs.first(), xs.last())
                {
                    out.insert((*pc, v.op, i), Iv { lo, hi });
                }
            }
        }
    }
    out
}

/// The parts of the program `l` lays out that describe its analysis, at the instruction
/// starts its functions plan and the bytes of their instructions ([`Layout::planned`]).
pub(super) fn export(cx: &Cx, l: &Layout, starts: Vec<u16>, planned: &FixedBitSet) -> Program {
    let (g, opts) = (&l.g, cx.opts);
    let data = data_accesses(g);
    let held = byte_bounds(g, &cx.inp.free);
    let stores = (g.vars.iter())
        .filter(|(pc, _)| planned.contains(**pc as usize))
        .flat_map(|(&pc, vs)| vs.iter().flat_map(|v| &v.acc).map(move |a| (pc, a)))
        .filter(|(_, a)| a.store && !a.dummy);
    Program {
        entries: (cx.roots.iter().enumerate())
            .map(|(i, &pc)| (pc, i as u32))
            .collect(),
        volatile: cx.inp.volatile.to_vec(),
        written: runs(g.written.ones().map(|a| a as u32)),
        stored: runs(analysis::stored(g).ones().map(|a| a as u32)),
        held: cx.held.ones().map(|a| a as u16).collect(),
        stores: sorted_set(stores.map(|(pc, a)| (pc, a.addr.lo, a.addr.hi.min(0xffff)))),
        elide_ret: l.private,
        bank: cx.inp.bank.cloned(),
        cycles: opts.cycles,
        induction: g.ind.clone(),
        reach: reaches(
            &(g.reach.iter())
                .filter(|e| !g.guarded.contains(&e.0 .0))
                .map(|(k, v)| (*k, *v))
                .collect(),
        ),
        proven: reaches(&g.proven),
        bases: reaches(&g.bases),
        bounded: sorted_set(g.bounded.iter().map(|(k, r)| (k.0, r.0, r.1))),
        regs: sorted(g.regs.iter().map(|(&pc, r)| (pc, *r))),
        ptr_sets: sorted(
            (g.ptr_sets.iter()).map(|(&pc, w)| (pc, w.iter().copied().collect::<Vec<u16>>())),
        ),
        addr_sets: sorted(
            (g.addr_sets.iter())
                .map(|(&(pc, st), a)| (pc, st, runs(a.iter().map(|&x| x as u32))))
                .filter(|s| !data.iter().any(|d| (d.0, d.1) == (s.0, s.1)))
                .chain(data.iter().cloned()),
        ),
        data,
        bounds: sorted_set(
            (g.vars.values().flatten().flat_map(|v| &v.acc))
                .filter(|a| a.store)
                .filter_map(|a| a.addr.value())
                .filter_map(|a| held[a as usize].map(|h| (a as u16, h.lo as u8, h.hi as u8))),
        ),
        values: sorted(
            (g.known.iter()).map(|(&a, vs)| (a, vs.iter().copied().collect::<Vec<u8>>())),
        ),
        kept: g.kept.clone(),
        exit: g.exit.clone(),
        sets: closed_sets(g),
        ran_code: g.ran_code.clone(),
        opcodes: sorted(
            (g.vars.iter())
                .filter(|(&pc, _)| g.cells.contains(pc as usize))
                .map(|(&pc, vs)| (pc, vs.iter().map(|v| v.op).collect())),
        ),
        jumps: sorted(g.stat.iter().map(|(&pc, t)| (pc, t.clone()))),
        starts,
        ..Program::default()
    }
}

/// The closed cells and their values: opcode cells their variants' opcodes, every other
/// (an operand byte) one of its values.
fn closed_sets(g: &analysis::Graph) -> Vec<(u16, Vec<u8>)> {
    sorted(
        g.closed
            .ones()
            .map(|a| a as u16)
            .filter_map(|a| match g.vars.get(&a) {
                Some(vs) => Some((a, vs.iter().map(|v| v.op).collect())),
                None => g.vals.get(&a).map(|v| (a, v.iter().copied().collect())),
            }),
    )
}

/// The items of `it`, sorted.
pub(super) fn sorted<T: Ord>(it: impl IntoIterator<Item = T>) -> Vec<T> {
    let mut v: Vec<T> = it.into_iter().collect();
    v.sort_unstable();
    v
}

/// The distinct items of `it`, sorted.
pub(super) fn sorted_set<T: Ord>(it: impl IntoIterator<Item = T>) -> Vec<T> {
    let mut v = sorted(it);
    v.dedup();
    v
}
