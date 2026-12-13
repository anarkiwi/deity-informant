//! Each 6502/6510 opcode's roles, data dependences and bit-level dependence rules, read off
//! the P-Code templates di-pcode holds (`deity_informant.lifter.template`).
//!
//! Locations an opcode reads and writes are symbols: register `r < 16` (a P-Code register
//! offset), [`O1`]/[`O2`] the operand bytes, [`LOAD0`]` + k` the byte of the k-th data load.
//! An output is a register, [`STORE0`]` + k` the byte of the k-th data store, or [`PC_OUT`] a
//! branch's condition. [`Sem::of`] gives an opcode's [`Sem`] (docs/native.md, *Semantics*).

use std::collections::{BTreeMap, BTreeSet};
use std::sync::OnceLock;

use di_pcode::{CtrlKind, Op, Opc, Slot, Space, Template, Vn};

#[rustfmt::skip]
mod names_gen;

pub use names_gen::{OPCODES, REGISTERS};

/// The symbol of operand byte 1.
pub const O1: u8 = 16;
/// The symbol of operand byte 2.
pub const O2: u8 = 17;
/// The symbol of the first data load's byte.
pub const LOAD0: u8 = 20;
/// The output of the first data store's byte.
pub const STORE0: u8 = 16;
/// The output that is a branch's condition.
pub const PC_OUT: u8 = 31;
/// A [`BitRule`] without a gate.
pub const NO_GATE: u8 = 0xFF;
/// Set in a [`BitRule::gate`] whose symbol ORs the source's bits away (else it ANDs them).
pub const OR_GATE: u8 = 0x80;

const A: u8 = 0;
const X: u8 = 1;
const Y: u8 = 2;
const SP: u8 = 3;
const C: u8 = 8;
const Z: u8 = 9;
const N: u8 = 14;
const DATA: [u8; 3] = [A, X, Y];

/// The name of P-Code register `r`, `r<offset>` for one without a name.
pub fn register_name(r: u8) -> String {
    REGISTERS
        .iter()
        .find(|(o, _)| *o == r)
        .map_or_else(|| format!("r{r}"), |(_, n)| n.to_string())
}

/// An expression an output is defined by, as `deity_informant.flow.semantics` spells it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Tree {
    /// A register's value at the instruction's start.
    R(u8),
    /// An operand-derived constant of these operand bytes.
    O(Vec<u8>),
    /// A fixed constant.
    C(u32),
    /// The k-th data load's byte.
    L(u8),
    /// A load of several bytes.
    Loads(Vec<u8>),
    /// A temporary never set.
    Unknown,
    /// An operation on its inputs.
    Op(Opc, Vec<Tree>),
}

impl Tree {
    fn op(&self) -> Option<(Opc, &[Tree])> {
        match self {
            Tree::Op(o, k) => Some((*o, k)),
            _ => None,
        }
    }

    /// The expression without masks of every bit of a byte.
    fn bare(&self) -> &Tree {
        let mut t = self;
        while let Tree::Op(Opc::IntAnd, k) = t {
            if k[1] != Tree::C(255) {
                break;
            }
            t = &k[0];
        }
        t
    }

    fn is_operand(&self) -> bool {
        matches!(self, Tree::L(_) | Tree::O(_))
    }
}

/// A bitwise operation of a logic value class.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Bitwise {
    And,
    Or,
    Xor,
}

/// The value class of what an opcode computes, with its parameter
/// (`deity_informant.flow.semantics.role`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Value {
    Load(u8),
    Move(u8, u8),
    Step(u8, i8),
    Logic(Bitwise),
    Anc(Bitwise),
    Alr,
    Shift { left: bool, rotate: bool },
    Arith(i8),
    Lax,
    Clobber(Vec<u8>),
    Carry(Tree),
    Flags,
    Nz,
    Inert,
    Push(Option<u8>),
    Pull(Option<u8>),
    Sp,
    Compare(u8),
}

/// An opcode's stack use.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stack {
    Push,
    Pull,
}

