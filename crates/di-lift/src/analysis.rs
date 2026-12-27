//! Whole-program discovery: reachable instruction variants from the entries, code cells
//! (code bytes the program writes) by a fixpoint over static store analysis and observed
//! writes, and per-access address intervals.

use crate::bank::{Back, BankMap};
use crate::ir::mask;
use crate::steps::{Runs, Steps};
use di_pcode::{CtrlKind, Op, Opc, Operands, Slot, Space, Template, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::{BTreeMap, BTreeSet};

/// An entry point and optional live-in register values (`lift()` register index, values),
/// guarded at entry.
#[derive(Clone, Debug, Default)]
pub struct Entry {
    pub pc: u16,
    pub regs: Vec<(usize, Vec<u8>)>,
}

impl Entry {
    /// The registers at its first instruction: its declared intervals.
    pub fn env(&self) -> Env {
        let mut env = TOP_ENV;
        for (r, vals) in &self.regs {
            if let (Some(&lo), Some(&hi), true) =
                (vals.iter().min(), vals.iter().max(), *r < env.len())
            {
                env[*r] = Iv {
                    lo: lo as u32,
                    hi: hi as u32,
                };
            }
        }
        env
    }
}

/// What running the program showed: executed instruction starts, executed `(pc, next pc)`
/// transfers, the values stored to each address, the instructions whose accesses reached page
/// 1 with the lowest and highest page-1 address each reached, the stack heights each instruction start was seen at
/// (SP minus SP at its call's entry as integers: pushes negative, an SP set below a wrap far
/// negative), per entry the SP values (after its return address) it was called at, the bank
/// configurations each instruction start ran in, per entry the port registers
/// `(dir, data)` at its calls, and per load instruction the addresses it read (sorted by
/// instruction, ascending).
#[derive(Clone, Debug, Default)]
pub struct Facts {
    pub starts: Vec<u16>,
    pub edges: Vec<(u16, u16)>,
    pub writes: Vec<(u16, Vec<u8>)>,
    pub page1: Vec<(u16, u16, u16)>,
    pub heights: Vec<(u16, Vec<i16>)>,
    pub entry_sp: Vec<(u16, Vec<u8>)>,
    pub banks: Vec<(u16, Vec<u8>)>,
    pub entry_port: Vec<(u16, Vec<(u8, u8)>)>,
    pub loads: Vec<(u16, Vec<u16>)>,
}

/// An unsigned interval of a value.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Hash)]
pub struct Iv {
    pub lo: u32,
    pub hi: u32,
}

impl Iv {
    pub const fn exact(v: u32) -> Self {
        Iv { lo: v, hi: v }
    }
    pub const fn full(size: u32) -> Self {
        Iv {
            lo: 0,
            hi: mask(size),
        }
    }
    pub fn value(self) -> Option<u32> {
        (self.lo == self.hi).then_some(self.lo)
    }
    pub fn meets(self, lo: u32, hi: u32) -> bool {
        self.lo < hi && lo <= self.hi
    }
    /// Whether the interval meets page 1 ([`PAGE1`]).
    pub fn page1(self) -> bool {
        self.meets(PAGE1.0, PAGE1.1)
    }
}

/// The least all-ones value at or above `x`: an or or exclusive or of values at most `x`
/// stays below it.
fn ones(x: u32) -> u32 {
    u32::MAX.checked_shr(x.leading_zeros()).unwrap_or(0)
}

/// Interval of `opc(a, b)` with an `out`-sized result and `a` of `size0` bytes.
pub fn iv_op(opc: Opc, a: Iv, b: Iv, out: u32, size0: u32) -> Iv {
    let m = mask(out);
    // A copy to fewer bytes truncates.
    if opc == Opc::Copy {
        return match a.value() {
            Some(x) => Iv::exact(x & m),
            None if a.hi <= m => a,
            None => Iv::full(out),
        };
    }
    if let (Some(x), Some(y)) = (a.value(), b.value()) {
        return Iv::exact(di_pcode::binop(opc, x, y, mask(size0)) & m);
    }
    let full = Iv::full(out);
    let r = match opc {
        Opc::IntAdd if a.hi as u64 + b.hi as u64 <= m as u64 => Iv {
            lo: a.lo + b.lo,
            hi: a.hi + b.hi,
        },
        Opc::IntSub if a.lo >= b.hi => Iv {
            lo: a.lo - b.hi,
            hi: a.hi - b.lo,
        },
        // A mask of low bits keeps the values it covers, or of an interval inside one block
        // of its size their low bits.
        Opc::IntAnd => match (a.value(), b.value()) {
            (_, Some(m)) if m & m.wrapping_add(1) == 0 && a.hi <= m => a,
            (Some(m), _) if m & m.wrapping_add(1) == 0 && b.hi <= m => b,
            (_, Some(m)) | (Some(m), _)
                if m & m.wrapping_add(1) == 0 && {
                    let x = if a.value() == Some(m) { b } else { a };
                    x.lo & !m == x.hi & !m
                } =>
            {
                let x = if a.value() == Some(m) { b } else { a };
                Iv {
                    lo: x.lo & m,
                    hi: x.hi & m,
                }
            }
            _ => Iv {
                lo: 0,
                hi: a.hi.min(b.hi),
            },
        },
        Opc::IntOr => match (a.value(), b.value()) {
            (Some(0), _) => b,
            (_, Some(0)) => a,
            (Some(c), None) | (None, Some(c))
                if {
                    let x = if a.value().is_some() { b } else { a };
                    c != 0 && x.hi < c.isolate_lowest_one()
                } =>
            {
                let x = if a.value().is_some() { b } else { a };
                Iv {
                    lo: x.lo | c,
                    hi: x.hi | c,
                }
            }
            _ => Iv {
                lo: a.lo.max(b.lo),
                hi: m.min(ones(a.hi | b.hi)),
            },
        },
        Opc::IntXor => match (a.value(), b.value()) {
            (Some(0), _) => b,
            (_, Some(0)) => a,
            _ => Iv {
                lo: 0,
                hi: m.min(ones(a.hi | b.hi)),
            },
        },
        Opc::IntLeft => match b.value() {
            Some(s) if s < 32 && (a.hi as u64) << s <= m as u64 => Iv {
                lo: a.lo << s,
                hi: a.hi << s,
            },
            _ => full,
        },
        Opc::IntRight => match b.value() {
            Some(s) if s < 32 => Iv {
                lo: a.lo >> s,
                hi: a.hi >> s,
            },
            _ => full,
        },
        Opc::IntEqual | Opc::IntNotEqual | Opc::IntLess | Opc::IntLessEqual | Opc::IntCarry => {
            Iv { lo: 0, hi: 1 }
        }
        _ => full,
    };
    if r.hi > m {
        full
    } else {
        r
    }
}

/// Interval of operand slot `slot` whose operand bytes lie in `bi` (a cell's values).
pub fn slot_range(slot: Slot, bi: [Iv; 2], size: u32) -> Iv {
    let inc = |x: Iv| match (x.hi < 0xff, x.value()) {
        (true, _) => Iv {
            lo: x.lo + 1,
            hi: x.hi + 1,
        },
        (false, Some(_)) => Iv::exact(0),
        (false, None) => Iv::full(1),
    };
    let iv = match slot {
        Slot::Fixed => unreachable!(),
        Slot::B1 => bi[0],
        Slot::Word => Iv {
            lo: bi[1].lo << 8 | bi[0].lo,
            hi: bi[1].hi << 8 | bi[0].hi,
        },
        Slot::B1Inc => inc(bi[0]),
        Slot::B2Inc => inc(bi[1]),
    };
    if iv.hi > mask(size) {
        Iv::full(size)
    } else {
        iv
    }
}

/// Interval of operand slot `slot` of an instruction whose operand bytes are `b` (`None`
/// for a cell).
pub fn slot_iv(slot: Slot, b: [Option<u8>; 2], size: u32) -> Iv {
    let byte = |x: Option<u8>| x.map_or(Iv::full(1), |v| Iv::exact(v as u32));
    let inc = |x: Option<u8>| x.map_or(Iv::full(1), |v| Iv::exact(v.wrapping_add(1) as u32));
    let iv = match slot {
        Slot::Fixed => unreachable!(),
        Slot::B1 => byte(b[0]),
        Slot::Word => match b {
            [Some(lo), Some(hi)] => Iv::exact(u16::from_le_bytes([lo, hi]) as u32),
            [lo, None] => Iv {
                lo: lo.unwrap_or(0) as u32,
                hi: lo.map_or(0xffff, |v| 0xff00 | v as u32),
            },
            [None, Some(hi)] => Iv {
                lo: (hi as u32) << 8,
                hi: (hi as u32) << 8 | 0xff,
            },
        },
        Slot::B1Inc => inc(b[0]),
        Slot::B2Inc => inc(b[1]),
    };
    if iv.hi > mask(size) {
        Iv::full(size)
    } else {
        iv
    }
}

/// Register intervals (the `lift()` file).
pub type Env = [Iv; 16];

pub const TOP_ENV: Env = {
    let mut e = [Iv { lo: 0, hi: 0xff }; 16];
    let mut i = 8;
    while i < 15 {
        e[i] = Iv { lo: 0, hi: 1 };
        i += 1;
    }
    e
};

/// A zero-page pointer an address is built from: the address of its low byte (when the
/// address uses it), of its high byte, and the largest byte added to it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ptr {
    pub lo: Option<Iv>,
    pub hi: Iv,
    pub idx: u32,
}

/// Page 1.
pub const PAGE1: (u32, u32) = (0x100, 0x200);
/// [`PAGE1`] as an interval.
pub const PAGE1_IV: Iv = Iv {
    lo: PAGE1.0,
    hi: PAGE1.1 - 1,
};

/// Page 1 and the pages of the volatile ranges.
pub fn zones(volatile: &[(u32, u32)]) -> Vec<(u32, u32)> {
    let mut z = vec![PAGE1];
    z.extend(
        volatile
            .iter()
            .map(|&(lo, hi)| (lo & 0xff00, ((hi + 0xff) & !0xff).min(0x10000)))
            .filter(|&(lo, hi)| lo < hi),
    );
    z
}

/// Whether opcode `op`'s template reads an index register.
pub(crate) fn indexed(op: u8) -> bool {
    use di_pcode::reg::{X, Y};
    let ops = di_pcode::Template::of(op).ops();
    (ops.iter().flat_map(|o| o.ins))
        .any(|v| v.space() == Space::Reg && matches!(v.off() as usize, X | Y))
}

/// Whether opcode `op`'s template writes register `r`.
pub(crate) fn writes(op: u8, r: usize) -> bool {
    use di_pcode::ir::Space;
    di_pcode::Template::of(op)
        .ops()
        .iter()
        .any(|o| o.out.space() == Space::Reg && o.out.off() as usize == r)
}

/// A memory access of an instruction's template: address interval and value interval
/// (stores); `dummy` for a throw-away read, which has no effect on memory.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Access {
    pub store: bool,
    pub addr: Iv,
    pub val: Iv,
    pub dummy: bool,
    /// A store of the value just loaded from the same address.
    pub back: bool,
    /// Every high byte of `ptr` was stored on every path to the access.
    pub defd: bool,
    /// A store to a zero-page address whose next byte was stored on every path to it.
    pub above: bool,
    /// The zero-page pointer the address is, or is plus a byte.
    pub ptr: Option<Ptr>,
    /// A check before the instruction keeps the address out of every zone (page 1 and the
    /// volatile pages): a static lift's pointer access.
    pub zone: bool,
    /// The zone check is proved: every page the address may name is outside the zones.
    pub zfree: bool,
}

impl Access {
    /// Whether the access may reach page 1 unchecked.
    pub fn page1(&self) -> bool {
        self.addr.page1() && !self.zone
    }
}

