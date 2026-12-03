//! Whole-program lifting of 6502/6510 code to optimized, executable P-Code.
//!
//! [`lift`] takes the entry-state memory image, entry points, volatile address ranges and
//! [`Facts`] from running the program, and returns a [`Program`]: functions of basic blocks
//! of P-Code in which code bytes the program writes are memory reads, `JSR`/`RTS` pairs that
//! provably balance are `CALL`/`RETURN`, cycles are counted in a register, and every
//! assumption is guarded by a deopt to the reference interpreter. [`Runner`] executes one.

pub mod analysis;
pub mod bank;
pub mod carry;
pub mod cover;
pub mod dev;
pub mod dispatch;
pub mod emit;
pub mod exec;
pub mod func;
pub mod inst;
pub mod ir;
pub mod jit;
pub mod known;
pub mod lanes;
pub mod objects;
pub mod once;
pub mod opt;
pub mod par;
pub mod pcells;
pub mod pdefs;
pub mod prof;
pub mod ptr;
pub mod scev;
pub mod tables;
pub mod vsa;
pub mod walks;
pub mod why;
pub mod wide;
pub mod word;

pub use analysis::{Entry, Facts};
pub use bank::{Back, BankMap, Banked};
pub use exec::{Backend, Exec, Outcome, Runner};
pub use ir::{Block, Function, LOp, Program, Stats};
pub use jit::Jit;

use analysis::{discover, is_stack_op, page1_check, Check, Flow, Iv};
use fixedbitset::FixedBitSet;
use func::H;
use rayon::prelude::*;
use rustc_hash::{FxHashMap, FxHashSet};

/// Lift options.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Opts {
    /// Optimize (otherwise the emitted P-Code as is).
    pub optimize: bool,
    /// Count cycles: `CY`, cycle-budget checks, volatile accesses at their cycle.
    pub cycles: bool,
    /// The SP every entry is called at (after its return address), as a calling convention
    /// rather than an observation: outermost plans are specialized to it, pointer windows keep
    /// pointers out of the volatile pages too, and while the stack is private only a store
    /// that may hit the stack bytes the program can hold is checked, against those bytes
    /// (*Stack extent*).
    pub entry_sp: Option<u8>,
    /// The volatile addresses whose reads have effects (none: every volatile address): a
    /// throw-away read that may reach none of them is not made.
    pub sensitive: Option<Vec<u16>>,
    /// The `[lo, hi)` the program was loaded to: tables end at its end at the latest
    /// (*Static proofs*, *Table extents*).
    pub loaded: Option<(u32, u32)>,
    /// Lift copies of one routine that differ only in their operands as one function taking
    /// the copy's index ([`inst`]); without facts and a bank map only.
    pub fold: bool,
    /// The variables the host's init leaves (`(address, values over its runs)`, one per run in
    /// run order): bytes the image holds one run's values of, whose values the lift does not
    /// take (*Init*).
    pub free: Vec<(u16, Vec<u8>)>,
    /// Operand pairs of `free` one pointer variable holds: `(lo, g, delta)`, the pair at `lo`
    /// holding the pair at `g` plus `delta` (`deity_informant.postinit`). Play reads `g`.
    pub alias: Vec<(u16, u16, u16)>,
    /// Bytes the host's init stored that hold one value after it on every run, the image's:
    /// data the program has past its image, as the bytes of `free` are (*Init*).
    pub held: Vec<u16>,
    /// Each entry runs once, from `img` (a host's init): a store into code makes cells only of
    /// the instructions that may run after it in the same call, and needs no code check of the
    /// others, which ran or never run (*Init*).
    pub once: bool,
    /// What the volatile addresses answer ([`dev`]).
    pub devices: dev::Devices,
    /// Runs `[lo, hi)` of bytes past the program the host holds as data besides those the
    /// lift's stores write (another lift's stores, a host's init's): a pointer object's loads
    /// may read them ([`objects`]).
    pub holds: Vec<(u32, u32)>,
    /// The host checks the entries' declared `A`, `X` and `Y` values before each call: the
    /// analysis takes them, and no entry guard tests them.
    pub checked: bool,
    /// Bytes of `free` and every value each may hold after the host's init: its entry byte
    /// and the values of the init's stores that may write it, each of known addresses and
    /// values.
    pub known: Vec<(u16, Vec<u8>)>,
    /// The host calls the entries in a loop after its init, which leaves these values in
    /// these bytes whatever the data (`Program::exit` of its lift): each entry starts from the
    /// driver head ([`vsa`]).
    pub driven: Option<Vec<(u16, Vec<u8>)>>,
    /// The entries are lifted from start states, apart from the prologue that left them: their
    /// pointers from a state's data stay in its data block ([`objects`]).
    pub started: bool,
    /// An access the memory map bounds ([`objects::Objs::machine`]) whose address lies outside
    /// its object reads 0 (a load) or does nothing (a store) instead of deopting: each keeps
    /// its own check, and no check at a pointer's definition stands for it (*Machine model*).
    pub overrun_zero: bool,
    /// With [`Opts::overrun_zero`], a load past a run of its object reads the last entry of the
    /// run below it instead of 0 (the same field of its last record, for a table of records), and
    /// each table an indexed load reads is its own object ([`tables`]).
    pub overrun_last: bool,
    /// Per byte of `free`, its values in the start states, in state order: what a pointer cell holds at an entry ([`pcells`]; empty: `free`'s).
    pub played: Vec<(u16, Vec<u8>)>,
    /// The instruction starts the run facts show ran: any other is lifted as none, a path
    /// to it a deopt ([`why::Kind::Unrun`]); none: every reached instruction is lifted.
    pub ran: Option<Vec<u16>>,
    /// With [`Opts::ran`], the transfers the run facts record: a branch arm none records is
    /// a deopt ([`why::Kind::Unrun`]).
    pub ran_edges: Vec<(u16, u16)>,
    /// With [`Opts::ran`], per access site `(pc, store)` the addresses it reached in the
    /// certified runs: each access of the instruction takes those inside its interval as its
    /// proven bound.
    pub ran_accesses: Vec<(u16, bool, Vec<u16>)>,
}

impl Default for Opts {
    fn default() -> Self {
        Opts {
            optimize: true,
            cycles: false,
            entry_sp: None,
            sensitive: None,
            loaded: None,
            fold: false,
            free: Vec::new(),
            alias: Vec::new(),
            held: Vec::new(),
            once: false,
            devices: dev::Devices::default(),
            holds: Vec::new(),
            checked: false,
            known: Vec::new(),
            driven: None,
            started: false,
            overrun_zero: false,
            overrun_last: false,
            played: Vec::new(),
            ran: None,
            ran_edges: Vec::new(),
            ran_accesses: Vec::new(),
        }
    }
}

/// Lift `entries` of the program in `img` (the memory every entry starts from).
pub fn lift(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
) -> Program {
    lift_with(img, entries, volatile, facts, Opts::default())
}

/// The plan index of each instance function by class.
fn inst_index(plans: &[func::Plan]) -> Vec<u32> {
    let mut out: Vec<(u32, u32)> = plans
        .iter()
        .enumerate()
        .filter_map(|(i, p)| p.inst.as_ref().map(|x| (x.class, i as u32)))
        .collect();
    out.sort_unstable();
    out.into_iter().map(|x| x.1).collect()
}

/// Function indices reachable from each function through one or more calls.
fn recursive(callees: &[Vec<u32>]) -> FixedBitSet {
    let mut rec = FixedBitSet::with_capacity(callees.len());
    for i in 0..callees.len() {
        let mut seen = FixedBitSet::with_capacity(callees.len());
        let mut work: Vec<u32> = callees[i].clone();
        while let Some(c) = work.pop() {
            if !seen.put(c as usize) {
                work.extend(&callees[c as usize]);
            }
        }
        rec.set(i, seen.contains(i));
    }
    rec
}

