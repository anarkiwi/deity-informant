//! Reading related table columns at compatible indices.

use super::address::load_addr;
use super::objects::{Objects, Sets};
use super::Guard;
use crate::analysis::Iv;
use crate::vsa::{Code, Ix, Tab, NOREG};
use fixedbitset::FixedBitSet;
use std::collections::BTreeSet;

/// Per index value (`None`: not indexed, one byte) the byte a tag stands for, and its address
/// (`None`: a constant).
pub(super) type Bytes = Vec<Byte>;

/// One entry of [`Bytes`]: index value, byte, address.
pub(super) type Byte = (Option<u8>, u8, Option<u16>);

/// Whether tags `ts` are indexed by one value: one register, still its value or one group.
pub(super) fn joint(ts: &[Tab]) -> bool {
    let ix = |t: &Tab| match *t {
        Tab::T { reg, ix, .. } if reg != NOREG && ix != Ix::Lost => Some((reg, ix.rel())),
        _ => None,
    };
    ts.len() > 1 && ts.iter().all(|t| ix(t).is_some() && ix(t) == ix(&ts[0]))
}

/// The table base a tag reads at index 0.
pub(super) fn base(code: &Code, t: Tab) -> Option<u16> {
    match t {
        Tab::T { pc, op, reg, .. } => load_addr(code, pc, op, reg, 0),
        _ => None,
    }
}

/// The loads a tag may have been read by: its own, or for bytes different loads of one table
/// read ([`Ix::Mrg`]) each load of that table whose byte an instruction of the class carries
/// the index of.
fn loads_of(code: &Code, sets: &Sets, t: Tab) -> Vec<u16> {
    let Tab::T { pc, op, reg, ix } = t else {
        return Vec::new();
    };
    let Ix::Mrg(g) = ix else {
        return vec![pc];
    };
    let at = base(code, t);
    let members = (code.classes.iter())
        .filter(|e| *e.1 == g)
        .map(|e| *e.0)
        .chain([g])
        .filter(|&m| (m & 3) as u8 == reg);
    let mut out: BTreeSet<u16> = BTreeSet::new();
    for w in members.map(|m| (m >> 2) as u16) {
        for st in sets.states.get(&w).into_iter().flatten() {
            out.extend(st.tags().filter_map(|t| match *t {
                Tab::T {
                    pc: l,
                    op: o,
                    reg: r,
                    ix: Ix::Live,
                } if (o, r) == (op, reg) && base(code, *t) == at => Some(l),
                _ => None,
            }));
        }
    }
    out.into_iter().collect()
}

