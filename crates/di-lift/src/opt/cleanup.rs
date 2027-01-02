//! Control-flow simplification, pruning and temporary renumbering.

use super::checkpoints::preds;
use crate::ir::{Function, LOp};
use di_pcode::{Opc, Space, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// Fold constant branches, thread empty blocks, drop unreachable blocks and merge
/// straight-line chains; each round removes an op or a block or retargets an edge past a
/// forwarding block, and none adds ops, so the rounds end.
pub fn cleanup(f: &mut Function) {
    let mut remaining = f.blocks.iter().map(|b| b.ops.len() + 1).sum::<usize>();
    loop {
        let mut changed = false;
        let mut site = f.pc;
        for bi in 0..f.blocks.len() {
            let ops = &mut f.blocks[bi].ops;
            let n = ops.len();
            if n >= 2 && ops[n - 2].opc == Opc::CBranch {
                let c = ops[n - 2].ins[0];
                let (t, fl) = (ops[n - 2].aux, ops[n - 1].aux);
                if c.space() == Space::Const || t == fl {
                    if c.space() == Space::Const && c.off() != 0 {
                        ops[n - 1].aux = t;
                    }
                    ops.remove(n - 2);
                    changed = true;
                }
            }
        }
        // Thread branches through blocks that only branch.
        let fwd: Vec<Option<u32>> = f
            .blocks
            .iter()
            .map(|b| match b.ops[..] {
                _ if b.check => None,
                [LOp {
                    opc: Opc::Branch,
                    aux,
                    ..
                }] => Some(aux),
                _ => None,
            })
            .collect();
        let resolve = |mut b: u32| {
            for _ in 0..fwd.len() {
                match fwd[b as usize] {
                    Some(t) if t != b => b = t,
                    _ => break,
                }
            }
            b
        };
        for b in &mut f.blocks {
            for op in &mut b.ops {
                if matches!(op.opc, Opc::Branch | Opc::CBranch) {
                    let t = resolve(op.aux);
                    if t != op.aux {
                        changed = true;
                        site = op.pc;
                    }
                    op.aux = t;
                }
            }
        }
        for t in &mut f.tables {
            for e in t.iter_mut() {
                e.1 = resolve(e.1);
            }
        }
        for b in &mut f.blocks {
            b.resume = b.resume.map(resolve);
        }
        // Merge `A: ... BRANCH B` with B when A is B's only predecessor.
        let p = preds(f);
        for a in 0..f.blocks.len() {
            loop {
                let ops = &f.blocks[a].ops;
                let n = ops.len();
                let Some(last) = ops.last() else { break };
                if last.opc != Opc::Branch
                    || n >= 2 && matches!(ops[n - 2].opc, Opc::CBranch | Opc::Call)
                {
                    break;
                }
                let b = last.aux as usize;
                if b == a || b == 0 || p[b] != 1 || f.blocks[b].ops.is_empty() || f.blocks[b].check
                {
                    break;
                }
                let tail = std::mem::take(&mut f.blocks[b].ops);
                let cyc = f.blocks[b].maxcyc;
                f.blocks[b].ops.push(LOp::new(
                    Opc::Branch,
                    Vn::NONE,
                    Vn::NONE,
                    Vn::NONE,
                    b as u32,
                ));
                let blk = &mut f.blocks[a];
                blk.ops.pop();
                blk.ops.extend(tail);
                blk.maxcyc += cyc;
                f.blocks[b].maxcyc = 0;
                changed = true;
            }
        }
        changed |= prune(f);
        if !changed {
            break;
        }
        assert!(
            remaining > 0,
            "control flow cleanup did not settle at {site:#06x}"
        );
        remaining -= 1;
    }
}

/// Remove unreachable blocks and tables; true if any were removed.
fn prune(f: &mut Function) -> bool {
    let n = f.blocks.len();
    let mut seen = FixedBitSet::with_capacity(n);
    let mut work = vec![0u32];
    seen.insert(0);
    while let Some(b) = work.pop() {
        for s in f.blocks[b as usize].succs(&f.tables) {
            if !seen.put(s as usize) {
                work.push(s);
            }
        }
    }
    if seen.count_ones(..) == n {
        return false;
    }
    let mut map = vec![u32::MAX; n];
    let mut nb = Vec::with_capacity(n);
    for (i, b) in std::mem::take(&mut f.blocks).into_iter().enumerate() {
        if seen.contains(i) {
            map[i] = nb.len() as u32;
            nb.push(b);
        }
    }
    let mut tmap = vec![u32::MAX; f.tables.len()];
    let mut nt = Vec::new();
    let mut closed = FixedBitSet::new();
    for b in &mut nb {
        for op in &mut b.ops {
            match op.opc {
                Opc::Branch | Opc::CBranch => op.aux = map[op.aux as usize],
                Opc::BranchInd => {
                    let t = op.aux as usize;
                    if tmap[t] == u32::MAX {
                        tmap[t] = nt.len() as u32;
                        closed.grow(nt.len() + 1);
                        closed.set(nt.len(), f.closed.contains(t));
                        nt.push(
                            f.tables[t]
                                .iter()
                                .map(|&(a, x)| (a, map[x as usize]))
                                .collect(),
                        );
                    }
                    op.aux = tmap[t];
                }
                _ => {}
            }
        }
    }
    for b in &mut nb {
        b.resume = b.resume.map(|r| map[r as usize]).filter(|&r| r != u32::MAX);
    }
    f.blocks = nb;
    f.tables = nt;
    f.closed = closed;
    true
}

/// Renumber temporaries densely in order of definition.
pub(super) fn renumber_temps(f: &mut Function) {
    let mut map: FxHashMap<u32, u16> = FxHashMap::default();
    for b in &mut f.blocks {
        for op in &mut b.ops {
            for v in op.ins.iter_mut().chain(std::iter::once(&mut op.out)) {
                if v.space() == Space::Unique {
                    let n = map.len() as u16;
                    let t = *map.entry(v.off()).or_insert(n);
                    *v = crate::ir::tmp(t, v.size() as u8);
                }
            }
        }
    }
    f.ntemps = map.len() as u32;
}