/// What an address temporary was built from.
#[derive(Clone, Copy, Default)]
enum Tag {
    #[default]
    No,
    /// A byte loaded from the zero-page addresses.
    Byte(Iv),
    /// That byte as a word.
    Word(Iv),
    /// That byte shifted to the high half of a word.
    High(Iv),
    /// The high half with a byte below it (loaded from the given addresses, when known):
    /// the page is the high byte.
    Page(Ptr),
    /// A `Page` plus a byte: the page is the byte or the next.
    Near(Ptr),
}

/// Abstractly execute `ops` from `env` with operand bytes `b` (`None` for cells); the
/// memory accesses in op order.
pub fn absint(ops: &[Op], b: [Option<u8>; 2], env: &mut Env, acc: &mut Vec<Access>) {
    absint_known(ops, b, env, acc, &|_| None)
}

/// [`absint`] with the bytes `known` gives (by address) known.
pub fn absint_known(
    ops: &[Op],
    b: [Option<u8>; 2],
    env: &mut Env,
    acc: &mut Vec<Access>,
    known: &dyn Fn(u32) -> Option<u8>,
) {
    let bi = b.map(|x| x.map_or(Iv::full(1), |v| Iv::exact(v as u32)));
    let load = |a: Iv| a.value().and_then(known).map(|x| Iv::exact(x as u32));
    absint_ranges(ops, b, bi, env, acc, &load)
}

/// [`absint`] with cell operand bytes in the intervals `bi` and byte loads from an address
/// interval in the values `load` gives.
pub fn absint_ranges(
    ops: &[Op],
    b: [Option<u8>; 2],
    bi: [Iv; 2],
    env: &mut Env,
    acc: &mut Vec<Access>,
    load: &dyn Fn(Iv) -> Option<Iv>,
) {
    let mut uniq = [Iv::full(4); di_pcode::UNIQUE_SIZE];
    let mut tag = [Tag::No; di_pcode::UNIQUE_SIZE];
    let mut loaded: Vec<(Vn, Vn)> = Vec::new();
    for op in ops {
        let tg = |v: Vn| match v.space() {
            Space::Unique => tag[v.off() as usize],
            _ => Tag::No,
        };
        let get = |v: Vn, u: &[Iv], env: &Env| -> Iv {
            match v.space() {
                Space::Const if v.slot() == Slot::Fixed => Iv::exact(v.off()),
                Space::Const if (0..2).all(|i| b[i].is_some() || bi[i] == Iv::full(1)) => {
                    slot_iv(v.slot(), b, v.size())
                }
                Space::Const => slot_range(v.slot(), bi, v.size()),
                Space::Reg => env[v.off() as usize],
                Space::Unique => u[v.off() as usize],
                Space::Ram => Iv::full(v.size()),
            }
        };
        let a = get(op.ins[0], &uniq, env);
        let y = if op.ins[1].is_none() {
            Iv::full(1)
        } else {
            get(op.ins[1], &uniq, env)
        };
        let ptr = match tg(op.ins[0]) {
            Tag::Page(p) | Tag::Near(p) => Some(p),
            _ => None,
        };
        let word = op.out.size() == 2;
        let low = |t: Tag| match t {
            Tag::Word(r) => Some(r),
            _ => None,
        };
        let page = |hi, t| Ptr {
            lo: low(t),
            hi,
            idx: 0,
        };
        let t = match (op.opc, tg(op.ins[0]), tg(op.ins[1])) {
            (Opc::Load, _, _) if a.hi < 0x100 && op.out.size() == 1 => Tag::Byte(a),
            (Opc::IntZext, Tag::Byte(r), _) if word => Tag::Word(r),
            (Opc::IntLeft, Tag::Word(r), _) if word && y.value() == Some(8) => Tag::High(r),
            (Opc::IntOr, Tag::High(r), t) if word && y.hi < 0x100 => Tag::Page(page(r, t)),
            (Opc::IntOr, t, Tag::High(r)) if word && a.hi < 0x100 => Tag::Page(page(r, t)),
            (Opc::IntAdd, Tag::Page(p), _) if word && y.hi < 0x100 => {
                Tag::Near(Ptr { idx: y.hi, ..p })
            }
            _ => Tag::No,
        };
        let r = match op.opc {
            Opc::Store => {
                acc.push(Access {
                    store: true,
                    addr: a,
                    val: y,
                    dummy: false,
                    back: loaded.contains(&(op.ins[0], op.ins[1])),
                    defd: false,
                    above: false,
                    ptr,
                    zone: false,
                    zfree: false,
                });
                continue;
            }
            Opc::Load => {
                loaded.push((op.ins[0], op.out));
                acc.push(Access {
                    store: false,
                    addr: a,
                    val: Iv::full(1),
                    dummy: op.out.is_none(),
                    back: false,
                    defd: false,
                    above: false,
                    ptr,
                    zone: false,
                    zfree: false,
                });
                match (op.out.size() == 1).then(|| load(a)).flatten() {
                    Some(x) => x,
                    None => Iv::full(op.out.size()),
                }
            }
            Opc::Copy | Opc::IntZext => a,
            o => iv_op(
                o,
                a,
                get(op.ins[1], &uniq, env),
                op.out.size(),
                op.ins[0].size(),
            ),
        };
        match op.out.space() {
            Space::Reg => env[op.out.off() as usize] = r,
            Space::Unique => {
                uniq[op.out.off() as usize] = r;
                tag[op.out.off() as usize] = t;
            }
            _ => {}
        }
    }
}

/// The opcode standing for an instruction that never ran (`JAM`: one byte, no access, no
/// successor).
pub const CUT_OP: u8 = 0x02;

/// A transfer target: static, or computed from code cells with its candidate targets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Tg {
    At(u16),
    Calc(Vec<u16>),
}

impl Tg {
    pub fn all(&self) -> &[u16] {
        match self {
            Tg::At(t) => std::slice::from_ref(t),
            Tg::Calc(v) => v,
        }
    }
}

/// Control of an instruction variant; computed targets carry their candidates.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Flow {
    Next(u16),
    Br { t: Tg, f: u16 },
    Jmp(Tg),
    JmpInd(Vec<u16>),
    Jsr { t: Tg, ret: u16 },
    Rts(Vec<u16>),
    Rti(Vec<u16>),
    Brk(Vec<u16>),
    Jam,
}

/// An access of a program: its instruction, its variant's opcode and its index there.
pub type AccessKey = (u16, u8, usize);

/// Lookups and walks over a program's instruction variants by pc and their accesses.
pub trait Vars {
    /// The variants of the instruction at `pc` (none when it holds no instruction).
    fn at(&self, pc: u16) -> &[Var];
    /// The variant of opcode `op` at `pc`.
    fn var(&self, pc: u16, op: u8) -> Option<&Var> {
        self.at(pc).iter().find(|v| v.op == op)
    }
    /// Access `k`.
    fn access(&self, k: AccessKey) -> Option<&Access> {
        self.var(k.0, k.1)?.acc.get(k.2)
    }
    /// Every access with its key and variant.
    fn accesses(&self) -> impl Iterator<Item = (AccessKey, &Var, &Access)>;
}

impl Vars for FxHashMap<u16, Vec<Var>> {
    fn at(&self, pc: u16) -> &[Var] {
        self.get(&pc).map_or(&[], Vec::as_slice)
    }

    fn accesses(&self) -> impl Iterator<Item = (AccessKey, &Var, &Access)> {
        self.iter().flat_map(|(&pc, vs)| {
            vs.iter().flat_map(move |v| {
                (v.acc.iter().enumerate()).map(move |(i, a)| ((pc, v.op, i), v, a))
            })
        })
    }
}

/// One decoded instruction variant.
#[derive(Clone, Debug)]
pub struct Var {
    pub op: u8,
    pub flow: Flow,
    /// Accesses of the template's `LOAD`/`STORE` ops in order.
    pub acc: Vec<Access>,
}

