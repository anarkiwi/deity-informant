//! The opcodes the certified runs executed where their start states hold different code.
//!
//! The run facts record the transfers of every run together ([`crate::Opts::ran_edges`]), so a
//! start two states hold different instructions at has the successors of both. Each state's own
//! bytes tell them apart: from the entries, a run in a state follows those recorded transfers
//! that the instruction the state holds can make. An instruction that can make none of its
//! start's, or leads only to such, is not one the state's runs executed; nor is one that
//! loads or stores where they record no such access ([`crate::Opts::ran_accesses`]).

use crate::analysis::{absint, is_stack_op, Entry, TOP_ENV};
use di_pcode::{ind_hi, CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// What the runs executed at each start whose opcode byte the start states hold different
/// values of or lead to: absent, any byte the start may hold and the start's transfers.
#[derive(Clone, Default, PartialEq)]
pub(crate) struct Steps {
    ops: FxHashMap<u16, FxHashMap<u8, BTreeSet<u16>>>,
    /// Per start and opcode the start states (bit `i % 64` for state `i`) whose runs executed
    /// it.
    runs: FxHashMap<(u16, u8), u64>,
    /// Per start the runs' transfers from it.
    to: FxHashMap<u16, Vec<u16>>,
    /// The `BRK` vector, where every state holds one.
    brk: Option<u16>,
    at: Accesses,
    /// Per start and opcode whose states' bytes give it, and kind, the addresses of `at` its
    /// accesses in those states may be.
    own: OwnAccesses,
    /// Per `JMP (ind)` whose operand no store may change, the words the states that ran it hold
    /// there.
    vectors: Vectors,
}

/// Per `JMP (ind)` start the pointers' addresses.
pub(crate) type Vectors = FxHashMap<u16, BTreeSet<u16>>;

/// Per instruction start and kind (store or load) the addresses the runs access, of every
/// access but the stack's; empty: not recorded.
pub(crate) type Accesses = FxHashMap<(u16, bool), Vec<u16>>;

/// [`Accesses`] apart per opcode.
pub(crate) type OwnAccesses = FxHashMap<(u16, u8, bool), BTreeSet<u16>>;

/// The accesses of opcode `op` at `pc`, its operand bytes `b` where known: each kind and the
/// addresses of `at` it may be.
fn accesses(
    at: &Accesses,
    pc: u16,
    op: u8,
    b: [Option<u8>; 2],
) -> impl Iterator<Item = (bool, Vec<u16>)> + '_ {
    let t = Template::of(op);
    let mut acc = Vec::new();
    if !is_stack_op(op) && matches!(t.ctrl, CtrlKind::Next) {
        absint(t.ops(), b, &mut TOP_ENV.clone(), &mut acc);
    }
    acc.into_iter().filter(|a| !a.dummy).map(move |a| {
        let xs = at.get(&(pc, a.store)).into_iter().flatten().copied();
        let xs = xs.filter(|&x| a.addr.meets(x as u32, x as u32 + 1));
        (a.store, xs.collect())
    })
}

/// Whether every access of opcode `op` at `pc`, its operand bytes `b` where known, is one of
/// `at`.
fn accessed(at: &Accesses, pc: u16, op: u8, b: [Option<u8>; 2]) -> bool {
    at.is_empty() || accesses(at, pc, op, b).all(|(_, xs)| !xs.is_empty())
}

/// The certified runs' start states and what they record.
pub(crate) struct Runs<'a> {
    pub(crate) img: &'a [u8; 0x10000],
    pub(crate) entries: &'a [Entry],
    /// The bytes the states may differ in, each with its value per state.
    pub(crate) free: &'a FxHashMap<u16, Vec<u8>>,
    /// Every transfer of every run.
    pub(crate) edges: &'a [(u16, u16)],
    /// The bytes that may change after the start state: the runs' stores', the stack's and the
    /// devices'.
    pub(crate) stored: FixedBitSet,
    pub(crate) at: &'a Accesses,
}

