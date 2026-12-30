//! Constant propagation over the register lattice.

use super::Ctx;
use crate::ir::{key, Function, NREG};
use di_pcode::OpcodeExt;
use di_pcode::{Opc, Space, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// Register lattice value.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum L {
    Top,
    K(u32),
    Bot,
}

fn meet(a: L, b: L) -> L {
    match (a, b) {
        (L::Top, x) | (x, L::Top) => x,
        (L::K(x), L::K(y)) if x == y => a,
        _ => L::Bot,
    }
}

/// Constant registers at each block entry, by forward dataflow over every CFG edge; values
/// only descend the three-level lattice, so the worklist empties.
pub(super) fn propagate(f: &Function, cx: &Ctx) -> Vec<Vec<(u16, u32)>> {
    let n = f.blocks.len();
    let nr = f.nregs();
    let mut inn = vec![vec![L::Top; nr]; n];
    inn[0] = vec![L::Bot; nr];
    let mut work: Vec<u32> = (0..n as u32).rev().collect();
    let mut queued = FixedBitSet::with_capacity(n);
    queued.insert_range(..);
    let mut env: FxHashMap<u32, u32> = FxHashMap::default();
    while let Some(b) = work.pop() {
        queued.remove(b as usize);
        env.clear();
        for (i, l) in inn[b as usize].iter().enumerate() {
            if let L::K(v) = l {
                env.insert(key(crate::ir::reg(i as u16, 1)), *v);
            }
        }
        let blk = &f.blocks[b as usize];
        let mut clobber = 0u32;
        for op in &blk.ops {
            if op.opc == Opc::Call {
                clobber |= cx.sum(op.aux).maydef;
            }
            if op.out.is_none() || op.out.space() == Space::Const {
                continue;
            }
            let val = |v: Vn| match v.space() {
                Space::Const => Some(v.off()),
                _ => env.get(&key(v)).copied(),
            };
            let r = match op.opc {
                Opc::Load | Opc::CallOther => None,
                _ => {
                    let a = val(op.ins[0]);
                    let b = if op.opc.arity() > 1 {
                        val(op.ins[1])
                    } else {
                        Some(0)
                    };
                    a.zip(b).map(|(a, b)| crate::ir::eval(op, a, b))
                }
            };
            match r {
                Some(v) => env.insert(key(op.out), v),
                None => env.remove(&key(op.out)),
            };
        }
        let out: Vec<L> = (0..nr)
            .map(|i| {
                if i < NREG && clobber >> i & 1 != 0 {
                    return L::Bot;
                }
                env.get(&key(crate::ir::reg(i as u16, 1)))
                    .map_or(L::Bot, |&v| L::K(v))
            })
            .collect();
        let mut succ: Vec<u32> = blk.succs(&f.tables).collect();
        succ.sort_unstable();
        succ.dedup();
        for s in succ {
            let cur = &inn[s as usize];
            let new: Vec<L> = cur.iter().zip(&out).map(|(&c, &o)| meet(c, o)).collect();
            if new != *cur {
                inn[s as usize] = new;
                if !queued.put(s as usize) {
                    work.push(s);
                }
            }
        }
    }
    inn.iter()
        .map(|r| {
            r.iter()
                .enumerate()
                .filter_map(|(i, l)| match l {
                    L::K(v) => Some((i as u16, *v)),
                    _ => None,
                })
                .collect()
        })
        .collect()
}
