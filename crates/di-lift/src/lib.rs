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

use analysis::{discover, is_stack_op, page1_check, AccessKey, Check, Flow, Iv, Vars};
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
    /// holding the pair at `g` plus `delta` (`deity_informant.postinit`). The entries read `g`.
    pub alias: Vec<(u16, u16, u16)>,
    /// Bytes the host's init stored that hold one value after it on every run, the image's:
    /// data the program has past its image, as the bytes of `free` are (*Init*).
    pub held: Vec<u16>,
    /// Hold constant the bytes of `free` holding one value on every run that no store of the
    /// program may write ([`analysis::Hold`]): `held`, `known` and `driven` (where given) are
    /// taken from them, `free` and `played` without them.
    pub hold: bool,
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
    /// The store instructions made only inside their table objects (a translation's table
    /// extents): none is forwarded into a load ([`ir::mem::GUARD`]).
    pub guarded: Vec<u16>,
}

impl Opts {
    /// These options with the bytes `h` holds constant: `held` those, `known` and `driven`
    /// (where given) the bytes of `free` of one value it lets go, `free` and `played` the
    /// others.
    fn holding(&self, h: &analysis::Hold) -> Opts {
        let known = h.known();
        Opts {
            free: h.free(),
            held: h.held.ones().map(|a| a as u16).collect(),
            driven: self.driven.as_ref().map(|_| known.clone()),
            played: (self.played.iter())
                .filter(|e| !h.held.contains(e.0 as usize))
                .cloned()
                .collect(),
            known,
            hold: false,
            ..self.clone()
        }
    }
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
            hold: false,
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
            guarded: Vec::new(),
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
/// in each configuration its calls were seen in. The instruction starts of `given` are
/// functions besides those `g`'s own calls and shared tails make.
#[allow(clippy::too_many_arguments)]
pub fn plan(
    img: &[u8; 0x10000],
    g: &analysis::Graph,
    entries: &[u16],
    facts: &Facts,
    bank: Option<&BankMap>,
    volatile: &[(u32, u32)],
    fold: bool,
    given: &FxHashSet<u16>,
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
    func::plan_all(
        g,
        &roots,
        &func::Seen::new(facts, banned, bank),
        fold,
        given,
    )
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
    for ((pc, _, _), _, a) in g.vars.accesses().filter(|(_, _, a)| a.store) {
        match g.addr_sets.get(&(pc, true)) {
            Some(set) => late.extend(set.iter().map(|&x| x as usize)),
            None => late.insert_range(a.addr.lo as usize..a.addr.hi.min(0xffff) as usize + 1),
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

/// The accesses `(pc, store, runs)` of `g` into the data block ([`objects::Objs::data`]):
/// per instruction start and kind the runs its accesses lie in, ascending.
fn data_accesses(g: &analysis::Graph) -> Vec<ir::AddrSet> {
    let mut m: std::collections::BTreeMap<(u16, bool), std::collections::BTreeSet<(u32, u32)>> =
        Default::default();
    for (k, rs) in &g.objs.data {
        m.entry((k.0, g.vars.access(*k).is_some_and(|a| a.store)))
            .or_default()
            .extend(rs);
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

/// The runs `[lo, hi)` of object `j` of `objs` (`whole` when it has no parts) and its
/// stride.
fn obj_runs(objs: &objects::Objs, j: u16, whole: (u32, u32)) -> (Vec<(u32, u32)>, u32) {
    let s = objs.stride.get(&j).copied().unwrap_or(1);
    (objs.parts.get(&j).cloned().unwrap_or(vec![whole]), s)
}

/// The first byte of the last whole entry of stride `s` in the run `[lo, hi)`.
fn last_entry(lo: u32, hi: u32, s: u32) -> u32 {
    lo + (hi - lo) / s * s - s
}

/// The memory map's accesses of `g` at the planned `starts` (ascending) per instruction start
/// ([`ir::Program::overruns`]), with `last` each run's last entry.
fn overruns(g: &analysis::Graph, starts: &[u16], last: bool) -> Vec<ir::Overrun> {
    type Runs = (Vec<(u32, u32, u32)>, Iv);
    let mut by: std::collections::BTreeMap<u16, Runs> = Default::default();
    for (key, &(obj, run)) in
        (g.objs.machine.iter()).filter(|e| starts.binary_search(&e.0 .0).is_ok())
    {
        let (rs, s) = obj_runs(&g.objs, obj, (run.lo, run.hi + 1));
        let full = Iv { lo: 0, hi: 0xffff };
        let t = (g.objs.taken.get(key).copied())
            .filter(|t| t.hi <= 0xffff)
            .unwrap_or(full);
        let e = by.entry(key.0).or_insert((Vec::new(), t));
        e.0.extend(rs.into_iter().map(|(lo, hi)| (lo, hi, s)));
        e.1 = vsa::hull(e.1, t);
    }
    (by.into_iter())
        .map(|(pc, (rs, t))| {
            let rs = sorted_set(rs);
            // With last entries each run keeps its own, in step with its run.
            let ok = rs.iter().map(|r| (r.0, r.1));
            let ok: Vec<(u32, u32)> = match last {
                true => ok.collect(),
                false => merged(ok),
            };
            let ok = ok.into_iter().map(|r| (r.0, r.1 - 1)).collect();
            let ends = (rs.iter())
                .filter(|_| last)
                .map(|&(lo, hi, s)| (last_entry(lo, hi, s), s));
            (pc, ok, (t.lo, t.hi), ends.collect())
        })
        .collect()
}

/// Per object of `g`, its runs' last entries ([`ir::Program::last`]).
fn last_entries(g: &analysis::Graph) -> Vec<Vec<(u32, u32, u32)>> {
    (g.objs.objects.iter().enumerate())
        .map(|(j, &(lo, hi, _))| {
            let (rs, s) = obj_runs(&g.objs, j as u16, (lo as u32, hi as u32 + 1));
            (rs.into_iter())
                .map(|(lo, hi)| (hi - 1, last_entry(lo, hi, s), s))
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

/// Per access of an instruction the facts give addresses for, the hull of those its own
/// interval holds (an indirect load's pointer bytes apart from its data).
fn ran_hulls(g: &analysis::Graph, ran: &[(u16, bool, Vec<u16>)]) -> FxHashMap<AccessKey, Iv> {
    let mut out = FxHashMap::default();
    for (pc, store, at) in ran {
        for v in g.vars.at(*pc) {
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
) -> FxHashSet<AccessKey> {
    let mut by: FxHashMap<(u16, bool), &[u16]> = FxHashMap::default();
    for (pc, store, at) in ran {
        by.insert((*pc, *store), at);
    }
    let inside = |k: &AccessKey, run: Iv| {
        let Some(v) = vars.var(k.0, k.1) else {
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
        for v in vars.at(*pc) {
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
    own: &FxHashMap<AccessKey, Iv>,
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

/// The constant code bytes of instructions the run facts cut off (those of `uncut`, the
/// program's discovery without them, that `g` holds no instruction of and stores to none):
/// they stay code, as the bytes of the instructions that ran.
fn unran(uncut: &analysis::Graph, g: &analysis::Graph) -> FixedBitSet {
    let mut c = uncut.code.clone();
    for x in [
        &uncut.cells,
        &uncut.rom_code,
        &g.code,
        &g.cells,
        &g.rom_code,
    ] {
        c.difference_with(x);
    }
    c
}

/// Per instruction start, the transfers of `uncut` into it by a fall-through, a branch or a
/// jump that are not among the run facts' `arms`, in no copy of a class of copies (`copies`)
/// either: an arm any copy takes is the class's.
fn joins(
    uncut: &analysis::Graph,
    arms: &FxHashSet<(u16, u16)>,
    copies: &FxHashMap<u16, Vec<Option<u16>>>,
) -> FxHashMap<u16, u32> {
    let taken = |q: u16, t: u16| {
        arms.contains(&(q, t))
            || (copies.get(&q).zip(copies.get(&t))).is_some_and(|(a, b)| {
                a.len() == b.len()
                    && (a.iter().zip(b))
                        .any(|e| matches!(e, (Some(x), Some(y)) if arms.contains(&(*x, *y))))
            })
    };
    let mut out: FxHashMap<u16, u32> = FxHashMap::default();
    for (&pc, vs) in &uncut.vars {
        let mut to: Vec<u16> = (vs.iter())
            .flat_map(|v| match &v.flow {
                Flow::Next(_) | Flow::Br { .. } | Flow::Jmp(_) => analysis::flow_succs(&v.flow),
                _ => Vec::new(),
            })
            .collect();
        to.sort_unstable();
        to.dedup();
        for t in to.into_iter().filter(|&t| !taken(pc, t)) {
            *out.entry(t).or_default() += 1;
        }
    }
    out
}

/// A bit set over the address space holding `xs`.
fn addr_bits(xs: impl IntoIterator<Item = u16>) -> FixedBitSet {
    let mut b = FixedBitSet::with_capacity(0x10000);
    b.extend(xs.into_iter().map(usize::from));
    b
}

/// One lift's inputs as its phases take them.
struct Cx<'a> {
    inp: analysis::Input<'a>,
    /// The entries' pcs.
    roots: Vec<u16>,
    opts: &'a Opts,
    held: FixedBitSet,
}

impl<'a> Cx<'a> {
    fn new(
        img: &'a [u8; 0x10000],
        entries: &[Entry],
        volatile: &'a [(u32, u32)],
        facts: &Facts,
        opts: &'a Opts,
        bank: Option<&'a BankMap>,
    ) -> Self {
        let loads = (opts.ran_accesses.iter())
            .filter(|e| !e.1)
            .map(|e| (e.0, e.2.clone()));
        let facts = Facts {
            loads: sorted(loads),
            ..facts.clone()
        };
        Cx {
            roots: entries.iter().map(|e| e.pc).collect(),
            inp: analysis::Input::new(img, declared(entries), facts, volatile, opts, bank),
            opts,
            held: addr_bits(opts.held.iter().copied()),
        }
    }

    /// Copies of one routine are folded into an instance function ([`Opts::fold`]).
    fn fold(&self) -> bool {
        self.opts.fold && !self.opts.cycles && self.inp.facts.starts.is_empty()
    }

    /// Per byte of `xs`, the driver loop starts where it may hold what init left it
    /// ([`vsa::unread`]).
    fn unread(
        &self,
        g: &analysis::Graph,
        matched: bool,
        zeroed: &FixedBitSet,
        xs: &[u16],
    ) -> FxHashMap<u16, FixedBitSet> {
        let mut written = g.written.clone();
        written.union_with(&self.held);
        let (none, ran) = (FixedBitSet::new(), once::Ran::default());
        let given = vsa::Given {
            drive: self.opts.driven.as_deref(),
            ..self.inp.given(&none, &written, &g.aimed, &ran, zeroed)
        };
        vsa::unread(&g.img, &g.cells, &g.vars, matched, &g.disp, &given, xs)
    }

    /// Places the pointer objects of `g` and narrows its accesses to them; or, under
    /// [`Opts::overrun_zero`], the loads beyond `zeroed` that may read 0 outside their objects,
    /// which the analysis must take first.
    fn place(
        &self,
        g: &mut analysis::Graph,
        matched: bool,
        zeroed: &FixedBitSet,
        runs: Option<&Runs>,
    ) -> Option<Vec<usize>> {
        let (o, volatile, free) = (self.opts, self.inp.volatile, &self.inp.free);
        let static_sp = o.entry_sp.is_some();
        // Declared entry SP: the windows also keep pointers out of the volatile pages.
        let zones = match static_sp {
            true => ptr::zones(volatile),
            false => vec![ptr::PAGE1],
        };
        let seeds = match static_sp && !g.runs.is_empty() {
            true => {
                let mut known = self.held.clone();
                if let Some((lo, hi)) = o.loaded {
                    known.insert_range(lo as usize..(hi as usize).min(0x10000));
                }
                objects::seeds(g, free, &known, volatile, self.inp.bank)
            }
            false => Default::default(),
        };
        objects::seat(g, &seeds);
        let hr = objects::held(o.loaded, &g.written, &o.holds, volatile);
        if let Some(h) = hr.filter(|_| o.overrun_last) {
            g.owned = tables::tables(g, &self.roots, h);
            // Pointers of entries from start states read their regions of the states' data
            // ([`pcells`]).
            if o.started && static_sp && !o.once {
                let blocks = objects::data_block(
                    g,
                    Iv {
                        lo: h.0,
                        hi: h.1 - 1,
                    },
                );
                let played: FxHashMap<u16, Vec<u8>> = match o.played.is_empty() {
                    true => free.clone(),
                    false => o.played.iter().cloned().collect(),
                };
                g.regions = pcells::regions(g, &self.inp.entries, &blocks, h, &played);
            }
        }
        let unread = |xs: &[u16]| self.unread(g, matched, zeroed, xs);
        let ask = objects::Ask {
            roots: &self.roots,
            volatile,
            bank: self.inp.bank,
            held: hr,
            seeds: &seeds,
            free,
            init: &self.held,
            machine: (static_sp && !o.once && self.inp.bank.is_none()).then_some(o.started),
            unread: &unread,
            zero: o.overrun_zero,
        };
        let (mut objs, mut proven) = objects::objects(g, &ask);
        if runs.is_some() {
            refute(&g.vars, &mut objs, &mut proven, &o.ran_accesses);
        }
        if o.overrun_zero {
            let more = zero_loads(g, &objs, zeroed, o.overrun_last);
            if !more.is_empty() {
                return Some(more);
            }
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
        g.prot = ptr::protect(
            g,
            &self.inp.facts,
            volatile,
            &zones,
            &self.roots,
            self.inp.bank,
        );
        g.zones = zones;
        if static_sp {
            zone_checks(g, free);
        }
        None
    }
}

/// Drops what the run facts (`ran`) refute: the memory map's and the dominating checks'
/// accesses they place outside their bytes ([`contradicted`]) and the objects loads through
/// their checked pairs leave ([`left_objects`]), with the bounds proven from either.
fn refute(
    vars: &FxHashMap<u16, Vec<analysis::Var>>,
    objs: &mut objects::Objs,
    proven: &mut objects::Proven,
    ran: &[(u16, bool, Vec<u16>)],
) {
    let gone = contradicted(vars, objs, ran);
    for k in &gone {
        objs.machine.remove(k);
        objs.taken.remove(k);
        objs.data.remove(k);
        objs.covered.remove(k);
    }
    let left = left_objects(vars, objs, ran);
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
    proven.retain(|e| !gone.contains(&e.0) && !served.contains(&e.0 .0));
}

/// The instruction starts of the loads the memory map bounds, beyond `zeroed`, that read 0
/// outside their objects; with last entries, those that may read below their object's first
/// run.
fn zero_loads(
    g: &analysis::Graph,
    objs: &objects::Objs,
    zeroed: &FixedBitSet,
    last: bool,
) -> Vec<usize> {
    (objs.machine.iter())
        .filter(|(k, _)| !zeroed.contains(k.0 as usize))
        .filter(|(k, &(obj, _))| {
            let lo = objs.objects[obj as usize].0 as u32;
            !last || objs.taken.get(k).is_none_or(|t| t.lo < lo)
        })
        .filter(|(k, _)| g.vars.access(**k).is_some_and(|a| !a.store))
        .map(|(k, _)| k.0 as usize)
        .collect()
}

/// What the run facts ([`Opts::ran`]) give beyond the instructions that ran: an instruction of
/// a class of copies runs where its copy in any of them ran, so the copies fold into one
/// function. What only another copy's run shows is recorded.
struct Runs {
    /// The instructions taken to have run: those that ran and their class copies.
    executed: FixedBitSet,
    /// The instructions that ran.
    ran: FixedBitSet,
    /// The program's discovery without the run facts.
    uncut: analysis::Graph,
    /// The copies taken to have run only for another's run, and their copy index.
    class_run: Vec<(u16, u16)>,
    /// The nodes of classes some of whose copies ran and some not.
    mixed: Vec<Vec<Option<u16>>>,
    /// The entries of the functions `uncut` plans that ran: a branch arm no run takes leaves
    /// the code where the machine code puts it, so the functions are the program's own.
    entries: FxHashSet<u16>,
    /// The call sites of each function `uncut` plans, by entry ([`Function::sites`]).
    sites: FxHashMap<u16, u32>,
    /// Per instruction of a class of copies, every copy's instruction (`None`: a copy without
    /// it).
    copies: FxHashMap<u16, Vec<Option<u16>>>,
}

impl Runs {
    fn new(cx: &Cx) -> Option<Self> {
        let ran = addr_bits(cx.opts.ran.as_ref()?.iter().copied());
        let uncut = discover(
            &cx.inp,
            true,
            None,
            &FixedBitSet::with_capacity(0x10000),
            None,
        );
        let plans = plan(
            &uncut.img,
            &uncut,
            &cx.roots,
            &cx.inp.facts,
            cx.inp.bank,
            cx.inp.volatile,
            cx.fold(),
            &FxHashSet::default(),
        );
        let entries = (plans.iter().skip(cx.roots.len()))
            .filter(|p| p.inst.is_none() && ran.contains(p.pc as usize))
            .map(|p| p.pc)
            .collect();
        let mut sites: FxHashMap<u16, u32> = FxHashMap::default();
        for f in (plans.iter().filter(|p| p.inst.is_none())).flat_map(|p| p.callees()) {
            *sites.entry(f.0).or_default() += 1;
        }
        let mut runs = Runs {
            executed: ran.clone(),
            ran,
            uncut,
            class_run: Vec::new(),
            mixed: Vec::new(),
            entries,
            sites,
            copies: FxHashMap::default(),
        };
        if cx.fold() && cx.inp.bank.is_none() {
            runs.classes(&cx.roots);
        }
        Some(runs)
    }

    /// Takes every copy of a class node to have run where one did.
    fn classes(&mut self, roots: &[u16]) {
        let calls: FxHashSet<u16> = (self.uncut.vars.values().flatten())
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                _ => Vec::new(),
            })
            .collect();
        for c in inst::find(&self.uncut, roots, &calls) {
            for n in &c.nodes {
                for p in n.pcs.iter().flatten() {
                    self.copies.insert(*p, n.pcs.clone());
                }
                let ran = |p: &u16| self.ran.contains(*p as usize);
                let pcs = n.pcs.iter().flatten();
                if pcs.clone().all(ran) || !pcs.clone().any(ran) {
                    continue;
                }
                self.mixed.push(n.pcs.clone());
                for (k, p) in n.pcs.iter().enumerate() {
                    if let Some(p) = p.filter(|p| !ran(p)) {
                        self.executed.insert(p as usize);
                        self.class_run.push((p, k as u16));
                    }
                }
            }
        }
        self.class_run.sort_unstable();
    }

    /// Gives `g` the run facts' arms, the code they cut off and the bounds of the addresses
    /// they record.
    fn apply(&self, g: &mut analysis::Graph, opts: &Opts) {
        let arms: FxHashSet<(u16, u16)> = opts.ran_edges.iter().copied().collect();
        g.joins = joins(&self.uncut, &arms, &self.copies);
        g.arms = Some(arms);
        g.unran = unran(&self.uncut, g);
        let own = ran_hulls(g, &opts.ran_accesses);
        for n in &self.mixed {
            g.guarded.extend(class_guard(g, n, &self.ran, &own));
        }
        // Copies of a class only some of which ran keep the bounds they share, so they fold.
        let mixed: FxHashSet<u16> = self.mixed.iter().flatten().flatten().copied().collect();
        for (&key, &h) in own.iter().filter(|e| !mixed.contains(&e.0 .0)) {
            let base = g.proven.get(&key).map_or(h, |e| e.1);
            vsa::prove(&mut g.proven, key, (h, base));
        }
    }
}

/// The functions planned over an analysed program and where their stack bytes live.
struct Layout {
    g: analysis::Graph,
    plans: Vec<func::Plan>,
    /// Function index of each callee per entry configuration.
    fidx: FxHashMap<(u16, u8), u32>,
    /// Per function, the functions it calls.
    callees: Vec<Vec<u32>>,
    /// Per function, the functions it reaches through one or more calls.
    reach: Vec<FixedBitSet>,
    /// Functions in a call-graph cycle.
    recursive: FixedBitSet,
    /// The `[lo, hi]` page-1 addresses each instruction reached in the facts.
    seen: FxHashMap<u16, (u16, u16)>,
    /// Per function, the slot indices whose stack bytes it may keep in slot registers.
    slots: Vec<FixedBitSet>,
    /// Unguarded page-1 accesses that may hit a stack byte kept out of memory.
    sites: usize,
    /// Only pushes and pulls reach page 1.
    private: bool,
}

impl Layout {
    fn new(cx: &Cx, g: analysis::Graph, given: &FxHashSet<u16>) -> Self {
        let (img, entries) = (&g.img, cx.inp.entries.len());
        let mut plans = plan(
            img,
            &g,
            &cx.roots,
            &cx.inp.facts,
            cx.inp.bank,
            cx.inp.volatile,
            cx.fold(),
            given,
        );
        let fidx: FxHashMap<(u16, u8), u32> = (plans.iter().enumerate().skip(entries))
            .filter(|(_, p)| p.inst.is_none())
            .map(|(i, p)| ((p.pc, p.entry[0]), i as u32))
            .collect();
        let ifidx = inst_index(&plans);
        let callees: Vec<Vec<u32>> = (plans.iter())
            .map(|p| {
                (p.callees().map(|k| fidx[&k]))
                    .chain(p.insts.values().map(|c| ifidx[c.class as usize]))
                    .collect()
            })
            .collect();
        let reach = reachable(&callees);
        let mut recursive = FixedBitSet::with_capacity(plans.len());
        recursive.extend((0..plans.len()).filter(|&i| reach[i].contains(i)));
        let seen: FxHashMap<u16, (u16, u16)> = (cx.inp.facts.page1.iter())
            .map(|&(p, lo, hi)| (p, (lo, hi)))
            .collect();
        for p in plans.iter_mut().take(entries) {
            specialize(cx, &g, &seen, p);
        }
        // Slots: the bytes a function pushes, except in an outermost plan those an access other
        // than a push or pull may hit and those a pull may read before the call pushed them.
        let slots: Vec<FixedBitSet> = (plans.iter().enumerate())
            .map(|(i, p)| {
                if recursive.contains(i) {
                    return FixedBitSet::with_capacity(0x100);
                }
                let mut s = p.pushed(&g);
                if p.top {
                    s.difference_with(&exposed(img, &g, p, &seen));
                    s.difference_with(&p.pulled_unpushed(&g));
                }
                s
            })
            .collect();
        let sites: usize = (plans.iter().zip(&slots))
            .map(|(p, s)| sites(img, &g, p, s, &seen))
            .sum();
        let private = !cx
            .inp
            .volatile
            .iter()
            .any(|&(lo, hi)| lo < 0x200 && 0x100 < hi)
            && !g.code.ones().any(|a| (0x100..0x200).contains(&a))
            && plans
                .iter()
                .all(|p| p.nodes.keys().all(|k| k.1 != H::Unknown))
            && sites == 0;
        Layout {
            g,
            plans,
            fidx,
            callees,
            reach,
            recursive,
            seen,
            slots,
            sites,
            private,
        }
    }

    /// Whether variant `v` at `pc`, other than a push or pull, has a load `page1` holds for
    /// (or jumps through a pointer in page 1), and whether a store it holds for.
    fn page1(
        &self,
        pc: u16,
        v: &analysis::Var,
        page1: impl Fn(&analysis::Access) -> bool,
    ) -> (bool, bool) {
        let mut out = (false, false);
        if !is_stack_op(v.op) {
            for a in v.acc.iter().filter(|a| !a.dummy && page1(a)) {
                *(if a.store { &mut out.1 } else { &mut out.0 }) = true;
            }
            out.0 |=
                matches!(v.flow, Flow::JmpInd(_)) && ind_ptr(&self.g.img, &self.g, pc).0.page1();
        }
        out
    }

    /// The variants of the instructions function `p` plans, by pc.
    fn vars<'s>(&'s self, p: &'s func::Plan) -> impl Iterator<Item = (u16, &'s analysis::Var)> {
        p.pcs()
            .flat_map(move |pc| self.g.vars[&pc].iter().map(move |v| (pc, v)))
    }

    /// Callees whose returns check their return address: those whose calls may store into
    /// page 1 when the stack is not private.
    fn ret_guard(&self) -> FixedBitSet {
        let mut stores = FixedBitSet::with_capacity(self.plans.len());
        if !self.private {
            let win = &self.g.prot.win;
            stores.extend((self.plans.iter().enumerate()).filter_map(|(i, p)| {
                let mut vs = self.vars(p);
                vs.any(|(pc, v)| self.page1(pc, v, |a| a.page1(win)).1)
                    .then_some(i)
            }));
        }
        let mut out = stores.clone();
        out.extend((0..self.plans.len()).filter(|&i| !self.reach[i].is_disjoint(&stores)));
        out
    }

    /// Stack bytes below SP are not in memory while the stack is private and a deopt cannot
    /// restore those of returned frames, so pushes also store where a load, whatever the
    /// facts saw and the pointer windows assume, may reach page 1: a read of them is then
    /// exact. A static lift (declared entry SP) relies on its windows and zone checks.
    fn shadow(&self, entry_sp: Option<u8>) -> bool {
        let win = &self.g.prot.win;
        let page1 = |a: &analysis::Access| match entry_sp {
            Some(_) => a.page1(win),
            None => a.addr.page1(),
        };
        self.private
            && (self.plans.iter().flat_map(|p| self.vars(p)))
                .any(|(pc, v)| self.page1(pc, v, page1).0)
    }

    /// The constant code bytes: code the program does not write nor the bank map's ROM holds,
    /// and the code the run facts cut off.
    fn constcode(&self) -> FixedBitSet {
        let g = &self.g;
        let mut c = g.code.clone();
        c.difference_with(&g.cells);
        c.difference_with(&g.rom_code);
        c.union_with(&g.unran);
        c
    }

    /// The instruction starts the functions plan (every copy's of an instance function),
    /// ascending.
    fn starts(&self) -> Vec<u16> {
        let nodes = self.plans.iter().flat_map(|p| p.nodes.keys().map(|k| k.0));
        let copies = (self.plans.iter().filter_map(|p| p.inst.as_ref())).flat_map(|x| {
            x.c.nodes
                .iter()
                .flat_map(|n| n.pcs.iter().flatten().copied())
        });
        sorted_set(nodes.chain(copies))
    }

    /// The bytes of the planned instructions `starts` and the code the run facts cut off. An
    /// instruction that never ran keeps its bytes the program's code.
    fn planned(&self, starts: &[u16]) -> FixedBitSet {
        let g = &self.g;
        let mut planned = g.unran.clone();
        for &pc in starts {
            for v in &g.vars[&pc] {
                let op = match g.cut.contains(pc as usize) {
                    true => g.img[pc as usize],
                    false => v.op,
                };
                for i in 0..di_pcode::Template::of(op).len as u16 {
                    planned.insert(pc.wrapping_add(i) as usize);
                }
            }
        }
        planned
    }
}

/// An entry called at one SP is specialized to it when that keeps more of its pushes out of
/// memory; to the declared entry SP always.
fn specialize(cx: &Cx, g: &analysis::Graph, seen: &FxHashMap<u16, (u16, u16)>, p: &mut func::Plan) {
    let img = &g.img;
    if let Some(s) = cx.opts.entry_sp {
        p.refine(g, img, s);
        return;
    }
    let sp = cx.inp.facts.entry_sp.iter().find(|e| e.0 == p.pc);
    let Some(&[s]) = sp.map(|e| &e.1[..]) else {
        return;
    };
    let pushed = p.pushed(g);
    let kept = |q: &func::Plan| {
        let mut k = pushed.clone();
        k.difference_with(&exposed(img, g, q, seen));
        k.count_ones(..)
    };
    let mut r = p.clone();
    r.refine(g, img, s);
    if kept(&r) > kept(p) {
        *p = r;
    }
}

/// Per function, the functions it reaches through one or more calls.
fn reachable(callees: &[Vec<u32>]) -> Vec<FixedBitSet> {
    (0..callees.len())
        .map(|i| {
            let mut seen = FixedBitSet::with_capacity(callees.len());
            let mut work: Vec<u32> = callees[i].clone();
            while let Some(c) = work.pop() {
                if !seen.put(c as usize) {
                    work.extend(&callees[c as usize]);
                }
            }
            seen
        })
        .collect()
}

/// Analyses and plans the program, again without the facts' stack heights when they leave
/// the stack in memory; under [`Opts::overrun_zero`], again for as long as the analysis
/// takes more loads to read 0 outside their objects.
/// With `hold`, None where a store of the program may write a byte it holds
/// ([`analysis::Hold::settle`]): the lift is to start again from what it holds then.
fn layout(cx: &Cx, runs: Option<&Runs>, mut hold: Option<&mut analysis::Hold>) -> Option<Layout> {
    let o = cx.opts;
    let mut matched = true;
    let mut zeroed = FixedBitSet::with_capacity(0x10000);
    loop {
        let reach = o.entry_sp.map(|_| vsa::Wanted {
            held: &cx.held,
            driven: o.driven.as_deref(),
        });
        let mut g = discover(&cx.inp, matched, reach, &zeroed, runs.map(|r| &r.executed));
        if let Some(r) = runs {
            r.apply(&mut g, o);
        }
        if let Some(more) = cx.place(&mut g, matched, &zeroed, runs) {
            zeroed.extend(more);
            continue;
        }
        if hold.as_deref_mut().is_some_and(|h| h.settle(&g)) {
            return None;
        }
        let none = FxHashSet::default();
        let l = Layout::new(cx, g, runs.map_or(&none, |r| &r.entries));
        if l.private || !matched {
            return Some(l);
        }
        matched = false;
    }
}

/// The registers each entry is tested on at its start: those the host checks are taken, not
/// tested ([`Opts::checked`]).
fn tested(entries: &[Entry], checked: bool) -> Vec<Entry> {
    (entries.iter())
        .map(|e| Entry {
            regs: (e.regs.iter())
                .filter(|r| !checked || r.0 > di_pcode::reg::Y)
                .cloned()
                .collect(),
            ..e.clone()
        })
        .collect()
}

/// The port registers every call of the outermost plan `p` was seen entered with, when they
/// were always the same.
fn entry_port(facts: &Facts, p: &func::Plan) -> Option<(u8, u8)> {
    let e = facts.entry_port.iter().find(|e| e.0 == p.pc && p.top)?;
    match e.1[..] {
        [r] => Some(r),
        _ => None,
    }
}

/// Optimizes `fs`, with callee summaries where deopts may leave registers dead (no cycles),
/// and records what each may define.
fn optimize(fs: &mut [Function], cx: &opt::Ctx) {
    let run = |fs: &mut [Function], cx: &opt::Ctx| {
        (fs.iter_mut().enumerate()).for_each(|(i, f)| opt::optimize(f, cx, i))
    };
    run(fs, cx);
    let sums = (!cx.cycles && fs.len() > 1).then(|| opt::summarize(fs, cx));
    let cx = opt::Ctx {
        sums: sums.as_deref(),
        ..*cx
    };
    if sums.is_some() {
        run(fs, &cx);
    }
    let defs = opt::summarize(fs, &cx);
    for (f, s) in fs.iter_mut().zip(defs) {
        f.maydef = Some(s.maydef);
    }
}

/// [`lift_with`] over memory seen through `bank` (flat when `None`).
pub fn lift_banked(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
    bank: Option<&BankMap>,
) -> Program {
    let mut hold = opts.hold.then(|| analysis::Hold::new(&opts.free));
    loop {
        let o = hold
            .as_ref()
            .map_or_else(|| opts.clone(), |h| opts.holding(h));
        if let Some(p) = lift_holding(img, entries, volatile, facts, o, bank, hold.as_mut()) {
            return p;
        }
    }
}

/// [`lift_banked`] with the bytes `hold` holds, where given; None where the lift lets go of
/// some ([`layout`]).
fn lift_holding(
    img: &[u8; 0x10000],
    entries: &[Entry],
    volatile: &[(u32, u32)],
    facts: &Facts,
    opts: Opts,
    bank: Option<&BankMap>,
    hold: Option<&mut analysis::Hold>,
) -> Option<Program> {
    let cx = Cx::new(img, entries, volatile, facts, &opts, bank);
    let runs = Runs::new(&cx);
    let l = layout(&cx, runs.as_ref(), hold)?;
    let (g, plans, private) = (&l.g, &l.plans, l.private);
    let img: &[u8; 0x10000] = &g.img;
    let mut promote = FixedBitSet::with_capacity(plans.len());
    if private {
        promote.insert_range(..);
        promote.difference_with(&l.recursive);
    }
    let kept_bytes = (plans.iter().zip(&l.slots).enumerate().take(entries.len()))
        .map(|(i, (p, s))| {
            let mut k = p.pushed(g);
            if promote.contains(i) {
                k.difference_with(s);
            }
            k.count_ones(..)
        })
        .sum();
    let constcode = l.constcode();
    let mut constant = constcode.clone();
    constant.extend(g.tables.iter().map(|&a| a as usize));
    let sh = emit::Shared {
        zero: opts.overrun_zero,
        guarded: opts.guarded.iter().copied().collect(),
        stack: (opts.entry_sp)
            .filter(|_| private)
            .map(|s| extent(plans, &l.fidx, g, s)),
        img,
        g,
        volatile,
        constcode: emit::prefix(&constant),
        private,
        shadow: l.shadow(opts.entry_sp),
        cont: continuations(plans, &l.fidx, &promote, bank.is_some()),
        promote,
        recursive: l.recursive.clone(),
        cycles: opts.cycles,
        ifidx: inst_index(plans),
        fidx: l.fidx.clone(),
        bank,
        ret_guard: l.ret_guard(),
        above: (plans.iter().enumerate())
            .filter(|p| p.1.above)
            .map(|p| p.0)
            .collect(),
        slots: l.slots.clone(),
        carries: carry::alloc(g, plans, &l.callees, &l.recursive),
        seen: l.seen.clone(),
        sensitive: opts.sensitive.as_deref(),
        alias: aliases(g, &opts.alias),
        read: {
            let mut r = g.cells.clone();
            r.union_with(&cx.held);
            r
        },
    };
    let mut stats = Stats {
        cells: g.cells.count_ones(..),
        opcode_cells: (g.cells.ones())
            .filter(|&a| g.vars.contains_key(&(a as u16)))
            .count(),
        code_bytes: constcode.count_ones(..),
        stack_private: private,
        instances: plans.iter().filter(|p| p.inst.is_some()).count(),
        instance_copies: (plans.iter().filter_map(|p| p.inst.as_ref()))
            .map(|x| x.c.copies())
            .sum(),
        page1_sites: l.sites,
        sp_guards: plans.iter().filter(|p| p.sp.is_some()).count(),
        kept_bytes,
        unknown_heights: (plans.iter())
            .map(|p| p.nodes.keys().filter(|k| k.1 == H::Unknown).count())
            .sum(),
        split_nodes: plans.iter().map(|p| p.nodes.len() - p.pcs().count()).sum(),
        recursive: l.recursive.count_ones(..),
        unreached: (facts.starts.iter())
            .filter(|s| !g.vars.contains_key(s))
            .count(),
        calls: l.callees.iter().map(Vec::len).sum(),
        ..Stats::default()
    };
    let tested = tested(&cx.inp.entries, opts.checked);
    let mut functions: Vec<Function> = (plans.iter().enumerate())
        .map(|(i, p)| {
            let (mut f, n) = emit::emit(&sh, p, tested.get(i), entry_port(facts, p), i);
            why::imply(&mut f);
            if p.inst.is_none() {
                f.sites = runs
                    .as_ref()
                    .and_then(|r| r.sites.get(&p.pc))
                    .map_or(0, |&n| n);
            }
            stats.tally(&n);
            stats.emitted_ops += f.blocks.iter().map(|b| b.ops.len()).sum::<usize>();
            f
        })
        .collect();
    if opts.optimize {
        let cx = opt::Ctx {
            img,
            constcode: &constcode,
            volatile,
            cycles: opts.cycles,
            sums: None,
            steady: &g.steady,
        };
        optimize(&mut functions, &cx);
    }
    let chains: Vec<(u32, wide::Chain)> = (functions.iter().enumerate())
        .flat_map(|(i, f)| {
            (f.chains.iter().cloned())
                .chain(wide::recognize(f))
                .map(move |c| (i as u32, c))
        })
        .collect();
    let ops = || {
        functions
            .iter()
            .flat_map(|f| &f.blocks)
            .flat_map(|b| &b.ops)
    };
    stats.blocks = functions.iter().map(|f| f.blocks.len()).sum();
    if !opts.cycles {
        stats.budget_checks = (functions.iter())
            .map(|f| opt::budget_points(f).count_ones(..))
            .sum();
    }
    stats.ops = ops().count();
    stats.chains = chains.len();
    stats.fused_chains = chains.iter().filter(|c| c.1.fused).count();
    stats.stack_ops = ops()
        .filter(|o| matches!(o.opc, di_pcode::Opc::Load | di_pcode::Opc::Store))
        .filter(|o| o.aux & ir::mem::STACK != 0)
        .count();
    let class_arms = sorted_set(functions.iter().flat_map(|f| f.class_arms.iter().copied()));
    let starts = l.starts();
    let planned = l.planned(&starts);
    let mut code = constcode;
    code.intersect_with(&planned);
    code.extend(g.tables.iter().map(|&a| a as usize));
    Some(Program {
        functions,
        stats,
        chains,
        class_arms,
        class_run: runs.map(|r| r.class_run).unwrap_or_default(),
        code: code.ones().map(|a| (a as u16, img[a])).collect(),
        ..export(&cx, &l, starts, &planned)
    })
}

/// The parts of the program `l` lays out that describe its analysis, at the instruction
/// starts its functions plan and the bytes of their instructions ([`Layout::planned`]).
fn export(cx: &Cx, l: &Layout, starts: Vec<u16>, planned: &FixedBitSet) -> Program {
    let (g, opts) = (&l.g, cx.opts);
    let at = |pc: u16| starts.binary_search(&pc).is_ok();
    let data = data_accesses(g);
    let regions = g.regions.of.iter().filter(|(k, _)| at(k.0));
    let mut exact: std::collections::BTreeMap<u16, Option<(u32, u32)>> = Default::default();
    for (k, _) in regions.clone() {
        let e = exact.entry(k.0).or_insert(g.regions.exact.get(k).copied());
        *e = match (*e, g.regions.exact.get(k)) {
            (Some((a, b)), Some(&(c, d))) => Some((a.min(c), b.max(d))),
            _ => None,
        };
    }
    let held = byte_bounds(g, &cx.inp.free);
    let stores = (g.vars.iter())
        .filter(|(pc, _)| planned.contains(**pc as usize))
        .flat_map(|(&pc, vs)| vs.iter().flat_map(|v| &v.acc).map(move |a| (pc, a)))
        .filter(|(_, a)| a.store && !a.dummy);
    Program {
        owned: sorted_set(g.owned.iter().map(|(k, t)| (k.0, t.lo, t.hi, t.stride))),
        regions: sorted_set(regions.map(|(k, r)| (k.0, r.lo, r.hi))),
        region_notes: sorted_set(g.regions.notes.iter().filter(|n| at(n.0)).cloned()),
        exact: (exact.into_iter())
            .filter_map(|(pc, e)| e.map(|(a, b)| (pc, a, b)))
            .collect(),
        ptr_cells: pcells::export(&g.regions.cells, at),
        last: match opts.overrun_last {
            true => last_entries(g),
            false => Vec::new(),
        },
        overruns: overruns(g, &starts, opts.overrun_last),
        entries: (cx.roots.iter().enumerate())
            .map(|(i, &pc)| (pc, i as u32))
            .collect(),
        volatile: cx.inp.volatile.to_vec(),
        written: runs(g.written.ones().map(|a| a as u32)),
        stored: runs(analysis::stored(g).ones().map(|a| a as u32)),
        held: cx.held.ones().map(|a| a as u16).collect(),
        stores: sorted_set(stores.map(|(pc, a)| (pc, a.addr.lo, a.addr.hi.min(0xffff)))),
        elide_ret: l.private,
        bank: cx.inp.bank.cloned(),
        cycles: opts.cycles,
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
        pdefs: pdefs::defs(g, &cx.roots),
        parts: sorted(g.objs.parts.iter().map(|(&j, r)| (j, r.clone()))),
        slack: sorted(g.objs.slack.iter().map(|(&j, &e)| (j, e))),
        bounded: sorted_set(g.bounded.iter().map(|(k, r)| (k.0, r.0, r.1))),
        regs: sorted(g.regs.iter().map(|(&pc, r)| (pc, *r))),
        ptr_sets: sorted(
            (g.ptr_sets.iter()).map(|(&pc, w)| (pc, w.iter().copied().collect::<Vec<u16>>())),
        ),
        addr_sets: sorted(
            (g.addr_sets.iter())
                .map(|(&(pc, st), a)| (pc, st, runs(a.iter().map(|&x| x as u32))))
                .filter(|s| !data.iter().any(|d| (d.0, d.1) == (s.0, s.1)))
                .chain(data.iter().cloned()),
        ),
        data,
        bounds: sorted_set(
            (g.vars.values().flatten().flat_map(|v| &v.acc))
                .filter(|a| a.store)
                .filter_map(|a| a.addr.value())
                .filter_map(|a| held[a as usize].map(|h| (a as u16, h.lo as u8, h.hi as u8))),
        ),
        values: sorted(
            (g.known.iter()).map(|(&a, vs)| (a, vs.iter().copied().collect::<Vec<u8>>())),
        ),
        kept: g.kept.clone(),
        exit: g.exit.clone(),
        sets: closed_sets(g),
        jumps: sorted(g.stat.iter().map(|(&pc, t)| (pc, t.clone()))),
        unran: g.unran.ones().map(|a| a as u16).collect(),
        starts,
        ..Program::default()
    }
}

/// The closed cells and their values: opcode cells their variants' opcodes, every other
/// (an operand byte) one of its values.
fn closed_sets(g: &analysis::Graph) -> Vec<(u16, Vec<u8>)> {
    sorted(
        g.closed
            .ones()
            .map(|a| a as u16)
            .filter_map(|a| match g.vars.get(&a) {
                Some(vs) => Some((a, vs.iter().map(|v| v.op).collect())),
                None => g.vals.get(&a).map(|v| (a, v.iter().copied().collect())),
            }),
    )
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
