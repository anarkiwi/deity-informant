//! The discovered graph, its access queries and guard requirements.

use super::decode::operand_bytes;
use super::intervals::{absint, Access, Iv, TOP_ENV};
use di_pcode::{Opc, Space, Template, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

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
#[derive(Clone, Debug)]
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
    /// Page 1 and the pages of the volatile ranges ([`crate::analysis::zones`]), which pointer stores are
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

/// The bytes `(addr, lo, hi)` a load of `g` may read, outside page 1 and the volatile ranges,
/// whose `bound` is narrower than a byte.
pub(super) fn kept(g: &Graph, bound: &[Option<Iv>], volatile: &[(u32, u32)]) -> Vec<(u16, u8, u8)> {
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
pub(super) fn guarded(g: &mut Graph) {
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
