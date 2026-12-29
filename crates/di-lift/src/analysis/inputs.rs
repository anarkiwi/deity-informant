//! Discovery inputs, including bytes held constant across entry states.

use super::decode::operand_bytes;
use super::graph::Graph;
use super::{Entry, Facts};
use crate::addressing::{fixed_address, through_pointer};
use crate::bank::BankMap;
use crate::steps::Runs;
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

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
        if through_pointer(op) {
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

/// The bytes the stores of `g` from a constant base that is not their address, with no address
/// set, may write: their address intervals.
pub(super) fn indexed_writes(g: &Graph) -> FixedBitSet {
    let mut out = FixedBitSet::with_capacity(0x10000);
    for (&pc, vs) in &g.vars {
        if g.addr_sets.contains_key(&(pc, true))
            || (1..3).any(|i| g.cells.contains(pc.wrapping_add(i) as usize))
        {
            continue;
        }
        for v in vs {
            let len = Template::of(v.op).len;
            let b = operand_bytes(&g.img, &g.cells, pc, len);
            if len != 3 || fixed_address(v.op, b).is_some() {
                continue;
            }
            for x in v.acc.iter().filter(|x| x.store && !x.dummy) {
                out.insert_range(x.addr.lo as usize..(x.addr.hi as usize + 1).min(0x10000));
            }
        }
    }
    out
}

/// The addresses the stores of `ran` ([`crate::Opts::ran_accesses`]) take.
pub(super) fn stores(ran: &[(u16, bool, Vec<u16>)]) -> impl Iterator<Item = u16> + '_ {
    (ran.iter().filter(|e| e.1)).flat_map(|e| e.2.iter().copied())
}

/// The addresses of each access site of `ran` ([`crate::Opts::ran_accesses`]).
pub(super) fn accesses(ran: &[(u16, bool, Vec<u16>)]) -> crate::steps::Accesses {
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
    /// Certified values at instruction fetch, independent of stores between fetches.
    pub(super) fetches: &'a [(u16, Vec<u8>)],
    /// The field of each byte of a decided field ([`crate::Opts::fields`]).
    pub fields: FxHashMap<u16, u32>,
    /// Each entry runs once ([`crate::analysis::discover`]).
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
            fetches: &opts.ran_fetches,
            fields: opts.fields.iter().copied().collect(),
            once: opts.once,
            entry_sp: opts.entry_sp,
            values,
        }
    }

    /// The certified runs' start states and transfers (`Steps`).
    pub(super) fn runs(&self) -> Runs<'_> {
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
