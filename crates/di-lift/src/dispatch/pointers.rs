//! Address sets and seeds for indirect accesses.

use super::loops::{advanced, Graph};
use super::objects::{Objects, Sets};
use super::stores::written;
use super::tables::pair;
use super::{Guard, Store};
use crate::addressing::{address, index_reg};
use crate::analysis::{operand_bytes, Iv, Var};
use crate::vsa::{Code, Tab};
use di_pcode::{reg, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;
use std::cell::OnceCell;
use std::collections::BTreeSet;

/// What the address sets of accesses through `(zp),Y` pointers read: the program, its
/// analysis states and objects, the bytes `konst` gives as constant, and the [`Graph`] built
/// on first use.
pub(crate) struct Pointers<'a> {
    pub(super) code: &'a Code<'a>,
    pub(super) vars: &'a FxHashMap<u16, Vec<Var>>,
    pub(super) sets: &'a Sets<'a>,
    pub(super) objs: &'a Objects,
    pub(super) konst: &'a dyn Fn(u32) -> Option<u8>,
    graph: OnceCell<Graph>,
}

impl<'a> Pointers<'a> {
    pub(crate) fn new(
        code: &'a Code<'a>,
        vars: &'a FxHashMap<u16, Vec<Var>>,
        sets: &'a Sets<'a>,
        objs: &'a Objects,
        konst: &'a dyn Fn(u32) -> Option<u8>,
    ) -> Self {
        Pointers {
            code,
            vars,
            sets,
            objs,
            konst,
            graph: OnceCell::new(),
        }
    }

    pub(super) fn graph(&self) -> &Graph {
        self.graph.get_or_init(|| Graph::new(self.sets))
    }

    /// Address sets for the stores through a `(zp),Y` pointer whose two bytes hold, on every
    /// path, table bytes or constants (`bytes`, inside the tables' extent: the guards that
    /// keeps are appended to `guards`, the bytes read to `reads`): each word whose bytes lie in
    /// the pointer bytes' intervals plus each value of `Y`; where a loop advances a pointer
    /// byte, the sets [`advanced`] gives. The tables read must stay unwritten with the new
    /// address sets, else the stores stay of unknown address.
    pub(crate) fn stores(
        &self,
        stores: &mut [Store],
        guards: &mut Vec<Guard>,
        reads: &mut BTreeSet<u16>,
    ) -> Vec<usize> {
        let w = written(self.code, stores);
        // Per store: its index, addresses, the table bytes read and the guards they need.
        type Hit = (usize, Vec<u16>, BTreeSet<u16>, Vec<Guard>);
        let mut found: Vec<Hit> = Vec::new();
        for (i, s) in stores.iter().enumerate().filter(|(_, s)| s.addrs.is_none()) {
            let Some(var) = self.vars[&s.pc].iter().find(|v| v.op == s.op) else {
                continue;
            };
            let set = match var.acc.get(s.ai).and_then(|a| a.ptr) {
                Some(p) => pointer_set(self, &w, s.pc, p),
                None => operand_set(self, &w, s.pc, var.op),
            };
            if let Some((a, r, gs)) = set {
                found.push((i, a, r, gs));
            }
        }
        let mut trial: Vec<Store> = stores.to_vec();
        for (i, a, _, _) in &found {
            trial[*i].addrs = Some(a.clone());
        }
        let w = written(self.code, &trial);
        let mut done = Vec::new();
        for (i, a, r, g) in found {
            if r.iter().all(|&x| !w.contains(x as usize)) {
                stores[i].addrs = Some(a);
                reads.extend(r);
                guards.extend(g);
                done.push(i);
            }
        }
        done
    }

