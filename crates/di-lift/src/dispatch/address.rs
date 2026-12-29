//! Addressing modes and the operands of indirect transfers.

use super::objects::Sets;
use crate::addressing::{writes, zpy};
use crate::analysis::{absint, operand_bytes, Access, Flow, Iv, Tg, Var, TOP_ENV};
use crate::vsa::{Code, NOREG};
use di_pcode::{reg, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// The accesses of template `t` (operand bytes `b`) with the index registers zero but for
/// `set`'s register, which holds its interval.
pub(crate) fn indexed(t: &Template, b: [Option<u8>; 2], set: Option<(usize, Iv)>) -> Vec<Access> {
    let mut env = TOP_ENV;
    env[reg::X] = Iv::exact(0);
    env[reg::Y] = Iv::exact(0);
    if let Some((r, v)) = set {
        env[r] = v;
    }
    let mut acc = Vec::new();
    absint(t.ops(), b, &mut env, &mut acc);
    acc
}

/// The values data register `r` holds at `pc`, from the definitions reaching it; `None` when
/// an entry reaches it without one or a definition may leave any byte.
pub(super) fn reaching(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    pc: u16,
    r: usize,
) -> Option<BTreeSet<u8>> {
    let mut out = BTreeSet::new();
    let mut seen: FxHashSet<u16> = FxHashSet::default();
    let mut work = vec![pc];
    while let Some(p) = work.pop() {
        if sets.roots.contains(&p) {
            return None;
        }
        for &q in sets.preds.get(&p).into_iter().flatten() {
            if !seen.insert(q) {
                continue;
            }
            let st = sets.merged.get(&q)?;
            for v in &vars[&q] {
                if !writes(v.op, r) {
                    work.push(q);
                    continue;
                }
                let s = crate::vsa::step(code, q, v, st, &mut Vec::new());
                let vals = s.vals(r);
                if s.env[r] == Iv::full(1) && s.set[r].is_none() {
                    return None;
                }
                out.extend(vals.values().map(|x| x as u8));
            }
        }
    }
    Some(out)
}

/// `base` with each register of `idx` at its digit of `k` in the mixed radix of their
/// value lists: the `k`th of every combination of their values.
pub(super) fn index_env(
    mut env: crate::analysis::Env,
    idx: &[(usize, Vec<u8>)],
    mut k: usize,
) -> crate::analysis::Env {
    for (r, xs) in idx {
        env[*r] = Iv::exact(xs[k % xs.len()] as u32);
        k /= xs.len();
    }
    env
}

/// The address the one data load of opcode `op` at `pc` reads with index register `r`
/// ([`NOREG`]: none) holding `x`, when that fixes it.
pub(crate) fn load_addr(code: &Code, pc: u16, op: u8, r: u8, x: u8) -> Option<u16> {
    let t = Template::of(op);
    let b = operand_bytes(code.img, code.cells, pc, t.len);
    let set = (r != NOREG).then_some((r as usize, Iv::exact(x as u32)));
    let acc = indexed(t, b, set);
    let [l] = acc.iter().filter(|a| !a.dummy).collect::<Vec<_>>()[..] else {
        return None;
    };
    l.addr.value().map(|a| a as u16)
}

/// The pointer bytes of a `JMP (ind)` with a constant operand at `pc` (the high byte from the
/// pointer's own page).
pub(crate) fn pointer(code: &Code, pc: u16) -> Option<(u16, u16)> {
    let [Some(lo), Some(hi)] = operand_bytes(code.img, code.cells, pc, 3) else {
        return None;
    };
    let w = u16::from_le_bytes([lo, hi]);
    Some((w, di_pcode::ind_hi(w)))
}

/// The hull of the pointer bytes of a `JMP (w)`.
pub(crate) fn ind_iv(w: u16) -> Iv {
    let h = di_pcode::ind_hi(w);
    Iv {
        lo: w.min(h) as u32,
        hi: w.max(h) as u32,
    }
}

/// How many operand bytes give the target of `f` when they are cells: a `JMP`/`JSR`'s two,
/// a branch's offset, else none.
pub(crate) fn operand_len(f: &Flow) -> u16 {
    match f {
        Flow::Jmp(Tg::Calc(_)) | Flow::Jsr { t: Tg::Calc(_), .. } => 2,
        Flow::Br { t: Tg::Calc(_), .. } => 1,
        _ => 0,
    }
}

/// The operand bytes giving the target of the instruction at `pc` ([`operand_len`]).
pub(crate) fn target_operands(vs: &[Var], pc: u16) -> impl Iterator<Item = u16> {
    let n = vs.iter().map(|v| operand_len(&v.flow)).max().unwrap_or(0);
    (1..=n).map(move |i| pc.wrapping_add(i))
}

/// The bytes whose contents the analysis tracks: the pointers of `JMP (ind)`s and of
/// `(zp),Y` accesses, the cell operand bytes of instructions, the bytes outside `dev` both
/// loaded and stored at a constant address, and the canonical device registers whose values
/// reads depend on that a store at a constant address writes.
pub(crate) fn vectors(
    img: &[u8; 0x10000],
    cells: &FixedBitSet,
    vars: &FxHashMap<u16, Vec<Var>>,
    dev: &FixedBitSet,
    devices: &crate::dev::Devices,
) -> Vec<u16> {
    let none = crate::dev::Devices::default();
    let ran = crate::once::Ran::default();
    let known = FxHashMap::default();
    let code = Code::new(img, cells, &known, &none, &ran);
    let mut v: Vec<u16> = vars
        .iter()
        .filter(|(_, vs)| vs.iter().any(|v| matches!(v.flow, Flow::JmpInd(_))))
        .filter_map(|(&pc, _)| pointer(&code, pc))
        .flat_map(|(lo, hi)| [lo, hi])
        .collect();
    v.extend(vars.iter().flat_map(|(&pc, vs)| target_operands(vs, pc)));
    let mut acc = Vec::new();
    let (mut loads, mut stores) = (FixedBitSet::with_capacity(0x10000), FixedBitSet::new());
    stores.grow(0x10000);
    for (&pc, vs) in vars {
        for var in vs {
            let t = Template::of(var.op);
            let mut env = TOP_ENV;
            acc.clear();
            let b = operand_bytes(img, cells, pc, t.len);
            v.extend(
                (0..t.len as u16 - 1)
                    .filter(|&i| b[i as usize].is_none())
                    .map(|i| pc + i + 1),
            );
            absint(t.ops(), b, &mut env, &mut acc);
            if let Some(q) = zpy(var.op, b) {
                v.extend([q as u16, q.wrapping_add(1) as u16]);
            }
            for a in &acc {
                if let Some(m) = a.addr.value().filter(|_| !a.dummy) {
                    if a.store { &mut stores } else { &mut loads }.insert(m as usize);
                }
            }
        }
    }
    let held: FxHashSet<u16> = devices.held().collect();
    v.extend(
        (stores.ones())
            .filter_map(|a| devices.canon(a as u16))
            .filter(|c| held.contains(c)),
    );
    loads.intersect_with(&stores);
    loads.difference_with(dev);
    v.extend(loads.ones().map(|a| a as u16));
    v.sort_unstable();
    v.dedup();
    v
}
