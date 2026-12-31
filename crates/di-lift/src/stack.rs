//! Stack extent, alias checks and continuation planning.

use super::{analysis, dispatch, func, inst_index, vsa};
use crate::addressing::is_stack_op;
use crate::analysis::{page1_check, Check, Flow, Iv, PAGE1};
use crate::func::H;
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

/// The addresses of the pointer bytes of the `JMP (ind)` at `pc`, and whether its operand is
/// a code cell.
pub(super) fn ind_ptr(img: &[u8; 0x10000], g: &analysis::Graph, pc: u16) -> (Iv, bool) {
    if (1..3).any(|i| g.cells.contains(pc.wrapping_add(i) as usize)) {
        return (g.vector(pc).unwrap_or(Iv::full(2)), true);
    }
    let w = u16::from_le_bytes([
        img[pc.wrapping_add(1) as usize],
        img[pc.wrapping_add(2) as usize],
    ]);
    (dispatch::ind_iv(w), false)
}

/// Marks the accesses a static lift keeps out of the zones (page 1 and the volatile pages):
/// those through a pointer (a zero-page pair or operand cells) that may
/// reach a zone. Each is checked before its instruction (when every such access of the
/// instruction can be), unless its operand names only pages outside the zones (`zfree`).
/// A pointer whose high byte some store sets to a zone's page, or whose store's address set
/// holds a zone's byte, means the device or stack.
pub(super) fn zone_checks(g: &mut analysis::Graph, free: &FxHashMap<u16, Vec<u8>>) {
    let (zones, cells, addr_sets) = (&g.zones, &g.cells, &g.addr_sets);
    let mut meant = FixedBitSet::with_capacity(0x10000);
    for a in g.vars.iter().filter(|(_, vs)| !is_stack_op(vs[0].op)) {
        for ac in a.1.iter().flat_map(|v| &v.acc).filter(|ac| ac.store) {
            let into = |&(lo, hi): &(u32, u32)| lo >> 8 <= ac.val.lo && ac.val.hi < hi >> 8;
            if ac.addr.hi - ac.addr.lo < 0x100 && zones.iter().any(into) {
                meant.insert_range(ac.addr.lo as usize..ac.addr.hi as usize + 1);
            }
        }
    }
    let held = byte_bounds(g, free);
    let in_zone = |page: u32| {
        zones
            .iter()
            .any(|&(lo, hi)| (lo >> 8..hi >> 8).contains(&page))
    };
    // The pages an absolute operand may name: its high byte a constant or a closed cell.
    let pages = |pc: u16| -> Option<Vec<u32>> {
        let a = pc.wrapping_add(2);
        match (cells.contains(a as usize), g.vals.get(&a)) {
            (false, _) => Some(vec![g.img[a as usize] as u32]),
            (true, Some(vs)) if g.closed.contains(a as usize) => {
                Some(vs.iter().map(|&v| v as u32).collect())
            }
            _ => None,
        }
    };
    for (&pc, vs) in g.vars.iter_mut() {
        let operand = (1..3).any(|i| cells.contains(pc.wrapping_add(i) as usize));
        let high = |a: &analysis::Access| match a.ptr {
            Some(p) => !meant.contains_any_in_range(p.hi.lo as usize..p.hi.hi as usize + 1),
            None => {
                let hi = pc.wrapping_add(2);
                operand && !meant.contains(hi as usize) && !in_zone(g.img[hi as usize] as u32)
            }
        };
        let named = if operand { pages(pc) } else { None };
        // A store whose address set holds a zone's byte means the zone.
        let aimed = (addr_sets.get(&(pc, true)))
            .is_some_and(|at| at.iter().any(|&x| in_zone(x as u32 >> 8)));
        for v in vs.iter_mut().filter(|v| !is_stack_op(v.op)) {
            let pointer = |a: &analysis::Access| {
                a.addr.hi - a.addr.lo >= 0x1ff
                    && (a.ptr.is_some() || operand)
                    && high(a)
                    && !a.zone
                    && !(a.store && aimed)
                    && zones.iter().any(|&(lo, hi)| a.addr.meets(lo, hi))
            };
            // An indexed access may cross a page.
            let step = u32::from(analysis::indexed(v.op));
            let clear = |p: u32| (p..=p + step).all(|q| !in_zone(q & 0xff));
            // An address set no page of which, nor the page before (its throw-away read's),
            // is a zone's.
            let set_free = [false, true].iter().any(|&st| {
                v.acc
                    .iter()
                    .any(|a| a.store == st && (a.ptr.is_some() || operand) && !a.dummy)
                    && addr_sets.get(&(pc, st)).is_some_and(|set| {
                        set.iter().all(|&x| {
                            let p = x as u32 >> 8;
                            !in_zone(p) && !in_zone(p.wrapping_sub(1) & 0xff)
                        })
                    })
            });
            let free = set_free
                || match v.acc.iter().find_map(|a| a.ptr) {
                    Some(p) => (p.hi.lo..=p.hi.hi.min(0xff))
                        .all(|b| held[b as usize].is_some_and(|h| (h.lo..=h.hi).all(clear))),
                    None => named
                        .as_ref()
                        .is_some_and(|ps| ps.iter().all(|&p| clear(p))),
                };
            let mut hit = v
                .acc
                .iter()
                .enumerate()
                .filter(|(_, a)| pointer(a))
                .peekable();
            if hit.peek().is_some() && (free || hit.all(|(i, _)| page1_check(v.op, i) != Check::No))
            {
                for a in v.acc.iter_mut().filter(|a| pointer(a)) {
                    (a.zone, a.zfree) = (true, free);
                }
            }
        }
    }
}

