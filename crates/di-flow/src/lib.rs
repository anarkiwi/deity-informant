//! The dataflow solver's core, shared by the analyses of deity-informant: a worklist in one of
//! the solver's orders ([`Worklist`]) and the states of a fixpoint ([`Fixpoint`]), each key's
//! state joined from what reaches it and requeued only when it changes. The transfers, the
//! lattices and the graphs are the clients': `deity_informant.flow.solve` (through
//! `_native.flow`) and di-lift's value-set analysis. Opcode semantics are di-sem's.

use rustc_hash::{FxHashMap, FxHashSet};
use std::cmp::Reverse;
use std::collections::{BinaryHeap, VecDeque};
use std::hash::Hash;

/// The order a [`Worklist`] gives its keys back in.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Order {
    /// Least rank first, each key queued once at a time.
    Rpo,
    /// First queued first, each key queued once at a time.
    Fifo,
    /// Last queued first, every push kept: a stack of every change.
    Lifo,
}

impl Order {
    /// The order named `rpo`, `fifo` or `lifo`.
    pub fn named(name: &str) -> Option<Order> {
        match name {
            "rpo" => Some(Order::Rpo),
            "fifo" => Some(Order::Fifo),
            "lifo" => Some(Order::Lifo),
            _ => None,
        }
    }
}

/// The keys waiting to be stepped.
#[derive(Clone, Debug)]
pub struct Worklist<K> {
    order: Order,
    fifo: VecDeque<K>,
    heap: BinaryHeap<Reverse<(u32, K)>>,
    stack: Vec<K>,
    queued: FxHashSet<K>,
}

impl<K: Copy + Eq + Hash + Ord> Worklist<K> {
    /// An empty worklist in `order`.
    pub fn new(order: Order) -> Self {
        Worklist {
            order,
            fifo: VecDeque::new(),
            heap: BinaryHeap::new(),
            stack: Vec::new(),
            queued: FxHashSet::default(),
        }
    }

    /// Queue `k` of `rank` (its place in [`Order::Rpo`]; the other orders ignore it).
    pub fn push(&mut self, k: K, rank: u32) {
        match self.order {
            Order::Lifo => self.stack.push(k),
            _ if !self.queued.insert(k) => {}
            Order::Rpo => self.heap.push(Reverse((rank, k))),
            Order::Fifo => self.fifo.push_back(k),
        }
    }

    /// The next key to step.
    pub fn pop(&mut self) -> Option<K> {
        let k = match self.order {
            Order::Lifo => return self.stack.pop(),
            Order::Rpo => self.heap.pop().map(|Reverse((_, k))| k),
            Order::Fifo => self.fifo.pop_front(),
        }?;
        self.queued.remove(&k);
        Some(k)
    }

    /// Whether no key waits.
    pub fn is_empty(&self) -> bool {
        self.fifo.is_empty() && self.heap.is_empty() && self.stack.is_empty()
    }
}

/// A fixpoint's states by key, in the order each key was first reached, and the keys whose
/// state changed since they were last stepped.
#[derive(Clone, Debug)]
pub struct Fixpoint<K, S> {
    pub state: FxHashMap<K, S>,
    pub reached: Vec<K>,
    pub work: Worklist<K>,
}

impl<K: Copy + Eq + Hash + Ord, S: PartialEq> Fixpoint<K, S> {
    /// No state, an empty worklist in `order`.
    pub fn new(order: Order) -> Self {
        Fixpoint {
            state: FxHashMap::default(),
            reached: Vec::new(),
            work: Worklist::new(order),
        }
    }

    /// Join `s` into `k`'s state by `join(old, s)` (`s` itself where `k` has none), queueing
    /// `k` of `rank` where its state changed; whether it did.
    pub fn put<E>(
        &mut self,
        k: K,
        s: S,
        rank: u32,
        join: impl FnOnce(&S, S) -> Result<S, E>,
    ) -> Result<bool, E> {
        let new = match self.state.get(&k) {
            None => {
                self.reached.push(k);
                s
            }
            Some(old) => {
                let new = join(old, s)?;
                if &new == old {
                    return Ok(false);
                }
                new
            }
        };
        self.state.insert(k, new);
        self.work.push(k, rank);
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::convert::Infallible;

    fn drain<K: Copy + Eq + Hash + Ord>(w: &mut Worklist<K>) -> Vec<K> {
        std::iter::from_fn(|| w.pop()).collect()
    }

    #[test]
    fn orders_are_named() {
        assert_eq!(Order::named("rpo"), Some(Order::Rpo));
        assert_eq!(Order::named("fifo"), Some(Order::Fifo));
        assert_eq!(Order::named("lifo"), Some(Order::Lifo));
        assert_eq!(Order::named("dfs"), None);
    }

    #[test]
    fn rpo_takes_the_least_rank_once_at_a_time() {
        let mut w = Worklist::new(Order::Rpo);
        for (k, r) in [(7u32, 3), (5, 1), (7, 3), (9, 2)] {
            w.push(k, r);
        }
        assert_eq!(drain(&mut w), [5, 9, 7]);
        w.push(7, 3);
        assert_eq!(drain(&mut w), [7]);
        assert!(w.is_empty());
    }

    #[test]
    fn fifo_keeps_the_first_push_and_lifo_every_push() {
        let mut f = Worklist::new(Order::Fifo);
        let mut l = Worklist::new(Order::Lifo);
        for k in [3u32, 1, 3, 2] {
            f.push(k, 0);
            l.push(k, 0);
        }
        assert_eq!(drain(&mut f), [3, 1, 2]);
        assert_eq!(drain(&mut l), [2, 3, 1, 3]);
    }

    #[test]
    fn a_put_queues_only_a_change_and_keeps_first_reach_order() {
        let mut fx: Fixpoint<u32, u64> = Fixpoint::new(Order::Fifo);
        let or = |a: &u64, b: u64| Ok::<_, Infallible>(a | b);
        assert_eq!(fx.put(4, 1, 0, or), Ok(true));
        assert_eq!(fx.put(2, 1, 0, or), Ok(true));
        assert_eq!(fx.work.pop(), Some(4));
        assert_eq!(fx.put(4, 1, 0, or), Ok(false));
        assert!(fx.work.pop() == Some(2) && fx.work.is_empty());
        assert_eq!(fx.put(4, 2, 0, or), Ok(true));
        assert_eq!((fx.state[&4], fx.reached.clone()), (3, vec![4, 2]));
        assert_eq!(fx.work.pop(), Some(4));
    }

    #[test]
    fn a_failed_join_changes_nothing() {
        let mut fx: Fixpoint<u32, u64> = Fixpoint::new(Order::Rpo);
        fx.put(1, 1, 0, |_, s| Ok::<_, ()>(s)).unwrap();
        fx.work.pop();
        assert_eq!(fx.put(1, 2, 0, |_, _| Err("no")), Err("no"));
        assert!(fx.state[&1] == 1 && fx.work.is_empty());
    }
}
