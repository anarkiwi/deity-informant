//! Stack balance, matched returns and application of call summaries.

use super::domain::DATA;
use super::domain::{St, Tab};
use super::expressions::shift;
use crate::addressing::stack_delta;
use crate::analysis::{flow_succs, Flow, Var};
use crate::known::Kb;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

/// What a call target's body does: its `RTS`s (reached without passing through nested calls,
/// which are summarized by their return sites, nor through starts outside `live`), whether
/// the stack height at every one is the entry's and the nested calls' targets. A `BRK` calls
/// its handlers, whose `RTI` at their entry height returns past its signature byte; `rti`
/// analyses such a handler, its `RTI`s its returns.
struct Frame {
    rts: Vec<u16>,
    balanced: bool,
    callees: Vec<u16>,
}

fn frame(
    vars: &FxHashMap<u16, Vec<Var>>,
    t: u16,
    disp: &FxHashSet<u16>,
    rti: bool,
    live: &FixedBitSet,
) -> Frame {
    let mut f = Frame {
        rts: Vec::new(),
        balanced: true,
        callees: Vec::new(),
    };
    let mut height: FxHashMap<u16, i32> = FxHashMap::default();
    let mut work = vec![(t, 0i32)];
    while let Some((pc, h)) = work.pop() {
        if !live.contains(pc as usize) {
            continue;
        }
        if let Some(&old) = height.get(&pc) {
            f.balanced &= old == h;
            continue;
        }
        height.insert(pc, h);
        for v in &vars[&pc] {
            match &v.flow {
                Flow::Next(n) => match stack_delta(v.op) {
                    Some(d) => work.push((*n, h + d)),
                    None => f.balanced = false,
                },
                Flow::Rti(_) if rti && h == 0 => f.rts.push(pc),
                Flow::Rts(ts) if disp.contains(&pc) && h != 0 => {
                    work.extend(ts.iter().map(|&n| (n, h + 2)))
                }
                Flow::Rti(ts) if disp.contains(&pc) => work.extend(ts.iter().map(|&n| (n, h + 3))),
                Flow::Rts(_) if rti => f.balanced = false,
                Flow::Rts(_) => {
                    f.rts.push(pc);
                    f.balanced &= h == 0;
                }
                Flow::Jsr { t, ret } => {
                    f.callees.extend(t.all());
                    work.push((*ret, h));
                }
                Flow::Brk(ts)
                    if !rti && !ts.is_empty() && vars.contains_key(&pc.wrapping_add(2)) =>
                {
                    for &t in ts {
                        let g = frame(vars, t, disp, true, live);
                        f.balanced &= g.balanced && !g.rts.is_empty();
                        f.callees.extend(g.callees);
                    }
                    work.push((pc.wrapping_add(2), h));
                }
                Flow::Rti(_) | Flow::Brk(_) => f.balanced = false,
                fl => work.extend(flow_succs(fl).into_iter().map(|n| (n, h))),
            }
        }
    }
    f
}

/// Where `RTS`s and `RTI`s may return besides their facts' targets.
#[derive(Clone, Default, PartialEq)]
pub(super) struct Returns {
    /// Every return site each one may reach, for loop detection.
    pub(super) edges: FxHashMap<u16, Vec<u16>>,
    /// Those that may pop more than their callee pushed: they reach every return site.
    pub(super) wild: FxHashSet<u16>,
    /// The return sites of the calls whose callee reaches an `RTS` with its entry's stack
    /// height: an `RTS` in the context of one returns to that site only.
    pub(super) covers: FxHashMap<u16, FxHashSet<u16>>,
    pub(super) all: Vec<u16>,
}