/// The bytes tags `ts` stand for, per index value inside their tables' extent
/// ([`Objects::valid`], ending at the first of `stops` too): tags indexed by one value (the
/// same register and group) are columns of one table and pair up value by value, others are
/// read alone. Index guards keep each load inside the extent where the index values every
/// tag of its group reads with reach past it.
pub(super) fn bytes(
    code: &Code,
    sets: &Sets,
    objs: &Objects,
    ts: &[Tab],
    stops: &[u32],
) -> Option<(Vec<Bytes>, Vec<Guard>)> {
    let mut out = Vec::new();
    let mut guards = Vec::new();
    let groups: Vec<&[Tab]> = if joint(ts) {
        vec![ts]
    } else {
        ts.chunks(1).collect()
    };
    let mut per: Vec<Bytes> = Vec::new();
    for g in groups {
        let mut xs: Option<BTreeSet<u8>> = None;
        let mut bases = Vec::new();
        let idx = |pc: u16, reg: u8| {
            let r = reg as usize;
            (sets.of(pc, r).or_else(|| sets.held(code, pc, r))).unwrap_or_else(|| sets.any(pc, r))
        };
        let tag_idx = |t: Tab, reg: u8| -> BTreeSet<u8> {
            (loads_of(code, sets, t).into_iter())
                .flat_map(|l| idx(l, reg))
                .collect()
        };
        for t in g {
            match *t {
                Tab::K(_) => {}
                Tab::Any => return None,
                Tab::T { reg, .. } => {
                    bases.push(base(code, *t)?);
                    if reg != NOREG {
                        let v = tag_idx(*t, reg);
                        xs = Some(match xs {
                            None => v,
                            Some(o) => o.intersection(&v).copied().collect(),
                        });
                    }
                }
            }
        }
        let xs: Vec<Option<u8>> = match xs {
            None => vec![None],
            Some(v) => {
                let v: Vec<u8> = v.into_iter().collect();
                let (n, ext) = objs.valid(&bases, &v, stops);
                if n == 0 {
                    return None;
                }
                // Columns the run facts saw read past the extent they share are no columns:
                // each is read alone.
                let past = |b: &u16| {
                    objs.reach
                        .get(b)
                        .is_some_and(|&r| r > *b as u32 + v[n - 1] as u32 + 1)
                };
                if g.len() > 1 && bases.iter().any(past) {
                    for t in g {
                        let (b, gs) = bytes(code, sets, objs, std::slice::from_ref(t), stops)?;
                        per.extend(b);
                        guards.extend(gs);
                    }
                    continue;
                }
                let ok = Iv {
                    lo: v[0] as u32,
                    hi: v[n - 1] as u32,
                };
                // An index value one load reads with that another of the group never does
                // pairs with nothing: only one all of them read past the extent is guarded.
                for t in g.iter().filter(|_| n < v.len()) {
                    if let Tab::T { reg, .. } = *t {
                        for pc in loads_of(code, sets, *t) {
                            if idx(pc, reg)
                                .iter()
                                .any(|&x| !(ok.lo..=ok.hi).contains(&(x as u32)))
                            {
                                guards.push(Guard {
                                    pc,
                                    reg,
                                    ok,
                                    ext: ext.unwrap(),
                                });
                            }
                        }
                    }
                }
                v[..n].iter().map(|&x| Some(x)).collect()
            }
        };
        for t in g {
            per.push(match *t {
                Tab::K(k) => vec![(None, k, None)],
                Tab::Any => return None,
                Tab::T { pc, op, reg, .. } => xs
                    .iter()
                    .map(|&x| {
                        let a = load_addr(code, pc, op, reg, x.unwrap_or(0))?;
                        Some((x, code.img[a as usize], Some(a)))
                    })
                    .collect::<Option<Bytes>>()?,
            });
        }
    }
    out.extend(per);
    Some((out, guards))
}

/// Targets, the bytes they were read from, the guards and `(low byte address, target)` of the
/// targets read from tables.
pub(super) type Found = (
    BTreeSet<u16>,
    BTreeSet<u16>,
    Vec<Guard>,
    BTreeSet<(u16, u16)>,
);

/// The byte pairs of the per index value bytes `l`, `h`: value by value when `joint`, else
/// each with each.
pub(super) fn pairs<'b>(l: &'b Bytes, h: &'b Bytes, joint: bool) -> Vec<(&'b Byte, &'b Byte)> {
    l.iter()
        .flat_map(|x| {
            h.iter()
                .filter(move |y| !joint || y.0 == x.0)
                .map(move |y| (x, y))
        })
        .collect()
}

/// The rows of the per index value bytes `cols` ([`bytes`]), a column of one byte in each:
/// where `one` value indexes every indexed column, a row per value all of them hold, as
/// columns read alone end at extents of their own; else a row per entry of the only column of
/// several bytes. None where two columns of unrelated indexes have several, or no row is left.
pub(super) fn rows(cols: &[Bytes], one: bool) -> Option<Vec<Vec<&Byte>>> {
    let single = |c: &Bytes| c.len() == 1 && (!one || c[0].0.is_none());
    let many: Vec<&Bytes> = cols.iter().filter(|c| !single(c)).collect();
    if !one && many.len() > 1 {
        return None;
    }
    let xs = match many.iter().min_by_key(|c| c.len()) {
        None => vec![None],
        Some(c) => c.iter().map(|e| e.0).collect(),
    };
    let rows: Vec<Vec<&Byte>> = xs
        .into_iter()
        .filter_map(|x| {
            cols.iter()
                .map(|c| match single(c) {
                    true => c.first(),
                    false => Some(&c[c.binary_search_by_key(&x, |e| e.0).ok()?]),
                })
                .collect()
        })
        .collect();
    (!rows.is_empty()).then_some(rows)
}

