//! Abstract register, stack and memory values, their joins and widening thresholds.

use super::expressions::{hull, meet, narrow};
use super::memory::Code;
use crate::addressing::{index_reg, store_base};
use crate::analysis::{operand_bytes, Access, Env, Iv, Var};
use crate::known::Kb;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// Flag registers with predicates: C, Z, N.
pub(super) const FLAGS: [usize; 3] = [8, 9, 14];
/// Registers a predicate can constrain: A, X, Y.
pub(crate) const DATA: usize = 3;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Rel {
    Eq,
    Ne,
    Ge,
    Lt,
}

impl Rel {
    pub(super) fn not(self) -> Rel {
        match self {
            Rel::Eq => Rel::Ne,
            Rel::Ne => Rel::Eq,
            Rel::Ge => Rel::Lt,
            Rel::Lt => Rel::Ge,
        }
    }
}

/// The flag is `rel((x + off) mod 256, k)` for a value `x` bounded by `pre` that each data
/// register `r` with a `shift[r]` holds as `x + shift[r]`, and the tracked byte `mem.0` as
/// `x + mem.1` (at least one does).
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(super) struct Pred {
    pub(super) shift: [Option<u8>; DATA],
    pub(super) mem: Option<(u16, u8)>,
    pub(super) off: u8,
    pub(super) rel: Rel,
    pub(super) k: u8,
    pub(super) pre: Iv,
}

/// How the index of a table byte relates to its index register: still the register's value,
/// the value the register held when an instruction of a carry class wrote it (group: the
/// class's least `pc << 2 | r`, [`Code::grp`]; bytes of one group share their index), the
/// same of bytes read by different loads of one table (the tag's load one of them), the byte at a base plus a register ([`St::src`]) while neither changes
/// (and the group it was made in, [`NOGRP`]: none), or unrelated.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Ix {
    Live,
    Grp(u32),
    Mrg(u32),
    Byte(u16, u8, u32),
    Lost,
}

/// No group ([`Ix::Byte`]).
pub(crate) const NOGRP: u32 = u32::MAX;

impl Ix {
    /// What holds once the byte an index is may have changed: its group.
    pub(super) fn unbyte(self) -> Ix {
        match self {
            Ix::Byte(_, _, NOGRP) => Ix::Lost,
            Ix::Byte(_, _, g) => Ix::Grp(g),
            ix => ix,
        }
    }
    /// The group whose carried value the index is, if any.
    pub(crate) fn group(self) -> Option<u32> {
        match self {
            Ix::Grp(g) | Ix::Mrg(g) => Some(g),
            Ix::Byte(_, _, g) if g != NOGRP => Some(g),
            _ => None,
        }
    }
    /// The relation as tags of one index compare it: a merged group as its group.
    pub(crate) fn rel(self) -> Ix {
        match self {
            Ix::Mrg(g) => Ix::Grp(g),
            ix => ix,
        }
    }
    /// What holds of an index related `a` on one path and `b` on another; groups that differ
    /// are noted to share a class ([`Code::grp`]).
    fn join(code: &Code, a: Ix, b: Ix) -> Ix {
        match (a, b) {
            _ if a == b => a,
            (Ix::Byte(m, x, g), Ix::Byte(n, y, h)) if (m, x) == (n, y) => {
                code.unite(g, h);
                Ix::Byte(m, x, if g == h { g } else { NOGRP })
            }
            _ => match (a.group(), b.group()) {
                (Some(g), Some(h)) if g == h => match (a, b) {
                    (Ix::Mrg(_), _) | (_, Ix::Mrg(_)) => Ix::Mrg(g),
                    _ => Ix::Grp(g),
                },
                (Some(g), Some(h)) => {
                    code.unite(g, h);
                    Ix::Lost
                }
                _ => Ix::Lost,
            },
        }
    }
}

/// A computed transfer `j` through the bytes tagged `lo`, `hi` taken to the targets of its
/// target list whose bits `mask` holds: on its path the word of the bytes is one of them.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) struct Arm {
    pub(crate) j: u16,
    pub(crate) mask: u64,
    pub(crate) lo: Tab,
    pub(crate) hi: Tab,
}

