//! Whole-program lifting of 6502/6510 code to optimized, executable P-Code.
//!
//! [`lift`] takes the entry-state memory image, entry points, volatile address ranges and
//! [`Facts`] from running the program, and returns a [`Program`]: functions of basic blocks
//! of P-Code in which code bytes the program writes are memory reads, `JSR`/`RTS` pairs that
//! provably balance are `CALL`/`RETURN`, cycles are counted in a register, and every
//! assumption is guarded by a deopt to the reference interpreter. [`Runner`] executes one.

pub mod carry;
mod coverage;
pub mod emit;
use di_pcode::encoding;
pub mod exec;
mod export;
pub mod func;
pub mod ir;
pub mod jit;
pub mod lanes;
mod layout;
pub mod opt;
mod stack;
pub mod why;

pub use analysis::{Entry, Facts};
pub use bank::{Back, BankMap, Banked};
pub use exec::{Backend, Exec, Outcome, Runner};
pub use ir::{Block, Function, LOp, Program, Stats};
pub use jit::Jit;

use self::coverage::Runs;
use self::export::{export, sorted_set};
use self::layout::{entry_port, layout, tested, Cx};
use self::stack::{continuations, extent, unchecked};

use fixedbitset::FixedBitSet;
use func::H;
use rayon::prelude::*;
use rustc_hash::FxHashSet;

pub use di_analysis::nmos::discovery::{
    addressing, analysis, bank, certified, dev, dispatch, inclusive_runs, inst, known, memo, once,
    par, prof, runs, scev, steps, vsa, Opts,
};

/// Lift `entries` of the program in `img` (the memory every entry starts from).
pub fn lift(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
) -> Program {
    lift_with(img, entries, volatile, facts, Opts::default())
}

/// The plan index of each instance function by class.
fn inst_index(plans: &[func::Plan]) -> Vec<u32> {
    let mut out: Vec<(u32, u32)> = plans
        .iter()
        .enumerate()
        .filter_map(|(i, p)| p.inst.as_ref().map(|x| (x.class, i as u32)))
        .collect();
    out.sort_unstable();
    out.into_iter().map(|x| x.1).collect()
}

/// Plans for `entries` of the discovered program `g`: an unexecuted instruction start in a
/// device (a volatile range, or I/O under the bank map), one the interval analysis never
/// reaches whatever the data, and with facts one whose page-1 access cannot be checked, is not planned (edges to
/// it deopt). With a bank map an entry is entered
/// in each configuration its calls were seen in. The instruction starts of `given` are
/// functions besides those `g`'s own calls and shared tails make.
#[allow(clippy::too_many_arguments)]
pub fn plan(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    entries: &[u16],
    facts: &Facts,
    bank: Option<&BankMap>,
    volatile: &[(u32, u32)],
    fold: bool,
    given: &FxHashSet<u16>,
) -> (Vec<func::Plan>, Vec<inst::Candidate>) {
    let starts: FxHashSet<u16> = facts.starts.iter().copied().collect();
    let banned: FxHashSet<u16> = g
        .vars
        .iter()
        .filter(|&(pc, vs)| {
            let device = volatile
                .iter()
                .any(|&(lo, hi)| (lo..hi).contains(&(*pc as u32)))
                || bank.is_some_and(|m| m.back(g.cfg[pc], *pc) == Back::Io);
            !starts.contains(pc)
                && !entries.contains(pc)
                && (device
                    || !g.live.contains(*pc as usize)
                    || !starts.is_empty() && vs.iter().any(|v| unchecked(img, g, *pc, v)))
        })
        .map(|(&pc, _)| pc)
        .collect();
    let roots: Vec<(u16, Vec<u8>)> = entries
        .iter()
        .map(|&pc| {
            let mut cs: Vec<u8> = match bank {
                None => vec![0],
                Some(m) => facts
                    .entry_port
                    .iter()
                    .filter(|e| e.0 == pc)
                    .flat_map(|e| e.1.iter().map(|&(d, v)| m.config(d, v)))
                    .collect(),
            };
            if cs.is_empty() {
                cs.push(g.cfg[&pc]);
            }
            cs.sort_unstable();
            cs.dedup();
            (pc, cs)
        })
        .collect();
    func::plan_all(
        g,
        &roots,
        &func::Seen::new(facts, banned, bank),
        fold,
        given,
    )
}