/// An opcode's roles: what it reads, writes, loads and stores, its stack use, control kind
/// and value class (docs/flow.md, *Semantics*). Register sets are masks of P-Code offsets.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Role {
    pub mn: &'static str,
    pub mode: &'static str,
    pub len: u8,
    pub reads: u32,
    pub writes: u32,
    pub loads: u8,
    pub stores: u8,
    pub rmw: bool,
    pub stack: Option<Stack>,
    pub ctrl: CtrlKind,
    pub value: Value,
    pub compares: bool,
    pub stored: Option<u8>,
    pub mstep: i8,
    pub wild: bool,
    /// Each register output a fixed constant defines, in the order the P-Code sets them.
    pub consts: Vec<(u8, u32)>,
}

/// One data access of an opcode: a load or store of slot `k`, its address's inputs.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Access {
    pub store: bool,
    pub k: u8,
    pub inputs: u32,
    /// Whether the address is the stack pointer's.
    pub stack: bool,
}

/// How bits of source symbol `src` reach output `dst`: bit `j` of row `i` of `rows`
/// (`rows >> 8 * i & 0xFF`) set where output bit `i` may depend on source bit `j`. With a
/// `gate` symbol `g` (not [`NO_GATE`]), source bit `j` reaches the output only where `g`'s bit
/// `j` is 1 ([`OR_GATE`] clear) or 0 (set): where `g` holds the same value on every run, the
/// other bits do not.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct BitRule {
    pub dst: u8,
    pub src: u8,
    pub rows: u64,
    pub gate: u8,
}

impl BitRule {
    /// `rows` with the gate applied for gate symbol value `g`: the source bits it lets through.
    #[inline]
    pub fn gated(&self, g: u8) -> u64 {
        let keep = if self.gate & OR_GATE != 0 { !g } else { g };
        self.rows & (keep as u64).wrapping_mul(0x0101_0101_0101_0101)
    }
}

/// An opcode's control kind as the taint distinguishes it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Next,
    Branch,
    Jmp,
    Jsr,
    JmpInd,
    Rts,
    Rti,
    Brk,
    Jam,
}

/// Everything di-sem knows of one opcode.
#[derive(Clone, Debug)]
pub struct Sem {
    pub kind: Kind,
    pub len: u8,
    /// `(output, inputs)`, each load's value depending on its address too, by output.
    pub outs: Vec<(u8, u32)>,
    /// Per data load, its address's inputs, each load's value depending on its address.
    pub load_addr: Vec<u32>,
    /// Per data store, as `load_addr`.
    pub store_addr: Vec<u32>,
    /// `outs` with each load depending only on the byte it reads.
    pub vals: Vec<(u8, u32)>,
    /// `(output, inputs)` in the order the P-Code first sets each, each load depending only on
    /// the byte it reads (`semantics.deps`).
    pub deps: Vec<(u8, u32)>,
    /// Each data access, in order, its address's inputs as `deps` reads them.
    pub accesses: Vec<Access>,
    /// The bit rules of every output, by output, source and gate.
    pub bits: Vec<BitRule>,
    /// The expression defining each output, in the order of `deps`.
    pub trees: Vec<(u8, Tree)>,
    pub role: Role,
}

impl Sem {
    /// The [`Sem`] of `opcode`.
    pub fn of(opcode: u8) -> &'static Sem {
        &table()[opcode as usize]
    }
}

/// Every opcode's [`Sem`], computed once.
pub fn table() -> &'static [Sem] {
    static T: OnceLock<Vec<Sem>> = OnceLock::new();
    T.get_or_init(|| (0..=255u8).map(compile).collect())
}

/// The ops of a template that only drive the bus: a throw-away read, or a read-modify-write's
/// dummy write of the loaded byte back before the store of the result.
pub fn bus_only(ops: &[Op]) -> Vec<bool> {
    let loaded: Vec<(Vn, Vn)> = ops
        .iter()
        .filter(|o| o.opc == Opc::Load && !o.out.is_none())
        .map(|o| (o.out, o.ins[0]))
        .collect();
    ops.iter()
        .enumerate()
        .map(|(i, o)| {
            (o.opc == Opc::Load && o.out.is_none())
                || (o.opc == Opc::Store
                    && loaded
                        .iter()
                        .any(|(out, at)| *out == o.ins[1] && *at == o.ins[0])
                    && ops[i + 1..]
                        .iter()
                        .any(|p| p.opc == Opc::Store && p.ins[0] == o.ins[0]))
        })
        .collect()
}

