//! Index sets and the memory objects they select.

use super::address::{indexed, load_addr};
use super::tables::base;
use crate::addressing::index_reg;
use crate::analysis::{operand_bytes, Iv, Var, TOP_ENV};
use crate::scev::{Induction, Place};
use crate::vsa::{Code, Ix, St, Tab, NOREG};
use crate::why::{By, Extent, Of};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;
use std::collections::BTreeSet;

/// The analysis results index and value sets come from: the states of every context per
/// instruction start, their join, the loops' induction variables, the predecessors of each
/// start and the entries.
pub(crate) struct Sets<'a> {
    pub(crate) states: FxHashMap<u16, Vec<&'a St>>,
    /// The context of each of `states`.
    pub(crate) cx: FxHashMap<u16, Vec<u32>>,
    /// Per return site, the states of the calls returning to it, by context.
    pub(crate) calls: FxHashMap<u16, Vec<(u32, &'a St)>>,
    /// Whether a register held as its function's entry value takes the values of the calls
    /// entering the context ([`Sets::values`]).
    pub(crate) entered: bool,
    pub(crate) merged: &'a FxHashMap<u16, St>,
    pub(crate) ind: &'a [Induction],
    pub(crate) preds: FxHashMap<u16, Vec<u16>>,
    pub(crate) roots: &'a [u16],
    /// The values of the bytes stores write (`cell_values`) and the address intervals of
    /// the stores of unknown address, once found.
    pub(crate) mem: Option<(Vals, Vec<Iv>)>,
}

/// Per byte, the values it may hold (`None`: any).
pub(crate) type Vals = FxHashMap<u16, Option<BTreeSet<u8>>>;

impl Sets<'_> {
    /// The values data register `r` may hold in state `s` of context `c`, and whether they
    /// are bounded: its value set, else its interval cut by its known bits, and (with
    /// [`Sets::entered`]) where it holds its function's entry value of a register plus a
    /// constant, by the values that register holds in the calls entering the context
    /// (bounded where they all are).
    fn values(&self, c: u32, s: &St, r: usize, seen: &mut Vec<u32>) -> ([bool; 0x100], bool) {
        let mut ok = [false; 0x100];
        let vals = s.vals(r);
        vals.values().for_each(|x| ok[x as usize] = true);
        let mut bounded = s.env[r] != Iv::full(1) || s.set[r].is_some() && ok.iter().any(|&x| !x);
        let calls = u16::try_from(c).ok().and_then(|c| self.calls.get(&c));
        let rel = s.rel[r].filter(|_| self.entered && !seen.contains(&c));
        if let (Some((b, off)), Some(cs)) = (rel, calls) {
            seen.push(c);
            let (mut up, mut all) = ([false; 0x100], true);
            for &(c2, s2) in cs {
                let (v, bd) = self.values(c2, s2, b as usize, seen);
                all &= bd;
                (0..0x100usize)
                    .filter(|&x| v[x])
                    .for_each(|x| up[(x + off as usize) & 0xff] = true);
            }
            seen.pop();
            ok.iter_mut().zip(up).for_each(|(o, u)| *o &= u);
            bounded |= all;
        }
        (ok, bounded)
    }
    /// Per context at `pc`, the values of data register `r` ([`Sets::values`]).
    fn each(&self, pc: u16, r: usize) -> impl Iterator<Item = ([bool; 0x100], bool)> + '_ {
        let states = self.states.get(&pc).map_or(&[][..], Vec::as_slice);
        let cx = self.cx.get(&pc).map_or(&[][..], Vec::as_slice);
        states
            .iter()
            .zip(cx)
            .map(move |(s, &c)| self.values(c, s, r, &mut Vec::new()))
    }
    /// The values data register `r` may hold at `pc`, bounded or not ([`Sets::values`]).
    pub(crate) fn any(&self, pc: u16, r: usize) -> Vec<u8> {
        let mut ok = [false; 0x100];
        for (v, _) in self.each(pc, r) {
            ok.iter_mut().zip(v).for_each(|(o, x)| *o |= x);
        }
        (0..0x100).filter(|&x| ok[x]).map(|x| x as u8).collect()
    }
    /// The values data register `r` may hold at `pc` where it holds a byte of the loaded
    /// program ([`St::src`](crate::vsa::St)) in every context: those the byte may hold at each
    /// address the context gives it, its entry byte and the values of every store that may
    /// write it.
    pub(crate) fn held(&self, code: &Code, pc: u16, r: usize) -> Option<Vec<u8>> {
        let (vals, unknown) = self.mem.as_ref()?;
        let mut ok = [false; 0x100];
        let states = self.states.get(&pc)?;
        for (s, &c) in states.iter().zip(&self.cx[&pc]) {
            let (b, x) = s.src[r]?;
            let xs: Vec<u32> = match x {
                NOREG => vec![0],
                x => {
                    let v = self.values(c, s, x as usize, &mut Vec::new()).0;
                    (0..0x100).filter(|&i| v[i as usize]).collect()
                }
            };
            for a in xs.into_iter().map(|i| b.wrapping_add(i as u16)) {
                let seen = code.observed.contains(a as usize);
                if seen || unknown.iter().any(|i| i.meets(a as u32, a as u32 + 1)) {
                    return None;
                }
                match vals.get(&a) {
                    Some(v) => v.as_ref()?.iter().for_each(|&v| ok[v as usize] = true),
                    None => ok[code.img[a as usize] as usize] = true,
                }
            }
        }
        Some((0..0x100).filter(|&x| ok[x]).map(|x| x as u8).collect())
    }
    /// The values data register `r` may hold at `pc` ([`Sets::values`]) cut by the loops'
    /// trip bounds; `None` (unbounded) when neither bounds them.
    pub(crate) fn of(&self, pc: u16, r: usize) -> Option<Vec<u8>> {
        let mut ok = [false; 0x100];
        let mut bounded = true;
        for (v, b) in self.each(pc, r) {
            ok.iter_mut().zip(v).for_each(|(o, x)| *o |= x);
            bounded &= b;
        }
        for i in self.ind.iter().filter(|i| i.var == Place::Reg(r as u8)) {
            let (Some(t), Some(&e)) = (i.trips, i.at.get(&pc)) else {
                continue;
            };
            bounded = true;
            let mut on = [false; 0x100];
            for s0 in i.start.lo..=i.start.hi {
                for k in 0..t {
                    on[((s0 + e as u32 + k * i.step as u32) & 0xff) as usize] = true;
                }
            }
            for (a, b) in ok.iter_mut().zip(on) {
                *a &= b;
            }
        }
        bounded.then(|| (0..0x100).filter(|&x| ok[x]).map(|x| x as u8).collect())
    }
}

