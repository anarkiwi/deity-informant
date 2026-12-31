//! Block creation, entry dispatch and initial register values.

use super::{Em, NONE};
use crate::analysis::PAGE1_IV as PAGE1;
use crate::bank::BankMap;
use crate::func::{Key, H};
use crate::ir::{k, mem, r1, reg, Block, E, NREG, XREG};
use crate::why::{Kind, Why};
use di_pcode::{reg as R, Opc};

impl<'a> Em<'a, '_> {
    pub(super) fn new_block(&mut self, pc: u16) -> u32 {
        self.f.blocks.push(Block {
            pc,
            ..Block::default()
        });
        (self.f.blocks.len() - 1) as u32
    }
    /// The block of node `key`, queued for emission on first use; a deopt to its start if
    /// the plan has no such node.
    pub(super) fn block(&mut self, key: Key) -> u32 {
        let pc = key.0;
        if self.unrun(&key) {
            // Each path to an instruction that never ran leaves by its own deopt, naming the
            // instruction it leaves.
            let b = self.new_block(pc);
            let save = std::mem::replace(&mut self.cur, b as usize);
            let mut why = Why::new(Kind::Unrun, pc);
            why.from = Some(self.ipc);
            self.deopt(k(pc as u32, 2), vec![why]);
            self.cur = save;
            return b;
        }
        if let Some(&b) = self.blk.get(&key) {
            return b;
        }
        let b = self.new_block(pc);
        self.blk.insert(key, b);
        if self.plan.nodes.contains_key(&key) {
            self.f.blocks[b as usize].unrun_in =
                self.sh.g.joins.get(&pc).map_or(0, |q| q.len() as u32);
            self.queue.push_back(key);
        } else if self.plan.tails.contains(&key) {
            let save = std::mem::replace(&mut self.cur, b as usize);
            self.tail_call(key);
            self.cur = save;
        } else if let Some(c) = self.plan.insts.get(&key) {
            // The instance function holds the copy's instructions; the call only its site.
            let save = std::mem::replace(&mut self.cur, b as usize);
            let ipc = std::mem::replace(&mut self.ipc, 0);
            let inode = std::mem::replace(&mut self.inode, b + 1);
            self.inst_call(c, pc);
            (self.cur, self.ipc, self.inode) = (save, ipc, inode);
        } else if let Some(&j) = self.plan.inst.as_ref().and_then(|x| x.exits.get(&key)) {
            let save = std::mem::replace(&mut self.cur, b as usize);
            if self.plan.inst.as_ref().unwrap().exits.len() > 1 {
                self.emit(Opc::Copy, r1(XREG), k(j, 1), NONE, 0);
            }
            self.emit(Opc::Return, NONE, NONE, NONE, 0);
            self.cur = save;
        } else {
            let save = std::mem::replace(&mut self.cur, b as usize);
            self.deopt(k(pc as u32, 2), vec![Why::new(Kind::Path, pc)]);
            self.cur = save;
        }
        b
    }
    /// Whether the instruction of `key` never ran: an instance function's exit only where
    /// no copy's target ran, as each copy's call continues at its own.
    fn unrun(&self, key: &Key) -> bool {
        let cut = |p: u16| self.sh.g.cut.contains(p as usize);
        match self
            .plan
            .inst
            .as_ref()
            .and_then(|x| Some((x, *x.exits.get(key)?)))
        {
            Some((x, j)) => x.c.exits[j as usize].iter().all(|&p| cut(p)),
            None => cut(key.0),
        }
    }
    /// Whether `key` is entered by a block of its own: a node, a tail call, a copy's call or
    /// an instance function's exit.
    pub(super) fn planned(&self, key: &Key) -> bool {
        let p = self.plan;
        p.nodes.contains_key(key)
            || p.tails.contains(key)
            || p.insts.contains_key(key)
            || p.inst.as_ref().is_some_and(|x| x.exits.contains_key(key))
    }
    /// The node the current variant transfers to at `pc`.
    pub(super) fn key(&self, pc: u16) -> Key {
        self.succ
            .iter()
            .copied()
            .find(|s| s.0 == pc)
            .unwrap_or((pc, H::Unknown, self.nc))
    }
    /// The block of the current variant's successor at `pc`.
    pub(super) fn to(&mut self, pc: u16) -> u32 {
        self.block(self.key(pc))
    }
    /// The block of branch arm `pc` of the current instruction: a deopt of its own where the
    /// run facts record no transfer along it ([`crate::analysis::Graph::arms`]), in an instance function along
    /// it in no copy.
    pub(super) fn arm(&mut self, pc: u16) -> u32 {
        let from = self.ipc;
        let Some(arms) = self.sh.g.arms.as_ref() else {
            return self.to(pc);
        };
        let taken = match self.plan.inst.as_ref().filter(|_| self.mem.is_some()) {
            // In an instance function, an arm any copy's run takes is the class's.
            Some(x) => match (x.node.get(&from), x.node.get(&pc)) {
                (Some(&i), Some(&j)) => {
                    let (a, b) = (&x.c.nodes[i as usize].pcs, &x.c.nodes[j as usize].pcs);
                    // Each copy's own arm, and whether its run took it.
                    let own: Vec<(u16, u16, u16, bool)> = (a.iter().zip(b).enumerate())
                        .filter_map(|(c, e)| match e {
                            (Some(p), Some(q)) => {
                                Some((*p, c as u16, *q, arms.contains(&(*p, *q))))
                            }
                            _ => None,
                        })
                        .collect();
                    let any = own.iter().any(|t| t.3);
                    if any {
                        let left = own.iter().filter(|t| !t.3).map(|t| (t.0, t.1, t.2));
                        self.f.class_arms.extend(left);
                    }
                    any
                }
                _ => true,
            },
            None => arms.contains(&(from, pc)),
        };
        if taken {
            return self.to(pc);
        }
        let b = self.new_block(pc);
        let save = std::mem::replace(&mut self.cur, b as usize);
        let mut why = Why::new(Kind::Unrun, pc);
        why.from = Some(from);
        self.deopt(k(pc as u32, 2), vec![why]);
        self.cur = save;
        b
    }
    /// Whether branch arm `pc` of the current instruction is unreachable
    /// ([`crate::analysis::Graph::dead`]): in an instance function, in every copy holding the branch.
    pub(super) fn dead(&self, pc: u16) -> bool {
        let (from, dead) = (self.ipc, &self.sh.g.dead);
        if dead.is_empty() {
            return false;
        }
        match self.plan.inst.as_ref().filter(|_| self.mem.is_some()) {
            Some(x) => match (x.node.get(&from), x.node.get(&pc)) {
                (Some(&i), Some(&j)) => {
                    let (a, b) = (&x.c.nodes[i as usize].pcs, &x.c.nodes[j as usize].pcs);
                    let mut own = a.iter().zip(b).filter(|e| e.0.is_some()).peekable();
                    own.peek().is_some()
                        && own.all(|e| matches!(e, (Some(p), Some(q)) if dead.contains(&(*p, *q))))
                }
                _ => false,
            },
            None => dead.contains(&(from, pc)),
        }
    }

    /// Load every stack slot from memory before the entry, so the stack bytes a deopt after an
    /// SP-setting instruction writes back hold memory's values where this call did not push.
    pub(super) fn preload(&mut self) {
        let body = self.new_block(self.plan.pc);
        self.f.blocks.swap(0, body as usize);
        (self.cur, self.next) = (0, 0);
        let (pushed, n) = (self.slots, self.f.nslots as usize);
        for i in pushed.ones().take_while(|&i| i < n) {
            let i = i as u32;
            let a = self.op(Opc::IntSub, 2, reg(E, 2), k(i + 2, 2));
            let a = self.op(Opc::IntAnd, 2, a, k(0xff, 2));
            let a = self.op(Opc::IntOr, 2, a, k(PAGE1.lo, 2));
            let v = self.load(a, PAGE1, mem::STACK);
            self.emit(Opc::Copy, reg((NREG as u32 + i) as u16, 1), v, NONE, 0);
        }
        self.emit(Opc::Branch, NONE, NONE, NONE, body);
    }

    /// After an SP-setting instruction of an outermost plan: branch to the successor node at
    /// `pc` whose height SP is at relative to the entry (`E` is the entry SP + 2, compared
    /// without wrapping), restating SP as `E + height - 2` so its height is static again, else
    /// deopt.
    pub(super) fn sp_dispatch(&mut self, pc: u16) {
        self.n.sp_dispatch += 1;
        let s = self.zext(r1(R::SP), 2);
        let d = self.op(Opc::IntSub, 2, s, reg(E, 2));
        for &key in self.succ {
            if key.0 != pc || !self.planned(&key) {
                continue;
            }
            let H::Known(x) = key.1 else { unreachable!() };
            let rel = k((x - 2) as u32 & 0xffff, 2);
            let c = self.op(Opc::IntEqual, 1, d, rel);
            let arm = self.new_block(pc);
            self.f.blocks[arm as usize].check = true;
            self.emit(Opc::CBranch, NONE, c, NONE, arm);
            let save = std::mem::replace(&mut self.cur, arm as usize);
            self.emit(Opc::IntAdd, r1(R::SP), reg(E, 2), rel, 0);
            let b = self.block(key);
            self.emit(Opc::Branch, NONE, NONE, NONE, b);
            self.cur = save;
        }
        let why = Why {
            reg: Some(R::SP as u8),
            ..Why::new(Kind::Sp, self.ipc)
        };
        self.deopt(k(pc as u32, 2), vec![why]);
    }

    /// Branch to the node of `keys` at `pc` whose configuration the port registers select,
    /// else deopt at `pc`.
    pub(super) fn bank_dispatch(&mut self, pc: u16, keys: &[Key]) {
        let m = self.sh.bank.unwrap();
        self.n.bank_dispatch += 1;
        let (d, v) = self.port_regs(m);
        let nd = self.op(Opc::IntXor, 1, d, k(0xff, 1));
        let e = self.op(Opc::IntOr, 1, v, nd);
        let e = self.op(Opc::IntAnd, 1, e, k(m.mask as u32, 1));
        for &key in keys {
            if key.0 != pc || !self.plan.nodes.contains_key(&key) {
                continue;
            }
            let b = self.block(key);
            for sel in m.selectors(key.2) {
                let hit = self.op(Opc::IntEqual, 1, e, k(sel as u32, 1));
                self.emit(Opc::CBranch, NONE, hit, NONE, b);
            }
        }
        self.deopt(k(pc as u32, 2), vec![Why::new(Kind::Bank, self.ipc)]);
    }

    /// An outermost entry: with the port registers its calls were always entered with, check
    /// them and restate them (so their configuration folds), else dispatch on them.
    pub(super) fn entry_port(&mut self, m: &BankMap, regs: Option<(u8, u8)>, roots: &[Key]) {
        let pc = self.plan.pc;
        if let Some((d0, v0)) = regs {
            let (d, v) = self.port_regs(m);
            let bd = self.op(Opc::IntNotEqual, 1, d, k(d0 as u32, 1));
            let bv = self.op(Opc::IntNotEqual, 1, v, k(v0 as u32, 1));
            let bad = self.op(Opc::IntOr, 1, bd, bv);
            self.side_exit(bad, true, |em| {
                em.deopt(k(pc as u32, 2), vec![Why::new(Kind::Port, pc)])
            });
            self.emit(
                Opc::Store,
                NONE,
                k(m.dir as u32, 2),
                k(d0 as u32, 1),
                mem::RAM,
            );
            self.emit(
                Opc::Store,
                NONE,
                k(m.data as u32, 2),
                k(v0 as u32, 1),
                mem::RAM,
            );
        }
        self.bank_dispatch(pc, roots);
    }
}
