//! Flow-sensitive interval analysis of the discovered program: per instruction start the
//! interval of every register on every path reaching it, from which each access's address
//! interval follows.
//!
//! The domain is an interval per register. The 6502's flag-setting idioms are kept
//! symbolically: a flag set by comparing `base + k` with a constant is a predicate on `base`,
//! held by every data register that holds `base` plus a shift of its own, so a conditional
//! branch narrows each of them (and the bound on `base` all their intervals give) on each
//! edge before intervals are hulled. Joins are interval hulls; loop heads (targets of depth-first
//! back edges) widen to the next compared-with constant, so every chain is finite.
//!
//! Calls are analysed per call site: a node is an instruction start in the context of the
//! `JSR` return site its function was entered from, and an `RTS` returns to that site only.
//! A callee also records which registers it leaves as `entry value + offset`, so a caller
//! gets its own value back through any number of nested calls. This holds only while a return
//! address is the one a `JSR` pushed: where a function's pushes and pulls do not balance, or
//! the stack is not private (`matched` is false: other stores may rewrite return addresses),
//! an `RTS` may reach any return site and nothing is carried through it. Balance is judged
//! over the starts the analysis reaches with no table taken as constant (whatever the data),
//! repeated while fewer returns are left unpaired.
//!
//! `A`, `X` and `Y` also keep their known bits ([`crate::known`]). For computed jumps
//! ([`crate::dispatch`]) a byte loaded from a constant base plus an index register is tagged
//! with its load while it is in a data register, among the top three stack bytes pushed since
//! the function's entry, or in a tracked byte (the pointer bytes of `JMP (ind)` and `(zp),Y`
//! accesses, the cell operands of jumps) stored at an exact address (so is a constant there);
//! tracked bytes also keep their value intervals, which bound the addresses of the pointer
//! accesses through them. A tag is live while its index register keeps its value; where the
//! register is written, the live tags it indexed become one group (they share an index value)
//! and the group an earlier execution of that write made becomes unrelated. Writes whose
//! groups joins meet form one carry class, a group of its own: the fixpoint reruns until no
//! join meets two classes.
//!
//! `A`, `X` and `Y` keep value sets ([`St::set`]) from loads of constant bytes, and `(zp),Y`
//! pointer pairs the words seeded from their tables with the `Y` values each is accessed with
//! ([`St::pw`]); both are capped at [`CAP`].
//!
//! Memory contents are otherwise unknown: a load yields its full range. The result holds for
//! any machine state in which the entries are called with their declared registers, since only
//! lifted control edges are followed and every other one deopts.

use crate::analysis::{Entry, Flow, Iv, Var, TOP_ENV};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

mod calls;
mod domain;
mod expressions;
mod memory;
mod reach;
mod shape;
mod solver;
mod transfer;
pub use self::domain::Bits;
use self::domain::{join, Thresholds};
pub(crate) use self::domain::{Ix, St, Tab, CAP, NOGRP, NOREG};
pub(crate) use self::expressions::{
    hull, meet, narrow_access, refine, shift, symbolic_in, variants_mut, Sym, MEM, VAR,
};
pub use self::memory::Aimed;
pub(crate) use self::memory::{Code, Seeds};
use self::reach::{bounded_stores, pointer_sets, reach, stores_at, Pass};
pub(crate) use self::reach::{data_runs, prove};
pub use self::reach::{ByAccess, Hulls, Regs};
use self::shape::{shape, Shape};
use self::solver::{exit, fixpoint, head};
pub(crate) use self::solver::{Key, Solves, SOLVES};
pub use self::transfer::pull_clear;
pub(crate) use self::transfer::{step, table};

