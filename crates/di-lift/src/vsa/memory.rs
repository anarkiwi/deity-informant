//! Program memory, device reads, tracked pointers and index classes.

use super::domain::{Addrs, Bits, St, Tab, NOGRP, NOREG};
use super::expressions::hull;
use super::solver::Solves;
use super::transfer::table;
use crate::addressing::{index_reg, zpy};
use crate::analysis::{operand_bytes, Iv};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// State the threads analysing one program share: a lock that clones its contents.
#[derive(Default, Debug)]
pub(crate) struct Shared<T>(std::sync::Mutex<T>);

impl<T: Clone> Clone for Shared<T> {
    fn clone(&self) -> Self {
        Shared(std::sync::Mutex::new(self.lock().clone()))
    }
}

impl<T> Shared<T> {
    pub(crate) fn lock(&self) -> std::sync::MutexGuard<'_, T> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }
    pub(crate) fn get_mut(&mut self) -> &mut T {
        self.0.get_mut().unwrap_or_else(|e| e.into_inner())
    }
}

/// The image and code cells.
#[derive(Clone)]
pub(crate) struct Code<'a> {
    pub(crate) img: &'a [u8; 0x10000],
    pub(crate) cells: &'a FixedBitSet,
    /// `PLP` and `RTI` pull the decimal flag clear (guarded where emitted): nothing sets it.
    pub(crate) pull_clear: bool,
    /// The bytes whose contents states track ([`crate::dispatch::vectors`]), ascending.
    pub(crate) vecs: Vec<u16>,
    /// The bytes the facts saw written.
    pub(crate) observed: FixedBitSet,
    /// The bytes the certified runs' stores reach.
    pub(crate) ran_stored: FixedBitSet,
    /// The bytes whose entry value is not known: the variables the host's init leaves.
    pub(crate) free: FixedBitSet,
    /// Variables of `free` and every value each may hold at entry: the host's init's lift
    /// bounds them.
    pub(crate) known: &'a FxHashMap<u16, Vec<u8>>,
    /// Loaded bytes taken as constant (no store with an address set writes them).
    pub(crate) constant: FixedBitSet,
    /// Per indexed load, the bytes it reads in `reach`'s pass (a constant table's inside
    /// its extent; empty otherwise).
    pub(crate) clip: FxHashMap<u16, Vec<u16>>,
    /// Per byte, the hull of the values it may hold (`reach`; empty otherwise).
    pub(crate) bound: Vec<Option<Iv>>,
    /// Per zero-page byte, the hull of the values stores write (`reach`; empty otherwise).
    pub(crate) stored: Vec<Option<Iv>>,
    /// Per return site, the address intervals its callee may store into (`mods`, the reach
    /// pass's).
    pub(crate) mods: FxHashMap<u16, Vec<(u32, u32)>>,
    /// The address sets the stores they key write ([`Aimed`]).
    pub(crate) aimed: Aimed,
    /// Per store `(pc, opcode)` completing a `(zp),Y` pointer pair, the pair's low byte and
    /// the words it then holds ([`crate::dispatch::pointer_seeds`]).
    pub(crate) seeds: Seeds,
    /// The runs `[lo, hi)` of the loaded program outside page 1 and the volatile ranges:
    /// memory only stores change ([`St::src`]).
    pub(crate) ram: Vec<(u32, u32)>,
    /// The bytes of the volatile ranges: a device answers them, so none is constant.
    pub(crate) dev: FixedBitSet,
    /// What the volatile addresses answer ([`crate::dev`]).
    pub(crate) devices: &'a crate::dev::Devices,
    /// Carry classes: per instruction and register `pc << 2 | r` writing it, the least of its
    /// class (absent: itself). The instructions of one class write one carried value.
    pub(crate) classes: FxHashMap<u32, u32>,
    /// The classes joins found to meet, to unite ([`Code::settle`]).
    pub(crate) meets: Shared<Vec<(u32, u32)>>,
    /// The operands of the one run no input decides ([`crate::once`]).
    pub(crate) ran: &'a crate::once::Ran,
    /// What every entry starts with of the tracked bytes: the driver head (`head`).
    pub(crate) seed: Option<St>,
    /// Iterate the driver head: each entry is called again with what the returns to the host
    /// leave joined into its start (`Work::drive`).
    pub(crate) drive: bool,
    /// What the certified runs executed, per start state.
    pub(super) steps: Option<&'a crate::steps::Steps>,
    /// The fixpoints solved before ([`Solves`]).
    pub(super) solves: Option<&'a Solves>,
}

