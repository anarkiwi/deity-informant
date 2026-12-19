//! Instances: copies of one routine in the machine code that differ only in their operand bytes,
//! as unrolled per-voice code is. A lockstep walk over the copies' instructions pairs
//! them up (an instruction only some copies have is kept, run by those copies only); each
//! [`Class`] of copies is lifted as one function taking the copy's index, its operands computed
//! from the index (`base + stride * k` where they are affine in it), and each copy's entry
//! becomes a call of it.

use crate::analysis::{operand_bytes, stack_delta, Flow, Graph, Iv, Tg};
use di_pcode::Template;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};
use std::cell::RefCell;
use std::collections::{BTreeSet, VecDeque};

/// The fewest copies a class has: two points fit any line `base + stride * k`, so only a third
/// copy shows the operands are a family indexed by the copy.
const MIN_COPIES: usize = 3;

/// A set of copies [`find_report`] walked as a class: its copies' entries, the check that
/// decided it (`class` where it is a class, else the first check it fails: `walk`, `faults`,
/// `branches`, `indexed`, `unrolled`, `one-field`, `heights`, `saving`, `overlap`; `pairs`
/// where all together they are a class but the search, growing from pairs, never reached it) and, where
/// the walk got that far, per merged instruction each copy's start.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Candidate {
    pub entries: Vec<u16>,
    pub rule: &'static str,
    pub nodes: Vec<Vec<Option<u16>>>,
    /// With `pairs`, a pair of the copies and the check it failed.
    pub pair: Option<([u16; 2], &'static str)>,
}

impl Candidate {
    fn of(entries: &[u16], rule: &'static str, c: Option<&Class>) -> Self {
        Candidate {
            entries: entries.to_vec(),
            rule,
            nodes: c.map_or_else(Vec::new, |c| {
                c.nodes.iter().map(|n| n.pcs.clone()).collect()
            }),
            pair: None,
        }
    }
}

/// A successor of a merged instruction: another one, or the region's exit `j`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Succ {
    Node(u32),
    Exit(u32),
}

/// A merged instruction: per copy its instruction start (`None`: one the copy lacks) and its
/// successors in flow order (a computed jump's paired targets in table order).
#[derive(Clone, Debug)]
pub struct INode {
    pub pcs: Vec<Option<u16>>,
    pub succ: Vec<Succ>,
}

/// Copies of one single-entry region: merged instructions (the entry first) and per exit each
/// copy's target.
#[derive(Clone, Debug)]
pub struct Class {
    pub nodes: Vec<INode>,
    pub exits: Vec<Vec<u16>>,
    /// Merged instructions whose immediate is a per-copy constant (not affine in the index).
    pub consts: usize,
}

impl Class {
    pub fn copies(&self) -> usize {
        self.nodes[0].pcs.len()
    }
    pub fn entry(&self, k: usize) -> u16 {
        self.nodes[0].pcs[k].unwrap()
    }
    /// Instructions the copies hold, less those of the merged function, one call per copy and
    /// each copy's value of every per-copy constant.
    fn saving(&self) -> isize {
        let held: usize = self
            .nodes
            .iter()
            .map(|n| n.pcs.iter().flatten().count())
            .sum();
        held as isize
            - self.nodes.len() as isize
            - self.copies() as isize
            - (self.consts * self.copies()) as isize
    }
    fn pcs(&self) -> impl Iterator<Item = u16> + '_ {
        self.nodes
            .iter()
            .flat_map(|n| n.pcs.iter().flatten().copied())
    }
}

/// What must agree between paired instructions besides their flow: opcode, which operand bytes
/// are cells, decimal mode, index guard, `JSR` target, and per store whether it may hit
/// constant code and the pointer windows it checks.
#[derive(PartialEq, Eq, Hash)]
struct Shape {
    op: u8,
    cells: [bool; 2],
    dec: bool,
    guard: Option<(u8, Iv)>,
    /// The objects of the checks before the instruction ([`crate::objects::Objs::pre`]).
    pre: Vec<u16>,
    /// The checks after the instruction ([`crate::objects::Objs::post`]).
    post: Vec<crate::objects::ObjChk>,
    /// Per access the object the memory map checks it against ([`crate::objects::Objs::machine`]).
    machine: Vec<Option<u16>>,
    call: Option<u16>,
    stores: Vec<(bool, bool, Vec<ObjSig>)>,
}

/// An object check of a store ([`crate::objects::ObjChk`]) as copies share it: the pair at the
/// store's own address less `0` or `1` (its low or high byte), else at the absolute address,
/// the object and the flag it adds.
type ObjSig = (Option<u32>, Option<u16>, u16, Option<u8>);

/// The sides of branches a copy never takes, for [`find_sides`].
pub struct Sides<'a> {
    /// The branch arms `(branch, target)` that are unreachable.
    pub dead: &'a FxHashSet<(u16, u16)>,
    /// Starts taken to have run on such a side: a transfer out of one stays on it.
    pub beyond: &'a FixedBitSet,
}

