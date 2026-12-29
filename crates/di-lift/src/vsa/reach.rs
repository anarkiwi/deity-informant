//! Access bounds and pointer sets derived from the solved states.

use super::domain::{St, Tab, Thresholds, DATA, NOREG};
use super::expressions::{hull, meet};
use super::memory::Code;
use super::shape::{mods, Shape};
use super::solver::fixpoint;
use super::transfer::{step, table};
use super::{merge, Given};
use crate::addressing::index_reg;
use crate::analysis::{operand_bytes, Entry, Iv, Var};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// What a fixpoint over the program needs, and each start's state from the joined ones
/// with the loops' index bounds.
pub(super) struct Pass<'a> {
    pub(super) code: &'a Code<'a>,
    pub(super) vars: &'a FxHashMap<u16, Vec<Var>>,
    pub(super) entries: &'a [Entry],
    pub(super) sh: &'a Shape,
    /// The shape over every decoded start, for a pass reaching starts outside `sh.live`.
    pub(super) full: &'a Shape,
    pub(super) disp: &'a FxHashSet<u16>,
    pub(super) thr: &'a Thresholds,
    /// The loops' bounds of `X` and `Y` per start.
    pub(super) xy: [&'a FxHashMap<u16, Iv>; 2],
}

impl Pass<'_> {
    /// The state at `pc` of the joined states `m`, cut by the loops' index bounds.
    fn at(&self, m: &FxHashMap<u16, St>, pc: u16) -> Option<St> {
        let mut st = m.get(&pc)?.clone();
        for (r, b) in [di_pcode::reg::X, di_pcode::reg::Y]
            .into_iter()
            .zip(self.xy)
        {
            if let Some(x) = b.get(&pc).and_then(|&b| meet(b, st.env[r])) {
                st.env[r] = x;
            }
        }
        Some(st)
    }
}

/// Address hulls of loads and of their bases by `(pc, opcode, access index)` ([`reach`]).
pub type Hulls = FxHashMap<(u16, u8, usize), (Iv, Iv)>;

/// Narrows `h`'s hulls of `key` by `(a, b)` (each taken alone where they do not meet).
pub(crate) fn prove(h: &mut Hulls, key: (u16, u8, usize), (a, b): (Iv, Iv)) {
    let e = h.entry(key).or_insert((a, b));
    *e = (meet(e.0, a).unwrap_or(a), meet(e.1, b).unwrap_or(b));
}

/// Per instruction start the value sets of `A`, `X` and `Y`, bit `v` for `v`.
pub type Regs = FxHashMap<u16, [[u64; 4]; DATA]>;

/// An indexed load of [`reach`]'s pass: the bytes its index set reaches and those inside its
/// table's extent; `free` when the code does not bound its index.
struct Indexed {
    pc: u16,
    free: bool,
    all: Vec<u16>,
    ext: Vec<u16>,
}

/// Whether every byte of `bytes` holds its entry byte alone (no store writes it).
fn unwritten(img: &[u8; 0x10000], bound: &[Option<Iv>], bytes: &[u16]) -> bool {
    bytes
        .iter()
        .all(|&a| bound[a as usize] == Some(Iv::exact(img[a as usize] as u32)))
}

/// What each indexed load reads in a round: inside its table's extent where its index is
/// unbounded or its bytes are unwritten, else all its index set reaches.
fn clips(img: &[u8; 0x10000], idx: &[Indexed], bound: &[Option<Iv>]) -> FxHashMap<u16, Vec<u16>> {
    idx.iter()
        .map(|x| {
            let ext = x.free || unwritten(img, bound, &x.all);
            let mut c = if ext { &x.ext } else { &x.all }.clone();
            c.sort_unstable();
            (x.pc, c)
        })
        .collect()
}