fn kind(c: CtrlKind) -> Kind {
    match c {
        CtrlKind::Next => Kind::Next,
        CtrlKind::Br { .. } => Kind::Branch,
        CtrlKind::Jmp => Kind::Jmp,
        CtrlKind::JmpInd => Kind::JmpInd,
        CtrlKind::Jsr => Kind::Jsr,
        CtrlKind::Rts => Kind::Rts,
        CtrlKind::Rti => Kind::Rti,
        CtrlKind::Brk => Kind::Brk,
        CtrlKind::Jam => Kind::Jam,
    }
}

/// The operand bytes a constant is built from.
fn slot_offsets(s: Slot) -> Vec<u8> {
    match s {
        Slot::Fixed => vec![],
        Slot::B1 | Slot::B1Inc => vec![1],
        Slot::Word => vec![1, 2],
        Slot::B2Inc => vec![2],
    }
}

fn operand_mask(s: Slot) -> u32 {
    slot_offsets(s)
        .iter()
        .fold(0, |m, &o| m | 1 << (O1 + o - 1))
}

/// The byte-level run of a template: each output's inputs and each access's address inputs.
struct Flow {
    outs: BTreeMap<u8, u32>,
    order: Vec<u8>,
    accesses: Vec<Access>,
}

fn flow(t: &Template, addressed: bool) -> Flow {
    let ops = t.ops();
    let dummy = bus_only(ops);
    // Per register and temporary: its inputs, and whether its expression reads SP.
    let mut regs: [Option<(u32, bool)>; 16] = [None; 16];
    let mut uniq: BTreeMap<u32, (u32, bool)> = BTreeMap::new();
    let (mut outs, mut order, mut accesses) = (BTreeMap::new(), Vec::new(), Vec::new());
    let (mut nl, mut ns) = (0u8, 0u8);
    let get = |vn: Vn, regs: &[Option<(u32, bool)>; 16], uniq: &BTreeMap<u32, (u32, bool)>| match vn
        .space()
    {
        Space::Const => (operand_mask(vn.slot()), false),
        Space::Unique => uniq.get(&vn.off()).copied().unwrap_or((0, false)),
        _ => regs[vn.off() as usize].unwrap_or((1 << vn.off(), vn.off() == SP as u32)),
    };
    for (i, op) in ops.iter().enumerate() {
        if dummy[i] {
            continue;
        }
        let (at, stack) = get(op.ins[0], &regs, &uniq);
        if op.opc == Opc::Store {
            for _ in 0..op.ins[1].size() {
                let v = get(op.ins[1], &regs, &uniq).0;
                if outs.insert(STORE0 + ns, v).is_none() {
                    order.push(STORE0 + ns);
                }
                accesses.push(Access {
                    store: true,
                    k: ns,
                    inputs: at,
                    stack,
                });
                ns += 1;
            }
            continue;
        }
        let load = op.opc == Opc::Load;
        let (mut deps, mut sp) = (0, false);
        for (j, vn) in op.inputs().iter().enumerate() {
            let (d, s) = get(*vn, &regs, &uniq);
            if j > 0 || addressed || !load {
                deps |= d;
            }
            sp |= s;
        }
        if load {
            for _ in 0..op.out.size() {
                deps |= 1 << (LOAD0 + nl);
                accesses.push(Access {
                    store: false,
                    k: nl,
                    inputs: at,
                    stack,
                });
                nl += 1;
            }
            sp = false;
        }
        if op.out.space() == Space::Reg {
            let r = op.out.off() as u8;
            regs[r as usize] = Some((deps, sp));
            if outs.insert(r, deps).is_none() {
                order.push(r);
            }
        } else {
            uniq.insert(op.out.off(), (deps, sp));
        }
    }
    if let CtrlKind::Br { flag, .. } = t.ctrl {
        let v = regs[flag as usize].map_or(1 << flag, |r| r.0);
        if outs.insert(PC_OUT, v).is_none() {
            order.push(PC_OUT);
        }
    }
    Flow {
        outs,
        order,
        accesses,
    }
}

