//! The accesses of a lift along certified runs, bounded by the addresses the runs take.
//!
//! The facts hold every address an instruction reaches on any run ([`crate::Opts::ran_accesses`]),
//! so they decide what the static pointer model ([`crate::objects`], [`crate::ptr`]) otherwise
//! guards: an access touches its addresses alone, needs no check of its pointer, writes no
//! constant code where none of them is, and lies in the data block where all of them do. A copy
//! that never ran where another of its class did traps before its access, so it needs no check
//! either.

use crate::analysis::{is_stack_op, Graph, Iv, Var, Vars};
use crate::objects::Objs;
use crate::ptr::StoreKey;
use crate::Opts;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// The addresses access `i` of `v` takes among `at`, those its instruction takes: the ones
/// inside its interval that no other access of the instruction names (a pointer's bytes).
fn own(v: &Var, i: usize, at: &[u16]) -> BTreeSet<u16> {
    let a = &v.acc[i];
    let named = |x: u32| {
        (v.acc.iter().enumerate())
            .any(|(j, b)| j != i && b.store == a.store && b.addr.value() == Some(x))
    };
    (at.iter().copied())
        .filter(|&x| (a.addr.lo..=a.addr.hi).contains(&(x as u32)) && !named(x as u32))
        .collect()
}

/// Gives each of the analysis' `stores` of `vars` with facts the addresses the certified runs
/// take (`ran`), in place of what the code alone bounds; the stores the code gives none, whose
/// addresses are the runs' alone.
pub(crate) fn aim(
    stores: &mut [crate::dispatch::Store],
    vars: &FxHashMap<u16, Vec<Var>>,
    ran: &FxHashMap<(u16, bool), Vec<u16>>,
) -> FxHashSet<StoreKey> {
    let mut given = FxHashSet::default();
    for st in stores {
        let Some((v, at)) = vars.var(st.pc, st.op).zip(ran.get(&(st.pc, true))) else {
            continue;
        };
        let at = own(v, st.ai, at);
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
) -> Objs {
    let ran: FxHashMap<(u16, bool), &[u16]> = (opts.ran_accesses.iter())
        .map(|(pc, store, at)| ((*pc, *store), &at[..]))
        .collect();
    let in_block = |x: u16| (block.iter()).any(|&(lo, hi)| (lo..hi).contains(&(x as u32)));
    let mut out = Objs::default();
    let mut bound: Vec<(StoreKey, bool, BTreeSet<u16>)> = Vec::new();
    let mut idle: Vec<(StoreKey, bool)> = Vec::new();
    for (&pc, vs) in (g.vars.iter()).filter(|e| executed.contains(*e.0 as usize)) {
        for v in vs.iter().filter(|v| !is_stack_op(v.op)) {
            for (i, a) in v.acc.iter().enumerate().filter(|(_, a)| !a.dummy) {
                let at = ran.get(&(pc, a.store)).map(|at| own(v, i, at));
                match at.filter(|at| !at.is_empty()) {
                    Some(at) => bound.push(((pc, v.op, i), a.store, at)),
                    None if !ran_at.contains(pc as usize) => idle.push(((pc, v.op, i), a.store)),
                    None => {}
                }
            }
        }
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
            out.data.insert(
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
        g.addr_sets.insert((pc, store), at);
    }
    out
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