/// The runs `[lo, hi)` of data bytes: the program's bytes of no instruction (`insn`), and the
/// bytes from the program's start up stores with address sets (a block copy's destination,
/// the host init's stores) write, past the program to the last of them below the volatile
/// ranges, with the bytes between.
pub(crate) fn data_runs(given: &Given, insn: &FixedBitSet) -> Vec<(u32, u32)> {
    let Some((lo, hi)) = given.inp.loaded else {
        return Vec::new();
    };
    let mut data = given.written.clone();
    data.grow(0x10000);
    data.set_range(..lo as usize, false);
    data.insert_range(lo as usize..hi as usize);
    let below = (given.inp.volatile.iter())
        .filter(|v| v.0 >= hi)
        .map(|v| v.0)
        .min()
        .unwrap_or(0x10000);
    if let Some(top) = data.ones().take_while(|&a| a < below as usize).last() {
        data.insert_range(hi as usize..top.max(hi as usize));
    }
    data.difference_with(insn);
    crate::runs(data.ones().map(|a| a as u32))
}

/// Address hulls of the loads through pointers and cell operands and of their bases (the
/// index registers zero), by `(pc, opcode, access index)`, from a pass in which an indexed
/// access reaches the bytes its index set gives, only those inside the table's extent
/// ([`crate::dispatch::Objects::valid`], its columns read alike) for a load of unwritten
/// bytes or an index the code does not bound, and every byte that only stores with bounded
/// addresses write (each store's address set where it has one, `stores`) holds the hull of
/// its entry byte and the values they store (of those values alone for a zero-page byte every
/// path since the entry stored). Starting from no bounds,
/// each round of the pass gives bounds that hold of every run, met with the last round's,
/// until a round changes none. The hulls hold for every run whose indexed accesses stay
/// inside those extents. With `proof` no access is taken to stay inside an extent: an indexed
/// access reaches every byte its index set gives, so the hulls hold for every run.
pub(super) fn reach(
    p: &Pass,
    sets: &crate::dispatch::Sets,
    objs: &crate::dispatch::Objects,
    stores: &[crate::dispatch::Store],
    given: &Given,
    proof: bool,
) -> (Hulls, Hulls, Regs, Vec<Option<Iv>>) {
    let code = p.code;
    let addrs: FxHashMap<(u16, u8, usize), &[u16]> = stores
        .iter()
        .filter_map(|s| Some(((s.pc, s.op, s.ai), s.addrs.as_deref()?)))
        .collect();
    // The values a store writes where its definitions give them (an arm's case values).
    let svals: FxHashMap<(u16, u8, usize), Iv> = (stores.iter())
        .filter_map(|s| {
            let v = s.vals.as_ref()?;
            let iv = Iv {
                lo: *v.first()? as u32,
                hi: *v.last()? as u32,
            };
            Some(((s.pc, s.op, s.ai), iv))
        })
        .collect();
    let mut idx = Vec::new();
    let mut wclip: FxHashMap<(u16, u8), Vec<u16>> = FxHashMap::default();
    for (&pc, vs) in p.vars {
        for v in vs {
            let Some(Tab::T { reg, .. }) = table(code, pc, v.op) else {
                continue;
            };
            let at = |x: u8| crate::dispatch::load_addr(code, pc, v.op, reg, x);
            let (true, Some(base)) = (reg != NOREG, at(0)) else {
                continue;
            };
            let bounded = sets.of(pc, reg as usize);
            let free = bounded.is_none();
            let xs = bounded.unwrap_or_else(|| sets.any(pc, reg as usize));
            let all: Vec<u16> = xs.iter().filter_map(|&x| at(x)).collect();
            // A table one value of a bounded index fills is no table the index walks: its
            // columns overlap.
            let n = objs.valid(&objs.table_of(base), &xs, &[]).0.max(1);
            let mut ext = all[..if !proof && (n > 1 || free) {
                n
            } else {
                all.len()
            }]
                .to_vec();
            // An index past the end of the zero page wraps to its start.
            ext.sort_unstable();
            match (v.acc.iter().any(|a| a.store), free && !proof) {
                (true, true) => {
                    wclip.insert((pc, v.op), ext);
                }
                (true, false) => {}
                (false, _) => idx.push(Indexed { pc, free, all, ext }),
            }
        }
    }
    // The bytes' entry values: none for page 1, the volatile ranges, the bytes the facts saw
    // written and those an entry stores from a register.
    let mut entry: Vec<Option<Iv>> = code
        .img
        .iter()
        .map(|&b| Some(Iv::exact(b as u32)))
        .collect();
    entry[0x100..0x200].fill(None);
    for &(lo, hi) in given.inp.volatile {
        entry[lo as usize..hi.min(0x10000) as usize].fill(None);
    }
    for a in code.observed.ones() {
        entry[a] = None;
    }
    for &(a, _, iv) in code.seed.iter().flat_map(|s| &s.mem) {
        entry[a as usize] = Some(iv);
    }
    let top = vec![None; 0x10000];
    let mut c = Code {
        pull_clear: code.pull_clear,
        vecs: code.vecs.clone(),
        observed: code.observed.clone(),
        ran_stored: code.ran_stored.clone(),
        free: code.free.clone(),
        clip: clips(code.img, &idx, &top),
        bound: top,
        stored: vec![Some(Iv::full(1)); 0x100],
        aimed: code.aimed.clone(),
        ram: code.ram.clone(),
        dev: code.dev.clone(),
        classes: code.classes.clone(),
        seed: code.seed.clone(),
        steps: code.steps,
        solves: code.solves,
        ..Code::new(code.img, code.cells, code.known, code.devices, code.ran)
    };
    let mut sh = p.sh;
    c.mods = mods(&c, p.vars, &FxHashMap::default(), &sh.live);
    let mut acc = Vec::new();
    let merged = loop {
        let solved = fixpoint(&c, p.vars, p.entries, sh, p.disp, p.thr);
        let state = &solved.state;
        if state.keys().any(|k| !sh.live.contains(k.0 as usize)) {
            sh = p.full;
            c.mods = mods(&c, p.vars, &FxHashMap::default(), &sh.live);
            continue;
        }
        let merged = merge(&c, state);
        // Per byte the hull of the values stores write (every value for a store of unknown
        // address or value), none where no store writes it.
        let mut wrote: Vec<Option<Iv>> = vec![None; 0x10000];
        let mut stored_at: FxHashMap<u16, Vec<(u32, u32)>> = FxHashMap::default();
        for (&pc, vs) in p.vars {
            let Some(st) = p.at(&merged, pc) else {
                continue;
            };
            for v in vs {
                acc.clear();
                step(&c, pc, v, &st, &mut acc);
                for (ai, a) in acc.iter().enumerate().filter(|(_, a)| a.store) {
                    let val = svals
                        .get(&(pc, v.op, ai))
                        .map_or(a.val, |&h| meet(a.val, h).unwrap_or(h));
                    let mut put = |x: usize, v: Iv| {
                        wrote[x] = Some(wrote[x].map_or(v, |h| hull(h, v)));
                    };
                    let set = wclip.get(&(pc, v.op)).map(Vec::as_slice);
                    let sset = set.or_else(|| addrs.get(&(pc, v.op, ai)).copied());
                    let aset = sset.or_else(|| c.aimed.get(&(pc, v.op, ai)).map(Vec::as_slice));
                    stored_at.entry(pc).or_default().push(match aset {
                        Some([x, .., y]) => (*x as u32, *y as u32),
                        Some([x]) => (*x as u32, *x as u32),
                        _ => (a.addr.lo, a.addr.hi),
                    });
                    if let Some(set) = sset {
                        let at = indexed(&c, pc, v.op, &st);
                        let set = set.iter().filter(|&&x| {
                            a.addr.meets(x as u32, x as u32 + 1)
                                && at.as_ref().is_none_or(|at| at.binary_search(&x).is_ok())
                        });
                        set.for_each(|&x| put(x as usize, val));
                    } else {
                        let v = if a.addr.hi - a.addr.lo < 0x100 {
                            val
                        } else {
                            Iv::full(1)
                        };
                        (a.addr.lo as usize..=a.addr.hi.min(0xffff) as usize)
                            .for_each(|x| put(x, v));
                    }
                }
            }
        }
        let with = |e: Option<Iv>, w: Option<Iv>| match (e, w) {
            (Some(e), Some(w)) => Some(hull(e, w)),
            (e, None) => e,
            (None, _) => None,
        };
        let bound: Vec<Option<Iv>> = entry
            .iter()
            .zip(&wrote)
            .map(|(&e, &w)| with(e, w))
            .collect();
        // Each round's values hold of every run (it starts from every value), so their meet
        // with the last round's does: the iteration descends to where a round changes none.
        let meet_top = |o: &[Option<Iv>], n: Vec<Option<Iv>>| -> Vec<Option<Iv>> {
            if o.is_empty() {
                return n;
            }
            o.iter()
                .zip(n)
                .map(|(&o, n)| match (o, n) {
                    (Some(o), Some(n)) => Some(meet(o, n).unwrap_or(n)),
                    (o, None) => o,
                    (None, n) => n,
                })
                .collect()
        };
        let bound = meet_top(&c.bound, bound);
        let stored: Vec<Option<Iv>> = c
            .stored
            .iter()
            .zip(&wrote)
            .map(|(&o, &n)| o.zip(n).map(|(o, n)| meet(o, n).unwrap_or(n)))
            .collect();
        if bound == c.bound && stored == c.stored {
            let mods = mods(&c, p.vars, &stored_at, &sh.live);
            if mods == c.mods {
                break merged;
            }
            c.mods = mods;
        }
        c.clip = clips(code.img, &idx, &bound);
        (c.bound, c.stored) = (bound, stored);
    };
    let mut out = FxHashMap::default();
    let mut bases = Hulls::default();
    let mut regs = Regs::default();
    for (&pc, vs) in p.vars {
        let Some(st) = p.at(&merged, pc) else {
            continue;
        };
        regs.insert(pc, std::array::from_fn(|r| st.vals(r).0));
        let mut zero = st.clone();
        zero.env[di_pcode::reg::X] = Iv::exact(0);
        zero.env[di_pcode::reg::Y] = Iv::exact(0);
        for v in vs {
            let t = Template::of(v.op);
            let b = operand_bytes(code.img, code.cells, pc, t.len);
            let cell = b[..t.len as usize - 1].iter().any(Option::is_none);
            let (mut acc, mut base) = (Vec::new(), Vec::new());
            step(&c, pc, v, &st, &mut acc);
            step(&c, pc, v, &zero, &mut base);
            let ix = index_reg(v.op);
            for (ai, (a, b)) in acc.iter().zip(&base).enumerate() {
                // Every access of no one address: its hull and its base's, the index
                // registers zero.
                if !a.dummy && a.addr.value().is_none() {
                    let base = match a.ptr {
                        Some(p) if p.idx == 0 => a.addr,
                        _ => b.addr,
                    };
                    bases.insert((pc, v.op, ai), (a.addr, base));
                }
                // With `proof`, a load from a constant base and an index register too: the
                // bounds of the bytes its index comes from hold for every run.
                let indexed = proof
                    && ix.is_some()
                    && a.addr.hi <= 0xffff
                    && acc.iter().all(|x| x.ptr.is_none());
                if !a.store && !a.dummy && (a.ptr.is_some() || cell || indexed) {
                    out.insert((pc, v.op, ai), (a.addr, b.addr));
                }
            }
        }
    }
    (out, bases, regs, c.bound)
}

