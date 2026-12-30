//! Whole-program discovery: reachable instruction variants from the entries, code cells
//! (code bytes the program writes) by a fixpoint over static store analysis and observed
//! writes, and per-access address intervals.

use crate::bank::Back;
use crate::steps::Steps;
use di_pcode::{CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::{BTreeMap, BTreeSet};

mod decode;
mod graph;
mod inputs;
mod intervals;
mod returns;
pub use self::decode::{entry_config, flow_succs, operand_bytes, operands};
use self::decode::{ran_targets, Ctx};
use self::graph::{guarded, kept};
pub use self::graph::{page1_check, AccessKey, Check, Flow, Graph, Tg, Var, Vars, CUT_OP};
use self::inputs::indexed_writes;
pub use self::inputs::{observed, pointer_pairs, stored, Hold, Input};
pub(crate) use self::intervals::indexed;
pub use self::intervals::{
    absint, absint_known, absint_ranges, byte_ivs, iv_op, slot_iv, slot_range, zones, Access, Env,
    Iv, Ptr, PAGE1, PAGE1_IV, TOP_ENV,
};
use self::returns::{carried, After};

/// An entry point and optional live-in register values (`lift()` register index, values),
/// guarded at entry.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Entry {
    pub pc: u16,
    pub regs: Vec<(usize, Vec<u8>)>,
}

impl Entry {
    /// The registers at its first instruction: its declared intervals.
    pub fn env(&self) -> Env {
        let mut env = TOP_ENV;
        for (r, vals) in &self.regs {
            if let (Some(&lo), Some(&hi), true) =
                (vals.iter().min(), vals.iter().max(), *r < env.len())
            {
                env[*r] = Iv {
                    lo: lo as u32,
                    hi: hi as u32,
                };
            }
        }
        env
    }
}

/// What running the program showed: executed instruction starts, executed `(pc, next pc)`
/// transfers, the values stored to each address, the instructions whose accesses reached page
/// 1 with the lowest and highest page-1 address each reached, the stack heights each instruction start was seen at
/// (SP minus SP at its call's entry as integers: pushes negative, an SP set below a wrap far
/// negative), per entry the SP values (after its return address) it was called at, the bank
/// configurations each instruction start ran in, per entry the port registers
/// `(dir, data)` at its calls, and per load instruction the addresses it read (sorted by
/// instruction, ascending).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Facts {
    pub starts: Vec<u16>,
    pub edges: Vec<(u16, u16)>,
    pub writes: Vec<(u16, Vec<u8>)>,
    pub page1: Vec<(u16, u16, u16)>,
    pub heights: Vec<(u16, Vec<i16>)>,
    pub entry_sp: Vec<(u16, Vec<u8>)>,
    pub banks: Vec<(u16, Vec<u8>)>,
    pub entry_port: Vec<(u16, Vec<(u8, u8)>)>,
    pub loads: Vec<(u16, Vec<u16>)>,
}

