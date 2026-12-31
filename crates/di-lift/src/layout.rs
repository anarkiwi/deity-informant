//! Function plans, specialization and call graph layout.

use super::coverage::Runs;
use super::export::{sorted, sorted_set};
use super::stack::{exposed, extent, ind_ptr, sites, stack_stores, zone_checks};
use super::{analysis, certified, declared, func, inst, inst_index, plan, vsa, Opts};
use crate::addressing::is_stack_op;
use crate::analysis::{discover, AccessKey, Entry, Facts, Flow, Iv, PAGE1};
use crate::bank::BankMap;
use crate::func::H;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

/// The copies of a class node `pcs` that never ran where others did, at an instruction whose
/// access forms its address and every copy that ran has the facts' addresses for: they trap
/// before it, so its access is made only by copies that ran. The copies keep the bounds they
/// share, so they still fold.
pub(super) fn class_guard(
    g: &analysis::Graph,
    pcs: &[Option<u16>],
    ran: &FixedBitSet,
    own: &FxHashMap<AccessKey, Iv>,
) -> Vec<u16> {
    let copies: Vec<(u16, &analysis::Var)> = (pcs.iter().flatten())
        .filter_map(|&p| g.vars.get(&p).and_then(|v| v.first()).map(|v| (p, v)))
        .collect();
    let live = || copies.iter().filter(|c| ran.contains(c.0 as usize));
    let n = copies.first().map_or(0, |c| c.1.acc.len());
    let bounded = (0..n).any(|i| {
        let formed =
            (copies.iter()).any(|c| c.1.acc.get(i).is_some_and(|a| a.addr.lo != a.addr.hi));
        formed && live().all(|c| own.contains_key(&(c.0, c.1.op, i)))
    });
    match bounded {
        true => (copies.iter())
            .filter(|c| !ran.contains(c.0 as usize))
            .map(|c| c.0)
            .collect(),
        false => Vec::new(),
    }
}

/// Per instruction start, the instructions the discovery transfers into it from, by a
/// fall-through, a branch, a jump or an `RTS`/`RTI` to its targets, that are not among the run
/// facts' `arms`, in no copy of a class of copies (`copies`) either: an arm any copy takes is
/// the class's.
pub(super) fn joins<'v>(
    vars: impl Iterator<Item = (u16, &'v [analysis::Var])>,
    arms: &FxHashSet<(u16, u16)>,
    copies: &FxHashMap<u16, Vec<Option<u16>>>,
) -> FxHashMap<u16, Vec<u16>> {
    let taken = |q: u16, t: u16| {
        arms.contains(&(q, t))
            || (copies.get(&q).zip(copies.get(&t))).is_some_and(|(a, b)| {
                a.len() == b.len()
                    && (a.iter().zip(b))
                        .any(|e| matches!(e, (Some(x), Some(y)) if arms.contains(&(*x, *y))))
            })
    };
    let mut out: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    for (pc, vs) in vars {
        let mut to: Vec<u16> = (vs.iter())
            .flat_map(|v| match &v.flow {
                Flow::Jsr { .. } | Flow::Brk(_) => Vec::new(),
                f => analysis::flow_succs(f),
            })
            .collect();
        to.sort_unstable();
        to.dedup();
        for t in to.into_iter().filter(|&t| !taken(pc, t)) {
            out.entry(t).or_default().push(pc);
        }
    }
    out
}

/// A bit set over the address space holding `xs`.
pub(super) fn addr_bits(xs: impl IntoIterator<Item = u16>) -> FixedBitSet {
    let mut b = FixedBitSet::with_capacity(0x10000);
    b.extend(xs.into_iter().map(usize::from));
    b
}

/// One lift's inputs as its phases take them.
pub(super) struct Cx<'a> {
    pub(super) inp: analysis::Input<'a>,
    /// The entries' pcs.
    pub(super) roots: Vec<u16>,
    pub(super) opts: &'a Opts,
    pub(super) held: FixedBitSet,
}

