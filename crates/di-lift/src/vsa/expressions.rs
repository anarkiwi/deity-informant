//! Symbolic and finite-set evaluation of instructions and branch predicates.

use super::domain::{Bits, Ix, Pred, Rel, St, Tab, CAP, DATA, FLAGS};
use super::memory::Code;
use crate::addressing::reads;
use crate::analysis::{Access, Iv, Var};
use crate::ir::fold;
use crate::known::Kb;
use di_pcode::{Op, Opc, Slot, Space, Template, Vn, UNIQUE_SIZE};
use rustc_hash::FxHashMap;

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
pub(super) fn symbolic(
    ops: &[Op],
    b: [Option<u8>; 2],
    dec: Option<u8>,
) -> ([Option<Sym>; 16], u32) {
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
pub(super) fn narrow(s: &mut St, r: usize, keep: Bits) -> Option<()> {
    s.env[r] = meet(s.env[r], keep.hull()?)?;
    s.kb[r] = s.kb[r].meet(Kb::of(s.env[r]));
    s.set[r] = None;
    s.set[r] = keep.capped().filter(|&k| k != s.vals(r));
    Some(())
}

/// `st` on the edge where flag register `flag` equals `want`, or `None` if the edge cannot be
/// taken. A register's value set is cut by the predicate too, the pointer pair whose byte at
/// `p + Y` it holds to the `(p, y)` whose byte passes it and (in `reach`'s pass) the index
/// register of a table byte it holds to the indices whose constant byte passes it.
pub(crate) fn refine(code: &Code, st: &St, flag: usize, want: bool) -> Option<St> {
    if st.env[flag].value().is_some_and(|v| (v != 0) != want) {
        return None;
    }
    let mut s = st.clone();
    s.env[flag] = Iv::exact(want as u32);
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

/// Run `ops` (operand bytes `b`) on the registers `regs`, when they are value ops on known
/// operands alone.
pub(super) fn concrete(ops: &[Op], b: [Option<u8>; 2], regs: &mut [u32; 16]) -> Option<()> {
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

/// The value sets of the data registers opcode `op` writes (mask `written`) in state `st`, from
/// running them on every combination of the values of the data registers and flags they read
/// (each data register's value set, a flag's interval; at most [`EVALS`]) where one data
/// register they read holds a set, they load no memory and each result is exact.
pub(super) fn eval_sets(op: u8, b: [Option<u8>; 2], st: &St, written: u32) -> [Option<Bits>; DATA] {
    let mut out = [None; DATA];
    let ops = Template::of(op).ops();
    if written & ((1 << DATA) - 1) == 0 || ops.iter().any(|o| o.opc == Opc::Load) {
        return out;
    }
    if !(0..DATA).any(|r| reads(op, r) && st.set[r].is_some()) {
        return out;
    }
    let mut ins: Vec<(usize, Vec<u32>)> = Vec::new();
    for r in (0..16).filter(|&r| reads(op, r) && st.env[r].value().is_none()) {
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
