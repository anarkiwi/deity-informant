//! Memory accesses, backing selection and code reads.

use super::{Em, ABOVE, NONE};
use crate::analysis::{Iv, Vars, PAGE1_IV as PAGE1};
use crate::bank::{Back, BankMap};
use crate::ir::{k, mem, r1, reg, tmp, LOp, KREG, NREG};
use crate::why::{complement, Kind, Why};
use di_pcode::{Opc, Space, Vn};

impl<'a> Em<'a, '_> {
    /// A temporary; numbering restarts per instruction start, as temporaries never outlive
    /// the blocks one instruction start emits.
    pub(super) fn temp(&mut self, size: u8) -> Vn {
        self.next += 1;
        self.f.ntemps = self.f.ntemps.max(self.next);
        tmp((self.next - 1) as u16, size)
    }
    pub(super) fn emit(&mut self, opc: Opc, out: Vn, a: Vn, b: Vn, aux: u32) {
        let why = match opc {
            Opc::BranchInd => self.exit(vec![Why::new(Kind::Transfer, self.ipc)]),
            _ => 0,
        };
        let op = LOp {
            pc: self.ipc,
            why,
            node: self.inode,
            ..LOp::new(opc, out, a, b, aux)
        };
        let ops = &mut self.f.blocks[self.cur].ops;
        if opc == Opc::Copy
            && out.space() == Space::Reg
            && out.off() < crate::ir::E as u32
            && a.space() == Space::Unique
            && a.size() == out.size()
        {
            if let Some(producer) = ops
                .last_mut()
                .filter(|p| p.pc == op.pc && p.node == op.node && p.out == a)
            {
                producer.copied_to = Some(out.off() as u8);
            }
        }
        ops.push(op);
    }
    /// The tag ([`LOp::why`]) of an exit standing for `whys`.
    pub(super) fn exit(&mut self, whys: Vec<Why>) -> u32 {
        let at = self.f.whys.len() as u32;
        self.f.exits.push((at..at + whys.len() as u32).collect());
        self.f.whys.extend(whys);
        self.f.exits.len() as u32
    }
    /// The values the analysis finds register `r` (`A`, `X` or `Y`) holds at `pc`.
    pub(super) fn seen(&self, pc: u16, r: usize) -> Option<crate::vsa::Bits> {
        let held = self.sh.g.regs.get(&pc).filter(|_| r < 3);
        held.map(|x| crate::vsa::Bits::from_words(x[r]))
    }
    /// `opc(a, b)` into a fresh temporary of `size` bytes.
    pub(super) fn op(&mut self, opc: Opc, size: u8, a: Vn, b: Vn) -> Vn {
        let t = self.temp(size);
        self.emit(opc, t, a, b, 0);
        t
    }
    pub(super) fn zext(&mut self, v: Vn, size: u8) -> Vn {
        if v.space() == Space::Const {
            k(v.off(), size)
        } else {
            self.op(Opc::IntZext, size, v, NONE)
        }
    }
    pub(super) fn load(&mut self, addr: Vn, iv: Iv, flags: u32) -> Vn {
        let t = self.temp(1);
        self.load_into(t, addr, iv, flags);
        t
    }
    /// `out = LOAD addr` (interval `iv`) as the current configuration maps it: a ROM byte
    /// is a constant, a read of the port's data cell is computed from its registers.
    pub(super) fn load_into(&mut self, out: Vn, addr: Vn, iv: Iv, flags: u32) {
        let Some(m) = self.sh.bank else {
            let f = flags | self.vflag(iv);
            return self.emit(Opc::Load, out, addr, NONE, f);
        };
        match self.backing(m, iv) {
            Some(Back::Rom) => match iv.value() {
                Some(a) => {
                    self.emit(Opc::Copy, out, k(m.rom[a as usize] as u32, 1), NONE, 0);
                }
                None => self.emit(Opc::Load, out, addr, NONE, flags | mem::ROM),
            },
            _ if iv.value() == Some(m.data as u32) => {
                let (d, v) = self.port_regs(m);
                let hi = self.op(Opc::IntAnd, 1, v, d);
                let nd = self.op(Opc::IntXor, 1, d, k(0xff, 1));
                let lo = self.op(Opc::IntAnd, 1, nd, k(m.pull as u32, 1));
                self.emit(Opc::IntOr, out, hi, lo, 0);
            }
            b => {
                let f = flags | self.bflags(b, iv);
                self.emit(Opc::Load, out, addr, NONE, f);
            }
        }
    }
    /// The port's direction and data registers (the RAM under its cells).
    pub(super) fn port_regs(&mut self, m: &BankMap) -> (Vn, Vn) {
        let (d, v) = (self.temp(1), self.temp(1));
        self.emit(Opc::Load, d, k(m.dir as u32, 2), NONE, mem::RAM);
        self.emit(Opc::Load, v, k(m.data as u32, 2), NONE, mem::RAM);
        (d, v)
    }
    /// Access flags for interval `iv` with uniform backing `b` (`None`: mixed, resolved per
    /// address in the current configuration at run time).
    fn bflags(&mut self, b: Option<Back>, iv: Iv) -> u32 {
        match b {
            Some(Back::Ram | Back::Rom) => mem::RAM,
            Some(Back::Io) => mem::IO | self.vflag(iv),
            None => mem::BANK | (self.nc as u32) << 8 | self.vflag(iv),
        }
    }
    /// The backing of every page of `iv` in the current configuration, if it is one.
    pub(super) fn backing(&self, m: &BankMap, iv: Iv) -> Option<Back> {
        let b = m.back(self.nc, iv.lo as u16);
        let port = iv.meets(m.data as u32, m.data as u32 + 1) && iv.value().is_none();
        ((iv.lo >> 8..=iv.hi.min(0xffff) >> 8).all(|p| m.back(self.nc, (p << 8) as u16) == b)
            && !port)
            .then_some(b)
    }
    /// Add jump table `t`, closed or not; its index.
    pub(super) fn push_table(&mut self, t: Vec<(u16, u32)>, closed: bool) -> u32 {
        self.f.tables.push(t);
        let i = self.f.tables.len() - 1;
        self.f.closed.grow(i + 1);
        self.f.closed.set(i, closed);
        i as u32
    }
    /// Store flags for interval `iv` in the current configuration.
    pub(super) fn store_flags(&mut self, iv: Iv) -> u32 {
        match self.sh.bank {
            None => self.vflag(iv),
            Some(m) => {
                let b = self.backing(m, iv);
                self.bflags(b, iv)
            }
        }
    }
    /// The stack-slot register of the byte at offset `d` from the entry SP, if promoted and
    /// a slot (other bytes stay in memory).
    pub(super) fn slot(&mut self, d: i32) -> Option<Vn> {
        if self.cont && self.h.is_some() && (1..=2).contains(&d) {
            self.n.slot_ops += 1;
            return Some(reg(ABOVE + d as u16 - 1, 1));
        }
        let i = u32::try_from(-d).ok().filter(|&i| {
            i < crate::ir::STACK_LEN as u32 && self.h.is_some() && self.slots.contains(i as usize)
        })?;
        self.f.nslots = self.f.nslots.max(i + 1);
        self.n.slot_ops += 1;
        Some(reg((NREG as u32 + i) as u16, 1))
    }
    /// Whether an access at `addr` from the current node may hit a stack byte kept out of
    /// memory (none unless the stack is private).
    pub(super) fn kept(&self, addr: Iv) -> bool {
        self.sh.private && self.plan.kept(self.slots, self.nh, addr)
    }
    /// Whether `addr` lies in a zone (page 1 or a volatile page), from its high byte.
    pub(super) fn in_zone(&mut self, addr: Vn) -> Vn {
        let h = self.op(Opc::IntRight, 2, addr, k(8, 1));
        let h = self.op(Opc::Copy, 1, h, NONE);
        let mut hit = NONE;
        for &(lo, hi) in &self.sh.g.zones {
            let (p, n) = (lo >> 8, (hi - lo) >> 8);
            let c = match n {
                1 => self.op(Opc::IntEqual, 1, h, k(p, 1)),
                _ => {
                    let off = self.op(Opc::IntSub, 1, h, k(p, 1));
                    self.op(Opc::IntLess, 1, off, k(n.min(0xff), 1))
                }
            };
            hit = self.or(hit, c);
        }
        hit
    }
    /// Deopt to `pc` before the access at `addr` (interval `iv`) when it reaches page 1
    /// (outside `allow`).
    pub(super) fn page1_guard(&mut self, addr: Vn, iv: Iv, pc: u16, allow: Option<Iv>) {
        let page = self.op(
            Opc::IntAnd,
            2,
            addr,
            k(!(crate::ir::STACK_LEN as u32 - 1) & u16::MAX as u32, 2),
        );
        let mut hit = self.op(Opc::IntEqual, 1, page, k(PAGE1.lo, 2));
        if let Some(r) = allow {
            let off = self.op(Opc::IntSub, 2, addr, k(r.lo, 2));
            let out = self.op(Opc::IntLess, 1, k(r.hi - r.lo, 2), off);
            hit = self.op(Opc::IntAnd, 1, hit, out);
        }
        let mut ok = complement(vec![(PAGE1.lo, PAGE1.hi)], 0xffff);
        ok.extend(allow.map(|r| (r.lo, r.hi)));
        ok.sort_unstable();
        self.stack_guard(hit, iv, pc, ok);
    }
    /// Deopt to `pc`, replaying the instruction, when `hit` holds for the access at an
    /// address in `iv`, a stack guard letting the addresses `ok` pass.
    pub(super) fn stack_guard(&mut self, hit: Vn, iv: Iv, pc: u16, ok: Vec<(u32, u32)>) {
        self.n.stack_guards += 1;
        let why = Why {
            ok,
            addr: Some(iv),
            ..Why::new(Kind::Stack, pc)
        };
        self.replay_guard(hit, pc, vec![why]);
    }

    /// In an instance function, the value `vals[i]` copy `i` has (`None`: a copy that never
    /// computes it), as `size` bytes from the copy index: a constant, `a + s * k` where the
    /// values are affine in it, else `v0 + sum((k == i) * (vi - v0))`.
    pub(super) fn fam(&mut self, vals: &[Option<u32>], size: u8) -> Vn {
        let m = if size == 1 { 0xff } else { 0xffff };
        let pts: Vec<(u32, u32)> = vals
            .iter()
            .enumerate()
            .filter_map(|(i, v)| v.map(|v| (i as u32, v & m)))
            .collect();
        let v0 = pts[0].1;
        if pts.iter().all(|p| p.1 == v0) {
            return k(v0, size);
        }
        if let Some((a, sl)) = crate::inst::line(&pts, m) {
            let x = self.zext(r1(KREG), size);
            let t = if sl == 1 {
                x
            } else {
                self.op(Opc::IntMult, size, x, k(sl, size))
            };
            return if a == 0 {
                t
            } else {
                self.op(Opc::IntAdd, size, t, k(a, size))
            };
        }
        let mut acc = k(v0, size);
        for &(i, v) in &pts[1..] {
            let d = v.wrapping_sub(v0) & m;
            if d == 0 {
                continue;
            }
            let hit = self.op(Opc::IntEqual, 1, r1(KREG), k(i, 1));
            let z = self.zext(hit, size);
            let t = self.op(Opc::IntMult, size, z, k(d, size));
            acc = self.op(Opc::IntAdd, size, acc, t);
        }
        acc
    }
    /// In an instance function, the byte each copy's access `ai` of `opc` at the current node
    /// reads where every copy reads one executed byte no store writes (code, not data): per
    /// copy its value, as [`Self::fam`] takes them (`None`: a copy that does not run it).
    pub(super) fn code_read(&self, opc: u8, ai: usize) -> Option<Vec<Option<u32>>> {
        let (_, _, ms) = self.mem.as_ref()?;
        let (g, sh) = (self.sh.g, &self.sh);
        let byte = |m: u16| -> Option<u32> {
            let v = g.vars.at(m).iter().find(|v| v.op == opc)?;
            let a = v.acc.get(ai)?.addr.value()?;
            let i = a as usize;
            let code = g.code.contains(i) && !g.cells.contains(i) && !g.rom_code.contains(i);
            (code && !sh.read.contains(i) && !sh.volatile(Iv::exact(a))).then(|| sh.img[i] as u32)
        };
        let vals: Option<Vec<Option<u32>>> = ms
            .iter()
            .map(|p| p.map(|m| byte(m).ok_or(())).transpose().ok())
            .collect();
        vals.filter(|v| v.iter().any(Option::is_some))
    }
    /// `pc + d` as the current copy's when `pc` is the start the current instance node is keyed
    /// by, else the constant.
    pub(super) fn here(&mut self, pc: u32, d: u32) -> Vn {
        match self.mem.clone() {
            Some((rep, _, ms)) if pc == rep as u32 + d && d <= 3 => {
                let vals: Vec<Option<u32>> = ms
                    .iter()
                    .map(|p| p.map(|p| (p as u32 + d) & 0xffff))
                    .collect();
                self.fam(&vals, 2)
            }
            _ => k(pc, 2),
        }
    }
}