/// Per byte, the values it may hold when every store that may write it has an exact address
/// and a value interval narrower than a byte: its entry byte (for a code cell the host's init
/// leaves, its values over init's runs) and the stored values (`None`: unbounded, as for page 1
/// where pushes land and the other variables init leaves, whose words the reach pass takes);
/// for another variable init leaves that the driver head knows, its hull wherever the entries
/// run ([`analysis::Graph::steady`]).
pub(super) fn byte_bounds(g: &analysis::Graph, free: &FxHashMap<u16, Vec<u8>>) -> Vec<Option<Iv>> {
    let mut held: Vec<Option<Iv>> = (0..0x10000)
        .map(|a| match free.get(&(a as u16)) {
            Some(vs) if g.cells.contains(a) => Some(Iv {
                lo: *vs.iter().min()? as u32,
                hi: *vs.iter().max()? as u32,
            }),
            Some(_) => None,
            None => Some(Iv::exact(g.img[a] as u32)),
        })
        .collect();
    held[PAGE1.0 as usize..PAGE1.1 as usize].fill(None);
    let stores = g.vars.values().flatten().flat_map(|v| &v.acc);
    for ac in stores.filter(|a| a.store) {
        if ac.addr.value().is_none() || ac.val.hi - ac.val.lo >= 0xff {
            held[ac.addr.lo as usize..=ac.addr.hi.min(0xffff) as usize].fill(None);
        } else if let Some(h) = held[ac.addr.lo as usize].as_mut() {
            *h = vsa::hull(*h, ac.val);
        }
    }
    for &(a, iv) in &g.steady {
        if free.contains_key(&a) && !g.cells.contains(a as usize) {
            held[a as usize] = Some(iv);
        }
    }
    held
}

/// Whether variant `v` at `pc` has an access other than a push or pull that may reach page 1
/// and cannot be checked at its instruction boundary, or jumps through a fixed page-1 pointer.
pub(super) fn unchecked(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    pc: u16,
    v: &analysis::Var,
) -> bool {
    let mut acc = v.acc.iter().enumerate();
    acc.any(|(i, a)| page1_access(v, i, a, false)) || page1_ind(img, g, pc, v, false).is_some()
}

/// Whether access `i` (`a`) of variant `v`, not a push or pull, may reach page 1 and is
/// `seen` there or cannot be checked at its instruction boundary.
fn page1_access(v: &analysis::Var, i: usize, a: &analysis::Access, seen: bool) -> bool {
    !is_stack_op(v.op) && !a.dummy && a.page1() && (seen || page1_check(v.op, i) == Check::No)
}