pub(super) fn returns(
    vars: &FxHashMap<u16, Vec<Var>>,
    matched: bool,
    disp: &FxHashSet<u16>,
    live: &FixedBitSet,
) -> Returns {
    let mut calls: Vec<(u16, u16)> = Vec::new();
    for v in vars.values().flatten() {
        if let Flow::Jsr { t, ret } = &v.flow {
            calls.extend(t.all().iter().map(|&t| (t, *ret)));
        }
    }
    let mut r = Returns {
        all: calls.iter().map(|c| c.1).collect(),
        ..Returns::default()
    };
    r.all.sort_unstable();
    r.all.dedup();
    let frames: FxHashMap<u16, Frame> = calls
        .iter()
        .map(|&(t, _)| (t, frame(vars, t, disp, false, live)))
        .collect();
    let mut ok: FxHashMap<u16, bool> = frames.iter().map(|(&t, f)| (t, f.balanced)).collect();
    while let Some(t) = frames
        .iter()
        .find(|&(t, f)| ok[t] && f.callees.iter().any(|c| !ok[c]))
        .map(|(&t, _)| t)
    {
        ok.insert(t, false);
    }
    for &(t, ret) in &calls {
        for &p in &frames[&t].rts {
            if ok[&t] && matched {
                r.covers.entry(p).or_default().insert(ret);
                r.edges.entry(p).or_default().push(ret);
            } else {
                r.wild.insert(p);
            }
        }
    }
    for (&pc, vs) in vars.iter().filter(|e| !disp.contains(e.0)) {
        if vs
            .iter()
            .any(|v| matches!(v.flow, Flow::Rti(_)) || !matched && matches!(v.flow, Flow::Rts(_)))
        {
            r.wild.insert(pc);
        }
    }
    for &p in &r.wild {
        r.edges.insert(p, r.all.clone());
    }
    r
}

/// The caller's state after a call that left `ret`, given the state `call` it made the call in:
/// a register the callee left at its entry value plus an offset is the caller's plus that. A
/// flag's predicate on a register holds of the value the callee returns it with.
pub(super) fn apply(ret: &St, call: &St, linked: bool, kept: Option<&[(u32, u32)]>) -> St {
    let mut s = ret.clone();
    s.runs &= call.runs;
    // What a byte indexes the callee may have stored into.
    let stale = |t: &mut Tab| {
        if let Tab::T { ix, .. } = t {
            *ix = ix.unbyte();
        }
    };
    s.arm = call.arm.filter(|_| linked);
    if let Some(a) = s.arm.as_mut() {
        stale(&mut a.lo);
        stale(&mut a.hi);
    }
    if linked {
        s.stored = [
            call.stored[0] | ret.stored[0],
            call.stored[1] | ret.stored[1],
        ];
        (s.push, s.pv, s.above, s.depth) = (call.push, call.pv, call.above, call.depth);
        s.push
            .iter_mut()
            .chain(&mut s.above)
            .flatten()
            .for_each(stale);
        // The tracked bytes the callee stores into none of keep what they held at the call.
        if let Some(m) = kept {
            let free = |x: u16| !m.iter().any(|&(lo, hi)| (lo..=hi).contains(&(x as u32)));
            s.mem.retain(|e| !free(e.0));
            s.mem
                .extend(call.mem.iter().filter(|e| free(e.0)).map(|&(a, mut t, i)| {
                    t.iter_mut().for_each(stale);
                    (a, t, i)
                }));
            s.mem.sort_unstable_by_key(|e| e.0);
            s.mset_keep(|m| !free(m));
            s.mset.extend(call.mset.iter().filter(|e| free(e.0)));
            s.mset.sort_unstable_by_key(|e| e.0);
        }
    } else {
        (s.push, s.pv, s.above, s.depth) = ([None; 3], [None; 3], [None; 2], None);
    }
    for r in 0..DATA {
        s.rel[r] = None;
        if let Some((b, off)) = ret.rel[r] {
            s.env[r] = shift(call.env[b as usize], off);
            s.kb[r] = s.kb[r].meet(Kb::of(s.env[r]));
            s.set[r] = call.set[b as usize].map(|x| x.shifted(off));
            s.rel[r] = call.rel[b as usize].map(|(b0, o0)| (b0, o0.wrapping_add(off)));
        }
    }
    s
}