/// What [`analyze`] finds.
pub struct Analysis {
    /// Per byte every return to the host may leave known whatever the data ([`Given::exit`]),
    /// its values: the immediates and device answers that reach it, never a table's.
    pub exit: Option<Vec<(u16, Vec<u8>)>>,
    /// Per byte the driver head knows, the hull of what it holds wherever the entries run,
    /// whatever the data.
    pub steady: Vec<(u16, Iv)>,
    /// The entries (as in `St::from`) that reach each start.
    pub from: FxHashMap<u16, u64>,
    /// The starts reached whatever the data (no table taken as constant).
    pub live: FixedBitSet,
    /// The starts at which the decimal flag may be set.
    pub dec: FixedBitSet,
    pub ind: Vec<crate::scev::Induction>,
    /// The targets of computed transfers found from the code ([`crate::dispatch`]).
    pub jumps: FxHashMap<u16, crate::dispatch::Jump>,
    /// The jumps among them that select their target by an index register's value.
    pub sels: FxHashMap<u16, crate::dispatch::Selector>,
    /// The instructions and registers of each carry class of more than one, by its least
    /// ([`crate::dispatch::Index::Carry`]).
    pub carried: FxHashMap<(u16, u8), Vec<(u16, u8)>>,
    /// Every store's addresses and values.
    pub stores: Vec<crate::dispatch::Store>,
    /// Index guards the resolved transfers, stored table bytes and unbounded stores need.
    pub guards: Vec<crate::dispatch::Guard>,
    /// The table bytes stored values, pointer stores' addresses and trip bounds were read
    /// from.
    pub reads: std::collections::BTreeSet<u16>,
    /// Per return site, the addresses past it a call's `RTS` returns to (inline arguments).
    pub past: FxHashMap<u16, Vec<u16>>,
    /// The values of each byte some store writes ([`crate::dispatch::cell_values`]).
    pub cellvals: FxHashMap<u16, Option<std::collections::BTreeSet<u8>>>,
    /// Address sets of loads through pointers, by `(pc, opcode, access index)`.
    pub loads: FxHashMap<(u16, u8, usize), Vec<u16>>,
    /// Address sets of loads from an operand plus bounded index registers
    /// ([`crate::dispatch::indexed_loads`]).
    pub indexed: FxHashMap<(u16, u8, usize), Vec<u16>>,
    /// Address hulls of loads through pointers and cell operands, and of their bases (the
    /// index registers zero) (`reach`), while table loads stay inside their extents and
    /// on every run.
    pub reach: Hulls,
    pub proven: Hulls,
    /// Every access of no one address: its hull and its base's (`reach`).
    pub bases: Hulls,
    /// Per instruction start the values `A`, `X` and `Y` hold on every run (`reach`'s proof
    /// pass).
    pub regs: Regs,
    /// Per byte the hull of the values it holds on every run (`reach`'s proof pass; empty
    /// without it).
    pub bound: Vec<Option<Iv>>,
    /// Stores whose index the code does not bound, by `(pc, opcode, access index)`: the run
    /// `[lo, hi)` of data bytes they write ([`bounded_stores`]).
    pub bounded: FxHashMap<(u16, u8, usize), (u32, u32)>,
    /// Every start's successors, a return's being its calls' return sites.
    pub succs: FxHashMap<u16, Vec<u16>>,
    /// Per `(zp),Y` access whose pointer pair holds a set of words on every path, the words
    /// ([`St::pw`]).
    pub ptrs: ByAccess,
    /// The runs `[lo, hi)` of data bytes ([`data_runs`]) of a pass finding pointer reach.
    pub runs: Vec<(u32, u32)>,
}

/// Join the states of each computed transfer over its contexts: the carry classes its index
/// takes in them meet ([`Code::unite`]).
fn transfers_meet(code: &Code, vars: &FxHashMap<u16, Vec<Var>>, state: &FxHashMap<Key, St>) {
    let computed = |pc: &u16| {
        vars[pc].iter().any(|v| {
            crate::dispatch::operand_len(&v.flow) > 0
                || matches!(v.flow, Flow::JmpInd(_) | Flow::Rts(_) | Flow::Rti(_))
        })
    };
    let mut keys: Vec<&Key> = state.keys().filter(|k| computed(&k.0)).collect();
    keys.sort_unstable();
    let mut acc: Option<(u16, St)> = None;
    for k in keys {
        let st = &state[k];
        acc = Some(match acc {
            Some((pc, o)) if pc == k.0 => (pc, join(code, &o, st, None)),
            _ => (k.0, st.clone()),
        });
    }
}

/// Each start's states joined over its contexts.
fn merge(code: &Code, state: &FxHashMap<Key, St>) -> FxHashMap<u16, St> {
    let mut merged: FxHashMap<u16, St> = FxHashMap::default();
    for (&(pc, _), st) in state {
        let m = merged
            .get(&pc)
            .map_or_else(|| st.clone(), |o| join(code, o, st, None));
        merged.insert(pc, m);
    }
    merged
}

