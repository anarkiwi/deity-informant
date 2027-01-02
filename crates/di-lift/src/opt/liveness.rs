//! Register and stack liveness, dead-code elimination and call summaries.

use super::checkpoints::{checkpoints, lidx, sp_abs};
use super::numbering::roots;
use super::{Ctx, Summary};
use crate::ir::{Function, LOp, ALL_REGS, CY, NREG};
use di_pcode::{reg as R, Opc, Space, Vn};
use fixedbitset::FixedBitSet;

/// Per-function liveness over registers, promoted stack slots and temporaries.
pub(super) struct Live<'a> {
    f: &'a Function,
    cx: &'a Ctx<'a>,
    fi: usize,
    nregs: usize,
    cps: FixedBitSet,
    /// Stack height at each block's start (functions with stack slots, whose heights are
    /// static between SP-setting ops), `None` while unknown.
    hin: Vec<Option<i32>>,
}

impl Live<'_> {
    fn regs(live: &mut FixedBitSet, m: u32) {
        for i in 0..NREG {
            if m >> i & 1 != 0 {
                live.insert(i);
            }
        }
    }
    /// Everything a deopt at height `h` hands over: all registers and the stack slots pushed
    /// above it (every slot when `h` is unknown).
    fn all(&self, live: &mut FixedBitSet, h: Option<i32>) {
        live.insert_range(0..NREG);
        self.slots(live, h);
    }
    /// What a deopt whose continuation is lifted hands over: what `reads` marks, SP (which
    /// locates the stack bytes handed over) and the stack slots pushed above `h`.
    fn soft(&self, live: &mut FixedBitSet, h: Option<i32>, reads: impl FnOnce(&mut FixedBitSet)) {
        reads(live);
        live.insert(R::SP);
        self.slots(live, h);
    }
    /// The stack slots pushed above `h` (every slot when `h` is unknown) and a continuation
    /// function's return address, which a deopt writes as its frame's.
    fn slots(&self, live: &mut FixedBitSet, h: Option<i32>) {
        let n = self.f.cont.unwrap_or(self.f.nslots) as i32;
        let d = h.map_or(n, |h| (-h).clamp(0, n));
        live.insert_range(NREG..NREG + d as usize);
        if let Some(c) = self.f.cont {
            live.insert_range(NREG + c as usize..NREG + c as usize + 2);
        }
    }
    /// Backward over block `b` from `live` (its live-out); which ops to keep, calling `call`
    /// with each `CALL`'s callee and registers live after it.
    fn transfer(
        &self,
        b: usize,
        live: &mut FixedBitSet,
        live_in: &[FixedBitSet],
        call: &mut dyn FnMut(u32, u32),
    ) -> Vec<bool> {
        self.transfer_ops(b, &self.f.blocks[b].ops, live, live_in, call)
    }
    /// [`Self::transfer`] of block `b` with `ops` in place of its own.
    fn transfer_ops(
        &self,
        b: usize,
        ops: &[LOp],
        live: &mut FixedBitSet,
        live_in: &[FixedBitSet],
        call: &mut dyn FnMut(u32, u32),
    ) -> Vec<bool> {
        let blk = &self.f.blocks[b];
        let mut keep = vec![true; ops.len()];
        let mut hs = Vec::with_capacity(ops.len());
        let mut h = self.hin[b];
        for op in ops {
            hs.push(h);
            h = sp_abs(op, h);
        }
        for (i, op) in ops.iter().enumerate().rev() {
            let h = hs[i];
            match op.opc {
                Opc::Call => {
                    let s = self.cx.sum(op.aux);
                    let after = (0..NREG).fold(0u32, |m, r| m | (live.contains(r) as u32) << r);
                    call(op.aux, after);
                    for r in 0..NREG {
                        if s.mustdef >> r & 1 != 0 {
                            live.remove(r);
                        }
                    }
                    Self::regs(live, s.uses);
                    self.slots(live, h.map(|h| h + 2));
                }
                Opc::Return if !self.f.top => {
                    live.clear();
                    Self::regs(live, self.cx.sum(self.fi as u32).liveout);
                }
                Opc::Return | Opc::BranchInd => self.all(live, h),
                _ if op.is_deopt() => match (blk.resume_live, blk.resume) {
                    _ if self.cx.cycles => self.all(live, h),
                    (Some(m), _) => self.soft(live, h, |l| Self::regs(l, m)),
                    (None, Some(r)) => self.soft(live, h, |l| l.union_with(&live_in[r as usize])),
                    (None, None) => self.all(live, h),
                },
                _ => {}
            }
            if let Some(o) = lidx(op.out, self.nregs) {
                if !op.effectful() && !live.contains(o) {
                    keep[i] = false;
                    continue;
                }
                live.remove(o);
            }
            for v in op.inputs() {
                if let Some(x) = lidx(*v, self.nregs) {
                    live.insert(x);
                }
            }
            if op.volatile() && self.cx.cycles {
                live.insert(CY as usize);
            }
        }
        if self.cps.contains(b) {
            self.all(live, self.hin[b]);
        }
        keep
    }
    fn live_out(&self, b: usize, live_in: &[FixedBitSet]) -> FixedBitSet {
        let mut live = FixedBitSet::with_capacity(self.nregs + self.f.ntemps as usize);
        for s in self.f.blocks[b].succs(&self.f.tables) {
            live.union_with(&live_in[s as usize]);
        }
        live
    }
    /// Live-in per block, to a least fixpoint: the transfer is monotone over finite sets.
    pub(super) fn solve(&self, call: &mut dyn FnMut(u32, u32)) -> Vec<FixedBitSet> {
        let n = self.f.blocks.len();
        let mut remaining = n * (self.nregs + self.f.ntemps as usize + 1);
        let mut live_in = vec![FixedBitSet::new(); n];
        loop {
            let mut changed = false;
            for b in (0..n).rev() {
                let mut live = self.live_out(b, &live_in);
                self.transfer(b, &mut live, &live_in, &mut |_, _| {});
                if live != live_in[b] {
                    assert!(
                        remaining > 0,
                        "liveness did not settle at {:#06x}",
                        self.f.blocks[b].pc
                    );
                    remaining -= 1;
                    live_in[b] = live;
                    changed = true;
                }
            }
            if !changed {
                break;
            }
        }
        for b in 0..n {
            let mut live = self.live_out(b, &live_in);
            self.transfer(b, &mut live, &live_in, call);
        }
        live_in
    }
}