/// A set of addresses, bit `a % 64` of word `a / 64` for `a`.
pub(crate) struct Addrs(Box<[u64; 1024]>);

impl FromIterator<(u16, Bits)> for Addrs {
    /// Each word plus each of the values with it (mod 65536).
    fn from_iter<I: IntoIterator<Item = (u16, Bits)>>(rows: I) -> Addrs {
        let mut out = Box::new([0u64; 1024]);
        for (w, ys) in rows {
            let (at, by) = ((w >> 6) as usize, w & 63);
            for (i, &y) in ys.0.iter().enumerate() {
                let y = (y as u128) << by;
                out[(at + i) & 1023] |= y as u64;
                out[(at + i + 1) & 1023] |= (y >> 64) as u64;
            }
        }
        Addrs(out)
    }
}

impl Addrs {
    /// The addresses, ascending.
    pub(crate) fn iter(&self) -> impl Iterator<Item = u16> + '_ {
        (0u16..).zip(self.0.iter()).flat_map(|(i, &w)| {
            let mut w = w;
            std::iter::from_fn(move || {
                let t = (w != 0).then(|| w.trailing_zeros())?;
                w &= w - 1;
                Some(i << 6 | t as u16)
            })
        })
    }
    /// The interval they lie in, none where there are none.
    pub(super) fn hull(&self) -> Option<Iv> {
        let bit = |i: usize, b: u32| i as u32 * 64 + b;
        let lo = self.0.iter().position(|&w| w != 0)?;
        let hi = self.0.iter().rposition(|&w| w != 0)?;
        Some(Iv {
            lo: bit(lo, self.0[lo].trailing_zeros()),
            hi: bit(hi, 63 - self.0[hi].leading_zeros()),
        })
    }
}

/// What a byte holds beyond its interval: a constant; the byte the load of opcode `op` at
/// `pc` read from a constant base plus index register `reg` ([`NOREG`]: none); or (a pushed
/// byte) any value.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Tab {
    K(u8),
    T { pc: u16, op: u8, reg: u8, ix: Ix },
    Any,
}

pub(crate) const NOREG: u8 = u8::MAX;

/// A set of byte values, bit `v` for `v`.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Default)]
pub struct Bits(pub(super) [u64; 4]);

impl FromIterator<u32> for Bits {
    fn from_iter<I: IntoIterator<Item = u32>>(vs: I) -> Bits {
        let mut b = Bits::default();
        vs.into_iter().for_each(|v| b.add(v));
        b
    }
}

impl Bits {
    pub const ALL: Bits = Bits([!0; 4]);
    /// The set of a 32-byte bitmap: bit `v & 7` of byte `v >> 3` for `v`.
    pub fn from_bitmap(b: &[u8; 32]) -> Bits {
        Bits(std::array::from_fn(|i| {
            u64::from_le_bytes(b[i * 8..i * 8 + 8].try_into().unwrap())
        }))
    }
    pub fn from_words(w: [u64; 4]) -> Bits {
        Bits(w)
    }
    pub(crate) fn add(&mut self, v: u32) {
        self.0[(v >> 6) as usize & 3] |= 1 << (v & 63);
    }
    pub(crate) fn or(self, o: Bits) -> Bits {
        Bits(std::array::from_fn(|i| self.0[i] | o.0[i]))
    }
    pub(crate) fn and(self, o: Bits) -> Bits {
        Bits(std::array::from_fn(|i| self.0[i] & o.0[i]))
    }
    pub(crate) fn subset(self, o: Bits) -> bool {
        self.and(o) == self
    }
    pub fn values(self) -> impl Iterator<Item = u32> {
        (0..4u32).flat_map(move |i| {
            let mut w = self.0[i as usize];
            std::iter::from_fn(move || {
                let t = (w != 0).then(|| w.trailing_zeros())?;
                w &= w - 1;
                Some(i << 6 | t)
            })
        })
    }
    /// The values of `iv` (inside a byte).
    pub(crate) fn range(iv: Iv) -> Bits {
        Bits(std::array::from_fn(|i| {
            let (lo, hi) = (iv.lo.max(i as u32 * 64), iv.hi.min(i as u32 * 64 + 63));
            match lo <= hi {
                true => (u64::MAX >> (63 - (hi - lo))) << (lo - i as u32 * 64),
                false => 0,
            }
        }))
    }
    /// The values `v + k` (mod 256).
    pub(super) fn shifted(self, k: u8) -> Bits {
        self.values().map(|v| (v + k as u32) & 0xff).collect()
    }
    /// The set while it holds at most [`CAP`] values, else none (its interval).
    pub(super) fn capped(self) -> Option<Bits> {
        (self
            .0
            .iter()
            .map(|w| w.count_ones() as usize)
            .sum::<usize>()
            <= CAP)
            .then_some(self)
    }
    pub(crate) fn hull(self) -> Option<Iv> {
        let lo = self.values().next()?;
        let i = (0..4).rev().find(|&i| self.0[i] != 0)?;
        let hi = i as u32 * 64 + 63 - self.0[i].leading_zeros();
        Some(Iv { lo, hi })
    }
    pub(super) fn filter(self, f: impl Fn(u32) -> bool) -> Bits {
        self.values().filter(|&v| f(v)).collect()
    }
}