struct Cx<'a> {
    g: &'a Graph,
    calls: &'a FxHashSet<u16>,
    sides: Option<&'a Sides<'a>>,
    /// Per walk exit a copy enters only on a side it never takes where the copies that ran
    /// hold one opcode: a start of a copy that ran and the never-run start in step with it.
    wanted: RefCell<Vec<(u16, u16)>>,
    preds: FxHashMap<u16, Vec<u16>>,
    /// Starts entered other than by a flow edge: entries and called functions.
    ext: FxHashSet<u16>,
    /// Block starts: entries, callees and every successor of a branch, jump, call or return.
    lead: FxHashSet<u16>,
    /// Each start's [`Shape`] as the index of its distinct value (none: compared per query).
    shapes: FxHashMap<u16, u32>,
    /// The sets of at least [`MIN_COPIES`] copies a walk took no class from, and why.
    rejected: RefCell<Vec<Candidate>>,
    /// The check each pair of copies failed.
    pairs: RefCell<FxHashMap<[u16; 2], &'static str>>,
}

impl Cx<'_> {
    fn var(&self, pc: u16) -> Option<&crate::analysis::Var> {
        let vs = self.g.vars.get(&pc)?;
        (vs.len() == 1 && !self.g.cells.contains(pc as usize)).then(|| &vs[0])
    }
    /// Whether the starts `t` all have one [`Shape`], from [`Cx::shapes`] when it holds them.
    fn one_shape(&self, t: &[u16]) -> bool {
        if self.shapes.is_empty() {
            let Some(s0) = self.shape(t[0]) else {
                return false;
            };
            return t[1..]
                .iter()
                .all(|&p| self.shape(p).is_some_and(|s| s == s0));
        }
        let Some(s0) = self.shapes.get(&t[0]) else {
            return false;
        };
        t[1..].iter().all(|p| self.shapes.get(p) == Some(s0))
    }
    fn shape(&self, pc: u16) -> Option<Shape> {
        let v = self.var(pc)?;
        let t = Template::of(v.op);
        let b = operand_bytes(&self.g.img, &self.g.cells, pc, t.len);
        let call = match &v.flow {
            Flow::Jsr { t: Tg::At(f), .. } => Some(*f),
            _ => None,
        };
        let stores = v
            .acc
            .iter()
            .enumerate()
            .filter(|(_, a)| a.store)
            .map(|(i, a)| {
                let objs = (self.g.objs.chk.get(&(pc, v.op, i)).into_iter().flatten())
                    .map(|c| {
                        let d = a.addr.value().map(|x| x.wrapping_sub(c.q as u32));
                        match d.filter(|&d| d < 2) {
                            Some(d) => (Some(d), None, c.obj, c.flag),
                            None => (None, Some(c.q), c.obj, c.flag),
                        }
                    })
                    .collect();
                (
                    self.g.nocode.contains(&(pc, v.op, i)),
                    self.g.prot.chk.contains_key(&(pc, v.op, i)),
                    objs,
                )
            })
            .collect();
        Some(Shape {
            op: v.op,
            cells: [t.len > 1 && b[0].is_none(), t.len > 2 && b[1].is_none()],
            dec: self.g.dec.contains(pc as usize),
            guard: self.g.guards.get(&pc).copied(),
            pre: (self.g.objs.pre.get(&pc).into_iter().flatten())
                .map(|c| c.obj)
                .collect(),
            post: self.g.objs.post.get(&pc).cloned().unwrap_or_default(),
            machine: (0..v.acc.len())
                .map(|i| self.g.objs.machine.get(&(pc, v.op, i)).map(|m| m.0))
                .collect(),
            call,
            stores,
        })
    }
    /// The successors of a start the walk may pair: straight-line code, branches and jumps to
    /// constant targets, jumps through cells whose every target was read from a table, calls
    /// of functions lifted separately, and `JAM` (a deopt).
    fn succs(&self, pc: u16) -> Option<Vec<u16>> {
        let v = self.var(pc)?;
        match &v.flow {
            Flow::Next(n) => stack_delta(v.op).map(|_| vec![*n]),
            Flow::Br { t: Tg::At(a), f } => Some(vec![*a, *f]),
            Flow::Jmp(Tg::At(a)) => Some(vec![*a]),
            Flow::Jmp(Tg::Calc(_)) => {
                let o = self.g.kept_origins(pc)?;
                let st = self.g.stat.get(&pc)?;
                let ts: BTreeSet<u16> = o.iter().map(|x| x.1).collect();
                (!o.is_empty() && st.iter().all(|t| ts.contains(t)) && ts.len() == st.len())
                    .then(|| o.iter().map(|x| x.1).collect())
            }
            Flow::Jsr { t: Tg::At(f), ret } if self.calls.contains(f) => Some(vec![*ret]),
            Flow::Jam => Some(Vec::new()),
            _ => None,
        }
    }
    /// Successor tuples of present starts `t` slot by slot, when their flows pair: the same
    /// count, and a computed jump's tables the same up to a shift per copy.
    fn slots(&self, t: &[u16]) -> Option<Vec<Vec<u16>>> {
        let ss: Vec<Vec<u16>> = t.iter().map(|&p| self.succs(p)).collect::<Option<_>>()?;
        let n = ss[0].len();
        if ss.iter().any(|s| s.len() != n) {
            return None;
        }
        if matches!(self.var(t[0])?.flow, Flow::Jmp(Tg::Calc(_))) {
            let o: Vec<Vec<(u16, u16)>> = t
                .iter()
                .map(|&p| self.g.kept_origins(p))
                .collect::<Option<_>>()?;
            for x in &o[1..] {
                let d = x[0].0.wrapping_sub(o[0][0].0);
                if x.iter().zip(&o[0]).any(|(a, b)| a.0.wrapping_sub(b.0) != d) {
                    return None;
                }
            }
        }
        Some((0..n).map(|j| ss.iter().map(|s| s[j]).collect()).collect())
    }
}