impl<'a> Cx<'a> {
    pub(super) fn new(
        img: &'a [u8; 0x10000],
        entries: &[Entry],
        volatile: &'a [(u32, u32)],
        facts: &Facts,
        opts: &'a Opts,
        bank: Option<&'a BankMap>,
        solves: &'a vsa::Solves,
    ) -> Self {
        let loads = (opts.ran_accesses.iter())
            .filter(|e| !e.1)
            .map(|e| (e.0, e.2.clone()));
        let facts = Facts {
            loads: sorted(loads),
            ..facts.clone()
        };
        Cx {
            roots: entries.iter().map(|e| e.pc).collect(),
            inp: analysis::Input::new(img, declared(entries), facts, volatile, opts, bank, solves),
            opts,
            held: addr_bits(opts.held.iter().copied()),
        }
    }

    /// Copies of one routine are folded into an instance function ([`Opts::fold`]).
    fn fold(&self) -> bool {
        self.opts.fold && !self.opts.cycles && self.inp.facts.starts.is_empty()
    }

    /// The copies of the instructions that ran are folded with them ([`Runs::classes`]).
    pub(super) fn folds(&self) -> bool {
        self.fold() && self.inp.bank.is_none()
    }

    /// Bounds the accesses of `g` by the addresses the run facts give them ([`certified`]).
    fn bind(&self, g: &mut analysis::Graph, runs: &Runs) {
        let (o, volatile) = (self.opts, self.inp.volatile);
        let held = certified::held(o.loaded, &g.written, &o.holds, volatile);
        let block = (held.filter(|_| o.started)).map_or(Vec::new(), |(lo, hi)| {
            certified::data_block(g, Iv { lo, hi: hi - 1 })
        });
        let shared = addr_bits(runs.mixed.iter().flatten().flatten().copied());
        certified::bind(g, &runs.executed, &runs.ran, &shared, o, &block);
    }

    /// Bounds the accesses of `g` by the run facts, where `runs` holds them of a lift with a
    /// declared entry SP over flat memory, and checks what may reach a volatile page.
    fn place(&self, g: &mut analysis::Graph, runs: Option<&Runs>) {
        if self.opts.entry_sp.is_none() {
            return;
        }
        let certified = self.inp.bank.is_none() && !self.opts.ran_accesses.is_empty();
        if let Some(runs) = runs.filter(|_| certified) {
            self.bind(g, runs);
        }
        g.zones = analysis::zones(self.inp.volatile);
        zone_checks(g, &self.inp.free);
    }
}

/// The functions planned over an analysed program and where their stack bytes live.
pub(super) struct Layout {
    pub(super) g: analysis::Graph,
    pub(super) plans: Vec<func::Plan>,
    /// Every set of copies the fold considered ([`inst::find_report`]).
    pub(super) classes: Vec<inst::Candidate>,
    /// Function index of each callee per entry configuration.
    pub(super) fidx: FxHashMap<(u16, u8), u32>,
    /// Per function, the functions it calls.
    pub(super) callees: Vec<Vec<u32>>,
    /// Per function, the functions it reaches through one or more calls.
    reach: Vec<FixedBitSet>,
    /// Functions in a call-graph cycle.
    pub(super) recursive: FixedBitSet,
    /// The `[lo, hi]` page-1 addresses each instruction reached in the facts; with a declared
    /// entry SP, each store the certified runs show in the stack ([`stack_stores`]).
    pub(super) seen: FxHashMap<u16, (u16, u16)>,
    /// Per function, the slot indices whose stack bytes it may keep in slot registers.
    pub(super) slots: Vec<FixedBitSet>,
    /// Unguarded page-1 accesses that may hit a stack byte kept out of memory.
    pub(super) sites: usize,
    /// Only pushes and pulls reach page 1.
    pub(super) private: bool,
}