pub(super) fn live<'a>(f: &'a Function, cx: &'a Ctx<'a>, fi: usize) -> Live<'a> {
    let mut hin = vec![Some(0); f.blocks.len()];
    if f.nslots > 0 {
        let mut seen = FixedBitSet::with_capacity(f.blocks.len());
        let mut work = vec![0usize];
        seen.insert(0);
        while let Some(b) = work.pop() {
            let mut h = hin[b];
            for op in &f.blocks[b].ops {
                h = sp_abs(op, h);
                let ts: &[u32] = match op.opc {
                    Opc::Branch | Opc::CBranch => std::slice::from_ref(&op.aux),
                    _ => &[],
                };
                let tab = (op.opc == Opc::BranchInd).then(|| &f.tables[op.aux as usize]);
                for t in ts
                    .iter()
                    .copied()
                    .chain(tab.into_iter().flatten().map(|e| e.1))
                {
                    if !seen.put(t as usize) {
                        hin[t as usize] = h;
                        work.push(t as usize);
                    }
                }
            }
        }
    }
    Live {
        f,
        cx,
        fi,
        nregs: f.nregs(),
        cps: checkpoints(f, cx.cycles),
        hin,
    }
}

/// Sink each register `COPY` that some path from its block leaves dead (the register written
/// before it is read, as past a side exit that alone reads it) to the start of the extended
/// basic block descendants where the register is next read: the register keeps its value on
/// the other paths, so value numbering can forward through it what it held. No block between
/// runs a `CALL`, return, computed jump or deopt, none reads or writes the copy's source or
/// register, and no descendant the register is live into is a checkpoint or has another
/// predecessor. Per liveness
/// solution at most one copy of each register moves, and none into or out of a block another
/// moved one leaves or enters; whether any moved.
pub(super) fn sink(f: &mut Function, cx: &Ctx, fi: usize) -> bool {
    let root = roots(f);
    let mut remaining = f.blocks.len() * f.nregs();
    let mut moved = false;
    loop {
        let (live_in, cps) = {
            let lv = live(f, cx, fi);
            (lv.solve(&mut |_, _| {}), lv.cps)
        };
        let nregs = f.nregs();
        let blocks = &f.blocks;
        let touches = |op: &LOp, r: Vn, src: Vn| {
            matches!(op.opc, Opc::Call | Opc::Return | Opc::BranchInd)
                || op.is_deopt()
                || op.volatile() && cx.cycles
                || op.out == r
                || op.out == src && src.space() != Space::Const
                || op.inputs().contains(&r)
        };
        let mut done = FixedBitSet::with_capacity(nregs);
        let mut busy = FixedBitSet::with_capacity(blocks.len());
        let mut moves: Vec<(usize, usize, Vec<u32>)> = Vec::new();
        for (b, blk) in blocks.iter().enumerate() {
            if busy.contains(b) {
                continue;
            }
            for (i, op) in blk.ops.iter().enumerate() {
                let (r, src) = (op.out, op.ins[0]);
                if op.opc != Opc::Copy || r.space() != Space::Reg || done.contains(r.off() as usize)
                {
                    continue;
                }
                if blk.ops[i + 1..].iter().any(|o| touches(o, r, src)) {
                    continue;
                }
                let x = lidx(r, nregs).unwrap();
                let (mut to, mut dead) = (Vec::new(), false);
                let mut work: Vec<u32> = blk.succs(&f.tables).collect();
                let mut ok = true;
                while let Some(s) = work.pop() {
                    let su = s as usize;
                    if !live_in[su].contains(x) {
                        dead = true;
                    } else if root.contains(su) || cps.contains(su) {
                        ok = false;
                        break;
                    } else if blocks[su].ops.iter().any(|o| touches(o, r, src)) {
                        to.push(s);
                    } else {
                        work.extend(blocks[su].succs(&f.tables));
                    }
                }
                if ok && dead && to.iter().all(|&t| !busy.contains(t as usize)) {
                    done.insert(r.off() as usize);
                    busy.insert(b);
                    busy.extend(to.iter().map(|&t| t as usize));
                    moves.push((b, i, to));
                    break;
                }
            }
        }
        if moves.is_empty() {
            return moved;
        }
        moved = true;
        for (b, i, to) in moves {
            let op = f.blocks[b].ops.remove(i);
            assert!(
                remaining > 0,
                "copy sinking did not settle at {:#06x}",
                op.pc
            );
            remaining -= 1;
            for t in to {
                f.blocks[t as usize].ops.insert(0, op);
            }
        }
    }
}