/// The discovered program.
#[derive(Debug)]
pub struct Graph {
    /// Variants per instruction start (more than one only at opcode cells).
    pub vars: FxHashMap<u16, Vec<Var>>,
    /// The addresses the certified runs' accesses take, apart per opcode where the start
    /// states hold different code ([`crate::steps`]).
    pub(crate) ran_ops: crate::steps::OwnAccesses,
    /// The words a `JMP (ind)` of cell operand bytes jumps through: those the start states hold
    /// ([`crate::steps`]), else those its closed cells make ([`crate::certified::bind`]).
    pub(crate) vectors: crate::steps::Vectors,
    /// The bytes the runs only execute, where the start states differ in them, each the value
    /// the states that run it hold ([`crate::steps`]).
    pub(crate) ran_code: Vec<(u16, u8)>,
    /// Instruction starts the run facts show never ran, each a [`CUT_OP`] stop in `vars`.
    pub cut: FixedBitSet,
    /// The transfers the run facts record between instructions that ran
    /// ([`crate::Opts::ran_edges`]); none: every branch arm is lifted.
    pub arms: Option<FxHashSet<(u16, u16)>>,
    /// The branch arms no run takes that are unreachable ([`crate::Opts::unreachable`]).
    pub dead: FxHashSet<(u16, u16)>,
    /// Per instruction start, the instructions with a transfer into it within a procedure (a
    /// fall-through, a branch, a jump or an `RTS`/`RTI` to its targets) that no run took: each
    /// a path the code joins there by that the cut leaves out, planned after those they took.
    pub joins: FxHashMap<u16, Vec<u16>>,
    /// Copies of a class that never ran where others did, at an instruction forming its
    /// address that each copy that ran has the facts' addresses for: each traps before it.
    pub guarded: FxHashSet<u16>,
    /// Code bytes the program writes.
    pub cells: FixedBitSet,
    /// The variables the host's init leaves: bytes whose entry value is not known.
    pub free: FixedBitSet,
    /// Every byte of a reached instruction.
    pub code: FixedBitSet,
    /// Observed transfers per site.
    pub edges: FxHashMap<u16, Vec<u16>>,
    /// The image with instruction bytes as fetched (from ROM where decoded so).
    pub img: Box<[u8; 0x10000]>,
    /// Instruction bytes fetched from ROM (constant, never cells).
    pub rom_code: FixedBitSet,
    /// The configuration each start was decoded in.
    pub cfg: FxHashMap<u16, u8>,
    /// Page 1 and the pages of the volatile ranges ([`zones`]), which pointer stores are
    /// checked to stay out of.
    pub zones: Vec<(u32, u32)>,
    /// The accesses into the data block ([`crate::certified`]), the runs `[lo, hi)`: plain
    /// accesses into them.
    pub data: FxHashMap<AccessKey, Vec<(u32, u32)>>,
    /// Address hulls of the loads through pointers and cell operands while table loads stay
    /// inside their extents ([`crate::vsa`]'s `reach`) and of their bases, by `(pc, opcode,
    /// access index)`.
    pub reach: crate::vsa::Hulls,
    /// The hulls of `reach` that hold on every run (no table load taken to stay inside its
    /// extent).
    pub proven: crate::vsa::Hulls,
    /// Every access of no one address: its hull and its base's, the index registers zero
    /// (the pointers' words as their provenance gives them).
    pub bases: crate::vsa::Hulls,
    /// Per instruction start the values `A`, `X` and `Y` hold on every run.
    pub regs: crate::vsa::Regs,
    /// Bytes `(addr, lo, hi)` a load may read whose bound on every run proves an index guard
    /// left out ([`crate::ir::Program::kept`]).
    pub kept: Vec<(u16, u8, u8)>,
    /// The runs `[lo, hi)` of data bytes of the pointer reach pass ([`crate::vsa::data_runs`]).
    pub runs: Vec<(u32, u32)>,
    /// Stores whose index the code does not bound and the run `[lo, hi)` of data bytes each
    /// writes, by `(pc, opcode, access index)`: past it a write is out of bounds.
    pub bounded: FxHashMap<(u16, u8, usize), (u32, u32)>,
    /// What every return of a once-run entry to the host leaves whatever the data
    /// ([`crate::vsa::Analysis::exit`]).
    pub exit: Vec<(u16, Vec<u8>)>,
    /// Per byte, its hull wherever the entries run ([`crate::vsa::Analysis::steady`]).
    pub steady: Vec<(u16, Iv)>,
    /// The `RTS`/`RTI`s that jump through the address their code pushed.
    pub disp: FxHashSet<u16>,
    /// Per instruction start the entries (bit `i % 64` for entry `i`) it is reached from.
    pub from: FxHashMap<u16, u64>,
    /// The instruction starts the interval analysis reaches whatever the data.
    pub live: FixedBitSet,
    /// Instruction starts at which the decimal flag may be set.
    pub dec: FixedBitSet,
    /// `PLP` and `RTI` are guarded to pull the decimal flag clear ([`crate::vsa::pull_clear`]).
    pub pull_clear: bool,
    /// Induction variables of the loops.
    pub ind: Vec<crate::scev::Induction>,
    /// Computed transfers whose targets come from the code ([`crate::dispatch`]).
    pub stat: FxHashMap<u16, Vec<u16>>,
    /// The transfers of `stat` the code gives a target of that no run reached
    /// ([`crate::Opts::ran`]): `stat` holds the others, and any other target leaves the
    /// lift.
    pub narrowed: FxHashSet<u16>,
    /// Per computed transfer of `stat`, `(low byte address, target)` of each target read from
    /// a table, ascending.
    pub origins: FxHashMap<u16, Vec<(u16, u16)>>,
    /// Computed transfers selecting their target by an index ([`crate::dispatch::Selector`]);
    /// a dispatch function's key has the selector every `JSR` it serves agrees on.
    pub sels: FxHashMap<u16, crate::dispatch::Selector>,
    /// The writes of each carry class of more than one, by its least ([`crate::carry`]).
    pub carried: FxHashMap<(u16, u8), Vec<(u16, u8)>>,
    /// Stores `(pc, opcode, access index)` none of whose addresses is constant code.
    pub nocode: FxHashSet<(u16, u8, usize)>,
    /// The bytes the targets in `stat` and the values of stores into cells were read from:
    /// constant like code.
    pub tables: BTreeSet<u16>,
    /// Opcode cells no store writes a value outside their variants: every store that may
    /// write one has known addresses and values.
    pub closed: FixedBitSet,
    /// The values of the closed cells ([`crate::dispatch::cell_values`]).
    pub vals: FxHashMap<u16, BTreeSet<u8>>,
    /// Every byte stores write whose values are known: its entry byte and the values of the
    /// stores that may write it, each of known addresses and values.
    pub known: FxHashMap<u16, BTreeSet<u8>>,
    /// Index guards by instruction ([`crate::dispatch::Guard`]).
    pub guards: FxHashMap<u16, (u8, Iv)>,
    /// The tables each index guard keeps its instruction's accesses inside.
    pub extents: FxHashMap<u16, Vec<crate::why::Extent>>,
    /// The bytes stores with address sets may write, the host init's variables included.
    pub written: FixedBitSet,
    /// Per return site, the addresses past it a call returns to (inline arguments).
    pub past: FxHashMap<u16, Vec<u16>>,
    /// Per `JSR` through cell operands with targets: its dispatch function (keyed by the least
    /// such site with the same targets) and the targets.
    pub dispatch: FxHashMap<u16, (u16, Vec<u16>)>,
    /// Per instruction start and kind (store or load), the address set of its data accesses
    /// through a pointer or with several addresses, where one is known.
    pub addr_sets: FxHashMap<(u16, bool), BTreeSet<u16>>,
    /// The address sets the stores write, as the analysis took them ([`crate::vsa::Aimed`]).
    pub aimed: crate::vsa::Aimed,
    /// Per `(zp),Y` access whose pointer pair holds a set of words on every path, the words
    /// ([`crate::vsa::St::pw`]).
    pub ptr_sets: FxHashMap<u16, BTreeSet<u16>>,
    /// The field of each byte of a decided field ([`crate::Opts::fields`]).
    pub fields: FxHashMap<u16, u32>,
}

impl Graph {
    /// The `JSR`s the dispatch function `key` serves, ascending.
    pub fn served(&self, key: u16) -> Vec<u16> {
        let mut out: Vec<u16> = (self.dispatch.iter())
            .filter(|e| e.1 .0 == key)
            .map(|(&s, _)| s)
            .collect();
        out.sort_unstable();
        out
    }
    /// The hull of the pointers the `JMP (ind)` at `pc` jumps through, where the start states
    /// give them.
    pub(crate) fn vector(&self, pc: u16) -> Option<Iv> {
        let ws = self.vectors.get(&pc)?;
        let ivs = ws.iter().map(|&w| crate::dispatch::ind_iv(w));
        ivs.reduce(|a, b| Iv {
            lo: a.lo.min(b.lo),
            hi: a.hi.max(b.hi),
        })
    }
}

/// Stack-pointer effect of a `Next` instruction: pushes and pulls by count, `None` for an
/// instruction that sets SP (TXS, TAS, LAS).
pub fn stack_delta(op: u8) -> Option<i32> {
    match op {
        0x48 | 0x08 => Some(-1),
        0x68 | 0x28 => Some(1),
        0x9a | 0x9b | 0xbb => None,
        _ => Some(0),
    }
}

/// Opcodes whose template accesses are pushes and pulls.
pub fn is_stack_op(op: u8) -> bool {
    matches!(op, 0x48 | 0x08 | 0x68 | 0x28)
}

/// How a run-time page-1 check covers access `i` of `op`'s template.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Check {
    /// Checked before it: no earlier op of the instruction has an effect.
    Own,
    /// Covered by the check of an earlier access to the same address.
    Same,
    /// Not checkable at the instruction boundary.
    No,
}

pub fn page1_check(op: u8, i: usize) -> Check {
    let ops = Template::of(op).ops();
    let mut addrs: Vec<Vn> = Vec::new();
    let mut effect = false;
    for o in ops {
        if matches!(o.opc, Opc::Load | Opc::Store) {
            if addrs.len() == i {
                return match (addrs.contains(&o.ins[0]), effect) {
                    (true, _) => Check::Same,
                    (false, false) => Check::Own,
                    _ => Check::No,
                };
            }
            addrs.push(o.ins[0]);
        }
        addrs.retain(|&a| a != o.out);
        effect |= o.opc == Opc::Store || o.out.space() == Space::Reg;
    }
    Check::No
}

struct Ctx<'a> {
    img: &'a [u8; 0x10000],
    cells: &'a FixedBitSet,
    edges: &'a FxHashMap<u16, Vec<u16>>,
    /// Per site, the starts the certified runs went to ([`Fixpoint::took`]).
    took: &'a FxHashMap<u16, Vec<u16>>,
    /// What the runs executed at the starts their states hold different code at.
    steps: &'a Steps,
    /// The transfers the code leaves unresolved ([`Fixpoint::failed`]).
    failed: &'a FxHashSet<u16>,
    /// Targets from the code, which replace the facts'.
    stat: &'a FxHashMap<u16, BTreeSet<u16>>,
    values: &'a FxHashMap<u16, BTreeSet<u8>>,
    /// The `BRK` vector as the instruction's configuration maps it.
    brk: u16,
}

impl Ctx<'_> {
    /// The targets of the computed transfer `op` at `pc`: those the code gives, else those the
    /// certified runs took, else the facts' and the `image`'s.
    fn computed(&self, pc: u16, op: u8, image: Option<u16>) -> Vec<u16> {
        if let Some(t) = self.stat.get(&pc) {
            return t.iter().copied().collect();
        }
        let took: Option<Vec<u16>> = (self.steps.taken(pc, op))
            .map(|t| t.iter().copied().collect())
            .or_else(|| self.took.get(&pc).cloned());
        let facts = self.edges.get(&pc).into_iter().flatten();
        let mut v: Vec<u16> = (facts.chain(took.iter().flatten()).copied())
            .chain(image.filter(|_| took.is_none()))
            .collect();
        v.sort_unstable();
        v.dedup();
        v
    }
    /// [`Self::computed`] of an `RTS`/`RTI`: the runs' targets are its calls' return sites
    /// unless it jumps to an address the code does not give.
    fn returned(&self, pc: u16, op: u8) -> Vec<u16> {
        match self.stat.contains_key(&pc) || self.failed.contains(&pc) {
            true => self.computed(pc, op, None),
            false => self.edges.get(&pc).cloned().unwrap_or_default(),
        }
    }
    fn tg(&self, pc: u16, op: u8, cell: bool, image: u16) -> Tg {
        match cell {
            true => Tg::Calc(self.computed(pc, op, Some(image))),
            false => Tg::At(image),
        }
    }
    fn word(&self, a: u16) -> u16 {
        u16::from_le_bytes([self.img[a as usize], self.img[a.wrapping_add(1) as usize]])
    }
    fn opcodes(&self, pc: u16) -> Vec<u8> {
        if let Some(ops) = self.steps.opcodes(pc) {
            return ops;
        }
        let held = self.img[pc as usize];
        let mut v = BTreeSet::from([held]);
        if self.cells.contains(pc as usize) || !self.steps.may(pc, held) {
            v.extend(self.values.get(&pc).into_iter().flatten());
        }
        let ran: Vec<u8> = (v.iter().copied())
            .filter(|&op| self.steps.may(pc, op))
            .collect();
        match ran.is_empty() {
            true => v.into_iter().collect(),
            false => ran,
        }
    }
    fn flow(&self, pc: u16, op: u8) -> Flow {
        let t = Template::of(op);
        let (a1, a2) = (pc.wrapping_add(1), pc.wrapping_add(2));
        let next = pc.wrapping_add(t.len as u16);
        let opnd = t.len > 1 && self.cells.contains(a1 as usize)
            || t.len > 2 && self.cells.contains(a2 as usize);
        let w = self.word(a1);
        match t.ctrl {
            CtrlKind::Next => Flow::Next(next),
            CtrlKind::Br { .. } => Flow::Br {
                t: self.tg(
                    pc,
                    op,
                    opnd,
                    next.wrapping_add(self.img[a1 as usize] as i8 as u16),
                ),
                f: next,
            },
            CtrlKind::Jmp => Flow::Jmp(self.tg(pc, op, opnd, w)),
            CtrlKind::JmpInd => Flow::JmpInd(self.computed(pc, op, None)),
            CtrlKind::Jsr => Flow::Jsr {
                t: self.tg(pc, op, opnd, w),
                ret: next,
            },
            CtrlKind::Rts => Flow::Rts(self.returned(pc, op)),
            CtrlKind::Rti => Flow::Rti(self.returned(pc, op)),
            CtrlKind::Brk => Flow::Brk(self.computed(pc, op, Some(self.brk))),
            CtrlKind::Jam => Flow::Jam,
        }
    }
}

/// Successor addresses of a flow (every candidate).
pub fn flow_succs(f: &Flow) -> Vec<u16> {
    match f {
        Flow::Next(n) => vec![*n],
        Flow::Br { t, f } => t.all().iter().copied().chain([*f]).collect(),
        Flow::Jmp(t) => t.all().to_vec(),
        Flow::Jsr { t, ret } => t.all().iter().copied().chain([*ret]).collect(),
        Flow::JmpInd(v) | Flow::Rts(v) | Flow::Rti(v) | Flow::Brk(v) => v.clone(),
        Flow::Jam => vec![],
    }
}