/// The expression of each output, in the order the P-Code first sets each.
fn trees(t: &Template) -> Vec<(u8, Tree)> {
    let ops = t.ops();
    let dummy = bus_only(ops);
    let mut regs: BTreeMap<u32, Tree> = BTreeMap::new();
    let mut uniq: BTreeMap<u32, Tree> = BTreeMap::new();
    let mut out: Vec<(u8, Tree)> = Vec::new();
    let (mut nl, mut ns) = (0u8, 0u8);
    let tree = |vn: Vn, regs: &BTreeMap<u32, Tree>, uniq: &BTreeMap<u32, Tree>| -> Tree {
        match vn.space() {
            Space::Const if vn.slot() != Slot::Fixed => Tree::O(slot_offsets(vn.slot())),
            Space::Const => Tree::C(vn.off()),
            Space::Unique => uniq.get(&vn.off()).cloned().unwrap_or(Tree::Unknown),
            _ => regs
                .get(&vn.off())
                .cloned()
                .unwrap_or(Tree::R(vn.off() as u8)),
        }
    };
    let put = |out: &mut Vec<(u8, Tree)>, d: u8, t: Tree| match out.iter_mut().find(|o| o.0 == d) {
        Some(o) => o.1 = t,
        None => out.push((d, t)),
    };
    for (i, op) in ops.iter().enumerate() {
        if dummy[i] {
            continue;
        }
        if op.opc == Opc::Store {
            for _ in 0..op.ins[1].size() {
                put(&mut out, STORE0 + ns, tree(op.ins[1], &regs, &uniq));
                ns += 1;
            }
            continue;
        }
        let node = match op.opc {
            Opc::Load => {
                let k: Vec<u8> = (0..op.out.size() as u8).map(|j| nl + j).collect();
                nl += k.len() as u8;
                if k.len() == 1 {
                    Tree::L(k[0])
                } else {
                    Tree::Loads(k)
                }
            }
            Opc::Copy => tree(op.ins[0], &regs, &uniq),
            o => Tree::Op(
                o,
                op.inputs().iter().map(|v| tree(*v, &regs, &uniq)).collect(),
            ),
        };
        if op.out.space() == Space::Reg {
            regs.insert(op.out.off(), node.clone());
            put(&mut out, op.out.off() as u8, node);
        } else {
            uniq.insert(op.out.off(), node);
        }
    }
    out
}

fn bitwise(o: Opc) -> Option<Bitwise> {
    match o {
        Opc::IntAnd => Some(Bitwise::And),
        Opc::IntOr => Some(Bitwise::Or),
        Opc::IntXor => Some(Bitwise::Xor),
        _ => None,
    }
}

fn tree_of(trees: &[(u8, Tree)], d: u8) -> Option<&Tree> {
    trees.iter().find(|t| t.0 == d).map(|t| &t.1)
}

/// `(left, rotate)` of a shift of `A` by one, through the carry where it rotates.
fn shift(trees: &[(u8, Tree)]) -> Option<(bool, bool)> {
    let a = tree_of(trees, A)?.bare();
    let rot = matches!(a, Tree::Op(Opc::IntOr, _));
    let core = match (rot, a) {
        (true, Tree::Op(_, k)) => k[0].bare(),
        _ => a,
    };
    match core {
        Tree::Op(o @ (Opc::IntLeft | Opc::IntRight), k) if k[..] == [Tree::R(A), Tree::C(1)] => {
            Some((*o == Opc::IntLeft, rot))
        }
        _ => None,
    }
}