/// [`lift`] with options.
pub fn lift_with(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
) -> Program {
    lift_banked(img, entries, volatile, facts, opts, None)
}

/// Entries are called with the decimal flag clear unless they declare or set it: guarded at
/// entry, so the arithmetic of code that does not set it is binary (`Graph::dec`).
fn declared(entries: &[Entry]) -> Vec<Entry> {
    entries
        .iter()
        .map(|e| {
            let mut e = e.clone();
            let d = di_pcode::reg::D;
            if !e.regs.iter().any(|r| r.0 == d) {
                e.regs.push((d, vec![0]));
            }
            e
        })
        .collect()
}

/// Union-find with path halving: [`Uf::union`] roots `a`'s class at `b`'s root.
pub(crate) struct Uf(Vec<usize>);

impl Uf {
    pub(crate) fn new(n: usize) -> Self {
        Uf((0..n).collect())
    }
    pub(crate) fn find(&mut self, mut x: usize) -> usize {
        while self.0[x] != x {
            self.0[x] = self.0[self.0[x]];
            x = self.0[x];
        }
        x
    }
    pub(crate) fn union(&mut self, a: usize, b: usize) {
        let (x, y) = (self.find(a), self.find(b));
        self.0[x] = y;
    }
}

/// Optimizes `fs`, with callee summaries where deopts may leave registers dead (no cycles),
/// and records what each may define.
fn optimize(fs: &mut [Function], cx: &opt::Ctx) {
    let run = |fs: &mut [Function], cx: &opt::Ctx| {
        (fs.iter_mut().enumerate()).for_each(|(i, f)| opt::optimize(f, cx, i))
    };
    run(fs, cx);
    let sums = (!cx.cycles && fs.len() > 1).then(|| opt::summarize(fs, cx));
    let cx = opt::Ctx {
        sums: sums.as_deref(),
        ..*cx
    };
    if sums.is_some() {
        run(fs, &cx);
    }
    let defs = opt::summarize(fs, &cx);
    for (f, s) in fs.iter_mut().zip(defs) {
        f.maydef = Some(s.maydef);
    }
}

/// [`lift_with`] over memory seen through `bank` (flat when `None`).
pub fn lift_banked(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
    bank: Option<&BankMap>,
) -> Program {
    lift_observed(img, entries, volatile, facts, opts, bank, None)
}

/// A discovery result before layout applies coverage or changes storage placement.
#[doc(hidden)]
pub struct Discovery {
    pub graph: analysis::Graph,
    pub matched: bool,
    pub reason: &'static str,
}

pub use memo::SolveStats;

/// A single program's VSA memo across field refinements.
pub struct LiftSession {
    scope: Option<(Job, Option<BankMap>, Opts)>,
    solves: vsa::Solves,
}

impl LiftSession {
    pub fn new(verify: bool) -> Self {
        Self {
            scope: None,
            solves: vsa::Solves::tracked(vsa::SOLVES, verify),
        }
    }

    pub fn stats(&self) -> SolveStats {
        self.solves.stats()
    }

    /// Fields constrain copy folding. Re-run discovery with the new fields and
    /// compare each resulting VSA query including all its input variants.
    pub fn lift(
        &mut self,
        job: Job,
        bank: Option<BankMap>,
        mut opts: Opts,
        capture: Option<&mut Vec<Discovery>>,
    ) -> Program {
        let fields = std::mem::take(&mut opts.fields);
        let scope = (job, bank, opts);
        self.solves
            .begin(self.scope.as_ref().is_some_and(|prior| prior != &scope));
        let (job, bank, opts) = self.scope.insert(scope);
        opts.fields = fields;
        let result = lift_using(
            &job.img,
            &job.entries,
            &job.volatile,
            &job.facts,
            opts,
            bank.as_ref(),
            capture,
            &self.solves,
        );
        opts.fields.clear();
        result
    }
}

