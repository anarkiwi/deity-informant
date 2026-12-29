//! Pointer values carried between loop iterations.

use super::objects::Sets;
use super::pointers::Pointers;
use super::tables::{bytes, rows};
use super::Guard;
use crate::analysis::{operand_bytes, Access, Iv, Var};
use crate::scev::Place;
use crate::vsa::{Code, Ix, St, Tab};
use di_pcode::Template;
use petgraph::algo::dominators::{simple_fast, Dominators};
use petgraph::graphmap::DiGraphMap;
use rustc_hash::{FxHashMap, FxHashSet};
use std::collections::BTreeSet;

/// Bytes known exactly while evaluating a straight chain of instructions, by address.
pub(super) type Known = FxHashMap<u16, u8>;

/// Run the one variant at `pc` on `env` and the bytes `mem` holds (else those `konst` gives,
/// each appended to `read`): a store at an exact address sets its byte, any other forgets
/// those it may reach.
pub(super) fn run(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    pc: u16,
    env: &mut crate::analysis::Env,
    mem: &mut Known,
    konst: &dyn Fn(u32) -> Option<u8>,
    read: &mut Vec<u16>,
) -> Vec<Access> {
    let t = Template::of(vars[&pc][0].op);
    let b = operand_bytes(code.img, code.cells, pc, t.len);

    let bi: [Iv; 2] = std::array::from_fn(|i| {
        let a = pc.wrapping_add(i as u16 + 1) as u32;
        b[i].or_else(|| mem.get(&(a as u16)).copied())
            .map_or(Iv::full(1), |x| Iv::exact(x as u32))
    });
    let seen = std::cell::RefCell::new(Vec::new());
    let load = |a: Iv| {
        let x = a.value()?;
        if let Some(&v) = mem.get(&(x as u16)) {
            return Some(Iv::exact(v as u32));
        }
        let v = konst(x)?;
        seen.borrow_mut().push(x as u16);
        Some(Iv::exact(v as u32))
    };
    let mut acc = Vec::new();
    crate::analysis::absint_ranges(t.ops(), bi, env, &mut acc, &load);
    read.extend(seen.into_inner());
    for a in acc.iter().filter(|a| a.store) {
        match (a.addr.value(), a.val.value()) {
            (Some(x), Some(v)) => {
                mem.insert(x as u16, v as u8);
            }
            _ => mem.retain(|&m, _| !a.addr.meets(m as u32, m as u32 + 1)),
        }
    }
    acc
}

/// Address sets for a store at `pc` through the `(zp),Y` pointer bytes `ptr` that a loop
/// advances, evaluated per value of the index its tables are read with ([`advanced_at`]):
/// the first loop (by head) whose head dominates `pc` that gives one.
pub(super) fn advanced(
    g: &Pointers,
    pc: u16,
    ptr: [u16; 2],
    ys: &[u8],
) -> Option<(BTreeSet<u16>, BTreeSet<u16>, Vec<Guard>)> {
    let gr = g.graph();
    let doms: FxHashSet<u32> = gr.dom.dominators(pc as u32)?.collect();
    gr.heads
        .iter()
        .filter(|&&h| doms.contains(&(h as u32)))
        .find_map(|&h| advanced_at(g, h, pc, ptr, ys))
}

/// What [`advanced_at`] reads of the program's flow: its successors, dominators (from a root
/// above the entries) and loop heads.
pub(super) struct Graph {
    succs: FxHashMap<u16, Vec<u16>>,
    dom: Dominators<u32>,
    heads: Vec<u16>,
}

impl Graph {
    pub(super) fn new(sets: &Sets) -> Self {
        const ROOT: u32 = 0x10000;
        let mut succs: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
        let mut graph: DiGraphMap<u32, ()> = DiGraphMap::new();
        for &r in sets.roots {
            graph.add_edge(ROOT, r as u32, ());
        }
        for (&s, ps) in &sets.preds {
            for &p in ps {
                succs.entry(p).or_default().push(s);
                graph.add_edge(p as u32, s as u32, ());
            }
        }
        let mut heads: Vec<u16> = sets.ind.iter().map(|i| i.head).collect();
        heads.sort_unstable();
        heads.dedup();
        Graph {
            succs,
            dom: simple_fast(&graph, ROOT),
            heads,
        }
    }
}