/// Remove ops whose results are never used, by liveness.
pub(super) fn dce(f: &mut Function, cx: &Ctx, fi: usize) {
    let keeps: Vec<Vec<bool>> = {
        let lv = live(f, cx, fi);
        let live_in = lv.solve(&mut |_, _| {});
        (0..f.blocks.len())
            .map(|b| {
                let mut l = lv.live_out(b, &live_in);
                lv.transfer(b, &mut l, &live_in, &mut |_, _| {})
            })
            .collect()
    };
    for (b, keep) in f.blocks.iter_mut().zip(keeps) {
        let mut it = keep.iter();
        b.ops.retain(|_| *it.next().unwrap());
    }
}

/// Register summaries of `fs` (whose `CALL`s index it): may- and must-defined registers by
/// fixpoints over the call graph, then used and live-out registers by a least fixpoint of
/// liveness over all functions together (recursion converges like loops); may-define and
/// the liveness sets only grow and must-define only shrinks over finite masks.
pub fn summarize(fs: &[Function], cx: &Ctx) -> Vec<Summary> {
    let n = fs.len();
    let reg_bit = |v: Vn| -> u32 {
        if v.space() == Space::Reg && (v.off() as usize) < NREG {
            1 << v.off()
        } else {
            0
        }
    };
    let callees: Vec<Vec<u32>> = fs
        .iter()
        .map(|f| {
            f.blocks
                .iter()
                .flat_map(|b| &b.ops)
                .filter(|o| o.opc == Opc::Call)
                .map(|o| o.aux)
                .collect()
        })
        .collect();
    let mut maydef: Vec<u32> = fs
        .iter()
        .map(|f| {
            f.blocks
                .iter()
                .flat_map(|b| &b.ops)
                .fold(0, |m, o| m | reg_bit(o.out))
        })
        .collect();
    let mut remaining = 2 * n * NREG;
    let mut mustdef = vec![ALL_REGS; n];
    loop {
        let mut changed = false;
        for i in 0..n {
            let m = callees[i]
                .iter()
                .fold(maydef[i], |m, &c| m | maydef[c as usize]);
            let d = must_def(&fs[i], &mustdef, &reg_bit);
            if m != maydef[i] || d != mustdef[i] {
                assert!(
                    remaining > 0,
                    "register definitions did not settle at {:#06x}",
                    fs[i].pc
                );
                remaining -= 1;
                changed = true;
            }
            maydef[i] = m;
            mustdef[i] = d;
        }
        if !changed {
            break;
        }
    }
    let mut remaining = 2 * n * NREG;
    let mut sums: Vec<Summary> = (0..n)
        .map(|i| Summary {
            uses: 0,
            mustdef: mustdef[i],
            maydef: maydef[i],
            liveout: if fs[i].top { ALL_REGS } else { 0 },
        })
        .collect();
    loop {
        let mut next = sums.clone();
        {
            let cx2 = Ctx {
                sums: Some(&sums),
                ..*cx
            };
            for (i, f) in fs.iter().enumerate() {
                let lv = live(f, &cx2, i);
                let li = lv.solve(&mut |c, after| next[c as usize].liveout |= after);
                next[i].uses = (0..NREG).fold(0, |m, r| m | (li[0].contains(r) as u32) << r);
            }
        }
        let Some(changed) = next.iter().zip(&sums).position(|(a, b)| a != b) else {
            return sums;
        };
        assert!(
            remaining > 0,
            "call liveness did not settle at {:#06x}",
            fs[changed].pc
        );
        remaining -= 1;
        sums = next;
    }
}

