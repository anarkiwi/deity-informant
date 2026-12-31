//! Stack addresses, pushes and pulls.

use super::{Em, NONE};
use crate::analysis::PAGE1_IV as PAGE1;
use crate::ir::{k, mem, other, r1};
use crate::why::{Kind, Why};
use di_pcode::{reg as R, Opc, Vn};

impl<'a> Em<'a, '_> {
    pub(super) fn sp_addr(&mut self) -> Vn {
        let z = self.zext(r1(R::SP), 2);
        self.op(Opc::IntOr, 2, z, k(PAGE1.lo, 2))
    }
    pub(super) fn store_stack(&mut self, v: Vn) -> Vn {
        let a = self.sp_addr();
        let flags = mem::STACK | self.store_flags(PAGE1);
        self.emit(Opc::Store, NONE, a, v, flags);
        a
    }
    pub(super) fn push(&mut self, v: Vn, chk: &mut Vec<(Vn, Why)>) {
        let slot = self.h.and_then(|h| self.slot(h));
        if let Some(s) = slot {
            self.emit(Opc::Copy, s, v, NONE, 0);
        }
        if slot.is_none() || self.sh.shadow {
            let a = self.store_stack(v);
            if self.sh.hits_code(PAGE1) {
                self.n.code_guards += 1;
                let why = Why {
                    addr: Some(PAGE1),
                    ..Why::new(Kind::Code, self.ipc)
                };
                chk.push((self.op(Opc::CallOther, 1, a, v), why));
                self.f.blocks[self.cur].ops.last_mut().unwrap().aux = other::CODECHK;
                self.coded = true;
            }
        }
        self.emit(Opc::IntSub, r1(R::SP), r1(R::SP), k(1, 1), 0);
        self.h = self.h.map(|h| h - 1);
    }
    pub(super) fn pull(&mut self) -> Vn {
        self.emit(Opc::IntAdd, r1(R::SP), r1(R::SP), k(1, 1), 0);
        self.h = self.h.map(|h| h + 1);
        if let Some(s) = self.h.and_then(|h| self.slot(h)) {
            return self.op(Opc::Copy, 1, s, NONE);
        }
        let a = self.sp_addr();
        self.load(a, PAGE1, mem::STACK)
    }
    /// `hi << 8 | lo` as a 2-byte value.
    pub(super) fn word(&mut self, lo: Vn, hi: Vn) -> Vn {
        let h = self.zext(hi, 2);
        let h = self.op(Opc::IntLeft, 2, h, k(8, 1));
        let l = self.zext(lo, 2);
        self.op(Opc::IntOr, 2, h, l)
    }
}
