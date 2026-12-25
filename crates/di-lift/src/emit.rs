//! Emitting planned functions as P-Code blocks: templates with code cells read from memory,
//! opcode-cell dispatch, stack control as `CALL`/`RETURN`/`BRANCHIND`, pushes and pulls as
//! stack-slot registers, optional cycle accounting in the `CY` register, and guards that
//! deopt when an assumption fails.

use crate::analysis::{
    is_stack_op, operand_bytes, page1_check, Access, Check, Entry, Graph, Iv, Tg, Vars,
};
use crate::bank::{Back, BankMap};
use crate::dispatch::Index;
use crate::func::{Arm, Ctl, Exit, Key, Plan, H};
use crate::ir::{
    cy, k, mem, other, r1, reg, tmp, Block, Function, LOp, E, FCARRY, KREG, NREG, OPHI, OPLO, XREG,
};
use crate::vsa::NOREG;
use crate::why::{complement, Kind, Why};
use di_pcode::{reg as R, CtrlKind, Opc, PenKind, Slot, Space, Template, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::VecDeque;

const NONE: Vn = Vn::NONE;
use crate::ptr::PAGE1_IV as PAGE1;

/// Program-wide facts the emitter consults.
pub struct Shared<'a> {
    pub img: &'a [u8; 0x10000],
    pub g: &'a Graph,
    pub volatile: &'a [(u32, u32)],
    /// Prefix counts of the bytes taken as constant: code (`code - cells`) and tables.
    pub constcode: Vec<u32>,
    /// Only pushes and pulls reach page 1, given a check before every other access that may.
    pub private: bool,
    /// Pushes and return addresses are also stored to memory (a load may read page 1).
    pub shadow: bool,
    /// Functions whose pushes and pulls are stack-slot registers.
    pub promote: FixedBitSet,
    /// Functions in a call-graph cycle.
    pub recursive: FixedBitSet,
    /// Count cycles.
    pub cycles: bool,
    /// Function index of each callee per entry configuration.
    pub fidx: FxHashMap<(u16, u8), u32>,
    /// Function index of each instance function by class.
    pub ifidx: Vec<u32>,
    /// The bank map (none: flat memory).
    pub bank: Option<&'a BankMap>,
    /// Callees whose returns must check their return address (they may store into page 1).
    pub ret_guard: FixedBitSet,
    /// Callees that pull and push back their return address: their calls keep it in memory
    /// and continue where it then points.
    pub above: FixedBitSet,
    /// Continuation functions ([`Function::cont`]): callees of `above` entered only by calls,
    /// with the stack private.
    pub cont: FixedBitSet,
    /// Per function: the slot indices whose stack bytes it keeps in slot registers.
    pub slots: Vec<FixedBitSet>,
    /// Per function: the carried indices it holds ([`crate::carry`]).
    pub carries: Vec<crate::carry::Carries>,
    /// The `[lo, hi]` page-1 addresses each instruction reached in the facts.
    pub seen: FxHashMap<u16, (u16, u16)>,
    /// With a declared entry SP and a private stack, the addresses the stack may hold: only
    /// stores that may hit them are checked (loads read the shadowed bytes exactly).
    pub stack: Option<Iv>,
    /// The volatile addresses whose reads have effects (none: all).
    pub sensitive: Option<&'a [u16]>,
    /// Operand pairs read as another pair plus a constant: `lo -> (g, delta)`.
    pub alias: FxHashMap<u16, (u16, u16)>,
    /// The bytes data operands are read from memory at: the cells and the bytes the host's
    /// init holds ([`crate::Opts::held`]), whose values are data the program has, not code.
    pub read: FixedBitSet,
    /// The memory map's accesses read 0 or store nothing outside their objects
    /// ([`crate::Opts::overrun_zero`]).
    pub zero: bool,
    /// The store instructions made only inside their objects ([`crate::Opts::guarded`]).
    pub guarded: FxHashSet<u16>,
}

impl Shared<'_> {
    fn volatile(&self, a: Iv) -> bool {
        self.volatile.iter().any(|&(lo, hi)| a.meets(lo, hi))
    }
    fn hits_code(&self, a: Iv) -> bool {
        let hi = (a.hi as usize).min(0xffff) + 1;
        self.constcode[hi] > self.constcode[a.lo as usize]
    }
    /// Whether every byte of `a` is constant code.
    fn constant(&self, a: Iv) -> bool {
        let hi = (a.hi as usize).min(0xffff) + 1;
        self.constcode[hi] - self.constcode[a.lo as usize] == (hi - a.lo as usize) as u32
    }
}

/// Inclusive runs of the values `vs`.
fn runs(vs: impl IntoIterator<Item = u32>) -> Vec<(u32, u32)> {
    let mut v: Vec<u32> = vs.into_iter().collect();
    v.sort_unstable();
    v.dedup();
    crate::inclusive_runs(v)
}

/// Prefix counts over a bitset of 65536 bits.
pub fn prefix(b: &FixedBitSet) -> Vec<u32> {
    let mut p = vec![0u32; 0x10001];
    for i in 0..0x10000 {
        p[i + 1] = p[i] + b.contains(i) as u32;
    }
    p
}

/// How a call returns ([`Em::call`]): to `ret`, continuing at `to` (past it when the callee
/// returns past inline arguments), dispatched on the bank configuration where `port`.
#[derive(Clone, Copy)]
struct Ret {
    ret: u16,
    to: u16,
    port: bool,
}

impl Ret {
    /// Returning to and continuing at `ret`.
    fn to(ret: u16, port: bool) -> Self {
        Ret { ret, to: ret, port }
    }
}

struct Em<'a, 'b> {
    sh: &'a Shared<'b>,
    plan: &'a Plan,
    f: Function,
    blk: FxHashMap<Key, u32>,
    queue: VecDeque<Key>,
    /// Height of the node being emitted and the successors of its current variant.
    nh: H,
    /// Configuration of the node being emitted.
    nc: u8,
    succ: &'a [Key],
    cur: usize,
    next: u32,
    /// Cycles accounted but not yet added to `CY`: a constant and 4-byte values.
    pend: (u32, Vec<Vn>),
    /// Stack height of the current instruction relative to the function entry, when its
    /// pushes and pulls are stack slots.
    h: Option<i32>,
    promote: bool,
    /// A continuation function: the two bytes above the entry are [`ABOVE`] registers.
    cont: bool,
    slots: &'a FixedBitSet,
    n: Counts,
    /// The block the current instruction started in.
    istart: u32,
    /// The address of the instruction being emitted.
    ipc: u16,
    /// The plan node being emitted ([`LOp::node`]).
    inode: u32,
    /// The decimal flag may be set at the current instruction.
    dec: bool,
    /// The current instruction's checks include a code check: the code a deopt resumes may
    /// have changed, so it hands over every register.
    coded: bool,
    /// In an instance function: the start the current node is keyed by, its length and each
    /// copy's start (`None`: a copy that does not run it).
    mem: Option<(u16, u16, Vec<Option<u16>>)>,
    carries: &'a crate::carry::Carries,
    /// Whether the current access lies outside the object the memory map keeps it in, when
    /// that skips it ([`Shared::zero`]): its own checks hold only where it is made.
    skip: Vn,
    /// The flags of the current access when skipped ([`mem::zero`]), else 0.
    zflags: u32,
}