/// What holds of a byte tagged `a` on one path and `b` on another: bytes of two loads of one
/// table both indexed by the value one class carries are that value's ([`Ix::Mrg`]).
fn join_tab(code: &Code, a: Tab, b: Tab) -> Option<Tab> {
    match (a, b) {
        _ if a == b => Some(a),
        (
            Tab::T { pc, op, reg, ix },
            Tab::T {
                pc: p2,
                op: o2,
                reg: r2,
                ix: i2,
            },
        ) if (op, reg) == (o2, r2) => {
            if pc == p2 {
                return Some(Tab::T {
                    pc,
                    op,
                    reg,
                    ix: Ix::join(code, ix, i2),
                });
            }
            let at = |p: u16| crate::dispatch::load_addr(code, p, op, reg, 0);
            let (g, h) = (ix.group()?, i2.group()?);
            if at(pc)? != at(p2)? {
                return None;
            }
            code.unite(g, h);
            (g == h).then_some(Tab::T {
                pc: pc.min(p2),
                op,
                reg,
                ix: Ix::Mrg(g),
            })
        }
        _ => None,
    }
}

#[derive(Clone, PartialEq, Debug)]
pub(crate) struct St {
    pub(crate) env: Env,
    pub(super) pred: [Option<Pred>; 3],
    /// `A`, `X` and `Y` as `base + off` of the register `base` at the function's entry.
    pub(crate) rel: [Option<(u8, u8)>; DATA],
    /// Zero-page bytes stored at an exact address on every path since the entry.
    pub(super) stored: [u128; 2],
    /// The entries (bit `i % 64` for entry `i`) the state is reached from.
    pub(crate) from: u64,
    /// The start states (bit `i % 64` for state `i`) of the runs that may be in the state
    /// ([`crate::steps`]).
    pub(super) runs: u64,
    /// Known bits of `A`, `X` and `Y`.
    pub(crate) kb: [Kb; DATA],
    /// Table bytes `A`, `X` and `Y` hold.
    pub(crate) tag: [Option<Tab>; DATA],
    /// The byte of the loaded program `A`, `X` and `Y` hold, as a base plus a register
    /// ([`NOREG`]: none), while no store may write it and the register keeps its value.
    pub(crate) src: [Option<(u16, u8)>; DATA],
    /// The computed transfer the path took to reach the state, within its function.
    pub(crate) arm: Option<Arm>,
    /// The values `A`, `X` and `Y` may hold beyond their intervals and known bits, where a
    /// load of constant bytes, an instruction on a set or a branch on one narrowed them.
    pub(crate) set: [Option<Bits>; DATA],
    /// The top three stack bytes, from the top, where pushed since the function's entry.
    pub(crate) push: [Option<Tab>; 3],
    /// The values of the top three stack bytes, alike: a pull takes what its push stored.
    pub(crate) pv: [Option<Pv>; 3],
    /// The two bytes above the function's entry SP, low first (its `JSR`'s return address
    /// less one), as pulls and pushes past the entry leave them.
    pub(crate) above: [Option<Tab>; 2],
    /// Pushes less pulls since the function's entry, where known.
    pub(crate) depth: Option<i8>,
    /// While `X` holds the SP a `TSX` took: the top three stack bytes then, which a load
    /// through `X` from `$0101`-`$0103` reads (a handler reading its `BRK` frame).
    pub(crate) xsp: Option<[Option<Tab>; 3]>,
    /// Tracked bytes ([`Code::vecs`]) whose contents are known, by address: the table byte or
    /// constant they hold, and their interval.
    pub(crate) mem: Vec<(u16, Option<Tab>, Iv)>,
    /// The values tracked bytes of [`St::mem`] may hold beyond their intervals, by address,
    /// at most [`CAP`] each.
    pub(crate) mset: Vec<(u16, Bits)>,
    /// Per `(zp),Y` pointer pair, by low byte, the words it may hold (where a store of one
    /// of its bytes completed it from [`Code::seeds`]), each with the values `Y` may hold
    /// while it does: `{(p, y)}`, at most [`CAP`] words.
    pub(crate) pw: Vec<(u8, Vec<(u16, Bits)>)>,
    /// The pointer pair whose byte at `p + Y` ([`St::pw`]) `A`, `X` and `Y` hold.
    pub(crate) via: [Option<u8>; DATA],
}

