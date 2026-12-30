//! Context-sensitive worklist, driver loop and memoized fixpoints.

use super::calls::{apply, Returns};
use super::domain::{join, Arm, Pv, St, Tab, Thresholds, DATA};
use super::expressions::{hull, refine};
use super::memory::{Aimed, Code, Seeds};
use super::shape::Shape;
use super::transfer::step;
use crate::addressing::fixed_address;
use crate::analysis::{flow_succs, operand_bytes, Entry, Env, Flow, Iv, Tg, Var, TOP_ENV};
use crate::memo::Memo;
use di_flow::{Fixpoint, Order};
use di_pcode::{CtrlKind, Template};
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::convert::Infallible;
use std::sync::Arc;

/// A node of the analysis: an instruction start in the context of the `JSR` return site its
/// function was called from (`NONE`: not in a called function; `ANY`: reached by a return
/// that goes somewhere other than its call's return site, so in no known call).
pub(crate) type Key = (u16, u32);
const NONE: u32 = u32::MAX;
const ANY: u32 = u32::MAX - 1;

/// `st` with nothing known of how its registers relate to a function's entry.
fn unlinked(st: &St) -> St {
    St {
        arm: None,
        pred: [None; 3],
        rel: [None; DATA],
        push: [None; 3],
        pv: [None; 3],
        above: [None; 2],
        depth: None,
        xsp: None,
        ..st.clone()
    }
}

pub(super) struct Work<'a> {
    code: &'a Code<'a>,
    /// The state per start and context, the keys whose state changed queued by their start's
    /// place in `ranks`.
    fx: Fixpoint<Key, St>,
    ranks: &'a FxHashMap<u16, u32>,
    heads: &'a FxHashSet<u16>,
    thr: &'a Thresholds,
    /// Per return site: the states its function's `RTS`s return with and the states of the
    /// `JSR`s that call it, by context.
    ret: FxHashMap<u16, Site>,
    /// Per return site, the addresses its callee may store into, where they are bounded
    /// (`mods`).
    mods: FxHashMap<u16, Vec<(u32, u32)>>,
    /// The driver head ([`Code::drive`]): the tracked bytes at every call of an entry.
    drv: Option<St>,
    /// The tracked bytes every return that may go to the host leaves, joined.
    rets: Option<St>,
    /// The entries and their declared registers.
    envs: Vec<(u16, Env)>,
}

#[derive(Clone, Default, PartialEq)]
pub(super) struct Site {
    /// Joined states of the `RTS`s returning to the caller, and of those that may return
    /// anywhere.
    out: Option<St>,
    wild: Option<St>,
    pub(super) calls: FxHashMap<u32, St>,
    /// Joined states of the `RTS`s returning through the return address advanced past the
    /// call (inline arguments), by the address they return to.
    pub(super) past: FxHashMap<u16, St>,
}

