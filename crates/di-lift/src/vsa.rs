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

use crate::analysis::{
    absint_ranges, flow_succs, operand_bytes, stack_delta, Access, Entry, Env, Flow, Iv, Tg, Var,
    TOP_ENV,
};
use crate::ir::fold;
use crate::known::{self, Kb};
use di_pcode::{CtrlKind, Op, Opc, Slot, Space, Template, Vn, UNIQUE_SIZE};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::{BTreeSet, VecDeque};

/// Flag registers with predicates: C, Z, N.
const FLAGS: [usize; 3] = [8, 9, 14];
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
    fn not(self) -> Rel {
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
struct Pred {
    shift: [Option<u8>; DATA],
    mem: Option<(u16, u8)>,
    off: u8,
    rel: Rel,
    k: u8,
    pre: Iv,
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
    fn unbyte(self) -> Ix {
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
pub struct Bits([u64; 4]);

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
    pub(crate) fn has(&self, v: u32) -> bool {
        self.0[(v >> 6) as usize & 3] >> (v & 63) & 1 == 1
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
    fn shifted(self, k: u8) -> Bits {
        self.values().map(|v| (v + k as u32) & 0xff).collect()
    }
    /// The set while it holds at most [`CAP`] values, else none (its interval).
    fn capped(self) -> Option<Bits> {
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
    fn filter(self, f: impl Fn(u32) -> bool) -> Bits {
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
    pred: [Option<Pred>; 3],
    /// `A`, `X` and `Y` as `base + off` of the register `base` at the function's entry.
    pub(crate) rel: [Option<(u8, u8)>; DATA],
    /// Zero-page bytes stored at an exact address on every path since the entry: a protected
    /// pointer pair whose high byte is one holds its window, as its stores are checked.
    stored: [u128; 2],
    /// The entries (bit `i % 64` for entry `i`) the state is reached from.
    pub(crate) from: u64,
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
    /// Pointer pairs some instruction since the entry stored, by low byte, and their values
    /// ([`crate::word`], [`reach`]'s pass only).
    pub(crate) wide: Vec<(u16, Option<crate::word::Wv>)>,
    /// What `A`, `X` and `Y`, and tracked bytes, hold of 16-bit quantities.
    pub(crate) half: [Option<crate::word::Half>; DATA],
    pub(crate) mhalf: Vec<(u16, crate::word::Half)>,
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
    iv: Iv,
    kb: Kb,
    set: Option<Bits>,
}

impl Pv {
    /// The byte `PHA` (`A`) or `PHP` (the status byte, bits 4 and 5 set) pushes in `st`.
    fn pushed(st: &St, op: u8) -> Pv {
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
    fn of(x: u8) -> Pv {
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
    fn new(env: Env) -> St {
        St {
            env,
            pred: [None; 3],
            rel: [Some((0, 0)), Some((1, 0)), Some((2, 0))],
            stored: [0; 2],
            from: 0,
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
            wide: Vec::new(),
            half: [None; DATA],
            mhalf: Vec::new(),
            pw: Vec::new(),
            via: [None; DATA],
        }
    }
    /// The values tracked byte `a` may hold, where known: its set, else its one value.
    pub(crate) fn mvals(&self, a: u16) -> Option<Bits> {
        if let Ok(i) = self.mset.binary_search_by_key(&a, |e| e.0) {
            return Some(self.mset[i].1);
        }
        let v = self.mem.iter().find(|e| e.0 == a)?.2.value()?;
        Some(Bits::from_iter([v]))
    }
    /// Per tracked byte known, its values.
    fn mem_values(&self) -> Vec<(u16, Vec<u8>)> {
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
    fn mset_keep(&mut self, keep: impl Fn(u16) -> bool) {
        self.mset.retain(|e| keep(e.0));
    }
    /// Give tracked byte `a` the values `b` (none: only its interval).
    fn mset_put(&mut self, a: u16, b: Option<Bits>) {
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
    fn cut_y(&mut self) {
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
    fn has(&self, a: u32) -> bool {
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
    fn detach(&mut self, g: u32, r: usize, src: Option<(u16, u8)>) {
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
    /// Store access `a` of an instruction (template `t`, operand bytes `b`) in a state whose
    /// registers are `env` may have written bytes at a base plus a register: they are no
    /// longer known. A store indexed by that register from another constant base writes
    /// another byte.
    fn stored_at(&mut self, env: &Env, t: &Template, b: [Option<u8>; 2], a: &Access) {
        let r = [di_pcode::reg::X, di_pcode::reg::Y]
            .into_iter()
            .find(|&r| crate::dispatch::addresses(t, b, r))
            .map_or(NOREG, |r| r as u8);
        let base = (t.len == 3 && b.iter().all(Option::is_some))
            .then(|| store_base(t, b))
            .flatten();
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
    fn pointed(&self, p: crate::analysis::Ptr) -> Option<Iv> {
        self.reach(p).filter(|r| r.hi <= 0xffff)
    }
    /// The pointer's hull plus its index as unwrapped addresses (up to `$100FE`).
    pub(crate) fn reach(&self, p: crate::analysis::Ptr) -> Option<Iv> {
        let (q, h) = (p.lo?.value()?, p.hi.value()?);
        let iv = |a: u32| self.mem.iter().find(|e| e.0 as u32 == a).map(|e| e.2);
        let (lo, hi) = (iv(q)?, iv(h)?);
        Some(Iv {
            lo: hi.lo << 8 | lo.lo,
            hi: (hi.hi << 8 | lo.hi) + p.idx,
        })
    }
    /// The value set of data register `r` where kept: its set, else its one value.
    fn held(&self, r: usize) -> Option<Bits> {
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
    fn val(&self, r: usize) -> Option<Tab> {
        self.tag[r].or_else(|| self.env[r].value().map(|x| Tab::K(x as u8)))
    }
    /// The state a callee starts in after a `JSR` from this one returning to `ret`.
    fn callee(&self, ret: u16) -> St {
        let [lo, hi] = ret.wrapping_sub(1).to_le_bytes();
        St {
            above: [Some(Tab::K(lo)), Some(Tab::K(hi))],
            stored: self.stored,
            from: self.from,
            kb: self.kb,
            tag: self.tag,
            src: self.src,
            set: self.set,
            mem: self.mem.clone(),
            mset: self.mset.clone(),
            wide: self.wide.clone(),
            half: self.half,
            mhalf: self.mhalf.clone(),
            pw: self.pw.clone(),
            via: self.via,
            ..St::new(self.env)
        }
    }
}

/// A one-byte value as a symbol: `base + off`, bit 7 of it, or a condition on it.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Sym {
    Lin(u8, u8),
    Bit7(u8, u8),
    Cond(u8, u8, Rel, u8),
    /// A constant.
    K(u8),
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Val {
    C(u8),
    S(Sym),
}

/// Symbols of the registers after `ops` (entry `A`, `X`, `Y` are bases 0-2, each load a new
/// base) and the mask of registers they write.
fn symbolic(ops: &[Op], b: [Option<u8>; 2], dec: Option<u8>) -> ([Option<Sym>; 16], u32) {
    let (reg, written, _) = symbolic_in(ops, b, (None, dec, [None; DATA]), None);
    (reg, written)
}

/// The base of the byte at a tracked address in [`symbolic_in`].
pub(crate) const MEM: u8 = u8::MAX;

/// A base symbolic evaluation leaves to its caller (see [`symbolic_in`]).
pub(crate) const VAR: u8 = DATA as u8;

/// [`symbolic`] with the carry and the decimal flag known and the data registers' symbols
/// before the instruction (`known`; `None`: their own bases, [`VAR`] is free for the caller)
/// and, for a tracked address `mem` whose loads are base [`MEM`], the symbol of the last value
/// stored there (`Some(None)`: not a symbol).
pub(crate) fn symbolic_in(
    ops: &[Op],
    b: [Option<u8>; 2],
    known: (Option<u8>, Option<u8>, [Option<Sym>; DATA]),
    mem: Option<u32>,
) -> ([Option<Sym>; 16], u32, Option<Option<Sym>>) {
    let (carry, dec, regs) = known;
    let val = |s: Sym| match s {
        Sym::K(k) => Val::C(k),
        s => Val::S(s),
    };
    let mut stored = None;
    let mut reg = [None; 16];
    for (r, s) in reg.iter_mut().enumerate().take(DATA) {
        *s = Some(regs[r].unwrap_or(Sym::Lin(r as u8, 0)));
    }
    let mut uniq = [None; UNIQUE_SIZE];
    let (mut written, mut fresh) = (0u32, DATA as u8);
    for op in ops {
        let get =
            |v: Vn, reg: &[Option<Sym>; 16], uniq: &[Option<Sym>; UNIQUE_SIZE]| -> Option<Val> {
                if v.size() != 1 {
                    return None;
                }
                match v.space() {
                    Space::Reg if v.off() == 8 && written >> 8 & 1 == 0 && carry.is_some() => {
                        carry.map(Val::C)
                    }
                    Space::Reg if v.off() == 11 && written >> 11 & 1 == 0 && dec.is_some() => {
                        dec.map(Val::C)
                    }
                    Space::Const => match v.slot() {
                        Slot::Fixed => u8::try_from(v.off()).ok().map(Val::C),
                        Slot::B1 => b[0].map(Val::C),
                        _ => None,
                    },
                    Space::Reg => reg[v.off() as usize].map(val),
                    Space::Unique => uniq[v.off() as usize].map(val),
                    Space::Ram => None,
                }
            };
        let (x, y) = (get(op.ins[0], &reg, &uniq), get(op.ins[1], &reg, &uniq));
        let lin = |a, c| match (a, c) {
            (Some(Val::S(Sym::Lin(b, o))), Some(Val::C(k)))
            | (Some(Val::C(k)), Some(Val::S(Sym::Lin(b, o)))) => Some((b, o, k)),
            _ => None,
        };
        let cond = |rel, k, (b, o): (u8, u8)| Some(Sym::Cond(b, o, rel, k));
        let at = |v: Vn| match v.space() {
            Space::Const if v.slot() == Slot::Fixed => Some(v.off()),
            Space::Const => crate::analysis::slot_iv(v.slot(), b, v.size()).value(),
            _ => None,
        };
        let r = match op.opc {
            Opc::Copy if matches!(x, Some(Val::C(_))) => match x {
                Some(Val::C(k)) => Some(Sym::K(k)),
                _ => None,
            },
            o if matches!(
                o,
                Opc::IntAdd
                    | Opc::IntSub
                    | Opc::IntAnd
                    | Opc::IntOr
                    | Opc::IntXor
                    | Opc::IntLeft
                    | Opc::IntRight
                    | Opc::IntEqual
                    | Opc::IntNotEqual
                    | Opc::IntLess
                    | Opc::IntLessEqual
                    | Opc::IntCarry
            ) && matches!((x, y), (Some(Val::C(_)), Some(Val::C(_)))) =>
            {
                match (x, y) {
                    (Some(Val::C(p)), Some(Val::C(q))) => {
                        Some(Sym::K(fold(o, p as u32, q as u32, 1, 1) as u8))
                    }
                    _ => None,
                }
            }
            Opc::IntAnd if matches!(x, Some(Val::C(0))) || matches!(y, Some(Val::C(0))) => {
                Some(Sym::K(0))
            }
            Opc::IntAnd | Opc::IntOr if x.is_some() && x == y => match x {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::IntAnd if matches!(y, Some(Val::C(0xff))) => match x {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::IntAnd if matches!(x, Some(Val::C(0xff))) => match y {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::IntOr | Opc::IntXor if matches!(y, Some(Val::C(0))) => match x {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::IntOr | Opc::IntXor if matches!(x, Some(Val::C(0))) => match y {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::Load if op.out.size() == 1 && mem.is_some() && at(op.ins[0]) == mem => {
                Some(Sym::Lin(MEM, 0))
            }
            Opc::Load if op.out.size() == 1 => {
                fresh = fresh.wrapping_add(1);
                Some(Sym::Lin(fresh, 0))
            }
            Opc::Store if mem.is_some() && at(op.ins[0]) == mem => {
                stored = Some(match y {
                    Some(Val::S(s)) => Some(s),
                    _ => None,
                });
                None
            }
            Opc::Copy => match x {
                Some(Val::S(s)) => Some(s),
                _ => None,
            },
            Opc::IntAdd => lin(x, y).map(|(b, o, k)| Sym::Lin(b, o.wrapping_add(k))),
            Opc::IntSub => match (x, y) {
                (Some(Val::S(Sym::Lin(b, o))), Some(Val::C(k))) => {
                    Some(Sym::Lin(b, o.wrapping_sub(k)))
                }
                _ => None,
            },
            Opc::IntAnd => lin(x, y)
                .filter(|&(_, _, k)| k == 0x80)
                .map(|(b, o, _)| Sym::Bit7(b, o)),
            Opc::IntEqual | Opc::IntNotEqual => {
                let eq = op.opc == Opc::IntEqual;
                match (x, y) {
                    (Some(Val::S(Sym::Bit7(b, o))), Some(Val::C(0))) => {
                        let (rel, k) = if eq { (Rel::Lt, 0x80) } else { (Rel::Ge, 0x80) };
                        cond(rel, k, (b, o))
                    }
                    _ => lin(x, y)
                        .and_then(|(b, o, k)| cond(if eq { Rel::Eq } else { Rel::Ne }, k, (b, o))),
                }
            }
            Opc::IntLessEqual => match (x, y) {
                (Some(Val::C(c)), Some(Val::S(Sym::Lin(b, o)))) => cond(Rel::Ge, c, (b, o)),
                (Some(Val::S(Sym::Lin(b, o))), Some(Val::C(c))) if c < 255 => {
                    cond(Rel::Lt, c + 1, (b, o))
                }
                _ => None,
            },
            Opc::IntLess => match (x, y) {
                (Some(Val::S(Sym::Lin(b, o))), Some(Val::C(c))) => cond(Rel::Lt, c, (b, o)),
                (Some(Val::C(c)), Some(Val::S(Sym::Lin(b, o)))) if c < 255 => {
                    cond(Rel::Ge, c + 1, (b, o))
                }
                _ => None,
            },
            _ => None,
        };
        let r = r.filter(|_| op.out.size() == 1);
        match op.out.space() {
            Space::Reg if !op.out.is_none() => {
                let o = op.out.off() as usize;
                reg[o] = r;
                written |= 1 << o;
            }
            Space::Unique if !op.out.is_none() => uniq[op.out.off() as usize] = r,
            _ => {}
        }
    }
    (reg, written, stored)
}

/// Whether `[lo, hi]` shifted by `d` modulo 256, as an interval (full when it straddles the wrap).
pub(crate) fn shift(iv: Iv, d: u8) -> Iv {
    let (lo, hi) = (iv.lo + d as u32, iv.hi + d as u32);
    match (lo > 255, hi > 255) {
        (true, _) => Iv {
            lo: lo - 256,
            hi: hi - 256,
        },
        (false, true) => Iv::full(1),
        _ => Iv { lo, hi },
    }
}

pub(crate) fn meet(a: Iv, b: Iv) -> Option<Iv> {
    let (lo, hi) = (a.lo.max(b.lo), a.hi.min(b.hi));
    (lo <= hi).then_some(Iv { lo, hi })
}

/// Whether store `a` may write `m`: one with an address set `aimed` only those, a pointer
/// store reaching `reach` there or where it wraps to, else where its address meets `m`.
pub(crate) fn store_hits(a: &Access, aimed: Option<&[u16]>, reach: Option<Iv>, m: u16) -> bool {
    match (aimed, reach) {
        (Some(s), _) => s.binary_search(&m).is_ok() && a.addr.meets(m as u32, m as u32 + 1),
        (None, Some(r)) => {
            let m = m as u32;
            (r.lo..=r.hi).contains(&m) || (r.lo..=r.hi).contains(&(m + 0x10000))
        }
        (None, None) => a.addr.meets(m as u32, m as u32 + 1),
    }
}

/// The variants of opcode `op` at `pc`.
pub(crate) fn variants_mut(
    vars: &mut FxHashMap<u16, Vec<Var>>,
    pc: u16,
    op: u8,
) -> impl Iterator<Item = &mut Var> {
    vars.get_mut(&pc)
        .into_iter()
        .flatten()
        .filter(move |v| v.op == op)
}

/// Narrows access `ai` of every variant of opcode `op` at `pc` to `iv` where they meet;
/// whether any of them stores.
pub(crate) fn narrow_access(
    vars: &mut FxHashMap<u16, Vec<Var>>,
    (pc, op, ai): (u16, u8, usize),
    iv: Iv,
) -> bool {
    let mut store = false;
    for v in variants_mut(vars, pc, op) {
        let a = &mut v.acc[ai];
        a.addr = meet(a.addr, iv).unwrap_or(a.addr);
        store |= a.store;
    }
    store
}

pub(crate) fn hull(a: Iv, b: Iv) -> Iv {
    Iv {
        lo: a.lo.min(b.lo),
        hi: a.hi.max(b.hi),
    }
}

/// The values of a register holding `x + d` when `p`'s flag is `want`; `None` if none.
fn restrict(p: &Pred, d: u8, want: bool) -> Option<Iv> {
    let rel = if want { p.rel } else { p.rel.not() };
    let k = p.k as i32;
    let pieces: &[(i32, i32)] = match rel {
        Rel::Eq => &[(k, k), (1, 0)],
        Rel::Ne => &[(0, k - 1), (k + 1, 255)],
        Rel::Ge => &[(k, 255), (1, 0)],
        Rel::Lt => &[(0, k - 1), (1, 0)],
    };
    let mut out: Option<Iv> = None;
    for &(a, b) in pieces.iter().filter(|&&(a, b)| a <= b) {
        let s = (a - p.off as i32).rem_euclid(256);
        let end = s + (b - a);
        let xs = [(s, end.min(255)), (0, end - 256)];
        for &(lo, hi) in xs.iter().filter(|&&(lo, hi)| lo <= hi) {
            let Some(m) = meet(
                Iv {
                    lo: lo as u32,
                    hi: hi as u32,
                },
                p.pre,
            ) else {
                continue;
            };
            let m = shift(m, d);
            out = Some(out.map_or(m, |o| hull(o, m)));
        }
    }
    out
}

/// Whether value `v` of a register holding `x + d` makes `p`'s flag `want`.
fn sat(p: &Pred, d: u8, want: bool, v: u32) -> bool {
    let x = (v + 256 - d as u32) & 0xff;
    let y = (x + p.off as u32) & 0xff;
    let k = p.k as u32;
    let rel = match p.rel {
        Rel::Eq => y == k,
        Rel::Ne => y != k,
        Rel::Ge => y >= k,
        Rel::Lt => y < k,
    };
    p.pre.lo <= x && x <= p.pre.hi && rel == want
}

/// Narrow data register `r` of `s` to the values `keep` allows: `None` if none is left. The
/// register keeps a set only where its interval and known bits do not give it.
fn narrow(s: &mut St, r: usize, keep: Bits) -> Option<()> {
    s.env[r] = meet(s.env[r], keep.hull()?)?;
    s.kb[r] = s.kb[r].meet(Kb::of(s.env[r]));
    s.set[r] = None;
    s.set[r] = keep.capped().filter(|&k| k != s.vals(r));
    Some(())
}

/// `st` on the edge where flag register `flag` equals `want`, or `None` if the edge cannot be
/// taken. A register's value set is cut by the predicate too, the pointer pair whose byte at
/// `p + Y` it holds to the `(p, y)` whose byte passes it and (in [`reach`]'s pass) the index
/// register of a table byte it holds to the indices whose constant byte passes it.
pub(crate) fn refine(code: &Code, st: &St, flag: usize, want: bool) -> Option<St> {
    if st.env[flag].value().is_some_and(|v| (v != 0) != want) {
        return None;
    }
    let mut s = st.clone();
    s.env[flag] = Iv::exact(want as u32);
    if flag == di_pcode::reg::C && code.reach_pass() {
        crate::word::carry(&mut s, want);
    }
    if flag == di_pcode::reg::Z && code.reach_pass() {
        crate::word::zero(&mut s, want);
    }
    let pred = FLAGS
        .iter()
        .position(|&f| f == flag)
        .and_then(|i| st.pred[i]);
    if let Some(p) = pred {
        let regs = || (0..DATA).filter_map(|r| p.shift[r].map(|d| (r, d)));
        let pre = regs().try_fold(p.pre, |x, (r, d)| {
            meet(x, shift(st.env[r], d.wrapping_neg()))
        })?;
        let p = Pred { pre, ..p };
        if let Some((m, d)) = p.mem {
            if let Some(i) = s.mem.iter().position(|e| e.0 == m) {
                let e = s.mem[i];
                let vals = s
                    .mvals(m)
                    .unwrap_or_else(|| (e.2.lo..=e.2.hi.min(0xff)).collect());
                let keep = vals.filter(|v| sat(&p, d, want, v));
                let iv = keep.hull()?;
                s.mem[i] = (m, iv.value().map(|x| Tab::K(x as u8)).or(e.1), iv);
                s.mset_put(m, Some(keep));
            }
        }
        for (r, d) in regs() {
            s.env[r] = restrict(&p, d, want).and_then(|iv| meet(iv, s.env[r]))?;
            s.kb[r] = s.kb[r].meet(Kb::of(s.env[r]));
            let keep = s.vals(r).filter(|v| sat(&p, d, want, v));
            narrow(&mut s, r, keep)?;
            if let Some(q) = st.via[r] {
                let i = s.pw.binary_search_by_key(&q, |e| e.0).ok();
                if let Some(ws) = i.map(|i| &mut s.pw[i].1) {
                    for (w, ys) in ws.iter_mut() {
                        *ys = ys.filter(|y| {
                            let a = w.wrapping_add(y as u16) as u32;
                            code.byte(a, st)
                                .and_then(Iv::value)
                                .is_none_or(|b| sat(&p, d, want, b))
                        });
                    }
                    ws.retain(|w| w.1.hull().is_some());
                    if ws.is_empty() {
                        return None;
                    }
                }
            }
            if let Some(Tab::T {
                pc,
                op,
                reg: ix,
                ix: Ix::Live,
            }) = st.tag[r].filter(|_| code.reach_pass())
            {
                let ix = ix as usize;
                if let Some(base) = code.base(pc, op, ix).filter(|_| ix < DATA && ix != r) {
                    let keep = s.vals(ix).filter(|x| {
                        code.at(pc, base, x).is_some_and(|a| {
                            code.byte(a, st)
                                .and_then(Iv::value)
                                .is_none_or(|b| sat(&p, d, want, b))
                        })
                    });
                    narrow(&mut s, ix, keep)?;
                }
            }
        }
    }
    if !s.pw.is_empty() {
        s.cut_y();
    }
    Some(s)
}

/// State the threads analysing one program share: a lock that clones its contents.
#[derive(Default, Debug)]
pub(crate) struct Shared<T>(std::sync::Mutex<T>);

impl<T: Clone> Clone for Shared<T> {
    fn clone(&self) -> Self {
        Shared(std::sync::Mutex::new(self.lock().clone()))
    }
}

impl<T> Shared<T> {
    pub(crate) fn lock(&self) -> std::sync::MutexGuard<'_, T> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }
    pub(crate) fn get_mut(&mut self) -> &mut T {
        self.0.get_mut().unwrap_or_else(|e| e.into_inner())
    }
}

/// The image and code cells.
#[derive(Clone)]
pub(crate) struct Code<'a> {
    pub(crate) img: &'a [u8; 0x10000],
    pub(crate) cells: &'a FixedBitSet,
    /// `PLP` and `RTI` pull the decimal flag clear (guarded where emitted): nothing sets it.
    pub(crate) pull_clear: bool,
    /// The bytes whose contents states track ([`crate::dispatch::vectors`]), ascending.
    pub(crate) vecs: Vec<u16>,
    /// The bytes the facts saw written.
    pub(crate) observed: FixedBitSet,
    /// The bytes whose entry value is not known: the variables the host's init leaves.
    pub(crate) free: FixedBitSet,
    /// Variables of `free` and every value each may hold at entry: the host's init's lift
    /// bounds them.
    pub(crate) known: &'a FxHashMap<u16, Vec<u8>>,
    /// Loaded bytes taken as constant (no store with an address set writes them).
    pub(crate) constant: FixedBitSet,
    /// Per indexed load, the bytes it reads in [`reach`]'s pass (a constant table's inside
    /// its extent; empty otherwise).
    pub(crate) clip: FxHashMap<u16, Vec<u16>>,
    /// Per byte, the hull of the values it may hold ([`reach`]; empty otherwise).
    pub(crate) bound: Vec<Option<Iv>>,
    /// Per zero-page byte, the hull of the values stores write ([`reach`]; empty otherwise).
    pub(crate) stored: Vec<Option<Iv>>,
    /// Per pointer pair, the least value it holds at every entry ([`crate::word`]; empty
    /// otherwise).
    pub(crate) floor: FxHashMap<u16, (u32, u32)>,
    /// Per pair of the host init's variables, the word it holds on each of its runs
    /// ([`reach`]; empty otherwise).
    pub(crate) inits: FxHashMap<u16, Vec<u16>>,
    /// The runs `[lo, hi)` of data bytes (no byte of an instruction) of the loaded program,
    /// ascending: a pointer whose bytes are read from one points into it ([`reach`]'s pass
    /// that takes table loads inside their extents; empty otherwise).
    pub(crate) runs: Vec<(u32, u32)>,
    /// Word columns: per two table bases `(lo, hi)` whose bytes only stores of the two halves
    /// of one pointer at one index write, the hull of the pointers stored ([`crate::word`]).
    pub(crate) words: FxHashMap<(u16, u16), (u32, u32)>,
    /// Per return site, the address intervals its callee may store into ([`mods`], the reach
    /// pass's).
    pub(crate) mods: FxHashMap<u16, Vec<(u32, u32)>>,
    /// The bytes a store with an address set or of a bounded address writes ([`reach`]'s
    /// pass; empty otherwise): a table of others holds its entry bytes.
    pub(crate) pinned: FixedBitSet,
    /// The address sets the stores they key write ([`Aimed`]).
    pub(crate) aimed: Aimed,
    /// Per store `(pc, opcode)` completing a `(zp),Y` pointer pair, the pair's low byte and
    /// the words it then holds ([`crate::dispatch::pointer_seeds`]).
    pub(crate) seeds: Seeds,
    /// The runs `[lo, hi)` of the loaded program outside page 1 and the volatile ranges:
    /// memory only stores change ([`St::src`]).
    pub(crate) ram: Vec<(u32, u32)>,
    /// The bytes of the volatile ranges: a device answers them, so none is constant.
    pub(crate) dev: FixedBitSet,
    /// What the volatile addresses answer ([`crate::dev`]).
    pub(crate) devices: &'a crate::dev::Devices,
    /// Carry classes: per instruction and register `pc << 2 | r` writing it, the least of its
    /// class (absent: itself). The instructions of one class write one carried value.
    pub(crate) classes: FxHashMap<u32, u32>,
    /// The classes joins found to meet, to unite ([`Code::settle`]).
    pub(crate) meets: Shared<Vec<(u32, u32)>>,
    /// The operands of the one run no input decides ([`crate::once`]).
    pub(crate) ran: &'a crate::once::Ran,
    /// What every entry starts with of the tracked bytes: the driver head ([`head`]).
    pub(crate) seed: Option<St>,
    /// Iterate the driver head: each entry is called again with what the returns to the host
    /// leave joined into its start ([`Work::drive`]).
    pub(crate) drive: bool,
    /// The variants, `(pc, op)` sorted, after which a path ends ([`unread`]).
    pub(crate) kill: Vec<(u16, u8)>,
    /// Instruction starts whose loads may read 0 in place of a byte ([`Given::zeroed`]): their
    /// values are their bytes' and 0, and none is the byte of a table.
    pub(crate) zeroed: FixedBitSet,
}

/// Per store `(pc, opcode, access index)` the addresses it writes: a store with a set
/// forgets only the tracked bytes the set holds.
pub type Aimed = FxHashMap<(u16, u8, usize), Vec<u16>>;

/// [`Code::seeds`].
pub(crate) type Seeds = FxHashMap<(u16, u8), (u8, Vec<u16>)>;

impl<'a> Code<'a> {
    /// The code of `img` with cells `cells`, nothing else known of it.
    pub(crate) fn new(
        img: &'a [u8; 0x10000],
        cells: &'a FixedBitSet,
        known: &'a FxHashMap<u16, Vec<u8>>,
        devices: &'a crate::dev::Devices,
        ran: &'a crate::once::Ran,
    ) -> Self {
        Code {
            img,
            cells,
            pull_clear: false,
            vecs: Vec::new(),
            observed: FixedBitSet::new(),
            free: FixedBitSet::new(),
            known,
            constant: FixedBitSet::new(),
            clip: FxHashMap::default(),
            bound: Vec::new(),
            stored: Vec::new(),
            floor: FxHashMap::default(),
            inits: FxHashMap::default(),
            runs: Vec::new(),
            words: FxHashMap::default(),
            mods: FxHashMap::default(),
            pinned: FixedBitSet::new(),
            aimed: FxHashMap::default(),
            seeds: FxHashMap::default(),
            ram: Vec::new(),
            dev: FixedBitSet::new(),
            devices,
            classes: FxHashMap::default(),
            meets: Default::default(),
            ran,
            seed: None,
            drive: false,
            kill: Vec::new(),
            zeroed: FixedBitSet::new(),
        }
    }
    /// Whether the loads at `pc` may read 0 in place of a byte ([`Code::zeroed`]).
    pub(crate) fn zeroed(&self, pc: u16) -> bool {
        self.zeroed.contains(pc as usize)
    }
    /// The values a load at `pc` reads besides its bytes': 0 where it is [`Code::zeroed`].
    fn zero_set(&self, pc: u16) -> Bits {
        let mut out = Bits::default();
        if self.zeroed(pc) {
            out.add(0);
        }
        out
    }
    /// The carry group of the instruction at `pc` writing register `r`: its class's least.
    pub(crate) fn grp(&self, pc: u16, r: usize) -> u32 {
        let g = (pc as u32) << 2 | r as u32;
        self.classes.get(&g).copied().unwrap_or(g)
    }
    /// Note that groups `g` and `h` meet in a join.
    fn unite(&self, g: u32, h: u32) {
        if g != h && g != NOGRP && h != NOGRP {
            self.meets.lock().push((g.min(h), g.max(h)));
        }
    }
    /// Unite the classes the joins found to meet; whether any changed.
    fn settle(&mut self) -> bool {
        let meets = std::mem::take(self.meets.get_mut());
        let mut changed = false;
        for (g, h) in meets {
            let of = |x: u32| self.classes.get(&x).copied().unwrap_or(x);
            let (a, b) = (of(g), of(h));
            if a == b {
                continue;
            }
            let (lo, hi) = (a.min(b), a.max(b));
            for v in self.classes.values_mut().filter(|v| **v == hi) {
                *v = lo;
            }
            self.classes.insert(hi, lo);
            changed = true;
        }
        changed
    }
    /// The instruction and register writes of each class with more than one, by its least.
    pub(crate) fn members(&self) -> FxHashMap<(u16, u8), Vec<(u16, u8)>> {
        let mut out: FxHashMap<(u16, u8), Vec<(u16, u8)>> = FxHashMap::default();
        let key = |g: u32| ((g >> 2) as u16, (g & 3) as u8);
        for (&g, &c) in &self.classes {
            out.entry(key(c))
                .or_insert_with(|| vec![key(c)])
                .push(key(g));
        }
        for v in out.values_mut() {
            v.sort_unstable();
        }
        out
    }
    /// The hull of the bytes a load from `a` reads when every one is constant: a table no
    /// lifted store with an address set writes (guarded like one read for a jump).
    pub(crate) fn konst(&self, a: Iv) -> Option<Iv> {
        let range = a.lo as usize..a.hi as usize + 1;
        let constant = a.hi - a.lo < 0x100
            && a.hi < 0x10000
            && range
                .clone()
                .all(|i| self.constant.contains(i) && !self.cells.contains(i));
        constant.then(|| {
            let bytes = self.img[range].iter().map(|&b| b as u32);
            Iv {
                lo: bytes.clone().min().unwrap(),
                hi: bytes.max().unwrap(),
            }
        })
    }
    /// The run of data bytes ([`Code::runs`]) holding byte `a`.
    pub(crate) fn run_of(&self, a: u32) -> Option<(u32, u32)> {
        let i = self.runs.partition_point(|r| r.1 <= a);
        self.runs.get(i).copied().filter(|r| r.0 <= a)
    }
    /// The byte the load of opcode `op` at `pc` in state `st` reads, as its operand plus its
    /// index register (absolute or unindexed), where every address it may name lies in one
    /// run of [`Code::ram`].
    fn src(&self, pc: u16, op: u8, st: &St) -> Option<(u16, u8)> {
        if self.zeroed(pc) {
            return None;
        }
        let Some(Tab::T { reg, .. }) = table(self, pc, op) else {
            return None;
        };
        if Template::of(op).len == 2 && reg != NOREG {
            return None;
        }
        let base = crate::dispatch::load_addr(self, pc, op, reg, 0)?;
        let i = match reg {
            NOREG => Iv::exact(0),
            r => st.env[r as usize],
        };
        let (lo, hi) = (base as u32 + i.lo, base as u32 + i.hi + 1);
        (self.ram.iter().any(|&(a, b)| a <= lo && hi <= b)).then_some((base, reg))
    }
    /// Whether no loaded byte is read as constant (no table, no bound): a register's value set
    /// is then of immediates and device answers alone, which a store keeps in the byte.
    fn blind(&self) -> bool {
        self.constant.is_empty() && self.bound.is_empty()
    }
    /// Whether this is [`reach`]'s pass (byte bounds, pointer pairs).
    fn reach_pass(&self) -> bool {
        !self.bound.is_empty()
    }
    /// The interval of byte `x` a load reads beyond the tracked bytes: its constant, else its
    /// bound (of the stored values alone for a zero-page byte every path since the entry
    /// stored).
    pub(crate) fn byte(&self, x: u32, st: &St) -> Option<Iv> {
        if self.dev.contains(x as usize) {
            return self.dev_set(x as u16, st).and_then(Bits::hull);
        }
        let k = self.constant.contains(x as usize) && !self.cells.contains(x as usize);
        if k {
            Some(Iv::exact(self.img[x as usize] as u32))
        } else if x < 0x100 && st.has(x) && !self.stored.is_empty() {
            self.stored[x as usize]
        } else {
            self.bound.get(x as usize).copied().flatten()
        }
    }
    /// The operand of the table load of opcode `op` at `pc` indexed by register `r`, and
    /// whether it indexes zero page.
    fn base(&self, pc: u16, op: u8, r: usize) -> Option<(u32, bool)> {
        let a = crate::dispatch::load_addr(self, pc, op, r as u8, 0)?;
        Some((a as u32, Template::of(op).len == 2))
    }
    /// The address the table load at `pc` from `base` reads with index `x`: None outside the
    /// bytes `clip` lets it read.
    fn at(&self, pc: u16, base: (u32, bool), x: u32) -> Option<u32> {
        let a = (base.0 + x) & if base.1 { 0xff } else { 0xffff };
        match self.clip.get(&pc) {
            Some(c) if c.binary_search(&(a as u16)).is_err() => None,
            _ => Some(a),
        }
    }
    /// The values the load of opcode `op` at `pc` reads in state `st` when it reads only
    /// constant bytes and described device registers from its operand plus its index
    /// register's values.
    fn load_set(&self, pc: u16, op: u8, st: &St) -> Option<Bits> {
        let mut out = self.zero_set(pc);
        for a in self.set_addrs(pc, op, st)? {
            match self.dev.contains(a as usize) {
                true => out = out.or(self.dev_set(a as u16, st)?),
                false => out.add(self.byte(a, st)?.value()?),
            }
        }
        out.hull().map(|_| out)
    }
    /// The values a read of volatile address `a` answers in state `st` ([`crate::dev`]):
    /// its registers' written values are the tracked bytes at their canonical addresses.
    pub(crate) fn dev_set(&self, a: u16, st: &St) -> Option<Bits> {
        let val = |c: u16| st.mem.iter().find(|e| e.0 == c).map(|e| e.2);
        self.devices.read(a, val)
    }
    /// The canonical registers a store into `[lo, hi]` may write: the one it names, or every
    /// one where it may reach a described register at another address.
    fn dev_mods(&self, lo: u32, hi: u32) -> Option<(u32, u32)> {
        let (at, wide) = self.dev_store(Iv { lo, hi });
        match wide {
            true => {
                let cs = self.devices.regs.keys().map(|&c| c as u32);
                Some((cs.clone().min()?, cs.max()?))
            }
            false => (at.lo != lo).then_some((at.lo, at.lo)),
        }
    }
    /// The canonical address a store at `a` writes for the tracked bytes: a described
    /// register's, else `a`; whether a store that may reach `a` may reach a described
    /// register at another address.
    fn dev_store(&self, a: Iv) -> (Iv, bool) {
        match a.value().and_then(|x| self.devices.canon(x as u16)) {
            Some(c) => (Iv::exact(c as u32), false),
            None => {
                let span = a.lo as usize..(a.hi as usize + 1).min(0x10000);
                let wide = !self.devices.canon.is_empty() && a.value().is_none();
                (a, wide && self.dev.count_ones(span) > 0)
            }
        }
    }
    /// The pointer pair, by its low byte, of the `(zp),Y` access of opcode `op` at `pc`.
    pub(crate) fn zpy(&self, pc: u16, op: u8) -> Option<u8> {
        let t = Template::of(op);
        if t.len != 2 || crate::dispatch::index_reg(t) != Some(di_pcode::reg::Y) {
            return None;
        }
        let mut env = TOP_ENV;
        let mut acc = Vec::new();
        let b = operand_bytes(self.img, self.cells, pc, t.len);
        crate::analysis::absint(t.ops(), b, &mut env, &mut acc);
        let p = acc.iter().filter(|a| !a.dummy).find_map(|a| a.ptr)?;
        let q = p.lo?.value()?;
        (p.hi.value() == Some((q + 1) & 0xff)).then_some(q as u8)
    }
    /// The addresses the `(zp),Y` access of opcode `op` at `pc` reaches in state `st`: each
    /// word its pair holds plus each value of `Y` with it, ascending.
    pub(crate) fn ptr_addrs(&self, pc: u16, op: u8, st: &St) -> Option<Vec<u16>> {
        if st.pw.is_empty() {
            return None;
        }
        let ws = st.cursor(self.zpy(pc, op)?)?;
        let mut out: Vec<u16> = (ws.iter())
            .flat_map(|&(w, ys)| ys.values().map(move |y| w.wrapping_add(y as u16)))
            .collect();
        out.sort_unstable();
        out.dedup();
        Some(out)
    }
    /// The values the `(zp),Y` load of opcode `op` at `pc` reads in state `st` when every
    /// byte it reaches ([`Code::ptr_addrs`]) is constant.
    fn ptr_set(&self, pc: u16, op: u8, st: &St) -> Option<Bits> {
        let mut out = self.zero_set(pc);
        for a in self.ptr_addrs(pc, op, st)? {
            out.add(self.byte(a as u32, st)?.value()?);
        }
        out.hull().map(|_| out)
    }
    /// The addresses the load of opcode `op` at `pc` reads in state `st` from its operand
    /// plus its index register's values.
    pub(crate) fn set_addrs(&self, pc: u16, op: u8, st: &St) -> Option<Vec<u32>> {
        let r = crate::dispatch::index_reg(Template::of(op));
        let base = self.base(pc, op, r.unwrap_or(NOREG as usize))?;
        let xs = r.map_or(Bits([1, 0, 0, 0]), |r| st.vals(r));
        Some(xs.values().filter_map(|x| self.at(pc, base, x)).collect())
    }
    /// What the load of opcode `op` at `pc` from `a` in state `st` yields beyond the tracked
    /// bytes: the hull of constant bytes ([`Code::konst`]), else of the bytes' bounds
    /// ([`Code::byte`]); where `clip` lists the bytes an indexed load at `pc` reads, the hull
    /// of those in `a`; from a constant base plus an index register, of the bytes its values
    /// address; with 0 at a [`Code::zeroed`] start.
    pub(crate) fn load(&self, pc: u16, op: u8, a: Iv, st: &St) -> Option<Iv> {
        let r = self.load_bytes(pc, op, a, st)?;
        Some(match self.zeroed(pc) {
            true => hull(r, Iv::exact(0)),
            false => r,
        })
    }
    /// [`Code::load`] of the bytes alone.
    fn load_bytes(&self, pc: u16, op: u8, a: Iv, st: &St) -> Option<Iv> {
        let byte = |x: u32| self.byte(x, st);
        let r = crate::dispatch::index_reg(Template::of(op));
        if let Some((r, base)) = r.and_then(|r| Some((r, self.base(pc, op, r)?))) {
            let xs = (st.vals(r).values())
                .filter_map(|x| self.at(pc, base, x))
                .filter(|&x| a.meets(x, x + 1));
            return xs.map(byte).reduce(|p, q| Some(hull(p?, q?))).flatten();
        }
        match self.clip.get(&pc) {
            // Ascending ([`clips`]): those in `a` from the first at or past its low end.
            Some(xs) => xs[xs.partition_point(|&x| (x as u32) < a.lo)..]
                .iter()
                .map(|&x| x as u32)
                .take_while(|&x| x <= a.hi)
                .map(byte)
                .reduce(|p, q| Some(hull(p?, q?)))
                .flatten(),
            None => self.konst(a).or_else(|| {
                let ok = !self.bound.is_empty() && a.hi - a.lo < 0x100 && a.hi < 0x10000;
                ok.then(|| (a.lo..=a.hi).map(byte).reduce(|p, q| Some(hull(p?, q?))))
                    .flatten()
                    .flatten()
            }),
        }
    }
}

/// Whether the decimal flag can only be set by a pull from the stack: no `SED` among the
/// variants and no entry that allows it set. `PLP` and `RTI` are then guarded to pull it clear.
pub fn pull_clear(vars: &FxHashMap<u16, Vec<Var>>, entries: &[Entry]) -> bool {
    let d = di_pcode::reg::D;
    !vars.values().flatten().any(|v| v.op == 0xf8)
        && entries.iter().all(|e| {
            e.regs
                .iter()
                .all(|(r, vals)| *r != d || vals.iter().all(|&x| x == 0))
        })
}

/// `st` after variant `v` at `pc`; its accesses are appended to `acc`.
pub(crate) fn step(code: &Code, pc: u16, v: &Var, st: &St, acc: &mut Vec<Access>) -> St {
    let t = Template::of(v.op);
    let ops = t.ops();
    let b = operand_bytes(code.img, code.cells, pc, t.len);
    let mut env = st.env;
    let held = |a: u32| st.mem.iter().find(|e| e.0 as u32 == a).map(|e| e.2);
    let bi: [Iv; 2] = std::array::from_fn(|i| match b[i] {
        Some(x) => Iv::exact(x as u32),
        None => held(pc.wrapping_add(i as u16 + 1) as u32).unwrap_or(Iv::full(1)),
    });
    let load = |a: Iv| {
        a.value()
            .filter(|&x| !code.dev.contains(x as usize))
            .and_then(held)
            .or_else(|| code.load(pc, v.op, a, st))
    };
    absint_ranges(ops, b, bi, &mut env, acc, &load);
    let cur = code.ptr_addrs(pc, v.op, st);
    for a in acc.iter_mut() {
        if let Some(iv) = a.ptr.and_then(|p| st.pointed(p)) {
            if let Some(m) = meet(a.addr, iv) {
                a.addr = m;
            }
        }
        if let Some((&lo, &hi)) = cur.as_ref().and_then(|c| c.first().zip(c.last())) {
            if a.ptr.is_some() && !a.dummy {
                let iv = Iv {
                    lo: lo as u32,
                    hi: hi as u32,
                };
                a.addr = meet(a.addr, iv).unwrap_or(a.addr);
            }
        }
    }
    // A store through a cell operand pair reaches the pair's values plus its index; none
    // while the pair holds none.
    let q = pc.wrapping_add(1);
    let through = code.reach_pass() && t.len == 3 && b.iter().any(Option::is_none);
    let through = through && acc.iter().any(|a| a.store) && crate::word::pair(code, q);
    let mut vacant = false;
    if through {
        let idx = crate::dispatch::index_reg(t).map_or(Iv::exact(0), |r| st.env[r]);
        match crate::word::reach(code, st, q, idx) {
            Some(iv) if iv.hi <= 0xffff => {
                for a in acc
                    .iter_mut()
                    .filter(|a| a.store && !a.dummy && a.ptr.is_none())
                {
                    a.addr = meet(a.addr, iv).unwrap_or(a.addr);
                }
            }
            Some(_) => {}
            None => vacant = true,
        }
    }
    if v.op == 0x40 {
        let pulled = match st.depth {
            Some(d) if d <= 0 => match st.above.get((-d) as usize).copied().flatten() {
                Some(Tab::K(x)) => Some(Kb::exact(x as u32)),
                _ => None,
            },
            _ => st.pv[0].map(|p| p.kb),
        };
        status(&mut env, pulled.unwrap_or(Kb::any(1)));
    }
    if code.pull_clear && matches!(v.op, 0x28 | 0x40) {
        env[di_pcode::reg::D] = Iv::exact(0);
    }
    let mut stored = st.stored;
    for a in acc.iter_mut() {
        a.defd = a
            .ptr
            .is_some_and(|p| (p.hi.lo..=p.hi.hi).all(|i| st.has(i)));
        a.above = a.store
            && a.addr
                .value()
                .is_some_and(|i| i < 0x100 && st.has((i + 1) & 0xff));
        if let (true, false, Some(i @ 0..0x100)) = (a.store, a.back, a.addr.value()) {
            stored[(i >> 7) as usize] |= 1u128 << (i & 127);
        }
    }
    let (sym, written) = symbolic(ops, b, st.env[di_pcode::reg::D].value().map(|d| d as u8));
    // The shifts at which the data registers hold `x`, given those its symbols' bases hold it at.
    let holds = |of: &dyn Fn(u8) -> Option<u8>| -> Option<[Option<u8>; DATA]> {
        let d: [Option<u8>; DATA] = std::array::from_fn(|r| match sym[r] {
            Some(Sym::Lin(b, o)) => of(b).map(|d| d.wrapping_add(o)),
            _ => None,
        });
        d.iter().any(Option::is_some).then_some(d)
    };
    // The tracked byte the instruction reads at an exact address, alone of its reads, and
    // what it holds after as that read plus a constant (`None`: not so).
    let mut reads = acc.iter().filter(|a| !a.store && !a.dummy);
    let tracked = match (reads.next(), reads.next()) {
        (Some(a), None) => a
            .addr
            .value()
            .filter(|&m| st.mem.iter().any(|e| e.0 as u32 == m)),
        _ => None,
    };
    let hits = |m: u32| {
        acc.iter()
            .any(|a| a.store && a.addr.lo <= m && m <= a.addr.hi)
    };
    let msym = tracked.map(|m| {
        let (sy, _, held) = symbolic_in(ops, b, (None, None, [None; DATA]), Some(m));
        let d = match held {
            None if !hits(m) => Some(0),
            Some(Some(Sym::Lin(MEM, k))) => Some(k),
            _ => None,
        };
        (m as u16, sy, d)
    });
    let mut pred = [None; 3];
    for (i, &f) in FLAGS.iter().enumerate() {
        pred[i] = if written >> f & 1 == 0 {
            st.pred[i].and_then(|p| {
                let mem = p.mem.filter(|&(m, _)| !hits(m as u32));
                let shift = holds(&|b| p.shift.get(b as usize).copied().flatten());
                if shift.is_none() && mem.is_none() {
                    return None;
                }
                Some(Pred {
                    shift: shift.unwrap_or([None; DATA]),
                    mem,
                    ..p
                })
            })
        } else {
            let by_reg = match sym[f] {
                Some(Sym::Cond(base, off, rel, k)) => {
                    holds(&|b| (b == base).then_some(0)).map(|shift| Pred {
                        shift,
                        mem: None,
                        off,
                        rel,
                        k,
                        pre: if (base as usize) < DATA {
                            st.env[base as usize]
                        } else {
                            Iv::full(1)
                        },
                    })
                }
                _ => None,
            };
            by_reg.or_else(|| match msym? {
                (m, sy, Some(d)) => match sy[f] {
                    Some(Sym::Cond(MEM, off, rel, k)) => Some(Pred {
                        shift: [None; DATA],
                        mem: Some((m, d)),
                        off,
                        rel,
                        k,
                        pre: st
                            .mem
                            .iter()
                            .find(|e| e.0 == m)
                            .map_or(Iv::full(1), |e| e.2),
                    }),
                    _ => None,
                },
                _ => None,
            })
        };
    }
    let rel = std::array::from_fn(|r| match sym[r] {
        Some(Sym::Lin(b, o)) if (b as usize) < DATA => {
            st.rel[b as usize].map(|(b0, o0)| (b0, o0.wrapping_add(o)))
        }
        _ => None,
    });
    let kb = known::eval(ops, b, &st.env, &st.kb);
    let mut s = St {
        env,
        pred,
        rel,
        stored,
        from: st.from,
        kb: std::array::from_fn(|r| kb[r].unwrap_or(st.kb[r]).meet(Kb::of(env[r]))),
        tag: st.tag,
        src: st.src,
        arm: st.arm,
        set: st.set,
        push: st.push,
        pv: st.pv,
        above: st.above,
        depth: st.depth,
        xsp: if v.op == 0xba {
            Some(st.push)
        } else {
            st.xsp.filter(|_| written >> 1 & 1 == 0)
        },
        mem: st.mem.clone(),
        mset: st.mset.clone(),
        wide: st.wide.clone(),
        half: st.half,
        mhalf: st.mhalf.clone(),
        pw: st.pw.clone(),
        via: st.via,
    };
    // Pushes and pulls past the entry: a pull at depth `d <= 0` reads the byte `-d` above it,
    // a push at `d < 0` writes the byte `-d - 1`.
    let mut pulled = None;
    match (v.op, st.depth) {
        (0x48 | 0x08, Some(d)) if d < 0 => {
            let top = if v.op == 0x48 { st.val(0) } else { None };
            s.above[(-d - 1) as usize] = top.or(Some(Tab::Any));
        }
        (0x68 | 0x28, Some(d)) if d <= 0 => pulled = st.above.get((-d) as usize).copied().flatten(),
        _ => {}
    }
    if let (0x68, Some(Tab::K(x))) = (v.op, pulled) {
        s.env[0] = Iv::exact(x as u32);
        s.kb[0] = Kb::of(s.env[0]);
    }
    s.depth = match stack_delta(v.op) {
        Some(x) if matches!(v.flow, Flow::Next(_)) => st.depth.and_then(|d| {
            let n = d - x as i8;
            (-2..=i8::MAX - 1).contains(&n).then_some(n)
        }),
        _ if matches!(v.flow, Flow::Next(_)) => None,
        _ => st.depth,
    };
    match (v.op, &v.flow) {
        (0x48 | 0x08, _) if st.depth.is_some_and(|d| d < 0) => {}
        (0x68 | 0x28, _) if pulled.is_some() => {}
        (0x48 | 0x08, _) => {
            let top = if v.op == 0x48 { st.val(0) } else { None };
            s.push = [top.or(Some(Tab::Any)), st.push[0], st.push[1]];
            s.pv = [Some(Pv::pushed(st, v.op)), st.pv[0], st.pv[1]];
        }
        (0x68 | 0x28, _) => {
            s.push = [st.push[1], st.push[2], None];
            s.pv = [st.pv[1], st.pv[2], None];
            if let Some(p) = st.pv[0] {
                pull(&mut s, v.op, p);
            }
        }
        (op, Flow::Next(_))
            if stack_delta(op).is_none() || acc.iter().any(|a| a.store && a.addr.page1()) =>
        {
            (s.push, s.pv, s.above, s.xsp) = ([None; 3], [None; 3], [None; 2], None)
        }
        _ => {}
    }
    let mut unseat: Vec<u8> = Vec::new();
    for (ai, a) in acc.iter().enumerate().filter(|(_, a)| a.store && !vacant) {
        // A pointer store whose sum may wrap reaches the low addresses it wraps to; one with
        // an address set, only those.
        let reach = a.ptr.and_then(|p| st.reach(p));
        let aimed = code.aimed.get(&(pc, v.op, ai));
        let hit = |m: u16| store_hits(a, aimed.map(Vec::as_slice), reach, m);
        let tracked = |m: u16| match aimed {
            Some(s) => s.binary_search(&m).is_ok() && a.addr.meets(m as u32, m as u32 + 1),
            None => a.addr.meets(m as u32, m as u32 + 1),
        };
        let ptr_hit = |q: u8| hit(q as u16) || hit(q.wrapping_add(1) as u16);
        unseat.extend(s.pw.iter().map(|e| e.0).filter(|&q| ptr_hit(q)));
        let (at, wide) = code.dev_store(a.addr);
        if wide {
            s.mem.retain(|e| !code.devices.regs.contains_key(&e.0));
            s.mset_keep(|m| !code.devices.regs.contains_key(&m));
        }
        if at != a.addr {
            s.mem.retain(|e| e.0 as u32 != at.lo);
            s.mset_keep(|m| m as u32 != at.lo);
            if code.vecs.binary_search(&(at.lo as u16)).is_ok() {
                let iv = a.val;
                let t = iv.value().map(|x| Tab::K(x as u8));
                if t.is_some() || iv != Iv::full(1) {
                    s.mem.push((at.lo as u16, t, iv));
                    s.mem.sort_unstable_by_key(|e| e.0);
                }
            }
            continue;
        }
        if !code.vecs.iter().any(|&m| tracked(m)) {
            continue;
        }
        let old = st
            .mem
            .iter()
            .find(|e| Some(e.0 as u32) == a.addr.value())
            .copied();
        s.mem.retain(|e| !hit(e.0));
        s.mset_keep(|m| !hit(m));
        let Some(m) = a.addr.value() else { continue };
        let (_, _, held) = symbolic_in(ops, b, (None, None, [None; DATA]), Some(m));
        let (t, iv, vals) = match held {
            Some(Some(Sym::Lin(r, 0))) if (r as usize) < DATA => {
                let vals = st.held(r as usize).filter(|_| code.blind());
                (st.val(r as usize), st.env[r as usize], vals)
            }
            Some(Some(Sym::K(k))) => (Some(Tab::K(k)), Iv::exact(k as u32), None),
            Some(Some(Sym::Lin(MEM, k))) => {
                let vals = old.and_then(|e| st.mvals(e.0)).map(|b| b.shifted(k));
                let iv = vals.and_then(Bits::hull);
                (
                    None,
                    iv.or(old.map(|e| shift(e.2, k))).unwrap_or(Iv::full(1)),
                    vals,
                )
            }
            _ => (a.val.value().map(|x| Tab::K(x as u8)), a.val, None),
        };
        if t.is_some() || iv != Iv::full(1) {
            s.mem.push((m as u16, t, iv));
            s.mem.sort_unstable_by_key(|e| e.0);
            s.mset_put(m as u16, vals);
        }
    }
    if code.reach_pass() {
        crate::word::step(
            code, pc, v.op, ops, b, st, &mut s, acc, &sym, written, vacant,
        );
    }
    // A load of a tracked byte stored since the entry, its one read, reads what was stored: a
    // return address pulled into a pointer and loaded back is the address, not the image's.
    let mut reads = acc.iter().filter(|a| !a.store && !a.dummy);
    let one = match (reads.next(), reads.next()) {
        (Some(a), None) => a.addr.value(),
        _ => None,
    }
    .and_then(|m| st.mem.iter().find(|e| e.0 as u32 == m));
    let stored = one.map(|e| e.1.or_else(|| e.2.value().map(|x| Tab::K(x as u8))));
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        s.tag[r] = match sym[r] {
            Some(Sym::Lin(b0, 0)) if (b0 as usize) < DATA => st.tag[b0 as usize],
            Some(Sym::Lin(b0, 0)) if b0 >= DATA as u8 && b0 != MEM => match (v.op, stored) {
                (0x68, _) => pulled.or(st.push[0]),
                (_, Some(t)) => t,
                (op, None) => table(code, pc, op),
            },
            _ => None,
        };
    }
    let moved = |r: usize| matches!(sym[r], Some(Sym::Lin(b0, _)) if (b0 as usize) < DATA);
    let other = (0..DATA).filter(|&r| written >> r & 1 == 1 && !moved(r));
    let evals = match other.fold(0, |m, r| m | 1 << r) {
        0 => [None; DATA],
        m => eval_sets(ops, b, st, m),
    };
    // `LDA`/`LDY abs,X` of the frame above the SP `TSX` took reads the byte pushed there.
    if let (0xbd | 0xbc, Some(p)) = (v.op, st.xsp) {
        if let (Some(l), Some(1)) = (b[0], b[1]) {
            let r = if v.op == 0xbd { 0 } else { 2 };
            if let Some(&Some(t)) = (l as usize).checked_sub(1).and_then(|i| p.get(i)) {
                s.tag[r] = Some(t).filter(|t| !matches!(t, Tab::K(_) | Tab::Any));
                if let Tab::K(x) = t {
                    s.env[r] = Iv::exact(x as u32);
                    s.kb[r] = Kb::of(s.env[r]);
                }
            }
        }
    }
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        s.set[r] = match sym[r] {
            Some(Sym::Lin(b0, k)) if (b0 as usize) < DATA => {
                st.set[b0 as usize].map(|x| x.shifted(k))
            }
            Some(Sym::Lin(b0, 0)) if b0 >= DATA as u8 && b0 != MEM && v.op != 0x68 => code
                .load_set(pc, v.op, st)
                .or_else(|| one.and_then(|e| st.mvals(e.0)))
                .or_else(|| code.ptr_set(pc, v.op, st)),
            _ => evals[r],
        };
        s.via[r] = match sym[r] {
            Some(Sym::Lin(b0, 0)) if (b0 as usize) < DATA => st.via[b0 as usize],
            Some(Sym::Lin(b0, 0)) if b0 >= DATA as u8 && b0 != MEM && v.op != 0x68 => {
                (!st.pw.is_empty())
                    .then(|| code.zpy(pc, v.op))
                    .flatten()
                    .filter(|&q| st.cursor(q).is_some())
            }
            _ => None,
        };
        if v.op == 0x68 && r == 0 && st.depth.is_none_or(|d| d > 0) {
            s.set[0] = st.pv[0].and_then(|p| p.set);
        }
        if let Some(x) = s.set[r] {
            if narrow(&mut s, r, x).is_none() {
                s.set[r] = None;
            }
        }
    }
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        s.src[r] = match sym[r] {
            Some(Sym::Lin(b0, 0)) if (b0 as usize) < DATA => st.src[b0 as usize],
            Some(Sym::Lin(b0, 0)) if b0 != MEM && v.op != 0x68 => code.src(pc, v.op, st),
            _ => None,
        };
    }
    for e in s.src.iter_mut() {
        if e.is_some_and(|(_, x)| x != NOREG && written >> x & 1 == 1) {
            *e = None;
        }
    }
    for a in acc.iter().filter(|a| a.store) {
        s.stored_at(&st.env, t, b, a);
    }
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        s.detach(code.grp(pc, r), r, st.src[r]);
    }
    seat(code, pc, v.op, &sym, written, &unseat, &mut s);
    s
}

/// The pull of opcode `op` (`PLA`, `PLP`) of the byte `p` its push stored: `A` takes its
/// interval and known bits, the flags its bits.
fn pull(s: &mut St, op: u8, p: Pv) {
    if op == 0x68 {
        if let Some(iv) = meet(s.env[0], p.iv) {
            s.env[0] = iv;
            s.kb[0] = s.kb[0].meet(p.kb).meet(Kb::of(iv));
        }
        return;
    }
    for (r, bit) in di_pcode::reg::STATUS_BITS {
        if p.kb.u >> bit & 1 == 0 {
            s.env[r] = Iv::exact(p.kb.v >> bit & 1);
        }
    }
}

/// The flags of `env` as a pulled status byte of known bits `kb` sets them: a known bit's flag
/// is exact, an unknown one's may be either.
fn status(env: &mut Env, kb: Kb) {
    for (r, bit) in di_pcode::reg::STATUS_BITS {
        env[r] = match kb.u >> bit & 1 {
            0 => Iv::exact(kb.v >> bit & 1),
            _ => Iv::full(1),
        };
    }
}

/// The pointer pairs' words and `Y` values ([`St::pw`]) after the instruction of opcode `op`
/// at `pc` (symbols `sym`, registers `written`) stored into the pairs `unseat`: `Y` moves
/// by a constant with each word, else takes its values; a pair a store may reach is dropped,
/// and one the store completes from [`Code::seeds`] holds its words.
fn seat(
    code: &Code,
    pc: u16,
    op: u8,
    sym: &[Option<Sym>; 16],
    written: u32,
    unseat: &[u8],
    s: &mut St,
) {
    let y = di_pcode::reg::Y;
    if written >> y & 1 == 1 {
        let k = match sym[y] {
            Some(Sym::Lin(b0, k)) if b0 as usize == y => Some(k),
            _ => None,
        };
        let ys = s.vals(y);
        for w in s.pw.iter_mut().flat_map(|e| e.1.iter_mut()) {
            w.1 = k.map_or(ys, |k| w.1.shifted(k));
        }
        s.via = [None; DATA];
    }
    let seed = code.seeds.get(&(pc, op));
    if !unseat.is_empty() || seed.is_some() {
        let gone = |q: u8| unseat.contains(&q) || seed.is_some_and(|e| e.0 == q);
        s.pw.retain(|e| !gone(e.0));
        for v in s.via.iter_mut() {
            if v.is_some_and(gone) {
                *v = None;
            }
        }
        if let Some((q, words)) = seed {
            let ys = s.vals(y);
            s.pw.push((*q, words.iter().map(|&w| (w, ys)).collect()));
            s.pw.sort_unstable_by_key(|e| e.0);
        }
    }
    if !s.pw.is_empty() {
        s.cut_y();
    }
}

/// Run `ops` (operand bytes `b`) on the registers `regs`, when they are value ops on known
/// operands alone.
fn concrete(ops: &[Op], b: [Option<u8>; 2], regs: &mut [u32; 16]) -> Option<()> {
    let mut uniq = [0u32; UNIQUE_SIZE];
    for op in ops {
        let get = |v: Vn, regs: &[u32; 16], uniq: &[u32; UNIQUE_SIZE]| -> Option<u32> {
            Some(match v.space() {
                Space::Const if v.slot() == Slot::Fixed => v.off(),
                Space::Const => crate::analysis::slot_iv(v.slot(), b, v.size()).value()?,
                Space::Reg => regs[v.off() as usize],
                Space::Unique => uniq[v.off() as usize],
                Space::Ram => return None,
            })
        };
        if matches!(
            op.opc,
            Opc::Load
                | Opc::Store
                | Opc::Branch
                | Opc::CBranch
                | Opc::BranchInd
                | Opc::Call
                | Opc::Return
                | Opc::CallOther
        ) {
            return None;
        }
        let x = get(op.ins[0], regs, &uniq)?;
        let y = match op.ins[1].is_none() {
            true => 0,
            false => get(op.ins[1], regs, &uniq)?,
        };
        let r = fold(op.opc, x, y, op.out.size(), op.ins[0].size());
        match op.out.space() {
            Space::Reg if !op.out.is_none() => regs[op.out.off() as usize] = r,
            Space::Unique if !op.out.is_none() => uniq[op.out.off() as usize] = r,
            _ => {}
        }
    }
    Some(())
}

/// The most input combinations [`eval_sets`] runs an instruction on.
const EVALS: usize = 2 * CAP;

/// The value sets of the data registers `ops` write (mask `written`) in state `st`, from
/// running them on every combination of the values of the data registers and flags they read
/// (each data register's value set, a flag's interval; at most [`EVALS`]) where one data
/// register they read holds a set, they load no memory and each result is exact.
fn eval_sets(ops: &[Op], b: [Option<u8>; 2], st: &St, written: u32) -> [Option<Bits>; DATA] {
    let mut out = [None; DATA];
    if written & ((1 << DATA) - 1) == 0 || ops.iter().any(|o| o.opc == Opc::Load) {
        return out;
    }
    let mut read = 0u32;
    let mut wr = 0u32;
    for o in ops {
        for v in o.inputs().iter().filter(|v| v.space() == Space::Reg) {
            read |= (1 << v.off()) & !wr;
        }
        if o.out.space() == Space::Reg && !o.out.is_none() {
            wr |= 1 << o.out.off();
        }
    }
    if !(0..DATA).any(|r| read >> r & 1 == 1 && st.set[r].is_some()) {
        return out;
    }
    let mut ins: Vec<(usize, Vec<u32>)> = Vec::new();
    for r in (0..16).filter(|&r| read >> r & 1 == 1 && st.env[r].value().is_none()) {
        let vs: Vec<u32> = match r < DATA {
            true => st.set[r].map(|x| x.values().collect()),
            false => (st.env[r].hi <= 1).then(|| (st.env[r].lo..=st.env[r].hi).collect()),
        }
        .unwrap_or_default();
        if vs.is_empty() {
            return out;
        }
        ins.push((r, vs));
    }
    let n = ins.iter().try_fold(1usize, |n, e| {
        let m = n * e.1.len();
        (m <= EVALS).then_some(m)
    });
    let Some(n) = n else { return out };
    let mut regs: [u32; 16] = std::array::from_fn(|r| st.env[r].value().unwrap_or(0));
    let mut got = [Some(Bits::default()); DATA];
    for k in 0..n {
        let mut q = k;
        for (r, vs) in &ins {
            regs[*r] = vs[q % vs.len()];
            q /= vs.len();
        }
        let mut env = regs;
        if concrete(ops, b, &mut env).is_none() {
            return out;
        }
        for (r, g) in got.iter_mut().enumerate() {
            if let Some(x) = g.as_mut() {
                x.add(env[r]);
            }
        }
    }
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        out[r] = got[r];
    }
    out
}

/// The address the one store of template `t` (operand bytes `b`) writes with its index
/// registers zero, when that fixes it.
fn store_base(t: &Template, b: [Option<u8>; 2]) -> Option<u16> {
    let acc = crate::dispatch::indexed(t, b, None);
    let [a] = acc
        .iter()
        .filter(|a| a.store && !a.dummy)
        .collect::<Vec<_>>()[..]
    else {
        return None;
    };
    a.addr.value().map(|x| x as u16)
}

/// The tag of the byte the instruction `op` at `pc` loads when its address is its operand
/// plus at most one index register (no memory pointer, no cell operand).
pub(crate) fn table(code: &Code, pc: u16, op: u8) -> Option<Tab> {
    if code.zeroed(pc) {
        return None;
    }
    let reg = crate::dispatch::index_reg(Template::of(op)).map_or(NOREG, |r| r as u8);
    crate::dispatch::load_addr(code, pc, op, reg, 0)?;
    Some(Tab::T {
        pc,
        op,
        reg,
        ix: Ix::Live,
    })
}

/// Program constants and their neighbours: the bounds a widened register stops at.
struct Thresholds {
    up: [u8; 256],
    down: [u8; 256],
}

impl Thresholds {
    /// The sign boundary, the extremes and the compared-with immediates of the program and
    /// their neighbours.
    fn new(vars: &FxHashMap<u16, Vec<Var>>, code: &Code) -> Self {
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
fn join(code: &Code, a: &St, b: &St, widen: Option<&Thresholds>) -> St {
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
    let (half, mhalf) = crate::word::join_halves(a, b);
    let wide = crate::word::join(code, a, b, widen.is_some());
    St {
        wide,
        half,
        mhalf,
        env,
        pred,
        rel,
        stored,
        from: a.from | b.from,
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
                let (_, y, j) = *b.mem.iter().find(|e| e.0 == m)?;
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

/// What a call target's body does: its `RTS`s (reached without passing through nested calls,
/// which are summarized by their return sites, nor through starts outside `live`), whether
/// the stack height at every one is the entry's and the nested calls' targets. A `BRK` calls
/// its handlers, whose `RTI` at their entry height returns past its signature byte; `rti`
/// analyses such a handler, its `RTI`s its returns.
struct Frame {
    rts: Vec<u16>,
    balanced: bool,
    callees: Vec<u16>,
}

fn frame(
    vars: &FxHashMap<u16, Vec<Var>>,
    t: u16,
    disp: &FxHashSet<u16>,
    rti: bool,
    live: &FixedBitSet,
) -> Frame {
    let mut f = Frame {
        rts: Vec::new(),
        balanced: true,
        callees: Vec::new(),
    };
    let mut height: FxHashMap<u16, i32> = FxHashMap::default();
    let mut work = vec![(t, 0i32)];
    while let Some((pc, h)) = work.pop() {
        if !live.contains(pc as usize) {
            continue;
        }
        if let Some(&old) = height.get(&pc) {
            f.balanced &= old == h;
            continue;
        }
        height.insert(pc, h);
        for v in &vars[&pc] {
            match &v.flow {
                Flow::Next(n) => match stack_delta(v.op) {
                    Some(d) => work.push((*n, h + d)),
                    None => f.balanced = false,
                },
                Flow::Rti(_) if rti && h == 0 => f.rts.push(pc),
                Flow::Rts(ts) if disp.contains(&pc) && h != 0 => {
                    work.extend(ts.iter().map(|&n| (n, h + 2)))
                }
                Flow::Rti(ts) if disp.contains(&pc) => work.extend(ts.iter().map(|&n| (n, h + 3))),
                Flow::Rts(_) if rti => f.balanced = false,
                Flow::Rts(_) => {
                    f.rts.push(pc);
                    f.balanced &= h == 0;
                }
                Flow::Jsr { t, ret } => {
                    f.callees.extend(t.all());
                    work.push((*ret, h));
                }
                Flow::Brk(ts)
                    if !rti && !ts.is_empty() && vars.contains_key(&pc.wrapping_add(2)) =>
                {
                    for &t in ts {
                        let g = frame(vars, t, disp, true, live);
                        f.balanced &= g.balanced && !g.rts.is_empty();
                        f.callees.extend(g.callees);
                    }
                    work.push((pc.wrapping_add(2), h));
                }
                Flow::Rti(_) | Flow::Brk(_) => f.balanced = false,
                fl => work.extend(flow_succs(fl).into_iter().map(|n| (n, h))),
            }
        }
    }
    f
}

/// Where `RTS`s and `RTI`s may return besides their facts' targets.
#[derive(Default)]
struct Returns {
    /// Every return site each one may reach, for loop detection.
    edges: FxHashMap<u16, Vec<u16>>,
    /// Those that may pop more than their callee pushed: they reach every return site.
    wild: FxHashSet<u16>,
    /// The return sites of the calls whose callee reaches an `RTS` with its entry's stack
    /// height: an `RTS` in the context of one returns to that site only.
    covers: FxHashMap<u16, FxHashSet<u16>>,
    all: Vec<u16>,
}

fn returns(
    vars: &FxHashMap<u16, Vec<Var>>,
    matched: bool,
    disp: &FxHashSet<u16>,
    live: &FixedBitSet,
) -> Returns {
    let mut calls: Vec<(u16, u16)> = Vec::new();
    for v in vars.values().flatten() {
        if let Flow::Jsr { t, ret } = &v.flow {
            calls.extend(t.all().iter().map(|&t| (t, *ret)));
        }
    }
    let mut r = Returns {
        all: calls.iter().map(|c| c.1).collect(),
        ..Returns::default()
    };
    r.all.sort_unstable();
    r.all.dedup();
    let frames: FxHashMap<u16, Frame> = calls
        .iter()
        .map(|&(t, _)| (t, frame(vars, t, disp, false, live)))
        .collect();
    let mut ok: FxHashMap<u16, bool> = frames.iter().map(|(&t, f)| (t, f.balanced)).collect();
    while let Some(t) = frames
        .iter()
        .find(|&(t, f)| ok[t] && f.callees.iter().any(|c| !ok[c]))
        .map(|(&t, _)| t)
    {
        ok.insert(t, false);
    }
    for &(t, ret) in &calls {
        for &p in &frames[&t].rts {
            if ok[&t] && matched {
                r.covers.entry(p).or_default().insert(ret);
                r.edges.entry(p).or_default().push(ret);
            } else {
                r.wild.insert(p);
            }
        }
    }
    for (&pc, vs) in vars.iter().filter(|e| !disp.contains(e.0)) {
        if vs
            .iter()
            .any(|v| matches!(v.flow, Flow::Rti(_)) || !matched && matches!(v.flow, Flow::Rts(_)))
        {
            r.wild.insert(pc);
        }
    }
    for &p in &r.wild {
        r.edges.insert(p, r.all.clone());
    }
    r
}

/// Targets of depth-first back edges from `roots` over `succ`.
fn loop_heads(roots: &[u16], succ: &dyn Fn(u16) -> Vec<u16>) -> FxHashSet<u16> {
    let (mut heads, mut state) = (FxHashSet::default(), FxHashMap::<u16, bool>::default());
    for &r in roots {
        if state.contains_key(&r) {
            continue;
        }
        state.insert(r, true);
        let mut stack = vec![(r, succ(r), 0usize)];
        while let Some((pc, out, i)) = stack.last_mut() {
            if let Some(&n) = out.get(*i) {
                *i += 1;
                match state.get(&n) {
                    Some(true) => {
                        heads.insert(n);
                    }
                    Some(false) => {}
                    None => {
                        state.insert(n, true);
                        stack.push((n, succ(n), 0));
                    }
                }
            } else {
                state.insert(*pc, false);
                stack.pop();
            }
        }
    }
    heads
}

/// A node of the analysis: an instruction start in the context of the `JSR` return site its
/// function was called from (`NONE`: not in a called function; `ANY`: reached by a return
/// that goes somewhere other than its call's return site, so in no known call).
pub(crate) type Key = (u16, u32);
const NONE: u32 = u32::MAX;
const ANY: u32 = u32::MAX - 1;

/// `st` with nothing known of how its registers relate to a function's entry.
fn unlinked(st: &St) -> St {
    St {
        arm: None,
        pred: [None; 3],
        rel: [None; DATA],
        push: [None; 3],
        pv: [None; 3],
        above: [None; 2],
        depth: None,
        xsp: None,
        ..st.clone()
    }
}

struct Work<'a> {
    code: &'a Code<'a>,
    state: FxHashMap<Key, St>,
    queue: VecDeque<Key>,
    queued: FxHashSet<Key>,
    heads: &'a FxHashSet<u16>,
    thr: &'a Thresholds,
    /// Per return site: the states its function's `RTS`s return with and the states of the
    /// `JSR`s that call it, by context.
    ret: FxHashMap<u16, Site>,
    /// Per return site, the addresses its callee may store into, where they are bounded
    /// ([`mods`]).
    mods: FxHashMap<u16, Vec<(u32, u32)>>,
    /// The driver head ([`Code::drive`]): the tracked bytes at every call of an entry.
    drv: Option<St>,
    /// The tracked bytes every return that may go to the host leaves, joined.
    rets: Option<St>,
    /// The entries and their declared registers.
    envs: Vec<(u16, Env)>,
}

#[derive(Default)]
struct Site {
    /// Joined states of the `RTS`s returning to the caller, and of those that may return
    /// anywhere.
    out: Option<St>,
    wild: Option<St>,
    calls: FxHashMap<u32, St>,
    /// Joined states of the `RTS`s returning through the return address advanced past the
    /// call (inline arguments), by the address they return to.
    past: FxHashMap<u16, St>,
}

/// The caller's state after a call that left `ret`, given the state `call` it made the call in:
/// a register the callee left at its entry value plus an offset is the caller's plus that. A
/// flag's predicate on a register holds of the value the callee returns it with.
fn apply(ret: &St, call: &St, linked: bool, kept: Option<&[(u32, u32)]>) -> St {
    let mut s = ret.clone();
    // What a byte indexes the callee may have stored into.
    let stale = |t: &mut Tab| {
        if let Tab::T { ix, .. } = t {
            *ix = ix.unbyte();
        }
    };
    s.arm = call.arm.filter(|_| linked);
    if let Some(a) = s.arm.as_mut() {
        stale(&mut a.lo);
        stale(&mut a.hi);
    }
    if linked {
        s.stored = [
            call.stored[0] | ret.stored[0],
            call.stored[1] | ret.stored[1],
        ];
        (s.push, s.pv, s.above, s.depth) = (call.push, call.pv, call.above, call.depth);
        s.push
            .iter_mut()
            .chain(&mut s.above)
            .flatten()
            .for_each(stale);
        // The tracked bytes the callee stores into none of keep what they held at the call.
        if let Some(m) = kept {
            let free = |x: u16| !m.iter().any(|&(lo, hi)| (lo..=hi).contains(&(x as u32)));
            let pair = |q: u16| free(q) && free(q.wrapping_add(1));
            s.mem.retain(|e| !free(e.0));
            s.mem
                .extend(call.mem.iter().filter(|e| free(e.0)).map(|&(a, mut t, i)| {
                    t.iter_mut().for_each(stale);
                    (a, t, i)
                }));
            s.mem.sort_unstable_by_key(|e| e.0);
            s.mset_keep(|m| !free(m));
            s.mset.extend(call.mset.iter().filter(|e| free(e.0)));
            s.mset.sort_unstable_by_key(|e| e.0);
            s.mhalf.retain(|e| !free(e.0));
            s.mhalf.extend(call.mhalf.iter().filter(|e| free(e.0)));
            s.mhalf.sort_unstable_by_key(|e| e.0);
            s.wide.retain(|e| !pair(e.0));
            s.wide.extend(call.wide.iter().filter(|e| pair(e.0)));
            s.wide.sort_unstable_by_key(|e| e.0);
        }
    } else {
        (s.push, s.pv, s.above, s.depth) = ([None; 3], [None; 3], [None; 2], None);
    }
    for r in 0..DATA {
        s.rel[r] = None;
        if let Some((b, off)) = ret.rel[r] {
            s.env[r] = shift(call.env[b as usize], off);
            s.kb[r] = s.kb[r].meet(Kb::of(s.env[r]));
            s.set[r] = call.set[b as usize].map(|x| x.shifted(off));
            s.rel[r] = call.rel[b as usize].map(|(b0, o0)| (b0, o0.wrapping_add(off)));
        }
    }
    s
}

impl Work<'_> {
    /// Join into [`Work::rets`] the tracked bytes of the return at `st` in context `cx` when
    /// it may go to the host: all but a callee's return at its entry height to its call's site
    /// (`home`) and a return at a known height above an entry's, through what it pushed.
    fn back(&mut self, cx: u32, st: &St, home: bool) {
        let inside = match (cx, st.depth) {
            (NONE, Some(d)) => d > 0,
            (ANY, _) | (NONE, None) => false,
            (_, d) => home && d == Some(0),
        };
        if inside {
            return;
        }
        let back = St {
            mem: (st.mem.iter())
                .map(|&(a, t, i)| (a, t.filter(|t| matches!(t, Tab::K(_))), i))
                .filter(|e| e.1.is_some() || e.2 != Iv::full(1))
                .collect(),
            mset: st.mset.clone(),
            ..St::new(TOP_ENV)
        };
        self.rets = Some(match &self.rets {
            Some(r) => join(self.code, r, &back, None),
            None => back,
        });
    }
    /// The driver head joins, widened as a loop head, what the returns to the host left, and
    /// calls each entry again with what it holds; whether that changed it.
    fn drive(&mut self) -> bool {
        let (Some(old), Some(back)) = (&self.drv, &self.rets) else {
            return false;
        };
        let new = join(self.code, old, back, Some(self.thr));
        if &new == old {
            return false;
        }
        for (i, &(pc, env)) in self.envs.clone().iter().enumerate() {
            let st = St {
                from: 1 << (i % 64),
                mem: new.mem.clone(),
                mset: new.mset.clone(),
                ..St::new(env)
            };
            self.flow((pc, NONE), st);
        }
        self.drv = Some(new);
        true
    }
    /// Merge `st` into the state at `key` (widening at loop heads), queueing it if it grew.
    fn flow(&mut self, key: Key, st: St) {
        let new = match self.state.get(&key) {
            None => st,
            Some(old) => join(
                self.code,
                old,
                &st,
                self.heads.contains(&key.0).then_some(self.thr),
            ),
        };
        if self.state.get(&key) != Some(&new) {
            self.state.insert(key, new);
            if self.queued.insert(key) {
                self.queue.push_back(key);
            }
        }
    }
    /// An `RTS` returns to site `r` with `st`: to the caller, or (unless `matched`) anywhere.
    fn give(&mut self, r: u16, st: &St, matched: bool) {
        let st = &if matched { st.clone() } else { unlinked(st) };
        let site = self.ret.entry(r).or_default();
        let slot = if matched {
            &mut site.out
        } else {
            &mut site.wild
        };
        let new = slot
            .as_ref()
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if slot.as_ref() != Some(&new) {
            *slot = Some(new);
            for cx in site.calls.keys().copied().collect::<Vec<_>>() {
                self.deliver(r, cx);
            }
        }
    }
    /// An `RTS` of the call returning to site `r` returns to `t` instead, with `st`.
    fn give_past(&mut self, r: u16, t: u16, st: &St) {
        let site = self.ret.entry(r).or_default();
        let new = site
            .past
            .get(&t)
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if site.past.get(&t) != Some(&new) {
            site.past.insert(t, new);
            for cx in site.calls.keys().copied().collect::<Vec<_>>() {
                self.deliver(r, cx);
            }
        }
    }
    /// A `JSR` in context `cx` in state `st` is followed by site `r`.
    fn caller(&mut self, r: u16, cx: u32, st: &St) {
        let site = self.ret.entry(r).or_default();
        let new = site
            .calls
            .get(&cx)
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if site.calls.get(&cx) != Some(&new) {
            site.calls.insert(cx, new);
            self.deliver(r, cx);
        }
    }
    /// Flow what returned to site `r` into the context `cx` that called it.
    fn deliver(&mut self, r: u16, cx: u32) {
        let site = &self.ret[&r];
        let res = [(&site.out, true), (&site.wild, false)]
            .into_iter()
            .filter_map(|(p, linked)| {
                p.as_ref().map(|p| {
                    apply(
                        p,
                        &site.calls[&cx],
                        linked,
                        self.mods.get(&r).map(Vec::as_slice),
                    )
                })
            })
            .reduce(|a, b| join(self.code, &a, &b, None));
        let past: Vec<(u16, St)> = site
            .past
            .iter()
            .map(|(&t, p)| (t, apply(p, &site.calls[&cx], true, None)))
            .collect();
        if let Some(res) = res {
            self.flow((r, cx), res);
        }
        for (t, st) in past {
            self.flow((t, cx), st);
        }
    }
}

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
    /// index registers zero) ([`reach`]), while table loads stay inside their extents and
    /// on every run.
    pub reach: Hulls,
    pub proven: Hulls,
    /// Every access of no one address: its hull and its base's ([`reach`]).
    pub bases: Hulls,
    /// Per instruction start the values `A`, `X` and `Y` hold on every run ([`reach`]'s proof
    /// pass).
    pub regs: Regs,
    /// Per byte the hull of the values it holds on every run ([`reach`]'s proof pass; empty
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

/// What the fixpoint walks besides the states: the returns, the roots, the loop heads, the
/// return sites of `BRK`s and every start's successors.
struct Shape {
    rets: Returns,
    roots: Vec<u16>,
    heads: FxHashSet<u16>,
    brk_rets: FxHashSet<u16>,
    succs: FxHashMap<u16, Vec<u16>>,
    /// The starts the frames and the callees' stores are taken over.
    live: FixedBitSet,
}

fn shape(
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    matched: bool,
    disp: &FxHashSet<u16>,
    live: FixedBitSet,
) -> Shape {
    let rets = returns(vars, matched, disp, &live);
    let succ_of = |pc: u16| -> Vec<u16> {
        let mut s: Vec<u16> = vars[&pc]
            .iter()
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                f => flow_succs(f),
            })
            .collect();
        s.extend(rets.edges.get(&pc).into_iter().flatten());
        s
    };
    let roots: Vec<u16> = entries.iter().map(|e| e.pc).collect();
    let heads = loop_heads(&roots, &succ_of);
    let brk_rets: FxHashSet<u16> = vars
        .iter()
        .filter(|(_, vs)| vs.iter().any(|v| matches!(v.flow, Flow::Brk(_))))
        .map(|(&pc, _)| pc.wrapping_add(2))
        .collect();
    let succs = vars.keys().map(|&pc| (pc, succ_of(pc))).collect();
    Shape {
        rets,
        roots,
        heads,
        brk_rets,
        succs,
        live,
    }
}

/// Per return site of a `JSR`, the address intervals the instructions its callee runs until
/// it returns (its nested calls' included) may store into (each store's from `at` where it
/// has them, else from its access): none for a callee that runs a `BRK` or an `RTI`. Starts
/// outside `live` are not run.
fn mods(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    at: &FxHashMap<u16, Vec<(u32, u32)>>,
    live: &FixedBitSet,
) -> FxHashMap<u16, Vec<(u32, u32)>> {
    let mut memo: FxHashMap<u16, Option<Vec<(u32, u32)>>> = FxHashMap::default();
    let mut out = FxHashMap::default();
    for v in vars.values().flatten() {
        let Flow::Jsr {
            t: crate::analysis::Tg::At(t),
            ret,
        } = v.flow
        else {
            continue;
        };
        let m = memo.entry(t).or_insert_with(|| {
            let mut seen = FxHashSet::default();
            let (mut work, mut ivs) = (vec![t], Vec::new());
            while let Some(pc) = work.pop() {
                if !live.contains(pc as usize) || !seen.insert(pc) {
                    continue;
                }
                let own = || {
                    let accs = vars[&pc].iter().flat_map(|v| &v.acc);
                    accs.filter(|a| a.store && !a.dummy)
                        .map(|a| (a.addr.lo, a.addr.hi))
                        .collect::<Vec<_>>()
                };
                ivs.extend(at.get(&pc).cloned().unwrap_or_else(own));
                for v in vars.get(&pc)? {
                    match &v.flow {
                        Flow::Rts(_) => {}
                        Flow::Brk(_) | Flow::Rti(_) => return None,
                        f => work.extend(flow_succs(f)),
                    }
                }
            }
            let regs = ivs.iter().filter_map(|&(lo, hi)| code.dev_mods(lo, hi));
            let regs: Vec<(u32, u32)> = regs.collect();
            ivs.extend(regs);
            ivs.sort_unstable();
            Some(ivs)
        });
        if let Some(m) = m {
            out.insert(ret, m.clone());
        }
    }
    out
}

/// Per start and call context, the state on every path reaching it; per return site, what
/// its calls and returns carry.
fn fixpoint(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
) -> (FxHashMap<Key, St>, FxHashMap<u16, Site>) {
    let w = solve(code, vars, entries, sh, disp, thr, false);
    (w.state, w.ret)
}

/// The driver loop `for (;;) entry()` after the host's init (`init`: the tracked bytes it
/// leaves): the least fixpoint of the head, what every call of an entry starts with, joined
/// from `init` and what every return to the host leaves, widened at the head; and per byte it
/// knows, the hull of what the byte holds at every start the entries reach.
fn head(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
    init: St,
) -> (St, Vec<(u16, Iv)>) {
    let c = Code {
        seed: Some(init),
        drive: true,
        ..code.clone()
    };
    let w = solve(&c, vars, entries, sh, disp, thr, true);
    let head = w.drv.expect("driven");
    let mut steady: Vec<(u16, Option<Iv>)> = (head.mem.iter())
        .filter(|e| !(0x100..0x200).contains(&e.0) && !code.dev.contains(e.0 as usize))
        .map(|e| (e.0, Some(e.2)))
        .collect();
    for st in w.state.values() {
        for (a, iv) in &mut steady {
            *iv = iv
                .zip(st.mem.iter().find(|e| e.0 == *a))
                .map(|(i, e)| hull(i, e.2));
        }
    }
    let steady = (steady.into_iter())
        .filter_map(|(a, iv)| Some((a, iv.filter(|&i| i != Iv::full(1))?)))
        .collect();
    (head, steady)
}

/// The tracked bytes every return of `entries` to the host leaves, joined, from no tracked
/// byte known: a host's init's exit.
fn exit(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
) -> Option<St> {
    solve(code, vars, entries, sh, disp, thr, true).rets
}

/// The fixpoint's work, with [`Work::rets`] where `collect`.
fn solve<'a>(
    code: &'a Code<'a>,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &'a Shape,
    disp: &FxHashSet<u16>,
    thr: &'a Thresholds,
    collect: bool,
) -> Work<'a> {
    let (rets, heads, brk_rets) = (&sh.rets, &sh.heads, &sh.brk_rets);
    let mut w = Work {
        code,
        state: FxHashMap::default(),
        queue: VecDeque::new(),
        queued: FxHashSet::default(),
        heads,
        thr,
        ret: FxHashMap::default(),
        mods: code.mods.clone(),
        drv: None,
        rets: None,
        envs: entries.iter().map(|e| (e.pc, e.env())).collect(),
    };
    let seed = code.seed.clone().unwrap_or_else(|| St::new(TOP_ENV));
    w.drv = code.drive.then(|| seed.clone());
    for (i, e) in entries.iter().enumerate() {
        let env = e.env();
        w.flow(
            (e.pc, NONE),
            St {
                from: 1 << (i % 64),
                mem: seed.mem.clone(),
                mset: seed.mset.clone(),
                ..St::new(env)
            },
        );
    }
    let mut acc = Vec::new();
    while let Some(key @ (pc, cx)) = w.queue.pop_front().or_else(|| {
        w.drive();
        w.queue.pop_front()
    }) {
        w.queued.remove(&key);
        let st = w.state[&key].clone();
        for v in &vars[&pc] {
            if collect && matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)) {
                w.back(cx, &st, !rets.wild.contains(&pc));
            }
            acc.clear();
            let out = step(code, pc, v, &st, &mut acc);
            if code.kill.binary_search(&(pc, v.op)).is_ok() {
                continue;
            }
            match (&v.flow, Template::of(v.op).ctrl) {
                (Flow::Br { t: tg, f }, CtrlKind::Br { flag, pol }) => {
                    let taken = refine(code, &out, flag as usize, pol != 0);
                    let fall = refine(code, &out, flag as usize, pol == 0);
                    for (s, e) in tg.all().iter().map(|&x| (x, &taken)).chain([(*f, &fall)]) {
                        if let Some(e) = e {
                            w.flow((s, cx), e.clone());
                        }
                    }
                }
                (Flow::Jsr { t: tg, ret }, _) => {
                    w.caller(*ret, cx, &out);
                    for (k, &s) in tg.all().iter().enumerate() {
                        let mut c = out.callee(*ret);
                        c.arm = arm(code, pc, &out, &v.flow, k);
                        w.flow((s, *ret as u32), c);
                    }
                }
                // An `RTS` through its call's return address advanced past the call returns.
                (Flow::Rts(ts), _) if disp.contains(&pc) && st.depth == Some(0) && cx < ANY => {
                    // The address it pulls, where its bytes are constants.
                    let own = match st.above {
                        [Some(Tab::K(l)), Some(Tab::K(h))] => {
                            Some(u16::from_le_bytes([l, h]).wrapping_add(1))
                        }
                        _ => None,
                    };
                    for &t in ts.iter().filter(|&&t| own.is_none_or(|o| o == t)) {
                        w.give_past(cx as u16, t, &out);
                    }
                }
                (Flow::Rti(ts), _)
                    if disp.contains(&pc) && cx < ANY && brk_rets.contains(&(cx as u16)) =>
                {
                    for &t in ts.iter().filter(|&&t| t as u32 == cx) {
                        w.give_past(cx as u16, t, &out);
                    }
                }
                (Flow::Rts(ts) | Flow::Rti(ts), _) if disp.contains(&pc) => {
                    let mut o = out;
                    for _ in 0..if matches!(v.flow, Flow::Rts(_)) { 2 } else { 3 } {
                        o.push = [o.push[1], o.push[2], None];
                        o.pv = [o.pv[1], o.pv[2], None];
                    }
                    for &s in ts {
                        w.flow((s, cx), o.clone());
                    }
                }
                (f @ (Flow::Rts(_) | Flow::Rti(_)), _) => {
                    let wild = rets.wild.contains(&pc) || cx == ANY;
                    if wild {
                        for &r in &rets.all {
                            w.give(r, &out, false);
                        }
                    } else if cx != NONE {
                        w.give(cx as u16, &out, true);
                    }
                    let covered = rets.covers.get(&pc).filter(|_| !wild && cx != NONE);
                    let (to, out) = (if cx == NONE { NONE } else { ANY }, unlinked(&out));
                    for s in flow_succs(f) {
                        if !covered.is_some_and(|c| c.contains(&s)) {
                            w.flow((s, to), out.clone());
                        }
                    }
                }
                // `BRK` calls its handler in the context of its address plus two, which the
                // handler's `RTI` returns to through the bytes `BRK` pushed.
                (Flow::Brk(ts), _) => {
                    let ret = pc.wrapping_add(2);
                    if vars.contains_key(&ret) {
                        w.caller(ret, cx, &out);
                    }
                    let [lo, hi] = ret.to_le_bytes();
                    let mut h = St {
                        push: [Some(Tab::Any), Some(Tab::K(lo)), Some(Tab::K(hi))],
                        pv: [
                            Some(Pv::pushed(&out, 0x08)),
                            Some(Pv::of(lo)),
                            Some(Pv::of(hi)),
                        ],
                        ..unlinked(&out)
                    };
                    h.env[di_pcode::reg::I] = Iv::exact(1);
                    for &t in ts {
                        w.flow((t, ret as u32), h.clone());
                    }
                }
                (f, _) => {
                    for (k, s) in flow_succs(f).into_iter().enumerate() {
                        let mut o = out.clone();
                        if let Some(a) = arm(code, pc, &out, f, k) {
                            o.arm = Some(a);
                        }
                        w.flow((s, cx), o);
                    }
                }
            }
        }
    }
    w
}

/// The [`Arm`] of the computed transfer `f` at `pc` to its `k`th target, where its target
/// bytes are tagged in `st` (a byte of a `JMP`/`JSR` operand that is not a cell is a constant).
pub(crate) fn arm(code: &Code, pc: u16, st: &St, f: &Flow, k: usize) -> Option<Arm> {
    let tracked = |a: u16| st.mem.iter().find(|e| e.0 == a)?.1;
    let opnd = |a: u16| match code.cells.contains(a as usize) {
        true => tracked(a),
        false => Some(Tab::K(code.img[a as usize])),
    };
    let (lo, hi) = match f {
        Flow::Jmp(Tg::Calc(_)) | Flow::Jsr { t: Tg::Calc(_), .. } => {
            (opnd(pc.wrapping_add(1))?, opnd(pc.wrapping_add(2))?)
        }
        Flow::JmpInd(_) => {
            let (l, h) = crate::dispatch::pointer(code, pc)?;
            (tracked(l)?, tracked(h)?)
        }
        _ => return None,
    };
    (k < 64).then_some(Arm {
        j: pc,
        mask: 1 << k,
        lo,
        hi,
    })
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

/// What a fixpoint over the program needs, and each start's state from the joined ones
/// with the loops' index bounds.
struct Pass<'a> {
    code: &'a Code<'a>,
    vars: &'a FxHashMap<u16, Vec<Var>>,
    entries: &'a [Entry],
    sh: &'a Shape,
    /// The shape over every decoded start, for a pass reaching starts outside `sh.live`.
    full: &'a Shape,
    disp: &'a FxHashSet<u16>,
    thr: &'a Thresholds,
    /// The loops' bounds of `X` and `Y` per start.
    xy: [&'a FxHashMap<u16, Iv>; 2],
    /// The bytes of the instructions.
    insn: &'a FixedBitSet,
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
    let Some((lo, hi)) = given.loaded else {
        return Vec::new();
    };
    let mut data = given.written.clone();
    data.grow(0x10000);
    data.set_range(..lo as usize, false);
    data.insert_range(lo as usize..hi as usize);
    let below = (given.volatile.iter())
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
fn reach(
    p: &Pass,
    sets: &crate::dispatch::Sets,
    objs: &crate::dispatch::Objects,
    stores: &[crate::dispatch::Store],
    given: &Given,
    proof: bool,
) -> (Hulls, Hulls, Regs, Runs, Vec<Option<Iv>>) {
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
            let ext = all[..if !proof && (n > 1 || free) {
                n
            } else {
                all.len()
            }]
                .to_vec();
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
    for &(lo, hi) in given.volatile {
        entry[lo as usize..hi.min(0x10000) as usize].fill(None);
    }
    for a in code.observed.ones() {
        entry[a] = None;
    }
    for &(a, _, iv) in code.seed.iter().flat_map(|s| &s.mem) {
        entry[a as usize] = Some(iv);
    }
    let top = vec![None; 0x10000];
    let runs = match proof {
        true => Vec::new(),
        false => data_runs(given, p.insn),
    };
    // A pair's floor starts at its entry word; one with a byte the facts saw written (an init's
    // variable) at the run of data bytes holding every word its bytes were seen to make (an
    // init's pair, every word it holds on a run that points into a run: one pointing into
    // none, an idle voice's null or the pointer init's own patching leaves, is taken not to be
    // read through, as a table is not read past its extent), else at every word.
    let seen = |a: u16| match given
        .values
        .get(&a)
        .filter(|_| given.free.contains(a as usize))
    {
        Some(v) => v.first().zip(v.last()).map(|(&l, &h)| (l as u32, h as u32)),
        None => entry[a as usize].and_then(Iv::value).map(|b| (b, b)),
    };
    let run_of = |a: u32| {
        let i = runs.partition_point(|r| r.1 <= a);
        runs.get(i).copied().filter(|r| r.0 <= a)
    };
    // The words pair `q` of init's variables holds on each run, both its bytes free.
    let words = |q: u16| -> Option<Vec<u16>> {
        let (l, h) = (given.runs.get(&q)?, given.runs.get(&q.wrapping_add(1))?);
        (l.len() == h.len()).then(|| {
            let ws = l.iter().zip(h).map(|(&l, &h)| u16::from_le_bytes([l, h]));
            ws.collect()
        })
    };
    let floor = (code.vecs.iter().copied())
        .filter(|&q| crate::word::pair(code, q))
        .map(|q| {
            let free = given.free.contains(q as usize) || given.free.contains(q as usize + 1);
            let w = seen(q)
                .zip(seen(q + 1))
                .map(|(l, h)| (h.0 << 8 | l.0, h.1 << 8 | l.1));
            let f = match (w, words(q)) {
                (Some(w), _) if !free => w,
                (_, Some(ws)) if !runs.is_empty() => {
                    let mut at = ws.iter().filter_map(|&w| run_of(w as u32));
                    match at.next() {
                        Some(r) if at.all(|x| x == r) => (r.0, r.1 - 1),
                        Some(_) => (0, 0xffff),
                        None => crate::word::EMPTY,
                    }
                }
                (Some((lo, hi)), _) => match (run_of(lo), run_of(hi)) {
                    (Some(a), Some(b)) if a == b => (a.0, a.1 - 1),
                    _ => (0, 0xffff),
                },
                (None, _) => (0, 0xffff),
            };
            (q, f)
        })
        .collect();
    let mut c = Code {
        pull_clear: code.pull_clear,
        vecs: code.vecs.clone(),
        observed: code.observed.clone(),
        free: code.free.clone(),
        clip: clips(code.img, &idx, &top),
        bound: top,
        stored: vec![Some(Iv::full(1)); 0x100],
        floor,
        inits: (given.runs.keys())
            .filter_map(|&q| Some((q, words(q)?)))
            .collect(),
        runs,
        aimed: code.aimed.clone(),
        ram: code.ram.clone(),
        dev: code.dev.clone(),
        classes: code.classes.clone(),
        seed: code.seed.clone(),
        zeroed: code.zeroed.clone(),
        ..Code::new(code.img, code.cells, code.known, code.devices, code.ran)
    };
    let mut sh = p.sh;
    c.mods = mods(&c, p.vars, &FxHashMap::default(), &sh.live);
    let mut acc = Vec::new();
    let merged = loop {
        let (state, _) = fixpoint(&c, p.vars, p.entries, sh, p.disp, p.thr);
        if state.keys().any(|k| !sh.live.contains(k.0 as usize)) {
            sh = p.full;
            c.mods = mods(&c, p.vars, &FxHashMap::default(), &sh.live);
            continue;
        }
        // Each pair's floor widens to the hull of the values an entry's return leaves in it: an
        // upper bound that rises widens to the end of the run of data bytes it lies in, past
        // every run to the top, so a pointer advanced on every call rises once per run.
        let mut floor = c.floor.clone();
        for (&(pc, cx), st) in &state {
            let exit = p.vars[&pc]
                .iter()
                .any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)));
            if !exit || cx < ANY && !sh.rets.wild.contains(&pc) {
                continue;
            }
            for (q, l) in floor.iter_mut() {
                let r = match st.wide.binary_search_by_key(q, |e| e.0) {
                    Ok(_) => crate::word::value(&c, st, *q).range(),
                    Err(_) => None,
                };
                if let Some((lo, hi)) = r {
                    let h = match hi > l.1 && l.0 <= l.1 {
                        true => c.run_of(hi).map_or(crate::word::MAX, |r| r.1 - 1),
                        false => l.1.max(hi),
                    };
                    *l = (l.0.min(lo), h);
                }
            }
        }
        let merged = merge(&c, &state);
        // Per byte the hull of the values stores write (every value for a store of unknown
        // address or value), none where no store writes it.
        let mut wrote: Vec<Option<Iv>> = vec![None; 0x10000];
        // Stores of `A` from a table base plus an index register: what they store of a
        // pointer, at which index; the bytes other stores write.
        let mut halves = Vec::new();
        let mut other = FixedBitSet::with_capacity(0x10000);
        let mut stored_at: FxHashMap<u16, Vec<(u32, u32)>> = FxHashMap::default();
        let mut pinned = c.observed.clone();
        pinned.grow(0x10000);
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
                    let half = (matches!(v.op, 0x99 | 0x9d) && !c.runs.is_empty())
                        .then(|| {
                            let r = crate::dispatch::index_reg(Template::of(v.op))?;
                            let b = crate::dispatch::load_addr(&c, pc, v.op, r as u8, 0)?;
                            Some((b, st.half[0]?))
                        })
                        .flatten();
                    let cand = half.is_some();
                    halves.extend(half.map(|(b, h)| (pc, b, crate::word::whole(&c, &st, h))));
                    let mut put = |x: usize, v: Iv| {
                        wrote[x] = Some(wrote[x].map_or(v, |h| hull(h, v)));
                        other.set(x, other.contains(x) || !cand);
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
                        set.for_each(|&x| {
                            pinned.insert(x as usize);
                            put(x as usize, val)
                        });
                    } else {
                        if a.addr.hi - a.addr.lo < 0x100 {
                            pinned.insert_range(
                                a.addr.lo as usize..a.addr.hi.min(0xffff) as usize + 1,
                            );
                        }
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
        let words = crate::word::columns(&c, &halves, &other, |a, b| {
            straight(p.vars, a, b, code) || straight(p.vars, b, a, code)
        });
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
        // The floors are a least fixpoint over runs whose bytes keep their bounds: they fall
        // once the bounds hold.
        if bound == c.bound && stored == c.stored {
            // The word columns' stored pointers are a least fixpoint: a column found holds
            // none, then rises to the pointers its stores write; floors fall once they hold.
            // A column's bounds widen to the run of data bytes they move in, else to the
            // extremes, so the rise ends.
            let rose: FxHashMap<(u16, u16), (u32, u32)> = (c.words.iter())
                .map(|(k, &(lo, hi))| {
                    let (l, h) = words.get(k).copied().unwrap_or(crate::word::EMPTY);
                    let run = |x: u32| c.run_of(x).filter(|_| lo <= hi);
                    let l = match l < lo && lo <= hi {
                        true => run(l).map_or(0, |r| r.0),
                        false => lo.min(l),
                    };
                    let h = match h > hi && lo <= hi {
                        true => run(h).map_or(crate::word::MAX, |r| r.1 - 1),
                        false => hi.max(h),
                    };
                    (*k, (l, h))
                })
                .collect();
            let mods = mods(&c, p.vars, &stored_at, &sh.live);
            if mods != c.mods {
                c.mods = mods;
            } else if words.keys().any(|k| !c.words.contains_key(k)) {
                for &k in words.keys() {
                    c.words.entry(k).or_insert(crate::word::EMPTY);
                }
            } else if rose != c.words {
                c.words = rose;
            } else if floor == c.floor {
                break merged;
            } else {
                c.floor = floor;
            }
        }
        c.clip = clips(code.img, &idx, &bound);
        c.pinned = pinned;
        (c.bound, c.stored) = (bound, stored);
    };
    let mut out = FxHashMap::default();
    let mut bases = Hulls::default();
    let mut regs = Regs::default();
    let mut runs = Runs::default();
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
            let ix = crate::dispatch::index_reg(t);
            let idx = ix.map_or(Iv::exact(0), |r| st.env[r]);
            let narrow = |a: Iv, w: Option<Iv>| match w {
                Some(w) if a.hi <= 0xffff => meet(a, w).unwrap_or(a),
                Some(w) => w,
                None => a,
            };
            // A store through a cell operand pair holding a pointer into one run of data
            // bytes writes that run.
            for (ai, a) in acc.iter().enumerate().filter(|(_, a)| a.store && !a.dummy) {
                let q = (cell && t.len == 3 && a.ptr.is_none()).then_some(pc.wrapping_add(1));
                let pair = q.filter(|&q| crate::word::pair(&c, q));
                let at = |x: u32| c.run_of(x);
                if let (false, None, Some(q)) = (proof, c.aimed.get(&(pc, v.op, ai)), pair) {
                    if let Some((lo, hi)) = crate::word::value(&c, &st, q).range() {
                        if let (Some(r), true) = (at(lo), at(lo) == at(hi)) {
                            runs.insert((pc, v.op, ai), r);
                        }
                    }
                }
            }
            for (ai, (a, b)) in acc.iter().zip(&base).enumerate() {
                // Every access of no one address: its hull and its base's, the index
                // registers zero (a pointer they select, `(zp,X)`, its every word), the
                // pointer pair or operand cells it is formed from at their words.
                if !a.dummy && a.addr.value().is_none() {
                    let q = match a.ptr {
                        Some(crate::analysis::Ptr {
                            lo: Some(l), hi, ..
                        }) => (l.value())
                            .filter(|&l| hi.value() == Some(l + 1))
                            .map(|l| l as u16),
                        Some(_) => None,
                        None => (cell && t.len == 3).then_some(pc.wrapping_add(1)),
                    }
                    .filter(|&q| crate::word::pair(&c, q));
                    let w = |i: Iv| q.and_then(|q| crate::word::reach(&c, &st, q, i));
                    // `(zp,X)`: the words of the pairs `X` selects.
                    let selected = || {
                        let xs = Bits::from_words(st.vals(di_pcode::reg::X).0);
                        let o = code.img[pc.wrapping_add(1) as usize];
                        (xs.values().map(|x| o.wrapping_add(x as u8) as u16))
                            .map(|q| {
                                let q = Some(q).filter(|&q| crate::word::pair(&c, q))?;
                                crate::word::reach(&c, &st, q, Iv::exact(0))
                            })
                            .reduce(|x, y| Some(hull(x?, y?)))
                            .flatten()
                    };
                    let base = match a.ptr {
                        Some(p) if p.idx == 0 && q.is_none() => narrow(a.addr, selected()),
                        Some(p) if p.idx == 0 => narrow(a.addr, w(idx)),
                        _ => narrow(b.addr, w(Iv::exact(0))),
                    };
                    bases.insert((pc, v.op, ai), (narrow(a.addr, w(idx)), base));
                }
                // With `proof`, a load from a constant base and an index register too: the
                // bounds of the bytes its index comes from hold for every run.
                let indexed = proof
                    && ix.is_some()
                    && a.addr.hi <= 0xffff
                    && acc.iter().all(|x| x.ptr.is_none());
                if !a.store && !a.dummy && (a.ptr.is_some() || cell || indexed) {
                    // The pair the address is formed from: a zero-page pointer, or the cell
                    // operand.
                    let q = match a.ptr {
                        Some(crate::analysis::Ptr {
                            lo: Some(l), hi, ..
                        }) => l
                            .value()
                            .filter(|&l| hi.value() == Some(l + 1))
                            .map(|l| l as u16),
                        Some(_) => None,
                        None => (t.len == 3).then_some(pc.wrapping_add(1)),
                    }
                    .filter(|&q| crate::word::pair(&c, q));
                    let w = |i: Iv| q.and_then(|q| crate::word::reach(&c, &st, q, i));
                    let (a, b) = (narrow(a.addr, w(idx)), narrow(b.addr, w(Iv::exact(0))));
                    out.insert((pc, v.op, ai), (a, b));
                }
            }
        }
    }
    (out, bases, regs, runs, c.bound)
}

/// Stores writing one run of data bytes `[lo, hi)`, by `(pc, opcode, access index)`.
type Runs = FxHashMap<(u16, u8, usize), (u32, u32)>;

/// Whether the instruction at `a` runs on to the one at `b` by fall-through alone, writing
/// neither index register on the way: indexed stores at both index one value.
fn straight(vars: &FxHashMap<u16, Vec<Var>>, a: u16, b: u16, code: &Code) -> bool {
    let mut pc = a;
    loop {
        let [v] = vars.get(&pc).map_or(&[][..], Vec::as_slice) else {
            return false;
        };
        let Flow::Next(n) = v.flow else {
            return false;
        };
        if n <= pc || n > b {
            return false;
        }
        if n == b {
            return true;
        }
        let Some(w) = vars.get(&n).and_then(|vs| vs.first()) else {
            return false;
        };
        let t = Template::of(w.op);
        let bs = operand_bytes(code.img, code.cells, n, t.len);
        let (_, written) = symbolic(t.ops(), bs, None);
        if written & (1 << di_pcode::reg::X | 1 << di_pcode::reg::Y) != 0 {
            return false;
        }
        pc = n;
    }
}

/// The addresses the access of opcode `op` at `pc` reaches from a constant operand with each
/// value its index register may hold in state `st`, ascending; None without an index register
/// or when a value does not fix the address.
fn indexed(code: &Code, pc: u16, op: u8, st: &St) -> Option<Vec<u16>> {
    let r = crate::dispatch::index_reg(Template::of(op))?;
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
fn bounded_stores(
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
            let Some(r) = crate::dispatch::index_reg(t).filter(|_| t.len == 3) else {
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

/// What [`reach`] takes: the bytes the host's init stored that hold one value after it (data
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
    pub loaded: Option<(u32, u32)>,
    pub observed: &'a FixedBitSet,
    /// The values the facts saw written per byte, and those of the variables the host's init
    /// leaves (their values over its runs).
    pub values: &'a FxHashMap<u16, std::collections::BTreeSet<u8>>,
    /// The values of the variables the host's init leaves per run, in run order.
    pub runs: &'a FxHashMap<u16, Vec<u8>>,
    /// The variables the host's init leaves ([`Code::free`]).
    pub free: &'a FixedBitSet,
    /// The values of the variables the host's init's lift bounds ([`Code::known`]).
    pub known: &'a FxHashMap<u16, Vec<u8>>,
    pub constant: &'a FixedBitSet,
    /// Volatile ranges `[lo, hi)`: their bytes have no bounds and are never constant.
    pub volatile: &'a [(u32, u32)],
    /// Find the address hulls of the loads through pointers ([`reach`]).
    pub reach: bool,
    /// The bytes stores with address sets write (a block copy's destination): data.
    pub written: &'a FixedBitSet,
    /// The address sets stores write, taken as given ([`Aimed`]).
    pub aimed: &'a Aimed,
    /// What the volatile addresses answer ([`crate::dev`]).
    pub devices: &'a crate::dev::Devices,
    /// The operands of the one run no input decides ([`crate::once`]).
    pub ran: &'a crate::once::Ran,
    /// Where the host calls the entries in a loop after its init: the values init leaves in
    /// the bytes it leaves known whatever the data ([`Analysis::exit`] of its lift), from
    /// which the driver head starts ([`head`]).
    pub drive: Option<&'a [(u16, Vec<u8>)]>,
    /// Find [`Analysis::exit`].
    pub exit: bool,
    /// Instruction starts whose loads may read 0 in place of a byte (the memory map's
    /// accesses outside their objects, [`crate::Opts::overrun_zero`]).
    pub zeroed: &'a FixedBitSet,
    /// Per load instruction the addresses the run facts saw it read ([`crate::analysis::Facts::loads`]):
    /// a table it indexes extends over them.
    pub loads: &'a [(u16, Vec<u16>)],
}

/// The runs of the loaded program outside page 1 and the volatile ranges ([`Code::ram`]).
fn ram(given: &Given) -> Vec<(u32, u32)> {
    let mut out = Vec::new();
    if let Some((mut lo, hi)) = given.loaded {
        let mut vol = given.volatile.to_vec();
        vol.push(crate::ptr::PAGE1);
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
    for &(lo, hi) in given.volatile {
        dev.insert_range(lo as usize..(hi as usize).min(0x10000));
    }
    let vecs = crate::dispatch::vectors(img, cells, vars, &dev, given.devices);
    Code {
        pull_clear: pull_clear(vars, entries),
        vecs,
        observed: given.observed.clone(),
        free: given.free.clone(),
        constant: given.constant.clone(),
        aimed: given.aimed.clone(),
        ram: ram(given),
        dev,
        zeroed: given.zeroed.clone(),
        ..Code::new(img, cells, given.known, given.devices, given.ran)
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
    st
}

/// Per byte of `xs`, the starts of the driver loop (`given.drive`) a path reaches from
/// init's exit with no store of a register into the byte since: where the byte may hold
/// what init left it. A path ends at such a store; the returns of the others join the head
/// as in [`head`], whatever the data.
#[allow(clippy::too_many_arguments)]
pub fn unread(
    img: &[u8; 0x10000],
    cells: &FixedBitSet,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    matched: bool,
    disp: &FxHashSet<u16>,
    given: &Given,
    xs: &[u16],
) -> FxHashMap<u16, FixedBitSet> {
    let Some(init) = given.drive else {
        let mut all = FixedBitSet::with_capacity(0x10000);
        all.insert_range(..);
        return xs.iter().map(|&x| (x, all.clone())).collect();
    };
    let mut live = FixedBitSet::with_capacity(0x10000);
    live.extend(vars.keys().map(|&pc| pc as usize));
    let full = shape(vars, entries, matched, disp, live);
    let mut kills: FxHashMap<u16, Vec<(u16, u8)>> = xs.iter().map(|&x| (x, Vec::new())).collect();
    for (&pc, vs) in vars {
        for v in vs
            .iter()
            .filter(|v| matches!(crate::objects::mem_src(v.op), Some(Some(_))))
        {
            for a in v.acc.iter().filter(|a| a.store && !a.dummy) {
                if let Some(k) = a.addr.value().and_then(|x| kills.get_mut(&(x as u16))) {
                    k.push((pc, v.op));
                }
            }
        }
    }
    for k in kills.values_mut() {
        k.sort_unstable();
        k.dedup();
    }
    let mut groups: Vec<&Vec<(u16, u8)>> = kills.values().collect();
    groups.sort_unstable();
    groups.dedup();
    use rayon::prelude::*;
    let reached: FxHashMap<&Vec<(u16, u8)>, FixedBitSet> = groups
        .into_par_iter()
        .map(|kill| {
            let base = code_of(img, cells, vars, entries, given);
            let seed = drive_seed(&base, init);
            let code = Code {
                constant: FixedBitSet::new(),
                seed: Some(seed),
                drive: true,
                kill: kill.clone(),
                ..base
            };
            let thr = Thresholds::new(vars, &code);
            let w = solve(&code, vars, entries, &full, disp, &thr, true);
            let mut r = FixedBitSet::with_capacity(0x10000);
            r.extend(w.state.keys().map(|k| k.0 as usize));
            (kill, r)
        })
        .collect();
    (kills.iter())
        .map(|(&x, k)| (x, reached[k].clone()))
        .collect()
}

/// Fill each variant's accesses from the interval states at its start. With `matched`, an
/// `RTS` whose callee leaves the stack as it found it returns to its caller; otherwise any
/// return may reach any return site. An `RTS`/`RTI` in `disp` jumps to its targets through
/// the return address its function pushed.
pub fn analyze(
    img: &[u8; 0x10000],
    cells: &FixedBitSet,
    vars: &mut FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    matched: bool,
    disp: &FxHashSet<u16>,
    given: &Given,
) -> Analysis {
    let _span = crate::prof::span("vsa");
    let loaded = given.loaded;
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
                .0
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
        let (state, ret) = loop {
            code.meets.get_mut().clear();
            let r = fixpoint(&code, vars, entries, sh, disp, &thr);
            transfers_meet(&code, vars, &r.0);
            if !code.settle() {
                break r;
            }
        };
        let (roots, heads) = (&sh.roots, &sh.heads);
        let merged = merge(&code, &state);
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
        let ind = crate::scev::find(
            &code,
            vars,
            heads,
            succs,
            &merged,
            roots,
            &konst,
            &mut kreads,
        );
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
        for (&(pc, c), st) in &state {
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
            given.loads,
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
        let (reach, bases, proven, regs, runs, bound) = if given.reach {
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
                insn: &bytes,
            };
            // The passes share nothing they write: one thread each.
            let ((assumed, mut bases, _, runs, _), (proven, sure, regs, _, bound)) =
                crate::par::join(
                    || reach(&pass, &sets, &objs, &armed, given, false),
                    || reach(&pass, &sets, &objs, &armed, given, true),
                );
            // An access the pass taking tables inside their extents never reaches has the
            // proof pass's hulls.
            for (k, h) in sure {
                bases.entry(k).or_insert(h);
            }
            (assumed, bases, proven, regs, runs, bound)
        } else {
            Default::default()
        };
        let mut bounded = bounded_stores(&code, vars, &regs, &bytes, loaded);
        bounded.extend(runs);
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
                        Some(a.into_iter().map(u32::from).collect())
                    }),
                };
                match xs.as_deref() {
                    Some([x]) if *x < 0x100 => {}
                    Some(xs) => reads.extend(xs.iter().map(|&x| x as u16)),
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
        let mut through = crate::dispatch::pointer_stores(
            &code,
            vars,
            &sets,
            &objs,
            &mut stores,
            &mut guards,
            &mut reads,
            &konst,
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
        let mut loads = crate::dispatch::pointer_loads(
            &code, vars, &sets, &objs, &stores, &guards, &mut reads, &konst,
        );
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
            &objs,
            loaded,
            given.written,
        ));
        let (jumps, sels) =
            crate::dispatch::jumps(&code, vars, &state, &sets, &objs, &stores, &cellvals);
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

/// Whether `stores` holds a store of `(pc, opcode, access index)` `k`.
fn stores_at(stores: &[crate::dispatch::Store], k: &(u16, u8, usize)) -> bool {
    stores
        .binary_search_by_key(k, |s| (s.pc, s.op, s.ai))
        .is_ok()
}

/// Accesses by `(pc, opcode, access index)`.
pub type ByAccess = FxHashMap<(u16, u8, usize), Vec<u16>>;

/// Per `(zp),Y` access whose pointer pair holds words ([`St::pw`]) in every context
/// reaching it, the words and the addresses the access reaches.
fn pointer_sets(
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
                xs.extend(code.ptr_addrs(pc, v.op, st).into_iter().flatten());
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

#[cfg(test)]
mod tests {
    use super::*;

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
}