impl Layout {
    fn new(cx: &Cx, g: analysis::Graph, given: &FxHashSet<u16>) -> Self {
        let (img, entries) = (&g.img, cx.inp.entries.len());
        let (mut plans, classes) = plan(
            img,
            &g,
            &cx.roots,
            &cx.inp.facts,
            cx.inp.bank,
            cx.inp.volatile,
            cx.fold(),
            given,
        );
        let fidx: FxHashMap<(u16, u8), u32> = (plans.iter().enumerate().skip(entries))
            .filter(|(_, p)| p.inst.is_none())
            .map(|(i, p)| ((p.pc, p.entry[0]), i as u32))
            .collect();
        let ifidx = inst_index(&plans);
        let callees: Vec<Vec<u32>> = (plans.iter())
            .map(|p| {
                (p.callees().map(|k| fidx[&k]))
                    .chain(p.insts.values().map(|c| ifidx[c.class as usize]))
                    .collect()
            })
            .collect();
        let reach = reachable(&callees);
        let mut recursive = FixedBitSet::with_capacity(plans.len());
        recursive.extend((0..plans.len()).filter(|&i| reach[i].contains(i)));
        let mut seen: FxHashMap<u16, (u16, u16)> = (cx.inp.facts.page1.iter())
            .map(|&(p, lo, hi)| (p, (lo, hi)))
            .collect();
        if let (Some(s), None) = (cx.opts.entry_sp, cx.inp.bank) {
            let stack = extent(&plans, &fidx, &g, s, &cx.inp.facts.heights);
            seen.extend(stack_stores(&cx.opts.ran_accesses, s, stack));
        }
        for p in plans.iter_mut().take(entries) {
            specialize(cx, &g, &seen, p);
        }
        // Slots: the bytes a function pushes, except in an outermost plan those an access other
        // than a push or pull may hit and those a pull may read before the call pushed them.
        let slots: Vec<FixedBitSet> = (plans.iter().enumerate())
            .map(|(i, p)| {
                if recursive.contains(i) {
                    return FixedBitSet::with_capacity(crate::ir::STACK_LEN);
                }
                let mut s = p.pushed(&g);
                if p.top {
                    s.difference_with(&exposed(img, &g, p, &seen));
                    s.difference_with(&p.pulled_unpushed(&g));
                }
                s
            })
            .collect();
        let sites: usize = (plans.iter().zip(&slots))
            .map(|(p, s)| sites(img, &g, p, s, &seen))
            .sum();
        let private = !cx
            .inp
            .volatile
            .iter()
            .any(|&(lo, hi)| lo < PAGE1.1 && PAGE1.0 < hi)
            && !g
                .code
                .ones()
                .any(|a| (PAGE1.0 as usize..PAGE1.1 as usize).contains(&a))
            && plans
                .iter()
                .all(|p| p.nodes.keys().all(|k| k.1 != H::Unknown))
            && sites == 0;
        Layout {
            g,
            plans,
            classes,
            fidx,
            callees,
            reach,
            recursive,
            seen,
            slots,
            sites,
            private,
        }
    }

    /// Whether variant `v` at `pc`, other than a push or pull, has a load `page1` holds for
    /// (or jumps through a pointer in page 1), and whether a store it holds for.
    fn page1(
        &self,
        pc: u16,
        v: &analysis::Var,
        page1: impl Fn(&analysis::Access) -> bool,
    ) -> (bool, bool) {
        let mut out = (false, false);
        if !is_stack_op(v.op) {
            for a in v.acc.iter().filter(|a| !a.dummy && page1(a)) {
                *(if a.store { &mut out.1 } else { &mut out.0 }) = true;
            }
            out.0 |=
                matches!(v.flow, Flow::JmpInd(_)) && ind_ptr(&self.g.img, &self.g, pc).0.page1();
        }
        out
    }

