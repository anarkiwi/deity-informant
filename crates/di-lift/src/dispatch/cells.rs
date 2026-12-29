//! Values and guards of writable instruction bytes.

use super::address::target_operands;
use super::loops::{run, Known};
use super::objects::{Objects, Sets};
use super::stores::written;
use super::tables::{bytes, joint};
use super::{of, Guard, Store};
use crate::addressing::{address, index_reg, stored_reg};
use crate::analysis::{operand_bytes, Flow, Iv, Var};
use crate::vsa::{Code, Ix, Tab};
use crate::why::{By, Extent, Of};
use di_pcode::{CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// The values each byte some store writes may hold, from its entry byte and the stores that
/// may write it (with the values of the cells they copy, a least fixpoint); `None` where a
/// store of unknown address or values may write it, or its entry byte is not known
/// ([`Code::free`], [`Code::dev`]).
pub(crate) fn cell_values(code: &Code, stores: &[Store]) -> FxHashMap<u16, Option<BTreeSet<u8>>> {
    let mut out: FxHashMap<u16, Option<BTreeSet<u8>>> = FxHashMap::default();
    let init = |a: u16| match code.known.get(&a) {
        Some(v) => Some(v.iter().copied().collect()),
        None => {
            let known = !code.free.contains(a as usize) && !code.dev.contains(a as usize);
            known.then(|| BTreeSet::from([code.img[a as usize]]))
        }
    };
    for s in stores {
        for &a in (s.addrs.iter().flatten())
            .chain(&s.deps)
            .chain(s.from.iter().map(|f| &f.0))
        {
            out.entry(a).or_insert_with(|| init(a));
        }
    }
    // A cell the host's init's lift bounds holds those values where no store writes it.
    for &a in code
        .known
        .keys()
        .filter(|&&a| code.cells.contains(a as usize))
    {
        out.entry(a).or_insert_with(|| init(a));
    }
    let unknown: Vec<&Store> = stores.iter().filter(|s| s.addrs.is_none()).collect();
    for (a, v) in out.iter_mut() {
        if unknown
            .iter()
            .any(|s| s.addr.meets(*a as u32, *a as u32 + 1))
        {
            *v = None;
        }
    }
    for s in stores {
        for &(a, v) in s.pairs.iter().flatten() {
            if let Some(Some(cur)) = out.get_mut(&a) {
                cur.insert(v);
            }
        }
    }
    loop {
        let mut changed = false;
        for s in stores.iter().filter(|s| s.pairs.is_none()) {
            let Some(addrs) = &s.addrs else { continue };
            let mut v = match &s.from {
                Some((c, f)) => (out[c].iter().flatten())
                    .map(|&x| f[x as usize])
                    .collect::<Option<BTreeSet<u8>>>()
                    .filter(|v| {
                        addrs.iter().all(|a| match &out[a] {
                            Some(cur) => aligned(cur.iter().chain(v)),
                            None => true,
                        })
                    }),
                None => s.vals.clone(),
            };
            for d in &s.deps {
                v = match (v, &out[d]) {
                    (Some(mut x), Some(y)) => {
                        x.extend(y);
                        Some(x)
                    }
                    _ => None,
                };
            }
            for a in addrs {
                let cur = out.get_mut(a).unwrap();
                let new = match (cur.clone(), &v) {
                    (Some(mut c), Some(x)) => {
                        c.extend(x);
                        Some(c)
                    }
                    _ => None,
                };
                if new != *cur {
                    *cur = new;
                    changed = true;
                }
            }
        }
        if !changed {
            break;
        }
    }
    out
}

/// Cut the values of each store of a register holding, in every context, the byte a computed
/// transfer the path took read its target from a table at (`crate::vsa::Arm`): to the index
/// values inside the table's extent whose word is a target the path took (the guards that
/// keeps are appended to `guards`).
pub(crate) fn arm_values(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    objs: &Objects,
    stores: &mut [Store],
    guards: &mut Vec<Guard>,
) {
    let targets = |j: u16| -> Option<Vec<u16>> {
        let [v] = &vars.get(&j)?[..] else { return None };
        Some(match &v.flow {
            Flow::Jsr { t, .. } | Flow::Jmp(t) => t.all().to_vec(),
            Flow::JmpInd(t) => t.clone(),
            _ => return None,
        })
    };
    for s in stores.iter_mut() {
        let Some(r) = stored_reg(s.op) else {
            continue;
        };
        let mut vals = BTreeSet::new();
        let mut g = Vec::new();
        let ok = sets.states.get(&s.pc).is_some_and(|states| {
            states.iter().all(|st| {
                let (Some(src), Some(a)) = (st.src[r], st.arm) else {
                    return false;
                };
                let by =
                    |t: Tab| matches!(t, Tab::T { ix: Ix::Byte(m, x, _), .. } if (m, x) == src);
                let (Some(ts), Some((b, gs))) =
                    (targets(a.j), bytes(code, sets, objs, &[a.lo, a.hi], &[]))
                else {
                    return false;
                };
                let arms: Vec<u16> = (ts.iter().enumerate())
                    .filter(|(k, _)| a.mask >> k & 1 == 1)
                    .map(|e| *e.1)
                    .collect();
                let j = joint(&[a.lo, a.hi]);
                for x in &b[0] {
                    for y in b[1].iter().filter(|y| !j || y.0 == x.0) {
                        if arms.contains(&u16::from_le_bytes([x.1, y.1])) {
                            let ix = [(a.lo, x.0), (a.hi, y.0)].into_iter().filter(|e| by(e.0));
                            vals.extend(ix.filter_map(|e| e.1));
                        }
                    }
                }
                g.extend(gs);
                (by(a.lo) || by(a.hi)) && (j || b[0].len() == 1 || b[1].len() == 1)
            })
        });
        if ok {
            s.vals = Some(match s.vals.take() {
                Some(v) => v.intersection(&vals).copied().collect(),
                None => vals,
            });
            guards.extend(of(g, Of::Jump));
        }
    }
}

/// The index guards of the stores (read-modify-writes included) to a constant base plus an
/// index register the code does not bound (neither its index set nor the byte it holds,
/// [`Sets::held`]) and that starts inside the `loaded` program, at instructions of one
/// variant: the index values written are those before the first, past every address the
/// certified runs store to there (`ran_at`), at which the byte stored lies past the program
/// where no store with an address set writes (`written`), and a store at a value past them
/// deopts. A load past the program reads
/// out of bounds instead, and a store into code that follows its table inside the program
/// writes out of bounds (`Program.bounded`).
pub(crate) fn access_guards(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    loaded: Option<(u32, u32)>,
    written: &FixedBitSet,
    ran_at: &crate::steps::Accesses,
) -> Vec<Guard> {
    let Some((lo, hi)) = loaded else {
        return Vec::new();
    };
    let closes = |a: u32| a > 0xffff || a >= hi && !written.contains(a as usize);
    let mut out = Vec::new();
    for (&pc, vs) in vars
        .iter()
        .filter(|(_, vs)| vs.len() == 1 && vs[0].acc.iter().any(|a| a.store))
    {
        let op = vs[0].op;
        let bytes = operand_bytes(code.img, code.cells, pc, Template::of(op).len);
        let (Some(r), Some(b)) = (index_reg(op), address(op, bytes)) else {
            continue;
        };
        if sets.of(pc, r).or_else(|| sets.held(code, pc, r)).is_some() {
            continue;
        }
        let xs = sets.any(pc, r);
        let Some(&x0) = xs.first() else { continue };
        let at = |x: u8| b as u32 + x as u32;
        if !(lo..hi).contains(&at(x0)) {
            continue;
        }
        let ran =
            |x| (ran_at.get(&(pc, true))).is_some_and(|r| r.iter().any(|&a| at(x) == a as u32));
        let first = xs.iter().rposition(|&x| ran(x)).map_or(0, |i| i + 1);
        let n = (first..xs.len()).find(|&i| closes(at(xs[i])));
        if let Some(n) = n.filter(|&n| n > 0) {
            let end = at(xs[n]);
            out.push(Guard {
                pc,
                reg: r as u8,
                ok: Iv {
                    lo: x0 as u32,
                    hi: xs[n - 1] as u32,
                },
                ext: Extent {
                    of: Of::Store,
                    base: b,
                    end: end.min(0x10000),
                    by: if end > 0xffff { By::Wrap } else { By::Loaded },
                    store: Some(pc),
                },
            });
        }
    }
    out
}

/// Fill the values of stores into opcodes and the operands of `JMP`/`JSR`s through cells of
/// a register holding a table byte or a cell's byte on every path ([`bytes`], read inside the
/// table's extent: the guards that keeps are appended to `guards`).
pub(crate) fn tag_values(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    objs: &Objects,
    stores: &mut [Store],
    guards: &mut Vec<Guard>,
    reads: &mut BTreeSet<u16>,
) {
    let w = written(code, stores);
    let mut control: FxHashSet<u16> = vars.keys().copied().collect();
    for (&pc, vs) in vars {
        control.extend(target_operands(vs, pc));
    }
    let steers = |s: &Store| {
        s.addrs
            .as_ref()
            .is_some_and(|a| a.iter().any(|x| control.contains(x)))
    };
    // A store steering control with values from an interval (a table's hull) takes its table
    // bytes too: they are exact.
    for s in stores.iter_mut().filter(|s| steers(s)) {
        let Some(r) = stored_reg(s.op) else {
            continue;
        };
        let Some(states) = sets.states.get(&s.pc) else {
            continue;
        };
        let mut vals = BTreeSet::new();
        let mut deps = Vec::new();
        let mut g = Vec::new();
        let mut read = Vec::new();
        let ok = states.iter().all(|st| {
            if let Some(x) = st.env[r].value() {
                vals.insert(x as u8);
                return true;
            }
            let Some(t) = st.tag[r] else { return false };
            let Some((b, gs)) = bytes(code, sets, objs, &[t], &[]) else {
                return false;
            };
            g.extend(gs);
            b[0].iter().all(|&(_, x, a)| match a {
                Some(a) if code.cells.contains(a as usize) => {
                    deps.push(a);
                    true
                }
                Some(a) if w.contains(a as usize) => false,
                _ => {
                    vals.insert(x);
                    read.extend(a);
                    true
                }
            })
        });
        if ok {
            reads.extend(read);
            s.vals = Some(vals);
            deps.sort_unstable();
            deps.dedup();
            s.deps = deps;
            guards.extend(g.into_iter().map(|x| Guard {
                ext: Extent {
                    of: Of::Cell,
                    store: Some(s.pc),
                    ..x.ext
                },
                ..x
            }));
        }
    }
}

/// Whether the instructions opcodes `ops` make at one address that run on past it all end at
/// one byte.
fn aligned<'a>(ops: impl Iterator<Item = &'a u8>) -> bool {
    let mut ends = ops.filter_map(|&op| {
        let t = Template::of(op);
        match t.ctrl {
            CtrlKind::Jmp | CtrlKind::JmpInd | CtrlKind::Rts | CtrlKind::Rti | CtrlKind::Jam => {
                None
            }
            _ => Some(t.len),
        }
    });
    ends.next().is_none_or(|n| ends.all(|m| m == n))
}

