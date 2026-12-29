//! Return paths and the instructions reachable after a store.

use super::decode::flow_succs;
use super::graph::Vars;
use super::graph::{Flow, Var};
use super::Entry;
use di_pcode::{CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

/// The `(RTS or RTI, target)` transfers of the certified runs `took` that go to the return
/// site of a `JSR` whose routine never reaches them, over every transfer the runs made: the
/// program kept the address elsewhere (a routine that saves its caller's stack and one that
/// pushes it back), so it is no return from that call.
pub(super) fn carried(
    img: &[u8; 0x10000],
    took: &FxHashMap<u16, Vec<u16>>,
) -> FxHashSet<(u16, u16)> {
    let ctrl = |pc: u16| Template::of(img[pc as usize]).ctrl;
    let mut reach: FxHashMap<u16, FixedBitSet> = FxHashMap::default();
    let mut out = FxHashSet::default();
    for (&pc, to) in took {
        if !matches!(ctrl(pc), CtrlKind::Rts | CtrlKind::Rti) {
            continue;
        }
        for &t in to {
            let call = t.wrapping_sub(3);
            if ctrl(call) != CtrlKind::Jsr || !took.contains_key(&call) {
                continue;
            }
            let body = reach.entry(call).or_insert_with(|| {
                let mut seen = FixedBitSet::with_capacity(0x10000);
                let mut work = took[&call].clone();
                while let Some(q) = work.pop() {
                    if !seen.put(q as usize) {
                        work.extend(took.get(&q).into_iter().flatten());
                    }
                }
                seen
            });
            if !body.contains(pc as usize) {
                out.insert((pc, t));
            }
        }
    }
    out
}

/// The code bytes of the instructions that may run after an instruction in one call of an
/// entry run once, with calls matched to their returns: those of the routines (the entries,
/// `JSR` and `BRK` targets) holding it from it on, of every routine they call, and of each
/// caller from the call's return site on, once the routine returns. Memoized per
/// instruction; `None` when entries are not run once.
pub(super) struct After<'a> {
    vars: &'a FxHashMap<u16, Vec<Var>>,
    /// Per routine, its own instructions (a call continuing at its return site).
    body: FxHashMap<u16, FxHashSet<u16>>,
    /// Per routine, the code bytes of it and of every routine it calls.
    full: FxHashMap<u16, FixedBitSet>,
    /// Per routine, the return sites of its calls.
    sites: FxHashMap<u16, Vec<u16>>,
    memo: FxHashMap<u16, FixedBitSet>,
    once: bool,
}

/// The calls of a flow: its callees and return site.
pub(super) fn call(pc: u16, f: &Flow) -> Option<(Vec<u16>, u16)> {
    match f {
        Flow::Jsr { t, ret } => Some((t.all().to_vec(), *ret)),
        Flow::Brk(t) => Some((t.clone(), pc.wrapping_add(2))),
        _ => None,
    }
}

impl<'a> After<'a> {
    pub(super) fn new(vars: &'a FxHashMap<u16, Vec<Var>>, entries: &[Entry], once: bool) -> Self {
        let mut sites: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        let mut roots: Vec<u16> = entries.iter().filter(|_| once).map(|e| e.pc).collect();
        for (&pc, v) in vars
            .iter()
            .filter(|_| once)
            .flat_map(|(p, vs)| vs.iter().map(move |v| (p, v)))
        {
            if let Some((ts, ret)) = call(pc, &v.flow) {
                for t in ts {
                    sites.entry(t).or_default().push(ret);
                    roots.push(t);
                }
            }
        }
        roots.sort_unstable();
        roots.dedup();
        let body: FxHashMap<u16, FxHashSet<u16>> =
            roots.iter().map(|&t| (t, Self::walk(vars, [t]))).collect();
        let mut full = FxHashMap::default();
        for &t in &roots {
            let mut out = FixedBitSet::with_capacity(0x10000);
            let (mut work, mut seen) = (vec![t], FxHashSet::default());
            while let Some(r) = work.pop() {
                if !seen.insert(r) {
                    continue;
                }
                for &p in body.get(&r).into_iter().flatten() {
                    for v in vars.at(p) {
                        for i in 0..Template::of(v.op).len as u16 {
                            out.insert(p.wrapping_add(i) as usize);
                        }
                        work.extend(call(p, &v.flow).into_iter().flat_map(|c| c.0));
                    }
                }
            }
            full.insert(t, out);
        }
        After {
            vars,
            body,
            full,
            sites,
            memo: FxHashMap::default(),
            once,
        }
    }

    /// The instructions reached from `from` without returning: a call continues at its return
    /// site, an `RTS`/`RTI` at its computed targets alone.
    fn walk(
        vars: &FxHashMap<u16, Vec<Var>>,
        from: impl IntoIterator<Item = u16>,
    ) -> FxHashSet<u16> {
        let mut seen = FxHashSet::default();
        let mut work: Vec<u16> = from.into_iter().collect();
        while let Some(p) = work.pop() {
            if !seen.insert(p) {
                continue;
            }
            for v in vars.at(p) {
                match call(p, &v.flow) {
                    Some((_, ret)) => work.push(ret),
                    None => work.extend(flow_succs(&v.flow)),
                }
            }
        }
        seen
    }

    pub(super) fn of(&mut self, pc: u16) -> Option<&FixedBitSet> {
        if !self.once {
            return None;
        }
        if !self.memo.contains_key(&pc) {
            let vars = self.vars;
            let mut out = FixedBitSet::with_capacity(0x10000);
            let succs = |p: u16| -> Vec<u16> {
                vars.at(p)
                    .iter()
                    .flat_map(|v| match call(p, &v.flow) {
                        Some((_, ret)) => vec![ret],
                        None => flow_succs(&v.flow),
                    })
                    .collect()
            };
            // Each start is the code after it in every routine holding it.
            let (mut work, mut done) = (vec![(pc, true)], FxHashSet::default());
            while let Some((q, skip)) = work.pop() {
                if !done.insert((q, skip)) {
                    continue;
                }
                let start = if skip { succs(q) } else { vec![q] };
                let seen = Self::walk(vars, start);
                for &p in &seen {
                    for v in vars.at(p) {
                        for i in 0..Template::of(v.op).len as u16 {
                            out.insert(p.wrapping_add(i) as usize);
                        }
                        for c in call(p, &v.flow).into_iter().flat_map(|c| c.0) {
                            if let Some(f) = self.full.get(&c) {
                                out.union_with(f);
                            }
                        }
                    }
                }
                // Returning: each routine holding `q` that `seen` returns from goes back to its
                // callers' return sites.
                let returns = seen.iter().any(|p| {
                    (vars.get(p).into_iter().flatten())
                        .any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)))
                });
                if returns {
                    for (t, b) in &self.body {
                        if b.contains(&q) {
                            for &r in self.sites.get(t).into_iter().flatten() {
                                work.push((r, false));
                            }
                        }
                    }
                }
            }
            self.memo.insert(pc, out);
        }
        self.memo.get(&pc)
    }
}
