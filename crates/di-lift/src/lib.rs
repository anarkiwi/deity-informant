//! Whole-program lifting of 6502/6510 code to optimized, executable P-Code.
//!
//! [`lift`] takes the entry-state memory image, entry points, volatile address ranges and
//! [`Facts`] from running the program, and returns a [`Program`]: functions of basic blocks
//! of P-Code in which code bytes the program writes are memory reads, `JSR`/`RTS` pairs that
//! provably balance are `CALL`/`RETURN`, cycles are counted in a register, and every
//! assumption is guarded by a deopt to the reference interpreter. [`Runner`] executes one.

mod addressing;
pub mod analysis;
pub mod bank;
pub mod carry;
mod certified;
mod coverage;
pub mod dev;
pub mod dispatch;
pub mod emit;
pub mod exec;
mod export;
pub mod func;
pub mod inst;
pub mod ir;
pub mod jit;
pub mod known;
pub mod lanes;
mod layout;
mod memo;
pub mod once;
pub mod opt;
pub mod par;
pub mod prof;
pub mod scev;
mod stack;
mod steps;
pub mod vsa;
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
use rustc_hash::{FxHashMap, FxHashSet};

/// Lift options.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Opts {
    /// Optimize (otherwise the emitted P-Code as is).
    pub optimize: bool,
    /// Count cycles: `CY`, cycle-budget checks, volatile accesses at their cycle.
    pub cycles: bool,
    /// The SP every entry is called at (after its return address), as a calling convention
    /// rather than an observation: outermost plans are specialized to it, pointer stores
    /// are checked to stay out of the volatile pages too, and while the stack is private only
    /// a store that may hit the stack bytes the program can hold is checked, against those
    /// bytes (*Stack extent*).
    pub entry_sp: Option<u8>,
    /// The volatile addresses whose reads have effects (none: every volatile address): a
    /// throw-away read that may reach none of them is not made.
    pub sensitive: Option<Vec<u16>>,
    /// The `[lo, hi)` the program was loaded to: tables end at its end at the latest
    /// (*Static proofs*, *Table extents*).
    pub loaded: Option<(u32, u32)>,
    /// Lift copies of one routine that differ only in their operands as one function taking
    /// the copy's index ([`inst`]); without facts and a bank map only.
    pub fold: bool,
    /// The variables the host's init leaves (`(address, values over its runs)`, one per run in
    /// run order): bytes the image holds one run's values of, whose values the lift does not
    /// take (*Init*).
    pub free: Vec<(u16, Vec<u8>)>,
    /// Bytes the host's init stored that hold one value after it on every run, the image's:
    /// data the program has past its image, as the bytes of `free` are (*Init*).
    pub held: Vec<u16>,
    /// Hold constant the bytes of `free` holding one value on every run that no store of the
    /// program may write ([`analysis::Hold`]): `held`, `known` and `driven` (where given) are
    /// taken from them, `free` without them.
    pub hold: bool,
    /// Each entry runs once, from `img` (a host's init): a store into code makes cells only of
    /// the instructions that may run after it in the same call, and needs no code check of the
    /// others, which ran or never run (*Init*).
    pub once: bool,
    /// What the volatile addresses answer ([`dev`]).
    pub devices: dev::Devices,
    /// Runs `[lo, hi)` of bytes past the program the host holds as data besides those the
    /// lift's stores write (another lift's stores, a host's init's): its
    /// data block holds them ([`certified`]).
    pub holds: Vec<(u32, u32)>,
    /// The host checks the entries' declared `A`, `X` and `Y` values before each call: the
    /// analysis takes them, and no entry guard tests them.
    pub checked: bool,
    /// Bytes of `free` and every value each may hold after the host's init: its entry byte
    /// and the values of the init's stores that may write it, each of known addresses and
    /// values.
    pub known: Vec<(u16, Vec<u8>)>,
    /// The host calls the entries in a loop after its init, which leaves these values in
    /// these bytes whatever the data (`Program::exit` of its lift): each entry starts from the
    /// driver head ([`vsa`]).
    pub driven: Option<Vec<(u16, Vec<u8>)>>,
    /// The entries are lifted from start states, apart from the prologue that left them: the
    /// accesses that stay in the data block are plain accesses into it ([`certified`]).
    pub started: bool,
    /// The instruction starts the run facts show ran: any other is lifted as none, a path
    /// to it a deopt ([`why::Kind::Unrun`]); none: every reached instruction is lifted.
    pub ran: Option<Vec<u16>>,
    /// With [`Opts::ran`], the transfers the run facts record: a branch arm none records is
    /// a deopt ([`why::Kind::Unrun`]), and a computed transfer the code does not resolve goes
    /// to the targets they record.
    pub ran_edges: Vec<(u16, u16)>,
    /// With [`Opts::ran`], the branch arms `(branch, target)` none records that are
    /// unreachable (awhbitahl's synthetic facts' sides the code alone rules out): the branch
    /// goes to its other arm, no deopt.
    pub unreachable: Vec<(u16, u16)>,
    /// Instructions left out of `ran` that no run facts prove: a copy of one of
    /// [`Opts::proving`] is taken to have run ([`Runs::proven`]).
    pub unproven: Vec<u16>,
    /// The instructions the certified runs make, whose copies among [`Opts::unproven`] run.
    pub proving: Vec<u16>,
    /// With [`Opts::ran`], per access site `(pc, store)` the addresses it reached in the
    /// certified runs: each access of the instruction takes those inside its interval as its
    /// proven bound. With [`Opts::entry_sp`] and no bank they are every access the runs make,
    /// and bound the data accesses in place of the static pointer model ([`certified`]).
    pub ran_accesses: Vec<(u16, bool, Vec<u16>)>,
    /// Per instruction loading through a pointer whose accesses the facts tell apart, those of
    /// its [`Opts::ran_accesses`] its data access takes: a pointer's own bytes may be data.
    pub ran_data: Vec<(u16, Vec<u16>)>,
    /// Per start state (as `free` orders them) those of [`Opts::ran_accesses`] its own runs
    /// may make: another state's stores leave its code as it holds it ([`steps`]); none: any.
    pub ran_states: Vec<Vec<(u16, bool, Vec<u16>)>>,
    /// The values the certified runs fetch of an instruction byte their stores patch: a byte
    /// not here is unbounded.
    pub ran_fetches: Vec<(u16, Vec<u8>)>,
    /// The store instructions made only inside their table objects (a translation's table
    /// extents): none is forwarded into a load ([`ir::mem::GUARD`]).
    pub guarded: Vec<u16>,
    /// The fields of the cells the translation decides (darc-cyty's): per byte of a field,
    /// the field's number. Copies of one routine whose cells lie in different fields are no
    /// instance class ([`inst`]).
    pub fields: Vec<(u16, u32)>,
}