/// Give each store into opcode cells whose value no path bounds the map from one cell's byte
/// to the value it writes, where the straight chain of instructions ending at the store (each
/// the one predecessor of the next, run from the join of the states at the first) computes it
/// from that byte alone: [`cell_values`] then closes the cells' values under the stores' maps.
pub(crate) fn cell_maps(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    stores: &mut [Store],
    konst: &dyn Fn(u32) -> Option<u8>,
) {
    let opcode = |a: &u16| vars.contains_key(a) && code.cells.contains(*a as usize);
    let open = |s: &Store| {
        s.vals.is_none()
            && s.deps.is_empty()
            && s.pairs.is_none()
            && vars[&s.pc].len() == 1
            && s.addrs.as_ref().is_some_and(|a| a.iter().all(opcode))
    };
    for s in stores.iter_mut().filter(|s| open(s)) {
        let mut chain = vec![s.pc];
        while let [m] = sets
            .preds
            .get(chain.last().unwrap())
            .map_or(&[][..], |v| &v[..])
        {
            if !matches!(
                vars[m][..],
                [Var {
                    flow: Flow::Next(_),
                    ..
                }]
            ) || sets.roots.contains(m)
                || chain.contains(m)
            {
                break;
            }
            chain.push(*m);
        }
        chain.reverse();
        let Some(st) = sets.merged.get(&chain[0]) else {
            continue;
        };
        let eval = |seed: Option<(u16, u8)>, cells: &mut BTreeSet<u16>| {
            let mut env = st.env;
            let mut mem: Known = (st.mem.iter())
                .filter_map(|e| Some((e.0, e.2.value()? as u8)))
                .chain(seed)
                .collect();
            let mut acc = Vec::new();
            for &n in &chain {
                acc = run(code, vars, n, &mut env, &mut mem, konst, &mut Vec::new());
                cells.extend(
                    (acc.iter().filter(|a| !a.store && !a.dummy))
                        .filter_map(|a| a.addr.value())
                        .filter(|&a| code.cells.contains(a as usize))
                        .map(|a| a as u16),
                );
            }
            acc.get(s.ai).and_then(|a| a.val.value()).map(|x| x as u8)
        };
        let mut cells = BTreeSet::new();
        if eval(None, &mut cells).is_some() {
            continue;
        }
        let [c] = cells.into_iter().collect::<Vec<_>>()[..] else {
            continue;
        };
        let f: Vec<Option<u8>> = (0..=255u8)
            .map(|x| eval(Some((c, x)), &mut BTreeSet::new()))
            .collect();
        if f.iter().any(Option::is_some) {
            s.from = Some((c, f));
        }
    }
}
