//! Computed transfers and indexed dispatch.

use super::{Em, CARRY, NONE};
use crate::analysis::{Iv, Tg};
use crate::dispatch::Index;
use crate::func::Key;
use crate::ir::{k, r1, reg, FCARRY};
use crate::vsa::NOREG;
use di_pcode::{Opc, Vn};
use rustc_hash::{FxHashMap, FxHashSet};

impl<'a> Em<'a, '_> {
    /// The table of `BRANCHIND` targets `ts`, closed when they are every target the jump may
    /// take (`all`) and every one is planned.
    pub(super) fn table(&mut self, ts: &[u16], all: bool) -> u32 {
        let calc = self.mem.as_ref().and_then(|m| {
            let x = self.plan.inst.as_ref()?;
            x.calc.get(&m.0).cloned()
        });
        if let Some(calc) = calc {
            // Every copy's targets, each to the merged node it enters.
            let mut t: Vec<(u16, u32)> =
                calc.iter().map(|&(a, key)| (a, self.block(key))).collect();
            t.sort_unstable();
            return self.push_table(t, all);
        }
        let keys: Vec<Key> = ts
            .iter()
            .map(|&t| self.key(t))
            .filter(|k| self.planned(k))
            .collect();
        let closed = all && keys.len() == ts.len();
        let mut t: Vec<(u16, u32)> = keys.into_iter().map(|k| (k.0, self.block(k))).collect();
        t.sort_unstable();
        self.push_table(t, closed)
    }
    /// The index register and the table of a computed jump at `pc` that selects its
    /// target by it ([`crate::dispatch::Selector`]): each index value to the block of its
    /// target, when the jump's targets are all static and planned (a closed table: the index
    /// guards keep the register among its cases).
    pub(super) fn selected(&mut self, pc: u16) -> Option<(Vn, u32)> {
        let g = self.sh.g;
        if !g.stat.contains_key(&pc) {
            return None;
        }
        // Narrowed by the run facts: the index values of the targets they record, and any
        // other leaves.
        let closed = g.closed_at(pc);
        let kept: Option<FxHashSet<u16>> = (!closed).then(|| g.stat[&pc].iter().copied().collect());
        let at = self.mem.as_ref().map_or(pc, |m| m.0);
        let xs: (Index, Vec<(u16, Key)>) = match &self.plan.inst {
            Some(x) => x.sel.get(&at)?.clone(),
            None => {
                let (r, xs) = self.sh.g.sels.get(&pc)?;
                (
                    *r,
                    xs.iter().map(|&(x, t)| (x as u16, self.key(t))).collect(),
                )
            }
        };
        let ks: Vec<(u16, Key)> = (xs.1.into_iter())
            .filter(|k| kept.as_ref().is_none_or(|r| r.contains(&k.1 .0)))
            .collect();
        if !ks.iter().all(|k| self.planned(&k.1)) {
            return None;
        }
        let v = self.index_vn(at, xs.0)?;
        let t: Vec<(u16, u32)> = ks.into_iter().map(|(x, k)| (x, self.block(k))).collect();
        Some((v, self.push_table(t, closed)))
    }
    /// The table of a computed `JSR` at `pc` to functions `fs` (their call blocks `t`) that
    /// selects its target by an index ([`Self::selected`]).
    pub(super) fn selected_call(&mut self, pc: u16, t: &[(u16, u32)]) -> Option<(Vn, u32)> {
        if self.plan.inst.is_some() || !self.sh.g.stat.contains_key(&pc) {
            return None;
        }
        let closed = self.sh.g.closed_at(pc);
        let (ix, xs) = self.sh.g.sels.get(&pc)?.clone();
        let to: FxHashMap<u16, u32> = t.iter().copied().collect();
        let tb = (xs.iter())
            .filter(|e| closed || to.contains_key(&e.1))
            .map(|&(x, f)| Some((x as u16, *to.get(&f)?)))
            .collect::<Option<Vec<_>>>()?;
        let v = self.index_vn(pc, ix)?;
        Some((v, self.push_table(tb, closed)))
    }
    /// Before the instruction at `pc`, the copy of each index register it writes whose value
    /// a transfer switches on into that carry's register.
    pub(super) fn carry(&mut self, pc: u16) {
        let c = self.carries;
        let local = (c.regs.iter().enumerate())
            .flat_map(|(i, ms)| ms.iter().map(move |m| (m.0, m.1, CARRY + i as u16)));
        let file = (c.file.iter()).map(|&(cp, r, j)| (cp, r, (FCARRY as u16) + j));
        for (cp, r, to) in local.chain(file) {
            if cp == pc {
                self.emit(Opc::Copy, reg(to, 1), r1(r as usize), NONE, 0);
            }
        }
    }
    /// The varnode holding the index the transfer at `at` switches on: a register, a byte it
    /// was read from read again, or its carry register (none: the function holds no carry
    /// for it).
    fn index_vn(&mut self, at: u16, ix: Index) -> Option<Vn> {
        Some(match ix {
            Index::Reg(r) => r1(r as usize),
            Index::Byte { base, reg, lo, hi } => {
                let a = match reg {
                    NOREG => k(base as u32, 2),
                    r => {
                        let x = self.zext(r1(r as usize), 2);
                        self.op(Opc::IntAdd, 2, x, k(base as u32, 2))
                    }
                };
                self.load(a, Iv { lo, hi }, 0)
            }
            Index::Carry(..) => match *self.carries.at.get(&at)? {
                crate::carry::Reg::Local(i) => reg(CARRY + i, 1),
                crate::carry::Reg::File(j) => reg(FCARRY as u16 + j, 1),
            },
        })
    }
    pub(super) fn goto(&mut self, pc: u16, t: &Tg, calc: impl FnOnce(&mut Self) -> Vn) {
        match t {
            Tg::At(a) => {
                let b = self.to(*a);
                self.emit(Opc::Branch, NONE, NONE, NONE, b);
            }
            Tg::Calc(ts) => {
                let (v, tb) = self.selected(pc).unwrap_or_else(|| {
                    let v = calc(self);
                    (v, self.table(ts, self.sh.g.closed_at(pc)))
                });
                self.emit(Opc::BranchInd, NONE, v, NONE, tb);
            }
        }
    }
    /// The high operand byte every `JSR` the dispatch function `key` serves holds as a
    /// constant, if one: it stays a constant inside the function.
    pub(super) fn op_hi(&self, key: u16) -> Option<u8> {
        let g = self.sh.g;
        let his: std::collections::BTreeSet<Option<u8>> = g
            .served(key)
            .into_iter()
            .map(|s| {
                let a = s.wrapping_add(2) as usize;
                (!g.cells.contains(a)).then(|| self.sh.img[a])
            })
            .collect();
        match his.into_iter().collect::<Vec<_>>()[..] {
            [Some(h)] => Some(h),
            _ => None,
        }
    }
}