/// The walk's state: merged instructions, their tuples, exits, and the copy owning each start.
struct Walk {
    nodes: Vec<INode>,
    /// Successor tuple of an instruction only some copies have (the others continue there).
    cont: FxHashMap<u32, Vec<u16>>,
    index: FxHashMap<Vec<Option<u16>>, u32>,
    exits: Vec<Vec<u16>>,
    exit_ix: FxHashMap<Vec<u16>, u32>,
    owner: FxHashMap<u16, usize>,
    work: VecDeque<u32>,
    /// Successor tuples ([`Cx::slots`]) of merged instructions every copy has, found as
    /// they were added.
    slots: FxHashMap<u32, Vec<Vec<u16>>>,
}

impl Walk {
    fn add(&mut self, pcs: Vec<Option<u16>>) -> u32 {
        let i = self.nodes.len() as u32;
        for (k, p) in pcs.iter().enumerate() {
            if let Some(p) = p {
                self.owner.insert(*p, k);
            }
        }
        self.index.insert(pcs.clone(), i);
        self.nodes.push(INode {
            pcs,
            succ: Vec::new(),
        });
        self.work.push_back(i);
        i
    }
    fn exit(&mut self, t: Vec<u16>) -> Succ {
        let n = self.exits.len() as u32;
        let j = *self.exit_ix.entry(t.clone()).or_insert(n);
        if j == n {
            self.exits.push(t);
        }
        Succ::Exit(j)
    }
}