/// What `reach` takes: the bytes the host's init stored that hold one value after it (data
/// the program has, like those stores with address sets write).
#[derive(Clone, Copy)]
pub struct Wanted<'a> {
    pub held: &'a FixedBitSet,
    /// Where the host calls the entries in a loop after its init, what init leaves
    /// ([`Given::drive`]).
    pub driven: Option<&'a [(u16, Vec<u8>)]>,
}

/// What the analysis takes beyond the program: the `[lo, hi)` the program was loaded to, the
/// bytes the facts saw written and those taken as constant (holding their entry value: trip
/// bounds may read them).
pub struct Given<'a> {
    /// The lift's input: the loaded range, volatile ranges, devices, the host init's
    /// variables and the facts' writes and loads.
    pub inp: &'a crate::analysis::Input<'a>,
    pub constant: &'a FixedBitSet,
    /// Find the address hulls of the loads through pointers (`reach`).
    pub reach: bool,
    /// The bytes stores with address sets write (a block copy's destination): data.
    pub written: &'a FixedBitSet,
    /// The address sets stores write, taken as given ([`Aimed`]).
    pub aimed: &'a Aimed,
    /// The operands of the one run no input decides ([`crate::once`]).
    pub ran: &'a crate::once::Ran,
    /// Where the host calls the entries in a loop after its init: the values init leaves in
    /// the bytes it leaves known whatever the data ([`Analysis::exit`] of its lift), from
    /// which the driver head starts ([`head`]).
    pub drive: Option<&'a [(u16, Vec<u8>)]>,
    /// Find [`Analysis::exit`].
    pub exit: bool,
    /// What the certified runs executed, per start state.
    pub(crate) steps: Option<&'a crate::steps::Steps>,
}

/// The runs of the loaded program outside page 1 and the volatile ranges ([`Code::ram`]).
fn ram(given: &Given) -> Vec<(u32, u32)> {
    let mut out = Vec::new();
    if let Some((mut lo, hi)) = given.inp.loaded {
        let mut vol = given.inp.volatile.to_vec();
        vol.push(crate::analysis::PAGE1);
        vol.sort_unstable();
        for (a, b) in vol.into_iter().chain([(hi, hi)]) {
            if a.min(hi) > lo {
                out.push((lo, a.min(hi)));
            }
            lo = lo.max(b);
        }
    }
    out
}

/// The program's code as the analysis takes it from `given`.
fn code_of<'a>(
    img: &'a [u8; 0x10000],
    cells: &'a FixedBitSet,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    given: &Given<'a>,
) -> Code<'a> {
    let mut dev = FixedBitSet::with_capacity(0x10000);
    for &(lo, hi) in given.inp.volatile {
        dev.insert_range(lo as usize..(hi as usize).min(0x10000));
    }
    let vecs = crate::dispatch::vectors(img, cells, vars, &dev, given.inp.devices);
    Code {
        pull_clear: pull_clear(vars, entries),
        vecs,
        observed: given.inp.observed.clone(),
        ran_stored: given.inp.ran_stored.clone(),
        free: given.inp.free_bits.clone(),
        constant: given.constant.clone(),
        aimed: given.aimed.clone(),
        ram: ram(given),
        dev,
        steps: given.steps,
        solves: Some(given.inp.solves),
        ..Code::new(img, cells, &given.inp.known, given.inp.devices, given.ran)
    }
}

/// The driver head's first call: the tracked bytes of `code` init leaves known (`init`).
fn drive_seed(code: &Code, init: &[(u16, Vec<u8>)]) -> St {
    let mut st = St::new(TOP_ENV);
    for (a, vs) in init
        .iter()
        .filter(|e| code.vecs.binary_search(&e.0).is_ok())
    {
        let b: Bits = vs.iter().map(|&v| v as u32).collect();
        let Some(iv) = b.hull() else { continue };
        st.mem.push((*a, iv.value().map(|x| Tab::K(x as u8)), iv));
        st.mset_put(*a, Some(b));
    }
    st.mem.sort_unstable_by_key(|e| e.0);
    st
}

