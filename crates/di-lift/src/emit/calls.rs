//! Call emission for subroutines and interrupt handlers.

use super::{Em, Ret, NONE};
use crate::analysis::{Iv, PAGE1_IV as PAGE1};
use crate::encoding::CALL;
use crate::func::{Key, H};
use crate::ir::{k, mem, r1, KREG, OPHI, OPLO, XREG};
use crate::why::{Kind, Why};
use di_pcode::{reg as R, Opc, Vn};

impl<'a> Em<'a, '_> {
    /// A `CALL` of `fs[0]`, or with `tv` a `BRANCHIND` on `tv` to a `CALL` of each of `fs`
    /// (every target when the jump is resolved from the code), entered in configuration `c`
    /// and returning as `back` says.
    pub(super) fn call(
        &mut self,
        fs: &[u16],
        tv: Option<Vn>,
        back: Ret,
        c: u8,
        mut chk: Vec<(Vn, Why)>,
        (cyc, maxpen): (u32, u32),
    ) {
        let Ret { ret, to, port } = back;
        let ra = ret.wrapping_sub(CALL.bias) as u32;
        // In an instance function the return address is the current copy's.
        let (rav, rlo, rhi) = match self.mem.clone() {
            Some((rep, _, _)) => {
                let w = self.here(rep as u32 + u32::from(CALL.saved), 2);
                let lo = self.op(Opc::Copy, 1, w, NONE);
                let hi = self.op(Opc::IntRight, 2, w, k(8, 1));
                let hi = self.op(Opc::Copy, 1, hi, NONE);
                (w, lo, hi)
            }
            None => (k(ra, 2), k(ra & 0xff, 1), k(ra >> 8, 1)),
        };
        let fis: Vec<u32> = fs.iter().map(|f| self.sh.fidx[&(*f, c)]).collect();
        let cont = fis.iter().all(|&fi| self.sh.cont.contains(fi as usize));
        let above = !cont && fis.iter().any(|&fi| self.sh.above.contains(fi as usize));
        if cont {
            self.emit(Opc::Copy, r1(OPLO), rlo, NONE, 0);
            self.emit(Opc::Copy, r1(OPHI), rhi, NONE, 0);
        }
        if self.sh.private {
            let kept = self.sh.shadow || above;
            let bytes: &[Vn] = if kept { &[rhi, rlo] } else { &[] };
            for &b in bytes {
                self.store_stack(b);
                self.emit(Opc::IntSub, r1(R::SP), r1(R::SP), k(1, 1), 0);
            }
            if !kept {
                self.emit(
                    Opc::IntSub,
                    r1(R::SP),
                    r1(R::SP),
                    k(CALL.bytes.into(), 1),
                    0,
                );
            }
        } else {
            self.push(rhi, &mut chk);
            self.push(rlo, &mut chk);
        }
        self.account(cyc, maxpen);
        self.check(chk, tv.unwrap_or(k(fs[0] as u32, 2)));
        self.flush();
        let rb = self.new_block(ret);
        match tv {
            None => {
                self.emit(Opc::Call, NONE, rav, NONE, fis[0]);
                self.emit(Opc::Branch, NONE, NONE, NONE, rb);
            }
            Some(tv) => {
                let pc = self.f.blocks[self.cur].pc;
                let t: Vec<(u16, u32)> = fs.iter().map(|&f| (f, self.new_block(pc))).collect();
                let (tv, i) = self
                    .selected_call(self.ipc, &t)
                    .unwrap_or_else(|| (tv, self.push_table(t.clone(), self.sh.g.closed_at(pc))));
                self.emit(Opc::BranchInd, NONE, tv, NONE, i);
                for ((_, b), &fi) in t.iter().zip(&fis) {
                    self.cur = *b as usize;
                    self.emit(Opc::Call, NONE, rav, NONE, fi);
                    self.emit(Opc::Branch, NONE, NONE, NONE, rb);
                }
            }
        }
        self.cur = rb as usize;
        // The address the callee returned through: its own, checked when its calls may store
        // into page 1, or (past inline arguments) a computed jump to where it points.
        let pulled = |em: &mut Self| {
            let s1 = em.op(Opc::IntSub, 1, r1(R::SP), k(1, 1));
            let a = em.zext(s1, 2);
            let a = em.op(Opc::IntOr, 2, a, k(PAGE1.lo, 2));
            let lo = em.load(a, PAGE1, mem::STACK);
            let a = em.sp_addr();
            let hi = em.load(a, PAGE1, mem::STACK);
            em.word(lo, hi)
        };
        // A continuation function hands back the address its return pulled.
        if cont || to != ret && !port {
            let w = match cont {
                true => self.word(r1(OPLO), r1(OPHI)),
                false => pulled(self),
            };
            self.touch_ret(w, Iv::full(2));
            let t = self.op(Opc::IntAdd, 2, w, k(CALL.bias.into(), 2));
            let tb = self.table(&[to], false);
            self.emit(Opc::BranchInd, NONE, t, NONE, tb);
            return;
        }
        if above
            || fis
                .iter()
                .any(|&fi| self.sh.ret_guard.contains(fi as usize))
        {
            let w = pulled(self);
            let bad = self.op(Opc::IntNotEqual, 1, w, rav);
            let why = Why {
                ok: match self.mem.is_some() {
                    true => Vec::new(),
                    false => vec![(ra, ra)],
                },
                ..Why::new(Kind::Return, self.ipc)
            };
            self.side_exit(bad, false, |em| {
                em.touch_ret(w, Iv::full(2));
                let t = em.op(Opc::IntAdd, 2, w, k(CALL.bias.into(), 2));
                em.deopt(t, vec![why]);
            });
        }
        let riv = match self.mem.is_some() {
            true => Iv::full(2),
            false => Iv::exact(ra),
        };
        self.touch_ret(rav, riv);
        if port {
            let keys = self.succ.to_vec();
            self.bank_dispatch(to, &keys);
        } else {
            let b = self.to(to);
            self.emit(Opc::Branch, NONE, NONE, NONE, b);
        }
    }
    /// `BRK` as a call of its handler `f`, continuing at `ret`: its address and the status
    /// pushed (the caller's pushes, which a deopt writes), I set, the handler called at that SP
    /// with no return address of its own; after the handler's `RTI` the flags restored from the
    /// status pushed and, where the handler may store into page 1, the address it returned
    /// through checked.
    pub(super) fn brk_call(
        &mut self,
        f: u16,
        ret: u16,
        mut chk: Vec<(Vn, Why)>,
        (cyc, maxpen): (u32, u32),
    ) {
        let mut p = k(di_pcode::Cpu::default().status(true).into(), 1);
        for (r, b) in R::STATUS_BITS {
            let sh = self.op(Opc::IntLeft, 1, r1(r), k(b.into(), 1));
            p = self.op(Opc::IntOr, 1, p, sh);
        }
        let h0 = self.h;
        for b in [k(ret as u32 >> 8, 1), k(ret as u32 & 0xff, 1), p] {
            self.push(b, &mut chk);
        }
        self.emit(Opc::Copy, r1(R::I), k(1, 1), NONE, 0);
        self.account(cyc, maxpen);
        self.check(chk, k(f as u32, 2));
        self.flush();
        let fi = self.sh.fidx[&(f, self.sh.g.cfg[&f])];
        let rb = self.new_block(ret);
        self.emit(Opc::Call, NONE, k(0, 2), k(1, 1), fi);
        self.emit(Opc::Branch, NONE, NONE, NONE, rb);
        self.cur = rb as usize;
        self.h = h0;
        let at = |em: &mut Self, d: u32| {
            let a = em.op(Opc::IntSub, 1, r1(R::SP), k(d, 1));
            let a = em.zext(a, 2);
            em.op(Opc::IntOr, 2, a, k(PAGE1.lo, 2))
        };
        if self.sh.ret_guard.contains(fi as usize) {
            let a = at(self, 1);
            let l = self.load(a, PAGE1, mem::STACK);
            let a = self.sp_addr();
            let h = self.load(a, PAGE1, mem::STACK);
            let w = self.word(l, h);
            let bad = self.op(Opc::IntNotEqual, 1, w, k(ret as u32, 2));
            let why = Why {
                ok: vec![(ret as u32, ret as u32)],
                ..Why::new(Kind::Return, self.ipc)
            };
            self.side_exit(bad, false, |em| em.deopt(w, vec![why]));
        }
        let pv = match h0.and_then(|h| self.slot(h - 2)) {
            Some(s) => self.op(Opc::Copy, 1, s, NONE),
            None => {
                let a = at(self, 2);
                self.load(a, PAGE1, mem::STACK)
            }
        };
        for (r, b) in R::STATUS_BITS {
            let v = self.op(Opc::IntRight, 1, pv, k(b.into(), 1));
            self.emit(Opc::IntAnd, r1(r), v, k(1, 1), 0);
        }
        let b = self.to(ret);
        self.emit(Opc::Branch, NONE, NONE, NONE, b);
    }
    /// A tail call of `key`'s function: a `CALL` at the entry SP (no return address; the
    /// callee's `RETURN` pulls this function's), then this function's return at the height the
    /// callee left SP: a `RETURN`, or an outermost plan's exit through the address its caller
    /// pushed.
    pub(super) fn tail_call(&mut self, key: Key) {
        let (nh, nc, h) = (self.nh, self.nc, self.h);
        (self.nh, self.nc) = (H::Known(0), key.2);
        let fi = self.sh.fidx[&(key.0, key.2)];
        self.flush();
        let rb = self.new_block(key.0);
        self.emit(Opc::Call, NONE, k(0, 2), k(1, 1), fi);
        self.emit(Opc::Branch, NONE, NONE, NONE, rb);
        self.cur = rb as usize;
        if self.plan.top {
            self.h = self.promote.then_some(2);
            let hi = self.sp_addr();
            let hi = self.load(hi, PAGE1, mem::STACK);
            let lo = self.op(Opc::IntSub, 1, r1(R::SP), k(1, 1));
            let lo = self.zext(lo, 2);
            let lo = self.op(Opc::IntOr, 2, lo, k(PAGE1.lo, 2));
            let lo = self.load(lo, PAGE1, mem::STACK);
            let tgt = self.word(lo, hi);
            if !self.host_return() {
                self.touch(tgt, NONE, Iv::full(2));
            }
            let tgt = self.op(Opc::IntAdd, 2, tgt, k(CALL.bias.into(), 2));
            self.emit(Opc::Return, NONE, tgt, NONE, 0);
        } else {
            self.emit(Opc::Return, NONE, NONE, NONE, 0);
        }
        (self.nh, self.nc, self.h) = (nh, nc, h);
    }
    /// A call of an instance function for copy `c.k` entered at `pc`, at the caller's SP (no
    /// return address) and the call alone naming `pc` as its site, then the node of the exit
    /// it left by.
    pub(super) fn inst_call(&mut self, c: &crate::func::Icall, pc: u16) {
        let fi = self.sh.ifidx[c.class as usize];
        self.flush();
        self.emit(Opc::Copy, r1(KREG), k(c.k as u32, 1), NONE, 0);
        let rb = self.new_block(c.exits[0].0);
        let ipc = std::mem::replace(&mut self.ipc, pc);
        self.emit(Opc::Call, NONE, k(0, 2), k(1, 1), fi);
        self.ipc = ipc;
        self.emit(Opc::Branch, NONE, NONE, NONE, rb);
        self.cur = rb as usize;
        let (last, rest) = c.exits.split_last().unwrap();
        for (j, &x) in rest.iter().enumerate() {
            let hit = self.op(Opc::IntEqual, 1, r1(XREG), k(j as u32, 1));
            let b = self.block(x);
            self.emit(Opc::CBranch, NONE, hit, NONE, b);
        }
        let b = self.block(*last);
        self.emit(Opc::Branch, NONE, NONE, NONE, b);
    }
}