impl Cx<'_> {
    /// Whether present starts `t` can be one merged instruction.
    fn fits(&self, t: &[u16], w: &Walk, banned: &FxHashSet<u16>, entry: bool) -> bool {
        self.fitting(t, w, banned, entry).is_some()
    }
    /// The successor tuples ([`Cx::slots`]) of starts `t` where they [`Cx::fits`].
    fn fitting(
        &self,
        t: &[u16],
        w: &Walk,
        banned: &FxHashSet<u16>,
        entry: bool,
    ) -> Option<Vec<Vec<u16>>> {
        if t.iter().enumerate().any(|(k, p)| {
            w.owner.contains_key(p)
                || banned.contains(p)
                || (!entry && self.ext.contains(p))
                || t[..k].contains(p)
        }) {
            return None;
        }
        self.one_shape(t).then(|| self.slots(t)).flatten()
    }

    /// The successor tuple `t` (every copy present): a merged instruction, an instruction some
    /// copies lack followed by one, or an exit.
    fn resolve(
        &self,
        from: &[Option<u16>],
        t: Vec<u16>,
        w: &mut Walk,
        banned: &FxHashSet<u16>,
    ) -> Succ {
        let full: Vec<Option<u16>> = t.iter().map(|&p| Some(p)).collect();
        if let Some(&i) = w.index.get(&full) {
            return Succ::Node(i);
        }
        if t.iter().all(|&p| p == t[0]) {
            return w.exit(t);
        }
        if let Some(s) = self.fitting(&t, w, banned, false) {
            let i = w.add(full);
            w.slots.insert(i, s);
            return Succ::Node(i);
        }
        let ops: Vec<Option<u8>> = t.iter().map(|&p| self.var(p).map(|v| v.op)).collect();
        let kinds: BTreeSet<Option<u8>> = ops.iter().copied().collect();
        if kinds.len() == 2 && !kinds.contains(&None) {
            for &extra in &kinds {
                let has: Vec<usize> = (0..t.len()).filter(|&k| ops[k] == extra).collect();
                let other = ops[(0..t.len()).find(|k| !has.contains(k)).unwrap()];
                let ins: Vec<u16> = has.iter().map(|&k| t[k]).collect();
                let straight = ins.iter().all(|&p| {
                    self.var(p).is_some_and(|v| {
                        matches!(v.flow, Flow::Next(_)) && stack_delta(v.op) == Some(0)
                    })
                });
                if !straight || !self.fits(&ins, w, banned, false) {
                    continue;
                }
                let mut next = t.clone();
                for &k in &has {
                    let Flow::Next(n) = self.var(t[k]).unwrap().flow else {
                        unreachable!()
                    };
                    next[k] = n;
                }
                let resumes = has
                    .iter()
                    .all(|&k| self.var(next[k]).map(|v| v.op) == other);
                if !resumes
                    || !(w.index.contains_key(&next_full(&next))
                        || self.fits(&next, w, banned, false))
                {
                    continue;
                }
                let pcs = (0..t.len())
                    .map(|k| has.contains(&k).then_some(t[k]))
                    .collect();
                let i = w.add(pcs);
                w.cont.insert(i, next);
                return Succ::Node(i);
            }
        }
        self.side(from, &t);
        w.exit(t)
    }

    /// Records in [`Cx::wanted`] the starts of exit `t` (from merged instruction `from`) that
    /// never ran, where each is entered from its copy's `from` only on a side the copy never
    /// takes ([`Sides`]) and the starts that ran hold one opcode, the never-run ones' too.
    fn side(&self, from: &[Option<u16>], t: &[u16]) {
        let Some(sd) = self.sides else { return };
        let (cut, ran): (Vec<usize>, Vec<usize>) =
            (0..t.len()).partition(|&k| self.g.cut.contains(t[k] as usize));
        let Some(&r) = ran.first() else { return };
        let Some(o) = self.var(t[r]).map(|v| v.op) else {
            return;
        };
        let on_side = |k: usize| {
            from.get(k)
                .copied()
                .flatten()
                .is_some_and(|b| sd.dead.contains(&(b, t[k])) || sd.beyond.contains(b as usize))
        };
        if cut.is_empty()
            || ran.iter().any(|&k| self.var(t[k]).map(|v| v.op) != Some(o))
            || cut
                .iter()
                .any(|&k| self.g.img[t[k] as usize] != o || !on_side(k))
        {
            return;
        }
        let mut wanted = self.wanted.borrow_mut();
        wanted.extend(cut.into_iter().map(|k| (t[r], t[k])));
    }

    /// The lockstep walk from the copies' entries `ms`, starts in `banned` left out.
    fn walk(&self, ms: &[u16], banned: &FxHashSet<u16>) -> Option<Class> {
        let mut w = Walk {
            nodes: Vec::new(),
            cont: FxHashMap::default(),
            index: FxHashMap::default(),
            exits: Vec::new(),
            exit_ix: FxHashMap::default(),
            owner: FxHashMap::default(),
            work: VecDeque::new(),
            slots: FxHashMap::default(),
        };
        let s = self.fitting(ms, &w, banned, true)?;
        let i = w.add(ms.iter().map(|&p| Some(p)).collect());
        w.slots.insert(i, s);
        while let Some(i) = w.work.pop_front() {
            let from = w.nodes[i as usize].pcs.clone();
            let succ = match w.cont.get(&i) {
                Some(next) => vec![self.resolve(&from, next.clone(), &mut w, banned)],
                None => {
                    let slots = w.slots.remove(&i).unwrap();
                    slots
                        .into_iter()
                        .map(|s| self.resolve(&from, s, &mut w, banned))
                        .collect()
                }
            };
            w.nodes[i as usize].succ = succ;
        }
        Some(Class {
            nodes: w.nodes,
            exits: w.exits,
            consts: 0,
        })
    }

    /// Starts that keep the copies of `c` from being single-entry regions entered at their
    /// entries and left at their exits (one entered from outside its copy or from elsewhere
    /// than a flow edge, an exit into its own copy; empty when `c` is sound), and the starts of
    /// the merged instructions whose immediate is a per-copy constant.
    fn faults(&self, c: &Class) -> (Vec<u16>, Vec<Vec<u16>>) {
        let n = c.copies();
        let mut consts = Vec::new();
        let mut own: Vec<FxHashSet<u16>> = vec![FxHashSet::default(); n];
        for node in &c.nodes {
            for (k, p) in node.pcs.iter().enumerate() {
                if let Some(p) = p {
                    own[k].insert(*p);
                }
            }
        }
        let mut bad = Vec::new();
        for k in 0..n {
            for &p in &own[k] {
                if p == c.entry(k) {
                    continue;
                }
                let outside = self
                    .preds
                    .get(&p)
                    .is_some_and(|ps| ps.iter().any(|q| !own[k].contains(q)));
                if outside || self.ext.contains(&p) {
                    bad.push(p);
                }
            }
            bad.extend(c.exits.iter().map(|x| x[k]).filter(|x| own[k].contains(x)));
        }
        // Operands the copies differ in are affine in the copy index, addresses inside each
        // copy's own code (its cells and code), or immediates (per-copy constants): what copies
        // of one routine at other places and over other per-copy state differ in.
        let code: Vec<FxHashSet<u16>> = own
            .iter()
            .map(|o| {
                o.iter()
                    .flat_map(|&p| {
                        let n = Template::of(self.g.img[p as usize]).len as u16;
                        (0..n).map(move |i| p.wrapping_add(i))
                    })
                    .collect()
            })
            .collect();
        for node in &c.nodes {
            let Some(p0) = node.pcs.iter().flatten().next().copied() else {
                continue;
            };
            let v = self.var(p0).unwrap();
            let len = Template::of(v.op).len;
            if len == 1 || !matches!(v.flow, Flow::Next(_)) {
                continue;
            }
            let vals: Vec<(usize, Option<u32>)> = node
                .pcs
                .iter()
                .enumerate()
                .filter_map(|(k, p)| {
                    let b = operand_bytes(&self.g.img, &self.g.cells, (*p)?, len);
                    Some((
                        k,
                        match (b[0], b[1], len) {
                            (Some(lo), _, 2) => Some(lo as u32),
                            (Some(lo), Some(hi), 3) => Some(u16::from_le_bytes([lo, hi]) as u32),
                            _ => None,
                        },
                    ))
                })
                .collect();
            if vals.iter().any(|v| v.1.is_none()) {
                continue;
            }
            let m = if len == 2 { 0xff } else { 0xffff };
            let pts: Vec<(u32, u32)> = vals.iter().map(|&(k, v)| (k as u32, v.unwrap())).collect();
            let inside = pts
                .iter()
                .all(|&(k, v)| code[k as usize].contains(&(v as u16)));
            let value = len == 2 && v.acc.is_empty();
            if line(&pts, m).is_none() && !inside {
                if value {
                    consts.push(node.pcs.iter().flatten().copied().collect());
                } else {
                    bad.extend(node.pcs.iter().flatten().copied());
                }
            }
        }
        bad.sort_unstable();
        bad.dedup();
        (bad, consts)
    }

    /// The stack height of each merged instruction relative to the entry, when every copy's
    /// pushes and pulls agree, nothing pulls above the entry and every exit is at its height.
    fn heights(&self, c: &Class) -> Option<Vec<i32>> {
        let mut h: Vec<Option<i32>> = vec![None; c.nodes.len()];
        h[0] = Some(0);
        let mut work = vec![0usize];
        while let Some(i) = work.pop() {
            let node = &c.nodes[i];
            let p = node.pcs.iter().flatten().next().copied()?;
            let v = self.var(p)?;
            let d = match v.flow {
                Flow::Next(_) => stack_delta(v.op)?,
                _ => 0,
            };
            if d != 0 && node.pcs.iter().any(std::option::Option::is_none) {
                return None;
            }
            let hs = h[i]? + d;
            if hs > 0 {
                return None;
            }
            for s in &node.succ {
                match *s {
                    Succ::Exit(_) if hs != 0 => return None,
                    Succ::Exit(_) => {}
                    Succ::Node(j) => match h[j as usize] {
                        None => {
                            h[j as usize] = Some(hs);
                            work.push(j as usize);
                        }
                        Some(x) if x != hs => return None,
                        Some(_) => {}
                    },
                }
            }
        }
        h.into_iter().collect()
    }

    /// Whether the copies of `c` hold state of their own: an address they differ in, a cell
    /// (read at each copy's own address) or a jump through tables shifted per copy. Copies
    /// alike in every address are one routine repeated (per-copy immediates are constants).
    fn indexed(&self, c: &Class) -> bool {
        c.nodes.iter().any(|n| {
            let ps: Vec<u16> = n.pcs.iter().flatten().copied().collect();
            let v = self.var(ps[0]).unwrap();
            let len = Template::of(v.op).len;
            let b: Vec<[Option<u8>; 2]> = ps
                .iter()
                .map(|&p| operand_bytes(&self.g.img, &self.g.cells, p, len))
                .collect();
            let data = matches!(v.flow, Flow::Next(_)) || matches!(v.flow, Flow::Jmp(Tg::Calc(_)));
            let value = len == 2 && v.acc.is_empty();
            data && ps.len() > 1
                && (b.iter().any(|x| {
                    x[..len as usize - 1]
                        .iter()
                        .any(std::option::Option::is_none)
                }) || !value
                    && b.iter()
                        .any(|x| x[..len as usize - 1] != b[0][..len as usize - 1])
                    || matches!(v.flow, Flow::Jmp(Tg::Calc(_))))
        })
    }

    /// Whether the cells of the copies of `c` lie in one decided field ([`Graph::fields`]) per
    /// merged instruction: each operand byte that is a cell, and each cell an access reaches
    /// at one address, is of one field in every copy or of none, as the translation's fields
    /// hold one cell per copy.
    fn one_field(&self, c: &Class) -> bool {
        let g = self.g;
        if g.fields.is_empty() {
            return true;
        }
        let field = |a: u16| {
            g.cells
                .contains(a as usize)
                .then(|| g.fields.get(&a).copied())
        };
        let of = |p: u16| -> Vec<Option<Option<u32>>> {
            let v = self.var(p).unwrap();
            let len = Template::of(v.op).len as u16;
            let at = v.acc.iter().map(|a| a.addr.value().map(|x| x as u16));
            (1..len)
                .map(|i| field(p.wrapping_add(i)))
                .chain(at.map(|a| a.and_then(field)))
                .collect()
        };
        c.nodes.iter().all(|n| {
            let mut ps = n.pcs.iter().flatten().map(|&p| of(p));
            let first = ps.next();
            ps.all(|f| Some(&f) == first.as_ref())
        })
    }

    /// Whether every exit of each copy of `c` but the last runs straight (falling through or by
    /// `JMP`) into the next copy's entry, as an unrolled body runs into the next, not a test
    /// choosing among alternatives.
    fn leaves_unconditionally(&self, c: &Class) -> bool {
        let straight = |mut p: u16, goal: u16| {
            let mut seen = FxHashSet::default();
            while p != goal && seen.insert(p) {
                p = match self.g.vars.get(&p).map(|vs| &vs[0].flow) {
                    Some(Flow::Next(t) | Flow::Jmp(Tg::At(t))) => *t,
                    _ => return false,
                };
            }
            p == goal
        };
        (1..c.copies()).all(|k| c.exits.iter().all(|x| straight(x[k - 1], c.entry(k))))
    }

    /// Whether every copy of `c` is whole blocks: each exit enters a block start, so no copy
    /// ends inside a block whose rest the copies do not share (statements alike only in a
    /// prefix, such as loads of fields at a stride, are not copies of one routine).
    fn whole(&self, c: &Class) -> bool {
        c.exits.iter().flatten().all(|p| self.lead.contains(p))
    }

    /// Whether the copies of `c` run one after another, as an unrolled loop's bodies: each
    /// copy's entry is reached from the previous copy's exits (by address, ascending or
    /// descending) through code outside every copy, without returning.
    fn unrolled(&self, c: &Class) -> bool {
        let inside: FxHashSet<u16> = c.pcs().collect();
        let n = c.copies();
        let follows = |a: usize, b: usize| {
            let goal = c.entry(b);
            let mut seen: FxHashSet<u16> = FxHashSet::default();
            let mut work: Vec<u16> = c.exits.iter().map(|x| x[a]).collect();
            while let Some(p) = work.pop() {
                if p == goal {
                    return true;
                }
                if inside.contains(&p) || !seen.insert(p) {
                    continue;
                }
                let Some(vs) = self.g.vars.get(&p) else {
                    continue;
                };
                for v in vs {
                    work.extend(match &v.flow {
                        Flow::Jsr { ret, .. } => vec![*ret],
                        Flow::Rts(_) | Flow::Rti(_) | Flow::Brk(_) => Vec::new(),
                        f => crate::analysis::flow_succs(f),
                    });
                }
            }
            false
        };
        (1..n).all(|k| follows(k - 1, k)) || (1..n).all(|k| follows(k, k - 1))
    }

    /// The one instruction flowing into start `p`, when `p` is entered from nowhere else.
    fn only_pred(&self, p: u16) -> Option<u16> {
        let ps = self.preds.get(&p)?;
        (!self.ext.contains(&p) && ps.iter().all(|&q| q == ps[0])).then_some(ps[0])
    }

    /// The sound class of copies entered at `ms`: walked, then walked again without the starts
    /// that break its regions until none does. Its first sound walk, the copies' extent alike up
    /// to immediates, must be whole blocks or an unrolled body.
    fn class(&self, ms: &[u16]) -> Option<Class> {
        match self.class_why(ms) {
            Ok(c) => Some(c),
            Err((rule, c)) => {
                if let [a, b] = ms {
                    self.pairs.borrow_mut().insert([*a, *b], rule);
                }
                if ms.len() >= MIN_COPIES {
                    let mut r = self.rejected.borrow_mut();
                    r.push(Candidate::of(ms, rule, c.as_ref()));
                }
                None
            }
        }
    }

    /// The class of copies entered at `ms`, else the first check it fails and the walk's class
    /// where there was one ([`Candidate::rule`]).
    fn class_why(&self, ms: &[u16]) -> Result<Class, (&'static str, Option<Class>)> {
        let mut banned = FxHashSet::default();
        let mut blocks = None;
        loop {
            let Some(mut c) = self.walk(ms, &banned) else {
                return Err((if banned.is_empty() { "walk" } else { "faults" }, None));
            };
            let (bad, consts) = self.faults(&c);
            c.consts = consts.len();
            if !bad.is_empty() {
                banned.extend(bad);
                continue;
            }
            let straight = self.leaves_unconditionally(&c);
            if !*blocks.get_or_insert_with(|| straight || self.whole(&c)) {
                return Err(("branches", Some(c)));
            }
            if !consts.is_empty() && !straight {
                // Per-copy constants only in an unrolled body: elsewhere they leave the class.
                banned.extend(consts.into_iter().flatten());
                continue;
            }
            let rule = if !self.indexed(&c) {
                "indexed"
            } else if !self.unrolled(&c) {
                "unrolled"
            } else if !self.one_field(&c) {
                "one-field"
            } else if self.heights(&c).is_none() {
                "heights"
            } else {
                return Ok(c);
            };
            return Err((rule, Some(c)));
        }
    }
}