/// Operand bytes of the instruction at `pc` (`None` for cells or past its length).
pub fn operand_bytes(
    img: &[u8; 0x10000],
    cells: &FixedBitSet,
    pc: u16,
    len: u8,
) -> [Option<u8>; 2] {
    std::array::from_fn(|i| {
        let a = pc.wrapping_add(i as u16 + 1);
        (len as usize > i + 1 && !cells.contains(a as usize)).then(|| img[a as usize])
    })
}

/// The configuration an entry runs in: the first its calls were seen at, else the image's.
pub fn entry_config(m: &BankMap, img: &[u8; 0x10000], facts: &Facts, pc: u16) -> u8 {
    let seen = facts.entry_port.iter().find(|e| e.0 == pc);
    let (d, v) = seen
        .and_then(|e| e.1.first().copied())
        .unwrap_or((img[m.dir as usize], img[m.data as usize]));
    m.config(d, v)
}

/// Discover the program reachable from `entries` relative to `img`. With a bank map each start
/// is decoded in the configuration it first ran in (else the one it is first reached in), its
/// bytes from ROM where that configuration maps ROM.
///
/// The code cells, their value sets and the targets of computed transfers found from the code
/// ([`crate::dispatch`]) are a joint least fixpoint from none: each round decodes the program
/// they give and analyses it, and they only grow. `loaded` is the `[lo, hi)` the program was
/// loaded to, where tables end at the latest. An `RTS`/`RTI` whose pulled address the code
/// gives targets for jumps through it within the same fixpoint; which computed transfers stay
/// unresolved (to the targets the certified runs took, else their facts') is decided on a
/// converged program, and the fixpoint is recomputed until that does not grow. The bytes of the
/// `volatile` ranges are never constant: a device answers any value, what `devices` gives. With
/// `reach` the graph holds the address hulls of pointer loads. `free` holds the variables the
/// host's init leaves: bytes of unknown value (their values over its runs, in run order), as the
/// facts' writes are. With `once` each entry runs once from `img`: a store makes cells only of the
/// code bytes of the instructions that may run after it ([`After`]) and needs no code check.
/// The stores of the instructions `idle` at other than one address write nothing. None where `extends` says of the graph,
/// before its pointer reach is found, that it is to be found anew.
pub fn discover(
    inp: &Input,
    matched: bool,
    reach: Option<crate::vsa::Wanted>,
    executed: Option<&FixedBitSet>,
    idle: &FixedBitSet,
    extends: impl FnOnce(&Graph) -> bool,
) -> Option<Graph> {
    let _span = crate::prof::span("discover");
    let (img, entries, facts, loaded, volatile) = (
        inp.img,
        &inp.entries[..],
        &inp.facts,
        inp.loaded,
        inp.volatile,
    );
    let mut edges: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    for &(p, q) in &facts.edges {
        edges.entry(p).or_default().push(q);
    }
    for v in edges.values_mut() {
        v.sort_unstable();
        v.dedup();
    }
    let mut took: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    if let Some(x) = executed {
        for &(p, q) in inp.ran_edges.iter().filter(|e| x.contains(e.1 as usize)) {
            took.entry(p).or_default().push(q);
        }
    }
    let steps = match (executed, inp.bank) {
        (Some(x), None) => Steps::new(&inp.runs(), x),
        _ => Steps::default(),
    };
    // Run once from the image, an entry no input decides runs one path: its instructions'
    // operands are those of that run.
    let ran = match (inp.once, entries, inp.bank, inp.entry_sp) {
        (true, [e], None, Some(sp)) => {
            let mut input = FixedBitSet::with_capacity(0x10000);
            input.insert_range(..);
            if let Some((lo, hi)) = loaded {
                input.set_range(lo as usize..(hi as usize).min(0x10000), false);
            }
            for &(lo, hi) in volatile {
                input.insert_range(lo as usize..(hi as usize).min(0x10000));
            }
            input.extend(facts.writes.iter().map(|w| w.0 as usize));
            input.union_with(&inp.free_bits);
            crate::once::run(img, e, sp, &input).unwrap_or_default()
        }
        _ => crate::once::Ran::default(),
    };
    let mut fix = Fixpoint {
        inp,
        ran,
        executed,
        idle,
        matched,
        edges,
        carried: carried(img, &took),
        took,
        steps,
        failed: FxHashSet::default(),
        reach,
        constant: {
            let mut c = FixedBitSet::with_capacity(0x10000);
            if let Some((lo, hi)) = loaded {
                c.insert_range(lo as usize..(hi as usize).min(0x10000));
            }
            for &(lo, hi) in volatile {
                c.set_range(lo as usize..(hi as usize).min(0x10000), false);
            }
            for a in facts
                .writes
                .iter()
                .map(|w| w.0)
                .chain(inp.free.keys().copied())
            {
                c.set(a as usize, false);
            }
            c
        },
    };
    // Fewer constant bytes only raise the rounds' least fixpoint: the next run's rounds start
    // from where the last converged. A failed jump drops targets, so its run starts from none.
    let mut from: Option<Start> = None;
    loop {
        let (mut g, jumps, start) = fix.run(from.as_ref());
        // Bytes read as constant that a store with an address set may write are not.
        let mut w = g.written.clone();
        let bad: Vec<usize> = g
            .tables
            .iter()
            .map(|&a| a as usize)
            .filter(|&a| w.contains(a) && fix.constant.contains(a))
            .collect();
        if !bad.is_empty() {
            w.intersect_with(&fix.constant);
            fix.constant.difference_with(&w);
            from = Some(start);
            continue;
        }
        // Nor are the table bytes a store from a constant base plus an index with no address
        // set may write: any of its interval.
        let iw = indexed_writes(&g);
        let indexed: Vec<usize> = g
            .tables
            .iter()
            .map(|&a| a as usize)
            .filter(|&a| fix.constant.contains(a) && iw.contains(a))
            .collect();
        if !indexed.is_empty() {
            for a in indexed {
                fix.constant.set(a, false);
            }
            from = Some(start);
            continue;
        }
        let failed: Vec<u16> = (jumps.iter())
            .filter(|(_, j)| **j == crate::dispatch::Jump::Fail)
            .map(|(&pc, _)| pc)
            .chain(fix.refuted(&g, &jumps))
            .filter(|pc| !fix.failed.contains(pc))
            .collect();
        if failed.is_empty() {
            if fix.reach.is_some() && extends(&g) {
                return None;
            }
            fix.reach(&mut g);
            return Some(g);
        }
        fix.failed.extend(failed);
        from = None;
    }
}

/// Where the rounds of [`Fixpoint::run`] start: the code cells, their values, the targets,
/// the narrowed jumps, the stores' address sets and the stores that lost theirs.
type Start = (
    FixedBitSet,
    FxHashMap<u16, BTreeSet<u8>>,
    FxHashMap<u16, BTreeSet<u16>>,
    FxHashSet<u16>,
    crate::vsa::Aimed,
    FxHashSet<(u16, u8, usize)>,
);

/// The bytes a lift from start states holds constant (*Init*): of the bytes of `free`, those
/// holding one value in every state that no store of the program may write (its address set,
/// else its address interval). A pair of bytes an instruction reads as one address is
/// constant as a whole or not at all: one of its bytes a variable keeps the other a variable.
#[derive(Clone, Debug)]
pub struct Hold {
    /// The variables the host's init leaves, every one with its values per run.
    pub free: Vec<(u16, Vec<u8>)>,
    /// The bytes held constant.
    pub held: FixedBitSet,
}

impl Hold {
    /// Every byte of `free` holding one value in every run held, but those the certified
    /// runs store (`stored`): a byte play writes holds another value at a later call.
    pub fn new(free: &[(u16, Vec<u8>)], stored: &[u16]) -> Self {
        let mut held = FixedBitSet::with_capacity(0x10000);
        held.extend(
            (free.iter())
                .filter(|(_, v)| v.windows(2).all(|w| w[0] == w[1]))
                .map(|e| e.0 as usize),
        );
        for &a in stored {
            held.set(a as usize, false);
        }
        Hold {
            free: free.to_vec(),
            held,
        }
    }

    /// The variables left: `free` but the bytes held.
    pub fn free(&self) -> Vec<(u16, Vec<u8>)> {
        (self.free.iter())
            .filter(|e| !self.held.contains(e.0 as usize))
            .cloned()
            .collect()
    }

    /// The bytes of `free` holding one value in every run but not held, each with that value:
    /// what the entries' first call starts from whatever the state.
    pub fn known(&self) -> Vec<(u16, Vec<u8>)> {
        (self.free.iter())
            .filter(|(a, v)| !self.held.contains(*a as usize) && v.windows(2).all(|w| w[0] == w[1]))
            .map(|(a, v)| (*a, v[..1].to_vec()))
            .collect()
    }

    /// Lets go of the held bytes a store of `g` may write ([`stored`]), and of both bytes of
    /// each pointer pair of its instructions one byte of which is held and a variable the
    /// other; whether it let go of any.
    pub fn settle(&mut self, g: &Graph) -> bool {
        let mut var = stored(g);
        let n = self.held.count_ones(..);
        self.held.difference_with(&var);
        for (a, _) in &self.free {
            if !self.held.contains(*a as usize) {
                var.insert(*a as usize);
            }
        }
        let pairs = pointer_pairs(&g.img, g.vars.keys().copied());
        loop {
            let held = &self.held;
            let split: Vec<(u16, u16)> = (pairs.iter())
                .filter(|&&(lo, hi)| {
                    held.contains(lo as usize) != held.contains(hi as usize)
                        && (var.contains(lo as usize) || var.contains(hi as usize))
                })
                .copied()
                .collect();
            if split.is_empty() {
                break;
            }
            for (lo, hi) in split {
                for b in [lo, hi] {
                    self.held.set(b as usize, false);
                    var.insert(b as usize);
                }
            }
        }
        self.held.count_ones(..) < n
    }
}

/// The byte pairs the instructions at `starts` of `img` read as one address, but those of
/// page 1: three-byte operands, the zero-page pointers of `(zp,X)` (`X` 0) and `(zp),Y`, the
/// pointer of `JMP (ind)` and the `BRK` vector.
pub fn pointer_pairs(img: &[u8; 0x10000], starts: impl Iterator<Item = u16>) -> Vec<(u16, u16)> {
    let mut out = Vec::new();
    for pc in starts {
        let op = img[pc as usize];
        let b1 = img[pc.wrapping_add(1) as usize];
        if op == 0x00 {
            out.push((0xfffe, 0xffff));
        }
        if Template::of(op).len == 3 {
            out.push((pc.wrapping_add(1), pc.wrapping_add(2)));
        }
        if op & 0x1d == 0x01 || op & 0x1d == 0x11 {
            out.push((b1 as u16, b1.wrapping_add(1) as u16));
        }
        if op == 0x6c {
            let w = u16::from_le_bytes([b1, img[pc.wrapping_add(2) as usize]]);
            out.push((w, di_pcode::ind_hi(w)));
        }
    }
    out.retain(|p| p.0 >> 8 != 1);
    out.sort_unstable();
    out.dedup();
    out
}

/// The bytes a store of `g` may write: its address set where it has one, else its address
/// interval (an address past `$FFFF` wraps).
pub fn stored(g: &Graph) -> FixedBitSet {
    let mut out = FixedBitSet::with_capacity(0x10000);
    for (&pc, vs) in &g.vars {
        if let Some(set) = g.addr_sets.get(&(pc, true)) {
            out.extend(set.iter().map(|&a| a as usize));
            continue;
        }
        for x in vs
            .iter()
            .flat_map(|v| &v.acc)
            .filter(|x| x.store && !x.dummy)
        {
            let (lo, n) = (
                x.addr.lo as usize & 0xffff,
                (x.addr.hi - x.addr.lo) as usize + 1,
            );
            let end = lo + n.min(0x10000);
            out.insert_range(lo..end.min(0x10000));
            out.insert_range(..end.saturating_sub(0x10000));
        }
    }
    out
}