/// A pushed byte's interval, known bits and value set (a register's, or the status byte its
/// flags make).
#[derive(Clone, Copy, PartialEq, Debug)]
pub(crate) struct Pv {
    pub(super) iv: Iv,
    pub(super) kb: Kb,
    pub(super) set: Option<Bits>,
}

impl Pv {
    /// The byte `PHA` (`A`) or `PHP` (the status byte, bits 4 and 5 set) pushes in `st`.
    pub(super) fn pushed(st: &St, op: u8) -> Pv {
        if op == 0x48 {
            return Pv {
                iv: st.env[0],
                kb: st.kb[0].meet(Kb::of(st.env[0])),
                set: st.set[0],
            };
        }
        let mut kb = Kb::exact(0x30);
        for (r, bit) in di_pcode::reg::STATUS_BITS {
            match st.env[r].value() {
                Some(x) => kb.v |= (x & 1) << bit,
                None => kb.u |= 1 << bit,
            }
        }
        Pv {
            iv: Iv {
                lo: kb.v,
                hi: kb.v | kb.u,
            },
            kb,
            set: None,
        }
    }
    /// The constant byte `x`.
    pub(super) fn of(x: u8) -> Pv {
        Pv {
            iv: Iv::exact(x as u32),
            kb: Kb::exact(x as u32),
            set: None,
        }
    }
    /// Its value set where kept: its set, else its one value.
    fn held(self) -> Option<Bits> {
        self.set
            .or_else(|| self.iv.value().map(|v| Bits::from_iter([v])))
    }
    fn join(self, o: Pv, w: impl Fn(Iv, Iv) -> Iv) -> Pv {
        Pv {
            iv: w(self.iv, hull(self.iv, o.iv)),
            kb: self.kb.join(o.kb),
            set: self
                .held()
                .zip(o.held())
                .and_then(|(a, b)| a.or(b).capped()),
        }
    }
}

/// The most values a register's value set holds and words a pointer pair's ([`St::pw`]); past
/// it the register keeps its interval and known bits, the pair its bytes' intervals.
pub(crate) const CAP: usize = 64;

