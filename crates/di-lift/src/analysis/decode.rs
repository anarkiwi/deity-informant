//! Instruction variants and successors from code bytes and certified transfers.

use super::graph::{Flow, Tg};
use super::Facts;
use crate::bank::BankMap;
use crate::steps::Steps;
use di_pcode::{CtrlKind, Operands, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

pub(super) struct Ctx<'a> {
    pub(super) img: &'a [u8; 0x10000],
    pub(super) cells: &'a FixedBitSet,
    pub(super) edges: &'a FxHashMap<u16, Vec<u16>>,
    /// Per site, the starts the certified runs went to (`Fixpoint::took`).
    pub(super) took: &'a FxHashMap<u16, Vec<u16>>,
    /// What the runs executed at the starts their states hold different code at.
    pub(super) steps: &'a Steps,
    pub(super) fetches: &'a [(u16, Vec<u8>)],
    /// The transfers the code leaves unresolved (`Fixpoint::failed`).
    pub(super) failed: &'a FxHashSet<u16>,
    /// Targets from the code, which replace the facts'.
    pub(super) stat: &'a FxHashMap<u16, BTreeSet<u16>>,
    pub(super) values: &'a FxHashMap<u16, BTreeSet<u8>>,
    /// The `BRK` vector as the instruction's configuration maps it.
    pub(super) brk: u16,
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
    pub(super) fn opcodes(&self, pc: u16) -> Vec<u8> {
        if let Some(ops) = self.steps.opcodes(pc) {
            return ops;
        }
        if let Ok(i) = self.fetches.binary_search_by_key(&pc, |e| e.0) {
            let ops = &self.fetches[i].1;
            if !ops.is_empty() {
                return self.possible(pc, ops.iter().copied());
            }
        }
        let held = self.img[pc as usize];
        let mut v = BTreeSet::from([held]);
        if self.cells.contains(pc as usize) || !self.steps.may(pc, held) {
            v.extend(self.values.get(&pc).into_iter().flatten());
        }
        self.possible(pc, v.iter().copied())
    }
    /// A fetched byte can be another state's operand. Keep the candidates compatible
    /// with the recorded transfers and accesses, falling back to all on disagreement.
    fn possible(&self, pc: u16, ops: impl Iterator<Item = u8> + Clone) -> Vec<u8> {
        let ran: Vec<u8> = ops.clone().filter(|&op| self.steps.may(pc, op)).collect();
        match ran.is_empty() {
            true => ops.collect(),
            false => ran,
        }
    }
    pub(super) fn flow(&self, pc: u16, op: u8) -> Flow {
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

/// Operands of an instruction with constant bytes in place of cells (for slot values that
/// are fully constant).
pub fn operands(b: [Option<u8>; 2]) -> Operands {
    Operands::new(b[0].unwrap_or(0), b[1].unwrap_or(0))
}

/// The targets `t` of a computed transfer that the starts `executed` shows ran hold: none of
/// the program is a target no run reached (none `executed`: every target).
pub(super) fn ran_targets(executed: Option<&FixedBitSet>, t: &[u16]) -> Vec<u16> {
    match executed {
        Some(x) => t
            .iter()
            .copied()
            .filter(|&a| x.contains(a as usize))
            .collect(),
        None => t.to_vec(),
    }
}