/// Discover the program reachable from `entries` relative to `img`. With a bank map each start
/// is decoded in the configuration it first ran in (else the one it is first reached in), its
/// bytes from ROM where that configuration maps ROM.
///
/// The code cells, their value sets and the targets of computed transfers found from the code
/// ([`crate::dispatch`]) are a joint least fixpoint from none: each round decodes the program
/// they give and analyses it, and they only grow. `loaded` is the `[lo, hi)` the program was
/// loaded to, where tables end at the latest. An `RTS`/`RTI` whose pulled address the code
/// gives targets for jumps through it within the same fixpoint; which computed transfers stay
/// unresolved (to the targets the certified runs took, else their facts') is decided on a
/// converged program, and the fixpoint is recomputed until that does not grow. The bytes of the
/// `volatile` ranges are never constant: a device answers any value, what `devices` gives. With
/// `reach` the graph holds the address hulls of pointer loads. `free` holds the variables the
/// host's init leaves: bytes of unknown value (their values over its runs, in run order), as the
/// facts' writes are. With `once` each entry runs once from `img`: a store makes cells only of the
/// code bytes of the instructions that may run after it ([`After`]) and needs no code check.
/// The stores of the instructions `idle` at other than one address write nothing. None where `extends` says of the graph,
/// before its pointer reach is found, that it is to be found anew.
pub fn discover(
    inp: &Input,
    matched: bool,
    reach: Option<crate::vsa::Wanted>,
    executed: Option<&FixedBitSet>,
    idle: &FixedBitSet,
    extends: impl FnOnce(&Graph) -> bool,
) -> Option<Graph> {
    let _span = crate::prof::span("discover");
    let (img, entries, facts, loaded, volatile) = (
        inp.img,
        &inp.entries[..],
        &inp.facts,
        inp.loaded,
        inp.volatile,
    );
    let mut edges: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    for &(p, q) in &facts.edges {
        edges.entry(p).or_default().push(q);
    }
    for v in edges.values_mut() {
        v.sort_unstable();
        v.dedup();
    }
    let mut took: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    if let Some(x) = executed {
        for &(p, q) in inp.ran_edges.iter().filter(|e| x.contains(e.1 as usize)) {
            took.entry(p).or_default().push(q);
        }
    }
    let steps = match (executed, inp.bank) {
        (Some(x), None) => Steps::new(&inp.runs(), x),
        _ => Steps::default(),
    };
    // Run once from the image, an entry no input decides runs one path: its instructions'
    // operands are those of that run.
    let ran = match (inp.once, entries, inp.bank, inp.entry_sp) {
        (true, [e], None, Some(sp)) => {
            let mut input = FixedBitSet::with_capacity(0x10000);
            input.insert_range(..);
            if let Some((lo, hi)) = loaded {
                input.set_range(lo as usize..(hi as usize).min(0x10000), false);
            }
            for &(lo, hi) in volatile {
                input.insert_range(lo as usize..(hi as usize).min(0x10000));
            }
            input.extend(facts.writes.iter().map(|w| w.0 as usize));
            input.union_with(&inp.free_bits);
            crate::once::run(img, e, sp, &input).unwrap_or_default()
        }
        _ => crate::once::Ran::default(),
    };
    let mut fix = Fixpoint {
        inp,
        ran,
        executed,
        idle,
        matched,
        edges,
        carried: carried(img, &took),
        took,
        steps,
        failed: FxHashSet::default(),
        reach,
        constant: {
            let mut c = FixedBitSet::with_capacity(0x10000);
            if let Some((lo, hi)) = loaded {
                c.insert_range(lo as usize..(hi as usize).min(0x10000));
            }
            for &(lo, hi) in volatile {
                c.set_range(lo as usize..(hi as usize).min(0x10000), false);
            }
            for a in facts
                .writes
                .iter()
                .map(|w| w.0)
                .chain(inp.free.keys().copied())
            {
                c.set(a as usize, false);
            }
            c
        },
    };
    // Fewer constant bytes only raise the rounds' least fixpoint: the next run's rounds start
    // from where the last converged. A failed jump drops targets, so its run starts from none.
    let mut from: Option<Start> = None;
    loop {
        let (mut g, jumps, start) = fix.run(from.as_ref());
        // Bytes read as constant that a store with an address set may write are not.
        let mut w = g.written.clone();
        let bad: Vec<usize> = g
            .tables
            .iter()
            .map(|&a| a as usize)
            .filter(|&a| w.contains(a) && fix.constant.contains(a))
            .collect();
        if !bad.is_empty() {
            w.intersect_with(&fix.constant);
            fix.constant.difference_with(&w);
            from = Some(start);
            continue;
        }
        // Nor are the table bytes a store from a constant base plus an index with no address
        // set may write: any of its interval.
        let iw = indexed_writes(&g);
        let indexed: Vec<usize> = g
            .tables
            .iter()
            .map(|&a| a as usize)
            .filter(|&a| fix.constant.contains(a) && iw.contains(a))
            .collect();
        if !indexed.is_empty() {
            for a in indexed {
                fix.constant.set(a, false);
            }
            from = Some(start);
            continue;
        }
        let failed: Vec<u16> = (jumps.iter())
            .filter(|(_, j)| **j == crate::dispatch::Jump::Fail)
            .map(|(&pc, _)| pc)
            .chain(fix.refuted(&g, &jumps))
            .filter(|pc| !fix.failed.contains(pc))
            .collect();
        if failed.is_empty() {
            if fix.reach.is_some() && extends(&g) {
                return None;
            }
            fix.reach(&mut g);
            return Some(g);
        }
        fix.failed.extend(failed);
        from = None;
    }
}

/// Where the rounds of [`Fixpoint::run`] start: the code cells, their values, the targets,
/// the narrowed jumps, the stores' address sets and the stores that lost theirs.
type Start = (
    FixedBitSet,
    FxHashMap<u16, BTreeSet<u8>>,
    FxHashMap<u16, BTreeSet<u16>>,
    FxHashSet<u16>,
    crate::vsa::Aimed,
    FxHashSet<(u16, u8, usize)>,
);