impl St {
    pub(super) fn new(env: Env) -> St {
        St {
            env,
            pred: [None; 3],
            rel: [Some((0, 0)), Some((1, 0)), Some((2, 0))],
            stored: [0; 2],
            from: 0,
            runs: u64::MAX,
            kb: std::array::from_fn(|r| Kb::of(env[r])),
            tag: [None; DATA],
            src: [None; DATA],
            arm: None,
            set: [None; DATA],
            push: [None; 3],
            pv: [None; 3],
            above: [None; 2],
            depth: Some(0),
            xsp: None,
            mem: Vec::new(),
            mset: Vec::new(),
            pw: Vec::new(),
            via: [None; DATA],
        }
    }
    /// What is tracked of byte `a` ([`St::mem`]).
    pub(crate) fn tracked(&self, a: impl TryInto<u16>) -> Option<&(u16, Option<Tab>, Iv)> {
        let a = a.try_into().ok()?;
        (self.mem.binary_search_by_key(&a, |e| e.0).ok()).map(|i| &self.mem[i])
    }
    /// The values tracked byte `a` may hold, where known: its set, else its one value.
    pub(crate) fn mvals(&self, a: u16) -> Option<Bits> {
        if let Ok(i) = self.mset.binary_search_by_key(&a, |e| e.0) {
            return Some(self.mset[i].1);
        }
        let v = self.tracked(a)?.2.value()?;
        Some(Bits::from_iter([v]))
    }
    /// Per tracked byte known, its values.
    pub(super) fn mem_values(&self) -> Vec<(u16, Vec<u8>)> {
        (self.mem.iter())
            .filter(|e| e.2 != Iv::full(1))
            .map(|e| {
                let vs = self.mvals(e.0);
                let vs = vs.unwrap_or_else(|| (e.2.lo..=e.2.hi.min(0xff)).collect());
                (e.0, vs.values().map(|v| v as u8).collect())
            })
            .collect()
    }
    /// Keep only the sets of the tracked bytes `keep` holds.
    pub(super) fn mset_keep(&mut self, keep: impl Fn(u16) -> bool) {
        self.mset.retain(|e| keep(e.0));
    }
    /// Give tracked byte `a` the values `b` (none: only its interval).
    pub(super) fn mset_put(&mut self, a: u16, b: Option<Bits>) {
        self.mset.retain(|e| e.0 != a);
        if let Some(b) = b
            .and_then(Bits::capped)
            .filter(|b| b.values().nth(1).is_some())
        {
            let i = self.mset.partition_point(|e| e.0 < a);
            self.mset.insert(i, (a, b));
        }
    }
    /// The words pointer pair `q` holds and the values of `Y` with each ([`St::pw`]).
    pub(crate) fn cursor(&self, q: u8) -> Option<&[(u16, Bits)]> {
        let i = self.pw.binary_search_by_key(&q, |e| e.0).ok()?;
        Some(&self.pw[i].1)
    }
    /// Cut each pair's `Y` values to those `Y` holds, dropping the words left none (and a
    /// pair left no word), then `Y`'s to those some word of every pair holds.
    pub(super) fn cut_y(&mut self) {
        let y = di_pcode::reg::Y;
        let ys = self.vals(y);
        let mut all: Option<Bits> = None;
        self.pw.retain_mut(|(_, ws)| {
            ws.retain_mut(|(_, b)| {
                *b = b.and(ys);
                b.hull().is_some()
            });
            let u = ws.iter().fold(Bits::default(), |u, w| u.or(w.1));
            all = Some(all.map_or(u, |a| a.and(u)));
            !ws.is_empty()
        });
        if let Some(a) = all.filter(|a| a.hull().is_some() && *a != ys) {
            narrow(self, y, a);
        }
    }
    pub(super) fn has(&self, a: u32) -> bool {
        self.stored[(a >> 7) as usize] >> (a & 127) & 1 == 1
    }
    /// Every tag the state holds, read only.
    pub(crate) fn tags(&self) -> impl Iterator<Item = &Tab> {
        let arm = self.arm.iter().flat_map(|a| [&a.lo, &a.hi]);
        (self.tag.iter().chain(&self.push).chain(&self.above))
            .flatten()
            .chain(self.mem.iter().flat_map(|e| e.1.as_ref()))
            .chain(arm)
    }
    /// Every tag the state holds.
    fn tabs(&mut self) -> impl Iterator<Item = &mut Tab> {
        let arm = self.arm.iter_mut().flat_map(|a| [&mut a.lo, &mut a.hi]);
        (self
            .tag
            .iter_mut()
            .chain(&mut self.push)
            .chain(&mut self.above))
        .flatten()
        .chain(self.mem.iter_mut().flat_map(|e| e.1.as_mut()))
        .chain(arm)
    }
    /// An instruction of carry group `g` writes data register `r`, which held the byte `src`:
    /// bytes indexed by its old value become indexed by that byte, else the group (the group
    /// an earlier execution of an instruction of its class made becomes unrelated); bytes
    /// indexed by a byte at a base plus `r` become unrelated.
    pub(super) fn detach(&mut self, g: u32, r: usize, src: Option<(u16, u8)>) {
        let f = |t: &mut Tab| {
            if let Tab::T { reg, ix, .. } = t {
                *ix = match *ix {
                    Ix::Grp(x) | Ix::Mrg(x) if x == g => Ix::Lost,
                    Ix::Byte(m, x, h) => {
                        let b = Ix::Byte(m, x, if h == g { NOGRP } else { h });
                        if x as usize == r {
                            b.unbyte()
                        } else {
                            b
                        }
                    }
                    Ix::Live if *reg as usize == r => {
                        src.map_or(Ix::Grp(g), |(b, x)| Ix::Byte(b, x, g))
                    }
                    ix => ix,
                };
            }
        };
        self.tabs().for_each(f);
    }
    /// Store access `a` of an instruction (opcode `op`, operand bytes `b`) in a state whose
    /// registers are `env` may have written bytes at a base plus a register: they are no
    /// longer known. A store indexed by that register from another constant base writes
    /// another byte.
    pub(super) fn stored_at(&mut self, env: &Env, op: u8, b: [Option<u8>; 2], a: &Access) {
        let r = index_reg(op).map_or(NOREG, |r| r as u8);
        let base = store_base(op, b);
        let hit = |(m, x): (u16, u8)| match base {
            Some(s) if x == r => s == m,
            _ => {
                let i = if x == NOREG {
                    Iv::exact(0)
                } else {
                    env[x as usize]
                };
                a.addr.meets(m as u32 + i.lo, m as u32 + i.hi + 1)
            }
        };
        for e in self.src.iter_mut() {
            if e.is_some_and(hit) {
                *e = None;
            }
        }
        for t in self.tabs() {
            if let Tab::T { ix, .. } = t {
                if matches!(*ix, Ix::Byte(m, x, _) if hit((m, x))) {
                    *ix = ix.unbyte();
                }
            }
        }
    }
    /// The addresses a zero-page pointer access may reach given the intervals of its tracked
    /// pointer bytes: the pointer's hull plus its index, when that does not wrap.
    pub(super) fn pointed(&self, p: crate::analysis::Ptr) -> Option<Iv> {
        self.reach(p).filter(|r| r.hi <= 0xffff)
    }
    /// The pointer's hull plus its index as unwrapped addresses (up to `$100FE`).
    pub(crate) fn reach(&self, p: crate::analysis::Ptr) -> Option<Iv> {
        let (q, h) = (p.lo?.value()?, p.hi.value()?);
        let iv = |a: u32| self.tracked(a).map(|e| e.2);
        let (lo, hi) = (iv(q)?, iv(h)?);
        Some(Iv {
            lo: hi.lo << 8 | lo.lo,
            hi: (hi.hi << 8 | lo.hi) + p.idx,
        })
    }
    /// The value set of data register `r` where kept: its set, else its one value.
    pub(super) fn held(&self, r: usize) -> Option<Bits> {
        self.set[r].or_else(|| self.env[r].value().map(|v| Bits::from_iter([v])))
    }
    pub(crate) fn vals(&self, r: usize) -> Bits {
        self.set[r].unwrap_or_else(|| {
            let iv = meet(self.env[r], Iv::full(1)).unwrap_or(Iv::full(1));
            if self.kb[r].u & 0xff == 0xff {
                return Bits::range(iv);
            }
            self.kb[r].values(iv).collect()
        })
    }
    /// What data register `r` holds as a tag: its table byte, else its constant.
    pub(super) fn val(&self, r: usize) -> Option<Tab> {
        self.tag[r].or_else(|| self.env[r].value().map(|x| Tab::K(x as u8)))
    }
    /// The state a callee starts in after a `JSR` from this one returning to `ret`.
    pub(super) fn callee(&self, ret: u16) -> St {
        let [lo, hi] = ret.wrapping_sub(1).to_le_bytes();
        St {
            above: [Some(Tab::K(lo)), Some(Tab::K(hi))],
            stored: self.stored,
            from: self.from,
            runs: self.runs,
            kb: self.kb,
            tag: self.tag,
            src: self.src,
            set: self.set,
            mem: self.mem.clone(),
            mset: self.mset.clone(),
            pw: self.pw.clone(),
            via: self.via,
            ..St::new(self.env)
        }
    }
}

