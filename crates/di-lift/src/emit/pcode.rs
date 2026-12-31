//! P-Code template instantiation and instruction operands.

use super::{Em, NONE};
use crate::addressing::is_stack_op;
use crate::analysis::{operand_bytes, page1_check, Access, Check, Iv};
use crate::ir::{k, mem, other};
use crate::why::{complement, Kind, Why};
use di_pcode::{Opc, Slot, Space, Template, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

impl<'a> Em<'a, '_> {
    /// Instantiate the template of opcode `opc` at `pc` with operand values from `slot`,
    /// temporaries renamed, accesses `acc` flagged, pushes and pulls as stack slots where
    /// promoted and page-1 checks where private; the code checks of its stores.
    pub(super) fn ops(
        &mut self,
        pc: u16,
        opc: u8,
        acc: &[Access],
        slot: &mut dyn FnMut(&mut Self, Slot, u8) -> Vn,
        umap: &mut FxHashMap<u32, Vn>,
    ) -> Vec<(Vn, Why)> {
        let ops = Template::of(opc).ops();
        let bus_slots = di_pcode::sem::bus_slots(opc);
        let stack = is_stack_op(opc);
        let mut chk = Vec::new();
        let mut ai = 0;
        let mut zone = NONE;
        let mut zwhy = Vec::new();
        for (index, op) in ops.iter().enumerate() {
            let mut map = |em: &mut Self, v: Vn| -> Vn {
                match v.space() {
                    _ if v.is_none() => NONE,
                    Space::Const if v.slot() != Slot::Fixed => slot(em, v.slot(), v.size() as u8),
                    Space::Unique => *umap
                        .entry(v.off())
                        .or_insert_with(|| em.temp(v.size() as u8)),
                    _ => v.canon(),
                }
            };
            let clear = |em: &Self, v: Vn| {
                !em.dec && v.space() == Space::Reg && v.off() == di_pcode::reg::D as u32
            };
            let a = if clear(self, op.ins[0]) {
                k(0, 1)
            } else {
                map(self, op.ins[0])
            };
            let b = if clear(self, op.ins[1]) {
                k(0, 1)
            } else {
                map(self, op.ins[1])
            };
            let out = map(self, op.out);
            let mut aux = 0;
            if stack && matches!(op.opc, Opc::Load | Opc::Store) {
                let h = self.h.map(|h| h + (op.opc == Opc::Load) as i32);
                let slot = h.and_then(|d| self.slot(d));
                if let Some(s) = slot {
                    match op.opc {
                        Opc::Store => self.emit(Opc::Copy, s, b, NONE, 0),
                        _ => self.emit(Opc::Copy, out, s, NONE, 0),
                    }
                }
                self.h = self.h.map(|h| h + if op.opc == Opc::Load { 1 } else { -1 });
                // A push is also stored where a load other than a pull may read it.
                if slot.is_some() && (op.opc == Opc::Load || !self.sh.shadow) {
                    continue;
                }
            }
            if matches!(op.opc, Opc::Load | Opc::Store) {
                let ac = acc.get(ai).copied().unwrap_or(Access {
                    store: op.opc == Opc::Store,
                    addr: Iv::full(2),
                    val: Iv::full(1),
                    dummy: bus_slots[index],
                    back: false,
                    defd: false,
                    above: false,
                    ptr: None,
                    zone: false,
                    zfree: false,
                });
                // A zone-checked store deopts before it may reach a zone; a load reads memory
                // (a pointer read leaving the data is the program's error, reading the
                // translation's memory model).
                let checked = |x: &Access, j: usize| {
                    x.zone && !x.zfree && x.store && page1_check(opc, j) == Check::Own
                };
                if checked(&ac, ai) && !stack {
                    // One exit before the last checked access covers the instruction's.
                    let c = self.in_zone(a);
                    let ok = complement(
                        self.sh
                            .g
                            .zones
                            .iter()
                            .map(|&(lo, hi)| (lo, hi - 1))
                            .collect(),
                        0xffff,
                    );
                    zwhy.push(Why {
                        ok,
                        addr: Some(ac.addr),
                        ..Why::new(Kind::Zone, pc)
                    });
                    zone = self.or(zone, c);
                    let later = (ai + 1..acc.len()).any(|j| checked(&acc[j], j));
                    if !later {
                        self.n.zone_guards += 1;
                        let whys = std::mem::take(&mut zwhy);
                        self.replay_guard(zone, pc, whys);
                    }
                }
                if op.opc == Opc::Load && bus_slots[index] {
                    ai += 1;
                    if !ac.zfree {
                        self.touch(a, b, ac.addr);
                    }
                    continue;
                }
                if let (Some(r), false, Check::Own, Opc::Store) =
                    (self.sh.stack, stack, page1_check(opc, ai), op.opc)
                {
                    if ac.addr.meets(r.lo, r.hi + 1) && ac.page1() {
                        if !self.sh.seen.contains_key(&pc) {
                            self.range_guard(a, ac.addr, pc, r);
                        } else if let Some(r) =
                            self.plan.narrowed(&self.sh.seen, pc, opc, ai, ac.addr)
                        {
                            self.page1_guard(a, ac.addr, pc, Some(r));
                        }
                    }
                } else if self.sh.stack.is_none()
                    && !stack
                    && page1_check(opc, ai) == Check::Own
                    && self.sh.private
                    && ac.page1()
                {
                    match self.plan.narrowed(&self.sh.seen, pc, opc, ai, ac.addr) {
                        Some(r) => self.page1_guard(a, ac.addr, pc, Some(r)),
                        None if self.kept(ac.addr) => self.page1_guard(a, ac.addr, pc, None),
                        None => {}
                    }
                }
                ai += 1;
                if let Some(vals) = (!stack && op.opc == Opc::Load)
                    .then(|| self.code_read(opc, ai - 1))
                    .flatten()
                {
                    let v = self.fam(&vals, 1);
                    self.emit(Opc::Copy, out, v, NONE, 0);
                    continue;
                }
                let quiet = !stack && self.quiet(&ac);
                aux = match (stack, op.opc) {
                    (true, Opc::Load) => {
                        self.load_into(out, a, ac.addr, mem::STACK);
                        continue;
                    }
                    (true, _) => self.store_flags(ac.addr) | mem::STACK,
                    (false, Opc::Load) if quiet => {
                        self.emit(Opc::Load, out, a, NONE, 0);
                        continue;
                    }
                    _ if quiet => 0,
                    (false, Opc::Load) => {
                        self.load_into(out, a, ac.addr, 0);
                        continue;
                    }
                    _ => self.store_flags(ac.addr),
                };
                if op.opc == Opc::Store {
                    let guard = mem::GUARD * u32::from(self.sh.guarded.contains(&pc));
                    if aux & mem::VOLATILE != 0 && bus_slots[index] {
                        aux |= mem::BUS_ONLY;
                    }
                    self.emit(Opc::Store, out, a, b, aux | guard);
                    if self.sh.hits_code(ac.addr) && !self.sh.g.nocode.contains(&(pc, opc, ai - 1))
                    {
                        self.n.code_guards += 1;
                        let why = Why {
                            addr: Some(ac.addr),
                            ..Why::new(Kind::Code, pc)
                        };
                        let c = self.op(Opc::CallOther, 1, a, b);
                        self.f.blocks[self.cur].ops.last_mut().unwrap().aux = other::CODECHK;
                        chk.push((c, why));
                        self.coded = true;
                    }
                    continue;
                }
            }
            self.emit(op.opc, out, a, b, aux);
        }
        chk
    }

    /// The operand bytes of an instance node whose copies start at `ms`: constant bytes as
    /// computed from the copy index (a two-byte operand as one word), cells read from the
    /// current copy's operand address (those of `read`).
    pub(super) fn inst_operands(
        &mut self,
        ms: &[Option<u16>],
        len: u8,
        read: &FixedBitSet,
    ) -> ([Vn; 2], Option<Vn>) {
        let (img, cells) = (self.sh.img, read);
        let bytes: Vec<Option<[Option<u8>; 2]>> = ms
            .iter()
            .map(|p| p.map(|p| operand_bytes(img, cells, p, len)))
            .collect();
        // An operand byte is a constant of the copies only where it is one in every copy: one
        // copy's held byte makes it every copy's read.
        let known: [bool; 2] = [0, 1].map(|i| bytes.iter().flatten().all(|b| b[i].is_some()));
        let mut ob = [k(0, 1); 2];
        if len == 3 && known[0] && known[1] {
            let w: Vec<Option<u32>> = bytes
                .iter()
                .map(|b| b.map(|b| u16::from_le_bytes([b[0].unwrap(), b[1].unwrap()]) as u32))
                .collect();
            let w = self.fam(&w, 2);
            let lo = self.op(Opc::Copy, 1, w, NONE);
            let hi = self.op(Opc::IntRight, 2, w, k(8, 1));
            let hi = self.op(Opc::Copy, 1, hi, NONE);
            return ([lo, hi], Some(w));
        }
        for (i, o) in ob.iter_mut().enumerate().take(len as usize - 1) {
            *o = match known[i] {
                true => {
                    let v: Vec<Option<u32>> = bytes
                        .iter()
                        .map(|b| b.map(|b| b[i].unwrap() as u32))
                        .collect();
                    self.fam(&v, 1)
                }
                false => {
                    let a: Vec<Option<u32>> = ms
                        .iter()
                        .map(|p| p.map(|p| p.wrapping_add(i as u16 + 1) as u32))
                        .collect();
                    let lo = a.iter().flatten().min().copied().unwrap();
                    let hi = a.iter().flatten().max().copied().unwrap();
                    let av = self.fam(&a, 2);
                    self.load(av, Iv { lo, hi }, 0)
                }
            };
        }
        (ob, None)
    }
}