impl Work<'_> {
    /// Join into [`Work::rets`] the tracked bytes of the return at `st` in context `cx` when
    /// it may go to the host: all but a callee's return at its entry height to its call's site
    /// (`home`) and a return at a known height above an entry's, through what it pushed.
    fn back(&mut self, cx: u32, st: &St, home: bool) {
        let inside = match (cx, st.depth) {
            (NONE, Some(d)) => d > 0,
            (ANY, _) | (NONE, None) => false,
            (_, d) => home && d == Some(0),
        };
        if inside {
            return;
        }
        let back = St {
            mem: (st.mem.iter())
                .map(|&(a, t, i)| (a, t.filter(|t| matches!(t, Tab::K(_))), i))
                .filter(|e| e.1.is_some() || e.2 != Iv::full(1))
                .collect(),
            mset: st.mset.clone(),
            ..St::new(TOP_ENV)
        };
        self.rets = Some(match &self.rets {
            Some(r) => join(self.code, r, &back, None),
            None => back,
        });
    }
    /// The driver head joins, widened as a loop head, what the returns to the host left, and
    /// calls each entry again with what it holds; whether that changed it.
    fn drive(&mut self) -> bool {
        let (Some(old), Some(back)) = (&self.drv, &self.rets) else {
            return false;
        };
        let new = join(self.code, old, back, Some(self.thr));
        if &new == old {
            return false;
        }
        for (i, &(pc, env)) in self.envs.clone().iter().enumerate() {
            let st = St {
                from: 1 << (i % 64),
                mem: new.mem.clone(),
                mset: new.mset.clone(),
                ..St::new(env)
            };
            self.flow((pc, NONE), st);
        }
        self.drv = Some(new);
        true
    }
    /// Merge `st` into the state at `key` (widening at loop heads), queueing it if it grew.
    fn flow(&mut self, key: Key, st: St) {
        let (code, widen) = (self.code, self.heads.contains(&key.0).then_some(self.thr));
        let join = |old: &St, st: St| Ok::<_, Infallible>(join(code, old, &st, widen));
        let rank = self.ranks.get(&key.0).copied().unwrap_or(u32::MAX);
        let Ok(_) = self.fx.put(key, st, rank, join);
    }
    /// An `RTS` returns to site `r` with `st`: to the caller, or (unless `matched`) anywhere.
    fn give(&mut self, r: u16, st: &St, matched: bool) {
        let st = &if matched { st.clone() } else { unlinked(st) };
        let site = self.ret.entry(r).or_default();
        let slot = if matched {
            &mut site.out
        } else {
            &mut site.wild
        };
        let new = slot
            .as_ref()
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if slot.as_ref() != Some(&new) {
            *slot = Some(new);
            for cx in site.calls.keys().copied().collect::<Vec<_>>() {
                self.deliver(r, cx);
            }
        }
    }
    /// An `RTS` of the call returning to site `r` returns to `t` instead, with `st`.
    fn give_past(&mut self, r: u16, t: u16, st: &St) {
        let site = self.ret.entry(r).or_default();
        let new = site
            .past
            .get(&t)
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if site.past.get(&t) != Some(&new) {
            site.past.insert(t, new);
            for cx in site.calls.keys().copied().collect::<Vec<_>>() {
                self.deliver(r, cx);
            }
        }
    }
    /// A `JSR` in context `cx` in state `st` is followed by site `r`.
    fn caller(&mut self, r: u16, cx: u32, st: &St) {
        let site = self.ret.entry(r).or_default();
        let new = site
            .calls
            .get(&cx)
            .map_or_else(|| st.clone(), |o| join(self.code, o, st, None));
        if site.calls.get(&cx) != Some(&new) {
            site.calls.insert(cx, new);
            self.deliver(r, cx);
        }
    }
    /// Flow what returned to site `r` into the context `cx` that called it.
    fn deliver(&mut self, r: u16, cx: u32) {
        let site = &self.ret[&r];
        let res = [(&site.out, true), (&site.wild, false)]
            .into_iter()
            .filter_map(|(p, linked)| {
                p.as_ref().map(|p| {
                    apply(
                        p,
                        &site.calls[&cx],
                        linked,
                        self.mods.get(&r).map(Vec::as_slice),
                    )
                })
            })
            .filter(|s| s.runs != 0)
            .reduce(|a, b| join(self.code, &a, &b, None));
        let past: Vec<(u16, St)> = site
            .past
            .iter()
            .map(|(&t, p)| (t, apply(p, &site.calls[&cx], true, None)))
            .filter(|(_, s)| s.runs != 0)
            .collect();
        if let Some(res) = res {
            self.flow((r, cx), res);
        }
        for (t, st) in past {
            self.flow((t, cx), st);
        }
    }
}

/// Per start and call context, the state on every path reaching it; per return site, what
/// its calls and returns carry.
pub(super) fn fixpoint(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
) -> Arc<Solved> {
    solve(code, vars, entries, sh, disp, thr, false)
}

/// The driver loop `for (;;) entry()` after the host's init (`init`: the tracked bytes it
/// leaves): the least fixpoint of the head, what every call of an entry starts with, joined
/// from `init` and what every return to the host leaves, widened at the head; and per byte it
/// knows, the hull of what the byte holds at every start the entries reach.
pub(super) fn head(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
    init: St,
) -> (St, Vec<(u16, Iv)>) {
    let c = Code {
        seed: Some(init),
        drive: true,
        ..code.clone()
    };
    let w = solve(&c, vars, entries, sh, disp, thr, true);
    let head = w.drv.clone().expect("driven");
    let mut steady: Vec<(u16, Option<Iv>)> = (head.mem.iter())
        .filter(|e| !(0x100..0x200).contains(&e.0) && !code.dev.contains(e.0 as usize))
        .map(|e| (e.0, Some(e.2)))
        .collect();
    for st in w.state.values() {
        for (a, iv) in &mut steady {
            *iv = iv.zip(st.tracked(*a)).map(|(i, e)| hull(i, e.2));
        }
    }
    let steady = (steady.into_iter())
        .filter_map(|(a, iv)| Some((a, iv.filter(|&i| i != Iv::full(1))?)))
        .collect();
    (head, steady)
}