/// The pointer interval of variant `v` at `pc` when it jumps through a pointer that may be in
/// page 1, fixed or (when `seen` there) in cells.
fn page1_ind(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    pc: u16,
    v: &analysis::Var,
    seen: bool,
) -> Option<Iv> {
    let (iv, cell) = matches!(v.flow, Flow::JmpInd(_)).then(|| ind_ptr(img, g, pc))?;
    (iv.page1() && (!cell || seen)).then_some(iv)
}

/// Per access of plan `p` other than a push or pull that may reach page 1 and reached it in
/// the facts (`seen`) or cannot be checked: its address interval (narrowed to its guarded
/// range) and node height.
fn unguarded<'a>(
    img: &'a [u8; 0x10000],
    g: &'a analysis::Graph,
    p: &'a func::Plan,
    seen: &'a FxHashMap<u16, (u16, u16)>,
) -> impl Iterator<Item = (Iv, H)> + 'a {
    p.nodes.iter().flat_map(move |(&(pc, h, _), node)| {
        g.vars[&pc].iter().zip(&node.arms).flat_map(move |(v, a)| {
            let hit = seen.contains_key(&pc);
            let acc =
                (a.acc.iter().enumerate()).filter(move |&(i, ac)| page1_access(v, i, ac, hit));
            acc.map(move |(i, ac)| p.narrowed(seen, pc, v.op, i, ac.addr).unwrap_or(ac.addr))
                .chain(page1_ind(img, g, pc, v, hit))
                .map(move |iv| (iv, h))
        })
    })
}

/// The page-1 addresses `[lo, $1FF]` the stack may hold below and at the host's return
/// address when every entry is called at SP `s` (*Stack extent*): from the deepest byte a
/// push or an elided `CALL`'s return address reaches through the plans' call chains, all of
/// page 1 when a plan is recursive or a height unknown, unless the facts give the stack
/// `heights` their runs reach: then from the lowest.
pub(super) fn extent(
    plans: &[func::Plan],
    fidx: &FxHashMap<(u16, u8), u32>,
    g: &analysis::Graph,
    s: u8,
    heights: &[(u16, Vec<i16>)],
) -> Iv {
    struct Cg<'a> {
        plans: &'a [func::Plan],
        fidx: &'a FxHashMap<(u16, u8), u32>,
        ifidx: Vec<u32>,
        g: &'a analysis::Graph,
    }
    fn depth(i: usize, cg: &Cg, memo: &mut [Option<Option<u32>>]) -> Option<u32> {
        if let Some(d) = memo[i] {
            return d;
        }
        memo[i] = Some(None);
        let (plans, fidx, g) = (cg.plans, cg.fidx, cg.g);
        let p = &plans[i];
        let mut d = p.pushed(g).ones().next_back().map_or(0, |x| x as u32 + 1);
        let mut ok = p.nodes.keys().all(|k| k.1 != H::Unknown);
        // A tail call runs its callee at the entry SP, over this function's return address;
        // an instance function at the caller's SP.
        let inline = p
            .tails
            .iter()
            .map(|&(t, _, c)| (fidx[&(t, c)], H::Known(0)))
            .chain(
                p.insts
                    .iter()
                    .map(|(k, c)| (cg.ifidx[c.class as usize], k.1)),
            );
        for (f, h) in inline.collect::<Vec<_>>() {
            match (depth(f as usize, cg, memo), h) {
                (Some(e), H::Known(h)) => d = d.max((-h) as u32 + e),
                _ => ok = false,
            }
        }
        for (&(_, h, _), n) in &p.nodes {
            for a in &n.arms {
                let Some(fs) = a.ctl.called(|f| g.cfg[&f]) else {
                    continue;
                };
                // A `BRK` call pushes three bytes.
                let n = if matches!(a.ctl, func::Ctl::BrkCall { .. }) {
                    3
                } else {
                    2
                };
                for k in fs {
                    match (depth(fidx[&k] as usize, cg, memo), h) {
                        (Some(e), H::Known(h)) => d = d.max((n - h) as u32 + e),
                        _ => ok = false,
                    }
                }
            }
        }
        let r = ok.then_some(d);
        memo[i] = Some(r);
        r
    }
    let mut memo = vec![None; plans.len()];
    let cg = Cg {
        plans,
        fidx,
        ifidx: inst_index(plans),
        g,
    };
    let tops = plans.iter().enumerate().filter(|(_, p)| p.top);
    let d: Option<u32> = tops
        .map(|(i, _)| depth(i, &cg, &mut memo))
        .try_fold(0, |m, d| d.map(|d| m.max(d)));
    let seen = || heights.iter().flat_map(|(_, hs)| hs).min();
    let d = d.or_else(|| seen().map(|&h| h.min(0).unsigned_abs() as u32));
    let top = PAGE1.0 + s as u32 + 1;
    Iv {
        lo: d
            .and_then(|d| top.checked_sub(d))
            .filter(|&lo| lo >= PAGE1.0)
            .unwrap_or(PAGE1.0),
        hi: PAGE1.1 - 1,
    }
}