/// Program constants and their neighbours: the bounds a widened register stops at.
#[derive(Clone, PartialEq)]
pub(super) struct Thresholds {
    up: [u8; 256],
    down: [u8; 256],
}

impl Thresholds {
    /// The sign boundary, the extremes and the compared-with immediates of the program and
    /// their neighbours.
    pub(super) fn new(vars: &FxHashMap<u16, Vec<Var>>, code: &Code) -> Self {
        let mut marks = FixedBitSet::with_capacity(256);
        marks.extend([0, 0x7f, 0x80, 0xff]);
        for (&pc, vs) in vars {
            if vs.iter().any(|v| matches!(v.op, 0xc9 | 0xe0 | 0xc0)) {
                if let Some(k) = operand_bytes(code.img, code.cells, pc, 2)[0] {
                    marks.extend([
                        k.saturating_sub(1) as usize,
                        k as usize,
                        (k as usize + 1).min(255),
                    ]);
                }
            }
        }
        Thresholds::from_marks(&marks)
    }
    fn from_marks(marks: &FixedBitSet) -> Self {
        let (mut up, mut down) = ([0u8; 256], [0u8; 256]);
        let mut next = 255u8;
        for (x, u) in up.iter_mut().enumerate().rev() {
            if marks.contains(x) {
                next = x as u8;
            }
            *u = next;
        }
        let mut prev = 0u8;
        for (x, d) in down.iter_mut().enumerate() {
            if marks.contains(x) {
                prev = x as u8;
            }
            *d = prev;
        }
        Thresholds { up, down }
    }
    fn widen(&self, old: Iv, new: Iv) -> Iv {
        Iv {
            lo: if new.lo < old.lo {
                self.down[new.lo as usize] as u32
            } else {
                new.lo
            },
            hi: if new.hi > old.hi {
                self.up[new.hi as usize] as u32
            } else {
                new.hi
            },
        }
    }
}