/// Lift with optional per-attempt discovery checkpoints, including discarded graphs.
#[doc(hidden)]
pub fn lift_observed(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
    bank: Option<&BankMap>,
    capture: Option<&mut Vec<Discovery>>,
) -> Program {
    lift_using(
        img,
        entries,
        volatile,
        facts,
        &opts,
        bank,
        capture,
        &vsa::Solves::new(vsa::SOLVES),
    )
}

#[allow(clippy::too_many_arguments)]
fn lift_using(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: &Opts,
    bank: Option<&BankMap>,
    mut capture: Option<&mut Vec<Discovery>>,
    solves: &vsa::Solves,
) -> Program {
    let mut hold = opts.hold.then(|| {
        let stored: Vec<u16> = (opts.ran_accesses.iter())
            .filter(|(_, store, _)| *store)
            .flat_map(|(_, _, at)| at.iter().copied())
            .collect();
        analysis::Hold::new(&opts.free, &stored)
    });
    let mut remaining = opts.free.len();
    loop {
        let o = hold
            .as_ref()
            .map_or_else(|| opts.clone(), |h| opts.holding(h));
        let cx = Cx::new(img, entries, volatile, facts, &o, bank, solves);
        if let Some(p) = lift_holding(&cx, facts, hold.as_mut(), capture.as_deref_mut()) {
            return p;
        }
        remaining = remaining.checked_sub(1).unwrap_or_else(|| {
            let a = hold
                .as_ref()
                .and_then(|h| h.held.ones().next())
                .unwrap_or(0);
            panic!("held byte refinement did not settle at {a:#06x}")
        });
    }
}