/// Where tables end: the least address each base the code accesses (a constant operand,
/// indexed or not) is accessed at, the instruction bytes and the end of the loaded program.
pub(crate) struct Objects {
    starts: Vec<(u32, u16)>,
    pub(crate) code: Vec<u32>,
    end: u32,
    /// Per table base, the bases the code also reads with the same index value: the columns
    /// of one table.
    columns: FxHashMap<u16, Vec<u16>>,
    /// Per table base, one past the last address the run facts saw a load from it read: its
    /// extent holds every such address.
    pub(crate) reach: FxHashMap<u16, u32>,
}

impl Objects {
    pub(crate) fn new(
        code: &Code,
        vars: &FxHashMap<u16, Vec<Var>>,
        merged: &FxHashMap<u16, St>,
        bytes: &FixedBitSet,
        loaded: Option<(u32, u32)>,
        states: &FxHashMap<u16, Vec<&St>>,
        loads: &[(u16, Vec<u16>)],
    ) -> Objects {
        let mut first: FxHashMap<u16, u32> = FxHashMap::default();
        let mut reach: FxHashMap<u16, u32> = FxHashMap::default();
        let mut acc = Vec::new();
        let at = |acc: &mut Vec<_>, t: &Template, b, r: Option<usize>, x: u32| {
            *acc = indexed(t, b, r.map(|r| (r, Iv::exact(x))));
        };
        for (&pc, vs) in vars {
            let env = merged.get(&pc).map_or(TOP_ENV, |s| s.env);
            for v in vs {
                let t = Template::of(v.op);
                let b = operand_bytes(code.img, code.cells, pc, t.len);
                let r = index_reg(v.op);
                let lo = r.map_or(0, |r| env[r].lo);
                at(&mut acc, t, b, r, 0);
                let base: Vec<Option<u32>> = acc
                    .iter()
                    .map(|a| a.addr.value().filter(|_| !a.dummy))
                    .collect();
                let seen = (loads.binary_search_by_key(&pc, |e| e.0).ok()).map(|i| &loads[i].1);
                for bs in base.iter().zip(&acc).filter(|e| !e.1.store).map(|e| e.0) {
                    let (Some(bs), Some(xs)) = (*bs, seen) else {
                        continue;
                    };
                    let last = (xs.iter().map(|&x| x as u32))
                        .filter(|&x| bs <= x && x <= bs + 0xff)
                        .max();
                    if let Some(x) = last {
                        let e = reach.entry(bs as u16).or_insert(x + 1);
                        *e = (*e).max(x + 1);
                    }
                }
                at(&mut acc, t, b, r, lo);
                for (bs, a) in base.into_iter().zip(&acc) {
                    if let (Some(bs), Some(st)) = (bs, a.addr.value()) {
                        let e = first.entry(bs as u16).or_insert(st);
                        *e = (*e).min(st);
                    }
                }
            }
        }
        let mut starts: Vec<(u32, u16)> = first.into_iter().map(|(b, s)| (s, b)).collect();
        starts.sort_unstable();
        // A table load whose register still holds the index another tag was read with reads
        // another column of the same table.
        let mut columns: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        for (&pc, vs) in vars {
            for v in vs {
                let Some(Tab::T { reg: r, .. }) = crate::vsa::table(code, pc, v.op) else {
                    continue;
                };
                let Some(b) = load_addr(code, pc, v.op, r, 0).filter(|_| r != NOREG) else {
                    continue;
                };
                for st in states.get(&pc).into_iter().flatten() {
                    let held = st.tag.iter().chain(&st.push).flatten();
                    for t in held.chain(st.mem.iter().filter_map(|e| e.1.as_ref())) {
                        if let Tab::T {
                            reg, ix: Ix::Live, ..
                        } = *t
                        {
                            if let (true, Some(o)) = (reg == r, base(code, *t)) {
                                if o != b {
                                    columns.entry(b).or_default().push(o);
                                    columns.entry(o).or_default().push(b);
                                }
                            }
                        }
                    }
                }
            }
        }
        for c in columns.values_mut() {
            c.sort_unstable();
            c.dedup();
        }
        Objects {
            starts,
            code: bytes.ones().map(|a| a as u32).collect(),
            end: loaded.map_or(0x10000, |l| l.1),
            columns,
            reach,
        }
    }
    /// Base `b` and the bases the code reads with the same index value: one table's columns.
    pub(crate) fn table_of(&self, b: u16) -> Vec<u16> {
        let mut t = vec![b];
        t.extend(self.columns.get(&b).into_iter().flatten());
        t.sort_unstable();
        t
    }
    /// The first address from `s` on that holds an instruction byte or lies past the loaded
    /// program, or past `s` at which the code starts accessing a base other than `bases`, and
    /// which of them it is.
    fn end(&self, s: u32, bases: &[u16]) -> (u32, By) {
        let i = self.starts.partition_point(|e| e.0 <= s);
        let o = self.starts[i..].iter().find(|e| !bases.contains(&e.1));
        let c = self.code[self.code.partition_point(|&a| a < s)..].first();
        [
            o.map(|e| (e.0, By::Object)),
            c.map(|&a| (a, By::Code)),
            Some((0x10000, By::Wrap)),
            Some((self.end.max(s), By::Loaded)),
        ]
        .into_iter()
        .flatten()
        .min_by_key(|e| e.0)
        .unwrap()
    }
    /// How many of the index values `xs` (ascending) read every column `bases` inside its
    /// extent: from its first byte to its end ([`Objects::end`], the table's other columns,
    /// those the code reads with the same index value too, not counted, and the first of
    /// `stops` (ascending) past its first byte), and no byte another column read at an
    /// earlier value. A prefix of `xs`; with fewer than all, the extent that ended it.
    pub(crate) fn valid(&self, bases: &[u16], xs: &[u8], stops: &[u32]) -> (usize, Option<Extent>) {
        let Some(&x0) = xs.first() else {
            return (0, None);
        };
        let mut same = bases.to_vec();
        for b in bases {
            same.extend(self.columns.get(b).into_iter().flatten());
        }
        let ends: Vec<(u32, By)> = bases
            .iter()
            .map(|&b| {
                let s = b as u32 + x0 as u32;
                let stop = stops[stops.partition_point(|&t| t <= s)..].first();
                let e = self.end(s, &same);
                let e = match stop {
                    Some(&t) if t < e.0 => (t, By::Target),
                    _ => e,
                };
                match self.reach.get(&b) {
                    Some(&r) if r > e.0 => (r, e.1),
                    _ => e,
                }
            })
            .collect();
        let mut claimed: FxHashMap<u32, usize> = FxHashMap::default();
        for (n, &x) in xs.iter().enumerate() {
            let at: Vec<u32> = bases.iter().map(|&b| b as u32 + x as u32).collect();
            let bad = at.iter().enumerate().find_map(|(j, &a)| {
                let ext = |end, by| Extent {
                    of: Of::Data,
                    base: bases[j],
                    end,
                    by,
                    store: None,
                };
                if a >= ends[j].0 {
                    return Some(ext(ends[j].0, ends[j].1));
                }
                let seen = self.reach.get(&bases[j]).is_some_and(|&r| a < r);
                claimed
                    .get(&a)
                    .filter(|&&c| bases[c] != bases[j] && !seen)
                    .map(|_| ext(a, By::Column))
            });
            if bad.is_some() {
                return (n, bad);
            }
            for (j, a) in at.into_iter().enumerate() {
                claimed.insert(a, j);
            }
        }
        (xs.len(), None)
    }
}