/// The addresses of the pointer bytes of the `JMP (ind)` at `pc`, and whether its operand is
/// a code cell.
fn ind_ptr(img: &[u8; 0x10000], g: &analysis::Graph, pc: u16) -> (Iv, bool) {
    if (1..3).any(|i| g.cells.contains(pc.wrapping_add(i) as usize)) {
        return (Iv::full(2), true);
    }
    let w = u16::from_le_bytes([
        img[pc.wrapping_add(1) as usize],
        img[pc.wrapping_add(2) as usize],
    ]);
    (dispatch::ind_iv(w), false)
}

/// Marks the accesses a static lift keeps out of the zones (page 1 and the volatile pages):
/// those through a pointer (a zero-page pair no window keeps, or operand cells) that may
/// reach a zone. Each is checked before its instruction (when every such access of the
/// instruction can be), unless its operand names only pages outside the zones (`zfree`).
/// A pointer whose high byte some store sets to a zone's page means the device or stack.
fn zone_checks(g: &mut analysis::Graph, free: &FxHashMap<u16, Vec<u8>>) {
    let (win, zones, cells, addr_sets) = (&g.prot.win, &g.zones, &g.cells, &g.addr_sets);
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
        for v in vs.iter_mut().filter(|v| !is_stack_op(v.op)) {
            let pointer = |a: &analysis::Access| {
                a.addr.hi - a.addr.lo >= 0x1ff
                    && (a.ptr.is_some() || operand)
                    && high(a)
                    && !a.windowed(win)
                    && zones.iter().any(|&(lo, hi)| a.addr.meets(lo, hi))
            };
            // An indexed access may cross a page.
            let step = u32::from(ptr::index_regs(v.op) != 0);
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
fn byte_bounds(g: &analysis::Graph, free: &FxHashMap<u16, Vec<u8>>) -> Vec<Option<Iv>> {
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
    held[0x100..0x200].fill(None);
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
fn unchecked(img: &[u8; 0x10000], g: &analysis::Graph, pc: u16, v: &analysis::Var) -> bool {
    let mut acc = v.acc.iter().enumerate();
    acc.any(|(i, a)| page1_access(g, v, i, a, false)) || page1_ind(img, g, pc, v, false).is_some()
}

/// Whether access `i` (`a`) of variant `v`, not a push or pull, may reach page 1 and is
/// `seen` there or cannot be checked at its instruction boundary.
fn page1_access(
    g: &analysis::Graph,
    v: &analysis::Var,
    i: usize,
    a: &analysis::Access,
    seen: bool,
) -> bool {
    !is_stack_op(v.op)
        && !a.dummy
        && a.page1(&g.prot.win)
        && (seen || page1_check(v.op, i) == Check::No)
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
                (a.acc.iter().enumerate()).filter(move |&(i, ac)| page1_access(g, v, i, ac, hit));
            acc.map(move |(i, ac)| p.narrowed(seen, pc, v.op, i, ac.addr).unwrap_or(ac.addr))
                .chain(page1_ind(img, g, pc, v, hit))
                .map(move |iv| (iv, h))
        })
    })
}