/// The bytes the stores of `g` from a constant base plus an index register with no address
/// set may write: their address intervals.
fn indexed_writes(g: &Graph) -> FixedBitSet {
    let mut out = FixedBitSet::with_capacity(0x10000);
    for (&pc, vs) in &g.vars {
        if g.addr_sets.contains_key(&(pc, true))
            || (1..3).any(|i| g.cells.contains(pc.wrapping_add(i) as usize))
        {
            continue;
        }
        for v in vs {
            let t = Template::of(v.op);
            if t.len != 3 || crate::dispatch::index_reg(v.op).is_none() {
                continue;
            }
            for x in v.acc.iter().filter(|x| x.store && !x.dummy) {
                out.insert_range(x.addr.lo as usize..(x.addr.hi as usize + 1).min(0x10000));
            }
        }
    }
    out
}

/// The `(RTS or RTI, target)` transfers of the certified runs `took` that go to the return
/// site of a `JSR` whose routine never reaches them, over every transfer the runs made: the
/// program kept the address elsewhere (a routine that saves its caller's stack and one that
/// pushes it back), so it is no return from that call.
fn carried(img: &[u8; 0x10000], took: &FxHashMap<u16, Vec<u16>>) -> FxHashSet<(u16, u16)> {
    let ctrl = |pc: u16| Template::of(img[pc as usize]).ctrl;
    let mut reach: FxHashMap<u16, FixedBitSet> = FxHashMap::default();
    let mut out = FxHashSet::default();
    for (&pc, to) in took {
        if !matches!(ctrl(pc), CtrlKind::Rts | CtrlKind::Rti) {
            continue;
        }
        for &t in to {
            let call = t.wrapping_sub(3);
            if ctrl(call) != CtrlKind::Jsr || !took.contains_key(&call) {
                continue;
            }
            let body = reach.entry(call).or_insert_with(|| {
                let mut seen = FixedBitSet::with_capacity(0x10000);
                let mut work = took[&call].clone();
                while let Some(q) = work.pop() {
                    if !seen.put(q as usize) {
                        work.extend(took.get(&q).into_iter().flatten());
                    }
                }
                seen
            });
            if !body.contains(pc as usize) {
                out.insert((pc, t));
            }
        }
    }
    out
}

/// The inner fixpoint of [`discover`] for given unresolved transfers.
struct Fixpoint<'a> {
    inp: &'a Input<'a>,
    matched: bool,
    edges: FxHashMap<u16, Vec<u16>>,
    /// Per site, the starts the certified runs went to from it ([`crate::Opts::ran_edges`]).
    took: FxHashMap<u16, Vec<u16>>,
    /// The returns of the certified runs through an address memory carried ([`carried`]).
    carried: FxHashSet<(u16, u16)>,
    /// What the runs executed at the starts their states hold different code at.
    steps: Steps,
    /// The transfers whose targets the code does not give, or gives without one the certified
    /// runs took ([`Fixpoint::refuted`]).
    failed: FxHashSet<u16>,
    /// Loaded bytes taken as constant: those no store with an address set wrote in an
    /// earlier round, nor the facts.
    constant: FixedBitSet,
    /// What the address hulls of pointer loads take, when wanted.
    reach: Option<crate::vsa::Wanted<'a>>,
    /// The operands of the one run no input decides ([`crate::once`]).
    ran: crate::once::Ran,
    /// The instruction starts the run facts show ran ([`crate::Opts::ran`]).
    executed: Option<&'a FixedBitSet>,
    /// Instructions whose stores are taken to write nothing.
    idle: &'a FixedBitSet,
}

/// The addresses the stores of `ran` ([`crate::Opts::ran_accesses`]) take.
fn stores(ran: &[(u16, bool, Vec<u16>)]) -> impl Iterator<Item = u16> + '_ {
    (ran.iter().filter(|e| e.1)).flat_map(|e| e.2.iter().copied())
}

/// The addresses of each access site of `ran` ([`crate::Opts::ran_accesses`]).
fn accesses(ran: &[(u16, bool, Vec<u16>)]) -> crate::steps::Accesses {
    (ran.iter())
        .map(|(pc, store, at)| ((*pc, *store), at.clone()))
        .collect()
}

/// The bytes runs storing at `stored` may change: those, the stack's and the `volatile` ones.
fn changed(volatile: &[(u32, u32)], stored: impl Iterator<Item = u16>) -> FixedBitSet {
    let mut out = FixedBitSet::with_capacity(0x10000);
    out.extend(stored.map(usize::from));
    out.insert_range(0x100..0x200);
    for &(lo, hi) in volatile {
        out.insert_range(lo as usize..(hi as usize).min(0x10000));
    }
    out
}

/// What the runs from each start state may do: its own accesses of `states`
/// ([`crate::Opts::ran_states`]) and those of `ran` no state's runs make.
fn owned(
    volatile: &[(u32, u32)],
    ran: &[(u16, bool, Vec<u16>)],
    states: &[Vec<(u16, bool, Vec<u16>)>],
) -> Vec<crate::steps::Own> {
    let mut made: FxHashSet<(u16, bool, u16)> = FxHashSet::default();
    for (pc, store, at) in states.iter().flatten() {
        made.extend(at.iter().map(|&a| (*pc, *store, a)));
    }
    let more: Vec<(u16, bool, Vec<u16>)> = (ran.iter())
        .map(|(pc, store, at)| {
            let at = at.iter().filter(|&&a| !made.contains(&(*pc, *store, a)));
            (*pc, *store, at.copied().collect())
        })
        .collect();
    (states.iter())
        .map(|own| {
            let mut at = accesses(own);
            for (pc, store, xs) in more.iter().filter(|e| !e.2.is_empty()) {
                at.entry((*pc, *store)).or_default().extend(xs);
            }
            crate::steps::Own {
                stored: changed(volatile, stores(own).chain(stores(&more))),
                at,
                sites: own.iter().map(|e| e.0).collect(),
            }
        })
        .collect()
}

/// What a lift takes from its caller: the image every entry starts from, the entries (with
/// the decimal flag declared), the run facts and what the host says of memory and its init.
pub struct Input<'a> {
    pub img: &'a [u8; 0x10000],
    pub entries: Vec<Entry>,
    pub facts: Facts,
    pub bank: Option<&'a BankMap>,
    /// The `[lo, hi)` the program was loaded to ([`crate::Opts::loaded`]).
    pub loaded: Option<(u32, u32)>,
    pub volatile: &'a [(u32, u32)],
    pub devices: &'a crate::dev::Devices,
    /// The fixpoints the lift solved.
    pub(crate) solves: &'a crate::vsa::Solves,
    /// The variables the host's init leaves, with their values per run.
    pub free: FxHashMap<u16, Vec<u8>>,
    /// The values of the variables in `free` the host's init's lift bounds.
    pub known: FxHashMap<u16, Vec<u8>>,
    /// Per access site `(pc, store)` the addresses the certified runs give it
    /// ([`crate::Opts::ran_accesses`]).
    pub ran_at: FxHashMap<(u16, bool), Vec<u16>>,
    /// The bytes the certified runs' stores reach (`ran_at`).
    pub ran_stored: FixedBitSet,
    /// Per start state what its own runs may store and access ([`crate::Opts::ran_states`]).
    pub(crate) ran_own: Vec<crate::steps::Own>,
    /// The transfers the certified runs record ([`crate::Opts::ran_edges`]).
    pub ran_edges: &'a [(u16, u16)],
    /// The field of each byte of a decided field ([`crate::Opts::fields`]).
    pub fields: FxHashMap<u16, u32>,
    /// Each entry runs once ([`discover`]).
    pub once: bool,
    pub entry_sp: Option<u8>,
    /// The bytes the facts saw written and the host init's variables, with their values
    /// ([`observed`]).
    pub values: FxHashMap<u16, BTreeSet<u8>>,
    /// The addresses of `values`.
    pub observed: FixedBitSet,
    /// The addresses of `free`.
    pub free_bits: FixedBitSet,
}

impl<'a> Input<'a> {
    /// The input of a lift of `entries` with `opts`.
    pub(crate) fn new(
        img: &'a [u8; 0x10000],
        entries: Vec<Entry>,
        facts: Facts,
        volatile: &'a [(u32, u32)],
        opts: &'a crate::Opts,
        bank: Option<&'a BankMap>,
        solves: &'a crate::vsa::Solves,
    ) -> Self {
        let free: FxHashMap<u16, Vec<u8>> = opts.free.iter().cloned().collect();
        let known: FxHashMap<u16, Vec<u8>> = (opts.known.iter())
            .filter(|e| free.contains_key(&e.0))
            .cloned()
            .collect();
        let values = observed(&facts, &free, &known);
        let bits = |xs: &mut dyn Iterator<Item = u16>| {
            let mut b = FixedBitSet::with_capacity(0x10000);
            b.extend(xs.map(usize::from));
            b
        };
        Input {
            observed: bits(&mut values.keys().copied()),
            free_bits: bits(&mut free.keys().copied()),
            ran_stored: bits(&mut stores(&opts.ran_accesses)),
            img,
            entries,
            facts,
            bank,
            loaded: opts.loaded,
            volatile,
            devices: &opts.devices,
            solves,
            free,
            known,
            ran_at: accesses(&opts.ran_accesses),
            ran_own: owned(volatile, &opts.ran_accesses, &opts.ran_states),
            ran_edges: &opts.ran_edges,
            fields: opts.fields.iter().copied().collect(),
            once: opts.once,
            entry_sp: opts.entry_sp,
            values,
        }
    }

    /// The certified runs' start states and transfers ([`Steps`]).
    fn runs(&self) -> Runs<'_> {
        Runs {
            img: self.img,
            entries: &self.entries,
            free: &self.free,
            edges: self.ran_edges,
            stored: changed(self.volatile, self.ran_stored.ones().map(|a| a as u16)),
            at: &self.ran_at,
            own: &self.ran_own,
        }
    }

    /// What the value analysis takes of this input, with the bytes taken as `constant`,
    /// those stores with address sets write (`written`) and their sets (`aimed`) and the operands
    /// of the one run (`ran`); no pointer reach, driver head or exit.
    pub fn given(
        &'a self,
        constant: &'a FixedBitSet,
        written: &'a FixedBitSet,
        aimed: &'a crate::vsa::Aimed,
        ran: &'a crate::once::Ran,
    ) -> crate::vsa::Given<'a> {
        crate::vsa::Given {
            inp: self,
            constant,
            reach: false,
            written,
            aimed,
            ran,
            drive: None,
            exit: false,
            steps: None,
        }
    }
}

/// The bytes `facts` saw written and the host init's variables (`free`, of which `known`
/// bounds some), with their values.
pub fn observed(
    facts: &Facts,
    free: &FxHashMap<u16, Vec<u8>>,
    known: &FxHashMap<u16, Vec<u8>>,
) -> FxHashMap<u16, BTreeSet<u8>> {
    let mut m: FxHashMap<u16, BTreeSet<u8>> = (free.iter())
        .map(|(&a, v)| (a, v.iter().copied().collect()))
        .collect();
    let known = known.iter().map(|(a, v)| (*a, v));
    for (a, v) in facts.writes.iter().map(|(a, v)| (*a, v)).chain(known) {
        m.entry(a).or_default().extend(v.iter().copied());
    }
    m
}

