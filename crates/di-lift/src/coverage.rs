//! Execution evidence for instruction copies and branch arms.

use super::export::ran_hulls;
use super::layout::{addr_bits, class_guard, joins, Cx};
use super::{analysis, func, inst, vsa, Opts};
use crate::analysis::Flow;
use fixedbitset::FixedBitSet;
use rustc_hash::{FxHashMap, FxHashSet};

/// What the run facts ([`Opts::ran`]) give beyond the instructions that ran: an instruction of
/// a class of copies runs where its copy in any of them ran, so the copies fold into one
/// function. What only another copy's run shows is recorded.
pub(super) struct Runs {
    /// The instructions taken to have run: those that ran and their class copies.
    pub(super) executed: FixedBitSet,
    /// The instructions that ran.
    pub(super) ran: FixedBitSet,
    /// The copies taken to have run only for another's run, and their copy index.
    pub(super) class_run: Vec<(u16, u16)>,
    /// The nodes of classes some of whose copies ran and some not.
    pub(super) mixed: Vec<Vec<Option<u16>>>,
    /// Every set of copies the passes over the run facts considered, the latest reason
    /// first ([`inst::find_report`]).
    pub(super) classes: Vec<inst::Candidate>,
    /// Per instruction of a class of copies, every copy's instruction (`None`: a copy without
    /// it).
    copies: FxHashMap<u16, Vec<Option<u16>>>,
    /// The branch arms `(branch, target)` that are unreachable ([`Opts::unreachable`]).
    dead: FxHashSet<(u16, u16)>,
    /// The instructions of copies taken to have run on a side their copy never takes (an
    /// unreachable arm, as far as its copy ran past it): the class keeps the side the other
    /// copies run.
    beyond: FixedBitSet,
    /// The instructions a class may prove ([`Opts::unproven`]), until it is known which.
    pub(super) unproven: FixedBitSet,
    /// [`Opts::proving`].
    proving: FixedBitSet,
}

impl Runs {
    pub(super) fn new(cx: &Cx) -> Option<Self> {
        let ran = addr_bits(cx.opts.ran.as_ref()?.iter().copied());
        // They run, storing nothing, until the classes say which of them do.
        let tried = cx.opts.unproven.iter().filter(|_| cx.folds());
        let unproven = addr_bits(tried.copied());
        let mut executed = ran.clone();
        executed.union_with(&unproven);
        Some(Runs {
            executed,
            ran,
            class_run: Vec::new(),
            mixed: Vec::new(),
            classes: Vec::new(),
            copies: FxHashMap::default(),
            dead: cx.opts.unreachable.iter().copied().collect(),
            beyond: FixedBitSet::with_capacity(0x10000),
            unproven,
            proving: addr_bits(cx.opts.proving.iter().copied()),
        })
    }

    /// The entries of functions `g` calls from instructions that ran.
    pub(super) fn entries_of(&self, g: &analysis::Graph) -> FxHashSet<u16> {
        (g.vars.iter())
            .filter(|(pc, _)| self.ran.contains(**pc as usize))
            .flat_map(|(_, vs)| vs.iter())
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                _ => Vec::new(),
            })
            .filter(|t| self.ran.contains(*t as usize))
            .collect()
    }

    /// The call sites of each function by entry: the planned functions' calls in `plans`.
    pub(super) fn sites_of(&self, plans: &[func::Plan]) -> FxHashMap<u16, u32> {
        let mut sites: FxHashMap<u16, u32> = FxHashMap::default();
        for f in (plans.iter().filter(|p| p.inst.is_none())).flat_map(|p| p.callees()) {
            *sites.entry(f.0).or_default() += 1;
        }
        sites
    }

    /// Takes every copy of a class node of `graph` to have run where one did: whether that
    /// adds instructions to [`Runs::executed`].
    pub(super) fn classes(&mut self, graph: &analysis::Graph, roots: &[u16]) -> bool {
        let before = self.executed.count_ones(..);
        self.copies.clear();
        self.mixed.clear();
        self.class_run.clear();
        let calls: FxHashSet<u16> = (graph.vars.values().flatten())
            .flat_map(|v| match &v.flow {
                Flow::Jsr { t, .. } => t.all().to_vec(),
                _ => Vec::new(),
            })
            .collect();
        let sides = inst::Sides {
            dead: &self.dead,
            beyond: &self.beyond,
        };
        let (found, wanted, classes) = inst::find_sides_report(graph, roots, &calls, Some(&sides));
        self.classes = inst::merge(&classes, &self.classes);
        self.unreachable_sides(graph, &wanted);
        for c in found {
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
        self.executed.count_ones(..) > before || self.proven()
    }

    /// Settles which unproven instructions ran: those a class pairs with one of
    /// [`Opts::proving`]. Whether there were any: the classes are then sought anew from what ran.
    fn proven(&mut self) -> bool {
        let tried = std::mem::take(&mut self.unproven);
        let proves = |p: &u16| self.proving.contains(*p as usize);
        let proven: Vec<usize> = (tried.ones())
            .filter(|&p| {
                let copies = self.copies.get(&(p as u16));
                copies.is_some_and(|c| c.iter().flatten().any(proves))
            })
            .collect();
        self.ran.extend(proven);
        if !tried.is_clear() {
            self.executed = self.ran.clone();
            self.beyond.clear();
            self.classes.clear();
        }
        !tried.is_clear()
    }

    /// Takes each never-run start of `wanted` (beside a start of a copy that ran, in step with
    /// it: [`inst::find_sides`]) to have run, with the straight-line run from it in step with
    /// the copy's that ran: a side its copy never takes, constant code the copy never runs,
    /// so the copies fold with it.
    fn unreachable_sides(&mut self, graph: &analysis::Graph, wanted: &[(u16, u16)]) {
        for &(r, k) in wanted {
            let (mut p, mut q) = (r, k);
            loop {
                self.executed.insert(q as usize);
                self.beyond.insert(q as usize);
                let next = graph.vars.get(&p).filter(|v| v.len() == 1);
                let Some(Flow::Next(n)) = next.map(|v| &v[0].flow) else {
                    break;
                };
                let m = q.wrapping_add(n.wrapping_sub(p));
                if !self.executed.contains(*n as usize)
                    || self.executed.contains(m as usize)
                    || graph.img[m as usize] != graph.img[*n as usize]
                {
                    break;
                }
                (p, q) = (*n, m);
            }
        }
    }

    /// Gives `g` the run facts' arms, the code they cut off and the bounds of the addresses
    /// they record.
    pub(super) fn apply(&self, g: &mut analysis::Graph, opts: &Opts) {
        let arms: FxHashSet<(u16, u16)> = opts.ran_edges.iter().copied().collect();
        let vars = g.vars.iter().map(|(&pc, vs)| (pc, &vs[..]));
        g.joins = joins(vars, &arms, &self.copies);
        g.dead = (opts.unreachable.iter().copied())
            .filter(|e| !arms.contains(e))
            .collect();
        g.arms = Some(arms);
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
