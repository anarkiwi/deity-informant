//! The opcodes the certified runs executed where their start states hold different code.
//!
//! The run facts record the transfers of every run together ([`crate::Opts::ran_edges`]), so a
//! start two states hold different instructions at has the successors of both. Each state's own
//! bytes tell them apart: from the entries, a run in a state follows those recorded transfers
//! that the instruction the state holds can make. An instruction that can make none of its
//! start's, or leads only to such, is not one the state's runs executed; nor is one that
//! loads or stores where they record no such access ([`crate::Opts::ran_accesses`]).

use crate::addressing::is_stack_op;
use crate::analysis::{absint, Entry, TOP_ENV};
use di_pcode::{ind_hi, CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::{BTreeMap, BTreeSet};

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
    /// The bytes the states hold different values of that the runs only execute, each with the
    /// one value every state whose runs execute it holds.
    code: Vec<(u16, u8)>,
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
    /// The bytes that may change after a start state: the runs' stores', the stack's and the
    /// devices'.
    pub(crate) stored: FixedBitSet,
    pub(crate) at: &'a Accesses,
    /// Per state what its own runs do; none: what the runs together do.
    pub(crate) own: &'a [Own],
}

/// What the runs from one start state may do.
#[derive(Clone, Default)]
pub(crate) struct Own {
    /// The bytes that may change ([`Runs::stored`]).
    pub(crate) stored: FixedBitSet,
    pub(crate) at: Accesses,
    /// The instructions that access memory in them.
    pub(crate) sites: FxHashSet<u16>,
}

