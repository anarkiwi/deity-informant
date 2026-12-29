//! Control-flow order, loop heads and memory effects of callees.

use super::calls::{returns, Returns};
use super::memory::Code;
use crate::analysis::{flow_succs, Entry, Flow, Var};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

/// Targets of depth-first back edges from `roots` over `succ`.
fn loop_heads(roots: &[u16], succ: &dyn Fn(u16) -> Vec<u16>) -> FxHashSet<u16> {
    let (mut heads, mut state) = (FxHashSet::default(), FxHashMap::<u16, bool>::default());
    for &r in roots {
        if state.contains_key(&r) {
            continue;
        }
        state.insert(r, true);
        let mut stack = vec![(r, succ(r), 0usize)];
        while let Some((pc, out, i)) = stack.last_mut() {
            if let Some(&n) = out.get(*i) {
                *i += 1;
                match state.get(&n) {
                    Some(true) => {
                        heads.insert(n);
                    }
                    Some(false) => {}
                    None => {
                        state.insert(n, true);
                        stack.push((n, succ(n), 0));
                    }
                }
            } else {
                state.insert(*pc, false);
                stack.pop();
            }
        }
    }
    heads
}

/// Each start's place in a reverse postorder of the program `vars` from `roots`, so that a loop
/// settles before what follows it: a call's return site is walked before its callee, which
/// then comes before it.
pub(super) fn ranks(roots: &[u16], vars: &FxHashMap<u16, Vec<Var>>) -> FxHashMap<u16, u32> {
    let succ = |pc: u16| -> Vec<u16> {
        let ret = |v: &Var| match v.flow {
            Flow::Jsr { ret, .. } => Some(ret),
            _ => None,
        };
        (vars[&pc].iter())
            .flat_map(|v| ret(v).into_iter().chain(flow_succs(&v.flow)))
            .filter(|s| vars.contains_key(s))
            .collect()
    };
    let (mut seen, mut post) = (FxHashSet::default(), Vec::new());
    for &r in roots.iter().filter(|r| vars.contains_key(r)) {
        if !seen.insert(r) {
            continue;
        }
        let mut stack = vec![(r, succ(r).into_iter())];
        while let Some((pc, out)) = stack.last_mut() {
            match out.next() {
                Some(n) if seen.insert(n) => stack.push((n, succ(n).into_iter())),
                Some(_) => {}
                None => {
                    post.push(*pc);
                    stack.pop();
                }
            }
        }
    }
    (post.into_iter().rev().zip(0..)).collect()
}

/// What the fixpoint walks besides the states: the returns, the roots, the loop heads, the
/// return sites of `BRK`s and every start's successors.
pub(super) struct Shape {
    pub(super) rets: Returns,
    pub(super) roots: Vec<u16>,
    pub(super) heads: FxHashSet<u16>,
    pub(super) brk_rets: FxHashSet<u16>,
    pub(super) succs: FxHashMap<u16, Vec<u16>>,
    /// [`ranks`] of the program.
    pub(super) ranks: FxHashMap<u16, u32>,
    /// The starts the frames and the callees' stores are taken over.
    pub(super) live: FixedBitSet,
}

pub(super) fn shape(
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    matched: bool,
    disp: &FxHashSet<u16>,
    live: FixedBitSet,
) -> Shape {
    let rets = returns(vars, matched, disp, &live);
    let succ_of = |pc: u16| -> Vec<u16> {
        let mut s: Vec<u16> = vars[&pc]
            .iter()
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                f => flow_succs(f),
            })
            .collect();
        s.extend(rets.edges.get(&pc).into_iter().flatten());
        s
    };
    let roots: Vec<u16> = entries.iter().map(|e| e.pc).collect();
    let heads = loop_heads(&roots, &succ_of);
    let brk_rets: FxHashSet<u16> = vars
        .iter()
        .filter(|(_, vs)| vs.iter().any(|v| matches!(v.flow, Flow::Brk(_))))
        .map(|(&pc, _)| pc.wrapping_add(2))
        .collect();
    let succs = vars.keys().map(|&pc| (pc, succ_of(pc))).collect();
    let ranks = ranks(&roots, vars);
    Shape {
        rets,
        ranks,
        roots,
        heads,
        brk_rets,
        succs,
        live,
    }
}

/// Per return site of a `JSR`, the address intervals the instructions its callee runs until
/// it returns (its nested calls' included) may store into (each store's from `at` where it
/// has them, else from its access): none for a callee that runs a `BRK` or an `RTI`. Starts
/// outside `live` are not run.
pub(super) fn mods(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    at: &FxHashMap<u16, Vec<(u32, u32)>>,
    live: &FixedBitSet,
) -> FxHashMap<u16, Vec<(u32, u32)>> {
    let mut memo: FxHashMap<u16, Option<Vec<(u32, u32)>>> = FxHashMap::default();
    let mut out = FxHashMap::default();
    for v in vars.values().flatten() {
        let Flow::Jsr {
            t: crate::analysis::Tg::At(t),
            ret,
        } = v.flow
        else {
            continue;
        };
        let m = memo.entry(t).or_insert_with(|| {
            let mut seen = FxHashSet::default();
            let (mut work, mut ivs) = (vec![t], Vec::new());
            while let Some(pc) = work.pop() {
                if !live.contains(pc as usize) || !seen.insert(pc) {
                    continue;
                }
                let own = || {
                    let accs = vars[&pc].iter().flat_map(|v| &v.acc);
                    accs.filter(|a| a.store && !a.dummy)
                        .map(|a| (a.addr.lo, a.addr.hi))
                        .collect::<Vec<_>>()
                };
                ivs.extend(at.get(&pc).cloned().unwrap_or_else(own));
                for v in vars.get(&pc)? {
                    match &v.flow {
                        Flow::Rts(_) => {}
                        Flow::Brk(_) | Flow::Rti(_) => return None,
                        f => work.extend(flow_succs(f)),
                    }
                }
            }
            let regs = ivs.iter().filter_map(|&(lo, hi)| code.dev_mods(lo, hi));
            let regs: Vec<(u32, u32)> = regs.collect();
            ivs.extend(regs);
            ivs.sort_unstable();
            Some(ivs)
        });
        if let Some(m) = m {
            out.insert(ret, m.clone());
        }
    }
    out
}