/// The inner fixpoint of [`discover`] for given unresolved transfers.
struct Fixpoint<'a> {
    inp: &'a Input<'a>,
    matched: bool,
    edges: FxHashMap<u16, Vec<u16>>,
    /// Per site, the starts the certified runs went to from it ([`crate::Opts::ran_edges`]).
    took: FxHashMap<u16, Vec<u16>>,
    /// The returns of the certified runs through an address memory carried ([`carried`]).
    carried: FxHashSet<(u16, u16)>,
    /// What the runs executed at the starts their states hold different code at.
    steps: Steps,
    /// The transfers whose targets the code does not give, or gives without one the certified
    /// runs took ([`Fixpoint::refuted`]).
    failed: FxHashSet<u16>,
    /// Loaded bytes taken as constant: those no store with an address set wrote in an
    /// earlier round, nor the facts.
    constant: FixedBitSet,
    /// What the address hulls of pointer loads take, when wanted.
    reach: Option<crate::vsa::Wanted<'a>>,
    /// The operands of the one run no input decides ([`crate::once`]).
    ran: crate::once::Ran,
    /// The instruction starts the run facts show ran ([`crate::Opts::ran`]).
    executed: Option<&'a FixedBitSet>,
    /// Instructions whose stores are taken to write nothing.
    idle: &'a FixedBitSet,
}