/// `(a, s)` with the points `(k, v)` on `v = a + s * k` modulo `m + 1`, if any.
pub fn line(pts: &[(u32, u32)], m: u32) -> Option<(u32, u32)> {
    let (k0, v0) = pts[0];
    let s = match pts.iter().find(|p| p.1 != v0) {
        None => 0,
        Some(&(k1, v1)) => {
            let (dv, dk) = (v1.wrapping_sub(v0) & m, k1 - k0);
            (dv % dk == 0).then_some(dv / dk)?
        }
    };
    let a = v0.wrapping_sub(s.wrapping_mul(k0)) & m;
    pts.iter()
        .all(|&(k, v)| a.wrapping_add(s.wrapping_mul(k)) & m == v)
        .then_some((a, s))
}

fn next_full(t: &[u16]) -> Vec<Option<u16>> {
    t.iter().map(|&p| Some(p)).collect()
}

/// Classes of copies in the discovered program `g` entered at `roots`, whose `JSR` targets
/// lifted separately are `calls`: per leader (a start entered other than by falling through) the
/// set of other starts of its opcode whose copies save the most instructions, greedily by
/// saving; no start is in two classes. Copies are ordered by address, so their indices follow
/// the layout.
pub fn find(g: &Graph, roots: &[u16], calls: &FxHashSet<u16>) -> Vec<Class> {
    find_sides(g, roots, calls, None).0
}