/// The bytes of the pair `lo`, `hi` ([`bytes`]); for a transfer to their words plus `to`, a
/// table they index ends at the first target those words give past its first byte: what it
/// goes to is code.
pub(super) fn word_bytes(
    code: &Code,
    sets: &Sets,
    objs: &Objects,
    lo: Tab,
    hi: Tab,
    to: Option<u16>,
) -> Option<(Vec<Bytes>, Vec<Guard>)> {
    let b = bytes(code, sets, objs, &[lo, hi], &[])?;
    let Some(d) = to else { return Some(b) };
    let [l, h] = &b.0[..] else { return None };
    let mut stops: Vec<u32> = pairs(l, h, joint(&[lo, hi]))
        .iter()
        .map(|(x, y)| u16::from_le_bytes([x.1, y.1]).wrapping_add(d) as u32)
        .collect();
    stops.sort_unstable();
    stops.dedup();
    bytes(code, sets, objs, &[lo, hi], &stops)
}

/// The words of the byte pair `lo`, `hi` (see the module documentation), when every byte
/// read is one no store writes; `to` as in [`word_bytes`].
pub(super) fn pair(
    code: &Code,
    sets: &Sets,
    objs: &Objects,
    w: &FixedBitSet,
    (lo, hi): (Tab, Tab),
    to: Option<u16>,
) -> Option<Found> {
    let (b, guards) = word_bytes(code, sets, objs, lo, hi, to)?;
    let [l, h] = &b[..] else { return None };
    let joint = joint(&[lo, hi]);
    if !joint && l.len() > 1 && h.len() > 1 {
        return None;
    }
    let pairs = pairs(l, h, joint);
    let read: BTreeSet<u16> = pairs
        .iter()
        .flat_map(|(x, y)| [x.2, y.2])
        .flatten()
        .collect();
    if read.iter().any(|&a| w.contains(a as usize)) {
        return None;
    }
    let t = pairs
        .iter()
        .map(|(x, y)| u16::from_le_bytes([x.1, y.1]))
        .collect();
    let origin = pairs
        .iter()
        .filter_map(|(x, y)| Some((x.2?, u16::from_le_bytes([x.1, y.1]))))
        .collect();
    Some((t, read, guards, origin))
}
#[cfg(test)]
mod tests {
    use super::*;

    /// A column holding, per index value of `xs`, that value plus `k`.
    fn column(xs: std::ops::Range<u8>, k: u8) -> Bytes {
        xs.map(|x| (Some(x), x + k, Some(x as u16))).collect()
    }

    fn values(cols: &[Bytes], one: bool) -> Option<Vec<Vec<u8>>> {
        let row = |r: Vec<&Byte>| r.iter().map(|e| e.1).collect();
        Some(rows(cols, one)?.into_iter().map(row).collect())
    }

    #[test]
    fn columns_of_one_index_pair_by_its_value() {
        let k = vec![(None, 7, None)];
        let cols = [column(0..4, 10), column(2..6, 20), k.clone()];
        let want = vec![vec![12, 22, 7], vec![13, 23, 7]];
        assert_eq!(values(&cols, true), Some(want));
        let apart = [column(0..1, 10), column(1..3, 20)];
        assert_eq!(values(&apart, true), None);
        assert_eq!(values(&[k.clone(), k], true), Some(vec![vec![7, 7]]));
    }

    #[test]
    fn columns_of_unrelated_indexes_do_not_pair() {
        assert_eq!(values(&[column(0..2, 10), column(0..2, 20)], false), None);
        let one = [column(3..4, 10), column(0..2, 20)];
        assert_eq!(values(&one, false), Some(vec![vec![13, 20], vec![13, 21]]));
    }
}