impl Fixpoint<'_> {
    /// The computed transfers of `g` the certified runs took to a target it leaves out: the
    /// code gives others (`jumps`), or takes an `RTS`/`RTI` to return to its calls alone, the
    /// runs' calls the lift leaves out ([`crate::Opts::ran`]) included and those that never
    /// reach it ([`carried`]) not.
    fn refuted(&self, g: &Graph, jumps: &FxHashMap<u16, crate::dispatch::Jump>) -> Vec<u16> {
        let rets: FxHashSet<u16> = (g.vars.iter())
            .flat_map(|(&pc, vs)| vs.iter().map(move |v| (pc, v)))
            .filter_map(|(pc, v)| match v.flow {
                Flow::Jsr { ret, .. } => Some(ret),
                Flow::Brk(_) => Some(pc.wrapping_add(2)),
                _ => None,
            })
            .chain(self.inp.ran_edges.iter().filter_map(|&(pc, _)| {
                match Template::of(self.inp.img[pc as usize]).ctrl {
                    CtrlKind::Jsr => Some(pc.wrapping_add(3)),
                    CtrlKind::Brk => Some(pc.wrapping_add(2)),
                    _ => None,
                }
            }))
            .collect();
        (self.took.iter())
            .filter(|(pc, to)| {
                let vs = g.vars.at(**pc);
                let returns = !jumps.contains_key(pc)
                    && (vs.iter()).any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)));
                let known = |t: &u16| {
                    returns && rets.contains(t) && !self.carried.contains(&(**pc, *t))
                        || vs.iter().any(|v| flow_succs(&v.flow).contains(t))
                };
                (returns || jumps.contains_key(pc)) && !to.iter().all(known)
            })
            .map(|(&pc, _)| pc)
            .collect()
    }

    /// The pointer reach of the program `g` the rounds settled on, when wanted.
    fn reach(&self, g: &mut Graph) {
        let Some(r) = self.reach else {
            return;
        };
        let inp = self.inp;
        let mut written = g.written.clone();
        written.union_with(r.held);
        let given = crate::vsa::Given {
            reach: true,
            drive: r.driven.filter(|_| !inp.once),
            exit: inp.once,
            steps: Some(&self.steps),
            ..inp.given(&self.constant, &written, &g.aimed, &self.ran)
        };
        let an = crate::vsa::analyze(&g.img, &g.cells, &mut g.vars, self.matched, &g.disp, &given);
        (g.reach, g.proven, g.regs, g.runs) = (an.reach, an.proven, an.regs, an.runs);
        g.exit = an.exit.unwrap_or_default();
        g.steady = an.steady;
        g.bases = an.bases;
        g.nocode.extend(an.bounded.keys().copied());
        g.bounded = an.bounded;
        guarded(g);
        // An index guard whose register holds only values inside its range on every run is
        // not emitted: the accesses keep the intervals it gave them, and the bytes loads read
        // must keep their bounds.
        let regs = &g.regs;
        let n = g.guards.len();
        g.guards.retain(|pc, &mut (r, ok)| {
            let held = regs
                .get(pc)
                .map(|x| crate::vsa::Bits::from_words(x[r as usize]));
            !held.is_some_and(|h| h.hull().is_some_and(|iv| ok.lo <= iv.lo && iv.hi <= ok.hi))
        });
        let guards = &g.guards;
        g.extents.retain(|pc, _| guards.contains_key(pc));
        if g.guards.len() < n {
            g.kept = kept(g, &an.bound, inp.volatile);
        }
    }

    fn run(&self, from: Option<&Start>) -> (Graph, FxHashMap<u16, crate::dispatch::Jump>, Start) {
        let inp = self.inp;
        let (img, entries, facts, bank) = (inp.img, &inp.entries[..], &inp.facts, inp.bank);
        let seen: FxHashMap<u16, u8> = match bank {
            Some(_) => facts.banks.iter().map(|(p, c)| (*p, c[0])).collect(),
            None => FxHashMap::default(),
        };
        let (observed, free_bits) = (&inp.values, &inp.free_bits);
        let mut cells = FixedBitSet::with_capacity(0x10000);
        // The bytes of the runs' instructions the start states differ in are cells whatever is
        // found: taken as the image's, they would give instructions no state holds.
        cells.extend(
            (self.steps.code())
                .filter(|a| observed.contains_key(a))
                .map(usize::from),
        );
        let mut values = observed.clone();
        let mut stat: FxHashMap<u16, BTreeSet<u16>> = FxHashMap::default();
        let mut narrowed: FxHashSet<u16> = FxHashSet::default();
        let mut aimed = crate::vsa::Aimed::default();
        let mut lost: FxHashSet<(u16, u8, usize)> = FxHashSet::default();
        if let Some(f) = from {
            (cells, values, stat, narrowed, aimed, lost) = f.clone();
        }
        // The stores' address sets, each round taken as what the stores write: a store keeps
        // its set while every round finds one, growing to the sets found; one a round finds
        // none for (or no store) is dropped for good, so the rounds end at sets that hold of
        // the states computed with them.
        loop {
            let mut cimg = Box::new(*img);
            let mut rom_code = FixedBitSet::with_capacity(0x10000);
            let mut cfg: FxHashMap<u16, u8> = FxHashMap::default();
            let mut vars: FxHashMap<u16, Vec<Var>> = FxHashMap::default();
            let mut cut = FixedBitSet::with_capacity(0x10000);
            let mut work: Vec<(u16, u8)> = entries
                .iter()
                .map(|e| (e.pc, bank.map_or(0, |m| entry_config(m, img, facts, e.pc))))
                .collect();
            while let Some((pc, c)) = work.pop() {
                if vars.contains_key(&pc) {
                    continue;
                }
                let c = seen.get(&pc).copied().unwrap_or(c);
                if let Some(m) = bank.filter(|m| m.back(c, pc) == Back::Rom) {
                    for i in 0..Template::of(m.rom[pc as usize]).len as u16 {
                        let a = pc.wrapping_add(i);
                        if m.back(c, a) == Back::Rom {
                            cimg[a as usize] = m.rom[a as usize];
                            rom_code.insert(a as usize);
                        }
                    }
                }
                cfg.insert(pc, c);
                let vec = |a: u16| match bank {
                    Some(m) if m.back(c, a) == Back::Rom => m.rom[a as usize],
                    _ => img[a as usize],
                };
                let ctx = Ctx {
                    img: &cimg,
                    cells: &cells,
                    edges: &self.edges,
                    took: &self.took,
                    steps: &self.steps,
                    failed: &self.failed,
                    stat: &stat,
                    values: &values,
                    brk: u16::from_le_bytes([vec(0xfffe), vec(0xffff)]),
                };
                let vs: Vec<Var> = if self.executed.is_some_and(|x| !x.contains(pc as usize)) {
                    // Never run: a one-byte stop holding nothing of the instruction.
                    cut.insert(pc as usize);
                    vec![Var {
                        op: CUT_OP,
                        flow: Flow::Jam,
                        acc: Vec::new(),
                    }]
                } else {
                    ctx.opcodes(pc)
                        .into_iter()
                        .map(|op| Var {
                            op,
                            flow: ctx.flow(pc, op),
                            acc: Vec::new(),
                        })
                        .collect()
                };
                work.extend(vs.iter().flat_map(|v| flow_succs(&v.flow)).map(|t| (t, c)));
                vars.insert(pc, vs);
            }
            let mut code = FixedBitSet::with_capacity(0x10000);
            for (&pc, vs) in &vars {
                // An instruction that never ran keeps its bytes the program's code.
                let len = |v: &Var| {
                    let op = if cut.contains(pc as usize) {
                        cimg[pc as usize]
                    } else {
                        v.op
                    };
                    Template::of(op).len as u16
                };
                for v in vs {
                    for i in 0..len(v) {
                        code.insert(pc.wrapping_add(i) as usize);
                    }
                }
            }
            // An `RTS`/`RTI` jumps through the address its code pushed where the code gives its
            // targets: the return sites ∪ those targets grow with the fixpoint.
            let disp: FxHashSet<u16> = stat
                .keys()
                .copied()
                .filter(|pc| {
                    vars.get(pc).is_some_and(|vs| {
                        vs.iter()
                            .any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)))
                    })
                })
                .collect();
            let none = FixedBitSet::new();
            let given = crate::vsa::Given {
                steps: Some(&self.steps),
                ..inp.given(&self.constant, &none, &aimed, &self.ran)
            };
            let mut an = crate::vsa::analyze(&cimg, &cells, &mut vars, self.matched, &disp, &given);
            let facts_only =
                crate::certified::aim(&mut an.stores, &vars, &inp.ran_at, self.steps.own());
            // An idle store at one address keeps it: its copies patch theirs there.
            for st in (an.stores.iter_mut())
                .filter(|s| self.idle.contains(s.pc as usize))
                .filter(|s| s.addrs.as_ref().is_none_or(|a| a.len() != 1))
            {
                st.addrs = Some(Vec::new());
            }
            let mut written: FxHashMap<u16, BTreeSet<u8>> = FxHashMap::default();
            let mut later = After::new(&vars, entries, inp.once);
            for st in &an.stores {
                let late = later.of(st.pc);
                for &a in st.addrs.iter().flatten() {
                    if late.is_some_and(|l| !l.contains(a as usize)) {
                        continue;
                    }
                    let s = written.entry(a).or_default();
                    match an.cellvals.get(&a) {
                        Some(Some(v)) => s.extend(v),
                        // A cell of unknown values (its entry byte the host init's) still
                        // takes the values the stores of known values write as variants.
                        _ if st.deps.is_empty() => {
                            s.extend(st.vals.iter().flatten());
                            s.extend(st.pairs.iter().flatten().filter(|p| p.0 == a).map(|p| p.1));
                        }
                        _ => {}
                    }
                }
            }
            let mut next = FixedBitSet::with_capacity(0x10000);
            let mut nvalues = observed.clone();
            for a in code.ones().filter(|&a| !rom_code.contains(a)) {
                let a16 = a as u16;
                let st = written.get(&a16);
                if observed.contains_key(&a16) || st.is_some() {
                    next.insert(a);
                    nvalues
                        .entry(a16)
                        .or_default()
                        .extend(st.into_iter().flatten());
                }
            }
            // Monotone: cells, their values, targets, address sets and dropped stores only
            // grow, in finite lattices, so the fixpoint terminates.
            next.union_with(&cells);
            for (a, v) in &values {
                nvalues.entry(*a).or_default().extend(v);
            }
            let mut nstat = stat.clone();
            for (&pc, j) in &an.jumps {
                if let (crate::dispatch::Jump::Targets(t, _, _, _), false) =
                    (j, self.failed.contains(&pc))
                {
                    let kept = ran_targets(self.executed, t);
                    if kept.len() < t.len() {
                        narrowed.insert(pc);
                    }
                    nstat.entry(pc).or_default().extend(kept);
                }
            }
            let mut naimed = crate::vsa::Aimed::default();
            for s in &an.stores {
                let k = (s.pc, s.op, s.ai);
                match (&s.addrs, lost.contains(&k)) {
                    (Some(a), false) => {
                        let mut v: Vec<u16> = a.clone();
                        v.extend(aimed.get(&k).into_iter().flatten());
                        v.sort_unstable();
                        v.dedup();
                        naimed.insert(k, v);
                    }
                    (None, false) if aimed.contains_key(&k) => {
                        lost.insert(k);
                    }
                    _ => {}
                }
            }
            lost.extend(aimed.keys().filter(|k| !naimed.contains_key(k)));
            if next == cells && nvalues == values && nstat == stat && naimed == aimed {
                let start = (
                    cells.clone(),
                    values.clone(),
                    stat.clone(),
                    narrowed.clone(),
                    aimed.clone(),
                    lost.clone(),
                );
                let pull_clear = crate::vsa::pull_clear(&vars, entries);
                let tables: BTreeSet<u16> = an
                    .jumps
                    .iter()
                    .filter(|(pc, _)| !self.failed.contains(pc))
                    .flat_map(|(_, j)| match j {
                        crate::dispatch::Jump::Targets(_, b, _, _) => b.clone(),
                        crate::dispatch::Jump::Fail => Vec::new(),
                    })
                    .chain(an.reads.iter().copied())
                    .collect();
                let mut constcode = code.clone();
                constcode.difference_with(&cells);
                constcode.difference_with(&rom_code);
                constcode.extend(tables.iter().map(|&a| a as usize));
                let mut closed = FixedBitSet::with_capacity(0x10000);
                let mut vals = FxHashMap::default();
                for a in cells.ones() {
                    // A start's opcodes are closed only where none of its values is left out.
                    let vs = vars.get(&(a as u16)).filter(|_| !cut.contains(a));
                    let lifted = |o: &u8| vs.is_none_or(|vs| vs.iter().any(|v| v.op == *o));
                    let v = an.cellvals.get(&(a as u16)).and_then(Option::as_ref);
                    if let Some(v) = v.filter(|v| v.iter().all(lifted)) {
                        closed.insert(a);
                        vals.insert(a as u16, v.clone());
                    }
                }
                // Run once, a store meets constant code only where it ran or never runs: one
                // with an address set makes cells of the rest, one of an interval needs a
                // check where it may hit a table or code that may run after it.
                let nocode = an
                    .stores
                    .iter()
                    .filter(|s| match &s.addrs {
                        Some(a) => inp.once || a.iter().all(|&x| !constcode.contains(x as usize)),
                        None => later.of(s.pc).is_some_and(|l| {
                            (s.addr.lo as usize..=s.addr.hi.min(0xffff) as usize).all(|x| {
                                !constcode.contains(x)
                                    || !l.contains(x) && !tables.contains(&(x as u16))
                            })
                        }),
                    })
                    .map(|s| (s.pc, s.op, s.ai))
                    .collect();
                let dispatch: FxHashMap<u16, (u16, Vec<u16>)> = {
                    let mut by: BTreeMap<Vec<u16>, Vec<u16>> = BTreeMap::new();
                    for (&pc, vs) in &vars {
                        if let [Var {
                            flow:
                                Flow::Jsr {
                                    t: Tg::Calc(fs), ..
                                },
                            ..
                        }] = &vs[..]
                        {
                            if !fs.is_empty() && fs.iter().all(|f| vars.contains_key(f)) {
                                by.entry(fs.clone()).or_default().push(pc);
                            }
                        }
                    }
                    // Keyed by a site no call or entry enters (its key names a function).
                    let entered: FxHashSet<u16> = vars
                        .values()
                        .flatten()
                        .flat_map(|v| match &v.flow {
                            Flow::Jsr { t, .. } => t.all().to_vec(),
                            _ => Vec::new(),
                        })
                        .chain(entries.iter().map(|e| e.pc))
                        .collect();
                    by.into_iter()
                        .filter_map(|(fs, sites)| {
                            let key = *sites.iter().filter(|s| !entered.contains(s)).min()?;
                            Some(sites.into_iter().map(move |s| (s, (key, fs.clone()))))
                        })
                        .flatten()
                        .collect()
                };
                let mut sels: FxHashMap<u16, crate::dispatch::Selector> = (an.sels.iter())
                    .filter(|(pc, _)| !self.failed.contains(pc))
                    .map(|(&pc, x)| (pc, x.clone()))
                    .collect();
                let mut served: BTreeMap<u16, Vec<u16>> = BTreeMap::new();
                for (&s, d) in &dispatch {
                    served.entry(d.0).or_default().push(s);
                }
                for (key, sites) in served {
                    let one = (sites.iter())
                        .map(|s| sels.get(s).cloned())
                        .reduce(crate::dispatch::meet_sel)
                        .flatten();
                    match one {
                        Some(x) => sels.insert(key, x),
                        None => sels.remove(&key),
                    };
                }
                let mut ran_sets: FxHashMap<(u16, bool), BTreeSet<u16>> = FxHashMap::default();
                // An access through operand cells the one run gives reaches the
                // address their bytes make.
                for (&pc, o) in &self.ran {
                    let t = Template::of(o[0]);
                    let celled =
                        (1..t.len as u16).any(|i| cells.contains(pc.wrapping_add(i) as usize));
                    if !celled
                        || !vars
                            .get(&pc)
                            .is_some_and(|vs| vs.iter().any(|v| v.op == o[0]))
                    {
                        continue;
                    }
                    let mut acc = Vec::new();
                    absint(
                        t.ops(),
                        [Some(o[1]), Some(o[2])],
                        &mut TOP_ENV.clone(),
                        &mut acc,
                    );
                    for x in acc.iter().filter(|x| !x.dummy) {
                        if let Some(a) = x.addr.value() {
                            ran_sets.entry((pc, x.store)).or_default().insert(a as u16);
                        }
                    }
                }
                // An access through self-modified operand bytes reaches the addresses the
                // certified runs give it, never a product of its operand bytes' values.
                for (&pc, vs) in vars.iter() {
                    let Some(v) = vs.first() else {
                        continue;
                    };
                    let len = Template::of(v.op).len as u16;
                    if !(1..len).any(|i| cells.contains(pc.wrapping_add(i) as usize)) {
                        continue;
                    }
                    for store in [false, true] {
                        if let Some(at) = inp.ran_at.get(&(pc, store)) {
                            ran_sets.entry((pc, store)).or_default().extend(at);
                        }
                    }
                }
                let mut extents: FxHashMap<u16, Vec<crate::why::Extent>> = FxHashMap::default();
                let g = Graph {
                    ran_ops: self.steps.own().clone(),
                    vectors: self.steps.vectors().clone(),
                    ran_code: self.steps.held().to_vec(),
                    reach: FxHashMap::default(),
                    bases: FxHashMap::default(),
                    proven: FxHashMap::default(),
                    runs: Vec::new(),
                    regs: FxHashMap::default(),
                    kept: Vec::new(),
                    bounded: FxHashMap::default(),
                    exit: Vec::new(),
                    steady: Vec::new(),
                    disp,
                    vars,
                    cut,
                    arms: None,
                    dead: FxHashSet::default(),
                    joins: FxHashMap::default(),
                    guarded: FxHashSet::default(),
                    fields: inp.fields.clone(),
                    cells,
                    free: free_bits.clone(),
                    code,
                    edges: self.edges.clone(),
                    img: cimg,
                    rom_code,
                    cfg,
                    data: FxHashMap::default(),
                    zones: vec![PAGE1],
                    from: an.from,
                    live: an.live,
                    dec: an.dec,
                    pull_clear,
                    ind: an.ind,
                    narrowed,
                    stat: stat
                        .into_iter()
                        .map(|(pc, t)| (pc, t.into_iter().collect()))
                        .collect(),
                    origins: an
                        .jumps
                        .iter()
                        .filter(|(pc, _)| !self.failed.contains(pc))
                        .filter_map(|(&pc, j)| match j {
                            crate::dispatch::Jump::Targets(_, _, _, o) => Some((pc, o.clone())),
                            crate::dispatch::Jump::Fail => None,
                        })
                        .collect(),
                    sels,
                    carried: an.carried.clone(),
                    nocode,
                    closed,
                    vals,
                    known: (an.cellvals.iter())
                        .filter_map(|(&a, v)| Some((a, v.clone()?)))
                        .collect(),
                    guards: {
                        // Index guards: what the program reads past its tables' extents.
                        let mut gs: FxHashMap<u16, (u8, Iv)> = FxHashMap::default();
                        let jumped = an.jumps.iter().filter(|(pc, _)| !self.failed.contains(pc));
                        let from_jumps = jumped.flat_map(|(_, j)| match j {
                            crate::dispatch::Jump::Targets(_, _, g, _) => g.clone(),
                            crate::dispatch::Jump::Fail => Vec::new(),
                        });
                        for x in an.guards.iter().copied().chain(from_jumps) {
                            let e = gs.entry(x.pc).or_insert((x.reg, x.ok));
                            if e.0 == x.reg {
                                let ext = extents.entry(x.pc).or_default();
                                if !ext.contains(&x.ext) {
                                    ext.push(x.ext);
                                }
                            }
                            if let (true, Some(m)) = (e.0 == x.reg, crate::vsa::meet(e.1, x.ok)) {
                                e.1 = m;
                            }
                        }
                        gs
                    },
                    extents,
                    past: an.past.clone(),
                    dispatch,
                    ptr_sets: {
                        let mut m: FxHashMap<u16, BTreeSet<u16>> = FxHashMap::default();
                        for ((pc, _, _), w) in &an.ptrs {
                            m.entry(*pc).or_default().extend(w);
                        }
                        m
                    },
                    addr_sets: {
                        let mut m: FxHashMap<(u16, bool), BTreeSet<u16>> = FxHashMap::default();
                        for ((pc, _, _), a) in an.loads.iter().chain(&an.indexed) {
                            m.entry((*pc, false)).or_default().extend(a);
                        }
                        for s in
                            (an.stores.iter()).filter(|s| !facts_only.contains(&(s.pc, s.op, s.ai)))
                        {
                            if let Some(a) = s.addrs.as_ref().filter(|a| a.len() > 1) {
                                m.entry((s.pc, true)).or_default().extend(a);
                            }
                        }
                        for (k, a) in ran_sets {
                            m.entry(k).or_default().extend(a);
                        }
                        m
                    },
                    written: {
                        // The host init's stores are stores with address sets too.
                        let mut w = free_bits.clone();
                        for s in &an.stores {
                            w.extend(s.addrs.iter().flatten().map(|&a| a as usize));
                        }
                        w
                    },
                    tables,
                    aimed,
                };
                return (g, an.jumps, start);
            }
            aimed = naimed;
            cells = next;
            values = nvalues;
            stat = nstat;
        }
    }
}