/// [`find`], and every set of at least [`MIN_COPIES`] copies its walks considered: the
/// classes it returns (`class`), those it took but another class overlapped (`overlap`) or
/// that saved nothing (`saving`), and those a check refused ([`Candidate`]), one per set of
/// entries, the first reason found.
pub fn find_report(
    g: &Graph,
    roots: &[u16],
    calls: &FxHashSet<u16>,
) -> (Vec<Class>, Vec<Candidate>) {
    let (out, _, cands) = find_all(g, roots, calls, None);
    (out, merge(&cands, &[]))
}

/// [`find_sides`] and [`find_report`]'s candidates.
pub fn find_sides_report(
    g: &Graph,
    roots: &[u16],
    calls: &FxHashSet<u16>,
    sides: Option<&Sides>,
) -> (Vec<Class>, Vec<(u16, u16)>, Vec<Candidate>) {
    let (out, wanted, cands) = find_all(g, roots, calls, sides);
    (out, wanted, merge(&cands, &[]))
}

/// How much a rule says of a set of copies: a check refusing it over the search's shape
/// (`pairs`, `faults`, `walk`), a class over both.
fn rank(rule: &str) -> u8 {
    match rule {
        "walk" => 0,
        "faults" => 1,
        "pairs" => 2,
        "class" => 4,
        _ => 3,
    }
}