impl Runs<'_> {
    /// The transfers among `to` the instruction at `pc` makes in state `i`, or `loose` holds; none where it makes none of them. A start without transfers
    /// ends its run.
    fn made(
        &self,
        i: usize,
        pc: u16,
        to: &[u16],
        loose: &FxHashSet<(u16, u16)>,
    ) -> Option<Vec<u16>> {
        let (kept, byte) = (
            |a: u16| !self.stored.contains(a as usize),
            |a| self.byte(i, a),
        );
        let word = |a: u16, b: u16| u16::from_le_bytes([byte(a), byte(b)]);
        let (a1, a2) = (pc.wrapping_add(1), pc.wrapping_add(2));
        let t = Template::of(byte(pc));
        let next = pc.wrapping_add(t.len as u16);
        let free = to.iter().any(|q| loose.contains(&(pc, *q)));
        if kept(pc) && !free && !accessed(self.at, pc, byte(pc), self.operands(i, pc)) {
            return None;
        }
        let own: Option<Vec<u16>> = match t.ctrl {
            _ if !kept(pc) => None,
            CtrlKind::Next => Some(vec![next]),
            CtrlKind::Jam => Some(Vec::new()),
            CtrlKind::Br { .. } if kept(a1) => {
                Some(vec![next, next.wrapping_add(byte(a1) as i8 as u16)])
            }
            CtrlKind::Jmp | CtrlKind::Jsr if kept(a1) && kept(a2) => Some(vec![word(a1, a2)]),
            CtrlKind::JmpInd if kept(a1) && kept(a2) => {
                let (lo, hi) = (word(a1, a2), ind_hi(word(a1, a2)));
                (kept(lo) && kept(hi)).then(|| vec![word(lo, hi)])
            }
            CtrlKind::Brk if kept(0xfffe) && kept(0xffff) => Some(vec![word(0xfffe, 0xffff)]),
            _ => None,
        };
        let live: Vec<u16> = (to.iter().copied())
            .filter(|q| own.as_ref().is_none_or(|o| o.contains(q)) || loose.contains(&(pc, *q)))
            .collect();
        (to.is_empty() || !live.is_empty()).then_some(live)
    }

    /// Per start the runs of state `i` may have executed, the transfers they made from it.
    fn walk(
        &self,
        i: usize,
        to: &FxHashMap<u16, Vec<u16>>,
        loose: &FxHashSet<(u16, u16)>,
    ) -> FxHashMap<u16, Vec<u16>> {
        let mut out: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        let mut preds: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        let mut dead: Vec<u16> = Vec::new();
        let mut seen: FxHashSet<u16> = FxHashSet::default();
        let mut work: Vec<u16> = self.entries.iter().map(|e| e.pc).collect();
        while let Some(pc) = work.pop() {
            if !seen.insert(pc) {
                continue;
            }
            let ts = to.get(&pc).map_or(&[][..], Vec::as_slice);
            let Some(ts) = self.made(i, pc, ts, loose) else {
                dead.push(pc);
                continue;
            };
            for &q in &ts {
                preds.entry(q).or_default().push(pc);
                work.push(q);
            }
            out.insert(pc, ts);
        }
        while let Some(q) = dead.pop() {
            for p in preds.remove(&q).into_iter().flatten() {
                if let Some(ts) = out.get_mut(&p) {
                    ts.retain(|&t| t != q);
                    if ts.is_empty() {
                        out.remove(&p);
                        dead.push(p);
                    }
                }
            }
        }
        out
    }

    /// The operand bytes at `pc` in state `i` that no store may change.
    fn operands(&self, i: usize, pc: u16) -> [Option<u8>; 2] {
        [1, 2].map(|d| {
            let a = pc.wrapping_add(d);
            (!self.stored.contains(a as usize)).then(|| self.byte(i, a))
        })
    }

    /// Byte `a` of state `i`.
    fn byte(&self, i: usize, a: u16) -> u8 {
        let held = self.free.get(&a).and_then(|v| v.get(i));
        held.copied().unwrap_or(self.img[a as usize])
    }
}

