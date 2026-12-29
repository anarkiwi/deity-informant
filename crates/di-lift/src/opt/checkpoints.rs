//! Cycle budgets, stack offsets and continuation state at checkpoints.

use super::liveness::live;
use super::Ctx;
use crate::ir::{r1, reg, Block, Function, LOp, E, NREG};
use di_pcode::{reg as R, Opc, Space, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashSet;

/// Replace each side exit's continuation by the registers it reads in the emitted code, where
/// its uses are those of the instructions the reference resumes with after the deopt, and the
/// registers its condition reads: the continuation may take them to be what the exit tests
/// they are not.
pub(super) fn pin_resume(f: &mut Function, cx: &Ctx, fi: usize) {
    if cx.cycles || f.blocks.iter().all(|b| b.resume.is_none()) {
        return;
    }
    let live_in = live(f, cx, fi).solve(&mut |_, _| {});
    let mut tested = vec![0u32; f.blocks.len()];
    for b in &f.blocks {
        for (i, op) in b.ops.iter().enumerate() {
            if op.opc == Opc::CBranch && f.blocks[op.aux as usize].resume.is_some() {
                tested[op.aux as usize] |= guard_regs(&b.ops[..i], op.ins[0]);
            }
        }
    }
    for (b, t) in f.blocks.iter_mut().zip(tested) {
        if let Some(r) = b.resume.take() {
            let mut l = live_in[r as usize].clone();
            if let Some(s) = b.replay.take() {
                l.union_with(&live_in[s as usize]);
            }
            b.resume_live = Some((0..NREG).fold(t, |m, i| m | (l.contains(i) as u32) << i));
        }
    }
}

/// The machine registers (bits below `NREG`) value `c` after `ops` is computed from, through
/// the temporaries they define.
fn guard_regs(ops: &[LOp], c: Vn) -> u32 {
    let mut temps: FxHashSet<u32> = FxHashSet::default();
    let mut regs = 0u32;
    let mut need = |v: Vn, temps: &mut FxHashSet<u32>| match v.space() {
        Space::Reg if (v.off() as usize) < NREG => regs |= 1 << v.off(),
        Space::Unique => {
            temps.insert(v.off());
        }
        _ => {}
    };
    need(c, &mut temps);
    for op in ops.iter().rev() {
        if op.out.space() == Space::Unique && temps.remove(&op.out.off()) {
            for &v in op.inputs() {
                need(v, &mut temps);
            }
        }
    }
    regs
}

/// Index of a register or temporary in liveness sets of a function with `nregs` registers.
pub(super) fn lidx(v: Vn, nregs: usize) -> Option<usize> {
    match v.space() {
        Space::Reg => Some(v.off() as usize),
        Space::Unique => Some(nregs + v.off() as usize),
        _ => None,
    }
}

/// Net SP change of a block and the lowest SP change within it; `depth(f)` is how far a
/// `CALL` of function `f` may grow the stack beyond its return address without checking.
pub fn sp_effect(b: &Block, mut depth: impl FnMut(u32) -> u32) -> (i32, i32) {
    let (mut net, mut low) = (0i32, 0i32);
    for op in &b.ops {
        if op.opc == Opc::Call {
            low = low.min(net - depth(op.aux) as i32);
        }
        net = sp_rel(op, net).unwrap_or(0);
        low = low.min(net);
    }
    (net, low)
}

/// SP offset `h` after `op` (a `CALL` returns with SP 2 above its call); `None` when `op`
/// sets SP to a value not relative to it.
fn sp_rel(op: &LOp, h: i32) -> Option<i32> {
    if op.opc == Opc::Call {
        return Some(h + 2);
    }
    if op.out != r1(R::SP) {
        return Some(h);
    }
    let c = op.ins[1].off() as i32;
    let c = if c < 0x80 { c } else { c - 0x100 };
    match op.opc {
        _ if op.ins[0] != op.out || op.ins[1].space() != Space::Const => None,
        Opc::IntAdd => Some(h + c),
        Opc::IntSub => Some(h - c),
        _ => None,
    }
}

/// SP offset after `op` relative to the function entry, `None` while unknown: an SP-setting
/// op makes it unknown, except `SP = E + c` (an outermost function's SP dispatch), which
/// makes it `c + 2`.
pub(super) fn sp_abs(op: &LOp, h: Option<i32>) -> Option<i32> {
    if op.out == r1(R::SP) && op.ins[0] == reg(E, 2) && op.ins[1].space() == Space::Const {
        return Some(op.ins[1].off() as i16 as i32 + 2);
    }
    h.and_then(|h| sp_rel(op, h))
}

/// The ops that transfer to each block, the entry's call one: two branches of one block to
/// another leave it at different places.
pub(super) fn preds(f: &Function) -> Vec<u32> {
    let mut p = vec![0u32; f.blocks.len()];
    p[0] += 1;
    for op in f.blocks.iter().flat_map(|b| &b.ops) {
        let mut s: Vec<u32> = op.succs(&f.tables).collect();
        s.sort_unstable();
        s.dedup();
        for x in s {
            p[x as usize] += 1;
        }
    }
    p
}

/// Targets of the back edges of a depth-first search from the entry: every cycle of the CFG
/// (through `BRANCHIND` tables too) contains one.
pub fn loop_heads(f: &Function) -> FixedBitSet {
    let mut heads = FixedBitSet::with_capacity(f.blocks.len());
    let mut state = vec![0u8; f.blocks.len()];
    let mut stack: Vec<(u32, Vec<u32>)> = vec![(0, f.blocks[0].succs(&f.tables).collect())];
    state[0] = 1;
    while let Some((_, succ)) = stack.last_mut() {
        if let Some(s) = succ.pop() {
            match state[s as usize] {
                0 => {
                    state[s as usize] = 1;
                    let ss = f.blocks[s as usize].succs(&f.tables).collect();
                    stack.push((s, ss));
                }
                1 => heads.insert(s as usize),
                _ => {}
            }
        } else {
            let (b, _) = stack.pop().unwrap();
            state[b as usize] = 2;
        }
    }
    heads
}

/// Blocks where the executor's iteration budget (without cycles) is spent: loop heads and
/// the entry of a recursive function. They need not be checkpoints: an exhausted budget ends
/// the call without handing its state to the reference.
pub fn budget_points(f: &Function) -> FixedBitSet {
    let mut b = loop_heads(f);
    b.set(0, f.recursive);
    b
}

/// Blocks where the executor checks the stack depth (and with cycles, the cycle budget), so
/// all registers must be architectural. With cycles: the entry, `CALL` returns, loop heads
/// and blocks after SP-setting instructions. Without: the entry of an outermost or recursive
/// function, blocks after SP-setting instructions, and blocks reached at different SP
/// offsets from the others (each conflict adds a checkpoint, so that loop ends).
pub fn checkpoints(f: &Function, cycles: bool) -> FixedBitSet {
    let mut cp = FixedBitSet::with_capacity(f.blocks.len());
    for (i, b) in f.blocks.iter().enumerate() {
        cp.set(i, b.check);
    }
    if !cycles {
        if f.top || f.recursive {
            cp.insert(0);
        }
        let net: Vec<i32> = f.blocks.iter().map(|b| sp_effect(b, |_| 0).0).collect();
        let (start, to) = csr(f);
        let mut off = vec![None; f.blocks.len()];
        while let Some(s) = sp_conflict(&start, &to, &cp, &net, &mut off) {
            cp.insert(s);
        }
        return cp;
    }
    cp.insert(0);
    cp.union_with(&loop_heads(f));
    for b in &f.blocks {
        if let Some(r) = b.call_return() {
            cp.insert(r as usize);
        }
    }
    cp
}

/// The successors of every block as a compressed adjacency list: block `b`'s are
/// `to[start[b]..start[b + 1]]`.
fn csr(f: &Function) -> (Vec<usize>, Vec<u32>) {
    let mut start = Vec::with_capacity(f.blocks.len() + 1);
    let mut to = Vec::new();
    for b in &f.blocks {
        start.push(to.len());
        to.extend(b.succs(&f.tables));
    }
    start.push(to.len());
    (start, to)
}

/// SP offset of every block relative to the checkpoint (or entry) it is reached from without
/// crossing another; the first block reached at two offsets. `off` is scratch.
fn sp_conflict(
    start: &[usize],
    to: &[u32],
    cp: &FixedBitSet,
    net: &[i32],
    off: &mut [Option<i32>],
) -> Option<usize> {
    off.fill(None);
    let mut work: Vec<usize> = cp.ones().chain([0]).collect();
    for &r in &work {
        off[r] = Some(0);
    }
    while let Some(b) = work.pop() {
        let o = off[b].unwrap() + net[b];
        for &s in &to[start[b]..start[b + 1]] {
            let s = s as usize;
            if cp.contains(s) {
                continue;
            }
            match off[s] {
                None => {
                    off[s] = Some(o);
                    work.push(s);
                }
                Some(x) if x != o => return Some(s),
                _ => {}
            }
        }
    }
    None
}

/// SP offset of each block reachable from `root` without crossing a checkpoint, relative to
/// `root` (offsets are consistent once [`checkpoints`] holds).
pub fn sp_offsets(f: &Function, cp: &FixedBitSet, root: usize) -> Vec<(usize, i32)> {
    let mut seen = FixedBitSet::with_capacity(f.blocks.len());
    let mut out = vec![(root, 0)];
    seen.insert(root);
    let mut i = 0;
    while i < out.len() {
        let (b, o) = out[i];
        let o = o + sp_effect(&f.blocks[b], |_| 0).0;
        for s in f.blocks[b].succs(&f.tables) {
            let s = s as usize;
            if !cp.contains(s) && !seen.put(s) {
                out.push((s, o));
            }
        }
        i += 1;
    }
    out
}