    /// Address sets of the loads through `(zp),Y` pointers ([`pointer_set`]) whose tables no
    /// store writes and that need no index guard beyond `guards`, by `(pc, opcode, access
    /// index)`; the tables join `reads`.
    pub(crate) fn loads(
        &self,
        stores: &[Store],
        guards: &[Guard],
        reads: &mut BTreeSet<u16>,
    ) -> FxHashMap<(u16, u8, usize), Vec<u16>> {
        let w = written(self.code, stores);
        let mut out = FxHashMap::default();
        for (&pc, vs) in self.vars {
            for v in vs {
                for (ai, a) in v.acc.iter().enumerate() {
                    let Some(p) = a.ptr.filter(|_| !a.store && !a.dummy) else {
                        continue;
                    };
                    // A load's set needs no guard of its own: one needing an index guard the
                    // stores' sets do not already take (a table read past its extent) is not
                    // taken.
                    if let Some((s, r, gs)) = pointer_set(self, &w, pc, p) {
                        let guarded = gs.iter().all(|x| guards.contains(x));
                        if !s.is_empty() && guarded && r.iter().all(|&x| !w.contains(x as usize)) {
                            reads.extend(r);
                            out.insert((pc, v.op, ai), s);
                        }
                    }
                }
            }
        }
        out
    }
}

/// The address set of an access at `pc` through the `(zp),Y` pointer `p`, the table bytes it
/// was read from and the guards they need: words of the pointer bytes' tagged table bytes
/// on every path, else the words a loop advancing them gives ([`advanced`]), plus each `Y`.
fn pointer_set(
    g: &Pointers,
    w: &FixedBitSet,
    pc: u16,
    p: crate::analysis::Ptr,
) -> Option<(Vec<u16>, BTreeSet<u16>, Vec<Guard>)> {
    let (q, h) = (p.lo.and_then(Iv::value)?, p.hi.value()?);
    let ys = g
        .sets
        .of(pc, reg::Y)
        .unwrap_or_else(|| g.sets.any(pc, reg::Y));
    tagged_in(g, w, pc, (q, h), [None; 2], &ys).or_else(|| {
        advanced(g, pc, [q as u16, h as u16], &ys).map(|(a, r, g)| (a.into_iter().collect(), r, g))
    })
}

/// The address set of the store of opcode `op` at `pc` through its cell operand bytes, where
/// they hold tagged table bytes (a byte that is not a cell, its constant) on every path into
/// it ([`tagged_in`]), plus each value of its index register: none where those do not give
/// the address ([`address`]).
fn operand_set(
    g: &Pointers,
    w: &FixedBitSet,
    pc: u16,
    op: u8,
) -> Option<(Vec<u16>, BTreeSet<u16>, Vec<Guard>)> {
    let t = Template::of(op);
    let b = operand_bytes(g.code.img, g.code.cells, pc, t.len);
    if t.len != 3 || b.iter().all(Option::is_some) {
        return None;
    }
    address(op, [Some(0); 2])?;
    let ys = match index_reg(op) {
        Some(r) => g.sets.of(pc, r)?,
        None => vec![0],
    };
    let (q, h) = (pc.wrapping_add(1) as u32, pc.wrapping_add(2) as u32);
    tagged_in(g, w, pc, (q, h), b, &ys).filter(|x| read_only(g.code, &x.1))
}

/// Whether every byte of `bytes` is one the lift takes as constant and no cell.
fn read_only(code: &Code, bytes: &BTreeSet<u16>) -> bool {
    (bytes.iter()).all(|&a| code.constant.contains(a as usize) && !code.cells.contains(a as usize))
}

/// The words of the bytes `q, h` where they hold tagged table bytes on every path into `pc`
/// (the bytes `fixed` gives constant), plus each of `ys`; the table bytes read and the guards
/// they need.
fn tagged_in(
    g: &Pointers,
    w: &FixedBitSet,
    pc: u16,
    (q, h): (u32, u32),
    fixed: [Option<u8>; 2],
    ys: &[u8],
) -> Option<(Vec<u16>, BTreeSet<u16>, Vec<Guard>)> {
    let (code, sets, objs) = (g.code, g.sets, g.objs);
    let states = sets.states.get(&pc)?;
    let mut addrs = BTreeSet::new();
    let mut read = BTreeSet::new();
    let mut gs = Vec::new();
    let tagged = states.iter().all(|st| {
        let at = |a: u32| match fixed[(a == h) as usize] {
            Some(k) => Some((a as u16, Some(Tab::K(k)), Iv::exact(k as u32))),
            None => st.mem.iter().find(|e| e.0 as u32 == a).copied(),
        };
        let (Some((_, Some(l), li)), Some((_, Some(hb), hv))) = (at(q), at(h)) else {
            return false;
        };
        let Some((words, r, g, _)) = pair(code, sets, objs, w, (l, hb), None) else {
            return false;
        };
        let inside = |x: u32, iv: Iv| (iv.lo..=iv.hi).contains(&x);
        for word in words {
            let [lo, hi] = word.to_le_bytes();
            if inside(lo as u32, li) && inside(hi as u32, hv) {
                addrs.extend(ys.iter().map(|&y| word.wrapping_add(y as u16)));
            }
        }
        read.extend(r);
        gs.extend(g);
        true
    });
    tagged.then(|| (addrs.into_iter().collect(), read, gs))
}