impl Steps {
    /// The steps of `runs` to the starts `executed`. A transfer no state's bytes make (one
    /// through a pointer a run was given) is taken to be any state's.
    pub(crate) fn new(runs: &Runs, executed: &FixedBitSet) -> Self {
        let mut to: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        for &(p, q) in runs.edges {
            to.entry(p).or_default().push(q);
        }
        let differs = |pc: &u16| {
            let held = runs
                .free
                .get(pc)
                .filter(|_| !runs.stored.contains(*pc as usize));
            held.is_some_and(|v| v.windows(2).any(|w| w[0] != w[1]))
        };
        if !to.keys().any(differs) {
            return Steps::default();
        }
        let states = runs.free.values().map(Vec::len).max().unwrap_or(1);
        let mut loose: FxHashSet<(u16, u16)> = FxHashSet::default();
        loop {
            let mut out: FxHashMap<u16, FxHashMap<u8, BTreeSet<u16>>> = FxHashMap::default();
            let mut by: FxHashMap<(u16, u8), u64> = FxHashMap::default();
            for i in 0..states {
                for (pc, ts) in runs.walk(i, &to, &loose) {
                    *by.entry((pc, runs.byte(i, pc))).or_default() |= 1 << (i % 64);
                    let e = out.entry(pc).or_default().entry(runs.byte(i, pc));
                    e.or_default().extend(ts);
                }
            }
            let made = |p: u16, q: u16| {
                out.get(&p)
                    .is_some_and(|ops| ops.values().any(|ts| ts.contains(&q)))
            };
            let n = loose.len();
            loose.extend(runs.edges.iter().filter(|&&(p, q)| !made(p, q)));
            if loose.len() > n {
                continue;
            }
            out.retain(|&pc, _| !runs.stored.contains(pc as usize));
            by.retain(|k, _| !runs.stored.contains(k.0 as usize));
            for ts in out.values_mut().flat_map(FxHashMap::values_mut) {
                ts.retain(|&q| executed.contains(q as usize));
            }
            let mut own = OwnAccesses::default();
            for i in 0..states {
                for &(pc, op) in by.keys().filter(|k| runs.byte(i, k.0) == k.1) {
                    for (store, xs) in accesses(runs.at, pc, op, runs.operands(i, pc)) {
                        own.entry((pc, op, store)).or_default().extend(xs);
                    }
                }
            }
            let mut vectors = Vectors::default();
            for &(pc, op) in by.keys() {
                if !matches!(Template::of(op).ctrl, CtrlKind::JmpInd) {
                    continue;
                }
                let held = (0..states).filter(|&i| runs.byte(i, pc) == op);
                let words = held.map(|i| match runs.operands(i, pc) {
                    [Some(lo), Some(hi)] => Some(u16::from_le_bytes([lo, hi])),
                    _ => None,
                });
                if let Some(ws) = words.collect() {
                    vectors.insert(pc, ws);
                }
            }
            let vector = |i: usize| [0xfffe, 0xffff].map(|a| runs.byte(i, a));
            let one = (0..states).all(|i| vector(i) == vector(0))
                && [0xfffe, 0xffff].iter().all(|&a| !runs.stored.contains(a));
            return Steps {
                ops: out,
                runs: by,
                to,
                brk: one.then(|| u16::from_le_bytes(vector(0))),
                at: runs.at.clone(),
                own,
                vectors,
            };
        }
    }

    /// The words each `JMP (ind)` the states hold apart jumps through.
    pub(crate) fn vectors(&self) -> &Vectors {
        &self.vectors
    }

    /// The opcodes the runs executed at `pc`, ascending, where the states' bytes give them.
    pub(crate) fn opcodes(&self, pc: u16) -> Option<Vec<u8>> {
        let mut v: Vec<u8> = self.ops.get(&pc)?.keys().copied().collect();
        v.sort_unstable();
        Some(v)
    }

    /// The addresses each opcode's accesses take of the recorded ones.
    pub(crate) fn own(&self) -> &OwnAccesses {
        &self.own
    }