impl Runs<'_> {
    /// The transfers among `to` the instruction at `pc` makes in state `i`, or `loose` holds;
    /// none where it makes none of them. A start without transfers ends its run, and a
    /// return may leave the entry, a transfer not recorded. With `called`
    /// an `RTS` returns only past a `JSR` the state holds.
    fn made(
        &self,
        i: usize,
        pc: u16,
        to: &[u16],
        loose: &FxHashSet<(u16, u16)>,
        called: bool,
    ) -> Option<Vec<u16>> {
        let (kept, byte) = (|a| self.kept(i, a), |a| self.byte(i, a));
        let word = |a: u16, b: u16| u16::from_le_bytes([byte(a), byte(b)]);
        let (a1, a2) = (pc.wrapping_add(1), pc.wrapping_add(2));
        let t = Template::of(byte(pc));
        let next = pc.wrapping_add(t.len as u16);
        let free = to.iter().any(|q| loose.contains(&(pc, *q)));
        if kept(pc) && !free && !accessed(self.at(i), pc, byte(pc), self.operands(i, pc)) {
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
            CtrlKind::Rts if called => {
                let jsr = |q: &u16| {
                    let call = q.wrapping_sub(3);
                    !kept(call) || byte(call) == 0x20
                };
                Some(to.iter().copied().filter(jsr).collect())
            }
            _ => None,
        };
        let live: Vec<u16> = (to.iter().copied())
            .filter(|q| own.as_ref().is_none_or(|o| o.contains(q)) || loose.contains(&(pc, *q)))
            .collect();
        let leaves = to.is_empty() || matches!(t.ctrl, CtrlKind::Rts | CtrlKind::Rti);
        (leaves || !live.is_empty()).then_some(live)
    }

    /// Per start the runs of state `i` may have executed, the transfers they made from it: its
    /// returns those of the calls it holds where that reaches all its accesses.
    fn walk(
        &self,
        i: usize,
        to: &FxHashMap<u16, Vec<u16>>,
        loose: &FxHashSet<(u16, u16)>,
    ) -> FxHashMap<u16, Vec<u16>> {
        let own = self.own.get(i);
        let calls = own.map(|s| (self.reached(i, to, loose, true), &s.sites));
        match calls {
            Some((out, sites)) if sites.iter().all(|pc| out.contains_key(pc)) => out,
            _ => self.reached(i, to, loose, false),
        }
    }

    /// [`Self::walk`] with each `RTS` as [`Self::made`] takes `called`.
    fn reached(
        &self,
        i: usize,
        to: &FxHashMap<u16, Vec<u16>>,
        loose: &FxHashSet<(u16, u16)>,
        called: bool,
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
            let Some(ts) = self.made(i, pc, ts, loose, called) else {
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
            self.kept(i, a).then(|| self.byte(i, a))
        })
    }

    /// Whether byte `a` holds what state `i` does whenever its runs read it.
    fn kept(&self, i: usize, a: u16) -> bool {
        let stored = self.own.get(i).map_or(&self.stored, |s| &s.stored);
        !stored.contains(a as usize)
    }

    /// The accesses the runs of state `i` make.
    fn at(&self, i: usize) -> &Accesses {
        self.own.get(i).map_or(self.at, |s| &s.at)
    }

    /// The bytes of `free` the runs only execute, none an access takes or a store may change,
    /// with the value every state that `ran` an instruction (`(state, pc, opcode)`) over one
    /// holds there; none of the instructions at `unknown`, whose opcodes no state gives.
    fn held(
        &self,
        ran: impl Iterator<Item = (usize, u16, u8)>,
        unknown: impl Iterator<Item = u16>,
    ) -> Vec<(u16, u8)> {
        let bytes = |pc: u16, len: u8| (0..len as u16).map(move |d| pc.wrapping_add(d));
        let mut out: BTreeMap<u16, Option<u8>> = BTreeMap::new();
        for (i, pc, op) in ran {
            for a in bytes(pc, Template::of(op).len) {
                let v = self.kept(i, a).then(|| self.byte(i, a));
                let e = out.entry(a).or_insert(v);
                *e = e.filter(|_| *e == v);
            }
        }
        let data = self.at.values().flatten().copied();
        for a in data.chain(unknown.flat_map(|pc| bytes(pc, 3))) {
            out.remove(&a);
        }
        (out.into_iter())
            .filter(|(a, _)| self.free.contains_key(a) && !self.stored.contains(*a as usize))
            .filter_map(|(a, v)| Some((a, v?)))
            .collect()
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
            runs.free.get(pc).is_some_and(|v| {
                v.windows(2).any(|w| w[0] != w[1]) && (0..v.len()).any(|i| runs.kept(i, *pc))
            })
        };
        if !to.keys().any(differs) {
            return Steps::default();
        }
        let states = runs.free.values().map(Vec::len).max().unwrap_or(1);
        let mut loose: FxHashSet<(u16, u16)> = FxHashSet::default();
        loop {
            let mut out: FxHashMap<u16, FxHashMap<u8, BTreeSet<u16>>> = FxHashMap::default();
            let mut by: FxHashMap<(u16, u8), u64> = FxHashMap::default();
            let mut open: FxHashSet<u16> = FxHashSet::default();
            for i in 0..states {
                for (pc, ts) in runs.walk(i, &to, &loose) {
                    if !runs.kept(i, pc) {
                        open.insert(pc);
                    }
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
            out.retain(|pc, _| !open.contains(pc));
            by.retain(|k, _| !open.contains(&k.0));
            for ts in out.values_mut().flat_map(FxHashMap::values_mut) {
                ts.retain(|&q| executed.contains(q as usize));
            }
            let ran = |i: usize, k: &(u16, u8)| {
                runs.byte(i, k.0) == k.1 && by.get(k).is_some_and(|b| b >> (i % 64) & 1 != 0)
            };
            let mut own = OwnAccesses::default();
            for i in 0..states {
                for &(pc, op) in by.keys().filter(|&k| ran(i, k)) {
                    for (store, xs) in accesses(runs.at(i), pc, op, runs.operands(i, pc)) {
                        own.entry((pc, op, store)).or_default().extend(xs);
                    }
                }
            }
            let mut vectors = Vectors::default();
            for &(pc, op) in by.keys() {
                if !matches!(Template::of(op).ctrl, CtrlKind::JmpInd) {
                    continue;
                }
                let held = (0..states).filter(|&i| ran(i, &(pc, op)));
                let words = held.map(|i| match runs.operands(i, pc) {
                    [Some(lo), Some(hi)] => Some(u16::from_le_bytes([lo, hi])),
                    _ => None,
                });
                if let Some(ws) = words.collect() {
                    vectors.insert(pc, ws);
                }
            }
            let ks: Vec<(u16, u8)> = by.keys().copied().collect();
            let of = |i: usize| {
                ks.iter()
                    .filter(move |k| ran(i, k))
                    .map(move |k| (i, k.0, k.1))
            };
            let known: FxHashSet<u16> = ks.iter().map(|k| k.0).collect();
            let unknown = (executed.ones().map(|a| a as u16)).filter(|pc| !known.contains(pc));
            let code = runs.held((0..states).flat_map(of), unknown);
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
                code,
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

    /// The bytes the runs only execute, where the states differ in them ([`Steps::code`]).
    pub(crate) fn held(&self) -> &[(u16, u8)] {
        &self.code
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
        steps_of(code, free, edges, at, &[])
    }

    /// [`steps`] with what each state's own runs access.
    fn steps_of(
        code: &[u8],
        free: &[(u16, u8)],
        edges: &[(u16, u16)],
        at: &[(u16, bool, u16)],
        each: &[&[(u16, bool, u16)]],
    ) -> Steps {
        let mut img = [0u8; 0x10000];
        img[0x1000..0x1000 + code.len()].copy_from_slice(code);
        let taken = |at: &[(u16, bool, u16)]| {
            let mut stored = FixedBitSet::with_capacity(0x10000);
            stored.extend(at.iter().filter(|e| e.1).map(|e| e.2 as usize));
            let mut acc = Accesses::default();
            for &(pc, store, x) in at {
                acc.entry((pc, store)).or_default().push(x);
            }
            (stored, acc)
        };
        let (stored, acc) = taken(at);
        let own: Vec<_> = (each.iter())
            .map(|own| {
                let (stored, at) = taken(own);
                let sites = own.iter().map(|e| e.0).collect();
                Own { stored, at, sites }
            })
            .collect();
        let free = (free.iter())
            .map(|&(a, v)| (a, vec![img[a as usize], v]))
            .collect();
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
            own: &own,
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

    /// State 0 stores over `$1002`, which only state 1 executes: its opcode there is what
    /// state 1 holds, and so are its accesses.
    #[test]
    fn a_store_changes_only_its_own_states_code() {
        let edges = [(0x1000, 0x1003), (0x1000, 0x1002), (0x1002, 0x1004)];
        let each: [&[_]; 2] = [&[(0x1000, true, 0x1002)], &[(0x1002, true, 0x30)]];
        let s = steps_of(
            &[0x8d, 0x02, 0x10, 0x60, 0x60],
            &[(0x1000, 0xa2), (0x1002, 0x86), (0x1003, 0x30)],
            &edges,
            &each.concat(),
            &each,
        );
        assert_eq!(s.opcodes(0x1002), Some(vec![0x86]));
        assert_eq!(
            s.own().get(&(0x1002, 0x86, true)),
            Some(&BTreeSet::from([0x30]))
        );
        assert_eq!((s.runs(0x1002, 0x86), s.runs(0x1003, 0x60)), (2, 1));
    }

    /// State 0 returns from `$1001` to the entry's caller, state 1 to `$1004` past the `JSR` it
    /// holds there: a return not recorded leaves the entry.
    #[test]
    fn a_return_may_leave_the_entry() {
        let edges = [(0x1000, 0x1001), (0x1001, 0x1006), (0x1006, 0x1004)];
        let s = steps_of(
            &[0xea, 0x60, 0x06, 0x10, 0x60, 0x00, 0x60],
            &[(0x1001, 0x20)],
            &edges,
            &[],
            &[&[], &[]],
        );
        assert_eq!(s.opcodes(0x1001), Some(vec![0x20, 0x60]));
        assert_eq!(s.runs(0x1001, 0x60), 1);
    }

    /// A byte the runs only execute is what the state that runs it holds; one an access takes,
    /// one a store may change and one two states run holding unlike values is none.
    #[test]
    fn a_byte_only_run_is_its_states() {
        let edges = [(0x1000, 0x1003), (0x1000, 0x1002), (0x1003, 0x1005)];
        let free = [
            (0x1000, 0xa2),
            (0x1001, 0x05),
            (0x1002, 0x60),
            (0x1003, 0x11),
            (0x1004, 0x12),
        ];
        let code = [0xad, 0x00, 0x20, 0xa9, 0x07, 0x60];
        let s = steps(&code, &free, &edges, &[(0x1000, false, 0x2000)]);
        assert_eq!(s.held(), [(0x1003, 0xa9), (0x1004, 0x07)]);
        let s = steps(
            &code,
            &free,
            &edges,
            &[(0x1000, false, 0x2000), (0x1005, true, 0x1004)],
        );
        assert_eq!(s.held(), [(0x1003, 0xa9)]);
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
