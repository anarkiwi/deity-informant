//! Addresses and values written by stores.

use super::address::{index_env, reaching};
use super::cells::cell_values;
use super::objects::Sets;
use super::Store;
use crate::addressing::{address, index_reg, reads, stored_reg, zpy};
use crate::analysis::{absint, operand_bytes, Access, Iv, Var, Vars, TOP_ENV};
use crate::vsa::Code;
use di_pcode::{reg, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;
use std::collections::BTreeSet;

/// A store's addresses and values so far (`None`: unknown).
type Seen = (Option<BTreeSet<u16>>, Option<BTreeSet<u8>>);

/// Every store of `vars`, sorted by instruction and access.
pub(crate) fn stores(code: &Code, vars: &FxHashMap<u16, Vec<Var>>, sets: &Sets) -> Vec<Store> {
    let mut out = Vec::new();
    for (&pc, vs) in vars {
        for v in vs.iter().filter(|v| v.acc.iter().any(|a| a.store)) {
            let t = Template::of(v.op);
            let b = operand_bytes(code.img, code.cells, pc, t.len);
            out.extend(var_stores(code, vars, sets, pc, v, &[b]));
        }
    }
    out.sort_unstable_by_key(|s| (s.pc, s.op, s.ai));
    out
}

/// The stores of variant `v` at `pc` over each choice `bs` of its operand bytes.
fn var_stores(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    pc: u16,
    v: &Var,
    bs: &[[Option<u8>; 2]],
) -> Vec<Store> {
    let base = sets.merged.get(&pc).map_or(TOP_ENV, |s| s.env);
    let t = Template::of(v.op);
    let mut acc = Vec::new();
    let mut found: FxHashMap<usize, Seen> = v
        .acc
        .iter()
        .enumerate()
        .filter(|a| a.1.store)
        .map(|(i, _)| (i, (Some(BTreeSet::new()), Some(BTreeSet::new()))))
        .collect();
    let mut held: FxHashMap<usize, Option<BTreeSet<u8>>> = FxHashMap::default();
    for &b in bs {
        let idx: Option<Vec<(usize, Vec<u8>)>> = [reg::X, reg::Y]
            .into_iter()
            .filter(|&r| {
                reads(v.op, r) && (index_reg(v.op) == Some(r) || address(v.op, b).is_none())
            })
            .map(|r| sets.of(pc, r).map(|s| (r, s)))
            .collect();
        let Some(idx) = idx else {
            for f in found.values_mut() {
                *f = (None, None);
            }
            break;
        };
        let n: usize = idx.iter().map(|e| e.1.len()).product();
        for k in 0..n {
            let mut env = index_env(base, &idx, k);
            acc.clear();
            absint(t.ops(), b, &mut env, &mut acc);
            for (i, a) in acc.iter().enumerate().filter(|a| a.1.store) {
                let (addrs, vals) = found.get_mut(&i).unwrap();
                match (a.addr.value(), addrs.as_mut()) {
                    (Some(x), Some(s)) => {
                        s.insert(x as u16);
                    }
                    _ => *addrs = None,
                }
                let Some(s) = vals.as_mut() else { continue };
                if let Some(x) = a.val.value() {
                    s.insert(x as u8);
                    continue;
                }
                let range = |iv: Iv| {
                    (iv != Iv::full(1)).then(|| (iv.lo..=iv.hi).map(|x| x as u8).collect())
                };
                let from = held.entry(i).or_insert_with(|| match stored_reg(v.op) {
                    Some(r) => reaching(code, vars, sets, pc, r).or_else(|| range(base[r])),
                    None => range(a.val),
                });
                match from {
                    Some(f) => s.extend(f.iter()),
                    None => *vals = None,
                }
            }
        }
    }
    found
        .into_iter()
        .map(|(ai, (addrs, vals))| Store {
            pc,
            op: v.op,
            ai,
            addr: v.acc[ai].addr,
            addrs: addrs.map(|s| s.into_iter().collect()),
            vals,
            deps: Vec::new(),
            pairs: None,
            from: None,
        })
        .collect()
}

/// The address sets of the loads from an operand plus index registers whose index sets are
/// bounded, by `(pc, opcode, access index)`: the address for each value of their index
/// sets, each evaluated exactly (a load through a pointer or a cell operand has none).
pub(crate) fn indexed_loads(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
) -> FxHashMap<(u16, u8, usize), Vec<u16>> {
    let mut out = FxHashMap::default();
    let mut acc = Vec::new();
    for (&pc, vs) in vars {
        let base = sets.merged.get(&pc).map_or(TOP_ENV, |s| s.env);
        for v in vs {
            let t = Template::of(v.op);
            let b = operand_bytes(code.img, code.cells, pc, t.len);
            let loads = |a: &Access| !a.store && !a.dummy && a.ptr.is_none();
            if b[..t.len as usize - 1].iter().any(Option::is_none) || !v.acc.iter().any(loads) {
                continue;
            }
            let r = index_reg(v.op).filter(|_| zpy(v.op, b).is_none());
            let Some((r, xs)) = r.and_then(|r| Some((r, sets.of(pc, r)?))) else {
                continue;
            };
            let mut found: FxHashMap<usize, BTreeSet<u16>> = FxHashMap::default();
            for x in xs {
                let mut env = base;
                env[r] = Iv::exact(x as u32);
                acc.clear();
                absint(t.ops(), b, &mut env, &mut acc);
                for (i, a) in acc.iter().enumerate().filter(|a| loads(a.1)) {
                    if let Some(x) = a.addr.value() {
                        found.entry(i).or_default().insert(x as u16);
                    }
                }
            }
            for (ai, s) in found.into_iter().filter(|e| e.1.len() > 1) {
                out.insert((pc, v.op, ai), s.into_iter().collect());
            }
        }
    }
    out
}

/// The values of the cells ([`cell_values`]) with each store whose address is unknown only
/// through its own operand cells taken at their values: the stores' addresses and the cells'
/// values are found together, from none of those stores writing up to their fixpoint (a store
/// whose operand cells have no values stays unknown). Each round joins what the stores
/// resolved with the cells' values write into those values ([`join_cells`]), so the values
/// only rise in a lattice of finite height and the rounds end, at values that hold of the
/// stores resolved with them.
pub(crate) fn cell_addressed(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    stores: &mut [Store],
) -> FxHashMap<u16, Option<BTreeSet<u8>>> {
    let operand_cells = |s: &Store| {
        let t = Template::of(s.op);
        let b = operand_bytes(code.img, code.cells, s.pc, t.len);
        (0..t.len as usize - 1).any(|j| b[j].is_none())
    };
    let open: Vec<usize> = (0..stores.len())
        .filter(|&i| stores[i].addrs.is_none() && operand_cells(&stores[i]))
        .collect();
    let orig: Vec<Store> = open.iter().map(|&i| stores[i].clone()).collect();
    let rest: Vec<Store> = (0..stores.len())
        .filter(|i| !open.contains(i))
        .map(|i| stores[i].clone())
        .collect();
    let mut cv = cell_values(code, &rest);
    loop {
        for (s0, &i) in orig.iter().zip(&open) {
            stores[i] = resolve(code, vars, sets, s0, &cv).unwrap_or_else(|| s0.clone());
        }
        let new = join_cells(&cv, cell_values(code, stores));
        if new == cv {
            return cv;
        }
        cv = new;
    }
}

/// `a` joined with `b` by cell (one missing holds only its entry byte, which every set
/// holds): sets unite and unknown values absorb.
fn join_cells(
    a: &FxHashMap<u16, Option<BTreeSet<u8>>>,
    mut b: FxHashMap<u16, Option<BTreeSet<u8>>>,
) -> FxHashMap<u16, Option<BTreeSet<u8>>> {
    for (&k, v) in a {
        match (b.entry(k).or_insert_with(|| v.clone()), v) {
            (Some(x), Some(y)) => x.extend(y),
            (x, None) => *x = None,
            (None, _) => {}
        }
    }
    b
}

/// Store `s` with its operand cells taken at their values `cv`, when they all have some.
fn resolve(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    sets: &Sets,
    s: &Store,
    cv: &FxHashMap<u16, Option<BTreeSet<u8>>>,
) -> Option<Store> {
    let v = vars.var(s.pc, s.op)?;
    let t = Template::of(v.op);
    let b = operand_bytes(code.img, code.cells, s.pc, t.len);
    let ran = code.ran.get(&s.pc).filter(|o| o[0] == v.op);
    let choice = |j: usize| -> Option<Vec<Option<u8>>> {
        match b[j] {
            Some(x) => Some(vec![Some(x)]),
            None if j + 1 < t.len as usize && ran.is_some() => Some(vec![ran.map(|o| o[j + 1])]),
            None if j + 1 < t.len as usize => {
                let a = s.pc.wrapping_add(1 + j as u16);
                let vs = match cv.get(&a) {
                    Some(v) => v.clone()?,
                    None if code.free.contains(a as usize) => return None,
                    None => [code.img[a as usize]].into(),
                };
                Some(vs.into_iter().map(Some).collect())
            }
            None => Some(vec![None]),
        }
    };
    let (lo, hi) = (choice(0)?, choice(1)?);
    let bs: Vec<[Option<u8>; 2]> = lo
        .iter()
        .flat_map(|&l| hi.iter().map(move |&h| [l, h]))
        .collect();
    var_stores(code, vars, sets, s.pc, v, &bs)
        .into_iter()
        .find(|x| x.ai == s.ai)
        .filter(|x| x.addrs.is_some())
}

/// The bytes a store of `stores` with known addresses may write, those the facts saw written
/// or the certified runs' stores reach and the volatile bytes. A store of unknown address is
/// checked against every byte the lift takes as constant (`codechk`), tables included.
pub(super) fn written(code: &Code, stores: &[Store]) -> FixedBitSet {
    let mut w = code.observed.clone();
    w.grow(0x10000);
    w.union_with(&code.dev);
    w.union_with(&code.ran_stored);
    for a in stores.iter().filter_map(|s| s.addrs.as_ref()) {
        a.iter().for_each(|&x| w.insert(x as usize));
    }
    w
}