/// Per store `(pc, opcode, access index)` the addresses it writes: a store with a set
/// forgets only the tracked bytes the set holds.
pub type Aimed = FxHashMap<(u16, u8, usize), Vec<u16>>;

/// [`Code::seeds`].
pub(crate) type Seeds = FxHashMap<(u16, u8), (u8, Vec<u16>)>;

impl<'a> Code<'a> {
    /// The code of `img` with cells `cells`, nothing else known of it.
    pub(crate) fn new(
        img: &'a [u8; 0x10000],
        cells: &'a FixedBitSet,
        known: &'a FxHashMap<u16, Vec<u8>>,
        devices: &'a crate::dev::Devices,
        ran: &'a crate::once::Ran,
    ) -> Self {
        Code {
            img,
            cells,
            pull_clear: false,
            vecs: Vec::new(),
            observed: FixedBitSet::new(),
            ran_stored: FixedBitSet::new(),
            free: FixedBitSet::new(),
            known,
            constant: FixedBitSet::new(),
            clip: FxHashMap::default(),
            bound: Vec::new(),
            stored: Vec::new(),
            mods: FxHashMap::default(),
            aimed: FxHashMap::default(),
            seeds: FxHashMap::default(),
            ram: Vec::new(),
            dev: FixedBitSet::new(),
            devices,
            classes: FxHashMap::default(),
            meets: Default::default(),
            ran,
            seed: None,
            drive: false,
            steps: None,
            solves: None,
        }
    }
    /// The carry group of the instruction at `pc` writing register `r`: its class's least.
    pub(crate) fn grp(&self, pc: u16, r: usize) -> u32 {
        let g = (pc as u32) << 2 | r as u32;
        self.classes.get(&g).copied().unwrap_or(g)
    }
    /// Note that groups `g` and `h` meet in a join.
    pub(super) fn unite(&self, g: u32, h: u32) {
        if g != h && g != NOGRP && h != NOGRP {
            self.meets.lock().push((g.min(h), g.max(h)));
        }
    }
    /// Unite the classes the joins found to meet; whether any changed.
    pub(super) fn settle(&mut self) -> bool {
        let meets = std::mem::take(self.meets.get_mut());
        let mut changed = false;
        for (g, h) in meets {
            let of = |x: u32| self.classes.get(&x).copied().unwrap_or(x);
            let (a, b) = (of(g), of(h));
            if a == b {
                continue;
            }
            let (lo, hi) = (a.min(b), a.max(b));
            for v in self.classes.values_mut().filter(|v| **v == hi) {
                *v = lo;
            }
            self.classes.insert(hi, lo);
            changed = true;
        }
        changed
    }
    /// The instruction and register writes of each class with more than one, by its least.
    pub(crate) fn members(&self) -> FxHashMap<(u16, u8), Vec<(u16, u8)>> {
        let mut out: FxHashMap<(u16, u8), Vec<(u16, u8)>> = FxHashMap::default();
        let key = |g: u32| ((g >> 2) as u16, (g & 3) as u8);
        for (&g, &c) in &self.classes {
            out.entry(key(c))
                .or_insert_with(|| vec![key(c)])
                .push(key(g));
        }
        for v in out.values_mut() {
            v.sort_unstable();
        }
        out
    }
    /// The hull of the bytes a load from `a` reads when every one is constant: a table no
    /// lifted store with an address set writes (guarded like one read for a jump).
    pub(crate) fn konst(&self, a: Iv) -> Option<Iv> {
        let range = a.lo as usize..a.hi as usize + 1;
        let constant = a.hi - a.lo < 0x100
            && a.hi < 0x10000
            && range
                .clone()
                .all(|i| self.constant.contains(i) && !self.cells.contains(i));
        constant.then(|| {
            let bytes = self.img[range].iter().map(|&b| b as u32);
            Iv {
                lo: bytes.clone().min().unwrap(),
                hi: bytes.max().unwrap(),
            }
        })
    }
    /// The byte the load of opcode `op` at `pc` in state `st` reads, as its operand plus its
    /// index register (absolute or unindexed), where every address it may name lies in one
    /// run of [`Code::ram`].
    pub(super) fn src(&self, pc: u16, op: u8, st: &St) -> Option<(u16, u8)> {
        let Some(Tab::T { reg, .. }) = table(self, pc, op) else {
            return None;
        };
        if Template::of(op).len == 2 && reg != NOREG {
            return None;
        }
        let base = crate::dispatch::load_addr(self, pc, op, reg, 0)?;
        let i = match reg {
            NOREG => Iv::exact(0),
            r => st.env[r as usize],
        };
        let (lo, hi) = (base as u32 + i.lo, base as u32 + i.hi + 1);
        (self.ram.iter().any(|&(a, b)| a <= lo && hi <= b)).then_some((base, reg))
    }
    /// Whether no loaded byte is read as constant (no table, no bound): a register's value set
    /// is then of immediates and device answers alone, which a store keeps in the byte.
    pub(super) fn blind(&self) -> bool {
        self.constant.is_empty() && self.bound.is_empty()
    }
    /// Whether this is `reach`'s pass (byte bounds, pointer pairs).
    pub(super) fn reach_pass(&self) -> bool {
        !self.bound.is_empty()
    }
    /// The interval of byte `x` a load reads beyond the tracked bytes: its constant, else its
    /// bound (of the stored values alone for a zero-page byte every path since the entry
    /// stored).
    pub(crate) fn byte(&self, x: u32, st: &St) -> Option<Iv> {
        if self.dev.contains(x as usize) {
            return self.dev_set(x as u16, st).and_then(Bits::hull);
        }
        let k = self.constant.contains(x as usize) && !self.cells.contains(x as usize);
        if k {
            Some(Iv::exact(self.img[x as usize] as u32))
        } else if x < 0x100 && st.has(x) && !self.stored.is_empty() {
            self.stored[x as usize]
        } else {
            self.bound.get(x as usize).copied().flatten()
        }
    }
    /// The operand of the table load of opcode `op` at `pc` indexed by register `r`, and
    /// whether it indexes zero page.
    pub(super) fn base(&self, pc: u16, op: u8, r: usize) -> Option<(u32, bool)> {
        let a = crate::dispatch::load_addr(self, pc, op, r as u8, 0)?;
        Some((a as u32, Template::of(op).len == 2))
    }
    /// The address the table load at `pc` from `base` reads with index `x`: None outside the
    /// bytes `clip` lets it read.
    pub(super) fn at(&self, pc: u16, base: (u32, bool), x: u32) -> Option<u32> {
        let a = (base.0 + x) & if base.1 { 0xff } else { 0xffff };
        match self.clip.get(&pc) {
            Some(c) if c.binary_search(&(a as u16)).is_err() => None,
            _ => Some(a),
        }
    }
    /// The values the load of opcode `op` at `pc` reads in state `st` when it reads only
    /// constant bytes and described device registers from its operand plus its index
    /// register's values.
    pub(super) fn load_set(&self, pc: u16, op: u8, st: &St) -> Option<Bits> {
        let mut out = Bits::default();
        for a in self.set_addrs(pc, op, st)? {
            match self.dev.contains(a as usize) {
                true => out = out.or(self.dev_set(a as u16, st)?),
                false => out.add(self.byte(a, st)?.value()?),
            }
        }
        out.hull().map(|_| out)
    }
    /// The values a read of volatile address `a` answers in state `st` ([`crate::dev`]):
    /// its registers' written values are the tracked bytes at their canonical addresses.
    pub(crate) fn dev_set(&self, a: u16, st: &St) -> Option<Bits> {
        let val = |c: u16| st.tracked(c).map(|e| e.2);
        self.devices.read(a, val)
    }
    /// The canonical registers a store into `[lo, hi]` may write: the one it names, or every
    /// one where it may reach a described register at another address.
    pub(super) fn dev_mods(&self, lo: u32, hi: u32) -> Option<(u32, u32)> {
        let (at, wide) = self.dev_store(Iv { lo, hi });
        match wide {
            true => {
                let cs = self.devices.regs.keys().map(|&c| c as u32);
                Some((cs.clone().min()?, cs.max()?))
            }
            false => (at.lo != lo).then_some((at.lo, at.lo)),
        }
    }
    /// The canonical address a store at `a` writes for the tracked bytes: a described
    /// register's, else `a`; whether a store that may reach `a` may reach a described
    /// register at another address.
    pub(super) fn dev_store(&self, a: Iv) -> (Iv, bool) {
        match a.value().and_then(|x| self.devices.canon(x as u16)) {
            Some(c) => (Iv::exact(c as u32), false),
            None => {
                let wide = !self.devices.canon.is_empty() && a.value().is_none();
                let end = (a.hi as usize + 1).min(self.dev.len());
                let hit = (a.lo as usize) < end;
                (
                    a,
                    wide && hit && self.dev.contains_any_in_range(a.lo as usize..end),
                )
            }
        }
    }
    /// The pointer pair, by its low byte, of the `(zp),Y` access of opcode `op` at `pc`.
    pub(crate) fn zpy(&self, pc: u16, op: u8) -> Option<u8> {
        zpy(op, operand_bytes(self.img, self.cells, pc, 2))
    }
    /// The addresses the `(zp),Y` access of opcode `op` at `pc` reaches in state `st`: each
    /// word its pair holds plus each value of `Y` with it.
    pub(crate) fn ptr_addrs(&self, pc: u16, op: u8, st: &St) -> Option<Addrs> {
        if st.pw.is_empty() {
            return None;
        }
        Some(st.cursor(self.zpy(pc, op)?)?.iter().copied().collect())
    }
    /// The values the `(zp),Y` load of opcode `op` at `pc` reads in state `st` when every
    /// byte it reaches ([`Code::ptr_addrs`]) is constant.
    pub(super) fn ptr_set(&self, pc: u16, op: u8, st: &St) -> Option<Bits> {
        let mut out = Bits::default();
        for a in self.ptr_addrs(pc, op, st)?.iter() {
            out.add(self.byte(a as u32, st)?.value()?);
        }
        out.hull().map(|_| out)
    }
    /// The addresses the load of opcode `op` at `pc` reads in state `st` from its operand
    /// plus its index register's values.
    pub(crate) fn set_addrs(&self, pc: u16, op: u8, st: &St) -> Option<Vec<u32>> {
        let r = index_reg(op);
        let base = self.base(pc, op, r.unwrap_or(NOREG as usize))?;
        let xs = r.map_or(Bits([1, 0, 0, 0]), |r| st.vals(r));
        Some(xs.values().filter_map(|x| self.at(pc, base, x)).collect())
    }
    /// What the load of opcode `op` at `pc` from `a` in state `st` yields beyond the tracked
    /// bytes: the hull of constant bytes ([`Code::konst`]), else of the bytes' bounds
    /// ([`Code::byte`]); where `clip` lists the bytes an indexed load at `pc` reads, the hull
    /// of those in `a`; from a constant base plus an index register, of the bytes its values
    /// address.
    pub(crate) fn load(&self, pc: u16, op: u8, a: Iv, st: &St) -> Option<Iv> {
        let byte = |x: u32| self.byte(x, st);
        let r = index_reg(op);
        if let Some((r, base)) = r.and_then(|r| Some((r, self.base(pc, op, r)?))) {
            let xs = (st.vals(r).values())
                .filter_map(|x| self.at(pc, base, x))
                .filter(|&x| a.meets(x, x + 1));
            return xs.map(byte).reduce(|p, q| Some(hull(p?, q?))).flatten();
        }
        match self.clip.get(&pc) {
            // Ascending ([`clips`]): those in `a` from the first at or past its low end.
            Some(xs) => xs[xs.partition_point(|&x| (x as u32) < a.lo)..]
                .iter()
                .map(|&x| x as u32)
                .take_while(|&x| x <= a.hi)
                .map(byte)
                .reduce(|p, q| Some(hull(p?, q?)))
                .flatten(),
            None => self.konst(a).or_else(|| {
                let ok = !self.bound.is_empty() && a.hi - a.lo < 0x100 && a.hi < 0x10000;
                ok.then(|| (a.lo..=a.hi).map(byte).reduce(|p, q| Some(hull(p?, q?))))
                    .flatten()
                    .flatten()
            }),
        }
    }
}