/// The starts reachable from `from` along `next` without passing `avoid`.
pub(super) fn reach(from: &[u16], next: &FxHashMap<u16, Vec<u16>>, avoid: u16) -> FxHashSet<u16> {
    let mut seen: FxHashSet<u16> = from.iter().copied().filter(|&n| n != avoid).collect();
    let mut work: Vec<u16> = seen.iter().copied().collect();
    while let Some(n) = work.pop() {
        for &m in next.get(&n).into_iter().flatten() {
            if m != avoid && seen.insert(m) {
                work.push(m);
            }
        }
    }
    seen
}

/// Address sets for a store at `pc` through the pointer bytes `ptr`, given the loop at `h`:
/// its head dominates `pc`, it is entered by one edge at the end of a straight chain, and no
/// instruction on a path from the head to `pc` outside the loop writes the pointer bytes.
/// On the chain the pointer bytes (and the loop's counter) are table bytes of one index value
/// ([`rows`]: an index lost track of relates no two of them), or constants; per value of that
/// index the chain runs exactly to the head, the loop's induction variables then start at
/// known values ([`crate::scev`], their trip bound with them), and each pointer byte the loop
/// advances takes its start plus the loop's changes to it over the trips, one the loop does
/// not write its value at the head (any other gives none). Stores through the pointer are taken
/// not to write its bytes, as the set found misses zero page and the stack.
fn advanced_at(
    g: &Pointers,
    h: u16,
    pc: u16,
    ptr: [u16; 2],
    ys: &[u8],
) -> Option<(BTreeSet<u16>, BTreeSet<u16>, Vec<Guard>)> {
    let (sets, succs) = (g.sets, &g.graph().succs);
    let through = |a: &crate::analysis::Access| {
        a.store
            && a.ptr.is_some_and(|p| {
                p.lo.and_then(Iv::value) == Some(ptr[0] as u32)
                    && p.hi.value() == Some(ptr[1] as u32)
            })
    };
    let body: FxHashSet<u16> = sets
        .ind
        .iter()
        .filter(|i| i.head == h)
        .flat_map(|i| i.with.keys().copied())
        .chain([h])
        .collect();
    let [p] = sets.preds[&h]
        .iter()
        .copied()
        .filter(|p| !body.contains(p))
        .collect::<Vec<_>>()[..]
    else {
        return None;
    };
    let writes = |n: u16, bs: &[u16]| {
        g.vars[&n].iter().flat_map(|v| &v.acc).any(|a| {
            a.store && !through(a) && bs.iter().any(|&b| a.addr.meets(b as u32, b as u32 + 1))
        })
    };
    let between = &reach(&[h], succs, p) & &reach(&[pc], &sets.preds, p);
    if between
        .iter()
        .any(|&n| !body.contains(&n) && writes(n, &ptr))
    {
        return None;
    }
    let mut chain = vec![p];
    while let [m] = sets.preds.get(chain.last()?).map_or(&[][..], |v| &v[..]) {
        if succs.get(m).map_or(0, Vec::len) != 1
            || g.vars[m].len() != 1
            || sets.roots.contains(m)
            || body.contains(m)
            || chain.contains(m)
        {
            break;
        }
        chain.push(*m);
    }
    chain.reverse();
    // The loop alone, entered from `p`, with stores through the pointer kept off its bytes.
    let mut local: FxHashMap<u16, Vec<u16>> = body
        .iter()
        .map(|&n| (n, succs.get(&n).cloned().unwrap_or_default()))
        .collect();
    local.insert(p, vec![h]);
    let mut vars: FxHashMap<u16, Vec<Var>> = local
        .iter()
        .flat_map(|(&n, ss)| ss.iter().copied().chain([n]))
        .filter_map(|n| Some((n, g.vars.get(&n)?.clone())))
        .collect();
    for a in vars.values_mut().flatten().flat_map(|v| v.acc.iter_mut()) {
        if through(a) {
            a.addr = Iv {
                lo: 0x200,
                hi: 0xffff,
            };
        }
    }
    let rel = |t: &Tab| match *t {
        Tab::T { ix: Ix::Mrg(_), .. } => None,
        Tab::T { reg, ix, .. } => Some((reg, ix)),
        _ => None,
    };
    let at_p = sets.merged.get(&p)?;
    let want = ptr.iter().find_map(|&b| {
        at_p.mem
            .iter()
            .find(|e| e.0 == b)
            .and_then(|e| e.1.as_ref())
            .and_then(rel)
    })?;
    (0..chain.len()).rev().find_map(|d| {
        let st = sets.merged.get(&chain[d])?;
        let mut places: Vec<(Option<usize>, u16, Tab)> = Vec::new();
        for (r, t) in st.tag.iter().enumerate() {
            if let Some(t) = t.filter(|t| rel(t) == Some(want)) {
                places.push((Some(r), 0, t));
            }
        }
        for &(a, t, _) in &st.mem {
            if let Some(t) = t.filter(|t| rel(t) == Some(want)) {
                places.push((None, a, t));
            }
        }
        let tags: Vec<Tab> = places.iter().map(|e| e.2).collect();
        let (cols, guards) = bytes(g.code, sets, g.objs, &tags, &[]).filter(|c| !c.0.is_empty())?;
        let mut addrs = BTreeSet::new();
        let mut read: Vec<u16> = cols.iter().flatten().filter_map(|x| x.2).collect();
        for row in rows(&cols, want.1 != Ix::Lost)? {
            let mut env = st.env;
            let mut mem: Known = st
                .mem
                .iter()
                .filter_map(|e| Some((e.0, e.2.value()? as u8)))
                .collect();
            for ((r, a, _), e) in places.iter().zip(row) {
                match r {
                    Some(r) => env[*r] = Iv::exact(e.1 as u32),
                    None => {
                        mem.insert(*a, e.1);
                    }
                }
            }
            for &n in &chain[d..chain.len() - 1] {
                run(g.code, g.vars, n, &mut env, &mut mem, g.konst, &mut read);
            }
            let mut st2: FxHashMap<u16, St> = body
                .iter()
                .filter_map(|n| Some((*n, sets.merged.get(n)?.clone())))
                .collect();
            let mut entry = at_p.clone();
            entry.env = env;
            st2.insert(p, entry);
            run(g.code, g.vars, p, &mut env, &mut mem, g.konst, &mut read);
            let heads = [h].into_iter().collect();
            let ivs = crate::scev::Loops::new(g.code, &vars, &heads, &local, &st2, &[p], g.konst)
                .find(&mut read);
            let exact = ivs
                .iter()
                .all(|i| matches!(i.var, Place::Mem(_)) || i.start.value().is_some());
            let t = ivs.first().and_then(|iv| iv.trips).filter(|_| exact)?;
            let vals = |b: u16| -> Option<BTreeSet<u8>> {
                let s0 = *mem.get(&b)?;
                let Some(iv) = ivs.iter().find(|i| i.var == Place::Mem(b)) else {
                    let kept = !body.iter().any(|&n| writes(n, &[b]));
                    return kept.then(|| BTreeSet::from([s0]));
                };
                let steps = (0..t).map(|j| (j * iv.step as u32) as u8);
                let offs: BTreeSet<u8> = steps
                    .flat_map(|j| iv.at.values().chain(&[0]).map(move |&a| a.wrapping_add(j)))
                    .collect();
                Some(offs.into_iter().map(|o| s0.wrapping_add(o)).collect())
            };
            let (lo, hi) = (vals(ptr[0])?, vals(ptr[1])?);
            for &l in &lo {
                for &hb in &hi {
                    let word = u16::from_le_bytes([l, hb]);
                    addrs.extend(ys.iter().map(|&y| word.wrapping_add(y as u16)));
                }
            }
        }
        if addrs.iter().any(|&a| a < 0x200) {
            return None;
        }
        Some((addrs, read.into_iter().collect(), guards))
    })
}