/// The addresses the access of opcode `op` at `pc` reaches from a constant operand with each
/// value its index register may hold in state `st`, ascending; None without an index register
/// or when a value does not fix the address.
pub(super) fn indexed(code: &Code, pc: u16, op: u8, st: &St) -> Option<Vec<u16>> {
    let r = index_reg(op)?;
    let mut out = (st.vals(r).values())
        .map(|x| crate::dispatch::load_addr(code, pc, op, r as u8, x as u8))
        .collect::<Option<Vec<u16>>>()?;
    out.sort_unstable();
    Some(out)
}

/// The stores of `vars` from a constant base plus an index register that may hold any byte
/// on some run (`regs`, [`reach`]'s proof pass) whose base is a data byte of the `loaded`
/// program and that may reach an instruction byte (`code`) past it, by `(pc, opcode, access
/// index)`: each writes the run `[lo, hi)` of data bytes holding its base, the array it
/// indexes, and a write past it is out of bounds.
pub(super) fn bounded_stores(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    regs: &Regs,
    bytes: &FixedBitSet,
    loaded: Option<(u32, u32)>,
) -> FxHashMap<(u16, u8, usize), (u32, u32)> {
    let mut out = FxHashMap::default();
    let Some((lo, hi)) = loaded else {
        return out;
    };
    for (&pc, vs) in vars {
        for v in vs {
            let t = Template::of(v.op);
            let Some(r) = index_reg(v.op).filter(|_| t.len == 3) else {
                continue;
            };
            let Some(ai) = v.acc.iter().position(|a| a.store && !a.dummy) else {
                continue;
            };
            let b = crate::dispatch::load_addr(code, pc, v.op, r as u8, 0).map(|b| b as u32);
            let Some(b) = b.filter(|&b| (lo..hi).contains(&b) && !bytes.contains(b as usize))
            else {
                continue;
            };
            if regs.get(&pc).is_none_or(|x| x[r] != [u64::MAX; 4]) {
                continue;
            }
            let start = (lo..b)
                .rev()
                .find(|&a| bytes.contains(a as usize))
                .map_or(lo, |a| a + 1);
            let end = (b..hi).find(|&a| bytes.contains(a as usize)).unwrap_or(hi);
            // Only a store that may reach an instruction: one past the program writes data.
            if end < hi && end < b + 0x100 {
                out.insert((pc, v.op, ai), (start, end));
            }
        }
    }
    out
}