    /// The variants of the instructions function `p` plans, by pc.
    fn vars<'s>(&'s self, p: &'s func::Plan) -> impl Iterator<Item = (u16, &'s analysis::Var)> {
        p.pcs()
            .flat_map(move |pc| self.g.vars[&pc].iter().map(move |v| (pc, v)))
    }

    /// Callees whose returns check their return address: those whose calls may store into
    /// page 1 when the stack is not private.
    pub(super) fn ret_guard(&self) -> FixedBitSet {
        let mut stores = FixedBitSet::with_capacity(self.plans.len());
        if !self.private {
            stores.extend((self.plans.iter().enumerate()).filter_map(|(i, p)| {
                let mut vs = self.vars(p);
                vs.any(|(pc, v)| self.page1(pc, v, |a| a.page1()).1)
                    .then_some(i)
            }));
        }
        let mut out = stores.clone();
        out.extend((0..self.plans.len()).filter(|&i| !self.reach[i].is_disjoint(&stores)));
        out
    }

    /// Stack bytes below SP are not in memory while the stack is private and a deopt cannot
    /// restore those of returned frames, so pushes also store where a load, whatever the
    /// facts saw, may reach page 1: a read of them is then
    /// exact. A static lift's pointer loads have no zone check: theirs do where the certified
    /// runs `ran` take one to the bytes of its `stack`.
    pub(super) fn shadow(&self, stack: Option<Iv>, ran: &[(u16, bool, Vec<u16>)]) -> bool {
        let read: FxHashSet<u16> = (ran.iter().filter(|e| !e.1))
            .filter(|e| stack.is_some_and(|s| e.2.iter().any(|&a| s.meets(a as u32, a as u32 + 1))))
            .map(|e| e.0)
            .collect();
        let page1 = |pc: u16, a: &analysis::Access| match stack {
            Some(_) => a.page1() || read.contains(&pc) && a.addr.page1(),
            None => a.addr.page1(),
        };
        self.private
            && (self.plans.iter().flat_map(|p| self.vars(p)))
                .any(|(pc, v)| self.page1(pc, v, |a| page1(pc, a)).0)
    }

    /// The constant code bytes: code the program does not write nor the bank map's ROM holds.
    pub(super) fn constcode(&self) -> FixedBitSet {
        let g = &self.g;
        let mut c = g.code.clone();
        c.difference_with(&g.cells);
        c.difference_with(&g.rom_code);
        c
    }

    /// The instruction starts the functions plan (every copy's of an instance function),
    /// ascending.
    pub(super) fn starts(&self) -> Vec<u16> {
        let nodes = self.plans.iter().flat_map(|p| p.nodes.keys().map(|k| k.0));
        let copies = (self.plans.iter().filter_map(|p| p.inst.as_ref())).flat_map(|x| {
            x.c.nodes
                .iter()
                .flat_map(|n| n.pcs.iter().flatten().copied())
        });
        sorted_set(nodes.chain(copies))
    }

    /// The bytes of the planned instructions `starts`.
    pub(super) fn planned(&self, starts: &[u16]) -> FixedBitSet {
        let g = &self.g;
        let mut planned = FixedBitSet::with_capacity(0x10000);
        for &pc in starts {
            for v in &g.vars[&pc] {
                let op = match g.cut.contains(pc as usize) {
                    true => g.img[pc as usize],
                    false => v.op,
                };
                for i in 0..di_pcode::Template::of(op).len as u16 {
                    planned.insert(pc.wrapping_add(i) as usize);
                }
            }
        }
        planned
    }
}

/// An entry called at one SP is specialized to it when that keeps more of its pushes out of
/// memory; to the declared entry SP always.
fn specialize(cx: &Cx, g: &analysis::Graph, seen: &FxHashMap<u16, (u16, u16)>, p: &mut func::Plan) {
    let img = &g.img;
    if let Some(s) = cx.opts.entry_sp {
        p.refine(g, img, s);
        return;
    }
    let sp = cx.inp.facts.entry_sp.iter().find(|e| e.0 == p.pc);
    let Some(&[s]) = sp.map(|e| &e.1[..]) else {
        return;
    };
    let pushed = p.pushed(g);
    let kept = |q: &func::Plan| {
        let mut k = pushed.clone();
        k.difference_with(&exposed(img, g, q, seen));
        k.count_ones(..)
    };
    let mut r = p.clone();
    r.refine(g, img, s);
    if kept(&r) > kept(p) {
        *p = r;
    }
}