/// The bytes `(addr, lo, hi)` a load of `g` may read, outside page 1 and the volatile ranges,
/// whose `bound` is narrower than a byte.
fn kept(g: &Graph, bound: &[Option<Iv>], volatile: &[(u32, u32)]) -> Vec<(u16, u8, u8)> {
    let mut read = FixedBitSet::with_capacity(0x10000);
    for a in g.vars.values().flatten().flat_map(|v| &v.acc) {
        if !a.store && !a.dummy {
            read.insert_range(a.addr.lo as usize..(a.addr.hi as usize + 1).min(0x10000));
        }
    }
    read.set_range(0x100..0x200, false);
    for &(lo, hi) in volatile {
        read.set_range(lo as usize..(hi as usize).min(0x10000), false);
    }
    (read.ones())
        .filter_map(|a| {
            let b = bound.get(a).copied().flatten()?;
            (b.hi - b.lo < 0xff).then_some((a as u16, b.lo as u8, b.hi as u8))
        })
        .collect()
}

/// The accesses of `g` at each instruction an index guard checks met with the addresses they
/// reach with the guarded register inside the guard's range, which is all a run past the guard
/// touches: their intervals, a load's proven hull ([`Graph::proven`]) and a store's run
/// ([`Graph::bounded`]).
fn guarded(g: &mut Graph) {
    let mut acc = Vec::new();
    for (&pc, &(r, ok)) in &g.guards {
        for v in g.vars.get_mut(&pc).into_iter().flatten() {
            let t = Template::of(v.op);
            let mut env = TOP_ENV;
            env[r as usize] = ok;
            acc.clear();
            absint(
                t.ops(),
                operand_bytes(&g.img, &g.cells, pc, t.len),
                &mut env,
                &mut acc,
            );
            for (ai, (a, x)) in v.acc.iter_mut().zip(&acc).enumerate() {
                let Some(m) = crate::vsa::meet(a.addr, x.addr).filter(|_| !a.dummy) else {
                    continue;
                };
                a.addr = m;
                let key = (pc, v.op, ai);
                if !a.store {
                    if let Some((h, _)) = g.proven.get_mut(&key) {
                        *h = crate::vsa::meet(*h, m).unwrap_or(*h);
                    }
                    continue;
                }
                let run = g.bounded.entry(key).or_insert((m.lo, m.hi + 1));
                *run = (run.0.max(m.lo), run.1.min(m.hi + 1).max(run.0.max(m.lo)));
            }
        }
    }
}