/// Whether `stores` holds a store of `(pc, opcode, access index)` `k`.
pub(super) fn stores_at(stores: &[crate::dispatch::Store], k: &(u16, u8, usize)) -> bool {
    stores
        .binary_search_by_key(k, |s| (s.pc, s.op, s.ai))
        .is_ok()
}

/// Accesses by `(pc, opcode, access index)`.
pub type ByAccess = FxHashMap<(u16, u8, usize), Vec<u16>>;

/// Per `(zp),Y` access whose pointer pair holds words ([`St::pw`]) in every context
/// reaching it, the words and the addresses the access reaches.
pub(super) fn pointer_sets(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &crate::dispatch::Sets,
) -> (ByAccess, ByAccess) {
    let (mut words, mut addrs) = (ByAccess::default(), ByAccess::default());
    for (&pc, vs) in vars {
        let Some(states) = sets.states.get(&pc) else {
            continue;
        };
        for v in vs {
            let Some(q) = code.zpy(pc, v.op) else {
                continue;
            };
            let (mut ws, mut xs) = (BTreeSet::new(), BTreeSet::new());
            let all = states.iter().all(|st| {
                let Some(c) = st.cursor(q) else {
                    return false;
                };
                ws.extend(c.iter().map(|w| w.0));
                if let Some(a) = code.ptr_addrs(pc, v.op, st) {
                    xs.extend(a.iter());
                }
                true
            });
            if !all || xs.is_empty() {
                continue;
            }
            for (ai, _) in v
                .acc
                .iter()
                .enumerate()
                .filter(|(_, a)| a.ptr.is_some() && !a.dummy)
            {
                words.insert((pc, v.op, ai), ws.iter().copied().collect());
                addrs.insert((pc, v.op, ai), xs.iter().copied().collect());
            }
        }
    }
    (words, addrs)
}
