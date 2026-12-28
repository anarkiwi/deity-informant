//! The accesses of a lift along certified runs, bounded by the addresses the runs take.
//!
//! The facts hold every address an instruction reaches on any run ([`crate::Opts::ran_accesses`]),
//! so they decide each access: it touches its addresses alone, needs no check, writes no
//! constant code where none of them is, and lies in the data block where all of them do. A copy
//! that never ran where another of its class did traps before its access, so it needs no check
//! either.

use crate::addressing::is_stack_op;
use crate::analysis::{Access, AccessKey, Flow, Graph, Iv, Var, Vars};
use crate::steps::OwnAccesses;
use crate::Opts;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// The addresses of `at`, and `of`, inside the interval of access `a`.
fn inside<'a>(
    a: &'a Access,
    at: &'a [u16],
    of: Option<&'a BTreeSet<u16>>,
) -> impl Iterator<Item = u16> + 'a {
    (at.iter().copied())
        .filter(move |x| of.is_none_or(|of| of.contains(x)))
        .filter(|&x| (a.addr.lo..=a.addr.hi).contains(&(x as u32)))
}

/// The addresses access `i` of `v` takes among `at`, those its instruction takes: the ones
/// inside its interval that no other access of the instruction names (a pointer's bytes).
fn own(v: &Var, i: usize, at: &[u16], of: Option<&BTreeSet<u16>>) -> BTreeSet<u16> {
    let a = &v.acc[i];
    let named = |x: u32| {
        (v.acc.iter().enumerate())
            .any(|(j, b)| j != i && b.store == a.store && b.addr.value() == Some(x))
    };
    inside(a, at, of).filter(|&x| !named(x as u32)).collect()
}

/// Gives each of the analysis' `stores` of `vars` with facts the addresses the certified runs
/// take (`ran`), in place of what the code alone bounds; the stores the code gives none, whose
/// addresses are the runs' alone.
pub(crate) fn aim(
    stores: &mut [crate::dispatch::Store],
    vars: &FxHashMap<u16, Vec<Var>>,
    ran: &FxHashMap<(u16, bool), Vec<u16>>,
    apart: &OwnAccesses,
) -> FxHashSet<AccessKey> {
    let mut given = FxHashSet::default();
    for st in stores {
        let Some((v, at)) = vars.var(st.pc, st.op).zip(ran.get(&(st.pc, true))) else {
            continue;
        };
        let at = own(v, st.ai, at, apart.get(&(st.pc, st.op, true)));
        if !at.is_empty() && st.addrs.replace(at.into_iter().collect()).is_none() {
            given.insert((st.pc, st.op, st.ai));
        }
    }
    given
}