/// The code bytes of the instructions that may run after an instruction in one call of an
/// entry run once, with calls matched to their returns: those of the routines (the entries,
/// `JSR` and `BRK` targets) holding it from it on, of every routine they call, and of each
/// caller from the call's return site on, once the routine returns. Memoized per
/// instruction; `None` when entries are not run once.
struct After<'a> {
    vars: &'a FxHashMap<u16, Vec<Var>>,
    /// Per routine, its own instructions (a call continuing at its return site).
    body: FxHashMap<u16, FxHashSet<u16>>,
    /// Per routine, the code bytes of it and of every routine it calls.
    full: FxHashMap<u16, FixedBitSet>,
    /// Per routine, the return sites of its calls.
    sites: FxHashMap<u16, Vec<u16>>,
    memo: FxHashMap<u16, FixedBitSet>,
    once: bool,
}

/// The calls of a flow: its callees and return site.
fn call(pc: u16, f: &Flow) -> Option<(Vec<u16>, u16)> {
    match f {
        Flow::Jsr { t, ret } => Some((t.all().to_vec(), *ret)),
        Flow::Brk(t) => Some((t.clone(), pc.wrapping_add(2))),
        _ => None,
    }
}

impl<'a> After<'a> {
    fn new(vars: &'a FxHashMap<u16, Vec<Var>>, entries: &[Entry], once: bool) -> Self {
        let mut sites: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        let mut roots: Vec<u16> = entries.iter().filter(|_| once).map(|e| e.pc).collect();
        for (&pc, v) in vars
            .iter()
            .filter(|_| once)
            .flat_map(|(p, vs)| vs.iter().map(move |v| (p, v)))
        {
            if let Some((ts, ret)) = call(pc, &v.flow) {
                for t in ts {
                    sites.entry(t).or_default().push(ret);
                    roots.push(t);
                }
            }
        }
        roots.sort_unstable();
        roots.dedup();
        let body: FxHashMap<u16, FxHashSet<u16>> =
            roots.iter().map(|&t| (t, Self::walk(vars, [t]))).collect();
        let mut full = FxHashMap::default();
        for &t in &roots {
            let mut out = FixedBitSet::with_capacity(0x10000);
            let (mut work, mut seen) = (vec![t], FxHashSet::default());
            while let Some(r) = work.pop() {
                if !seen.insert(r) {
                    continue;
                }
                for &p in body.get(&r).into_iter().flatten() {
                    for v in vars.at(p) {
                        for i in 0..Template::of(v.op).len as u16 {
                            out.insert(p.wrapping_add(i) as usize);
                        }
                        work.extend(call(p, &v.flow).into_iter().flat_map(|c| c.0));
                    }
                }
            }
            full.insert(t, out);
        }
        After {
            vars,
            body,
            full,
            sites,
            memo: FxHashMap::default(),
            once,
        }
    }

    /// The instructions reached from `from` without returning: a call continues at its return
    /// site, an `RTS`/`RTI` at its computed targets alone.
    fn walk(
        vars: &FxHashMap<u16, Vec<Var>>,
        from: impl IntoIterator<Item = u16>,
    ) -> FxHashSet<u16> {
        let mut seen = FxHashSet::default();
        let mut work: Vec<u16> = from.into_iter().collect();
        while let Some(p) = work.pop() {
            if !seen.insert(p) {
                continue;
            }
            for v in vars.at(p) {
                match call(p, &v.flow) {
                    Some((_, ret)) => work.push(ret),
                    None => work.extend(flow_succs(&v.flow)),
                }
            }
        }
        seen
    }

    fn of(&mut self, pc: u16) -> Option<&FixedBitSet> {
        if !self.once {
            return None;
        }
        if !self.memo.contains_key(&pc) {
            let vars = self.vars;
            let mut out = FixedBitSet::with_capacity(0x10000);
            let succs = |p: u16| -> Vec<u16> {
                vars.at(p)
                    .iter()
                    .flat_map(|v| match call(p, &v.flow) {
                        Some((_, ret)) => vec![ret],
                        None => flow_succs(&v.flow),
                    })
                    .collect()
            };
            // Each start is the code after it in every routine holding it.
            let (mut work, mut done) = (vec![(pc, true)], FxHashSet::default());
            while let Some((q, skip)) = work.pop() {
                if !done.insert((q, skip)) {
                    continue;
                }
                let start = if skip { succs(q) } else { vec![q] };
                let seen = Self::walk(vars, start);
                for &p in &seen {
                    for v in vars.at(p) {
                        for i in 0..Template::of(v.op).len as u16 {
                            out.insert(p.wrapping_add(i) as usize);
                        }
                        for c in call(p, &v.flow).into_iter().flat_map(|c| c.0) {
                            if let Some(f) = self.full.get(&c) {
                                out.union_with(f);
                            }
                        }
                    }
                }
                // Returning: each routine holding `q` that `seen` returns from goes back to its
                // callers' return sites.
                let returns = seen.iter().any(|p| {
                    (vars.get(p).into_iter().flatten())
                        .any(|v| matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)))
                });
                if returns {
                    for (t, b) in &self.body {
                        if b.contains(&q) {
                            for &r in self.sites.get(t).into_iter().flatten() {
                                work.push((r, false));
                            }
                        }
                    }
                }
            }
            self.memo.insert(pc, out);
        }
        self.memo.get(&pc)
    }
}

/// Operands of an instruction with constant bytes in place of cells (for slot values that
/// are fully constant).
pub fn operands(b: [Option<u8>; 2]) -> Operands {
    Operands::new(b[0].unwrap_or(0), b[1].unwrap_or(0))
}

/// The targets `t` of a computed transfer that the starts `executed` shows ran hold: none of
/// the program is a target no run reached (none `executed`: every target).
fn ran_targets(executed: Option<&FixedBitSet>, t: &[u16]) -> Vec<u16> {
    match executed {
        Some(x) => t
            .iter()
            .copied()
            .filter(|&a| x.contains(a as usize))
            .collect(),
        None => t.to_vec(),
    }
}

impl Graph {
    /// Whether the code gives every target the computed transfer at `pc` may take: its
    /// table in `stat` is closed (none the run facts did not record left out).
    pub fn closed_at(&self, pc: u16) -> bool {
        self.stat.contains_key(&pc) && !self.narrowed.contains(&pc)
    }
    /// The `origins` of the computed transfer at `pc`: of one the run facts narrowed, those
    /// whose target it kept.
    pub fn kept_origins(&self, pc: u16) -> Option<Vec<(u16, u16)>> {
        let o = self.origins.get(&pc)?;
        Some(match (self.narrowed.contains(&pc), self.stat.get(&pc)) {
            (true, Some(st)) => o.iter().copied().filter(|x| st.contains(&x.1)).collect(),
            _ => o.clone(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The data access of opcode `op` (operand bytes `b`, `X` and `Y` as given).
    fn data_access(op: u8, b: [Option<u8>; 2], x: Iv, y: Iv) -> Access {
        let mut env = TOP_ENV;
        env[di_pcode::reg::X] = x;
        env[di_pcode::reg::Y] = y;
        let mut acc = Vec::new();
        absint(Template::of(op).ops(), b, &mut env, &mut acc);
        *acc.iter().rev().find(|a| !a.dummy).unwrap()
    }

    #[test]
    fn a_return_through_an_address_pushed_back_is_no_return() {
        let mut img = [0u8; 0x10000];
        img[0x1000..0x1007].copy_from_slice(&[0x20, 0x00, 0x20, 0x20, 0x10, 0x20, 0x60]);
        img[0x2000] = 0x60;
        img[0x2010..0x2012].copy_from_slice(&[0xea, 0x60]);
        img[0x3000] = 0x60;
        let took: FxHashMap<u16, Vec<u16>> = [
            (0x1000, vec![0x2000]),
            (0x1003, vec![0x2010]),
            (0x2000, vec![0x1003]),
            (0x2010, vec![0x2011]),
            (0x2011, vec![0x1006]),
            (0x3000, vec![0x1003, 0x1006, 0x4000]),
        ]
        .into_iter()
        .collect();
        let want = FxHashSet::from_iter([(0x3000, 0x1003), (0x3000, 0x1006)]);
        assert_eq!(carried(&img, &took), want);
    }

    #[test]
    fn a_byte_the_runs_store_is_never_held() {
        let free = vec![
            (0x7c, vec![0xff, 0xff]),
            (0x7d, vec![1, 1]),
            (0x7e, vec![1, 2]),
        ];
        let h = Hold::new(&free, &[0x7c]);
        assert!(!h.held.contains(0x7c) && h.held.contains(0x7d) && !h.held.contains(0x7e));
        assert_eq!(h.known(), vec![(0x7c, vec![0xff])]);
    }

    #[test]
    fn pointer_pair_and_index_are_found_through_y_and_x() {
        let b = [Some(0xfb), None];
        let y = Iv { lo: 0, hi: 7 };
        let a = data_access(0xb1, b, Iv::full(1), y);
        let p = a.ptr.unwrap();
        assert_eq!(
            (p.lo, p.hi, p.idx),
            (Some(Iv::exact(0xfb)), Iv::exact(0xfc), 7)
        );
        assert!(a.addr.meets(0x100, 0x200));
        let a = data_access(0xb1, [Some(0xff), None], Iv::full(1), Iv::full(1));
        assert_eq!(a.ptr.unwrap().hi, Iv::exact(0));
        let a = data_access(0xa1, b, Iv::exact(2), Iv::full(1));
        assert_eq!(a.ptr.unwrap().hi, Iv::exact(0xfe));
        let a = data_access(0xa1, b, Iv { lo: 0, hi: 3 }, Iv::full(1));
        let p = a.ptr.unwrap();
        assert_eq!((p.hi, p.idx), (Iv { lo: 0xfc, hi: 0xff }, 0));
    }

    #[test]
    fn the_pointer_itself_and_other_modes_have_no_pointer() {
        let b = [Some(0xfb), Some(0x20)];
        for op in [0xad, 0xbd, 0xb9, 0xa5, 0xb5] {
            assert_eq!(
                data_access(op, b, Iv::full(1), Iv::full(1)).ptr,
                None,
                "{op:x}"
            );
        }
        let a = data_access(0xb1, [None, None], Iv::full(1), Iv::exact(3));
        assert_eq!(a.ptr.unwrap().hi, Iv::full(1));
        assert_eq!(a.ptr.unwrap().idx, 3);
    }

    #[test]
    fn flags_written_by_their_templates() {
        let (c, z) = (di_pcode::reg::C, di_pcode::reg::Z);
        assert!(writes(0x69, c) && writes(0xe6, z) && !writes(0xe6, c));
        assert!(!writes(0x85, c) && !writes(0x85, z) && writes(0x18, c));
    }

    #[test]
    fn a_store_back_of_the_loaded_byte_is_marked() {
        let mut env = TOP_ENV;
        let mut acc = Vec::new();
        absint(
            Template::of(0xe6).ops(),
            [Some(0xfc), None],
            &mut env,
            &mut acc,
        );
        let stores: Vec<bool> = acc.iter().filter(|a| a.store).map(|a| a.back).collect();
        assert_eq!(stores, [true, false]);
    }
}