/// The value class of an opcode writing the one register `r`, None where none fits.
fn one(trees: &[(u8, Tree)], r: u8, flags: u32, stores: bool) -> Option<Value> {
    let t = tree_of(trees, r)?.bare();
    match t {
        Tree::L(_) | Tree::O(_) | Tree::Loads(_) => return Some(Value::Load(r)),
        Tree::R(s) if DATA.contains(s) && *s != r => return Some(Value::Move(*s, r)),
        Tree::Op(o @ (Opc::IntAdd | Opc::IntSub), k) if k[..] == [Tree::R(r), Tree::C(1)] => {
            return Some(Value::Step(r, if *o == Opc::IntAdd { 1 } else { -1 }))
        }
        _ => {}
    }
    if r != A {
        return None;
    }
    if let Some((o, k)) = t.op() {
        if let Some(b) = bitwise(o) {
            if k[0] == Tree::R(A) && k[1].is_operand() {
                return Some(if flags & 1 << C == 0 {
                    Value::Logic(b)
                } else {
                    Value::Anc(b)
                });
            }
        }
        if o == Opc::IntRight && flags & 1 << C != 0 {
            if let Tree::Op(Opc::IntAnd, ik) = k[0].bare() {
                if ik[0] == Tree::R(A) && ik[1].is_operand() {
                    return Some(Value::Alr);
                }
            }
        }
    }
    if flags & 1 << C == 0 || stores {
        return None;
    }
    if let Some((left, rotate)) = shift(trees) {
        return Some(Value::Shift { left, rotate });
    }
    if let Some(Tree::Op(Opc::IntEqual, k)) = tree_of(trees, Z) {
        match &k[0] {
            Tree::Op(Opc::IntAdd, _) => return Some(Value::Arith(1)),
            Tree::Op(Opc::IntSub, _) => return Some(Value::Arith(-1)),
            _ => {}
        }
    }
    None
}

fn ctrl_value(c: CtrlKind) -> Option<Value> {
    match c {
        CtrlKind::Rti => Some(Value::Flags),
        CtrlKind::Next => None,
        _ => Some(Value::Inert),
    }
}

/// The value class an opcode computes ([`Role::value`]).
fn value(
    trees: &[(u8, Tree)],
    writes: u32,
    stack: Option<Stack>,
    ctrl: CtrlKind,
    stored: &[u32],
) -> Value {
    let data: Vec<u8> = DATA
        .iter()
        .copied()
        .filter(|r| writes & 1 << r != 0)
        .collect();
    let flags = writes & (1 << C | 1 << N | 1 << Z);
    if let Some(v) = ctrl_value(ctrl) {
        return v;
    }
    match stack {
        Some(Stack::Push) => {
            let a = stored.len() == 1 && stored[0] == 1 << A;
            return Value::Push(a.then_some(A));
        }
        Some(Stack::Pull) => return Value::Pull(data.contains(&A).then_some(A)),
        None => {}
    }
    if data.is_empty() && writes & 1 << SP != 0 {
        return Value::Sp;
    }
    if data.is_empty() && flags == 0 {
        return Value::Inert;
    }
    if data.len() == 1 {
        if let Some(v) = one(trees, data[0], flags, !stored.is_empty()) {
            return v;
        }
    }
    if data == [A, X] && tree_of(trees, A) == tree_of(trees, X) {
        if let Some(Tree::L(_) | Tree::Loads(_)) = tree_of(trees, A).map(Tree::bare) {
            return Value::Lax;
        }
    }
    if !data.is_empty() {
        return Value::Clobber(data);
    }
    if writes == 1 << C {
        return Value::Carry(tree_of(trees, C).cloned().unwrap_or(Tree::Unknown));
    }
    if flags & 1 << C != 0 {
        Value::Flags
    } else {
        Value::Nz
    }
}