/// Bounds the accesses of `g` at the instructions `executed` (those that ran, `ran_at`, and
/// their class copies) by the addresses `opts` gives them. Those formed by a pointer or a self-modified operand get them as their address set,
/// and lie in the data `block` (runs `[lo, hi)`) where it holds them all: in the bytes between
/// them where one run does. The instructions of `shared` (copies of classes only some of which
/// ran) keep the intervals the copies share.
pub(crate) fn bind(
    g: &mut Graph,
    executed: &FixedBitSet,
    ran_at: &FixedBitSet,
    shared: &FixedBitSet,
    opts: &Opts,
    block: &[(u32, u32)],
) {
    let ran: FxHashMap<(u16, bool), &[u16]> = (opts.ran_accesses.iter())
        .map(|(pc, store, at)| ((*pc, *store), &at[..]))
        .collect();
    let data: FxHashMap<u16, &[u16]> = (opts.ran_data.iter())
        .map(|(pc, at)| (*pc, &at[..]))
        .collect();
    let in_block = |x: u16| (block.iter()).any(|&(lo, hi)| (lo..hi).contains(&(x as u32)));
    let mut bound: Vec<(AccessKey, bool, BTreeSet<u16>)> = Vec::new();
    let mut idle: Vec<(AccessKey, bool)> = Vec::new();
    for (&pc, vs) in (g.vars.iter()).filter(|e| executed.contains(*e.0 as usize)) {
        for v in vs.iter().filter(|v| !is_stack_op(v.op)) {
            for (i, a) in v.acc.iter().enumerate().filter(|(_, a)| !a.dummy) {
                let of = g.ran_ops.get(&(pc, v.op, a.store));
                let loaded = data.get(&pc).filter(|_| a.ptr.is_some() && !a.store);
                let at = match loaded {
                    Some(at) => Some(inside(a, at, of).collect()),
                    None => ran.get(&(pc, a.store)).map(|at| own(v, i, at, of)),
                };
                match at.filter(|at| !at.is_empty()) {
                    Some(at) => bound.push(((pc, v.op, i), a.store, at)),
                    None if !ran_at.contains(pc as usize) => idle.push(((pc, v.op, i), a.store)),
                    None => {}
                }
            }
        }
    }
    let fetched = |a: u16| {
        let i = opts.ran_fetches.binary_search_by_key(&a, |f| f.0).ok()?;
        Some(opts.ran_fetches[i].1.iter().copied().collect())
    };
    let formed: Vec<(u16, BTreeSet<u16>)> = (g.vars.iter())
        .filter(|(pc, vs)| {
            let ind = vs.iter().any(|v| matches!(v.flow, Flow::JmpInd(_)));
            ind && !g.vectors.contains_key(*pc) && patched(g, **pc, 0x6c)
        })
        .filter_map(|(&pc, _)| Some((pc, operand_words(g, pc, &fetched)?)))
        .collect();
    g.vectors.extend(formed);
    for (&pc, ws) in g
        .vectors
        .iter()
        .filter(|e| executed.contains(*e.0 as usize))
    {
        let at = ws.iter().flat_map(|&w| [w, di_pcode::ind_hi(w)]);
        g.addr_sets.entry((pc, false)).or_default().extend(at);
    }
    g.nocode.extend(idle.iter().filter(|k| k.1).map(|k| k.0));
    for (key, store, at) in bound {
        let (pc, op, _) = key;
        let (Some(&lo), Some(&hi)) = (at.first(), at.last()) else {
            continue;
        };
        if store && !at.iter().any(|&x| constant(g, x)) {
            g.nocode.insert(key);
        }
        let formed = patched(g, pc, op);
        let Some(a) = g.vars.access(key).copied() else {
            continue;
        };
        if a.addr.value().is_some() {
            continue;
        }
        let hull = Iv {
            lo: lo as u32,
            hi: hi as u32,
        };
        if !shared.contains(pc as usize) {
            crate::vsa::narrow_access(&mut g.vars, key, hull);
            crate::vsa::prove(&mut g.proven, key, (hull, hull));
        }
        if a.ptr.is_none() && !formed {
            continue;
        }
        // A pair the code gives one word is a base its access indexes as an operand's is.
        let fixed = g.ptr_sets.get(&pc).is_some_and(|w| w.len() == 1);
        if !fixed && at.iter().all(|&x| in_block(x)) {
            let whole = (block.iter()).any(|r| r.0 <= hull.lo && hull.hi < r.1);
            g.data.insert(
                key,
                match whole {
                    true => vec![(hull.lo, hull.hi + 1)],
                    false => block.to_vec(),
                },
            );
        }
        if store {
            g.written.extend(at.iter().map(|&x| x as usize));
        }
        g.addr_sets.entry((pc, store)).or_default().extend(at);
    }
}

/// The words the operand bytes at `pc` make: each constant, a closed cell's values, else those
/// the runs `fetched` of it.
fn operand_words(
    g: &Graph,
    pc: u16,
    fetched: &dyn Fn(u16) -> Option<BTreeSet<u8>>,
) -> Option<BTreeSet<u16>> {
    let byte = |d: u16| {
        let a = pc.wrapping_add(d);
        match g.cells.contains(a as usize) {
            true => g.vals.get(&a).cloned().or_else(|| fetched(a)),
            false => Some(BTreeSet::from([g.img[a as usize]])),
        }
    };
    let (lo, hi) = (byte(1)?, byte(2)?);
    let words = lo
        .iter()
        .flat_map(|&l| hi.iter().map(move |&h| u16::from_le_bytes([l, h])));
    (lo.len() * hi.len() <= crate::vsa::CAP).then(|| words.collect())
}