/// Continuation functions: callees that pull and push back their return address (`above`),
/// whose stack bytes are slots (`promote`), entered only by `JSR` calls, without a bank map.
/// Each call hands one its return address in registers and it holds it in two slots.
pub(super) fn continuations(
    plans: &[func::Plan],
    fidx: &FxHashMap<(u16, u8), u32>,
    promote: &FixedBitSet,
    banked: bool,
) -> FixedBitSet {
    let mut out = FixedBitSet::with_capacity(plans.len());
    if banked {
        return out;
    }
    out.extend(
        (0..plans.len()).filter(|&i| plans[i].above && !plans[i].top && promote.contains(i)),
    );
    for p in plans {
        let other = p.tails.iter().map(|k| (k.0, k.2)).chain(
            p.nodes
                .values()
                .flat_map(|n| &n.arms)
                .filter(|a| !matches!(a.ctl, func::Ctl::Call { .. }))
                .flat_map(|a| a.ctl.called(|_| p.entry[0]).unwrap_or_default()),
        );
        for k in other.collect::<Vec<_>>() {
            if let Some(&i) = fidx.get(&k) {
                out.remove(i as usize);
            }
        }
    }
    out
}

/// The `[lo, hi]` page-1 addresses each store takes that the certified accesses `ran` show in
/// the `stack` of entries called at SP `s`, at bytes the program pushes and none of the host's
/// return address: those bytes are the store's as well as a push's.
pub(super) fn stack_stores<'a>(
    ran: &'a [(u16, bool, Vec<u16>)],
    s: u8,
    stack: Iv,
) -> impl Iterator<Item = (u16, (u16, u16))> + 'a {
    let host = PAGE1.0 as u16 + s as u16 + 1;
    ran.iter().filter(|e| e.1).filter_map(move |(pc, _, at)| {
        let page = || {
            at.iter()
                .copied()
                .filter(|a| (PAGE1.0 as u16..PAGE1.1 as u16).contains(a))
        };
        let (lo, hi) = (page().min()?, page().max()?);
        (hi < host && page().any(|a| a as u32 >= stack.lo)).then_some((*pc, (lo, hi)))
    })
}

/// Slot indices the unguarded page-1 accesses of plan `p` may hit.
pub(super) fn exposed(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    p: &func::Plan,
    seen: &FxHashMap<u16, (u16, u16)>,
) -> FixedBitSet {
    let mut e = FixedBitSet::with_capacity(crate::ir::STACK_LEN);
    for (iv, _) in unguarded(img, g, p, seen) {
        e.insert_range(p.offsets(iv));
    }
    e
}

/// Unguarded page-1 accesses of plan `p` that may hit a stack byte kept out of memory.
pub(super) fn sites(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    p: &func::Plan,
    slots: &FixedBitSet,
    seen: &FxHashMap<u16, (u16, u16)>,
) -> usize {
    unguarded(img, g, p, seen)
        .filter(|&(iv, h)| p.kept(slots, h, iv))
        .count()
}