/// Registers written on every path from `f`'s entry to a `RETURN` (all when none returns),
/// by a decreasing fixpoint of intersections.
fn must_def(f: &Function, mustdef: &[u32], bit: &dyn Fn(Vn) -> u32) -> u32 {
    let n = f.blocks.len();
    let mut remaining = n * NREG;
    let mut inn = vec![ALL_REGS; n];
    inn[0] = 0;
    let mut ret = ALL_REGS;
    loop {
        let mut changed = false;
        let mut meet = |inn: &mut Vec<u32>, t: u32, v: u32| {
            let m = inn[t as usize] & v;
            if m != inn[t as usize] {
                assert!(
                    remaining > 0,
                    "must definitions did not settle at {:#06x}",
                    f.blocks[t as usize].pc
                );
                remaining -= 1;
                changed = true;
            }
            inn[t as usize] = m;
        };
        for b in 0..n {
            let mut cur = inn[b];
            for op in &f.blocks[b].ops {
                cur |= bit(op.out);
                match op.opc {
                    Opc::Call => cur |= mustdef[op.aux as usize],
                    Opc::Branch | Opc::CBranch => meet(&mut inn, op.aux, cur),
                    Opc::BranchInd => {
                        for &(_, t) in &f.tables[op.aux as usize] {
                            meet(&mut inn, t, cur);
                        }
                    }
                    Opc::Return => ret &= cur,
                    _ => {}
                }
            }
        }
        if !changed {
            return ret;
        }
    }
}