/// [`lift_banked`] of `cx`'s program with the bytes `hold` holds, where given; None where the lift lets go of
/// some ([`layout()`]).
fn lift_holding(
    cx: &Cx,
    facts: &Facts,
    hold: Option<&mut analysis::Hold>,
    capture: Option<&mut Vec<Discovery>>,
) -> Option<Program> {
    let (opts, volatile, bank) = (cx.opts, cx.inp.volatile, cx.inp.bank);
    let mut runs = Runs::new(cx);
    let l = layout(cx, runs.as_mut(), hold, capture)?;
    let (g, plans, private) = (&l.g, &l.plans, l.private);
    let img: &[u8; 0x10000] = &g.img;
    let mut promote = FixedBitSet::with_capacity(plans.len());
    if private {
        promote.insert_range(..);
        promote.difference_with(&l.recursive);
    }
    let kept_bytes = (plans.iter().zip(&l.slots).enumerate().take(cx.roots.len()))
        .map(|(i, (p, s))| {
            let mut k = p.pushed(g);
            if promote.contains(i) {
                k.difference_with(s);
            }
            k.count_ones(..)
        })
        .sum();
    let constcode = l.constcode();
    let mut constant = constcode.clone();
    constant.extend(g.tables.iter().map(|&a| a as usize));
    let stack = (opts.entry_sp)
        .filter(|_| private)
        .map(|s| extent(plans, &l.fidx, g, s, &facts.heights));
    let sh = emit::Shared {
        guarded: opts.guarded.iter().copied().collect(),
        stack,
        img,
        g,
        volatile,
        constcode: emit::prefix(&constant),
        private,
        shadow: l.shadow(stack, &opts.ran_accesses),
        cont: continuations(plans, &l.fidx, &promote, bank.is_some()),
        promote,
        recursive: l.recursive.clone(),
        cycles: opts.cycles,
        ifidx: inst_index(plans),
        fidx: l.fidx.clone(),
        bank,
        ret_guard: l.ret_guard(),
        above: (plans.iter().enumerate())
            .filter(|p| p.1.above)
            .map(|p| p.0)
            .collect(),
        slots: l.slots.clone(),
        carries: carry::alloc(g, plans, &l.callees, &l.recursive),
        seen: l.seen.clone(),
        sensitive: opts.sensitive.as_deref(),
        read: {
            let mut r = g.cells.clone();
            r.union_with(&cx.held);
            r
        },
    };
    let mut stats = Stats {
        cells: g.cells.count_ones(..),
        opcode_cells: (g.cells.ones())
            .filter(|&a| g.vars.contains_key(&(a as u16)))
            .count(),
        code_bytes: constcode.count_ones(..),
        stack_private: private,
        instances: plans.iter().filter(|p| p.inst.is_some()).count(),
        instance_copies: (plans.iter().filter_map(|p| p.inst.as_ref()))
            .map(|x| x.c.copies())
            .sum(),
        page1_sites: l.sites,
        sp_guards: plans.iter().filter(|p| p.sp.is_some()).count(),
        kept_bytes,
        unknown_heights: (plans.iter())
            .map(|p| p.nodes.keys().filter(|k| k.1 == H::Unknown).count())
            .sum(),
        split_nodes: plans.iter().map(|p| p.nodes.len() - p.pcs().count()).sum(),
        recursive: l.recursive.count_ones(..),
        unreached: (facts.starts.iter())
            .filter(|s| !g.vars.contains_key(s))
            .count(),
        calls: l.callees.iter().map(Vec::len).sum(),
        ..Stats::default()
    };
    let tested = tested(&cx.inp.entries, opts.checked);
    let sites = runs.as_ref().map(|r| r.sites_of(plans));
    let mut functions: Vec<Function> = (plans.iter().enumerate())
        .map(|(i, p)| {
            let (mut f, n) = emit::emit(&sh, p, tested.get(i), entry_port(facts, p), i);
            why::imply(&mut f);
            if p.inst.is_none() {
                f.sites = (sites.as_ref())
                    .and_then(|s| s.get(&p.pc))
                    .map_or(0, |&n| n);
            }
            stats.tally(&n);
            stats.emitted_ops += f.blocks.iter().map(|b| b.ops.len()).sum::<usize>();
            f
        })
        .collect();
    if opts.optimize {
        let cx = opt::Ctx {
            img,
            constcode: &constcode,
            volatile,
            cycles: opts.cycles,
            sums: None,
            steady: &g.steady,
        };
        optimize(&mut functions, &cx);
    }
    let ops = || {
        functions
            .iter()
            .flat_map(|f| &f.blocks)
            .flat_map(|b| &b.ops)
    };
    stats.blocks = functions.iter().map(|f| f.blocks.len()).sum();
    if !opts.cycles {
        stats.budget_checks = (functions.iter())
            .map(|f| opt::budget_points(f).count_ones(..))
            .sum();
    }
    stats.ops = ops().count();
    stats.stack_ops = ops()
        .filter(|o| matches!(o.opc, di_pcode::Opc::Load | di_pcode::Opc::Store))
        .filter(|o| o.aux & ir::mem::STACK != 0)
        .count();
    let class_arms = sorted_set(functions.iter().flat_map(|f| f.class_arms.iter().copied()));
    let starts = l.starts();
    let planned = l.planned(&starts);
    let mut code = constcode;
    code.intersect_with(&planned);
    code.extend(g.tables.iter().map(|&a| a as usize));
    Some(Program {
        functions,
        stats,
        class_arms,
        classes: inst::merge(
            &l.classes,
            runs.as_ref().map_or(&[][..], |r| &r.classes[..]),
        ),
        class_run: runs.map(|r| r.class_run).unwrap_or_default(),
        code: code.ones().map(|a| (a as u16, img[a])).collect(),
        ..export(cx, &l, starts, &planned)
    })
}

/// One lift request.
#[derive(PartialEq, Eq)]
pub struct Job {
    pub img: Box<[u8; 0x10000]>,
    pub entries: Vec<Entry>,
    pub volatile: Vec<(u32, u32)>,
    pub facts: Facts,
}

/// Lift many programs in parallel; `tick` runs after each one.
pub fn lift_many(jobs: &[Job], opts: Opts, tick: impl Fn() + Sync) -> Vec<Program> {
    jobs.par_iter()
        .map(|j| {
            let p = lift_with(&j.img, &j.entries, &j.volatile, &j.facts, opts.clone());
            tick();
            p
        })
        .collect()
}
