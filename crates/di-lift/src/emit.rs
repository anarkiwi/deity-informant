//! Emitting planned functions as P-Code blocks: templates with code cells read from memory,
//! opcode-cell dispatch, stack control as `CALL`/`RETURN`/`BRANCHIND`, pushes and pulls as
//! stack-slot registers, optional cycle accounting in the `CY` register, and guards that
//! deopt when an assumption fails.

use crate::analysis::{Entry, Graph, Iv};
use crate::bank::BankMap;
use crate::func::{Key, Plan, H};
use crate::ir::{k, r1, reg, Block, Function, NREG, OPHI, OPLO};
use crate::why::{Kind, Why};
use di_pcode::{reg as R, Opc, Space, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::VecDeque;

mod blocks;
mod calls;
mod dispatch;
mod guards;
mod instruction;
mod memory;
mod pcode;
mod stack;

const NONE: Vn = Vn::NONE;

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
    /// stores that may hit them are checked (loads read the shadowed bytes exactly), one of
    /// [`Self::seen`] against its own bytes, which no slot register holds.
    pub stack: Option<Iv>,
    /// The volatile addresses whose reads have effects (none: all).
    pub sensitive: Option<&'a [u16]>,
    /// The bytes data operands are read from memory at: the cells and the bytes the host's
    /// init holds ([`crate::Opts::held`]), whose values are data the program has, not code.
    pub read: FixedBitSet,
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
    /// The plan node being emitted ([`crate::ir::LOp::node`]).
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
}

/// What emitting a function produced.
#[derive(Clone, Copy, Debug, Default)]
pub struct Counts {
    /// Instruction variants and their template ops.
    pub insns: usize,
    pub raw: usize,
    pub code_guards: usize,
    pub stack_guards: usize,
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
            served: if plan.top {
                Vec::new()
            } else {
                sh.g.served(plan.pc)
            },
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
const ABOVE: u16 = NREG as u16 + crate::ir::STACK_LEN as u16;
/// The register a function's first carry ([`crate::carry`]) is emitted in, numbered past its
/// stack slots once they are known.
const CARRY: u16 = ABOVE + crate::ir::STACK_LEN as u16;