/// The table bytes and guards the words of a pointer pair's seeds were read with, by the
/// pair's low byte.
pub(crate) type SeedReads = FxHashMap<u8, (BTreeSet<u16>, Vec<Guard>)>;

/// The seeds of the `(zp),Y` pointer pairs ([`crate::vsa::Code::seeds`]): per store at an
/// exact address into a byte of a pair after which, in every context, both bytes hold tagged
/// table bytes or constants, the words they make ([`pair`]: inside the tables' extents, read
/// from constant bytes no store with an address set writes) inside the bytes' intervals, at most
/// [`crate::vsa::CAP`]; and per pair whose tables hold at most that many entries, the bytes
/// read and the guards they need, each of an index the code does not bound (one it bounds
/// reads the words it reads), whatever words the bytes make.
pub(crate) fn pointer_seeds(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    objs: &Objects,
    stores: &[Store],
) -> (crate::vsa::Seeds, SeedReads) {
    let w = written(code, stores);
    let pairs: BTreeSet<u8> = (vars.iter())
        .flat_map(|(&pc, vs)| vs.iter().filter_map(move |v| code.zpy(pc, v.op)))
        .collect();
    let mut seeds = crate::vsa::Seeds::default();
    let mut reads = SeedReads::default();
    if pairs.is_empty() {
        return (seeds, reads);
    }
    let mut acc = Vec::new();
    for (&pc, vs) in vars {
        let Some(states) = sets.states.get(&pc) else {
            continue;
        };
        for v in vs {
            let at = (v.acc.iter())
                .filter(|a| a.store && !a.dummy)
                .filter_map(|a| a.addr.value().filter(|&m| m < 0x100));
            let qs: BTreeSet<u8> = at
                .flat_map(|m| [m as u8, (m as u8).wrapping_sub(1)])
                .filter(|q| pairs.contains(q))
                .collect();
            for q in qs {
                let mut words = BTreeSet::new();
                let (mut read, mut gs) = (BTreeSet::new(), Vec::new());
                let ok = states.iter().all(|st| {
                    acc.clear();
                    let s = crate::vsa::step(code, pc, v, st, &mut acc);
                    let at = |a: u8| s.mem.iter().find(|e| e.0 == a as u16).copied();
                    let (Some((_, Some(l), li)), Some((_, Some(h), hv))) =
                        (at(q), at(q.wrapping_add(1)))
                    else {
                        return false;
                    };
                    let Some((ws, r, g, _)) = pair(code, sets, objs, &w, (l, h), None) else {
                        return false;
                    };
                    if !read_only(code, &r)
                        || g.iter().any(|x| sets.of(x.pc, x.reg as usize).is_some())
                    {
                        return false;
                    }
                    let inside = |x: u8, iv: Iv| (iv.lo..=iv.hi).contains(&(x as u32));
                    words.extend(ws.into_iter().filter(|w| {
                        let [lo, hi] = w.to_le_bytes();
                        inside(lo, li) && inside(hi, hv)
                    }));
                    read.extend(r);
                    gs.extend(g);
                    true
                });
                if !ok || read.len() > 2 * crate::vsa::CAP {
                    continue;
                }
                let e = reads.entry(q).or_default();
                e.0.extend(read);
                e.1.extend(gs);
                if !words.is_empty() && words.len() <= crate::vsa::CAP {
                    seeds.insert((pc, v.op), (q, words.into_iter().collect()));
                }
            }
        }
    }
    (seeds, reads)
}
