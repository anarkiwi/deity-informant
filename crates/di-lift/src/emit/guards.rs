//! Runtime checks, side exits, cycle accounting and deoptimization.

use super::{Em, NONE};
use crate::analysis::Iv;
use crate::bank::Back;
use crate::func::{Exit, H};
use crate::ir::{cy, k, mem, other, r1, reg, E};
use crate::why::{complement, Why};
use di_pcode::{reg as R, Opc, Space, Template, Vn};

impl<'a> Em<'a, '_> {
    /// Deopt to `pc` before the access at `addr` (interval `iv`) when it lies in `r`.
    pub(super) fn range_guard(&mut self, addr: Vn, iv: Iv, pc: u16, r: Iv) {
        let off = self.op(Opc::IntSub, 2, addr, k(r.lo, 2));
        let hit = self.op(Opc::IntLess, 1, off, k(r.hi - r.lo + 1, 2));
        self.stack_guard(hit, iv, pc, complement(vec![(r.lo, r.hi)], 0xffff));
    }
    /// Whether an access in `iv` may reach a volatile address in the current configuration.
    pub(super) fn reaches(&self, iv: Iv) -> bool {
        self.sh.volatile(iv)
            && self
                .sh
                .bank
                .is_none_or(|m| !matches!(self.backing(m, iv), Some(Back::Ram | Back::Rom)))
    }
    /// A throw-away read of `addr` (interval `iv`) when `pred` holds (none: always), emitted
    /// only where it may reach a volatile address: elsewhere it has no effect.
    pub(super) fn touch(&mut self, addr: Vn, pred: Vn, iv: Iv) {
        let felt = |s: &[u16]| s.iter().any(|&a| iv.meets(a as u32, a as u32 + 1));
        if !self.reaches(iv) || self.sh.sensitive.is_some_and(|s| !felt(s)) {
            return;
        }
        let f = self.store_flags(iv);
        self.emit(Opc::Load, NONE, addr, pred, f | mem::BUS_ONLY);
    }
    /// The entry's return address is still the host's (`Program.call`'s `$0001`, never
    /// volatile) at an exit: nothing but pushes reaches page 1 and none lands above the entry.
    pub(super) fn host_return(&self) -> bool {
        let p = self.plan;
        self.sh.private
            && p.top
            && !p.sets_sp
            && p.nodes.keys().all(|k| matches!(k.1, H::Known(h) if h <= 0))
    }
    pub(super) fn touch_at(&mut self, a: u16, pred: Vn) {
        self.touch(k(a as u32, 2), pred, Iv::exact(a as u32));
    }
    /// The throw-away read of the address an `RTS` pulled (`ra`, interval `iv`), made after
    /// the `RTS` in a caller: with cycles, at the `RTS`'s start cycle.
    pub(super) fn touch_ret(&mut self, ra: Vn, iv: Iv) {
        if !self.reaches(iv) {
            return;
        }
        let rts = Template::of(crate::encoding::RTS).cyc as u32;
        if self.sh.cycles {
            self.emit(Opc::IntSub, cy(), cy(), k(rts, 4), 0);
        }
        self.touch(ra, NONE, iv);
        if self.sh.cycles {
            self.emit(Opc::IntAdd, cy(), cy(), k(rts, 4), 0);
        }
    }
    pub(super) fn vflag(&mut self, iv: Iv) -> u32 {
        if self.sh.volatile(iv) {
            self.flush();
            mem::VOLATILE
        } else {
            0
        }
    }
    /// Add the pending cycles to `CY`.
    pub(super) fn flush(&mut self) {
        if !self.sh.cycles {
            return;
        }
        let (mut c, dy) = std::mem::take(&mut self.pend);
        while c != 0 {
            let part = c.min(0xffff);
            self.emit(Opc::IntAdd, cy(), cy(), k(part, 4), 0);
            c -= part;
        }
        for v in dy {
            self.emit(Opc::IntAdd, cy(), cy(), v, 0);
        }
    }
    pub(super) fn account(&mut self, cyc: u32, maxpen: u32) {
        if !self.sh.cycles {
            return;
        }
        self.pend.0 += cyc;
        self.f.blocks[self.cur].maxcyc += cyc + maxpen;
    }
    /// Leave for the reference at `pc`, the exit standing for `whys`.
    pub(super) fn deopt(&mut self, pc: Vn, whys: Vec<Why>) {
        let pc = match (&self.mem, pc.space()) {
            (Some((rep, len, _)), Space::Const) => {
                let (rep, len, v) = (*rep as u32, *len as u32, pc.off());
                if v == rep || v == rep + len {
                    self.here(v, v - rep)
                } else {
                    pc
                }
            }
            _ => pc,
        };
        let why = self.exit(whys);
        self.emit(Opc::CallOther, NONE, pc, NONE, other::DEOPT);
        self.f.blocks[self.cur].ops.last_mut().unwrap().why = why;
    }
    /// `x | c` (one byte), `c` alone when `x` is [`NONE`].
    pub(super) fn or(&mut self, x: Vn, c: Vn) -> Vn {
        match x.is_none() {
            true => c,
            false => self.op(Opc::IntOr, 1, x, c),
        }
    }
    /// Deopt to `pc`, the exit standing for `whys`, when `cond` holds (a soft exit).
    pub(super) fn guard(&mut self, cond: Vn, pc: u16, whys: Vec<Why>) -> u32 {
        self.side_exit(cond, true, |em| em.deopt(k(pc as u32, 2), whys))
    }
    /// [`Self::guard`] whose exit replays the current instruction.
    pub(super) fn replay_guard(&mut self, cond: Vn, pc: u16, whys: Vec<Why>) {
        let x = self.guard(cond, pc, whys);
        self.f.blocks[x as usize].replay = Some(self.istart);
    }
    /// Leave through a new block when `cond` holds (the block sees the pending cycles), and
    /// continue in a fresh block. A `soft` exit's deopt state is what the continuation would
    /// run from.
    pub(super) fn side_exit(&mut self, cond: Vn, soft: bool, body: impl FnOnce(&mut Self)) -> u32 {
        let pc = self.f.blocks[self.cur].pc;
        let (x, cont) = (self.new_block(pc), self.new_block(pc));
        self.f.blocks[x as usize].resume = soft.then_some(cont);
        self.emit(Opc::CBranch, NONE, cond, NONE, x);
        self.emit(Opc::Branch, NONE, NONE, NONE, cont);
        let pend = self.pend.clone();
        self.cur = x as usize;
        self.flush();
        body(self);
        self.pend = pend;
        self.cur = cont as usize;
        x
    }

    /// Exit to `pc` per `exit`, otherwise continue with `cont`.
    pub(super) fn exit_or(&mut self, exit: Exit, pc: Vn, cont: impl FnOnce(&mut Self)) {
        match exit {
            Exit::Static => {
                self.flush();
                self.emit(Opc::Return, NONE, pc, NONE, 0);
            }
            Exit::Dynamic => {
                self.flush();
                let s = self.zext(r1(R::SP), 2);
                let c = self.op(Opc::IntLessEqual, 1, reg(E, 2), s);
                self.side_exit(c, false, |em| em.emit(Opc::Return, NONE, pc, NONE, 0));
                cont(self);
            }
            Exit::No => {
                self.flush();
                cont(self);
            }
        }
    }
}
