//! What the interval analysis tells about computed transfers and stores, from the code alone.
//!
//! **Index sets.** The values an index register may hold at an instruction: the union over
//! its call contexts of its interval cut by its known bits there, cut by the progression
//! `start + k * step` (`k` below the trip bound) of every loop counter it is
//! ([`crate::scev`]). An index whose interval is every byte and that no trip bound limits is
//! unbounded: known bits refine an index set, they do not bound it. A computed transfer's
//! table read through an unbounded index that holds a byte of the loaded program
//! ([`crate::vsa::St::src`]) reads at the values the stores the analysis reaches may leave in
//! that byte (at the addresses their index registers take, cut where they hold their
//! function's entry value by the calls entering the context, [`Sets::entered`]), and its
//! entry byte.
//!
//! **Stores.** A store whose address is its operand plus index registers has, as addresses,
//! the address for each value of their index sets (each evaluated exactly); one through a
//! `(zp),Y` pointer whose bytes hold table bytes or constants on every path has each word they
//! make plus each value of `Y`; any other (through a cell operand, an unbounded index or
//! another pointer) is unknown. A stored register's values are
//! those of the definitions reaching the store (each instruction writing it on a path to the
//! store with no other between: the values its interval and known bits allow after it), so
//! paths that load different constants keep them apart.
//!
//! **Computed jumps.** The analysis states tag a byte loaded from a constant base plus an
//! index register with the load, through register copies, pushes and stores to `JMP (ind)`
//! pointers, and whether its index is still the register's value; where the register is
//! written, the bytes it indexed become a group sharing one index value. A `JMP (ind)` whose
//! pointer bytes hold such tags (or constants) on every path, and an `RTS`/`RTI` whose return
//! address its function pushed so, goes to the words the loads read for each index value:
//! two bytes indexed by the register's current value, or of one group, pair up value by
//! value, a constant pairs with every byte. `JMP`/`JSR`s and branches through cell operands go
//! the same way, or by the values every store leaves in the cells. A `JMP (ind)` through a
//! pointer in the code span that no store may write goes to the pointer's word. The bytes read must be ones no store
//! may write; otherwise, or when a byte is not tagged on some path, an index is unbounded or
//! two bytes are indexed by unrelated values, the transfer is not resolved. A store of the byte
//! a transfer the path took (`crate::vsa::Arm`) is indexed by stores the index values whose
//! word is a target taken ([`arm_values`]). A transfer whose target bytes are constants or
//! tags indexed by one value selects its target by that value ([`Selector`]).

use crate::analysis::Iv;
use crate::why::{Extent, Of};
use std::collections::BTreeSet;

mod address;
mod cells;
mod loops;
mod objects;
mod pointers;
mod stores;
mod tables;
mod targets;
pub(crate) use self::address::{ind_iv, load_addr, operand_len, pointer, vectors};
pub(crate) use self::cells::{access_guards, arm_values, cell_maps, cell_values, tag_values};
pub(crate) use self::objects::{Objects, Sets};
pub(crate) use self::pointers::{pointer_seeds, Pointers, SeedReads};
pub(crate) use self::stores::{cell_addressed, indexed_loads, stores};
pub(crate) use self::targets::{jumps, meet_sel};
pub use self::targets::{Index, Selector};

/// A store of the template op `ai` (its access index) of opcode `op` at `pc`: its interval,
/// its addresses (`None`: unknown) and values (`None`: any).
#[derive(Clone, Debug)]
pub struct Store {
    pub pc: u16,
    pub op: u8,
    pub ai: usize,
    pub addr: Iv,
    pub addrs: Option<Vec<u16>>,
    pub vals: Option<BTreeSet<u8>>,
    /// Cells whose values the store also writes (a byte loaded from one and stored).
    pub deps: Vec<u16>,
    /// The `(address, value)` pairs it writes, when an entry's run gives them all.
    pub pairs: Option<Vec<(u16, u8)>>,
    /// The cell whose byte decides the value written, with the value each byte of it leaves
    /// (`None`: any) ([`cell_maps`]).
    pub from: Option<(u16, Vec<Option<u8>>)>,
}

/// An index guard: the instruction at `pc` deopts before it unless index register `reg` is in
/// `ok` (a table read outside its extent `ext`, which guards compare equal whatever).
#[derive(Clone, Copy, Debug)]
pub struct Guard {
    pub pc: u16,
    pub reg: u8,
    pub ok: Iv,
    pub ext: Extent,
}

impl PartialEq for Guard {
    fn eq(&self, o: &Self) -> bool {
        (self.pc, self.reg, self.ok) == (o.pc, o.reg, o.ok)
    }
}

impl Eq for Guard {}

/// `gs` as guards of tables of kind `of`.
pub(crate) fn of(gs: Vec<Guard>, of: Of) -> Vec<Guard> {
    gs.into_iter()
        .map(|g| Guard {
            ext: Extent { of, ..g.ext },
            ..g
        })
        .collect()
}

/// A computed transfer's targets and the bytes they were read from, or that some path leaves
/// it unresolved.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Jump {
    /// Targets, the bytes they were read from, the index guards, and per target read from a
    /// table the address of its low byte.
    Targets(Vec<u16>, Vec<u16>, Vec<Guard>, Vec<(u16, u16)>),
    Fail,
}