/// The pointer pairs both `a` and `b` hold words for, each word's `Y` values united, while
/// at most [`CAP`] words.
fn join_pw(
    a: &[(u8, Vec<(u16, Bits)>)],
    b: &[(u8, Vec<(u16, Bits)>)],
) -> Vec<(u8, Vec<(u16, Bits)>)> {
    let mut out = Vec::new();
    for (q, x) in a {
        let Ok(j) = b.binary_search_by_key(q, |e| e.0) else {
            continue;
        };
        let mut ws: Vec<(u16, Bits)> = x.iter().chain(&b[j].1).copied().collect();
        ws.sort_unstable_by_key(|w| w.0);
        ws.dedup_by(|n, o| {
            let same = n.0 == o.0;
            if same {
                o.1 = o.1.or(n.1);
            }
            same
        });
        if ws.len() <= CAP {
            out.push((*q, ws));
        }
    }
    out
}

/// The hull of `a` and `b`, widened when `widen` is given.
pub(super) fn join(code: &Code, a: &St, b: &St, widen: Option<&Thresholds>) -> St {
    let w = |old: Iv, new: Iv| widen.map_or(new, |t| t.widen(old, new));
    let mut env = a.env;
    for (e, &y) in env.iter_mut().zip(&b.env) {
        *e = w(*e, hull(*e, y));
    }
    let mut pred = [None; 3];
    for (p, (x, y)) in pred.iter_mut().zip(a.pred.iter().zip(&b.pred)) {
        *p = match (x, y) {
            (Some(x), Some(y)) if (x.off, x.rel, x.k) == (y.off, y.rel, y.k) => {
                let shift =
                    std::array::from_fn(|r| x.shift[r].filter(|_| x.shift[r] == y.shift[r]));
                let mem = x.mem.filter(|_| x.mem == y.mem);
                (shift.iter().any(Option::is_some) || mem.is_some()).then_some(Pred {
                    shift,
                    mem,
                    pre: w(x.pre, hull(x.pre, y.pre)),
                    ..*x
                })
            }
            _ => None,
        };
    }
    let rel = std::array::from_fn(|r| if a.rel[r] == b.rel[r] { a.rel[r] } else { None });
    let stored = [a.stored[0] & b.stored[0], a.stored[1] & b.stored[1]];
    // A byte one path indexes by a register holding the byte another indexes it by.
    let byte = |s: &St, t: Tab| match t {
        Tab::T {
            pc,
            op,
            reg,
            ix: Ix::Live,
        } if (reg as usize) < DATA => s.src[reg as usize].map_or(t, |(m, x)| Tab::T {
            pc,
            op,
            reg,
            ix: Ix::Byte(m, x, NOGRP),
        }),
        t => t,
    };
    let jt = |x: Tab, y: Tab| match join_tab(code, x, y) {
        Some(Tab::T { ix: Ix::Lost, .. }) => join_tab(code, byte(a, x), byte(b, y)),
        t => t,
    };
    let tab = |x: Option<Tab>, y: Option<Tab>| jt(x?, y?);
    St {
        env,
        pred,
        rel,
        stored,
        from: a.from | b.from,
        runs: a.runs | b.runs,
        kb: std::array::from_fn(|r| {
            let k = |s: &St| s.kb[r].meet(Kb::of(s.env[r]));
            k(a).join(k(b))
        }),
        tag: std::array::from_fn(|r| tab(a.tag[r], b.tag[r])),
        src: std::array::from_fn(|r| a.src[r].filter(|_| a.src[r] == b.src[r])),
        arm: a.arm.zip(b.arm).and_then(|(x, y)| {
            (x.j == y.j).then_some(())?;
            Some(Arm {
                mask: x.mask | y.mask,
                lo: jt(x.lo, y.lo)?,
                hi: jt(x.hi, y.hi)?,
                ..x
            })
        }),
        set: std::array::from_fn(|r| a.held(r)?.or(b.held(r)?).capped()),
        push: std::array::from_fn(|i| match (a.push[i], b.push[i]) {
            (Some(x), Some(y)) => Some(jt(x, y).unwrap_or(Tab::Any)),
            _ => None,
        }),
        pv: std::array::from_fn(|i| Some(a.pv[i]?.join(b.pv[i]?, w))),
        above: std::array::from_fn(|i| tab(a.above[i], b.above[i])),
        depth: if a.depth == b.depth { a.depth } else { None },
        pw: join_pw(&a.pw, &b.pw),
        via: std::array::from_fn(|r| a.via[r].filter(|_| a.via[r] == b.via[r])),
        xsp: a.xsp.filter(|_| a.xsp == b.xsp),
        mem: a
            .mem
            .iter()
            .filter_map(|&(m, x, i)| {
                let (_, y, j) = *b.tracked(m)?;
                let t = x.zip(y).and_then(|(x, y)| jt(x, y));
                let set = a
                    .mvals(m)
                    .zip(b.mvals(m))
                    .and_then(|(p, q)| p.or(q).capped());
                let iv = set.and_then(Bits::hull).unwrap_or_else(|| w(i, hull(i, j)));
                (t.is_some() || iv != Iv::full(1)).then_some((m, t, iv))
            })
            .collect(),
        mset: (a.mem.iter())
            .filter_map(|e| {
                let u = a.mvals(e.0)?.or(b.mvals(e.0)?).capped()?;
                u.values().nth(1).is_some().then_some((e.0, u))
            })
            .collect(),
    }
}