    /// The bytes of the instructions the runs executed, where the states' bytes give them.
    pub(crate) fn code(&self) -> impl Iterator<Item = u16> + '_ {
        (self.runs.keys())
            .flat_map(|&(pc, op)| (0..Template::of(op).len as u16).map(move |i| pc.wrapping_add(i)))
    }

    /// The start states (bit `i % 64` for state `i`) whose runs may have executed opcode `op`
    /// at `pc`.
    pub(crate) fn runs(&self, pc: u16, op: u8) -> u64 {
        self.runs.get(&(pc, op)).copied().unwrap_or(u64::MAX)
    }

    /// Whether the runs may have executed opcode `op` at `pc`: it makes one of the transfers
    /// they made from there, and its accesses are some of theirs.
    pub(crate) fn may(&self, pc: u16, op: u8) -> bool {
        let Some(to) = self.to.get(&pc) else {
            return true;
        };
        let t = Template::of(op);
        accessed(&self.at, pc, op, [None; 2])
            && match t.ctrl {
                CtrlKind::Next => to.contains(&pc.wrapping_add(t.len as u16)),
                CtrlKind::Jam => false,
                CtrlKind::Brk => self.brk.is_none_or(|v| to.contains(&v)),
                _ => true,
            }
    }

    /// The transfers the runs made from opcode `op` at `pc`, where the states' bytes give them.
    pub(crate) fn taken(&self, pc: u16, op: u8) -> Option<&BTreeSet<u16>> {
        self.ops.get(&pc)?.get(&op).filter(|ts| !ts.is_empty())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The steps of two states that differ in the bytes `free` from `$1000` on, the code of
    /// state 0 `code`.
    fn steps(
        code: &[u8],
        free: &[(u16, u8)],
        edges: &[(u16, u16)],
        at: &[(u16, bool, u16)],
    ) -> Steps {
        let mut img = [0u8; 0x10000];
        img[0x1000..0x1000 + code.len()].copy_from_slice(code);
        let mut stored = FixedBitSet::with_capacity(0x10000);
        stored.extend(at.iter().filter(|e| e.1).map(|e| e.2 as usize));
        let free = (free.iter())
            .map(|&(a, v)| (a, vec![img[a as usize], v]))
            .collect();
        let mut acc = Accesses::default();
        for &(pc, store, x) in at {
            acc.entry((pc, store)).or_default().push(x);
        }
        let mut ran = FixedBitSet::with_capacity(0x10000);
        ran.extend(edges.iter().flat_map(|e| [e.0 as usize, e.1 as usize]));
        let entry = Entry {
            pc: 0x1000,
            ..Entry::default()
        };
        let runs = Runs {
            img: &img,
            entries: &[entry],
            free: &free,
            edges,
            stored,
            at: &acc,
        };
        Steps::new(&runs, &ran)
    }

    #[test]
    fn states_of_one_code_have_no_steps() {
        let s = steps(&[0xea, 0x60], &[(0x2000, 1)], &[(0x1000, 0x1001)], &[]);
        assert!(s.opcodes(0x1000).is_none() && s.may(0x1000, 0xea));
        assert_eq!(s.runs(0x1000, 0xea), u64::MAX);
    }

    /// State 0 runs `NOP; NOP; RTS`, state 1 `LDX #$EA; RTS`: `$1001` is the operand of
    /// state 1's first instruction, not a start of its runs.
    #[test]
    fn a_start_is_the_states_that_reach_it() {
        let edges = [(0x1000, 0x1001), (0x1001, 0x1002), (0x1000, 0x1002)];
        let s = steps(&[0xea, 0xea, 0x60], &[(0x1000, 0xa2)], &edges, &[]);
        assert_eq!(s.opcodes(0x1000), Some(vec![0xa2, 0xea]));
        assert_eq!((s.runs(0x1000, 0xea), s.runs(0x1000, 0xa2)), (1, 2));
        assert_eq!((s.runs(0x1001, 0xea), s.runs(0x1002, 0x60)), (1, 3));
        assert_eq!(s.taken(0x1000, 0xa2), Some(&BTreeSet::from([0x1002])));
        assert_eq!(s.taken(0x1000, 0xea), Some(&BTreeSet::from([0x1001])));
    }

    /// State 0 runs `STA $20`, state 1 `STX $30`: each opcode stores where its state's operand
    /// says, and no other storing opcode ran there.
    #[test]
    fn an_opcode_makes_the_accesses_of_its_states() {
        let s = steps(
            &[0x85, 0x20, 0x60],
            &[(0x1000, 0x86), (0x1001, 0x30)],
            &[(0x1000, 0x1002)],
            &[(0x1000, true, 0x20), (0x1000, true, 0x30)],
        );
        let own = |op: u8| s.own().get(&(0x1000, op, true)).cloned();
        assert_eq!(own(0x85), Some(BTreeSet::from([0x20])));
        assert_eq!(own(0x86), Some(BTreeSet::from([0x30])));
        assert!(s.may(0x1000, 0x95) && !s.may(0x1000, 0xa5) && !s.may(0x1000, 0x8d));
    }

    /// A transfer the states' bytes do not make is any state's.
    #[test]
    fn an_unexplained_transfer_is_kept() {
        let edges = [(0x1000, 0x1001), (0x1001, 0x1002), (0x1001, 0x1008)];
        let s = steps(&[0xea, 0xea, 0x60], &[(0x1000, 0xca)], &edges, &[]);
        assert_eq!(
            s.taken(0x1001, 0xea),
            Some(&BTreeSet::from([0x1002, 0x1008]))
        );
        assert_eq!(s.runs(0x1008, 0x00), 3);
    }
}