/// Fill each variant's accesses from the interval states at its start. With `matched`, an
/// `RTS` whose callee leaves the stack as it found it returns to its caller; otherwise any
/// return may reach any return site. An `RTS`/`RTI` in `disp` jumps to its targets through
/// the return address its function pushed.
pub fn analyze(
    img: &[u8; 0x10000],
    cells: &FixedBitSet,
    vars: &mut FxHashMap<u16, Vec<Var>>,
    matched: bool,
    disp: &FxHashSet<u16>,
    given: &Given,
) -> Analysis {
    let _span = crate::prof::span("vsa");
    let entries = &given.inp.entries[..];
    let loaded = given.inp.loaded;
    let mut live = FixedBitSet::with_capacity(0x10000);
    live.extend(vars.keys().map(|&pc| pc as usize));
    let full = shape(vars, entries, matched, disp, live);
    let code = code_of(img, cells, vars, entries, given);
    let thr = Thresholds::new(vars, &code);
    // Init's exit and the driver head are taken whatever the data: no table as constant.
    let exit = given.exit.then(|| {
        let mut vecs = code.vecs.clone();
        vecs.extend(vars.values().flatten().flat_map(|v| {
            (v.acc.iter())
                .filter(|a| a.store && !a.dummy)
                .filter_map(|a| a.addr.value())
                .filter(|&a| !(0x100..0x200).contains(&a) && !code.dev.contains(a as usize))
                .map(|a| a as u16)
        }));
        vecs.sort_unstable();
        vecs.dedup();
        let c = Code {
            constant: FixedBitSet::new(),
            vecs,
            ..code.clone()
        };
        exit(&c, vars, entries, &full, disp, &thr).map_or_else(Vec::new, |s| s.mem_values())
    });
    let mut code = code;
    let mut steady = Vec::new();
    if let Some(init) = given.drive {
        let st = drive_seed(&code, init);
        let blind = Code {
            constant: FixedBitSet::new(),
            ..code.clone()
        };
        let (h, s) = head(&blind, vars, entries, &full, disp, &thr, st);
        (code.seed, steady) = (Some(h), s);
    }
    // The starts reached whatever the data: no table taken as constant.
    let blind = Code {
        constant: FixedBitSet::new(),
        ..code.clone()
    };
    let reached = |sh: &Shape| {
        let mut live = FixedBitSet::with_capacity(0x10000);
        live.extend(
            fixpoint(&blind, vars, entries, sh, disp, &thr)
                .state
                .keys()
                .map(|k| k.0 as usize),
        );
        live
    };
    let mut alive = reached(&full);
    // Frames over those starts: an edge never taken (a branch on a flag the code already
    // knows) does not unbalance a callee, so fewer returns reach every site.
    let mut refined: Option<Shape> = None;
    loop {
        let cur = refined.as_ref().unwrap_or(&full);
        if cur.rets.wild.is_empty() {
            break;
        }
        let next = shape(vars, entries, matched, disp, alive.clone());
        if next.rets.wild.len() >= cur.rets.wild.len() {
            break;
        }
        alive = reached(&next);
        refined = Some(next);
    }
    let sh = refined.as_ref().unwrap_or(&full);
    let mut code = code;
    let mut seeded: Option<crate::dispatch::SeedReads> = None;
    loop {
        // Carry classes only unite, so the rounds end.
        let solved = loop {
            code.meets.get_mut().clear();
            let r = fixpoint(&code, vars, entries, sh, disp, &thr);
            transfers_meet(&code, vars, &r.state);
            if !code.settle() {
                break r;
            }
        };
        let (state, ret) = (&solved.state, &solved.ret);
        let (roots, heads) = (&sh.roots, &sh.heads);
        let merged = merge(&code, state);
        let succs = &sh.succs;
        let mut dec = FixedBitSet::with_capacity(0x10000);
        let mut fill = |vars: &mut FxHashMap<u16, Vec<Var>>, pc: u16, bs: [Option<Iv>; 2]| {
            let mut st = merged
                .get(&pc)
                .map_or_else(|| St::new(TOP_ENV), Clone::clone);
            dec.set(
                pc as usize,
                !code.pull_clear && st.env[di_pcode::reg::D].hi != 0,
            );
            for (r, b) in [di_pcode::reg::X, di_pcode::reg::Y].into_iter().zip(bs) {
                if let Some(b) = b.and_then(|b| meet(b, st.env[r])) {
                    st.env[r] = b;
                }
            }
            for v in vars.get_mut(&pc).unwrap() {
                let mut acc = std::mem::take(&mut v.acc);
                acc.clear();
                step(&code, pc, v, &st, &mut acc);
                v.acc = acc;
            }
        };
        let pcs: Vec<u16> = vars.keys().copied().collect();
        for &pc in &pcs {
            fill(vars, pc, [None, None]);
        }
        // Index bounds from the loops' trip counts tighten the accesses they reach.
        let konst = |a: u32| {
            (given.constant.contains(a as usize) && !cells.contains(a as usize))
                .then(|| img[a as usize])
        };
        let mut kreads = Vec::new();
        let ind = crate::scev::Loops::new(&code, vars, heads, succs, &merged, roots, &konst)
            .find(&mut kreads);
        let (xb, yb) = (
            crate::scev::bounds(&ind, di_pcode::reg::X),
            crate::scev::bounds(&ind, di_pcode::reg::Y),
        );
        let mut bounded: Vec<u16> = xb.keys().chain(yb.keys()).copied().collect();
        bounded.sort_unstable();
        bounded.dedup();
        for pc in bounded {
            fill(vars, pc, [xb.get(&pc).copied(), yb.get(&pc).copied()]);
        }
        let mut states: FxHashMap<u16, Vec<&St>> = FxHashMap::default();
        let mut cx: FxHashMap<u16, Vec<u32>> = FxHashMap::default();
        for (&(pc, c), st) in state {
            states.entry(pc).or_default().push(st);
            cx.entry(pc).or_default().push(c);
        }
        let calls = (ret.iter())
            .map(|(&r, s)| (r, s.calls.iter().map(|(&c, st)| (c, st)).collect()))
            .collect();
        let mut preds: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        for (&p, ss) in succs {
            for &s in ss {
                preds.entry(s).or_default().push(p);
            }
        }
        let mut sets = crate::dispatch::Sets {
            states,
            cx,
            calls,
            entered: false,
            merged: &merged,
            ind: &ind,
            preds,
            roots,
            mem: None,
        };
        // The instruction bytes, and those of the instructions the analysis reaches: tables end
        // at those.
        let mut bytes = FixedBitSet::with_capacity(0x10000);
        let mut ran = FixedBitSet::with_capacity(0x10000);
        for (&pc, vs) in vars.iter() {
            let reached = sets.states.contains_key(&pc);
            for v in vs {
                for i in 0..Template::of(v.op).len as u16 {
                    bytes.insert(pc.wrapping_add(i) as usize);
                    if reached {
                        ran.insert(pc.wrapping_add(i) as usize);
                    }
                }
            }
        }
        ran.intersect_with(&bytes);
        let objs = crate::dispatch::Objects::new(
            &code,
            vars,
            &merged,
            &ran,
            loaded,
            &sets.states,
            &given.inp.facts.loads,
        );
        let mut stores = crate::dispatch::stores(&code, vars, &sets);
        // The pointer pairs the first fixpoint finds stored from tables seed a second one, in
        // which they hold their words.
        let seed_reads = match seeded.take() {
            Some(r) => r,
            None => {
                let (seeds, r) = crate::dispatch::pointer_seeds(&code, vars, &sets, &objs, &stores);
                if !seeds.is_empty() {
                    code.seeds = seeds;
                    seeded = Some(r);
                    continue;
                }
                r
            }
        };
        let (ptrs, ptr_addrs) = pointer_sets(&code, vars, &sets);
        for s in stores.iter_mut().filter(|s| s.addrs.is_none()) {
            if let Some(a) = ptr_addrs.get(&(s.pc, s.op, s.ai)) {
                s.addrs = Some(a.clone());
            }
        }
        let indexed = crate::dispatch::indexed_loads(&code, vars, &sets);
        let (reach, bases, proven, regs, bound) = if given.reach {
            // A store of the byte a switch's arm was selected by writes the arm's case values.
            let mut armed = stores.clone();
            crate::dispatch::arm_values(&code, vars, &sets, &objs, &mut armed, &mut Vec::new());
            let pass = Pass {
                code: &code,
                vars,
                entries,
                sh,
                full: &full,
                disp,
                thr: &thr,
                xy: [&xb, &yb],
            };
            // The passes share nothing they write: one thread each.
            let ((assumed, mut bases, ..), (proven, sure, regs, bound)) = crate::par::join(
                || reach(&pass, &sets, &objs, &armed, given, false),
                || reach(&pass, &sets, &objs, &armed, given, true),
            );
            // An access the pass taking tables inside their extents never reaches has the
            // proof pass's hulls.
            for (k, h) in sure {
                bases.entry(k).or_insert(h);
            }
            (assumed, bases, proven, regs, bound)
        } else {
            Default::default()
        };
        let bounded = bounded_stores(&code, vars, &regs, &bytes, loaded);
        for (&key, &(lo, hi)) in &bounded {
            narrow_access(vars, key, Iv { lo, hi: hi - 1 });
        }
        let mut guards = Vec::new();
        let mut reads: std::collections::BTreeSet<u16> = kreads.into_iter().collect();
        // Tables whose bytes gave loads their values (hulls or sets) are constant, guarded like
        // code.
        for a in vars.values().flatten().flat_map(|v| &v.acc) {
            let table = !a.store && !a.dummy && a.addr.value().is_none_or(|x| x >= 0x100);
            if table && code.konst(a.addr).is_some() {
                reads.extend((a.addr.lo..=a.addr.hi).map(|x| x as u16));
            }
        }
        // So are the bytes a load's value set came from in some context, and the tables
        // pointer pairs are seeded from.
        for (&pc, ss) in &sets.states {
            let loads = |v: &&Var| v.acc.iter().any(|a| !a.store && !a.dummy);
            for (v, st) in vars[&pc]
                .iter()
                .filter(loads)
                .flat_map(|v| ss.iter().map(move |s| (v, s)))
            {
                let xs = match code.load_set(pc, v.op, st) {
                    Some(_) => code.set_addrs(pc, v.op, st),
                    None => code.ptr_set(pc, v.op, st).and_then(|_| {
                        let a = code.ptr_addrs(pc, v.op, st)?;
                        Some(a.iter().map(u32::from).collect())
                    }),
                };
                match xs.as_deref() {
                    Some([x]) if *x < 0x100 => {}
                    // A device's answer is no constant byte.
                    Some(xs) => reads.extend(
                        (xs.iter().filter(|&&x| !code.dev.contains(x as usize))).map(|&x| x as u16),
                    ),
                    None => {}
                }
            }
        }
        for (r, g) in seed_reads.values() {
            reads.extend(r);
            guards.extend(g);
        }
        let seated: Vec<usize> = (0..stores.len())
            .filter(|&i| ptr_addrs.contains_key(&(stores[i].pc, stores[i].op, stores[i].ai)))
            .filter(|&i| stores[i].addrs.is_some())
            .collect();
        let mut through = crate::dispatch::Pointers::new(&code, vars, &sets, &objs, &konst).stores(
            &mut stores,
            &mut guards,
            &mut reads,
        );
        crate::dispatch::tag_values(
            &code,
            vars,
            &sets,
            &objs,
            &mut stores,
            &mut guards,
            &mut reads,
        );
        crate::dispatch::arm_values(&code, vars, &sets, &objs, &mut stores, &mut guards);
        crate::dispatch::cell_maps(&code, vars, &sets, &mut stores, &konst);
        through.extend(seated);
        // A store whose address is unknown only through its own operand cells writes where the
        // values those cells may hold address.
        let cellvals = match loaded {
            Some(_) => crate::dispatch::cell_addressed(&code, vars, &sets, &mut stores),
            None => crate::dispatch::cell_values(&code, &stores),
        };
        // A store through a pointer with an address set reaches the hull of its set; its
        // throw-away read, the base's page with the indexed low byte, the pages from the least
        // address less a page to the greatest.
        for &i in &through {
            let st = &stores[i];
            let Some((&lo, &hi)) = st
                .addrs
                .as_deref()
                .and_then(|a| Some((a.first()?, a.last()?)))
            else {
                continue;
            };
            let (lo, hi) = (lo as u32, hi as u32);
            let page = Iv {
                lo: lo.saturating_sub(0xff) & 0xff00,
                hi: hi | 0xff,
            };
            for v in variants_mut(vars, st.pc, st.op) {
                v.acc[st.ai].addr = Iv { lo, hi };
                for a in v.acc.iter_mut().filter(|a| a.dummy && !a.store) {
                    a.addr = meet(a.addr, page).unwrap_or(page);
                }
            }
        }
        let mut loads = crate::dispatch::Pointers::new(&code, vars, &sets, &objs, &konst)
            .loads(&stores, &guards, &mut reads);
        for (k, a) in ptr_addrs.iter().filter(|(k, _)| !stores_at(&stores, k)) {
            loads.entry(*k).or_insert_with(|| a.clone());
        }
        // A load through a pointer with an address set reaches the hull of its set.
        for (&(pc, op, ai), a) in &loads {
            let (lo, hi) = (a[0] as u32, a[a.len() - 1] as u32);
            for v in variants_mut(vars, pc, op) {
                v.acc[ai].addr = Iv { lo, hi };
            }
        }
        // Computed transfers read their tables at the values of the bytes the stores the
        // analysis reaches write, at the addresses their index registers' values in the calls
        // entering their contexts give.
        sets.entered = true;
        let exact: FxHashMap<_, _> = (crate::dispatch::stores(&code, vars, &sets).into_iter())
            .map(|e| ((e.pc, e.op, e.ai), e.addrs))
            .collect();
        let live: Vec<_> = (stores.iter())
            .filter(|s| sets.states.contains_key(&s.pc))
            .map(|s| crate::dispatch::Store {
                addrs: match (&s.addrs, exact.get(&(s.pc, s.op, s.ai)).cloned().flatten()) {
                    (Some(a), Some(b)) => {
                        Some(a.iter().filter(|x| b.contains(x)).copied().collect())
                    }
                    (a, b) => a.clone().or(b),
                },
                ..s.clone()
            })
            .collect();
        sets.entered = false;
        let unknown = live.iter().filter(|s| s.addrs.is_none()).map(|s| s.addr);
        sets.mem = Some((
            crate::dispatch::cell_values(&code, &live),
            unknown.collect(),
        ));
        guards.extend(crate::dispatch::access_guards(
            &code,
            vars,
            &sets,
            loaded,
            given.written,
            &given.inp.ran_at,
        ));
        let (jumps, sels) =
            crate::dispatch::jumps(&code, vars, state, &sets, &objs, &stores, &cellvals);
        return Analysis {
            exit,
            steady,
            ptrs,
            runs: match given.reach {
                true => data_runs(given, &bytes),
                false => Vec::new(),
            },
            past: ret
                .iter()
                .filter(|(_, s)| !s.past.is_empty())
                .map(|(&r, s)| {
                    let mut t: Vec<u16> = s.past.keys().copied().collect();
                    t.sort_unstable();
                    (r, t)
                })
                .collect(),
            from: merged.into_iter().map(|(pc, st)| (pc, st.from)).collect(),
            live: alive,
            dec,
            ind,
            jumps,
            sels,
            carried: code.members(),
            stores,
            guards,
            cellvals,
            reads,
            loads,
            indexed,
            reach,
            bases,
            proven,
            regs,
            bound,
            bounded,
            succs: sh.succs.clone(),
        };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::{domain::Addrs, expressions::concrete, shape::ranks, solver::telling};
    use crate::analysis::Tg;

    #[test]
    fn addresses_are_each_word_plus_each_value_with_it() {
        let row = |w: u16, ys: &[u32]| (w, ys.iter().copied().collect::<Bits>());
        let rows = [
            row(0x1000, &[0, 63, 64, 255]),
            row(0x103f, &[0, 1, 192, 193]),
            row(0xfff0, &[3, 15, 16, 250]),
        ];
        let want: std::collections::BTreeSet<u16> = (rows.iter())
            .flat_map(|&(w, ys)| ys.values().map(move |y| w.wrapping_add(y as u16)))
            .collect();
        let got: Addrs = rows.into_iter().collect();
        assert!(got.iter().eq(want.iter().copied()));
        let ends = |a: &Addrs| a.hull().map(|h| (h.lo as u16, h.hi as u16));
        assert_eq!(ends(&got), want.first().copied().zip(want.last().copied()));
        assert_eq!(
            ends(&rows[..1].iter().copied().collect()),
            Some((0x1000, 0x10ff))
        );
        assert_eq!(ends(&[].into_iter().collect()), None);
    }

    #[test]
    fn bits_ranges_values_and_hulls() {
        for (lo, hi) in [(0, 0), (0, 255), (3, 70), (63, 64), (128, 191), (200, 255)] {
            let b = Bits::range(Iv { lo, hi });
            assert_eq!(
                b.values().collect::<Vec<_>>(),
                (lo..=hi).collect::<Vec<_>>()
            );
            assert_eq!(b.hull(), Some(Iv { lo, hi }));
        }
        let mut b = Bits::default();
        assert_eq!(b.hull(), None);
        [5, 64, 250].into_iter().for_each(|v| b.add(v));
        assert_eq!(b.shifted(10).values().collect::<Vec<_>>(), vec![4, 15, 74]);
        assert_eq!(b.capped(), Some(b));
        assert_eq!(Bits::range(Iv::full(1)).capped(), None);
    }

    #[test]
    fn concrete_runs_value_ops_and_refuses_memory() {
        let mut regs = [0u32; 16];
        regs[0] = 0x81;
        concrete(Template::of(0x4a).ops(), [None; 2], &mut regs).unwrap();
        assert_eq!((regs[0], regs[di_pcode::reg::C]), (0x40, 1));
        assert!(concrete(Template::of(0xad).ops(), [Some(0), Some(0x30)], &mut regs).is_none());
    }

    /// A store's set counts only by the bytes the states hold, and not at all where the store
    /// names one constant address; an indexed store's does, as does one through a code cell.
    #[test]
    fn a_fixpoint_is_asked_with_what_the_address_sets_tell_it() {
        let mut img = [0u8; 0x10000];
        let code_at = |img: &mut [u8; 0x10000], pc: usize, op: u8| {
            img[pc..pc + 3].copy_from_slice(&[op, 0x00, 0x20]);
        };
        code_at(&mut img, 0x1000, 0x8d);
        code_at(&mut img, 0x1003, 0x9d);
        code_at(&mut img, 0x1006, 0x8d);
        let mut cells = FixedBitSet::with_capacity(0x10000);
        cells.insert(0x1007);
        let (known, devices, ran) = Default::default();
        let mut code = Code::new(&img, &cells, &known, &devices, &ran);
        code.vecs = vec![0x2000, 0x2002];
        code.seeds.insert((0x1100, 0x85), (0xff, vec![0x3000]));
        let set = vec![0x00, 0x2000, 0x2001, 0x2002];
        code.aimed = [
            ((0x1000, 0x8d, 0), vec![0x2000]),
            ((0x1003, 0x9d, 0), set.clone()),
            ((0x1006, 0x8d, 0), set),
        ]
        .into_iter()
        .collect();
        let held = vec![0x00, 0x2000, 0x2002];
        let want: Aimed = [((0x1003, 0x9d, 0), held.clone()), ((0x1006, 0x8d, 0), held)]
            .into_iter()
            .collect();
        assert_eq!(telling(&code), want);
        code.aimed.insert((0x1000, 0x8d, 0), vec![0x2002]);
        assert_eq!(telling(&code).get(&(0x1000, 0x8d, 0)), Some(&vec![0x2002]));
    }

    /// A callee comes before its call's return site and a loop before what follows it.
    #[test]
    fn a_loop_and_a_callee_rank_before_what_follows_them() {
        let var = |op, flow| {
            let acc = Vec::new();
            vec![Var { op, flow, acc }]
        };
        let vars: FxHashMap<u16, Vec<Var>> = [
            (
                1,
                var(
                    0x20,
                    Flow::Jsr {
                        t: Tg::At(9),
                        ret: 4,
                    },
                ),
            ),
            (4, var(0xca, Flow::Next(5))),
            (5, var(0xd0, Flow::Br { t: Tg::At(4), f: 7 })),
            (7, var(0x60, Flow::Rts(Vec::new()))),
            (9, var(0x60, Flow::Rts(vec![4, 99]))),
        ]
        .into_iter()
        .collect();
        let r = ranks(&[1, 50], &vars);
        let mut order: Vec<u16> = r.keys().copied().collect();
        order.sort_unstable_by_key(|pc| r[pc]);
        assert_eq!(order, [1, 9, 4, 5, 7]);
    }
}