impl Opts {
    /// These options with the bytes `h` holds constant: `held` those, `known` and `driven`
    /// (where given) the bytes of `free` of one value it lets go, each with every value
    /// `known` gives it besides (the values the runs leave it at any call), `free` the
    /// others.
    fn holding(&self, h: &analysis::Hold) -> Opts {
        let more: FxHashMap<u16, &Vec<u8>> = self.known.iter().map(|(a, v)| (*a, v)).collect();
        let known: Vec<(u16, Vec<u8>)> = (h.known().into_iter())
            .map(|(a, mut v)| {
                v.extend(more.get(&a).into_iter().copied().flatten());
                v.sort_unstable();
                v.dedup();
                (a, v)
            })
            .collect();
        Opts {
            free: h.free(),
            held: h.held.ones().map(|a| a as u16).collect(),
            driven: self.driven.as_ref().map(|_| known.clone()),
            known,
            hold: false,
            ..self.clone()
        }
    }
}

impl Default for Opts {
    fn default() -> Self {
        Opts {
            optimize: true,
            cycles: false,
            entry_sp: None,
            sensitive: None,
            loaded: None,
            fold: false,
            free: Vec::new(),
            held: Vec::new(),
            hold: false,
            once: false,
            devices: dev::Devices::default(),
            holds: Vec::new(),
            checked: false,
            known: Vec::new(),
            driven: None,
            started: false,
            ran: None,
            ran_edges: Vec::new(),
            unreachable: Vec::new(),
            unproven: Vec::new(),
            proving: Vec::new(),
            ran_accesses: Vec::new(),
            ran_data: Vec::new(),
            ran_states: Vec::new(),
            ran_fetches: Vec::new(),
            guarded: Vec::new(),
            fields: Vec::new(),
        }
    }
}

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

/// Runs `[lo, hi)` of the strictly ascending values `vs`.
pub fn runs(vs: impl IntoIterator<Item = u32>) -> Vec<(u32, u32)> {
    let mut runs: Vec<(u32, u32)> = Vec::new();
    for a in vs {
        match runs.last_mut() {
            Some(r) if r.1 == a => r.1 = a + 1,
            _ => runs.push((a, a + 1)),
        }
    }
    runs
}

/// Inclusive runs `[lo, hi]` of the strictly ascending values `vs`.
pub fn inclusive_runs(vs: impl IntoIterator<Item = u32>) -> Vec<(u32, u32)> {
    let mut v = runs(vs);
    v.iter_mut().for_each(|r| r.1 -= 1);
    v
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
    loop {
        let o = hold
            .as_ref()
            .map_or_else(|| opts.clone(), |h| opts.holding(h));
        let cx = Cx::new(img, entries, volatile, facts, &o, bank, solves);
        if let Some(p) = lift_holding(&cx, facts, hold.as_mut(), capture.as_deref_mut()) {
            return p;
        }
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