/// What emitting a function produced.
#[derive(Clone, Copy, Debug, Default)]
pub struct Counts {
    /// Instruction variants and their template ops.
    pub insns: usize,
    pub raw: usize,
    pub code_guards: usize,
    pub stack_guards: usize,
    pub ptr_guards: usize,
    pub obj_guards: usize,
    pub zone_guards: usize,
    pub slot_ops: usize,
    /// Dispatches on SP after SP-setting instructions.
    pub sp_dispatch: usize,
    /// Dispatches on the bank configuration at entries and after port writes.
    pub bank_dispatch: usize,
}

impl crate::ir::Stats {
    /// Adds what emitting one function produced.
    pub fn tally(&mut self, n: &Counts) {
        self.insns += n.insns;
        self.raw_ops += n.raw;
        self.code_guards += n.code_guards;
        self.stack_guards += n.stack_guards;
        self.ptr_guards += n.ptr_guards;
        self.obj_guards += n.obj_guards;
        self.zone_guards += n.zone_guards;
        self.slot_ops += n.slot_ops;
        self.sp_dispatch += n.sp_dispatch;
        self.bank_dispatch += n.bank_dispatch;
    }
}

/// Emit planned function `fi`.
/// `entry_port` is the port registers every call of an outermost plan was seen entered with,
/// when they were always the same.
pub fn emit(
    sh: &Shared,
    plan: &Plan,
    entry: Option<&Entry>,
    entry_port: Option<(u8, u8)>,
    fi: usize,
) -> (Function, Counts) {
    let _span = crate::prof::span("emit");
    let mut em = Em {
        sh,
        plan,
        f: Function {
            pc: plan.pc,
            top: plan.top,
            recursive: sh.recursive.contains(fi),
            copies: plan.inst.as_ref().map_or(Vec::new(), |x| {
                (0..x.c.copies()).map(|k| x.c.entry(k)).collect()
            }),
            copy_pcs: plan.inst.as_ref().map_or(Vec::new(), |x| {
                x.c.nodes
                    .iter()
                    .map(|n| n.pcs.iter().map(|p| p.unwrap_or(0)).collect())
                    .collect()
            }),
            ..Function::default()
        },
        blk: FxHashMap::default(),
        queue: VecDeque::new(),
        nh: H::Known(0),
        nc: 0,
        succ: &[],
        cur: 0,
        next: 0,
        pend: (0, Vec::new()),
        h: None,
        promote: sh.promote.contains(fi),
        cont: sh.cont.contains(fi),
        slots: &sh.slots[fi],
        n: Counts::default(),
        istart: 0,
        ipc: 0,
        inode: 0,
        dec: false,
        coded: false,
        mem: None,
        carries: &sh.carries[fi],
        skip: NONE,
        zflags: 0,
    };
    em.new_block(plan.pc);
    if em.cont {
        em.emit(Opc::Copy, reg(ABOVE, 1), r1(OPLO), NONE, 0);
        em.emit(Opc::Copy, reg(ABOVE + 1, 1), r1(OPHI), NONE, 0);
    }
    // The entry's declared register values, guarded before anything the entry makes: one
    // value is then a constant, a run of values a range check, others a test of each.
    for (i, vals) in entry.into_iter().flat_map(|e| &e.regs) {
        let (Some(&lo), Some(&hi)) = (vals.iter().min(), vals.iter().max()) else {
            continue;
        };
        let bad = if lo == hi {
            em.op(Opc::IntNotEqual, 1, r1(*i), k(lo as u32, 1))
        } else if (hi - lo) as usize + 1 == vals.len() {
            let off = em.op(Opc::IntSub, 1, r1(*i), k(lo as u32, 1));
            em.op(Opc::IntLessEqual, 1, k((hi - lo) as u32 + 1, 1), off)
        } else {
            let ne = |em: &mut Em, v: u8| em.op(Opc::IntNotEqual, 1, r1(*i), k(v as u32, 1));
            let first = ne(&mut em, vals[0]);
            vals[1..].iter().fold(first, |c, &v| {
                let n = ne(&mut em, v);
                em.op(Opc::IntAnd, 1, c, n)
            })
        };
        let why = Why {
            reg: Some(*i as u8),
            ok: runs(vals.iter().map(|&v| v as u32)),
            seen: em.seen(plan.pc, *i),
            ..Why::new(Kind::Entry, plan.pc)
        };
        em.guard(bad, plan.pc, vec![why]);
        if lo == hi {
            em.emit(Opc::Copy, r1(*i), k(lo as u32, 1), NONE, 0);
        }
    }
    if let Some(s) = plan.sp {
        let bad = em.op(Opc::IntNotEqual, 1, r1(R::SP), k(s as u32, 1));
        let why = Why {
            reg: Some(R::SP as u8),
            ok: vec![(s as u32, s as u32)],
            ..Why::new(Kind::EntrySp, plan.pc)
        };
        em.guard(bad, plan.pc, vec![why]);
        em.emit(Opc::Copy, r1(R::SP), k(s as u32, 1), NONE, 0);
    }
    if plan.top {
        let pre =
            sh.g.prot
                .pre
                .get(&plan.pc)
                .into_iter()
                .flat_map(|b| b.ones());
        let mut bad: Vec<(Vn, Why)> = pre.map(|q| em.window(q as u8)).collect();
        for &c in sh.g.objs.pre.get(&plan.pc).into_iter().flatten() {
            let q = c.q as u32;
            bad.push(em.obj_bad(k(q, 2), Iv { lo: q, hi: q + 1 }, c, "entry"));
        }
        let (bad, mut whys): (Vec<Vn>, Vec<Why>) = bad.into_iter().unzip();
        for w in &mut whys {
            w.at = plan.pc;
        }
        if let Some(c) = bad.into_iter().reduce(|a, b| em.op(Opc::IntOr, 1, a, b)) {
            em.guard(c, plan.pc, whys);
        }
    }
    let roots: Vec<Key> = plan
        .entry
        .iter()
        .map(|&c| (plan.pc, H::Known(0), c))
        .collect();
    match (sh.bank, plan.top) {
        (Some(m), true) => em.entry_port(m, entry_port, &roots),
        _ => {
            let b = em.block(roots[0]);
            em.emit(Opc::Branch, NONE, NONE, NONE, b);
        }
    }
    while let Some(key) = em.queue.pop_front() {
        em.cur = em.blk[&key] as usize;
        em.next = 0;
        em.node(key);
    }
    if em.n.sp_dispatch > 0 && em.f.nslots > 0 {
        em.preload();
    }
    if em.promote {
        em.f.slotted = em.slots.clone();
    }
    if em.cont {
        em.f.cont = Some(em.f.nslots);
        let to = NREG as u32 + em.f.nslots;
        em.f.nslots += 2;
        remap(&mut em.f.blocks, ABOVE as u32..ABOVE as u32 + 2, to);
    }
    em.f.ncarries = em.carries.regs.len() as u32;
    if em.f.ncarries > 0 {
        let to = NREG as u32 + em.f.nslots;
        remap(
            &mut em.f.blocks,
            CARRY as u32..CARRY as u32 + em.f.ncarries,
            to,
        );
    }
    (em.f, em.n)
}