/// Per function, the functions it reaches through one or more calls.
fn reachable(callees: &[Vec<u32>]) -> Vec<FixedBitSet> {
    (0..callees.len())
        .map(|i| {
            let mut seen = FixedBitSet::with_capacity(callees.len());
            let mut work: Vec<u32> = callees[i].clone();
            while let Some(c) = work.pop() {
                if !seen.put(c as usize) {
                    work.extend(&callees[c as usize]);
                }
            }
            seen
        })
        .collect()
}

/// Analyses and plans the program, again without the facts' stack heights when they leave
/// the stack in memory.
/// With `hold`, None where a store of the program may write a byte it holds
/// ([`analysis::Hold::settle`]): the lift is to start again from what it holds then.
pub(super) fn layout(
    cx: &Cx,
    mut runs: Option<&mut Runs>,
    mut hold: Option<&mut analysis::Hold>,
    mut capture: Option<&mut Vec<crate::Discovery>>,
) -> Option<Layout> {
    let o = cx.opts;
    let mut matched = true;
    loop {
        let reach = o.entry_sp.map(|_| vsa::Wanted {
            held: &cx.held,
            driven: o.driven.as_deref(),
        });
        let executed = runs.as_deref().map(|r| r.executed.clone());
        let idle = (runs.as_deref()).map_or_else(FixedBitSet::new, |r| r.unproven.clone());
        // The class copies are the cut graph's, to a fixpoint: a graph they extend is found
        // anew, so they are looked for before its pointer reach is.
        let folds = cx.folds();
        let mut record = |g: &analysis::Graph| {
            if let Some(rows) = capture.as_deref_mut() {
                rows.push(crate::Discovery {
                    graph: g.clone(),
                    matched,
                    reason: "classes",
                });
            }
        };
        let extends = |g: &analysis::Graph| {
            let r = runs.as_deref_mut().filter(|_| folds);
            let retry = r.is_some_and(|r| r.classes(g, &cx.roots));
            if retry {
                record(g);
            }
            retry
        };
        let found = discover(&cx.inp, matched, reach, executed.as_ref(), &idle, extends);
        let Some(mut g) = found else {
            continue;
        };
        record(&g);
        if let Some(r) = runs.as_deref_mut() {
            if folds && r.classes(&g, &cx.roots) {
                continue;
            }
            r.apply(&mut g, o);
        }
        let runs_ref = runs.as_deref();
        cx.place(&mut g, runs_ref);
        let mut finish = |reason| {
            if let Some(rows) = capture.as_deref_mut() {
                rows.last_mut().unwrap().reason = reason;
            }
        };
        if hold.as_deref_mut().is_some_and(|h| h.settle(&g)) {
            finish("hold");
            return None;
        }
        let none = FxHashSet::default();
        let given = runs_ref.map_or(none, |r| r.entries_of(&g));
        let l = Layout::new(cx, g, &given);
        if l.private || !matched {
            finish("accepted");
            return Some(l);
        }
        finish("stack");
        matched = false;
    }
}

/// The registers each entry is tested on at its start: those the host checks are taken, not
/// tested ([`Opts::checked`]).
pub(super) fn tested(entries: &[Entry], checked: bool) -> Vec<Entry> {
    (entries.iter())
        .map(|e| Entry {
            regs: (e.regs.iter())
                .filter(|r| !checked || r.0 > di_pcode::reg::Y)
                .cloned()
                .collect(),
            ..e.clone()
        })
        .collect()
}

/// The port registers every call of the outermost plan `p` was seen entered with, when they
/// were always the same.
pub(super) fn entry_port(facts: &Facts, p: &func::Plan) -> Option<(u8, u8)> {
    let e = facts.entry_port.iter().find(|e| e.0 == p.pc && p.top)?;
    match e.1[..] {
        [r] => Some(r),
        _ => None,
    }
}
