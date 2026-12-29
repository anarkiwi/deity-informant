//! Resolution of computed transfers and their selectors.

use super::address::{operand_len, pointer};
use super::objects::{Objects, Sets};
use super::stores::written;
use super::tables::{bytes, pair, rows, word_bytes, Found};
use super::{of, Guard, Jump, Store};
use crate::analysis::{Flow, Iv, Tg, Var};
use crate::vsa::{Code, Ix, Key, St, Tab, NOGRP, NOREG};
use crate::why::{Extent, Of};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;
use std::collections::BTreeSet;

/// What a computed transfer switches on: an index register still holding the index; the byte
/// of the loaded program at `base` plus register `reg` ([`NOREG`]: none) it was read from,
/// read again (its addresses within `[lo, hi]`); or the value index register `r` held before
/// the instruction at `pc` wrote it, carried in a register of the function ([`crate::carry`]).
#[derive(Clone, Copy, PartialEq, Eq, Debug, Hash, PartialOrd, Ord)]
pub enum Index {
    Reg(u8),
    Byte {
        base: u16,
        reg: u8,
        lo: u32,
        hi: u32,
    },
    Carry(u16, u8),
}

/// The index two contexts of a transfer agree on: the same, or the same byte at addresses
/// within either's.
fn meet_ix(a: Index, b: Index) -> Option<Index> {
    match (a, b) {
        _ if a == b => Some(a),
        (
            Index::Byte { base, reg, lo, hi },
            Index::Byte {
                base: c,
                reg: r,
                lo: l,
                hi: h,
            },
        ) if (base, reg) == (c, r) => Some(Index::Byte {
            base,
            reg,
            lo: lo.min(l),
            hi: hi.max(h),
        }),
        _ => None,
    }
}

/// A transfer's selector: its [`Index`] and, per index value, the target, when every byte its
/// target is made of is a constant or a column of one table indexed by that value.
pub type Selector = (Index, Vec<(u8, u16)>);

/// The [`Index`] tags `ts` are read with in state `st`: the one register and index relation
/// every table tag shares (still the register's value, a byte read again, or one group), none
/// when no tag is indexed.
fn index_of(ts: &[Tab], st: &St) -> Option<Index> {
    let mut one = None;
    for t in ts {
        match *t {
            Tab::K(_) | Tab::T { reg: NOREG, .. } => {}
            Tab::T { reg, ix, .. } => {
                let ix = ix.rel();
                if one.replace((reg, ix)).is_some_and(|o| o != (reg, ix)) {
                    return None;
                }
            }
            Tab::Any => return None,
        }
    }
    match one? {
        (r, Ix::Live) => Some(Index::Reg(r)),
        (_, Ix::Byte(base, reg, _)) => {
            let i = match reg {
                NOREG => Iv::exact(0),
                r => st.env[r as usize],
            };
            Some(Index::Byte {
                base,
                reg,
                lo: base as u32 + i.lo,
                hi: base as u32 + i.hi,
            })
        }
        (_, Ix::Grp(g)) if g != NOGRP => Some(Index::Carry((g >> 2) as u16, (g & 3) as u8)),
        _ => None,
    }
}

/// The [`Selector`] of a transfer to `word` of the bytes tagged `ts` (`to` as in
/// [`word_bytes`] for a pair), when every byte read is one no store writes and each index
/// value selects one target.
fn selector(
    code: &Code,
    sets: &Sets,
    objs: &Objects,
    w: &FixedBitSet,
    (ts, to, st): (&[Tab], Option<u16>, &St),
    word: impl Fn(&[u8]) -> u16,
) -> Option<Selector> {
    let ix = index_of(ts, st)?;
    let (b, _) = match ts {
        &[lo, hi] => word_bytes(code, sets, objs, lo, hi, to)?,
        _ => bytes(code, sets, objs, ts, &[])?,
    };
    if b.iter()
        .flatten()
        .any(|x| x.2.is_some_and(|a| w.contains(a as usize)))
    {
        return None;
    }
    let mut out = rows(&b, true)?
        .into_iter()
        .map(|row| {
            let x = row.iter().find_map(|e| e.0)?;
            Some((x, word(&row.iter().map(|e| e.1).collect::<Vec<_>>())))
        })
        .collect::<Option<Vec<_>>>()?;
    out.sort_unstable();
    out.dedup();
    out.windows(2)
        .all(|p| p[0].0 != p[1].0)
        .then_some((ix, out))
}