/// The tracked bytes every return of `entries` to the host leaves, joined, from no tracked
/// byte known: a host's init's exit.
pub(super) fn exit(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
) -> Option<St> {
    solve(code, vars, entries, sh, disp, thr, true).rets.clone()
}

/// What a fixpoint finds.
#[derive(PartialEq)]
pub(crate) struct Solved {
    /// The state per start and context.
    pub(super) state: FxHashMap<Key, St>,
    /// [`Work::ret`].
    pub(super) ret: FxHashMap<u16, Site>,
    /// [`Work::drv`].
    drv: Option<St>,
    /// [`Work::rets`], where collected.
    rets: Option<St>,
    /// The carry classes its joins found to meet, each pair once, in the order first found.
    meets: Vec<(u32, u32)>,
}

/// The fixpoints of one lift by all they are solved from: its rounds, and its restarts with
/// other bytes held, solve many again.
pub(crate) type Solves = Memo<Asked, Solved>;

/// The fixpoints a lift keeps.
pub(crate) const SOLVES: usize = 64;

/// What the address sets of `code`'s stores tell a fixpoint: which of the bytes its states hold
/// (the tracked ones and the seeded pointer pairs') each may write. A store to one constant
/// address needs no set to tell.
pub(super) fn telling(code: &Code) -> Aimed {
    let pairs = (code.seeds.values()).flat_map(|&(q, _)| [q as u16, q.wrapping_add(1) as u16]);
    let seeded = code.seed.iter().flat_map(|s| s.mem.iter().map(|e| e.0));
    let held: FxHashSet<u16> = (code.vecs.iter().copied())
        .chain(pairs)
        .chain(seeded)
        .collect();
    let constant = |&(pc, op, _): &(u16, u8, usize)| {
        let b = operand_bytes(code.img, code.cells, pc, Template::of(op).len);
        fixed_address(op, b)
    };
    (code.aimed.iter())
        .filter(|(k, to)| !constant(k).is_some_and(|x| to[..] == [x] || !held.contains(&x)))
        .map(|(&k, to)| (k, to.iter().copied().filter(|a| held.contains(a)).collect()))
        .collect()
}

/// All a fixpoint is solved from ([`work`]).
#[derive(PartialEq)]
pub(crate) struct Asked {
    collect: bool,
    flags: [bool; 2],
    seed: Option<St>,
    classes: FxHashMap<u32, u32>,
    vecs: Vec<u16>,
    /// The code cells, and [`Code`]'s `constant` and `dev`.
    bits: [FixedBitSet; 3],
    vars: FxHashMap<u16, Vec<(u8, Flow)>>,
    disp: FxHashSet<u16>,
    /// [`telling`].
    aimed: Aimed,
    seeds: Seeds,
    mods: FxHashMap<u16, Vec<(u32, u32)>>,
    clip: FxHashMap<u16, Vec<u16>>,
    /// [`Code`]'s `bound` and `stored`.
    bounds: [Vec<Option<Iv>>; 2],
    ram: Vec<(u32, u32)>,
    ran: crate::once::Ran,
    steps: Option<crate::steps::Steps>,
    entries: Vec<(u16, Env)>,
    rets: Returns,
    heads: FxHashSet<u16>,
    brk_rets: FxHashSet<u16>,
    thr: Thresholds,
    devices: crate::dev::Devices,
    img: Box<[u8; 0x10000]>,
}

impl Asked {
    /// Each field of `code` and `sh` is taken or named as one a fixpoint does not depend on.
    fn new(
        code: &Code,
        vars: &FxHashMap<u16, Vec<Var>>,
        entries: &[Entry],
        sh: &Shape,
        disp: &FxHashSet<u16>,
        thr: &Thresholds,
        collect: bool,
    ) -> Self {
        let &Code {
            img,
            cells,
            pull_clear,
            ref vecs,
            // Read of what a fixpoint found, never by one.
            observed: _,
            ran_stored: _,
            free: _,
            known: _,
            ref constant,
            ref clip,
            ref bound,
            ref stored,
            ref mods,
            aimed: _,
            ref seeds,
            ref ram,
            ref dev,
            devices,
            ref classes,
            // What the joins note, no input.
            meets: _,
            ran,
            ref seed,
            drive,
            steps,
            solves: _,
        } = code;
        let Shape {
            rets,
            heads,
            brk_rets,
            // Of the entries and variants alone.
            roots: _,
            ranks: _,
            // Not read.
            succs: _,
            live: _,
        } = sh;
        Asked {
            collect,
            flags: [pull_clear, drive],
            seed: seed.clone(),
            classes: classes.clone(),
            vecs: vecs.clone(),
            bits: [cells, constant, dev].map(Clone::clone),
            vars: (vars.iter())
                .map(|(&pc, vs)| (pc, vs.iter().map(|v| (v.op, v.flow.clone())).collect()))
                .collect(),
            disp: disp.clone(),
            aimed: telling(code),
            seeds: seeds.clone(),
            mods: mods.clone(),
            clip: clip.clone(),
            bounds: [bound.clone(), stored.clone()],
            ram: ram.clone(),
            ran: ran.clone(),
            steps: steps.cloned(),
            entries: entries.iter().map(|e| (e.pc, e.env())).collect(),
            rets: rets.clone(),
            heads: heads.clone(),
            brk_rets: brk_rets.clone(),
            thr: thr.clone(),
            devices: devices.clone(),
            img: Box::new(*img),
        }
    }
}

