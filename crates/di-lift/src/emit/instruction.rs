//! Instruction selection and control flow for each planned node.

use super::{runs, Em, Ret, ABOVE, NONE};
use crate::analysis::{operand_bytes, Access, Iv, Tg, PAGE1_IV as PAGE1};
use crate::encoding;
use crate::func::{Arm, Ctl, Exit, Key, H};
use crate::ir::{k, r1, reg, KREG, OPHI, OPLO};
use crate::why::{Kind, Why};
use di_pcode::{reg as R, CtrlKind, Opc, PenKind, Slot, Template, Vn};
use rustc_hash::FxHashMap;

impl<'a> Em<'a, '_> {
    /// Whether access `ac` is a plain access of memory though its interval meets a volatile
    /// range: a static lift's pointer access (`Access::zone`), whose store deopts before a zone
    /// and whose load reads the translation's memory model.
    pub(super) fn quiet(&self, ac: &Access) -> bool {
        self.sh.bank.is_none() && self.sh.g.zones.len() > 1 && ac.zone
    }
    /// Deopt to `pc` when any check fired; after a code check with every register handed
    /// over, as the reference may run changed code.
    pub(super) fn check(&mut self, chk: Vec<(Vn, Why)>, pc: Vn) {
        let Some(mut c) = chk.first().map(|e| e.0) else {
            return;
        };
        for &(d, _) in &chk[1..] {
            c = self.op(Opc::IntOr, 1, c, d);
        }
        let soft = !std::mem::take(&mut self.coded);
        let whys = chk.into_iter().map(|e| e.1).collect();
        self.side_exit(c, soft, |em| em.deopt(pc, whys));
    }

    /// In an instance function, the copies of the node `ms` the facts show never ran while
    /// others did ([`crate::analysis::Graph::guarded`]) trap before its instruction, at their own PC.
    fn dead_copies(&mut self, ms: &[Option<u16>]) {
        let dead: Vec<Option<u32>> = (ms.iter())
            .map(|p| p.filter(|p| self.sh.g.guarded.contains(p)).map(u32::from))
            .collect();
        let Some(&Some(first)) = dead.iter().find(|p| p.is_some()) else {
            return;
        };
        let mut hit = NONE;
        for (i, _) in dead.iter().enumerate().filter(|(_, p)| p.is_some()) {
            let e = self.op(Opc::IntEqual, 1, r1(KREG), k(i as u32, 1));
            hit = self.or(hit, e);
        }
        let (trap, cont) = (self.new_block(first as u16), self.new_block(first as u16));
        self.emit(Opc::CBranch, NONE, hit, NONE, trap);
        self.emit(Opc::Branch, NONE, NONE, NONE, cont);
        self.cur = trap as usize;
        let at = self.fam(&dead, 2);
        let whys = dead
            .iter()
            .flatten()
            .map(|&p| Why::new(Kind::Unrun, p as u16))
            .collect();
        self.deopt(at, whys);
        self.cur = cont as usize;
    }

    pub(super) fn node(&mut self, key: Key) {
        let (plan, sh) = (self.plan, self.sh);
        let pc = key.0;
        self.ipc = pc;
        self.inode = self.blk[&key] + 1;
        let arms = &plan.nodes[&key].arms;
        let vars = &sh.g.vars[&pc];
        (self.nh, self.nc) = (key.1, key.2);
        if let Some(x) = &plan.inst {
            let ms = x.c.nodes[x.node[&pc] as usize].pcs.clone();
            let len = Template::of(vars[0].op).len as u16;
            if ms.iter().any(std::option::Option::is_none) {
                // Run only by the copies holding it: the others go on to its successor.
                let mut hit = NONE;
                for (i, _) in ms.iter().enumerate().filter(|(_, p)| p.is_some()) {
                    let e = self.op(Opc::IntEqual, 1, r1(KREG), k(i as u32, 1));
                    hit = self.or(hit, e);
                }
                let run = self.new_block(pc);
                self.emit(Opc::CBranch, NONE, hit, NONE, run);
                let skip = self.block(arms[0].succ[0]);
                self.emit(Opc::Branch, NONE, NONE, NONE, skip);
                self.cur = run as usize;
            }
            self.dead_copies(&ms);
            self.mem = Some((pc, len, ms));
            self.insn(pc, &vars[0].op, &arms[0]);
            self.mem = None;
            return;
        }
        if sh.g.guarded.contains(&pc) {
            self.deopt(k(pc as u32, 2), vec![Why::new(Kind::Unrun, pc)]);
            return;
        }
        if !sh.g.cells.contains(pc as usize) {
            self.insn(pc, &vars[0].op, &arms[0]);
            return;
        }
        // Each `JSR` a dispatch function serves tested its own opcode before the call.
        if let Some(i) = arms.iter().position(|a| matches!(a.ctl, Ctl::JmpOp(_))) {
            self.insn(pc, &vars[i].op, &arms[i]);
            return;
        }
        let v = self.load(k(pc as u32, 2), Iv::exact(pc as u32), 0);
        let closed = sh.g.closed.contains(pc as usize);
        for (i, (var, arm)) in vars.iter().zip(arms).enumerate() {
            if closed && i + 1 == vars.len() {
                self.insn(pc, &var.op, arm);
                return;
            }
            let c = self.op(Opc::IntEqual, 1, v, k(var.op as u32, 1));
            let vb = self.new_block(pc);
            let cont = self.new_block(pc);
            self.emit(Opc::CBranch, NONE, c, NONE, vb);
            self.emit(Opc::Branch, NONE, NONE, NONE, cont);
            self.cur = vb as usize;
            self.insn(pc, &var.op, arm);
            self.cur = cont as usize;
        }
        let why = Why {
            ok: runs(vars.iter().map(|v| v.op as u32)),
            addr: Some(Iv::exact(pc as u32)),
            ..Why::new(Kind::Opcode, pc)
        };
        self.deopt(k(pc as u32, 2), vec![why]);
    }

    /// [`Em::ops`] of a stack instruction `opc` of no operand at `pc`.
    fn stack_ops(&mut self, pc: u16, opc: u8, acc: &[Access]) -> Vec<(Vn, Why)> {
        let mut none = |_: &mut Self, _: Slot, _: u8| -> Vn { unreachable!() };
        self.ops(pc, opc, acc, &mut none, &mut FxHashMap::default())
    }

    fn insn(&mut self, pc: u16, op: &u8, arm: &'a Arm) {
        self.carry(pc);
        let (ctl, exit, acc) = (&arm.ctl, arm.exit, &arm.acc[..]);
        self.succ = &arm.succ;
        self.istart = self.cur as u32;
        self.dec = self.sh.g.dec.contains(pc as usize);
        self.coded = false;
        let t = Template::of(*op);
        self.n.insns += 1;
        self.n.raw += t.n as usize;
        self.h = match self.nh {
            H::Known(h) if self.promote => Some(h),
            _ => None,
        };
        if let Some(&(r, ok)) = self.sh.g.guards.get(&pc) {
            let off = self.op(Opc::IntSub, 1, r1(r as usize), k(ok.lo, 1));
            let out = self.op(Opc::IntLess, 1, k(ok.hi - ok.lo, 1), off);
            let why = Why {
                reg: Some(r),
                ok: vec![(ok.lo, ok.hi)],
                tables: self.sh.g.extents.get(&pc).cloned().unwrap_or_default(),
                seen: self.seen(pc, r as usize),
                ..Why::new(Kind::Index, pc)
            };
            self.replay_guard(out, pc, vec![why]);
        }
        let next = pc.wrapping_add(t.len as u16);
        // A data operand of bytes the host's init holds is read as a cell's is; a control
        // transfer's stays constant, as its target decides the code.
        let read = match t.ctrl {
            CtrlKind::Next => &self.sh.read,
            _ => &self.sh.g.cells,
        };
        let bytes = operand_bytes(self.sh.img, read, pc, t.len);
        // Operand bytes that are cells are read once, before the instruction's ops.
        let (ob, wv): ([Vn; 2], Option<Vn>) = match self.mem.clone() {
            Some((_, _, ms)) => self.inst_operands(&ms, t.len, read),
            None => (
                std::array::from_fn(|i| match bytes[i] {
                    Some(b) => k(b as u32, 1),
                    None if (t.len as usize) > i + 1 => {
                        let a = pc.wrapping_add(i as u16 + 1);
                        self.load(k(a as u32, 2), Iv::exact(a as u32), 0)
                    }
                    None => k(0, 1),
                }),
                None,
            ),
        };
        let mut memo: FxHashMap<(Slot, u8), Vn> = FxHashMap::default();
        let mut slot = move |em: &mut Self, s: Slot, size: u8| -> Vn {
            if let Some(&v) = memo.get(&(s, size)) {
                return v;
            }
            let v = match s {
                Slot::B1 => em.zext(ob[0], size),
                Slot::Word => {
                    let w = wv.unwrap_or_else(|| em.word(ob[0], ob[1]));
                    em.zext(w, size)
                }
                Slot::B1Inc | Slot::B2Inc => {
                    let b = ob[(s == Slot::B2Inc) as usize];
                    let v = em.op(Opc::IntAdd, 1, b, k(1, 1));
                    em.zext(v, size)
                }
                Slot::Fixed => unreachable!(),
            };
            memo.insert((s, size), v);
            v
        };
        // A one-byte instruction first reads the byte after its opcode.
        if t.len == 1 && t.ctrl != CtrlKind::Jam {
            self.touch_at(next, NONE);
        }
        // A `TXS` restoring a saved stack pointer in a callee: `X` must be SP at the saved
        // height, else deopt before it.
        if let (true, false, H::Known(h), [(_, H::Known(hs), _)]) =
            (*op == encoding::TXS, self.plan.top, self.nh, self.succ)
        {
            let want = self.op(Opc::IntAdd, 1, r1(R::SP), k((hs - h) as u32 & 0xff, 1));
            let bad = self.op(Opc::IntNotEqual, 1, r1(R::X), want);
            let why = Why {
                reg: Some(R::X as u8),
                ..Why::new(Kind::Txs, pc)
            };
            self.replay_guard(bad, pc, vec![why]);
        }
        let mut umap = FxHashMap::default();
        let mut chk = self.ops(pc, *op, acc, &mut slot, &mut umap);
        // Penalties use the registers the instruction leaves.
        let maxpen = match t.pen {
            _ if !self.sh.cycles => 0,
            PenKind::Ax | PenKind::Ay => {
                let idx = r1(if t.pen == PenKind::Ax { R::X } else { R::Y });
                let c = self.op(Opc::IntCarry, 1, ob[0], idx);
                let z = self.zext(c, 4);
                self.pend.1.push(z);
                1
            }
            PenKind::Iy => {
                let p = umap[&(t.iy_base as u32)];
                let lo = self.op(Opc::IntAnd, 2, p, k(0xff, 2));
                let y = self.zext(r1(R::Y), 2);
                let s = self.op(Opc::IntAdd, 2, lo, y);
                let c = self.op(Opc::IntLess, 1, k(0xff, 2), s);
                let z = self.zext(c, 4);
                self.pend.1.push(z);
                1
            }
            PenKind::Branch => 2,
            PenKind::None => 0,
        };
        let cyc = t.cyc as u32;
        match ctl {
            Ctl::Next(n) => {
                self.account(cyc, maxpen);
                if *op == encoding::PLP && self.sh.g.pull_clear {
                    chk.push((r1(R::D), Why::new(Kind::Decimal, pc)));
                }
                self.check(chk, k(next as u32, 2));
                let sets_sp = crate::addressing::stack_delta(*op).is_none();
                self.exit_or(exit, k(*n as u32, 2), |em| {
                    if sets_sp && em.plan.top {
                        em.sp_dispatch(*n);
                    } else if arm.port {
                        let keys = em.succ.to_vec();
                        em.bank_dispatch(*n, &keys);
                    } else {
                        let b = em.to(*n);
                        em.f.blocks[b as usize].check |= sets_sp;
                        em.emit(Opc::Branch, NONE, NONE, NONE, b);
                    }
                });
            }
            Ctl::Br { t: tg, f } => {
                let CtrlKind::Br { flag, pol } = t.ctrl else {
                    unreachable!()
                };
                let fl = r1(flag as usize);
                let c = if pol == 1 {
                    fl
                } else {
                    self.op(Opc::IntEqual, 1, fl, k(0, 1))
                };
                // Taken, a branch reads the next byte, then on a page cross the target's low
                // byte in the next byte's page.
                self.touch_at(*f, c);
                let page = Iv {
                    lo: (*f & 0xff00) as u32,
                    hi: (*f | 0xff) as u32,
                };
                let calc = match tg {
                    Tg::At(a) => {
                        if (a ^ f) & 0xff00 != 0 {
                            self.touch_at(*f & 0xff00 | *a & 0xff, c);
                        }
                        None
                    }
                    Tg::Calc(_) => {
                        let o = self.zext(ob[0], 2);
                        let neg = self.op(Opc::IntLess, 1, k(0x7f, 2), o);
                        let neg = self.zext(neg, 2);
                        let neg = self.op(Opc::IntSub, 2, k(0, 2), neg);
                        let hi = self.op(Opc::IntAnd, 2, neg, k(0xff00, 2));
                        let ext = self.op(Opc::IntOr, 2, o, hi);
                        let tgt = self.op(Opc::IntAdd, 2, k(*f as u32, 2), ext);
                        if self.reaches(page) {
                            let lo = self.op(Opc::IntAnd, 2, tgt, k(0xff, 2));
                            let u = self.op(Opc::IntOr, 2, lo, k((*f & 0xff00) as u32, 2));
                            let x = self.op(Opc::IntNotEqual, 1, u, tgt);
                            let p = self.op(Opc::IntAnd, 1, x, c);
                            self.touch(u, p, page);
                        }
                        Some(tgt)
                    }
                };
                self.account(cyc, maxpen);
                match tg {
                    Tg::At(a) => {
                        if self.sh.cycles {
                            let z = self.zext(c, 4);
                            let z = if (a ^ f) & 0xff00 != 0 {
                                self.op(Opc::IntLeft, 4, z, k(1, 1))
                            } else {
                                z
                            };
                            self.pend.1.push(z);
                        }
                        self.flush();
                        match (self.dead(*a), self.dead(*f)) {
                            (true, false) => {
                                let bf = self.arm(*f);
                                self.emit(Opc::Branch, NONE, NONE, NONE, bf);
                            }
                            (false, true) => {
                                let bt = self.arm(*a);
                                self.emit(Opc::Branch, NONE, NONE, NONE, bt);
                            }
                            _ => {
                                let (bt, bf) = (self.arm(*a), self.arm(*f));
                                self.emit(Opc::CBranch, NONE, c, NONE, bt);
                                self.emit(Opc::Branch, NONE, NONE, NONE, bf);
                            }
                        }
                    }
                    Tg::Calc(ts) => {
                        self.flush();
                        let (x, bf) = (self.new_block(pc), self.arm(*f));
                        self.emit(Opc::CBranch, NONE, c, NONE, x);
                        self.emit(Opc::Branch, NONE, NONE, NONE, bf);
                        self.cur = x as usize;
                        let tgt = calc.unwrap();
                        if self.sh.cycles {
                            let d = self.op(Opc::IntXor, 2, tgt, k(*f as u32, 2));
                            let d = self.op(Opc::IntAnd, 2, d, k(0xff00, 2));
                            let d = self.op(Opc::IntNotEqual, 1, d, k(0, 2));
                            let d = self.zext(d, 4);
                            self.pend = (1, vec![d]);
                            self.flush();
                        }
                        let (v, tb) = self
                            .selected(pc)
                            .unwrap_or_else(|| (tgt, self.table(ts, self.sh.g.closed_at(pc))));
                        self.emit(Opc::BranchInd, NONE, v, NONE, tb);
                    }
                }
            }
            Ctl::Jmp(tg) => {
                self.account(cyc, maxpen);
                self.flush();
                self.goto(pc, tg, |em| slot(em, Slot::Word, 2));
            }
            Ctl::JmpInd(ts) => {
                let (lo_a, hi_a, iv) = match bytes {
                    [Some(a), Some(b)] => {
                        let w = u16::from_le_bytes([a, b]);
                        let h = di_pcode::ind_hi(w);
                        (k(w as u32, 2), k(h as u32, 2), crate::dispatch::ind_iv(w))
                    }
                    _ => {
                        let w = slot(self, Slot::Word, 2);
                        let page = self.op(Opc::IntAnd, 2, w, k(0xff00, 2));
                        let inc = self.op(Opc::IntAdd, 2, w, k(1, 2));
                        let inc = self.op(Opc::IntAnd, 2, inc, k(0xff, 2));
                        let iv = self.sh.g.vector(pc).unwrap_or(Iv::full(2));
                        (w, self.op(Opc::IntOr, 2, page, inc), iv)
                    }
                };
                if self.kept(iv) {
                    self.page1_guard(lo_a, iv, pc, None);
                    self.page1_guard(hi_a, iv, pc, None);
                }
                let lo = self.load(lo_a, iv, 0);
                let hi = self.load(hi_a, iv, 0);
                let tgt = self.word(lo, hi);
                self.account(cyc, maxpen);
                self.flush();
                let (v, tb) = self
                    .selected(pc)
                    .unwrap_or_else(|| (tgt, self.table(ts, self.sh.g.closed_at(pc))));
                self.emit(Opc::BranchInd, NONE, v, NONE, tb);
            }
            Ctl::Call { f, ret, to, c } => {
                let back = Ret {
                    ret: *ret,
                    to: *to,
                    port: arm.port,
                };
                self.call(&[*f], None, back, *c, chk, (cyc, maxpen));
            }
            Ctl::CallOp { f, ret, c } => {
                let lo = slot(self, Slot::B1, 1);
                self.emit(Opc::Copy, r1(OPLO), lo, NONE, 0);
                if self.op_hi(*f).is_none() {
                    let hi = slot(self, Slot::B2Inc, 1);
                    let hi = self.op(Opc::IntSub, 1, hi, k(1, 1));
                    self.emit(Opc::Copy, r1(OPHI), hi, NONE, 0);
                }
                let back = Ret::to(*ret, arm.port);
                self.call(&[*f], None, back, *c, chk, (cyc, maxpen));
            }
            Ctl::JmpOp(ts) => {
                let hi = self.op_hi(pc).map_or(r1(OPHI), |h| k(h as u32, 1));
                // The `JSR`'s cycles were counted at its call.
                let w = self.word(r1(OPLO), hi);
                self.flush();
                self.goto(pc, &Tg::Calc(ts.clone()), |_| w);
            }
            Ctl::CallInd { fs, ret, c } => {
                let tv = slot(self, Slot::Word, 2);
                let back = Ret::to(*ret, arm.port);
                self.call(fs, Some(tv), back, *c, chk, (cyc, maxpen));
            }
            Ctl::PushJmp { t: tg, ret } => {
                let ra = ret.wrapping_sub(encoding::CALL.bias) as u32;
                let tv = matches!(tg, Tg::Calc(_)).then(|| slot(self, Slot::Word, 2));
                self.push(k(ra >> 8, 1), &mut chk);
                self.push(k(ra & 0xff, 1), &mut chk);
                self.account(cyc, maxpen);
                let to = match tg {
                    Tg::At(a) => k(*a as u32, 2),
                    Tg::Calc(_) => tv.unwrap(),
                };
                self.check(chk, to);
                self.flush();
                self.goto(pc, tg, |_| tv.unwrap());
            }
            Ctl::BrkCall { f, ret } => self.brk_call(*f, *ret, chk, (cyc, maxpen)),
            Ctl::ReturnI => {
                self.emit(
                    Opc::IntAdd,
                    r1(R::SP),
                    r1(R::SP),
                    k(encoding::INTERRUPT.bytes.into(), 1),
                    0,
                );
                self.account(cyc, maxpen);
                self.flush();
                self.emit(Opc::Return, NONE, NONE, NONE, 0);
            }
            Ctl::Return => {
                if self.cont {
                    self.emit(Opc::Copy, r1(OPLO), reg(ABOVE, 1), NONE, 0);
                    self.emit(Opc::Copy, r1(OPHI), reg(ABOVE + 1, 1), NONE, 0);
                }
                self.emit(
                    Opc::IntAdd,
                    r1(R::SP),
                    r1(R::SP),
                    k(encoding::CALL.bytes.into(), 1),
                    0,
                );
                self.account(cyc, maxpen);
                self.flush();
                self.emit(Opc::Return, NONE, NONE, NONE, 0);
            }
            Ctl::Rts(ts) | Ctl::Rti(ts) => {
                if matches!(ctl, Ctl::Rti(_)) {
                    let _ = self.stack_ops(pc, encoding::PLP, &[]);
                }
                let lo = self.pull();
                let hi = self.pull();
                let mut tgt = self.word(lo, hi);
                if matches!(ctl, Ctl::Rts(_)) {
                    if !(exit == Exit::Static && self.host_return()) {
                        self.touch(tgt, NONE, Iv::full(2));
                    }
                    tgt = self.op(Opc::IntAdd, 2, tgt, k(encoding::CALL.bias.into(), 2));
                }
                self.account(cyc, maxpen);
                if matches!(ctl, Ctl::Rti(_)) && self.sh.g.pull_clear {
                    self.check(vec![(r1(R::D), Why::new(Kind::Decimal, pc))], tgt);
                }
                self.flush();
                self.exit_or(exit, tgt, |em| {
                    let (v, tb) = em
                        .selected(pc)
                        .unwrap_or_else(|| (tgt, em.table(ts, em.sh.g.closed_at(pc))));
                    em.emit(Opc::BranchInd, NONE, v, NONE, tb);
                });
            }
            Ctl::Brk(ts) => {
                let ra = pc.wrapping_add(encoding::INTERRUPT.saved) as u32;
                self.push(k(ra >> 8, 1), &mut chk);
                self.push(k(ra & 0xff, 1), &mut chk);
                let acc = [Access {
                    store: true,
                    addr: PAGE1,
                    val: Iv::full(1),
                    dummy: false,
                    back: false,
                    defd: false,
                    above: false,
                    ptr: None,
                    zone: false,
                    zfree: false,
                }];
                chk.extend(self.stack_ops(pc, encoding::PHP, &acc));
                self.emit(Opc::Copy, r1(R::I), k(1, 1), NONE, 0);
                let [lo, hi] = encoding::VECTOR;
                let vec = Iv {
                    lo: lo.into(),
                    hi: hi.into(),
                };
                let lo = self.load(k(vec.lo, 2), vec, 0);
                let hi = self.load(k(vec.hi, 2), vec, 0);
                let tgt = self.word(lo, hi);
                self.account(cyc, maxpen);
                self.check(chk, tgt);
                self.flush();
                // A vector no store may write is constant: its handlers are all it holds.
                let fixed = self.sh.g.closed_at(pc) && self.sh.constant(vec);
                let tb = self.table(ts, fixed);
                self.emit(Opc::BranchInd, NONE, tgt, NONE, tb);
            }
            Ctl::Jam => {
                self.flush();
                self.deopt(k(pc as u32, 2), vec![Why::new(Kind::Jam, pc)]);
            }
        }
    }
}