fn role(op: u8, t: &Template, f: &Flow, trees: &[(u8, Tree)]) -> Role {
    let (mn, mode) = OPCODES[op as usize];
    let regs_only = |m: u32| m & 0xFFFF;
    let writes = f
        .outs
        .keys()
        .filter(|&&d| d < STORE0)
        .fold(0, |m, &d| m | 1 << d);
    let reads = f.outs.values().fold(0, |m, &v| m | regs_only(v))
        | f.accesses.iter().fold(0, |m, a| m | regs_only(a.inputs));
    let loads = f.accesses.iter().filter(|a| !a.store && !a.stack).count() as u8;
    let stores: Vec<u8> = (f.accesses.iter())
        .filter(|a| a.store && !a.stack)
        .map(|a| a.k)
        .collect();
    let pushes: Vec<u8> = (f.accesses.iter())
        .filter(|a| a.store && a.stack)
        .map(|a| a.k)
        .collect();
    let stack = if !pushes.is_empty() {
        Some(Stack::Push)
    } else if f.accesses.iter().any(|a| !a.store && a.stack) {
        Some(Stack::Pull)
    } else {
        None
    };
    // The stored values' inputs, each a symbol, deduplicated.
    let mut stored: BTreeSet<u32> = BTreeSet::new();
    for k in stores.iter().chain(&pushes) {
        let v = f.outs[&(STORE0 + k)];
        for b in 0..32 {
            if v & 1 << b != 0 {
                stored.insert(1 << b);
            }
        }
    }
    let stored: Vec<u32> = stored.into_iter().collect();
    let none: Vec<u32> = Vec::new();
    let mut value = value(
        trees,
        writes,
        stack,
        t.ctrl,
        if stores.is_empty() && pushes.is_empty() {
            &none
        } else {
            &stored
        },
    );
    let data_mask = DATA.iter().fold(0, |m, r| m | 1 << r);
    let c_in = f.outs.get(&C).copied().unwrap_or(0);
    let compares = writes & 1 << C != 0 && writes & data_mask == 0 && c_in & data_mask != 0;
    if value == Value::Flags && compares && stores.is_empty() {
        value = Value::Compare(DATA.into_iter().find(|r| c_in & 1 << r != 0).unwrap());
    }
    let wild = f
        .accesses
        .iter()
        .any(|a| a.store && !a.stack && a.inputs & f.outs[&(STORE0 + a.k)] & data_mask != 0);
    let mstep = match tree_of(trees, STORE0) {
        Some(Tree::Op(o @ (Opc::IntAdd | Opc::IntSub), k))
            if stores.len() == 1 && loads > 0 && k[..] == [Tree::L(0), Tree::C(1)] =>
        {
            if *o == Opc::IntAdd {
                1
            } else {
                -1
            }
        }
        _ => 0,
    };
    let consts = trees
        .iter()
        .filter(|(d, _)| *d < STORE0)
        .filter_map(|(d, t)| match t {
            Tree::C(v) => Some((*d, *v)),
            _ => None,
        })
        .collect();
    Role {
        mn,
        mode,
        len: t.len,
        reads,
        writes,
        loads,
        stores: stores.len() as u8,
        rmw: !stores.is_empty() && loads > 0,
        stack,
        ctrl: t.ctrl,
        value,
        compares,
        stored: (stored.len() == 1 && stored[0] & data_mask != 0)
            .then(|| stored[0].trailing_zeros() as u8),
        mstep,
        wild,
        consts,
    }
}

/// A source bit an output bit may depend on: `(symbol, bit, gate)`, as [`BitRule`] has them.
type Dep = (u8, u8, u8);
type Bits = Vec<BTreeSet<Dep>>;

fn pure(sym: u8, n: usize) -> Bits {
    (0..n)
        .map(|i| BTreeSet::from([(sym, (i % 8) as u8, NO_GATE)]))
        .collect()
}

/// The bits of register `r` as an instruction finds it: a flag holds 0 or 1, so only its
/// bit 0 varies.
fn register(r: u8) -> Bits {
    let mut v = pure(r, 8);
    if (C..=N).contains(&r) {
        v[1..].iter_mut().for_each(BTreeSet::clear);
    }
    v
}

/// Every bit of `v` and `w` together.
fn all(v: &Bits, w: Option<&Bits>) -> BTreeSet<Dep> {
    let mut s = BTreeSet::new();
    for d in v.iter().chain(w.into_iter().flatten()) {
        s.extend(d.iter().copied());
    }
    s
}