/// The candidates of `first` and `then`, one per set of entries: the one whose rule says
/// most ([`rank`]), the earliest of those, ordered by entries.
pub fn merge(first: &[Candidate], then: &[Candidate]) -> Vec<Candidate> {
    let mut by: FxHashMap<Vec<u16>, &Candidate> = FxHashMap::default();
    for c in first.iter().chain(then) {
        let e = by.entry(c.entries.clone()).or_insert(c);
        if rank(c.rule) > rank(e.rule) {
            *e = c;
        }
    }
    let mut out: Vec<Candidate> = by.into_values().cloned().collect();
    out.sort_by(|a, b| a.entries.cmp(&b.entries));
    out
}

/// [`find`], and with `sides` the starts its walks found entered only on a side their copy
/// never takes, each beside a start of a copy that ran in step with it ([`Cx::side`]).
pub fn find_sides(
    g: &Graph,
    roots: &[u16],
    calls: &FxHashSet<u16>,
    sides: Option<&Sides>,
) -> (Vec<Class>, Vec<(u16, u16)>) {
    let (out, wanted, _) = find_all(g, roots, calls, sides);
    (out, wanted)
}

fn find_all(
    g: &Graph,
    roots: &[u16],
    calls: &FxHashSet<u16>,
    sides: Option<&Sides>,
) -> (Vec<Class>, Vec<(u16, u16)>, Vec<Candidate>) {
    let _span = crate::prof::span("inst.find");
    let mut preds: FxHashMap<u16, Vec<u16>> = FxHashMap::default();
    let mut lead: BTreeSet<u16> = roots.iter().copied().collect();
    let mut pcs: Vec<u16> = g.vars.keys().copied().collect();
    pcs.sort_unstable();
    for &pc in &pcs {
        for v in &g.vars[&pc] {
            for t in crate::analysis::flow_succs(&v.flow) {
                preds.entry(t).or_default().push(pc);
                if !matches!(v.flow, Flow::Next(_)) {
                    lead.insert(t);
                }
            }
        }
    }
    let ext: FxHashSet<u16> = roots.iter().chain(calls.iter()).copied().collect();
    lead.extend(ext.iter().copied());
    let mut cx = Cx {
        g,
        calls,
        sides,
        wanted: RefCell::new(Vec::new()),
        preds,
        ext,
        lead: lead.iter().copied().collect(),
        shapes: FxHashMap::default(),
        rejected: RefCell::new(Vec::new()),
        pairs: RefCell::new(FxHashMap::default()),
    };
    let mut ids: FxHashMap<Shape, u32> = FxHashMap::default();
    for &p in &pcs {
        if let Some(s) = cx.shape(p) {
            let n = ids.len() as u32;
            let id = *ids.entry(s).or_insert(n);
            cx.shapes.insert(p, id);
        }
    }
    let mut by_op: FxHashMap<u8, Vec<u16>> = FxHashMap::default();
    for &p in &pcs {
        if let Some(v) = cx.var(p) {
            by_op.entry(v.op).or_default().push(p);
        }
    }
    let none = FxHashSet::default();
    // Pairs walk with nothing banned, so a pair's walk is the same from either start.
    let mut paired: FxHashMap<[u16; 2], Option<usize>> = FxHashMap::default();
    let mut earlier: FxHashMap<Vec<u16>, Option<Class>> = FxHashMap::default();
    let mut found: Vec<Class> = Vec::new();
    for &a in &lead {
        let Some(v) = cx.var(a) else { continue };
        // A pair walks only from starts of one shape ([`Cx::fits`]).
        let sa = cx.shapes.get(&a);
        let mut partners: Vec<(usize, u16)> = by_op[&v.op]
            .iter()
            .filter(|&&b| b != a && cx.shapes.get(&b) == sa)
            .filter_map(|&b| {
                let mut ms = [a, b];
                ms.sort_unstable();
                let n = *paired
                    .entry(ms)
                    .or_insert_with(|| cx.walk(&ms, &none).map(|c| c.nodes.len()));
                let n = n?;
                (n > 1).then_some((n, b))
            })
            .collect();
        partners.sort_unstable_by(|x, y| y.0.cmp(&x.0).then(x.1.cmp(&y.1)));
        let all: Vec<u16> = partners.iter().map(|p| p.1).collect();
        let (mut best, mut set): (Option<Class>, Vec<u16>) = (None, vec![a]);
        for (n, b) in partners {
            let bound = (n * set.len()) as isize - set.len() as isize - 1;
            if best.as_ref().is_some_and(|c| bound <= c.saving()) {
                break;
            }
            let mut ms = set.clone();
            ms.push(b);
            ms.sort_unstable();
            // Two copies fit any line: only a third witnesses an indexed family.
            if let Some(c) = cx.class(&ms) {
                let gain = c.saving();
                if gain <= 0 && ms.len() == 2 {
                    cx.pairs.borrow_mut().insert([ms[0], ms[1]], "saving");
                }
                if gain <= 0 && ms.len() >= MIN_COPIES {
                    let mut r = cx.rejected.borrow_mut();
                    r.push(Candidate::of(&ms, "saving", Some(&c)));
                }
                if gain > 0 && (set.len() < 2 || gain > best.as_ref().map_or(0, Class::saving)) {
                    if ms.len() >= MIN_COPIES {
                        best = Some(c);
                    }
                    set = ms;
                }
            }
        }
        // With no class, the copies of `a` all together say why none formed.
        if best.is_none() && all.len() + 1 >= MIN_COPIES {
            let mut ms = all;
            ms.push(a);
            ms.sort_unstable();
            if cx.rejected.borrow().iter().all(|c| c.entries != ms) {
                if let Some(c) = cx.class(&ms) {
                    let mut got = Candidate::of(&ms, "pairs", Some(&c));
                    let pairs = cx.pairs.borrow();
                    got.pair = (ms.iter().enumerate())
                        .flat_map(|(i, &x)| ms[i + 1..].iter().map(move |&y| [x, y]))
                        .find_map(|p| pairs.get(&p).map(|&r| (p, r)));
                    cx.rejected.borrow_mut().push(got);
                }
            }
        }
        // A copy's entry is the first of the run its copies share: while every entry has one
        // predecessor and the walk from those pairs, the class starts there.
        while let Some(c) = &best {
            let Some(mut ms) = (0..c.copies())
                .map(|k| cx.only_pred(c.entry(k)))
                .collect::<Option<Vec<u16>>>()
            else {
                break;
            };
            ms.sort_unstable();
            let e = earlier
                .entry(ms)
                .or_insert_with_key(|ms| cx.class(ms))
                .clone();
            match e {
                Some(e) if e.saving() > c.saving() => best = Some(e),
                _ => break,
            }
        }
        found.extend(best);
    }
    found.sort_by(|x, y| {
        y.saving()
            .cmp(&x.saving())
            .then(x.entry(0).cmp(&y.entry(0)))
    });
    let mut taken: FxHashSet<u16> = FxHashSet::default();
    let mut out = Vec::new();
    let mut cands = Vec::new();
    for c in found {
        let entries: Vec<u16> = (0..c.copies()).map(|k| c.entry(k)).collect();
        if c.pcs().any(|p| taken.contains(&p)) {
            cands.push(Candidate::of(&entries, "overlap", Some(&c)));
            continue;
        }
        cands.push(Candidate::of(&entries, "class", Some(&c)));
        taken.extend(c.pcs());
        out.push(c);
    }
    cands.extend(cx.rejected.into_inner());
    let wanted = cx.wanted.into_inner();
    (out, wanted, cands)
}

/// Per merged instruction of `c` its stack height (a class [`find`] returns has them).
pub fn heights(g: &Graph, c: &Class) -> Vec<i32> {
    let cx = Cx {
        g,
        calls: &FxHashSet::default(),
        sides: None,
        wanted: RefCell::new(Vec::new()),
        preds: FxHashMap::default(),
        ext: FxHashSet::default(),
        lead: FxHashSet::default(),
        shapes: FxHashMap::default(),
        rejected: RefCell::new(Vec::new()),
        pairs: RefCell::new(FxHashMap::default()),
    };
    cx.heights(c).expect("a found class has heights")
}