/// Whether an operand byte of the instruction `op` at `pc` is a cell of `g`.
fn patched(g: &Graph, pc: u16, op: u8) -> bool {
    let len = di_pcode::Template::of(op).len as u16;
    (1..len).any(|d| g.cells.contains(pc.wrapping_add(d) as usize))
}

/// Whether byte `x` is constant code of `g`.
fn constant(g: &Graph, x: u16) -> bool {
    g.code.contains(x as usize) && !g.cells.contains(x as usize) && !g.rom_code.contains(x as usize)
        || g.tables.contains(&x)
}

/// The bytes `[lo, hi)` the host holds of a program `loaded`: it, and the bytes past it below
/// the volatile ranges that the lift's stores (`written`) or the host (`holds`) write.
pub fn held(
    loaded: Option<(u32, u32)>,
    written: &FixedBitSet,
    holds: &[(u32, u32)],
    volatile: &[(u32, u32)],
) -> Option<(u32, u32)> {
    let (lo, hi) = loaded?;
    let below = (volatile.iter().map(|v| v.0))
        .filter(|&a| a >= hi)
        .min()
        .unwrap_or(0x10000);
    let past = (written.ones().map(|a| (a as u32, a as u32 + 1)))
        .chain(holds.iter().copied())
        .filter(|&(a, b)| a >= hi && b <= below)
        .map(|r| r.1);
    Some((lo, past.fold(hi, u32::max)))
}

/// The data block of entries lifted from start states: the runs `[lo, hi)` of data bytes of the
/// held bytes `run`, none an instruction's, a cell, or a variable among the code (a byte a store
/// writes between its first instruction and its last).
pub(crate) fn data_block(g: &Graph, run: Iv) -> Vec<(u32, u32)> {
    let mut code = g.cells.clone();
    code.grow(0x10000);
    code.union_with(&g.code);
    for (&pc, vs) in &g.vars {
        let n = vs
            .iter()
            .map(|v| di_pcode::Template::of(v.op).len)
            .max()
            .unwrap_or(1);
        code.insert_range(pc as usize..(pc as usize + n as usize).min(0x10000));
    }
    let span = code.minimum().zip(code.maximum());
    let mut state = g.written.clone();
    state.grow(0x10000);
    for a in g.vars.values().flatten().flat_map(|v| &v.acc) {
        if let Some(x) = a.addr.value().filter(|_| a.store && !a.dummy) {
            state.insert(x as usize);
        }
    }
    crate::runs(
        (g.runs.iter())
            .flat_map(|&(a, b)| a.max(run.lo)..b.min(run.hi + 1))
            .filter(|&x| {
                let inside = span.is_some_and(|(lo, hi)| lo <= x as usize && x as usize <= hi);
                !code.contains(x as usize) && !(inside && state.contains(x as usize))
            }),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn held_bytes_end_below_the_volatile_ranges() {
        let mut w = FixedBitSet::with_capacity(0x10000);
        w.insert_range(0x3000..0x3100);
        w.insert_range(0xd500..0xd600);
        let io = [(0xd000, 0xd020)];
        assert_eq!(
            held(Some((0x1000, 0x2000)), &w, &[], &io),
            Some((0x1000, 0x3100))
        );
        let more = [(0x3100, 0x3180), (0xe000, 0xe100)];
        assert_eq!(
            held(Some((0x1000, 0x2000)), &w, &more, &io),
            Some((0x1000, 0x3180))
        );
        let below = FixedBitSet::with_capacity(0x10000);
        assert_eq!(
            held(Some((0x1000, 0x2000)), &below, &[], &io),
            Some((0x1000, 0x2000))
        );
        assert_eq!(held(None, &w, &more, &io), None);
    }
}