/// A check after an object's pointer is defined: its pair's address, bytes, check and whether
/// its access is skipped ([`Em::skip`]).
type After = (Vn, Iv, crate::objects::ObjChk, Vn);

/// Renumbers the registers `from` of `blocks`' ops to start at `to`.
fn remap(blocks: &mut [Block], from: std::ops::Range<u32>, to: u32) {
    let at = |v: Vn| match v.space() {
        Space::Reg if from.contains(&v.off()) => {
            reg((v.off() - from.start + to) as u16, v.size() as u8)
        }
        _ => v,
    };
    for op in blocks.iter_mut().flat_map(|b| &mut b.ops) {
        op.out = at(op.out);
        op.ins = op.ins.map(at);
    }
}

/// The register a continuation function's low return-address byte is emitted in (the high
/// byte's is the next), numbered past its stack slots once they are known.
const ABOVE: u16 = NREG as u16 + 0x100;
/// The register a function's first carry ([`crate::carry`]) is emitted in, numbered past its
/// stack slots once they are known.
const CARRY: u16 = NREG as u16 + 0x200;

impl<'a> Em<'a, '_> {
    fn new_block(&mut self, pc: u16) -> u32 {
        self.f.blocks.push(Block {
            pc,
            ..Block::default()
        });
        (self.f.blocks.len() - 1) as u32
    }
    /// The block of node `key`, queued for emission on first use; a deopt to its start if
    /// the plan has no such node.
    fn block(&mut self, key: Key) -> u32 {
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
    fn planned(&self, key: &Key) -> bool {
        let p = self.plan;
        p.nodes.contains_key(key)
            || p.tails.contains(key)
            || p.insts.contains_key(key)
            || p.inst.as_ref().is_some_and(|x| x.exits.contains_key(key))
    }
    /// The node the current variant transfers to at `pc`.
    fn key(&self, pc: u16) -> Key {
        self.succ
            .iter()
            .copied()
            .find(|s| s.0 == pc)
            .unwrap_or((pc, H::Unknown, self.nc))
    }
    /// The block of the current variant's successor at `pc`.
    fn to(&mut self, pc: u16) -> u32 {
        self.block(self.key(pc))
    }
    /// The block of branch arm `pc` of the current instruction: a deopt of its own where the
    /// run facts record no transfer along it ([`Graph::arms`]), in an instance function along
    /// it in no copy.
    fn arm(&mut self, pc: u16) -> u32 {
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
    /// ([`Graph::dead`]): in an instance function, in every copy holding the branch.
    fn dead(&self, pc: u16) -> bool {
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
    /// A temporary; numbering restarts per instruction start, as temporaries never outlive
    /// the blocks one instruction start emits.
    fn temp(&mut self, size: u8) -> Vn {
        self.next += 1;
        self.f.ntemps = self.f.ntemps.max(self.next);
        tmp((self.next - 1) as u16, size)
    }
    fn emit(&mut self, opc: Opc, out: Vn, a: Vn, b: Vn, aux: u32) {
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
        self.f.blocks[self.cur].ops.push(op);
    }
    /// The tag ([`LOp::why`]) of an exit standing for `whys`.
    fn exit(&mut self, whys: Vec<Why>) -> u32 {
        let at = self.f.whys.len() as u32;
        self.f.exits.push((at..at + whys.len() as u32).collect());
        self.f.whys.extend(whys);
        self.f.exits.len() as u32
    }
    /// The values the analysis finds register `r` (`A`, `X` or `Y`) holds at `pc`.
    fn seen(&self, pc: u16, r: usize) -> Option<crate::vsa::Bits> {
        let held = self.sh.g.regs.get(&pc).filter(|_| r < 3);
        held.map(|x| crate::vsa::Bits::from_words(x[r]))
    }
    /// `opc(a, b)` into a fresh temporary of `size` bytes.
    fn op(&mut self, opc: Opc, size: u8, a: Vn, b: Vn) -> Vn {
        let t = self.temp(size);
        self.emit(opc, t, a, b, 0);
        t
    }
    fn zext(&mut self, v: Vn, size: u8) -> Vn {
        if v.space() == Space::Const {
            k(v.off(), size)
        } else {
            self.op(Opc::IntZext, size, v, NONE)
        }
    }
    fn load(&mut self, addr: Vn, iv: Iv, flags: u32) -> Vn {
        let t = self.temp(1);
        self.load_into(t, addr, iv, flags);
        t
    }
    /// `out = LOAD addr` (interval `iv`) as the current configuration maps it: a ROM byte
    /// is a constant, a read of the port's data cell is computed from its registers.
    fn load_into(&mut self, out: Vn, addr: Vn, iv: Iv, flags: u32) {
        let Some(m) = self.sh.bank else {
            let f = flags | self.vflag(iv);
            return self.emit(Opc::Load, out, addr, NONE, f);
        };
        match self.backing(m, iv) {
            Some(Back::Rom) => match iv.value() {
                Some(a) => {
                    self.emit(Opc::Copy, out, k(m.rom[a as usize] as u32, 1), NONE, 0);
                    self.unless_skipped(out);
                }
                None => self.emit(Opc::Load, out, addr, NONE, flags | mem::ROM),
            },
            _ if iv.value() == Some(m.data as u32) => {
                let (d, v) = self.port_regs(m);
                let hi = self.op(Opc::IntAnd, 1, v, d);
                let nd = self.op(Opc::IntXor, 1, d, k(0xff, 1));
                let lo = self.op(Opc::IntAnd, 1, nd, k(m.pull as u32, 1));
                self.emit(Opc::IntOr, out, hi, lo, 0);
                self.unless_skipped(out);
            }
            b => {
                let f = flags | self.bflags(b, iv);
                self.emit(Opc::Load, out, addr, NONE, f);
            }
        }
    }
    /// The port's direction and data registers (the RAM under its cells).
    fn port_regs(&mut self, m: &BankMap) -> (Vn, Vn) {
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
    fn backing(&self, m: &BankMap, iv: Iv) -> Option<Back> {
        let b = m.back(self.nc, iv.lo as u16);
        let port = iv.meets(m.data as u32, m.data as u32 + 1) && iv.value().is_none();
        ((iv.lo >> 8..=iv.hi.min(0xffff) >> 8).all(|p| m.back(self.nc, (p << 8) as u16) == b)
            && !port)
            .then_some(b)
    }
    /// Add jump table `t`, closed or not; its index.
    fn push_table(&mut self, t: Vec<(u16, u32)>, closed: bool) -> u32 {
        self.f.tables.push(t);
        let i = self.f.tables.len() - 1;
        self.f.closed.grow(i + 1);
        self.f.closed.set(i, closed);
        i as u32
    }
    /// Store flags for interval `iv` in the current configuration.
    fn store_flags(&mut self, iv: Iv) -> u32 {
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
    fn slot(&mut self, d: i32) -> Option<Vn> {
        if self.cont && self.h.is_some() && (1..=2).contains(&d) {
            self.n.slot_ops += 1;
            return Some(reg(ABOVE + d as u16 - 1, 1));
        }
        let i = u32::try_from(-d)
            .ok()
            .filter(|&i| i < 0x100 && self.h.is_some() && self.slots.contains(i as usize))?;
        self.f.nslots = self.f.nslots.max(i + 1);
        self.n.slot_ops += 1;
        Some(reg((NREG as u32 + i) as u16, 1))
    }
    /// Whether an access at `addr` from the current node may hit a stack byte kept out of
    /// memory (none unless the stack is private).
    fn kept(&self, addr: Iv) -> bool {
        self.sh.private && self.plan.kept(self.slots, self.nh, addr)
    }
    /// Whether `addr` lies in a zone (page 1 or a volatile page), from its high byte.
    fn in_zone(&mut self, addr: Vn) -> Vn {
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
    fn page1_guard(&mut self, addr: Vn, iv: Iv, pc: u16, allow: Option<Iv>) {
        let page = self.op(Opc::IntAnd, 2, addr, k(0xff00, 2));
        let mut hit = self.op(Opc::IntEqual, 1, page, k(0x100, 2));
        if let Some(r) = allow {
            let off = self.op(Opc::IntSub, 2, addr, k(r.lo, 2));
            let out = self.op(Opc::IntLess, 1, k(r.hi - r.lo, 2), off);
            hit = self.op(Opc::IntAnd, 1, hit, out);
        }
        let mut ok = complement(vec![(0x100, 0x1ff)], 0xffff);
        ok.extend(allow.map(|r| (r.lo, r.hi)));
        ok.sort_unstable();
        self.stack_guard(hit, iv, pc, ok);
    }
    /// Deopt to `pc`, replaying the instruction, when `hit` holds for the access at an
    /// address in `iv`, a stack guard letting the addresses `ok` pass.
    fn stack_guard(&mut self, hit: Vn, iv: Iv, pc: u16, ok: Vec<(u32, u32)>) {
        self.n.stack_guards += 1;
        let hit = self.made(hit);
        let why = Why {
            ok,
            addr: Some(iv),
            ..Why::new(Kind::Stack, pc)
        };
        self.replay_guard(hit, pc, vec![why]);
    }
    /// A `CALL` of `fs[0]`, or with `tv` a `BRANCHIND` on `tv` to a `CALL` of each of `fs`
    /// (every target when the jump is resolved from the code), entered in configuration `c`
    /// and returning as `back` says.
    fn call(
        &mut self,
        fs: &[u16],
        tv: Option<Vn>,
        back: Ret,
        c: u8,
        mut chk: Vec<(Vn, Why)>,
        (cyc, maxpen): (u32, u32),
    ) {
        let Ret { ret, to, port } = back;
        let ra = ret.wrapping_sub(1) as u32;
        // In an instance function the return address is the current copy's.
        let (rav, rlo, rhi) = match self.mem.clone() {
            Some((rep, _, _)) => {
                let w = self.here(rep as u32 + 2, 2);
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
                self.emit(Opc::IntSub, r1(R::SP), r1(R::SP), k(2, 1), 0);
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
            let a = em.op(Opc::IntOr, 2, a, k(0x100, 2));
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
            let t = self.op(Opc::IntAdd, 2, w, k(1, 2));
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
                let t = em.op(Opc::IntAdd, 2, w, k(1, 2));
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
    fn brk_call(&mut self, f: u16, ret: u16, mut chk: Vec<(Vn, Why)>, (cyc, maxpen): (u32, u32)) {
        const FLAGS: [(usize, u32); 6] = [
            (R::C, 0),
            (R::Z, 1),
            (R::I, 2),
            (R::D, 3),
            (R::V, 6),
            (R::N, 7),
        ];
        let mut p = k(0x30, 1);
        for (r, b) in FLAGS {
            let sh = self.op(Opc::IntLeft, 1, r1(r), k(b, 1));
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
            em.op(Opc::IntOr, 2, a, k(0x100, 2))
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
        for (r, b) in FLAGS {
            let v = self.op(Opc::IntRight, 1, pv, k(b, 1));
            self.emit(Opc::IntAnd, r1(r), v, k(1, 1), 0);
        }
        let b = self.to(ret);
        self.emit(Opc::Branch, NONE, NONE, NONE, b);
    }
    /// A tail call of `key`'s function: a `CALL` at the entry SP (no return address; the
    /// callee's `RETURN` pulls this function's), then this function's return at the height the
    /// callee left SP: a `RETURN`, or an outermost plan's exit through the address its caller
    /// pushed.
    fn tail_call(&mut self, key: Key) {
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
            let lo = self.op(Opc::IntOr, 2, lo, k(0x100, 2));
            let lo = self.load(lo, PAGE1, mem::STACK);
            let tgt = self.word(lo, hi);
            if !self.host_return() {
                self.touch(tgt, NONE, Iv::full(2));
            }
            let tgt = self.op(Opc::IntAdd, 2, tgt, k(1, 2));
            self.emit(Opc::Return, NONE, tgt, NONE, 0);
        } else {
            self.emit(Opc::Return, NONE, NONE, NONE, 0);
        }
        (self.nh, self.nc, self.h) = (nh, nc, h);
    }
    /// A call of an instance function for copy `c.k` entered at `pc`, at the caller's SP (no
    /// return address) and the call alone naming `pc` as its site, then the node of the exit
    /// it left by.
    fn inst_call(&mut self, c: &crate::func::Icall, pc: u16) {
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
    /// In an instance function, the value `vals[i]` copy `i` has (`None`: a copy that never
    /// computes it), as `size` bytes from the copy index: a constant, `a + s * k` where the
    /// values are affine in it, else `v0 + sum((k == i) * (vi - v0))`.
    fn fam(&mut self, vals: &[Option<u32>], size: u8) -> Vn {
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
    fn code_read(&self, opc: u8, ai: usize) -> Option<Vec<Option<u32>>> {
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
    fn here(&mut self, pc: u32, d: u32) -> Vn {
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
    /// Deopt to `pc` before the access at `addr` (interval `iv`) when it lies in `r`.
    fn range_guard(&mut self, addr: Vn, iv: Iv, pc: u16, r: Iv) {
        let off = self.op(Opc::IntSub, 2, addr, k(r.lo, 2));
        let hit = self.op(Opc::IntLess, 1, off, k(r.hi - r.lo + 1, 2));
        self.stack_guard(hit, iv, pc, complement(vec![(r.lo, r.hi)], 0xffff));
    }
    /// Whether an access in `iv` may reach a volatile address in the current configuration.
    fn reaches(&self, iv: Iv) -> bool {
        self.sh.volatile(iv)
            && self
                .sh
                .bank
                .is_none_or(|m| !matches!(self.backing(m, iv), Some(Back::Ram | Back::Rom)))
    }
    /// A throw-away read of `addr` (interval `iv`) when `pred` holds (none: always), emitted
    /// only where it may reach a volatile address: elsewhere it has no effect.
    fn touch(&mut self, addr: Vn, pred: Vn, iv: Iv) {
        let felt = |s: &[u16]| s.iter().any(|&a| iv.meets(a as u32, a as u32 + 1));
        if !self.reaches(iv) || self.sh.sensitive.is_some_and(|s| !felt(s)) {
            return;
        }
        let f = self.store_flags(iv);
        self.emit(Opc::Load, NONE, addr, pred, f);
    }
    /// The entry's return address is still the host's (`Program.call`'s `$0001`, never
    /// volatile) at an exit: nothing but pushes reaches page 1 and none lands above the entry.
    fn host_return(&self) -> bool {
        let p = self.plan;
        self.sh.private
            && p.top
            && !p.sets_sp
            && p.nodes.keys().all(|k| matches!(k.1, H::Known(h) if h <= 0))
    }
    fn touch_at(&mut self, a: u16, pred: Vn) {
        self.touch(k(a as u32, 2), pred, Iv::exact(a as u32));
    }
    /// The throw-away read of the address an `RTS` pulled (`ra`, interval `iv`), made after
    /// the `RTS` in a caller: with cycles, at the `RTS`'s start cycle.
    fn touch_ret(&mut self, ra: Vn, iv: Iv) {
        if !self.reaches(iv) {
            return;
        }
        let rts = Template::of(0x60).cyc as u32;
        if self.sh.cycles {
            self.emit(Opc::IntSub, cy(), cy(), k(rts, 4), 0);
        }
        self.touch(ra, NONE, iv);
        if self.sh.cycles {
            self.emit(Opc::IntAdd, cy(), cy(), k(rts, 4), 0);
        }
    }
    fn vflag(&mut self, iv: Iv) -> u32 {
        if self.sh.volatile(iv) {
            self.flush();
            mem::VOLATILE
        } else {
            0
        }
    }
    /// Add the pending cycles to `CY`.
    fn flush(&mut self) {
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
    fn account(&mut self, cyc: u32, maxpen: u32) {
        if !self.sh.cycles {
            return;
        }
        self.pend.0 += cyc;
        self.f.blocks[self.cur].maxcyc += cyc + maxpen;
    }
    /// Leave for the reference at `pc`, the exit standing for `whys`.
    fn deopt(&mut self, pc: Vn, whys: Vec<Why>) {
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
    /// Check `c` of the current access, holding only where the access is made ([`Em::skip`]).
    fn made(&mut self, c: Vn) -> Vn {
        if self.skip.is_none() {
            return c;
        }
        let ok = self.op(Opc::IntXor, 1, self.skip, k(1, 1));
        self.op(Opc::IntAnd, 1, c, ok)
    }
    /// `v` where the current access is made, 0 where it is skipped ([`Em::skip`]).
    fn unless_skipped(&mut self, v: Vn) {
        if !self.skip.is_none() {
            let ok = self.op(Opc::IntXor, 1, self.skip, k(1, 1));
            let all = self.op(Opc::IntSub, 1, k(0, 1), ok);
            self.emit(Opc::IntAnd, v, v, all, 0);
        }
    }
    /// `x | c` (one byte), `c` alone when `x` is [`NONE`].
    fn or(&mut self, x: Vn, c: Vn) -> Vn {
        match x.is_none() {
            true => c,
            false => self.op(Opc::IntOr, 1, x, c),
        }
    }
    /// Deopt to `pc`, the exit standing for `whys`, when `cond` holds (a soft exit).
    fn guard(&mut self, cond: Vn, pc: u16, whys: Vec<Why>) -> u32 {
        self.side_exit(cond, true, |em| em.deopt(k(pc as u32, 2), whys))
    }
    /// [`Self::guard`] whose exit replays the current instruction.
    fn replay_guard(&mut self, cond: Vn, pc: u16, whys: Vec<Why>) {
        let x = self.guard(cond, pc, whys);
        self.f.blocks[x as usize].replay = Some(self.istart);
    }
    /// Leave through a new block when `cond` holds (the block sees the pending cycles), and
    /// continue in a fresh block. A `soft` exit's deopt state is what the continuation would
    /// run from.
    fn side_exit(&mut self, cond: Vn, soft: bool, body: impl FnOnce(&mut Self)) -> u32 {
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
    /// The table of `BRANCHIND` targets `ts`, closed when they are every target the jump may
    /// take (`all`) and every one is planned.
    fn table(&mut self, ts: &[u16], all: bool) -> u32 {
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
    fn selected(&mut self, pc: u16) -> Option<(Vn, u32)> {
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
    fn selected_call(&mut self, pc: u16, t: &[(u16, u32)]) -> Option<(Vn, u32)> {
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
    fn carry(&mut self, pc: u16) {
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
    fn goto(&mut self, pc: u16, t: &Tg, calc: impl FnOnce(&mut Self) -> Vn) {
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
    fn op_hi(&self, key: u16) -> Option<u8> {
        let g = self.sh.g;
        let his: std::collections::BTreeSet<Option<u8>> = g
            .dispatch
            .iter()
            .filter(|e| e.1 .0 == key)
            .map(|(&s, _)| {
                let a = s.wrapping_add(2) as usize;
                (!g.cells.contains(a)).then(|| self.sh.img[a])
            })
            .collect();
        match his.into_iter().collect::<Vec<_>>()[..] {
            [Some(h)] => Some(h),
            _ => None,
        }
    }
    fn sp_addr(&mut self) -> Vn {
        let z = self.zext(r1(R::SP), 2);
        self.op(Opc::IntOr, 2, z, k(0x100, 2))
    }
    fn store_stack(&mut self, v: Vn) -> Vn {
        let a = self.sp_addr();
        let flags = mem::STACK | self.store_flags(PAGE1);
        self.emit(Opc::Store, NONE, a, v, flags);
        a
    }
    fn push(&mut self, v: Vn, chk: &mut Vec<(Vn, Why)>) {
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
    fn pull(&mut self) -> Vn {
        self.emit(Opc::IntAdd, r1(R::SP), r1(R::SP), k(1, 1), 0);
        self.h = self.h.map(|h| h + 1);
        if let Some(s) = self.h.and_then(|h| self.slot(h)) {
            return self.op(Opc::Copy, 1, s, NONE);
        }
        let a = self.sp_addr();
        self.load(a, PAGE1, mem::STACK)
    }
    /// `hi << 8 | lo` as a 2-byte value.
    fn word(&mut self, lo: Vn, hi: Vn) -> Vn {
        let h = self.zext(hi, 2);
        let h = self.op(Opc::IntLeft, 2, h, k(8, 1));
        let l = self.zext(lo, 2);
        self.op(Opc::IntOr, 2, h, l)
    }
    /// Whether the pointer pair at `q` is in its window, read from memory.
    fn window(&mut self, q: u8) -> (Vn, Why) {
        let t = self.sh.g.prot.win[q as usize].unwrap() as u32;
        let ld = |em: &mut Self, a: u8| em.load(k(a as u32, 2), Iv::exact(a as u32), 0);
        let lo = ld(self, q);
        let hi = ld(self, q.wrapping_add(1));
        let p = self.word(lo, hi);
        self.n.ptr_guards += 1;
        let mut bad = NONE;
        let mut runs = Vec::new();
        for &(zl, zh) in &self.sh.g.zones {
            let lo = zl.wrapping_sub(t) & 0xffff;
            let hi = lo + zh - zl + t - 1;
            runs.push((lo, hi.min(0xffff)));
            if hi > 0xffff {
                runs.push((0, hi - 0x10000));
            }
            let off = self.op(Opc::IntSub, 2, p, k(zl.wrapping_sub(t) & 0xffff, 2));
            let c = self.op(Opc::IntLess, 1, off, k(zh - zl + t, 2));
            bad = self.or(bad, c);
        }
        let why = Why {
            pair: Some(q),
            ok: complement(runs, 0xffff),
            ..Why::new(Kind::Window, self.ipc)
        };
        (bad, why)
    }
    /// Whether the pointer of the pair at `at` (its bytes in `iv`), plus the flag `c.flag`
    /// times 256, lies outside object `c.obj`: with `c.of`, the pointer plus `Y`.
    fn obj_bad(
        &mut self,
        at: Vn,
        iv: Iv,
        c: crate::objects::ObjChk,
        def: &'static str,
    ) -> (Vn, Why) {
        use crate::objects::Of;
        let lo = self.load(
            at,
            Iv {
                hi: iv.hi - 1,
                ..iv
            },
            0,
        );
        let a1 = self.op(Opc::IntAdd, 2, at, k(1, 2));
        let hi = self.load(
            a1,
            Iv {
                lo: iv.lo + 1,
                ..iv
            },
            0,
        );
        let mut p = self.word(lo, hi);
        if let Some(f) = c.flag {
            let cy = self.zext(r1(f as usize), 2);
            let cy = self.op(Opc::IntLeft, 2, cy, k(8, 1));
            p = self.op(Opc::IntAdd, 2, p, cy);
        }
        if c.of == Of::PtrY {
            let y = self.zext(r1(R::Y), 2);
            p = self.op(Opc::IntAdd, 2, p, y);
        }
        self.obj_test(p, c.obj, u8::try_from(c.q).ok(), def)
    }
    /// Whether address `p` lies outside object `obj`, the check of pair `pair`.
    fn obj_test(&mut self, p: Vn, obj: u16, pair: Option<u8>, def: &'static str) -> (Vn, Why) {
        self.n.obj_guards += 1;
        let p = if p.size() == 2 { p } else { self.zext(p, 2) };
        let bad = self.op(Opc::CallOther, 1, p, k(obj as u32, 2));
        self.f.blocks[self.cur].ops.last_mut().unwrap().aux = other::OBJCHK;
        let why = Why {
            pair,
            obj: Some(obj as u32),
            def: Some(def),
            ..Why::new(Kind::Obj, self.ipc)
        };
        (bad, why)
    }
    /// Whether access `ac` is through pairs whose windows keep it out of the volatile
    /// ranges (pointer windows with a declared entry SP).
    fn quiet(&self, ac: &Access) -> bool {
        self.sh.bank.is_none() && self.sh.g.zones.len() > 1 && ac.windowed(&self.sh.g.prot.win)
    }
    /// Deopt to `pc` when any check fired; after a code check with every register handed
    /// over, as the reference may run changed code.
    fn check(&mut self, chk: Vec<(Vn, Why)>, pc: Vn) {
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
    /// others did ([`analysis::Graph::guarded`]) trap before its instruction, at their own PC.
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

    fn node(&mut self, key: Key) {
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

    /// Instantiate the template of opcode `opc` at `pc` with operand values from `slot`,
    /// temporaries renamed, accesses `acc` flagged, pushes and pulls as stack slots where
    /// promoted and page-1 checks where private; the code checks of its stores.
    fn ops(
        &mut self,
        pc: u16,
        opc: u8,
        acc: &[Access],
        slot: &mut dyn FnMut(&mut Self, Slot, u8) -> Vn,
        umap: &mut FxHashMap<u32, Vn>,
    ) -> Vec<(Vn, Why)> {
        let ops = Template::of(opc).ops();
        let stack = is_stack_op(opc);
        let mut chk = Vec::new();
        // Object checks read the pair and the flags once the instruction is done.
        let mut objs_after: Vec<After> = Vec::new();
        let mut ai = 0;
        let mut zone = NONE;
        let mut zwhy = Vec::new();
        // The addresses the memory map's checks of the instruction test.
        let mut machined: Vec<Vn> = Vec::new();
        for op in ops {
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
                    dummy: op.out.is_none(),
                    back: false,
                    defd: false,
                    above: false,
                    ptr: None,
                    zone: false,
                    zfree: false,
                });
                // An access the memory map bounds deopts before it leaves the bytes it may; in
                // overrun-zero, outside them a load reads 0 and a store does nothing.
                let mapped = self.sh.g.objs.machine.get(&(pc, opc, ai));
                (self.skip, self.zflags) = (NONE, 0);
                match (mapped, machined.contains(&a)) {
                    (Some(&(obj, _)), _) if self.sh.zero => {
                        self.skip = self.obj_test(a, obj, None, "machine").0;
                        self.zflags = mem::zero(obj);
                    }
                    (Some(&(obj, run)), false) => {
                        machined.push(a);
                        let (bad, why) = self.obj_test(a, obj, None, "machine");
                        let ok = match self.sh.g.objs.parts.get(&obj) {
                            Some(rs) => rs.iter().map(|r| (r.0, r.1 - 1)).collect(),
                            None => vec![(run.lo, run.hi)],
                        };
                        let why = Why {
                            addr: Some(ac.addr),
                            ok,
                            ..why
                        };
                        self.replay_guard(bad, pc, vec![why]);
                    }
                    _ => {}
                }
                // A zone-checked store deopts before it may reach a zone; a load reads memory
                // (a pointer read leaving the data is the program's error, reading the
                // translation's memory model).
                let checked = |x: &Access, j: usize| {
                    x.zone && !x.zfree && x.store && page1_check(opc, j) == Check::Own
                };
                if checked(&ac, ai) && !stack {
                    // One exit before the last checked access covers the instruction's.
                    let c = self.in_zone(a);
                    let c = self.made(c);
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
                if op.opc == Opc::Load && op.out.is_none() {
                    ai += 1;
                    // Kept out of the zones by its own check, or through windowed pairs.
                    let mut via = acc
                        .iter()
                        .filter(|x| !x.dummy && x.ptr.is_some())
                        .peekable();
                    let windowed = via.peek().is_some() && via.all(|x| self.quiet(x));
                    if !ac.zone && !windowed {
                        self.touch(a, b, ac.addr);
                    }
                    continue;
                }
                if let (Some(r), false, Check::Own, Opc::Store) =
                    (self.sh.stack, stack, page1_check(opc, ai), op.opc)
                {
                    if ac.addr.meets(r.lo, r.hi + 1) && ac.page1(&self.sh.g.prot.win) {
                        self.range_guard(a, ac.addr, pc, r);
                    }
                } else if self.sh.stack.is_none()
                    && !stack
                    && page1_check(opc, ai) == Check::Own
                    && self.sh.private
                    && ac.page1(&self.sh.g.prot.win)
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
                        self.emit(Opc::Load, out, a, NONE, self.zflags);
                        continue;
                    }
                    (false, Opc::Load) => {
                        self.load_into(out, a, ac.addr, self.zflags);
                        continue;
                    }
                    _ if quiet => 0,
                    _ => self.store_flags(ac.addr),
                };
                if op.opc == Opc::Store {
                    let guard = mem::GUARD * u32::from(self.sh.guarded.contains(&pc));
                    self.emit(Opc::Store, out, a, b, aux | self.zflags | guard);
                    let pairs = self.sh.g.prot.chk.get(&(pc, opc, ai - 1));
                    for &q in pairs.into_iter().flatten().filter(|_| !stack) {
                        let (mut bad, why) = self.window(q);
                        if ac.addr.value().is_none() {
                            // Only the pair the store wrote: the others keep their state.
                            // A completing store also stands for its pair's other byte.
                            let off = self.op(Opc::IntSub, 2, a, k(q as u32, 2));
                            let hit = self.op(Opc::IntLess, 1, off, k(3, 2));
                            bad = self.op(Opc::IntAnd, 1, bad, hit);
                        }
                        let bad = self.made(bad);
                        chk.push((
                            bad,
                            Why {
                                addr: Some(ac.addr),
                                ..why
                            },
                        ));
                    }
                    let objs = self.sh.g.objs.chk.get(&(pc, opc, ai - 1));
                    for &c in objs.into_iter().flatten().filter(|_| !stack) {
                        let q = c.q as u32;
                        // The pair the store's own byte is in, per copy of an instance.
                        let own = self
                            .sh
                            .g
                            .vars
                            .at(pc)
                            .iter()
                            .find(|v| v.op == opc)
                            .and_then(|v| v.acc[ai - 1].addr.value())
                            .map(|x| x.wrapping_sub(q))
                            .filter(|&d| d < 2);
                        let (at, iv) = match own {
                            Some(0) => (
                                a,
                                Iv {
                                    lo: ac.addr.lo,
                                    hi: ac.addr.hi + 1,
                                },
                            ),
                            Some(d) => (
                                self.op(Opc::IntSub, 2, a, k(d, 2)),
                                Iv {
                                    lo: ac.addr.lo - d,
                                    hi: ac.addr.hi,
                                },
                            ),
                            None => (k(q, 2), Iv { lo: q, hi: q + 1 }),
                        };
                        objs_after.push((at, iv, c, self.skip));
                    }
                    if self.sh.hits_code(ac.addr) && !self.sh.g.nocode.contains(&(pc, opc, ai - 1))
                    {
                        self.n.code_guards += 1;
                        let why = Why {
                            addr: Some(ac.addr),
                            ..Why::new(Kind::Code, pc)
                        };
                        let c = self.op(Opc::CallOther, 1, a, b);
                        self.f.blocks[self.cur].ops.last_mut().unwrap().aux = other::CODECHK;
                        chk.push((self.made(c), why));
                        self.coded = true;
                    }
                    continue;
                }
            }
            let aux = if self.dec { crate::ir::DECIMAL } else { aux };
            self.emit(op.opc, out, a, b, aux);
        }
        for (at, iv, c, skip) in objs_after {
            self.skip = skip;
            // The memory map check of a pointer after its definition (`objects::Objs::defined`).
            if self.sh.g.objs.defined.contains(&c.obj) {
                let (bad, why) = self.obj_bad(at, iv, c, "machine");
                let o = &self.sh.g.objs.objects[c.obj as usize];
                let ok = match self.sh.g.objs.parts.get(&c.obj) {
                    Some(rs) => rs.iter().map(|r| (r.0, r.1 - 1)).collect(),
                    None => vec![(o.0 as u32, o.1 as u32)],
                };
                let bad = self.made(bad);
                chk.push((bad, Why { ok, ..why }));
            } else {
                let (bad, why) = self.obj_bad(at, iv, c, "store");
                chk.push((self.made(bad), why));
            }
        }
        (self.skip, self.zflags) = (NONE, 0);
        chk
    }

    /// The operand bytes of an instance node whose copies start at `ms`: constant bytes as
    /// computed from the copy index (a two-byte operand as one word), cells read from the
    /// current copy's operand address (those of `read`).
    fn inst_operands(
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
        let alias = (t.len == 3 && bytes[0].is_none() && bytes[1].is_none())
            .then(|| self.sh.alias.get(&pc.wrapping_add(1)).copied())
            .flatten();
        let (ob, wv): ([Vn; 2], Option<Vn>) = match self.mem.clone() {
            Some((_, _, ms)) => self.inst_operands(&ms, t.len, read),
            None if alias.is_some() => {
                let (q, d) = alias.unwrap();
                let ld = |em: &mut Self, a: u16| em.load(k(a as u32, 2), Iv::exact(a as u32), 0);
                let lo = ld(self, q);
                let hi = ld(self, q.wrapping_add(1));
                let w = self.word(lo, hi);
                let w = self.op(Opc::IntAdd, 2, w, k(d as u32, 2));
                let lo = self.op(Opc::Copy, 1, w, NONE);
                let hi = self.op(Opc::IntRight, 2, w, k(8, 1));
                let hi = self.op(Opc::Copy, 1, hi, NONE);
                ([lo, hi], Some(w))
            }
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
        // A load defining its pair's pointer checks it against the pair's object, per copy
        // the pair its operand names.
        if let Some(cs) = self.sh.g.objs.pre.get(&pc) {
            let qs: Vec<u32> = match &self.mem {
                Some((_, _, ms)) => (ms.iter().flatten())
                    .map(|&m| self.sh.img[m.wrapping_add(1) as usize] as u32)
                    .collect(),
                None => cs.iter().map(|c| c.q as u32).collect(),
            };
            let iv = Iv {
                lo: *qs.iter().min().unwrap(),
                hi: *qs.iter().max().unwrap() + 1,
            };
            let mut bad = NONE;
            let mut whys = Vec::new();
            for &c in cs {
                let at = match self.mem.is_some() {
                    true => self.zext(ob[0], 2),
                    false => k(c.q as u32, 2),
                };
                let (b, why) = self.obj_bad(at, iv, c, "load");
                whys.push(why);
                bad = self.or(bad, b);
            }
            self.replay_guard(bad, pc, whys);
        }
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
        if let (0x9a, false, H::Known(h), [(_, H::Known(hs), _)]) =
            (*op, self.plan.top, self.nh, self.succ)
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
        // A walk's anchor checks its pair's pointer plus the `Y` it leaves.
        for &c in self.sh.g.objs.post.get(&pc).into_iter().flatten() {
            let q = c.q as u32;
            chk.push(self.obj_bad(k(q, 2), Iv { lo: q, hi: q + 1 }, c, "walk"));
        }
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
                if *op == 0x28 && self.sh.g.pull_clear {
                    chk.push((r1(R::D), Why::new(Kind::Decimal, pc)));
                }
                self.check(chk, k(next as u32, 2));
                let sets_sp = crate::analysis::stack_delta(*op).is_none();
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
                        (w, self.op(Opc::IntOr, 2, page, inc), Iv::full(2))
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
                let ra = ret.wrapping_sub(1) as u32;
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
                self.emit(Opc::IntAdd, r1(R::SP), r1(R::SP), k(3, 1), 0);
                self.account(cyc, maxpen);
                self.flush();
                self.emit(Opc::Return, NONE, NONE, NONE, 0);
            }
            Ctl::Return => {
                if self.cont {
                    self.emit(Opc::Copy, r1(OPLO), reg(ABOVE, 1), NONE, 0);
                    self.emit(Opc::Copy, r1(OPHI), reg(ABOVE + 1, 1), NONE, 0);
                }
                self.emit(Opc::IntAdd, r1(R::SP), r1(R::SP), k(2, 1), 0);
                self.account(cyc, maxpen);
                self.flush();
                self.emit(Opc::Return, NONE, NONE, NONE, 0);
            }
            Ctl::Rts(ts) | Ctl::Rti(ts) => {
                if matches!(ctl, Ctl::Rti(_)) {
                    let _ = self.stack_ops(pc, 0x28, &[]);
                }
                let lo = self.pull();
                let hi = self.pull();
                let mut tgt = self.word(lo, hi);
                if matches!(ctl, Ctl::Rts(_)) {
                    if !(exit == Exit::Static && self.host_return()) {
                        self.touch(tgt, NONE, Iv::full(2));
                    }
                    tgt = self.op(Opc::IntAdd, 2, tgt, k(1, 2));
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
                let ra = pc.wrapping_add(2) as u32;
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
                chk.extend(self.stack_ops(pc, 0x08, &acc));
                self.emit(Opc::Copy, r1(R::I), k(1, 1), NONE, 0);
                let vec = Iv {
                    lo: 0xfffe,
                    hi: 0xffff,
                };
                let lo = self.load(k(0xfffe, 2), vec, 0);
                let hi = self.load(k(0xffff, 2), vec, 0);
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

    /// Load every stack slot from memory before the entry, so the stack bytes a deopt after an
    /// SP-setting instruction writes back hold memory's values where this call did not push.
    fn preload(&mut self) {
        let body = self.new_block(self.plan.pc);
        self.f.blocks.swap(0, body as usize);
        (self.cur, self.next) = (0, 0);
        let (pushed, n) = (self.slots, self.f.nslots as usize);
        for i in pushed.ones().take_while(|&i| i < n) {
            let i = i as u32;
            let a = self.op(Opc::IntSub, 2, reg(E, 2), k(i + 2, 2));
            let a = self.op(Opc::IntAnd, 2, a, k(0xff, 2));
            let a = self.op(Opc::IntOr, 2, a, k(0x100, 2));
            let v = self.load(a, PAGE1, mem::STACK);
            self.emit(Opc::Copy, reg((NREG as u32 + i) as u16, 1), v, NONE, 0);
        }
        self.emit(Opc::Branch, NONE, NONE, NONE, body);
    }

    /// After an SP-setting instruction of an outermost plan: branch to the successor node at
    /// `pc` whose height SP is at relative to the entry (`E` is the entry SP + 2, compared
    /// without wrapping), restating SP as `E + height - 2` so its height is static again, else
    /// deopt.
    fn sp_dispatch(&mut self, pc: u16) {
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
    fn bank_dispatch(&mut self, pc: u16, keys: &[Key]) {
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
    fn entry_port(&mut self, m: &BankMap, regs: Option<(u8, u8)>, roots: &[Key]) {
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

    /// Exit to `pc` per `exit`, otherwise continue with `cont`.
    fn exit_or(&mut self, exit: Exit, pc: Vn, cont: impl FnOnce(&mut Self)) {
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