/// The selectors two contexts of one jump agree on: the same index, and one target per
/// index value.
pub(crate) fn meet_sel(a: Option<Selector>, b: Option<Selector>) -> Option<Selector> {
    let ((r, mut x), (q, y)) = (a?, b?);
    let r = meet_ix(r, q)?;
    x.extend(y);
    x.sort_unstable();
    x.dedup();
    x.windows(2).all(|w| w[0].0 != w[1].0).then_some((r, x))
}

/// The words the `BRK` vector `$FFFE`/`$FFFF` may hold when `BRK` runs: of a byte stores
/// with known addresses write, the values they store (a vector the program sets before it
/// runs `BRK`; any other deopts at the `BRK`), else its constant byte; none when a store of
/// unknown address or values may write it.
fn vector(code: &Code, stores: &[Store]) -> Option<Found> {
    let mut read = BTreeSet::new();
    let byte = |a: u16, read: &mut BTreeSet<u16>| -> Option<BTreeSet<u8>> {
        let mut out = BTreeSet::new();
        for s in stores
            .iter()
            .filter(|s| s.addr.meets(a as u32, a as u32 + 1))
        {
            match (&s.addrs, &s.vals) {
                (Some(x), Some(v)) if x.contains(&a) => out.extend(v),
                (Some(_), _) => {}
                _ => return None,
            }
        }
        if out.is_empty() {
            if code.free.contains(a as usize) {
                return None;
            }
            read.insert(a);
            out.insert(code.img[a as usize]);
        }
        Some(out)
    };
    let (lo, hi) = (byte(0xfffe, &mut read)?, byte(0xffff, &mut read)?);
    let targets = lo
        .iter()
        .flat_map(|&l| hi.iter().map(move |&h| u16::from_le_bytes([l, h])))
        .collect();
    Some((targets, read, Vec::new(), BTreeSet::new()))
}