/// The page-1 addresses `[lo, $1FF]` the stack may hold below and at the host's return
/// address when every entry is called at SP `s` (*Stack extent*): from the deepest byte a
/// push or an elided `CALL`'s return address reaches through the plans' call chains, all of
/// page 1 when a plan is recursive or a height unknown.
fn extent(
    plans: &[func::Plan],
    fidx: &FxHashMap<(u16, u8), u32>,
    g: &analysis::Graph,
    s: u8,
) -> Iv {
    fn depth(
        i: usize,
        plans: &[func::Plan],
        fidx: &FxHashMap<(u16, u8), u32>,
        g: &analysis::Graph,
        memo: &mut [Option<Option<u32>>],
    ) -> Option<u32> {
        if let Some(d) = memo[i] {
            return d;
        }
        memo[i] = Some(None);
        let p = &plans[i];
        let mut d = p.pushed(g).ones().next_back().map_or(0, |x| x as u32 + 1);
        let mut ok = p.nodes.keys().all(|k| k.1 != H::Unknown);
        // A tail call runs its callee at the entry SP, over this function's return address;
        // an instance function at the caller's SP.
        let ifidx = inst_index(plans);
        let inline = p
            .tails
            .iter()
            .map(|&(t, _, c)| (fidx[&(t, c)], H::Known(0)))
            .chain(p.insts.iter().map(|(k, c)| (ifidx[c.class as usize], k.1)));
        for (f, h) in inline.collect::<Vec<_>>() {
            match (depth(f as usize, plans, fidx, g, memo), h) {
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
                    match (depth(fidx[&k] as usize, plans, fidx, g, memo), h) {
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
    let tops = plans.iter().enumerate().filter(|(_, p)| p.top);
    let d: Option<u32> = tops
        .map(|(i, _)| depth(i, plans, fidx, g, &mut memo))
        .try_fold(0, |m, d| d.map(|d| m.max(d)));
    let top = 0x100 + s as u32 + 1;
    Iv {
        lo: d
            .and_then(|d| top.checked_sub(d))
            .filter(|&lo| lo >= 0x100)
            .unwrap_or(0x100),
        hi: 0x1ff,
    }
}

/// Continuation functions: callees that pull and push back their return address (`above`),
/// whose stack bytes are slots (`promote`), entered only by `JSR` calls, without a bank map.
/// Each call hands one its return address in registers and it holds it in two slots.
fn continuations(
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

/// Slot indices the unguarded page-1 accesses of plan `p` may hit.
fn exposed(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    p: &func::Plan,
    seen: &FxHashMap<u16, (u16, u16)>,
) -> FixedBitSet {
    let mut e = FixedBitSet::with_capacity(0x100);
    for (iv, _) in unguarded(img, g, p, seen) {
        e.insert_range(p.offsets(iv));
    }
    e
}

/// Unguarded page-1 accesses of plan `p` that may hit a stack byte kept out of memory.
fn sites(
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

/// Plans for `entries` of the discovered program `g`: an unexecuted instruction start in a
/// device (a volatile range, or I/O under the bank map), one the interval analysis never
/// reaches whatever the data, and with facts one whose page-1 access cannot be checked, is not planned (edges to
/// it deopt). With a bank map an entry is entered
/// in each configuration its calls were seen in.
pub fn plan(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    entries: &[u16],
    facts: &Facts,
    bank: Option<&BankMap>,
    volatile: &[(u32, u32)],
    fold: bool,
) -> Vec<func::Plan> {
    let starts: FxHashSet<u16> = facts.starts.iter().copied().collect();
    let banned: FxHashSet<u16> = g
        .vars
        .iter()
        .filter(|&(pc, vs)| {
            let device = volatile
                .iter()
                .any(|&(lo, hi)| (lo..hi).contains(&(*pc as u32)))
                || bank.is_some_and(|m| m.back(g.cfg[pc], *pc) == Back::Io);
            !starts.contains(pc)
                && !entries.contains(pc)
                && (device
                    || !g.live.contains(*pc as usize)
                    || !starts.is_empty() && vs.iter().any(|v| unchecked(img, g, *pc, v)))
        })
        .map(|(&pc, _)| pc)
        .collect();
    let roots: Vec<(u16, Vec<u8>)> = entries
        .iter()
        .map(|&pc| {
            let mut cs: Vec<u8> = match bank {
                None => vec![0],
                Some(m) => facts
                    .entry_port
                    .iter()
                    .filter(|e| e.0 == pc)
                    .flat_map(|e| e.1.iter().map(|&(d, v)| m.config(d, v)))
                    .collect(),
            };
            if cs.is_empty() {
                cs.push(g.cfg[&pc]);
            }
            cs.sort_unstable();
            cs.dedup();
            (pc, cs)
        })
        .collect();
    func::plan_all(g, &roots, &func::Seen::new(facts, banned, bank), fold)
}

/// [`lift`] with options.
pub fn lift_with(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
) -> Program {
    lift_banked(img, entries, volatile, facts, opts, None)
}

/// Entries are called with the decimal flag clear unless they declare or set it: guarded at
/// entry, so the arithmetic of code that does not set it is binary (`Graph::dec`).
fn declared(entries: &[Entry]) -> Vec<Entry> {
    entries
        .iter()
        .map(|e| {
            let mut e = e.clone();
            let d = di_pcode::reg::D;
            if !e.regs.iter().any(|r| r.0 == d) {
                e.regs.push((d, vec![0]));
            }
            e
        })
        .collect()
}

/// The pairs of `alias` (`(lo, g, delta)`) whose four bytes are cells no lifted store may
/// write: the host's init leaves them and nothing changes them after.
fn aliases(g: &analysis::Graph, alias: &[(u16, u16, u16)]) -> FxHashMap<u16, (u16, u16)> {
    let mut late = FixedBitSet::with_capacity(0x10000);
    for (&pc, vs) in &g.vars {
        for a in vs.iter().flat_map(|v| &v.acc).filter(|a| a.store) {
            match g.addr_sets.get(&(pc, true)) {
                Some(set) => late.extend(set.iter().map(|&x| x as usize)),
                None => late.insert_range(a.addr.lo as usize..a.addr.hi.min(0xffff) as usize + 1),
            }
        }
    }
    let ok = |q: u16| {
        (0..2).all(|i| {
            let a = q.wrapping_add(i) as usize;
            g.cells.contains(a) && g.free.contains(a) && !late.contains(a)
        })
    };
    alias
        .iter()
        .filter(|&&(lo, q, _)| ok(lo) && ok(q))
        .map(|&(lo, q, d)| (lo, (q, d)))
        .collect()
}

/// Union-find with path halving: [`Uf::union`] roots `a`'s class at `b`'s root.
pub(crate) struct Uf(Vec<usize>);

impl Uf {
    pub(crate) fn new(n: usize) -> Self {
        Uf((0..n).collect())
    }
    pub(crate) fn find(&mut self, mut x: usize) -> usize {
        while self.0[x] != x {
            self.0[x] = self.0[self.0[x]];
            x = self.0[x];
        }
        x
    }
    pub(crate) fn union(&mut self, a: usize, b: usize) {
        let (x, y) = (self.find(a), self.find(b));
        self.0[x] = y;
    }
}

/// Whether access `k` of `g` is a store.
fn data_store(g: &analysis::Graph, k: &ptr::StoreKey) -> bool {
    (g.vars.get(&k.0).into_iter().flatten())
        .find(|v| v.op == k.1)
        .is_some_and(|v| v.acc[k.2].store)
}

/// The accesses `(pc, store, runs)` of `g` into the data block ([`objects::Objs::data`]):
/// per instruction start and kind the runs its accesses lie in, ascending.
fn data_accesses(g: &analysis::Graph) -> Vec<ir::AddrSet> {
    let mut m: std::collections::BTreeMap<(u16, bool), std::collections::BTreeSet<(u32, u32)>> =
        Default::default();
    for (k, rs) in &g.objs.data {
        m.entry((k.0, data_store(g, k))).or_default().extend(rs);
    }
    m.into_iter()
        .map(|((pc, st), rs)| (pc, st, merged(rs)))
        .collect()
}

/// The runs `[lo, hi)` covering the ascending runs `rs`, overlapping or abutting ones merged.
fn merged(rs: impl IntoIterator<Item = (u32, u32)>) -> Vec<(u32, u32)> {
    let mut out: Vec<(u32, u32)> = Vec::new();
    for (a, b) in rs {
        match out.last_mut() {
            Some(r) if a <= r.1 => r.1 = r.1.max(b),
            _ => out.push((a, b)),
        }
    }
    out
}

/// Runs `[lo, hi)` of the strictly ascending values `vs`.
pub fn runs(vs: impl IntoIterator<Item = u32>) -> Vec<(u32, u32)> {
    let mut runs: Vec<(u32, u32)> = Vec::new();
    for a in vs {
        match runs.last_mut() {
            Some(r) if r.1 == a => r.1 = a + 1,
            _ => runs.push((a, a + 1)),
        }
    }
    runs
}

/// Inclusive runs `[lo, hi]` of the strictly ascending values `vs`.
pub fn inclusive_runs(vs: impl IntoIterator<Item = u32>) -> Vec<(u32, u32)> {
    let mut v = runs(vs);
    v.iter_mut().for_each(|r| r.1 -= 1);
    v
}

/// The memory map's accesses of `g` at the planned `starts` (ascending) per instruction start
/// ([`ir::Program::overruns`]), with `last` each run's last entry.
fn overruns(g: &analysis::Graph, starts: &[u16], last: bool) -> Vec<ir::Overrun> {
    type Runs = (Vec<(u32, u32, u32)>, Iv);
    let mut by: std::collections::BTreeMap<u16, Runs> = Default::default();
    for (key, &(obj, run)) in
        (g.objs.machine.iter()).filter(|e| starts.binary_search(&e.0 .0).is_ok())
    {
        let s = g.objs.stride.get(&obj).copied().unwrap_or(1);
        let rs = g
            .objs
            .parts
            .get(&obj)
            .cloned()
            .unwrap_or(vec![(run.lo, run.hi + 1)]);
        let full = Iv { lo: 0, hi: 0xffff };
        let t = g
            .objs
            .taken
            .get(key)
            .copied()
            .filter(|t| t.hi <= 0xffff)
            .unwrap_or(full);
        let e = by.entry(key.0).or_insert((Vec::new(), t));
        e.0.extend(rs.into_iter().map(|(lo, hi)| (lo, hi, s)));
        e.1 = vsa::hull(e.1, t);
    }
    (by.into_iter())
        .map(|(pc, (mut rs, t))| {
            rs.sort_unstable();
            rs.dedup();
            // With last entries each run keeps its own, in step with its run.
            let ok: Vec<(u32, u32)> = match last {
                true => rs.iter().map(|r| (r.0, r.1)).collect(),
                false => merged(rs.iter().map(|r| (r.0, r.1))),
            };
            let ok = ok.into_iter().map(|r| (r.0, r.1 - 1)).collect();
            let ends = (rs.iter())
                .filter(|_| last)
                .map(|&(lo, hi, s)| (lo + (hi - lo) / s * s - s, s));
            (pc, ok, (t.lo, t.hi), ends.collect())
        })
        .collect()
}

/// Per object of `g`, its runs' last entries ([`ir::Program::last`]).
fn last_entries(g: &analysis::Graph) -> Vec<Vec<(u32, u32, u32)>> {
    (g.objs.objects.iter().enumerate())
        .map(|(j, &(lo, hi, _))| {
            let s = g.objs.stride.get(&(j as u16)).copied().unwrap_or(1);
            let rs = g.objs.parts.get(&(j as u16)).cloned();
            (rs.unwrap_or(vec![(lo as u32, hi as u32 + 1)]).into_iter())
                .map(|(lo, hi)| (hi - 1, lo + (hi - lo) / s * s - s, s))
                .collect()
        })
        .collect()
}

/// Pointer-load hulls by `(pc, opcode, access index)` as sorted [`ir::Reach`]es.
fn reaches(r: &vsa::Hulls) -> Vec<ir::Reach> {
    let mut v: Vec<ir::Reach> = (r.iter())
        .map(|(&(pc, _, _), (a, b))| (pc, a.lo, a.hi, b.lo, b.hi))
        .collect();
    v.sort_unstable();
    v
}

/// An access: its instruction, the variant's opcode and its index in the instruction.
type AKey = (u16, u8, usize);

/// Per access of an instruction the facts give addresses for, the hull of those its own
/// interval holds (an indirect load's pointer bytes apart from its data).
fn ran_hulls(g: &analysis::Graph, ran: &[(u16, bool, Vec<u16>)]) -> FxHashMap<AKey, Iv> {
    let mut out = FxHashMap::default();
    for (pc, store, at) in ran {
        for v in g.vars.get(pc).into_iter().flatten() {
            for (i, a) in v.acc.iter().enumerate() {
                let xs = at.iter().map(|&x| x as u32);
                let xs: Vec<u32> = xs.filter(|x| a.addr.lo <= *x && *x <= a.addr.hi).collect();
                if let (true, false, Some(&lo), Some(&hi)) =
                    (a.store == *store, a.dummy, xs.first(), xs.last())
                {
                    out.insert((*pc, v.op, i), Iv { lo, hi });
                }
            }
        }
    }
    out
}

/// The accesses the memory map or a dominating check keeps in bytes (`Objs::machine`,
/// `Objs::covered`) some address of which the run facts give (`ran`) lies outside: the code
/// chose the wrong bytes for them, which they keep no longer.
fn contradicted(
    vars: &FxHashMap<u16, Vec<analysis::Var>>,
    objs: &objects::Objs,
    ran: &[(u16, bool, Vec<u16>)],
) -> FxHashSet<AKey> {
    let mut by: FxHashMap<(u16, bool), &[u16]> = FxHashMap::default();
    for (pc, store, at) in ran {
        by.insert((*pc, *store), at);
    }
    let inside = |k: &AKey, run: Iv| {
        let Some(v) = (vars.get(&k.0).into_iter().flatten()).find(|v| v.op == k.1) else {
            return true;
        };
        let Some(a) = v.acc.get(k.2) else {
            return true;
        };
        let fixed: Vec<u32> = (v.acc.iter())
            .filter(|b| !std::ptr::eq(*b, a))
            .filter_map(|b| b.addr.value())
            .collect();
        let parts = objs
            .machine
            .get(k)
            .and_then(|m| objs.parts.get(&m.0))
            .filter(|_| !objs.data.contains_key(k));
        (by.get(&(k.0, a.store)).into_iter().flat_map(|xs| xs.iter()))
            .map(|&x| x as u32)
            .filter(|x| !fixed.contains(x))
            .all(|x| {
                run.lo <= x
                    && x <= run.hi
                    && parts.is_none_or(|rs| rs.iter().any(|r| r.0 <= x && x < r.1))
            })
    };
    let machine = (objs.machine.iter()).map(|(k, m)| (k, m.1));
    let covered = objs.covered.iter().map(|(k, r)| (k, *r));
    machine
        .chain(covered)
        .filter(|(k, run)| !inside(k, *run))
        .map(|(k, _)| *k)
        .collect()
}

/// The pointer objects a load through a pair they check reads outside of on a run the facts
/// give (`ran`): below the object, or past its end by more than an index adds. The pointer
/// was taken from the wrong bytes.
fn left_objects(
    vars: &FxHashMap<u16, Vec<analysis::Var>>,
    objs: &objects::Objs,
    ran: &[(u16, bool, Vec<u16>)],
) -> FxHashSet<u16> {
    // Per zero-page pair, the hull of the addresses loads through it read past the pair.
    let mut read: FxHashMap<u16, (u32, u32)> = FxHashMap::default();
    for (pc, _, xs) in ran.iter().filter(|e| !e.1) {
        for v in vars.get(pc).into_iter().flatten() {
            let fixed: Vec<u32> = v.acc.iter().filter_map(|a| a.addr.value()).collect();
            let Some(q) = (fixed.iter().copied()).find(|&q| q < 0xff && fixed.contains(&(q + 1)))
            else {
                continue;
            };
            for x in xs.iter().map(|&x| x as u32).filter(|x| !fixed.contains(x)) {
                let e = read.entry(q as u16).or_insert((x, x));
                *e = (e.0.min(x), e.1.max(x));
            }
        }
    }
    let checks = (objs.chk.values().flatten())
        .chain(objs.pre.values().flatten())
        .chain(objs.post.values().flatten());
    let mut out = FxHashSet::default();
    for c in checks {
        let (lo, hi, _) = &objs.objects[c.obj as usize];
        if let Some(&(a, b)) = read.get(&c.q) {
            if a < *lo as u32 || b > *hi as u32 + 0xff {
                out.insert(c.obj);
            }
        }
    }
    out
}

/// The copies of a class node `pcs` that never ran where others did, at an instruction whose
/// access forms its address and every copy that ran has the facts' addresses for: they trap
/// before it, so its access is made only by copies that ran. The copies keep the bounds they
/// share, so they still fold.
fn class_guard(
    g: &analysis::Graph,
    pcs: &[Option<u16>],
    ran: &FixedBitSet,
    own: &FxHashMap<AKey, Iv>,
) -> Vec<u16> {
    let copies: Vec<(u16, &analysis::Var)> = (pcs.iter().flatten())
        .filter_map(|&p| g.vars.get(&p).and_then(|v| v.first()).map(|v| (p, v)))
        .collect();
    let live = || copies.iter().filter(|c| ran.contains(c.0 as usize));
    let n = copies.first().map_or(0, |c| c.1.acc.len());
    let bounded = (0..n).any(|i| {
        let formed =
            (copies.iter()).any(|c| c.1.acc.get(i).is_some_and(|a| a.addr.lo != a.addr.hi));
        formed && live().all(|c| own.contains_key(&(c.0, c.1.op, i)))
    });
    match bounded {
        true => (copies.iter())
            .filter(|c| !ran.contains(c.0 as usize))
            .map(|c| c.0)
            .collect(),
        false => Vec::new(),
    }
}

/// [`lift_with`] over memory seen through `bank` (flat when `None`).
/// The constant code bytes of instructions the run facts cut off (those of `uncut`, the
/// program's discovery without them, that `g` holds no instruction of and stores to none):
/// they stay code, as the bytes of the instructions that ran.
fn unran(uncut: Option<&analysis::Graph>, g: &analysis::Graph) -> FixedBitSet {
    let mut c = FixedBitSet::with_capacity(0x10000);
    if let Some(u) = uncut {
        c.union_with(&u.code);
        for x in [&u.cells, &u.rom_code, &g.code, &g.cells, &g.rom_code] {
            c.difference_with(x);
        }
    }
    c
}

pub fn lift_banked(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
    bank: Option<&BankMap>,
) -> Program {
    let entries = declared(entries);
    let entries = &entries[..];
    let mut loads: Vec<(u16, Vec<u16>)> = (opts.ran_accesses.iter())
        .filter(|e| !e.1)
        .map(|e| (e.0, e.2.clone()))
        .collect();
    loads.sort_unstable();
    let facts = &Facts {
        loads,
        ..facts.clone()
    };
    let free: FxHashMap<u16, Vec<u8>> = opts.free.iter().cloned().collect();
    let known: FxHashMap<u16, Vec<u8>> = (opts.known.iter())
        .filter(|e| free.contains_key(&e.0))
        .cloned()
        .collect();
    let mut held = FixedBitSet::with_capacity(0x10000);
    held.extend(opts.held.iter().map(|&a| a as usize));
    let mut matched = true;
    let mut executed = opts.ran.as_ref().map(|r| {
        let mut x = FixedBitSet::with_capacity(0x10000);
        x.extend(r.iter().map(|&a| a as usize));
        x
    });
    // An instruction of a class of copies runs where its copy in any of them ran: the copies
    // fold into one function. What only another copy's run shows is recorded.
    let mut class_run: Vec<(u16, u16)> = Vec::new();
    let mut mixed: Vec<Vec<Option<u16>>> = Vec::new();
    let mut ran0 = FixedBitSet::with_capacity(0x10000);
    let g0 = executed.as_ref().map(|_| {
        discover(
            img,
            entries,
            facts,
            bank,
            matched,
            opts.loaded,
            volatile,
            &opts.devices,
            None,
            &free,
            &known,
            opts.once,
            opts.entry_sp,
            &FixedBitSet::with_capacity(0x10000),
            None,
        )
    });
    if let (Some(x), Some(g0)) = (
        executed
            .as_mut()
            .filter(|_| opts.fold && !opts.cycles && facts.starts.is_empty() && bank.is_none()),
        g0.as_ref(),
    ) {
        let calls: FxHashSet<u16> = (g0.vars.values().flatten())
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                _ => Vec::new(),
            })
            .collect();
        let roots: Vec<u16> = entries.iter().map(|e| e.pc).collect();
        let ran = x.clone();
        for c in inst::find(g0, &roots, &calls) {
            for n in &c.nodes {
                if !n.pcs.iter().flatten().any(|&p| ran.contains(p as usize)) {
                    continue;
                }
                if n.pcs.iter().flatten().all(|&p| ran.contains(p as usize)) {
                    continue;
                }
                mixed.push(n.pcs.clone());
                for (k, p) in n.pcs.iter().enumerate() {
                    if let Some(p) = p.filter(|&p| !ran.contains(p as usize)) {
                        x.insert(p as usize);
                        class_run.push((p, k as u16));
                    }
                }
            }
        }
        class_run.sort_unstable();
        ran0 = ran;
    }
    // Overrun-zero: the loads of the memory map's accesses, which may read 0 in place of a byte.
    let mut zeroed = FixedBitSet::with_capacity(0x10000);
    let (g, plans, fidx, callees, recursive, slots, constcode, touches, seen, sites, private) = loop {
        let mut g = discover(
            img,
            entries,
            facts,
            bank,
            matched,
            opts.loaded,
            volatile,
            &opts.devices,
            opts.entry_sp.map(|_| vsa::Wanted {
                held: &held,
                driven: opts.driven.as_deref(),
            }),
            &free,
            &known,
            opts.once,
            opts.entry_sp,
            &zeroed,
            executed.as_ref(),
        );
        if executed.is_some() {
            g.arms = Some(opts.ran_edges.iter().copied().collect());
            g.unran = unran(g0.as_ref(), &g);
            let own = ran_hulls(&g, &opts.ran_accesses);
            let mut seed: Vec<(AKey, Iv)> = Vec::new();
            let inmixed: FxHashSet<u16> = mixed.iter().flatten().flatten().copied().collect();
            // Copies of a class only some of which ran keep the bounds they share, so they fold.
            seed.extend(
                own.iter()
                    .filter(|e| !inmixed.contains(&e.0 .0))
                    .map(|e| (*e.0, *e.1)),
            );
            for n in &mixed {
                g.guarded.extend(class_guard(&g, n, &ran0, &own));
            }
            for (key, h) in seed {
                let base = g.proven.get(&key).map_or(h, |e| e.1);
                vsa::prove(&mut g.proven, key, (h, base));
            }
        }
        let roots: Vec<u16> = entries.iter().map(|e| e.pc).collect();
        // Declared entry SP: the windows also keep pointers out of the volatile pages.
        let zones = match opts.entry_sp {
            Some(_) => ptr::zones(volatile),
            None => vec![ptr::PAGE1],
        };
        let seeds = match opts.entry_sp.is_some() && !g.runs.is_empty() {
            true => {
                let mut known = held.clone();
                if let Some((lo, hi)) = opts.loaded {
                    known.insert_range(lo as usize..(hi as usize).min(0x10000));
                }
                objects::seeds(&g, &free, &known, volatile, bank)
            }
            false => Default::default(),
        };
        objects::seat(&mut g, &seeds);
        let unread = |xs: &[u16]| {
            let values = analysis::observed(facts, &free, &known);
            let mut observed = FixedBitSet::with_capacity(0x10000);
            observed.extend(values.keys().map(|&a| a as usize));
            let mut written = g.written.clone();
            written.union_with(&held);
            let given = vsa::Given {
                loaded: opts.loaded,
                observed: &observed,
                values: &values,
                runs: &free,
                free: &g.free,
                known: &known,
                constant: &FixedBitSet::new(),
                volatile,
                reach: false,
                written: &written,
                aimed: &g.aimed,
                devices: &opts.devices,
                ran: &once::Ran::default(),
                drive: opts.driven.as_deref(),
                exit: false,
                zeroed: &zeroed,
                loads: &facts.loads,
            };
            vsa::unread(
                &g.img, &g.cells, &g.vars, entries, matched, &g.disp, &given, xs,
            )
        };
        let hr = objects::held(opts.loaded, &g.written, &opts.holds, volatile);
        if let Some(h) = hr.filter(|_| opts.overrun_last) {
            g.owned = tables::tables(&g, &roots, h);
            // Pointers of entries from start states read their regions of the states' data
            // ([`pcells`]).
            if opts.started && opts.entry_sp.is_some() && !opts.once {
                let run = Iv {
                    lo: h.0,
                    hi: h.1 - 1,
                };
                let blocks = objects::data_block(&g, run);
                let played: FxHashMap<u16, Vec<u8>> = match opts.played.is_empty() {
                    true => free.clone(),
                    false => opts.played.iter().cloned().collect(),
                };
                g.regions = pcells::regions(&g, entries, &blocks, h, &played);
            }
        }
        let (mut objs, mut proven) = objects::objects(
            &g,
            &roots,
            volatile,
            bank,
            hr,
            &seeds,
            &free,
            &held,
            (opts.entry_sp.is_some() && !opts.once && bank.is_none()).then_some(opts.started),
            &unread,
            opts.overrun_zero,
        );
        if executed.is_some() {
            let gone = contradicted(&g.vars, &objs, &opts.ran_accesses);
            for k in &gone {
                objs.machine.remove(k);
                objs.taken.remove(k);
                objs.data.remove(k);
                objs.covered.remove(k);
            }
            proven.retain(|e| !gone.contains(&e.0));
            let left = left_objects(&g.vars, &objs, &opts.ran_accesses);
            let kept = |cs: &mut Vec<objects::ObjChk>| {
                cs.retain(|c| !left.contains(&c.obj));
                !cs.is_empty()
            };
            objs.chk.retain(|_, cs| kept(cs));
            objs.pre.retain(|_, cs| kept(cs));
            objs.post.retain(|_, cs| kept(cs));
            let served: FxHashSet<u16> = (left.iter())
                .flat_map(|&j| objs.objects[j as usize].2.iter().copied())
                .collect();
            proven.retain(|e| !served.contains(&e.0 .0));
        }
        // The analysis takes the loads the memory map bounds to read 0 outside their objects;
        // with last entries, those that may read below their object's first run.
        let more: Vec<usize> = (objs.machine.iter())
            .filter(|(k, _)| !zeroed.contains(k.0 as usize))
            .filter(|(k, &(obj, _))| {
                let lo = objs.objects[obj as usize].0 as u32;
                !opts.overrun_last || objs.taken.get(k).is_none_or(|t| t.lo < lo)
            })
            .filter(|(k, _)| {
                let vs = g.vars.get(&k.0).into_iter().flatten();
                vs.filter(|v| v.op == k.1).any(|v| !v.acc[k.2].store)
            })
            .map(|(k, _)| k.0 as usize)
            .collect();
        if opts.overrun_zero && !more.is_empty() {
            zeroed.extend(more);
            continue;
        }
        for (key, h) in proven {
            vsa::prove(&mut g.proven, key, h);
        }
        // An access checked into its run touches it alone.
        let kept = (objs.machine.iter()).map(|(k, m)| (k, &m.1));
        for (&key, &run) in kept.chain(&objs.covered) {
            vsa::narrow_access(&mut g.vars, key, run);
        }
        // An access into the data block touches its runs alone; a store there writes no code.
        for (&key, rs) in &objs.data {
            let hull = Iv {
                lo: rs[0].0,
                hi: rs[rs.len() - 1].1 - 1,
            };
            if vsa::narrow_access(&mut g.vars, key, hull) {
                g.nocode.insert(key);
            }
        }
        g.objs = objs;
        g.prot = ptr::protect(&g, facts, volatile, &zones, &roots, bank);
        g.zones = zones;
        if opts.entry_sp.is_some() {
            zone_checks(&mut g, &free);
        }
        let img: &[u8; 0x10000] = &g.img;
        let pcs: Vec<u16> = entries.iter().map(|e| e.pc).collect();
        let fold = opts.fold && !opts.cycles && facts.starts.is_empty();
        let mut plans = plan(img, &g, &pcs, facts, bank, volatile, fold);
        let fidx: FxHashMap<(u16, u8), u32> = plans
            .iter()
            .enumerate()
            .skip(entries.len())
            .filter(|(_, p)| p.inst.is_none())
            .map(|(i, p)| ((p.pc, p.entry[0]), i as u32))
            .collect();
        let ifidx = inst_index(&plans);
        let callees: Vec<Vec<u32>> = plans
            .iter()
            .map(|p| {
                p.callees()
                    .map(|k| fidx[&k])
                    .chain(p.insts.values().map(|c| ifidx[c.class as usize]))
                    .collect()
            })
            .collect();
        let recursive = recursive(&callees);
        let seen: FxHashMap<u16, (u16, u16)> = facts
            .page1
            .iter()
            .map(|&(p, lo, hi)| (p, (lo, hi)))
            .collect();
        // An entry called at one SP is specialized to it when that keeps more of its pushes out
        // of memory.
        for p in plans.iter_mut().take(entries.len()) {
            if let Some(s) = opts.entry_sp {
                p.refine(&g, img, s);
                continue;
            }
            let sp = facts.entry_sp.iter().find(|e| e.0 == p.pc);
            if let Some(&[s]) = sp.map(|e| &e.1[..]) {
                let pushed = p.pushed(&g);
                let mut r = p.clone();
                r.refine(&g, img, s);
                let kept = |q: &func::Plan| {
                    let mut k = pushed.clone();
                    k.difference_with(&exposed(img, &g, q, &seen));
                    k.count_ones(..)
                };
                if kept(&r) > kept(p) {
                    *p = r;
                }
            }
        }
        // Slots: the bytes a function pushes, except in an outermost plan those an access other
        // than a push or pull may hit and those a pull may read before the call pushed them.
        let slots: Vec<FixedBitSet> = plans
            .iter()
            .enumerate()
            .map(|(i, p)| {
                let mut s = FixedBitSet::with_capacity(0x100);
                if !recursive.contains(i) {
                    s = p.pushed(&g);
                    if p.top {
                        s.difference_with(&exposed(img, &g, p, &seen));
                        s.difference_with(&p.pulled_unpushed(&g));
                    }
                }
                s
            })
            .collect();
        let mut constcode = g.code.clone();
        constcode.difference_with(&g.cells);
        constcode.difference_with(&g.rom_code);
        constcode.union_with(&g.unran);
        // Per function whether a load or store other than a push or pull may reach page 1.
        let touches: Vec<(bool, bool)> = plans
            .iter()
            .map(|p| {
                let (mut load, mut store) = (false, false);
                for pc in p.pcs() {
                    for v in &g.vars[&pc] {
                        if !is_stack_op(v.op) {
                            for a in v.acc.iter().filter(|a| !a.dummy && a.page1(&g.prot.win)) {
                                *(if a.store { &mut store } else { &mut load }) = true;
                            }
                        }
                        load |= matches!(v.flow, Flow::JmpInd(_)) && ind_ptr(img, &g, pc).0.page1();
                    }
                }
                (load, store)
            })
            .collect();
        let sites: usize = plans
            .iter()
            .zip(&slots)
            .map(|(p, s)| sites(img, &g, p, s, &seen))
            .sum();
        let private = !volatile.iter().any(|&(lo, hi)| lo < 0x200 && 0x100 < hi)
            && !g.code.ones().any(|a| (0x100..0x200).contains(&a))
            && plans
                .iter()
                .all(|p| p.nodes.keys().all(|k| k.1 != H::Unknown))
            && sites == 0;
        if private || !matched {
            break (
                g, plans, fidx, callees, recursive, slots, constcode, touches, seen, sites, private,
            );
        }
        matched = false;
    };
    let img: &[u8; 0x10000] = &g.img;
    let pcs: Vec<u16> = entries.iter().map(|e| e.pc).collect();
    let mut promote = FixedBitSet::with_capacity(plans.len());
    if private {
        promote.insert_range(..);
        promote.difference_with(&recursive);
    }
    let kept_bytes = plans
        .iter()
        .zip(&slots)
        .enumerate()
        .take(entries.len())
        .map(|(i, (p, s))| {
            let mut k = p.pushed(&g);
            if promote.contains(i) {
                k.difference_with(s);
            }
            k.count_ones(..)
        })
        .sum();
    // A callee's return checks its return address when its calls may store into page 1.
    let mut ret_guard = FixedBitSet::with_capacity(plans.len());
    if !private {
        for (i, t) in touches.iter().enumerate() {
            ret_guard.set(i, t.1);
        }
        loop {
            let mut changed = false;
            for (i, cs) in callees.iter().enumerate() {
                if !ret_guard.contains(i) && cs.iter().any(|&c| ret_guard.contains(c as usize)) {
                    ret_guard.insert(i);
                    changed = true;
                }
            }
            if !changed {
                break;
            }
        }
    }
    // Stack bytes below SP are not in memory while the stack is private and a deopt cannot
    // restore those of returned frames, so pushes also store where a load, whatever the
    // facts saw and the pointer windows assume, may reach page 1: a read of them is then
    // exact. A static lift (declared entry SP) relies on its windows and zone checks.
    let reads_page1 = |a: &analysis::Access| match opts.entry_sp {
        Some(_) => a.page1(&g.prot.win),
        None => a.addr.page1(),
    };
    let shadow = private
        && plans.iter().any(|p| {
            p.pcs().any(|pc| {
                g.vars[&pc].iter().any(|v| {
                    !is_stack_op(v.op)
                        && (v.acc.iter().any(|a| !a.dummy && !a.store && reads_page1(a))
                            || matches!(v.flow, Flow::JmpInd(_)) && ind_ptr(img, &g, pc).0.page1())
                })
            })
        });
    let stack = opts
        .entry_sp
        .filter(|_| private)
        .map(|s| extent(&plans, &fidx, &g, s));
    let cont = continuations(&plans, &fidx, &promote, bank.is_some());
    let carries = carry::alloc(&g, &plans, &callees, &recursive);
    let sh = emit::Shared {
        zero: opts.overrun_zero,
        stack,
        img,
        g: &g,
        volatile,
        constcode: emit::prefix(&{
            let mut c = constcode.clone();
            c.extend(g.tables.iter().map(|&a| a as usize));
            c
        }),
        private,
        shadow,
        promote,
        recursive,
        cycles: opts.cycles,
        ifidx: inst_index(&plans),
        fidx,
        bank,
        ret_guard,
        above: plans
            .iter()
            .enumerate()
            .filter(|p| p.1.above)
            .map(|p| p.0)
            .collect(),
        cont,
        slots,
        carries,
        seen,
        sensitive: opts.sensitive.as_deref(),
        alias: aliases(&g, &opts.alias),
        read: {
            let mut r = g.cells.clone();
            r.union_with(&held);
            r
        },
    };
    let mut stats = Stats {
        cells: g.cells.count_ones(..),
        opcode_cells: g
            .cells
            .ones()
            .filter(|&a| g.vars.contains_key(&(a as u16)))
            .count(),
        code_bytes: constcode.count_ones(..),
        stack_private: private,
        instances: plans.iter().filter(|p| p.inst.is_some()).count(),
        instance_copies: plans
            .iter()
            .filter_map(|p| p.inst.as_ref())
            .map(|x| x.c.copies())
            .sum(),
        page1_sites: sites,
        sp_guards: plans.iter().filter(|p| p.sp.is_some()).count(),
        kept_bytes,
        unknown_heights: plans
            .iter()
            .map(|p| p.nodes.keys().filter(|k| k.1 == H::Unknown).count())
            .sum(),
        split_nodes: plans.iter().map(|p| p.nodes.len() - p.pcs().count()).sum(),
        recursive: sh.recursive.count_ones(..),
        unreached: facts
            .starts
            .iter()
            .filter(|s| !g.vars.contains_key(s))
            .count(),
        ..Stats::default()
    };
    // The entry registers the host checks are taken, not tested.
    let tested: Vec<Entry> = (entries.iter())
        .map(|e| Entry {
            regs: (e.regs.iter())
                .filter(|r| !opts.checked || r.0 > di_pcode::reg::Y)
                .cloned()
                .collect(),
            ..e.clone()
        })
        .collect();
    let mut functions: Vec<Function> = plans
        .iter()
        .enumerate()
        .map(|(i, p)| {
            let port = facts
                .entry_port
                .iter()
                .find(|e| e.0 == p.pc && p.top)
                .and_then(|e| match e.1[..] {
                    [r] => Some(r),
                    _ => None,
                });
            let (mut f, n) = emit::emit(&sh, p, tested.get(i), port, i);
            why::imply(&mut f);
            stats.insns += n.insns;
            stats.raw_ops += n.raw;
            stats.code_guards += n.code_guards;
            stats.stack_guards += n.stack_guards;
            stats.ptr_guards += n.ptr_guards;
            stats.obj_guards += n.obj_guards;
            stats.zone_guards += n.zone_guards;
            stats.slot_ops += n.slot_ops;
            stats.sp_dispatch += n.sp_dispatch;
            stats.bank_dispatch += n.bank_dispatch;
            stats.calls += callees[i].len();
            stats.emitted_ops += f.blocks.iter().map(|b| b.ops.len()).sum::<usize>();
            f
        })
        .collect();
    if opts.optimize {
        let mut cx = opt::Ctx {
            img,
            constcode: &constcode,
            volatile,
            cycles: opts.cycles,
            sums: None,
            steady: &g.steady,
        };
        let run = |fs: &mut Vec<Function>, cx: &opt::Ctx| {
            fs.iter_mut()
                .enumerate()
                .for_each(|(i, f)| opt::optimize(f, cx, i))
        };
        run(&mut functions, &cx);
        // Callee summaries matter only where deopts may leave registers dead: no cycles.
        let maydef = |fs: &mut Vec<Function>, cx: &opt::Ctx| {
            for (i, s) in opt::summarize(fs, cx).into_iter().enumerate() {
                fs[i].maydef = Some(s.maydef);
            }
        };
        if !opts.cycles && functions.len() > 1 {
            let sums = opt::summarize(&functions, &cx);
            cx.sums = Some(&sums);
            run(&mut functions, &cx);
            maydef(&mut functions, &cx);
        } else {
            maydef(&mut functions, &cx);
        }
    }
    let ops = || {
        functions
            .iter()
            .flat_map(|f| &f.blocks)
            .flat_map(|b| &b.ops)
    };
    stats.blocks = functions.iter().map(|f| f.blocks.len()).sum();
    if !opts.cycles {
        stats.budget_checks = functions
            .iter()
            .map(|f| opt::budget_points(f).count_ones(..))
            .sum();
    }
    stats.ops = ops().count();
    let chains: Vec<(u32, wide::Chain)> = functions
        .iter()
        .enumerate()
        .flat_map(|(i, f)| {
            f.chains
                .iter()
                .cloned()
                .chain(wide::recognize(f))
                .map(move |c| (i as u32, c))
        })
        .collect();
    stats.chains = chains.len();
    stats.fused_chains = chains.iter().filter(|c| c.1.fused).count();
    stats.stack_ops = ops()
        .filter(|o| matches!(o.opc, di_pcode::Opc::Load | di_pcode::Opc::Store))
        .filter(|o| o.aux & ir::mem::STACK != 0)
        .count();
    // The instruction starts the functions plan (every copy's of an instance function):
    // constant code is their bytes the program does not write.
    let starts: Vec<u16> = {
        let mut s: std::collections::BTreeSet<u16> = plans
            .iter()
            .flat_map(|p| p.nodes.keys().map(|k| k.0))
            .collect();
        for x in plans.iter().filter_map(|p| p.inst.as_ref()) {
            s.extend(x.c.nodes.iter().flat_map(|n| n.pcs.iter().flatten()));
        }
        s.into_iter().collect()
    };
    let mut planned = g.unran.clone();
    for &pc in &starts {
        for v in &g.vars[&pc] {
            // An instruction that never ran keeps its bytes the program's code.
            let op = if g.cut.contains(pc as usize) {
                g.img[pc as usize]
            } else {
                v.op
            };
            for i in 0..di_pcode::Template::of(op).len as u16 {
                planned.insert(pc.wrapping_add(i) as usize);
            }
        }
    }
    let data = data_accesses(&g);
    let overruns = overruns(&g, &starts, opts.overrun_last);
    let mut owned: Vec<(u16, u32, u32, u32)> = (g.owned.iter())
        .map(|(k, t)| (k.0, t.lo, t.hi, t.stride))
        .collect();
    owned.sort_unstable();
    owned.dedup();
    let mut regions: Vec<(u16, u32, u32)> = (g.regions.of.iter())
        .filter(|(k, _)| starts.binary_search(&k.0).is_ok())
        .map(|(k, r)| (k.0, r.lo, r.hi))
        .collect();
    regions.sort_unstable();
    regions.dedup();
    let mut region_notes: Vec<(u16, String)> = (g.regions.notes.iter())
        .filter(|n| starts.binary_search(&n.0).is_ok())
        .cloned()
        .collect();
    region_notes.sort();
    region_notes.dedup();
    let mut exact: std::collections::BTreeMap<u16, Option<(u32, u32)>> = Default::default();
    for (k, _) in g
        .regions
        .of
        .iter()
        .filter(|(k, _)| starts.binary_search(&k.0).is_ok())
    {
        let e = exact.entry(k.0).or_insert(g.regions.exact.get(k).copied());
        *e = match (*e, g.regions.exact.get(k)) {
            (Some((a, b)), Some(&(c, d))) => Some((a.min(c), b.max(d))),
            _ => None,
        };
    }
    let exact = (exact.into_iter())
        .filter_map(|(pc, e)| e.map(|(a, b)| (pc, a, b)))
        .collect();
    let ptr_cells = pcells::export(&g.regions.cells, |pc| starts.binary_search(&pc).is_ok());
    let mut class_arms: Vec<(u16, u16, u16)> = (functions.iter())
        .flat_map(|f| f.class_arms.iter().copied())
        .collect();
    class_arms.sort_unstable();
    class_arms.dedup();
    Program {
        owned,
        regions,
        region_notes,
        exact,
        ptr_cells,
        last: if opts.overrun_last {
            last_entries(&g)
        } else {
            Vec::new()
        },
        overruns,
        functions,
        entries: pcs
            .iter()
            .enumerate()
            .map(|(i, &pc)| (pc, i as u32))
            .collect(),
        code: {
            let mut c = constcode.clone();
            c.intersect_with(&planned);
            c.extend(g.tables.iter().map(|&a| a as usize));
            c.ones().map(|a| (a as u16, img[a])).collect()
        },
        volatile: volatile.to_vec(),
        written: runs(g.written.ones().map(|a| a as u32)),
        stored: runs(analysis::stored(&g).ones().map(|a| a as u32)),
        stores: sorted_set(
            (g.vars.iter())
                .filter(|(pc, _)| planned.contains(**pc as usize))
                .flat_map(|(&pc, vs)| {
                    vs.iter()
                        .flat_map(move |v| v.acc.iter().map(move |a| (pc, a)))
                })
                .filter(|(_, a)| a.store && !a.dummy)
                .map(|(pc, a)| (pc, a.addr.lo, a.addr.hi.min(0xffff))),
        ),
        starts,
        elide_ret: private,
        bank: bank.cloned(),
        cycles: opts.cycles,
        stats,
        chains,
        induction: g.ind.clone(),
        reach: reaches(
            &(g.reach.iter())
                .filter(|e| !g.guarded.contains(&e.0 .0))
                .map(|(k, v)| (*k, *v))
                .collect(),
        ),
        proven: reaches(&g.proven),
        bases: reaches(&g.bases),
        machine: sorted_set(
            (g.objs.machine.keys().map(|k| k.0)).filter(|p| !g.guarded.contains(p)),
        ),
        objects: g.objs.objects.clone(),
        pdefs: pdefs::defs(&g, &pcs),
        parts: sorted(g.objs.parts.iter().map(|(&j, r)| (j, r.clone()))),
        slack: sorted(g.objs.slack.iter().map(|(&j, &e)| (j, e))),
        bounded: sorted_set(g.bounded.iter().map(|(k, r)| (k.0, r.0, r.1))),
        regs: sorted(g.regs.iter().map(|(&pc, r)| (pc, *r))),
        ptr_sets: sorted(
            (g.ptr_sets.iter()).map(|(&pc, w)| (pc, w.iter().copied().collect::<Vec<u16>>())),
        ),
        addr_sets: sorted(
            g.addr_sets
                .iter()
                .map(|(&(pc, st), a)| (pc, st, runs(a.iter().map(|&x| x as u32))))
                .filter(|s| !data.iter().any(|d| (d.0, d.1) == (s.0, s.1)))
                .chain(data.iter().cloned()),
        ),
        data,
        bounds: {
            let held = byte_bounds(&g, &free);
            let stores = g.vars.values().flatten().flat_map(|v| &v.acc);
            sorted_set(
                stores
                    .filter(|a| a.store)
                    .filter_map(|a| a.addr.value())
                    .filter_map(|a| held[a as usize].map(|h| (a as u16, h.lo as u8, h.hi as u8))),
            )
        },
        values: sorted(
            (g.known.iter()).map(|(&a, vs)| (a, vs.iter().copied().collect::<Vec<u8>>())),
        ),
        kept: g.kept.clone(),
        exit: g.exit.clone(),
        sets: {
            let mut s: Vec<(u16, Vec<u8>)> = g
                .closed
                .ones()
                .filter_map(|a| {
                    let vs = g.vars.get(&(a as u16))?;
                    Some((a as u16, vs.iter().map(|v| v.op).collect()))
                })
                .collect();
            // Every other closed cell (an operand byte) holds one of its values.
            let ops: FxHashSet<u16> = s.iter().map(|e| e.0).collect();
            for a in g
                .closed
                .ones()
                .map(|a| a as u16)
                .filter(|a| !ops.contains(a))
            {
                if let Some(v) = g.vals.get(&a) {
                    s.push((a, v.iter().copied().collect()));
                }
            }
            s.sort_unstable();
            s
        },
        jumps: sorted(g.stat.iter().map(|(&pc, t)| (pc, t.clone()))),
        class_run,
        class_arms,
        unran: g.unran.ones().map(|a| a as u16).collect(),
    }
}

/// The items of `it`, sorted.
fn sorted<T: Ord>(it: impl IntoIterator<Item = T>) -> Vec<T> {
    let mut v: Vec<T> = it.into_iter().collect();
    v.sort_unstable();
    v
}

/// The distinct items of `it`, sorted.
fn sorted_set<T: Ord>(it: impl IntoIterator<Item = T>) -> Vec<T> {
    let mut v = sorted(it);
    v.dedup();
    v
}

/// One lift request.
pub struct Job {
    pub img: Box<[u8; 0x10000]>,
    pub entries: Vec<Entry>,
    pub volatile: Vec<(u32, u32)>,
    pub facts: Facts,
}

/// Lift many programs in parallel; `tick` runs after each one.
pub fn lift_many(jobs: &[Job], opts: Opts, tick: impl Fn() + Sync) -> Vec<Program> {
    jobs.par_iter()
        .map(|j| {
            let p = lift_with(&j.img, &j.entries, &j.volatile, &j.facts, opts.clone());
            tick();
            p
        })
        .collect()
}

#[cfg(test)]
mod facts_tests {
    use super::*;
    use analysis::{Access, Flow, Var};

    fn acc(store: bool, lo: u32, hi: u32) -> Access {
        Access {
            store,
            addr: Iv { lo, hi },
            val: Iv::full(1),
            dummy: false,
            back: false,
            defd: false,
            above: false,
            ptr: None,
            zone: false,
            zfree: false,
        }
    }

    /// `LDA ($FB),Y` at `$1000`: its pointer bytes, then the byte it reads.
    fn zpy() -> FxHashMap<u16, Vec<Var>> {
        let v = Var {
            op: 0xb1,
            flow: Flow::Next(0x1002),
            acc: vec![
                acc(false, 0xfb, 0xfb),
                acc(false, 0xfc, 0xfc),
                acc(false, 0x1000, 0x10ff),
            ],
        };
        [(0x1000, vec![v])].into_iter().collect()
    }

    #[test]
    fn a_memory_map_check_leaving_out_an_address_the_facts_saw_is_contradicted() {
        let mut objs = objects::Objs::default();
        objs.objects.push((0x1000, 0x10ff, vec![0x1000]));
        objs.machine.insert(
            (0x1000, 0xb1, 2),
            (
                0,
                Iv {
                    lo: 0x1000,
                    hi: 0x10ff,
                },
            ),
        );
        let inside = vec![(0x1000, false, vec![0xfb, 0xfc, 0x1010, 0x1020])];
        assert!(contradicted(&zpy(), &objs, &inside).is_empty());
        let past = vec![(0x1000, false, vec![0xfb, 0xfc, 0x1010, 0x18d3])];
        assert_eq!(
            contradicted(&zpy(), &objs, &past),
            [(0x1000, 0xb1, 2)].into_iter().collect()
        );
    }

    #[test]
    fn a_pointer_object_a_load_through_its_pair_reads_below_is_left() {
        let mut objs = objects::Objs::default();
        objs.objects.push((0x199d, 0x1b98, Vec::new()));
        let c = objects::ObjChk {
            q: 0xfb,
            obj: 0,
            flag: None,
            of: objects::Of::PtrY,
        };
        objs.pre.insert(0x0ff0, vec![c]);
        let above = vec![(0x1000, false, vec![0xfb, 0xfc, 0x19a0, 0x1c00])];
        assert!(left_objects(&zpy(), &objs, &above).is_empty());
        let below = vec![(0x1000, false, vec![0xfb, 0xfc, 0x1117, 0x19a0])];
        assert_eq!(
            left_objects(&zpy(), &objs, &below),
            [0].into_iter().collect()
        );
    }
}
