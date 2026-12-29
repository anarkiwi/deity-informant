//! Abstract execution of a single instruction variant.

use super::domain::{Bits, Ix, Pred, Pv, St, Tab, DATA, FLAGS, NOREG};
use super::expressions::{
    eval_sets, meet, narrow, shift, store_hits, symbolic, symbolic_in, Sym, MEM,
};
use super::memory::Code;
use crate::addressing::{index_reg, stack_delta};
use crate::analysis::{absint_ranges, operand_bytes, Access, Entry, Env, Flow, Iv, Var};
use crate::known;
use crate::known::Kb;
use di_pcode::Template;
use rustc_hash::FxHashMap;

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
    let held = |a: u32| st.tracked(a).map(|e| e.2);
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
    absint_ranges(ops, bi, &mut env, acc, &load);
    let cur = code.ptr_addrs(pc, v.op, st).and_then(|c| c.hull());
    for a in acc.iter_mut() {
        if let Some(iv) = a.ptr.and_then(|p| st.pointed(p)) {
            if let Some(m) = meet(a.addr, iv) {
                a.addr = m;
            }
        }
        if let Some(iv) = cur {
            if a.ptr.is_some() && !a.dummy {
                a.addr = meet(a.addr, iv).unwrap_or(a.addr);
            }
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
        (Some(a), None) => a.addr.value().filter(|&m| st.tracked(m).is_some()),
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
                        pre: st.tracked(m).map_or(Iv::full(1), |e| e.2),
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
        runs: st.runs,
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
    for (ai, a) in acc.iter().enumerate().filter(|(_, a)| a.store) {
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
    // A load of a tracked byte stored since the entry, its one read, reads what was stored: a
    // return address pulled into a pointer and loaded back is the address, not the image's.
    let mut reads = acc.iter().filter(|a| !a.store && !a.dummy);
    let one = match (reads.next(), reads.next()) {
        (Some(a), None) => a.addr.value(),
        _ => None,
    }
    .and_then(|m| st.tracked(m));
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
        m => eval_sets(v.op, b, st, m),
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
        s.stored_at(&st.env, v.op, b, a);
    }
    for r in (0..DATA).filter(|&r| written >> r & 1 == 1) {
        s.detach(code.grp(pc, r), r, st.src[r]);
    }
    seat(code, pc, v.op, &sym, written, &unseat, &mut s);
    s
}

/// The pull of opcode `op` (`PLA`, `PLP`) of the byte `p` its push stored: `A` takes its
/// interval and known bits, the flags its bits.
pub(super) fn pull(s: &mut St, op: u8, p: Pv) {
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
pub(super) fn status(env: &mut Env, kb: Kb) {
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

/// The tag of the byte the instruction `op` at `pc` loads when its address is its operand
/// plus at most one index register (no memory pointer, no cell operand).
pub(crate) fn table(code: &Code, pc: u16, op: u8) -> Option<Tab> {
    let reg = index_reg(op).map_or(NOREG, |r| r as u8);
    crate::dispatch::load_addr(code, pc, op, reg, 0)?;
    Some(Tab::T {
        pc,
        op,
        reg,
        ix: Ix::Live,
    })
}