/// Per computed transfer resolved or failed in some state of `state`, its resolution; an
/// `RTS`/`RTI` returning through its caller's address in every state is absent. A `JMP`/`JSR`
/// through cell operands goes to the words its operand bytes hold where they are tagged on
/// every path, else to every combination of the values of its cells (`cell_values`), when
/// each is known.
pub(crate) fn jumps(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    state: &FxHashMap<Key, St>,
    sets: &Sets,
    objs: &Objects,
    stores: &[Store],
    cellvals: &FxHashMap<u16, Option<BTreeSet<u8>>>,
) -> (FxHashMap<u16, Jump>, FxHashMap<u16, Selector>) {
    let w = written(code, stores);
    let mut span = (u16::MAX, 0u16);
    for (&pc, vs) in vars {
        for v in vs {
            let end = pc.wrapping_add(Template::of(v.op).len as u16 - 1);
            span = (span.0.min(pc), span.1.max(end));
        }
    }
    let constant = |a: u16| !w.contains(a as usize) && (span.0..=span.1).contains(&a);
    // An `RTS` at its function's entry depth in a call returning to `cx` whose return
    // address bytes are not those the `JSR` pushed: inline arguments it returns past.
    let past = |cx: u32, st: &St| {
        let Ok(r) = u16::try_from(cx) else {
            return false;
        };
        let [lo, hi] = r.wrapping_sub(1).to_le_bytes();
        st.depth == Some(0)
            && st.above.iter().all(Option::is_some)
            && st.above != [Some(Tab::K(lo)), Some(Tab::K(hi))]
    };
    // Per site: `Some(Some(_))` jumps, `Some(None)` returns, `None` failed.
    let mut res: FxHashMap<u16, Option<Option<Found>>> = FxHashMap::default();
    let mut sels: FxHashMap<u16, Option<Selector>> = FxHashMap::default();
    let mut keys: Vec<&Key> = state.keys().collect();
    keys.sort_unstable();
    for key in keys {
        let (pc, st) = (key.0, &state[key]);
        let tag = |a: u16| st.mem.iter().find(|e| e.0 == a).and_then(|e| e.1);
        let opnd = |a: u16| {
            if code.cells.contains(a as usize) {
                tag(a)
            } else {
                Some(Tab::K(code.img[a as usize]))
            }
        };
        for v in &vars[&pc] {
            let le = |b: &[u8]| u16::from_le_bytes([b[0], b[1]]);
            let sel = |ts: &[Option<Tab>], to: u16, word: &dyn Fn(&[u8]) -> u16| {
                let ts: Vec<Tab> = ts.iter().copied().collect::<Option<_>>()?;
                selector(code, sets, objs, &w, (&ts, Some(to), st), word)
            };
            let sel = match v.flow {
                Flow::JmpInd(_) => {
                    pointer(code, pc).and_then(|(lo, hi)| sel(&[tag(lo), tag(hi)], 0, &le))
                }
                Flow::Br { t: Tg::Calc(_), f } => sel(&[opnd(pc.wrapping_add(1))], 0, &|b| {
                    f.wrapping_add(b[0] as i8 as u16)
                }),
                ref f if operand_len(f) == 2 => sel(
                    &[opnd(pc.wrapping_add(1)), opnd(pc.wrapping_add(2))],
                    0,
                    &le,
                ),
                Flow::Rts(_) => match st.push {
                    [Some(l), Some(h), _] => {
                        sel(&[Some(l), Some(h)], 1, &|b| le(b).wrapping_add(1))
                    }
                    _ => None,
                },
                Flow::Rti(_) => match st.push {
                    [Some(_), Some(l), Some(h)] => sel(&[Some(l), Some(h)], 0, &le),
                    _ => None,
                },
                _ => None,
            };
            let e = sels.entry(pc).or_insert_with(|| sel.clone());
            *e = meet_sel(e.take(), sel);
            let r = match v.flow {
                Flow::JmpInd(_) => {
                    pointer(code, pc).and_then(|(lo, hi)| match (tag(lo), tag(hi)) {
                        (Some(l), Some(h)) => pair(code, sets, objs, &w, (l, h), Some(0)).map(Some),
                        _ if constant(lo) && constant(hi) => Some(Some((
                            BTreeSet::from([u16::from_le_bytes([
                                code.img[lo as usize],
                                code.img[hi as usize],
                            ])]),
                            BTreeSet::from([lo, hi]),
                            Vec::new(),
                            BTreeSet::new(),
                        ))),
                        _ => None,
                    })
                }
                Flow::Br { t: Tg::Calc(_), f } => opnd(pc.wrapping_add(1)).and_then(|t| {
                    let (b, g) = bytes(code, sets, objs, &[t], &[])?;
                    let read: BTreeSet<u16> = b[0].iter().filter_map(|x| x.2).collect();
                    if read.iter().any(|&a| w.contains(a as usize)) {
                        return None;
                    }
                    let to = b[0].iter().map(|x| f.wrapping_add(x.1 as i8 as u16));
                    let origin = b[0]
                        .iter()
                        .filter_map(|x| Some((x.2?, f.wrapping_add(x.1 as i8 as u16))))
                        .collect();
                    Some(Some((to.collect(), read, of(g, Of::Branch), origin)))
                }),
                ref f if operand_len(f) == 2 => {
                    let (lo, hi) = (pc.wrapping_add(1), pc.wrapping_add(2));
                    match (opnd(lo), opnd(hi)) {
                        (Some(l), Some(h)) => pair(code, sets, objs, &w, (l, h), Some(0)).map(Some),
                        _ => None,
                    }
                }
                Flow::Rts(_) => match st.push {
                    [None, None, _] if past(key.1, st) => match st.above {
                        [Some(l), Some(h)] => {
                            pair(code, sets, objs, &w, (l, h), Some(1)).map(|(t, b, g, o)| {
                                let o =
                                    o.into_iter().map(|(a, x)| (a, x.wrapping_add(1))).collect();
                                Some((t.into_iter().map(|x| x.wrapping_add(1)).collect(), b, g, o))
                            })
                        }
                        _ => None,
                    },
                    [None, None, _] => Some(None),
                    [Some(l), Some(h), _] => {
                        pair(code, sets, objs, &w, (l, h), Some(1)).map(|(t, b, g, o)| {
                            let o = o.into_iter().map(|(a, x)| (a, x.wrapping_add(1))).collect();
                            Some((t.into_iter().map(|x| x.wrapping_add(1)).collect(), b, g, o))
                        })
                    }
                    _ => None,
                },
                Flow::Brk(_) => vector(code, stores).map(Some),
                Flow::Rti(_) => match st.push {
                    [None, None, None] => Some(None),
                    [Some(_), Some(l), Some(h)] => {
                        pair(code, sets, objs, &w, (l, h), Some(0)).map(Some)
                    }
                    _ => None,
                },
                _ => continue,
            };
            let e = res.entry(pc).or_insert_with(|| r.clone());
            *e = match (e.take(), r) {
                (Some(Some(mut a)), Some(Some(b))) => {
                    a.0.extend(b.0);
                    a.1.extend(b.1);
                    a.2.extend(b.2);
                    a.3.extend(b.3);
                    Some(Some(a))
                }
                (Some(None), Some(None)) => Some(None),
                _ => None,
            };
        }
    }
    // A `JMP`/`JSR` or branch whose operand cells are not tagged on every path: their value
    // sets.
    let vals = |a: u16| -> Option<BTreeSet<u8>> {
        if code.cells.contains(a as usize) {
            cellvals.get(&a).cloned().flatten()
        } else {
            Some(BTreeSet::from([code.img[a as usize]]))
        }
    };
    for (&pc, r) in res.iter_mut().filter(|(_, r)| r.is_none()) {
        let fall = vars[&pc].iter().find_map(|v| match v.flow {
            Flow::Br { t: Tg::Calc(_), f } => Some(f),
            _ => None,
        });
        if let (Some(f), Some(o)) = (fall, vals(pc.wrapping_add(1))) {
            let t = o.iter().map(|&x| f.wrapping_add(x as i8 as u16)).collect();
            *r = Some(Some((t, BTreeSet::new(), Vec::new(), BTreeSet::new())));
            continue;
        }
        if !vars[&pc].iter().any(|v| operand_len(&v.flow) == 2) {
            continue;
        }
        if let (Some(l), Some(h)) = (vals(pc.wrapping_add(1)), vals(pc.wrapping_add(2))) {
            let t = l
                .iter()
                .flat_map(|&x| h.iter().map(move |&y| u16::from_le_bytes([x, y])))
                .collect();
            *r = Some(Some((t, BTreeSet::new(), Vec::new(), BTreeSet::new())));
        }
    }
    let sels: FxHashMap<u16, Selector> = sels
        .into_iter()
        .filter(|(pc, _)| matches!(res.get(pc), Some(Some(Some(_)))))
        .filter_map(|(pc, x)| Some((pc, x?)))
        .collect();
    let jumps = res
        .into_iter()
        .filter_map(|(pc, r)| match r {
            Some(Some((t, b, g, o))) => Some((
                pc,
                Jump::Targets(
                    t.into_iter().collect(),
                    b.into_iter().collect(),
                    (g.into_iter())
                        .map(|x| match x.ext.of {
                            Of::Data => Guard {
                                ext: Extent {
                                    of: Of::Jump,
                                    ..x.ext
                                },
                                ..x
                            },
                            _ => x,
                        })
                        .collect(),
                    o.into_iter().collect(),
                ),
            )),
            Some(None) => None,
            None => Some((pc, Jump::Fail)),
        })
        .collect();
    (jumps, sels)
}