/// The fixpoint of [`work`], kept by [`Code::solves`]; its meets are added to `code`'s.
fn solve(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
    collect: bool,
) -> Arc<Solved> {
    let run = || work(code, vars, entries, sh, disp, thr, collect);
    let got = match code.solves {
        Some(m) => m.get(
            || Asked::new(code, vars, entries, sh, disp, thr, collect),
            run,
        ),
        None => Arc::new(run()),
    };
    code.meets.lock().extend(&got.meets);
    got
}

/// Solves the fixpoint, with [`Work::rets`] where `collect`. An input it takes of an
/// instruction variant other than its opcode and flow, or anew of anything else, belongs in
/// [`Asked`].
pub(super) fn work(
    code: &Code,
    vars: &FxHashMap<u16, Vec<Var>>,
    entries: &[Entry],
    sh: &Shape,
    disp: &FxHashSet<u16>,
    thr: &Thresholds,
    collect: bool,
) -> Solved {
    let met = std::mem::take(&mut *code.meets.lock());
    let (rets, heads, brk_rets) = (&sh.rets, &sh.heads, &sh.brk_rets);
    let mut w = Work {
        code,
        fx: Fixpoint::new(Order::Rpo),
        ranks: &sh.ranks,
        heads,
        thr,
        ret: FxHashMap::default(),
        mods: code.mods.clone(),
        drv: None,
        rets: None,
        envs: entries.iter().map(|e| (e.pc, e.env())).collect(),
    };
    let seed = code.seed.clone().unwrap_or_else(|| St::new(TOP_ENV));
    w.drv = code.drive.then(|| seed.clone());
    for (i, e) in entries.iter().enumerate() {
        let env = e.env();
        w.flow(
            (e.pc, NONE),
            St {
                from: 1 << (i % 64),
                mem: seed.mem.clone(),
                mset: seed.mset.clone(),
                ..St::new(env)
            },
        );
    }
    let mut acc = Vec::new();
    while let Some(key @ (pc, cx)) = w.fx.work.pop().or_else(|| {
        w.drive();
        w.fx.work.pop()
    }) {
        let st = w.fx.state[&key].clone();
        for v in &vars[&pc] {
            let runs = st.runs & code.steps.map_or(u64::MAX, |s| s.runs(pc, v.op));
            if runs == 0 {
                continue;
            }
            if collect && matches!(v.flow, Flow::Rts(_) | Flow::Rti(_)) {
                w.back(cx, &st, !rets.wild.contains(&pc));
            }
            acc.clear();
            let out = St {
                runs,
                ..step(code, pc, v, &st, &mut acc)
            };
            match (&v.flow, Template::of(v.op).ctrl) {
                (Flow::Br { t: tg, f }, CtrlKind::Br { flag, pol }) => {
                    let taken = refine(code, &out, flag as usize, pol != 0);
                    let fall = refine(code, &out, flag as usize, pol == 0);
                    for (s, e) in tg.all().iter().map(|&x| (x, &taken)).chain([(*f, &fall)]) {
                        if let Some(e) = e {
                            w.flow((s, cx), e.clone());
                        }
                    }
                }
                (Flow::Jsr { t: tg, ret }, _) => {
                    w.caller(*ret, cx, &out);
                    for (k, &s) in tg.all().iter().enumerate() {
                        let mut c = out.callee(*ret);
                        c.arm = arm(code, pc, &out, &v.flow, k);
                        w.flow((s, *ret as u32), c);
                    }
                }
                // An `RTS` through its call's return address advanced past the call returns.
                (Flow::Rts(ts), _) if disp.contains(&pc) && st.depth == Some(0) && cx < ANY => {
                    // The address it pulls, where its bytes are constants.
                    let own = match st.above {
                        [Some(Tab::K(l)), Some(Tab::K(h))] => {
                            Some(u16::from_le_bytes([l, h]).wrapping_add(1))
                        }
                        _ => None,
                    };
                    for &t in ts.iter().filter(|&&t| own.is_none_or(|o| o == t)) {
                        w.give_past(cx as u16, t, &out);
                    }
                }
                (Flow::Rti(ts), _)
                    if disp.contains(&pc) && cx < ANY && brk_rets.contains(&(cx as u16)) =>
                {
                    for &t in ts.iter().filter(|&&t| t as u32 == cx) {
                        w.give_past(cx as u16, t, &out);
                    }
                }
                (Flow::Rts(ts) | Flow::Rti(ts), _) if disp.contains(&pc) => {
                    let mut o = out;
                    for _ in 0..if matches!(v.flow, Flow::Rts(_)) { 2 } else { 3 } {
                        o.push = [o.push[1], o.push[2], None];
                        o.pv = [o.pv[1], o.pv[2], None];
                    }
                    for &s in ts {
                        w.flow((s, cx), o.clone());
                    }
                }
                (f @ (Flow::Rts(_) | Flow::Rti(_)), _) => {
                    let wild = rets.wild.contains(&pc) || cx == ANY;
                    if wild {
                        for &r in &rets.all {
                            w.give(r, &out, false);
                        }
                    } else if cx != NONE {
                        w.give(cx as u16, &out, true);
                    }
                    let covered = rets.covers.get(&pc).filter(|_| !wild && cx != NONE);
                    let (to, out) = (if cx == NONE { NONE } else { ANY }, unlinked(&out));
                    for s in flow_succs(f) {
                        if !covered.is_some_and(|c| c.contains(&s)) {
                            w.flow((s, to), out.clone());
                        }
                    }
                }
                // `BRK` calls its handler in the context of its address plus two, which the
                // handler's `RTI` returns to through the bytes `BRK` pushed.
                (Flow::Brk(ts), _) => {
                    let ret = pc.wrapping_add(2);
                    if vars.contains_key(&ret) {
                        w.caller(ret, cx, &out);
                    }
                    let [lo, hi] = ret.to_le_bytes();
                    let mut h = St {
                        push: [Some(Tab::Any), Some(Tab::K(lo)), Some(Tab::K(hi))],
                        pv: [
                            Some(Pv::pushed(&out, 0x08)),
                            Some(Pv::of(lo)),
                            Some(Pv::of(hi)),
                        ],
                        ..unlinked(&out)
                    };
                    h.env[di_pcode::reg::I] = Iv::exact(1);
                    for &t in ts {
                        w.flow((t, ret as u32), h.clone());
                    }
                }
                (f, _) => {
                    for (k, s) in flow_succs(f).into_iter().enumerate() {
                        let mut o = out.clone();
                        if let Some(a) = arm(code, pc, &out, f, k) {
                            o.arm = Some(a);
                        }
                        w.flow((s, cx), o);
                    }
                }
            }
        }
    }
    let mut meets = std::mem::replace(&mut *code.meets.lock(), met);
    let mut seen = FxHashSet::default();
    meets.retain(|m| seen.insert(*m));
    Solved {
        state: w.fx.state,
        ret: w.ret,
        drv: w.drv,
        rets: w.rets,
        meets,
    }
}

/// The [`Arm`] of the computed transfer `f` at `pc` to its `k`th target, where its target
/// bytes are tagged in `st` (a byte of a `JMP`/`JSR` operand that is not a cell is a constant).
pub(crate) fn arm(code: &Code, pc: u16, st: &St, f: &Flow, k: usize) -> Option<Arm> {
    let tracked = |a: u16| st.tracked(a)?.1;
    let opnd = |a: u16| match code.cells.contains(a as usize) {
        true => tracked(a),
        false => Some(Tab::K(code.img[a as usize])),
    };
    let (lo, hi) = match f {
        Flow::Jmp(Tg::Calc(_)) | Flow::Jsr { t: Tg::Calc(_), .. } => {
            (opnd(pc.wrapping_add(1))?, opnd(pc.wrapping_add(2))?)
        }
        Flow::JmpInd(_) => {
            let (l, h) = crate::dispatch::pointer(code, pc)?;
            (tracked(l)?, tracked(h)?)
        }
        _ => return None,
    };
    (k < 64).then_some(Arm {
        j: pc,
        mask: 1 << k,
        lo,
        hi,
    })
}