/// The bit rules of a template: each output bit's source bits.
fn bit_rules(t: &Template) -> Vec<BitRule> {
    let ops = t.ops();
    let dummy = bus_only(ops);
    let mut regs: BTreeMap<u32, Bits> = BTreeMap::new();
    let mut uniq: BTreeMap<u32, Bits> = BTreeMap::new();
    let mut outs: BTreeMap<u8, Bits> = BTreeMap::new();
    let (mut nl, mut ns) = (0u8, 0u8);
    let get = |vn: Vn, regs: &BTreeMap<u32, Bits>, uniq: &BTreeMap<u32, Bits>| -> Bits {
        let n = 8 * vn.size() as usize;
        let mut v = match vn.space() {
            Space::Const => match vn.slot() {
                Slot::Fixed => vec![BTreeSet::new(); n],
                Slot::B1 => pure(O1, 8),
                Slot::Word => {
                    let mut w = pure(O1, 8);
                    w.extend(pure(O2, 8));
                    w
                }
                Slot::B1Inc | Slot::B2Inc => {
                    let s = if vn.slot() == Slot::B1Inc { O1 } else { O2 };
                    (0..8)
                        .map(|i| (0..=i).map(|j| (s, j as u8, NO_GATE)).collect())
                        .collect()
                }
            },
            Space::Unique => uniq.get(&vn.off()).cloned().unwrap_or_default(),
            _ => regs
                .get(&vn.off())
                .cloned()
                .unwrap_or_else(|| register(vn.off() as u8)),
        };
        v.resize(n, BTreeSet::new());
        v
    };
    // The symbol a varnode's low byte is, unchanged: an operand byte, a register as the
    // instruction found it, or a load's byte.
    let mut ids: BTreeMap<(bool, u32), u8> = BTreeMap::new();
    let ident =
        |vn: Vn, ids: &BTreeMap<(bool, u32), u8>, regs: &BTreeMap<u32, Bits>| match vn.space() {
            Space::Const => match vn.slot() {
                Slot::B1 | Slot::Word => Some(O1),
                _ => None,
            },
            Space::Unique => ids.get(&(false, vn.off())).copied(),
            _ if regs.contains_key(&vn.off()) => ids.get(&(true, vn.off())).copied(),
            _ => Some(vn.off() as u8),
        };
    let fixed = |vn: Vn| (vn.space() == Space::Const && vn.slot() == Slot::Fixed).then(|| vn.off());
    for (i, op) in ops.iter().enumerate() {
        if dummy[i] {
            continue;
        }
        if op.opc == Opc::Store {
            let v = get(op.ins[1], &regs, &uniq);
            for k in 0..op.ins[1].size() as usize {
                outs.insert(STORE0 + ns, v[8 * k..8 * k + 8].to_vec());
                ns += 1;
            }
            continue;
        }
        let n = 8 * op.out.size() as usize;
        let mut r: Bits = vec![BTreeSet::new(); n];
        match op.opc {
            Opc::Load => {
                for k in 0..op.out.size() as usize {
                    let l = pure(LOAD0 + nl, 8);
                    r[8 * k..8 * k + 8].clone_from_slice(&l);
                    nl += 1;
                }
            }
            Opc::Copy | Opc::IntZext => {
                let a = get(op.ins[0], &regs, &uniq);
                for (j, d) in a.into_iter().enumerate().take(n) {
                    r[j] = d;
                }
            }
            Opc::IntAnd | Opc::IntOr | Opc::IntXor => {
                let (a, b) = (get(op.ins[0], &regs, &uniq), get(op.ins[1], &regs, &uniq));
                let (ida, idb) = (ident(op.ins[0], &ids, &regs), ident(op.ins[1], &ids, &regs));
                let or = op.opc == Opc::IntOr;
                for (j, out) in r.iter_mut().enumerate() {
                    let side = |me: &Bits, other_id: Option<u8>, other_vn: Vn| -> BTreeSet<Dep> {
                        let mine = me.get(j).cloned().unwrap_or_default();
                        if op.opc == Opc::IntXor {
                            return mine;
                        }
                        if let Some(c) = fixed(other_vn) {
                            let set = c >> j & 1 != 0;
                            return if set != or { mine } else { BTreeSet::new() };
                        }
                        match other_id.filter(|_| j < 8) {
                            Some(g) => mine
                                .into_iter()
                                .map(|(s, b, gate)| {
                                    let new = if or { g | OR_GATE } else { g };
                                    (
                                        s,
                                        b,
                                        if gate == NO_GATE && b as usize == j {
                                            new
                                        } else {
                                            gate
                                        },
                                    )
                                })
                                .collect(),
                            None => mine,
                        }
                    };
                    let mut d = side(&a, idb, op.ins[1]);
                    d.extend(side(&b, ida, op.ins[0]));
                    *out = d;
                }
            }
            Opc::IntAdd | Opc::IntSub => {
                let (a, b) = (get(op.ins[0], &regs, &uniq), get(op.ins[1], &regs, &uniq));
                let mut acc = BTreeSet::new();
                for (j, out) in r.iter_mut().enumerate() {
                    for v in [&a, &b] {
                        if let Some(d) = v.get(j) {
                            acc.extend(d.iter().copied());
                        }
                    }
                    *out = acc.clone();
                }
            }
            Opc::IntLeft | Opc::IntRight => {
                let a = get(op.ins[0], &regs, &uniq);
                match fixed(op.ins[1]) {
                    Some(s) => {
                        let s = s as usize;
                        for (j, out) in r.iter_mut().enumerate() {
                            let from = if op.opc == Opc::IntLeft {
                                j.checked_sub(s)
                            } else {
                                Some(j + s)
                            };
                            if let Some(d) = from.and_then(|f| a.get(f)) {
                                *out = d.clone();
                            }
                        }
                    }
                    None => {
                        let b = get(op.ins[1], &regs, &uniq);
                        let s = all(&a, Some(&b));
                        r.iter_mut().for_each(|o| *o = s.clone());
                    }
                }
            }
            Opc::IntMult => {
                let (a, b) = (get(op.ins[0], &regs, &uniq), get(op.ins[1], &regs, &uniq));
                let s = all(&a, Some(&b));
                r.iter_mut().for_each(|o| *o = s.clone());
            }
            _ => {
                let (a, b) = (get(op.ins[0], &regs, &uniq), get(op.ins[1], &regs, &uniq));
                r[0] = all(&a, Some(&b));
            }
        }
        let id = match op.opc {
            Opc::Load => Some(LOAD0 + nl - op.out.size() as u8),
            Opc::Copy | Opc::IntZext => ident(op.ins[0], &ids, &regs),
            _ => None,
        };
        let key = (op.out.space() == Space::Reg, op.out.off());
        match id {
            Some(i) => ids.insert(key, i),
            None => ids.remove(&key),
        };
        if op.out.space() == Space::Reg {
            r.resize(8, BTreeSet::new());
            regs.insert(op.out.off(), r.clone());
            outs.insert(op.out.off() as u8, r);
        } else {
            uniq.insert(op.out.off(), r);
        }
    }
    if let CtrlKind::Br { flag, .. } = t.ctrl {
        let v = regs
            .get(&(flag as u32))
            .cloned()
            .unwrap_or_else(|| register(flag));
        outs.insert(PC_OUT, v);
    }
    let mut rules: BTreeMap<(u8, u8, u8), u64> = BTreeMap::new();
    for (&dst, bits) in &outs {
        for (i, deps) in bits.iter().enumerate().take(8) {
            for &(s, b, g) in deps {
                *rules.entry((dst, s, g)).or_default() |= 1u64 << (8 * i + b as usize);
            }
        }
    }
    rules
        .into_iter()
        .map(|((dst, src, gate), rows)| BitRule {
            dst,
            src,
            rows,
            gate,
        })
        .collect()
}

fn compile(op: u8) -> Sem {
    let t = Template::of(op);
    let addressed = flow(t, true);
    let plain = flow(t, false);
    let trees = trees(t);
    let role = role(op, t, &plain, &trees);
    let accs = |store: bool| -> Vec<u32> {
        (addressed.accesses.iter())
            .filter(|a| a.store == store)
            .map(|a| a.inputs)
            .collect()
    };
    Sem {
        kind: kind(t.ctrl),
        len: t.len,
        outs: addressed.outs.iter().map(|(&d, &m)| (d, m)).collect(),
        load_addr: accs(false),
        store_addr: accs(true),
        vals: plain.outs.iter().map(|(&d, &m)| (d, m)).collect(),
        deps: plain.order.iter().map(|d| (*d, plain.outs[d])).collect(),
        accesses: plain.accesses.clone(),
        bits: bit_rules(t),
        trees,
        role,
    }
}
