//! Optimization of lifted functions: CFG cleanup, register constant propagation across
//! blocks, value numbering over extended basic blocks (constant folding, copy propagation,
//! common subexpressions, store-to-load forwarding), liveness-based dead-code elimination
//! with callee register summaries, and sinking of register copies some path leaves dead.

use crate::analysis::Iv;
use crate::ir::{Function, ALL_REGS};
use fixedbitset::FixedBitSet;

mod checkpoints;
mod cleanup;
mod constants;
mod liveness;
mod numbering;
use self::checkpoints::pin_resume;
pub use self::checkpoints::{budget_points, checkpoints, loop_heads, sp_effect, sp_offsets};
pub use self::cleanup::cleanup;
use self::cleanup::renumber_temps;
use self::constants::propagate;
pub use self::liveness::summarize;
use self::liveness::{dce, sink};
use self::numbering::{combine_adds, number, rename};

/// What the optimizer may assume.
pub struct Ctx<'a> {
    pub img: &'a [u8; 0x10000],
    /// Constant code bytes.
    pub constcode: &'a FixedBitSet,
    pub volatile: &'a [(u32, u32)],
    /// Cycles are counted: every deopt needs the full architectural state.
    pub cycles: bool,
    /// Register summaries per function (`None`: a `CALL` uses and may define everything).
    pub sums: Option<&'a [Summary]>,
    /// Bytes and the hull of what each holds wherever the code runs, ascending.
    pub steady: &'a [(u16, Iv)],
}

/// Registers (bits below [`crate::ir::NREG`]) a function reads before writing them, writes on every
/// path to its return, may write, and that its callers read after it returns.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Summary {
    pub uses: u32,
    pub mustdef: u32,
    pub maydef: u32,
    pub liveout: u32,
}

impl Summary {
    const ALL: Summary = Summary {
        uses: ALL_REGS,
        mustdef: 0,
        maydef: ALL_REGS,
        liveout: ALL_REGS,
    };
}

impl Ctx<'_> {
    fn sum(&self, f: u32) -> Summary {
        self.sums.map_or(Summary::ALL, |s| s[f as usize])
    }
}

/// Optimize function `fi` to a fixpoint: no pass adds ops, so the rounds end once one leaves
/// the op count unchanged.
pub fn optimize(f: &mut Function, cx: &Ctx, fi: usize) {
    let _span = crate::prof::span("opt");
    pin_resume(f, cx, fi);
    cleanup(f);
    crate::lanes::split(f);
    let round = |f: &mut Function| {
        cleanup(f);
        rename(f);
        let consts = propagate(f, cx);
        number(f, cx, &consts);
        cleanup(f);
        combine_adds(f);
        dce(f, cx, fi);
    };
    let ops: usize = f.blocks.iter().map(|b| b.ops.len()).sum();
    let mut remaining = ops + f.blocks.len() * f.nregs() + 1;
    let mut last = usize::MAX;
    loop {
        assert!(
            remaining > 0,
            "optimization did not settle at {:#06x}",
            f.pc
        );
        remaining -= 1;
        round(f);
        let n: usize = f.blocks.iter().map(|b| b.ops.len()).sum();
        debug_assert!(n <= last);
        if n == last && !sink(f, cx, fi) {
            break;
        }
        last = f.blocks.iter().map(|b| b.ops.len()).sum();
    }
    renumber_temps(f);
}