impl Fixpoint<'_> {
    /// The computed transfers of `g` the certified runs took to a target it leaves out: the
    /// code gives others (`jumps`), or takes an `RTS`/`RTI` to return to its calls alone, the
    /// runs' calls the lift leaves out ([`crate::Opts::ran`]) included and those that never
    /// reach it ([`carried`]) not.
    fn refuted(&self, g: &Graph, jumps: &FxHashMap<u16, crate::dispatch::Jump>) -> Vec<u16> {
        let rets: FxHashSet<u16> = (g.vars.iter())
            .flat_map(|(&pc, vs)| vs.iter().map(move |v| (pc, v)))
            .filter_map(|(pc, v)| match v.flow {
                Flow::Jsr { ret, .. } => Some(ret),
                Flow::Brk(_) => Some(pc.wrapping_add(2)),
                _ => None,
            })
            .chain(self.inp.ran_edges.iter().filter_map(|&(pc, _)| {
                match Template::of(self.inp.img[pc as usize]).ctrl {
                    CtrlKind::Jsr => Some(pc.wrapping_add(3)),
                    CtrlKind::Brk => Some(pc.wrapping_add(2)),
                    _ => None,
                }
            }))
            .collect();
        (self.took.iter())
            .filter(|(pc, to)| {
                let vs = g.vars.at(**pc);
                let returns = !jumps.contains_key(pc)
                    && (vs.iter()).any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)));
                let known = |t: &u16| {
                    returns && rets.contains(t) && !self.carried.contains(&(**pc, *t))
                        || vs.iter().any(|v| flow_succs(&v.flow).contains(t))
                };
                (returns || jumps.contains_key(pc)) && !to.iter().all(known)
            })
            .map(|(&pc, _)| pc)
            .collect()
    }

    /// The pointer reach of the program `g` the rounds settled on, when wanted.
    fn reach(&self, g: &mut Graph) {
        let Some(r) = self.reach else {
            return;
        };
        let inp = self.inp;
        let mut written = g.written.clone();
        written.union_with(r.held);
        let given = crate::vsa::Given {
            reach: true,
            drive: r.driven.filter(|_| !inp.once),
            exit: inp.once,
            steps: Some(&self.steps),
            ..inp.given(&self.constant, &written, &g.aimed, &self.ran)
        };
        let an = crate::vsa::analyze(&g.img, &g.cells, &mut g.vars, self.matched, &g.disp, &given);
        (g.reach, g.proven, g.regs, g.runs) = (an.reach, an.proven, an.regs, an.runs);
        g.exit = an.exit.unwrap_or_default();
        g.steady = an.steady;
        g.bases = an.bases;
        g.nocode.extend(an.bounded.keys().copied());
        g.bounded = an.bounded;
        guarded(g);
        // An index guard whose register holds only values inside its range on every run is
        // not emitted: the accesses keep the intervals it gave them, and the bytes loads read
        // must keep their bounds.
        let regs = &g.regs;
        let n = g.guards.len();
        g.guards.retain(|pc, &mut (r, ok)| {
            let held = regs
                .get(pc)
                .map(|x| crate::vsa::Bits::from_words(x[r as usize]));
            !held.is_some_and(|h| h.hull().is_some_and(|iv| ok.lo <= iv.lo && iv.hi <= ok.hi))
        });
        let guards = &g.guards;
        g.extents.retain(|pc, _| guards.contains_key(pc));
        if g.guards.len() < n {
            g.kept = kept(g, &an.bound, inp.volatile);
        }
    }

    fn run(&self, from: Option<&Start>) -> (Graph, FxHashMap<u16, crate::dispatch::Jump>, Start) {
        let inp = self.inp;
        let (img, entries, facts, bank) = (inp.img, &inp.entries[..], &inp.facts, inp.bank);
        let seen: FxHashMap<u16, u8> = match bank {
            Some(_) => facts.banks.iter().map(|(p, c)| (*p, c[0])).collect(),
            None => FxHashMap::default(),
        };
        let (observed, free_bits) = (&inp.values, &inp.free_bits);
        let mut cells = FixedBitSet::with_capacity(0x10000);
        // The bytes of the runs' instructions the start states differ in are cells whatever is
        // found: taken as the image's, they would give instructions no state holds.
        cells.extend(
            (self.steps.code())
                .filter(|a| observed.contains_key(a))
                .map(usize::from),
        );
        let mut values = observed.clone();
        let mut stat: FxHashMap<u16, BTreeSet<u16>> = FxHashMap::default();
        let mut narrowed: FxHashSet<u16> = FxHashSet::default();
        let mut aimed = crate::vsa::Aimed::default();
        let mut lost: FxHashSet<(u16, u8, usize)> = FxHashSet::default();
        if let Some(f) = from {
            (cells, values, stat, narrowed, aimed, lost) = f.clone();
        }
        // The stores' address sets, each round taken as what the stores write: a store keeps
        // its set while every round finds one, growing to the sets found; one a round finds
        // none for (or no store) is dropped for good, so the rounds end at sets that hold of
        // the states computed with them.
        loop {
            let mut cimg = Box::new(*img);
            let mut rom_code = FixedBitSet::with_capacity(0x10000);
            let mut cfg: FxHashMap<u16, u8> = FxHashMap::default();
            let mut vars: FxHashMap<u16, Vec<Var>> = FxHashMap::default();
            let mut cut = FixedBitSet::with_capacity(0x10000);
            let mut work: Vec<(u16, u8)> = entries
                .iter()
                .map(|e| (e.pc, bank.map_or(0, |m| entry_config(m, img, facts, e.pc))))
                .collect();
            while let Some((pc, c)) = work.pop() {
                if vars.contains_key(&pc) {
                    continue;
                }
                let c = seen.get(&pc).copied().unwrap_or(c);
                if let Some(m) = bank.filter(|m| m.back(c, pc) == Back::Rom) {
                    for i in 0..Template::of(m.rom[pc as usize]).len as u16 {
                        let a = pc.wrapping_add(i);
                        if m.back(c, a) == Back::Rom {
                            cimg[a as usize] = m.rom[a as usize];
                            rom_code.insert(a as usize);
                        }
                    }
                }
                cfg.insert(pc, c);
                let vec = |a: u16| match bank {
                    Some(m) if m.back(c, a) == Back::Rom => m.rom[a as usize],
                    _ => img[a as usize],
                };
                let ctx = Ctx {
                    img: &cimg,
                    cells: &cells,
                    edges: &self.edges,
                    took: &self.took,
                    steps: &self.steps,
                    fetches: if self.executed.is_some() && bank.is_none() {
                        inp.fetches
                    } else {
                        &[]
                    },
                    failed: &self.failed,
                    stat: &stat,
                    values: &values,
                    brk: u16::from_le_bytes([vec(0xfffe), vec(0xffff)]),
                };
                let vs: Vec<Var> = if self.executed.is_some_and(|x| !x.contains(pc as usize)) {
                    // Never run: a one-byte stop holding nothing of the instruction.
                    cut.insert(pc as usize);
                    vec![Var {
                        op: CUT_OP,
                        flow: Flow::Jam,
                        acc: Vec::new(),
                    }]
                } else {
                    ctx.opcodes(pc)
                        .into_iter()
                        .map(|op| Var {
                            op,
                            flow: ctx.flow(pc, op),
                            acc: Vec::new(),
                        })
                        .collect()
                };
                work.extend(vs.iter().flat_map(|v| flow_succs(&v.flow)).map(|t| (t, c)));
                vars.insert(pc, vs);
            }
            let mut code = FixedBitSet::with_capacity(0x10000);
            for (&pc, vs) in &vars {
                // An instruction that never ran keeps its bytes the program's code.
                let len = |v: &Var| {
                    let op = if cut.contains(pc as usize) {
                        cimg[pc as usize]
                    } else {
                        v.op
                    };
                    Template::of(op).len as u16
                };
                for v in vs {
                    for i in 0..len(v) {
                        code.insert(pc.wrapping_add(i) as usize);
                    }
                }
            }
            // An `RTS`/`RTI` jumps through the address its code pushed where the code gives its
            // targets: the return sites ∪ those targets grow with the fixpoint.
            let disp: FxHashSet<u16> = stat
                .keys()
                .copied()
                .filter(|pc| {
                    vars.get(pc).is_some_and(|vs| {
                        vs.iter()
                            .any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)))
                    })
                })
                .collect();
            let none = FixedBitSet::new();
            let given = crate::vsa::Given {
                steps: Some(&self.steps),
                ..inp.given(&self.constant, &none, &aimed, &self.ran)
            };
            let mut an = crate::vsa::analyze(&cimg, &cells, &mut vars, self.matched, &disp, &given);
            let facts_only =
                crate::certified::aim(&mut an.stores, &vars, &inp.ran_at, self.steps.own());
            // An idle store at one address keeps it: its copies patch theirs there.
            for st in (an.stores.iter_mut())
                .filter(|s| self.idle.contains(s.pc as usize))
                .filter(|s| s.addrs.as_ref().is_none_or(|a| a.len() != 1))
            {
                st.addrs = Some(Vec::new());
            }
            let mut written: FxHashMap<u16, BTreeSet<u8>> = FxHashMap::default();
            let mut later = After::new(&vars, entries, inp.once);
            for st in &an.stores {
                let late = later.of(st.pc);
                for &a in st.addrs.iter().flatten() {
                    if late.is_some_and(|l| !l.contains(a as usize)) {
                        continue;
                    }
                    let s = written.entry(a).or_default();
                    match an.cellvals.get(&a) {
                        Some(Some(v)) => s.extend(v),
                        // A cell of unknown values (its entry byte the host init's) still
                        // takes the values the stores of known values write as variants.
                        _ if st.deps.is_empty() => {
                            s.extend(st.vals.iter().flatten());
                            s.extend(st.pairs.iter().flatten().filter(|p| p.0 == a).map(|p| p.1));
                        }
                        _ => {}
                    }
                }
            }
            let mut next = FixedBitSet::with_capacity(0x10000);
            let mut nvalues = observed.clone();
            for a in code.ones().filter(|&a| !rom_code.contains(a)) {
                let a16 = a as u16;
                let st = written.get(&a16);
                if observed.contains_key(&a16) || st.is_some() {
                    next.insert(a);
                    nvalues
                        .entry(a16)
                        .or_default()
                        .extend(st.into_iter().flatten());
                }
            }
            // Monotone: cells, their values, targets, address sets and dropped stores only
            // grow, in finite lattices, so the fixpoint terminates.
            next.union_with(&cells);
            for (a, v) in &values {
                nvalues.entry(*a).or_default().extend(v);
            }
            let mut nstat = stat.clone();
            for (&pc, j) in &an.jumps {
                if let (crate::dispatch::Jump::Targets(t, _, _, _), false) =
                    (j, self.failed.contains(&pc))
                {
                    let kept = ran_targets(self.executed, t);
                    if kept.len() < t.len() {
                        narrowed.insert(pc);
                    }
                    nstat.entry(pc).or_default().extend(kept);
                }
            }
            let mut naimed = crate::vsa::Aimed::default();
            for s in &an.stores {
                let k = (s.pc, s.op, s.ai);
                match (&s.addrs, lost.contains(&k)) {
                    (Some(a), false) => {
                        let mut v: Vec<u16> = a.clone();
                        v.extend(aimed.get(&k).into_iter().flatten());
                        v.sort_unstable();
                        v.dedup();
                        naimed.insert(k, v);
                    }
                    (None, false) if aimed.contains_key(&k) => {
                        lost.insert(k);
                    }
                    _ => {}
                }
            }
            lost.extend(aimed.keys().filter(|k| !naimed.contains_key(k)));
            if next == cells && nvalues == values && nstat == stat && naimed == aimed {
                let start = (
                    cells.clone(),
                    values.clone(),
                    stat.clone(),
                    narrowed.clone(),
                    aimed.clone(),
                    lost.clone(),
                );
                let pull_clear = crate::vsa::pull_clear(&vars, entries);
                let tables: BTreeSet<u16> = an
                    .jumps
                    .iter()
                    .filter(|(pc, _)| !self.failed.contains(pc))
                    .flat_map(|(_, j)| match j {
                        crate::dispatch::Jump::Targets(_, b, _, _) => b.clone(),
                        crate::dispatch::Jump::Fail => Vec::new(),
                    })
                    .chain(an.reads.iter().copied())
                    .collect();
                let mut constcode = code.clone();
                constcode.difference_with(&cells);
                constcode.difference_with(&rom_code);
                constcode.extend(tables.iter().map(|&a| a as usize));
                let mut closed = FixedBitSet::with_capacity(0x10000);
                let mut vals = FxHashMap::default();
                for a in cells.ones() {
                    // A start's opcodes are closed only where none of its values is left out.
                    let vs = vars.get(&(a as u16)).filter(|_| !cut.contains(a));
                    let lifted = |o: &u8| vs.is_none_or(|vs| vs.iter().any(|v| v.op == *o));
                    let v = an.cellvals.get(&(a as u16)).and_then(Option::as_ref);
                    if let Some(v) = v.filter(|v| v.iter().all(lifted)) {
                        closed.insert(a);
                        vals.insert(a as u16, v.clone());
                    }
                }
                // Run once, a store meets constant code only where it ran or never runs: one
                // with an address set makes cells of the rest, one of an interval needs a
                // check where it may hit a table or code that may run after it.
                let nocode = an
                    .stores
                    .iter()
                    .filter(|s| match &s.addrs {
                        Some(a) => inp.once || a.iter().all(|&x| !constcode.contains(x as usize)),
                        None => later.of(s.pc).is_some_and(|l| {
                            (s.addr.lo as usize..=s.addr.hi.min(0xffff) as usize).all(|x| {
                                !constcode.contains(x)
                                    || !l.contains(x) && !tables.contains(&(x as u16))
                            })
                        }),
                    })
                    .map(|s| (s.pc, s.op, s.ai))
                    .collect();
                let dispatch: FxHashMap<u16, (u16, Vec<u16>)> = {
                    let mut by: BTreeMap<Vec<u16>, Vec<u16>> = BTreeMap::new();
                    for (&pc, vs) in &vars {
                        if let [Var {
                            flow:
                                Flow::Jsr {
                                    t: Tg::Calc(fs), ..
                                },
                            ..
                        }] = &vs[..]
                        {
                            if !fs.is_empty() && fs.iter().all(|f| vars.contains_key(f)) {
                                by.entry(fs.clone()).or_default().push(pc);
                            }
                        }
                    }
                    // Keyed by a site no call or entry enters (its key names a function).
                    let entered: FxHashSet<u16> = vars
                        .values()
                        .flatten()
                        .flat_map(|v| match &v.flow {
                            Flow::Jsr { t, .. } => t.all().to_vec(),
                            _ => Vec::new(),
                        })
                        .chain(entries.iter().map(|e| e.pc))
                        .collect();
                    by.into_iter()
                        .filter_map(|(fs, sites)| {
                            let key = *sites.iter().filter(|s| !entered.contains(s)).min()?;
                            Some(sites.into_iter().map(move |s| (s, (key, fs.clone()))))
                        })
                        .flatten()
                        .collect()
                };
                let mut sels: FxHashMap<u16, crate::dispatch::Selector> = (an.sels.iter())
                    .filter(|(pc, _)| !self.failed.contains(pc))
                    .map(|(&pc, x)| (pc, x.clone()))
                    .collect();
                let mut served: BTreeMap<u16, Vec<u16>> = BTreeMap::new();
                for (&s, d) in &dispatch {
                    served.entry(d.0).or_default().push(s);
                }
                for (key, sites) in served {
                    let one = (sites.iter())
                        .map(|s| sels.get(s).cloned())
                        .reduce(crate::dispatch::meet_sel)
                        .flatten();
                    match one {
                        Some(x) => sels.insert(key, x),
                        None => sels.remove(&key),
                    };
                }
                let mut ran_sets: FxHashMap<(u16, bool), BTreeSet<u16>> = FxHashMap::default();
                // An access through operand cells the one run gives reaches the
                // address their bytes make.
                for (&pc, o) in &self.ran {
                    let t = Template::of(o[0]);
                    let celled =
                        (1..t.len as u16).any(|i| cells.contains(pc.wrapping_add(i) as usize));
                    if !celled
                        || !vars
                            .get(&pc)
                            .is_some_and(|vs| vs.iter().any(|v| v.op == o[0]))
                    {
                        continue;
                    }
                    let mut acc = Vec::new();
                    absint(
                        t.ops(),
                        [Some(o[1]), Some(o[2])],
                        &mut TOP_ENV.clone(),
                        &mut acc,
                    );
                    for x in acc.iter().filter(|x| !x.dummy) {
                        if let Some(a) = x.addr.value() {
                            ran_sets.entry((pc, x.store)).or_default().insert(a as u16);
                        }
                    }
                }
                // An access through self-modified operand bytes reaches the addresses the
                // certified runs give it, never a product of its operand bytes' values.
                for (&pc, vs) in vars.iter() {
                    let Some(v) = vs.first() else {
                        continue;
                    };
                    let len = Template::of(v.op).len as u16;
                    if !(1..len).any(|i| cells.contains(pc.wrapping_add(i) as usize)) {
                        continue;
                    }
                    for store in [false, true] {
                        if let Some(at) = inp.ran_at.get(&(pc, store)) {
                            ran_sets.entry((pc, store)).or_default().extend(at);
                        }
                    }
                }
                let mut extents: FxHashMap<u16, Vec<crate::why::Extent>> = FxHashMap::default();
                let g = Graph {
                    ran_ops: self.steps.own().clone(),
                    vectors: self.steps.vectors().clone(),
                    ran_code: self.steps.held().to_vec(),
                    reach: FxHashMap::default(),
                    bases: FxHashMap::default(),
                    proven: FxHashMap::default(),
                    runs: Vec::new(),
                    regs: FxHashMap::default(),
                    kept: Vec::new(),
                    bounded: FxHashMap::default(),
                    exit: Vec::new(),
                    steady: Vec::new(),
                    disp,
                    vars,
                    cut,
                    arms: None,
                    dead: FxHashSet::default(),
                    joins: FxHashMap::default(),
                    guarded: FxHashSet::default(),
                    fields: inp.fields.clone(),
                    cells,
                    free: free_bits.clone(),
                    code,
                    edges: self.edges.clone(),
                    img: cimg,
                    rom_code,
                    cfg,
                    data: FxHashMap::default(),
                    zones: vec![PAGE1],
                    from: an.from,
                    live: an.live,
                    dec: an.dec,
                    pull_clear,
                    ind: an.ind,
                    narrowed,
                    stat: stat
                        .into_iter()
                        .map(|(pc, t)| (pc, t.into_iter().collect()))
                        .collect(),
                    origins: an
                        .jumps
                        .iter()
                        .filter(|(pc, _)| !self.failed.contains(pc))
                        .filter_map(|(&pc, j)| match j {
                            crate::dispatch::Jump::Targets(_, _, _, o) => Some((pc, o.clone())),
                            crate::dispatch::Jump::Fail => None,
                        })
                        .collect(),
                    sels,
                    carried: an.carried.clone(),
                    nocode,
                    closed,
                    vals,
                    known: (an.cellvals.iter())
                        .filter_map(|(&a, v)| Some((a, v.clone()?)))
                        .collect(),
                    guards: {
                        // Index guards: what the program reads past its tables' extents.
                        let mut gs: FxHashMap<u16, (u8, Iv)> = FxHashMap::default();
                        let jumped = an.jumps.iter().filter(|(pc, _)| !self.failed.contains(pc));
                        let from_jumps = jumped.flat_map(|(_, j)| match j {
                            crate::dispatch::Jump::Targets(_, _, g, _) => g.clone(),
                            crate::dispatch::Jump::Fail => Vec::new(),
                        });
                        for x in an.guards.iter().copied().chain(from_jumps) {
                            let e = gs.entry(x.pc).or_insert((x.reg, x.ok));
                            if e.0 == x.reg {
                                let ext = extents.entry(x.pc).or_default();
                                if !ext.contains(&x.ext) {
                                    ext.push(x.ext);
                                }
                            }
                            if let (true, Some(m)) = (e.0 == x.reg, crate::vsa::meet(e.1, x.ok)) {
                                e.1 = m;
                            }
                        }
                        gs
                    },
                    extents,
                    past: an.past.clone(),
                    dispatch,
                    ptr_sets: {
                        let mut m: FxHashMap<u16, BTreeSet<u16>> = FxHashMap::default();
                        for ((pc, _, _), w) in &an.ptrs {
                            m.entry(*pc).or_default().extend(w);
                        }
                        m
                    },
                    addr_sets: {
                        let mut m: FxHashMap<(u16, bool), BTreeSet<u16>> = FxHashMap::default();
                        for ((pc, _, _), a) in an.loads.iter().chain(&an.indexed) {
                            m.entry((*pc, false)).or_default().extend(a);
                        }
                        for s in
                            (an.stores.iter()).filter(|s| !facts_only.contains(&(s.pc, s.op, s.ai)))
                        {
                            if let Some(a) = s.addrs.as_ref().filter(|a| a.len() > 1) {
                                m.entry((s.pc, true)).or_default().extend(a);
                            }
                        }
                        for (k, a) in ran_sets {
                            m.entry(k).or_default().extend(a);
                        }
                        m
                    },
                    written: {
                        // The host init's stores are stores with address sets too.
                        let mut w = free_bits.clone();
                        for s in &an.stores {
                            w.extend(s.addrs.iter().flatten().map(|&a| a as usize));
                        }
                        w
                    },
                    tables,
                    aimed,
                };
                return (g, an.jumps, start);
            }
            aimed = naimed;
            cells = next;
            values = nvalues;
            stat = nstat;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The data access of opcode `op` (operand bytes `b`, `X` and `Y` as given).
    fn data_access(op: u8, b: [Option<u8>; 2], x: Iv, y: Iv) -> Access {
        let mut env = TOP_ENV;
        env[di_pcode::reg::X] = x;
        env[di_pcode::reg::Y] = y;
        let mut acc = Vec::new();
        absint(Template::of(op).ops(), b, &mut env, &mut acc);
        *acc.iter().rev().find(|a| !a.dummy).unwrap()
    }

    #[test]
    fn a_return_through_an_address_pushed_back_is_no_return() {
        let mut img = [0u8; 0x10000];
        img[0x1000..0x1007].copy_from_slice(&[0x20, 0x00, 0x20, 0x20, 0x10, 0x20, 0x60]);
        img[0x2000] = 0x60;
        img[0x2010..0x2012].copy_from_slice(&[0xea, 0x60]);
        img[0x3000] = 0x60;
        let took: FxHashMap<u16, Vec<u16>> = [
            (0x1000, vec![0x2000]),
            (0x1003, vec![0x2010]),
            (0x2000, vec![0x1003]),
            (0x2010, vec![0x2011]),
            (0x2011, vec![0x1006]),
            (0x3000, vec![0x1003, 0x1006, 0x4000]),
        ]
        .into_iter()
        .collect();
        let want = FxHashSet::from_iter([(0x3000, 0x1003), (0x3000, 0x1006)]);
        assert_eq!(carried(&img, &took), want);
    }

    #[test]
    fn a_byte_the_runs_store_is_never_held() {
        let free = vec![
            (0x7c, vec![0xff, 0xff]),
            (0x7d, vec![1, 1]),
            (0x7e, vec![1, 2]),
        ];
        let h = Hold::new(&free, &[0x7c]);
        assert!(!h.held.contains(0x7c) && h.held.contains(0x7d) && !h.held.contains(0x7e));
        assert_eq!(h.known(), vec![(0x7c, vec![0xff])]);
    }

    #[test]
    fn pointer_pair_and_index_are_found_through_y_and_x() {
        let b = [Some(0xfb), None];
        let y = Iv { lo: 0, hi: 7 };
        let a = data_access(0xb1, b, Iv::full(1), y);
        let p = a.ptr.unwrap();
        assert_eq!(
            (p.lo, p.hi, p.idx),
            (Some(Iv::exact(0xfb)), Iv::exact(0xfc), 7)
        );
        assert!(a.addr.meets(0x100, 0x200));
        let a = data_access(0xb1, [Some(0xff), None], Iv::full(1), Iv::full(1));
        assert_eq!(a.ptr.unwrap().hi, Iv::exact(0));
        let a = data_access(0xa1, b, Iv::exact(2), Iv::full(1));
        assert_eq!(a.ptr.unwrap().hi, Iv::exact(0xfe));
        let a = data_access(0xa1, b, Iv { lo: 0, hi: 3 }, Iv::full(1));
        let p = a.ptr.unwrap();
        assert_eq!((p.hi, p.idx), (Iv { lo: 0xfc, hi: 0xff }, 0));
    }

    #[test]
    fn the_pointer_itself_and_other_modes_have_no_pointer() {
        let b = [Some(0xfb), Some(0x20)];
        for op in [0xad, 0xbd, 0xb9, 0xa5, 0xb5] {
            assert_eq!(
                data_access(op, b, Iv::full(1), Iv::full(1)).ptr,
                None,
                "{op:x}"
            );
        }
        let a = data_access(0xb1, [None, None], Iv::full(1), Iv::exact(3));
        assert_eq!(a.ptr.unwrap().hi, Iv::full(1));
        assert_eq!(a.ptr.unwrap().idx, 3);
    }

    #[test]
    fn flags_written_by_their_templates() {
        let (c, z) = (di_pcode::reg::C, di_pcode::reg::Z);
        use crate::addressing::writes;
        assert!(writes(0x69, c) && writes(0xe6, z) && !writes(0xe6, c));
        assert!(!writes(0x85, c) && !writes(0x85, z) && writes(0x18, c));
    }

    #[test]
    fn a_store_back_of_the_loaded_byte_is_marked() {
        let mut env = TOP_ENV;
        let mut acc = Vec::new();
        absint(
            Template::of(0xe6).ops(),
            [Some(0xfc), None],
            &mut env,
            &mut acc,
        );
        let stores: Vec<bool> = acc.iter().filter(|a| a.store).map(|a| a.back).collect();
        assert_eq!(stores, [true, false]);
    }
}
