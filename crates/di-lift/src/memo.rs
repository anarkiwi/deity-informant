//! Results kept by the whole of what they were computed from.

use std::sync::{Arc, Mutex};
use std::time::Instant;

/// Cumulative counters for one lift session.
#[derive(Clone, Copy, Default)]
pub struct SolveStats {
    pub lifts: usize,
    pub invalidations: usize,
    pub hits: usize,
    /// First hit of an entry retained from an earlier lift.
    pub reused: usize,
    pub misses: usize,
    pub recomputations: usize,
    pub evictions: usize,
    pub retained: usize,
    pub key_ns: u128,
}

struct Store<K, V> {
    /// Least recently asked first.
    kept: Vec<(K, Arc<V>)>,
    /// Number of entries preceding all accesses by the current lift.
    prior: usize,
    stats: SolveStats,
}

/// A fresh memo per ordinary lift. Sessions retain it across compatible calls.
pub(crate) struct Memo<K, V> {
    store: Mutex<Store<K, V>>,
    limit: usize,
    verify: Option<bool>,
}

impl<K: PartialEq, V: PartialEq> Memo<K, V> {
    pub(crate) fn new(limit: usize) -> Self {
        Self {
            store: Mutex::new(Store {
                kept: Vec::new(),
                prior: 0,
                stats: SolveStats::default(),
            }),
            limit,
            verify: None,
        }
    }

    pub(crate) fn tracked(limit: usize, verify: bool) -> Self {
        Self {
            verify: Some(verify),
            ..Self::new(limit)
        }
    }

    pub(crate) fn begin(&mut self, invalidate: bool) {
        let state = self.store.get_mut().unwrap_or_else(|e| e.into_inner());
        state.stats.lifts += 1;
        if invalidate {
            state.stats.invalidations += 1;
            state.kept.clear();
        }
        state.prior = state.kept.len();
    }

    pub(crate) fn stats(&self) -> SolveStats {
        let state = self.store.lock().unwrap_or_else(|e| e.into_inner());
        SolveStats {
            retained: state.kept.len(),
            ..state.stats
        }
    }

    fn verify(&self) -> bool {
        cfg!(debug_assertions) || self.verify == Some(true)
    }

    fn find(&self, key: &K, key_ns: Option<u128>) -> Option<Arc<V>> {
        let mut state = self.store.lock().unwrap_or_else(|e| e.into_inner());
        let hit = state.kept.iter().rposition(|e| e.0 == *key);
        if let Some(ns) = key_ns {
            state.stats.key_ns += ns;
            if let Some(i) = hit {
                state.stats.hits += 1;
                state.stats.recomputations += usize::from(self.verify());
                if i < state.prior {
                    state.prior -= 1;
                    state.stats.reused += 1;
                }
            } else {
                state.stats.misses += 1;
            }
        }
        state.kept[hit?..].rotate_left(1);
        state.kept.last().map(|e| e.1.clone())
    }

    /// A hit replays the computation in verification mode and debug builds.
    pub(crate) fn get(&self, key: impl FnOnce() -> K, compute: impl Fn() -> V) -> Arc<V> {
        let t = self.verify.map(|_| Instant::now());
        let key = key();
        if let Some(v) = self.find(&key, t.map(|start| start.elapsed().as_nanos())) {
            if self.verify() {
                assert!(*v == compute(), "a kept result's key leaves out an input");
            }
            return v;
        }
        let v = Arc::new(compute());
        let mut state = self.store.lock().unwrap_or_else(|e| e.into_inner());
        state.kept.push((key, v.clone()));
        let over = state.kept.len().saturating_sub(self.limit);
        if over > 0 {
            state.kept.drain(..over);
            state.prior = state.prior.saturating_sub(over);
            state.stats.evictions += over;
        }
        v
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    #[test]
    fn the_last_keys_asked_are_kept() {
        let (m, runs) = (Memo::new(2), Cell::new(0));
        let ask = |k: u32| {
            runs.set(0);
            let v = m.get(
                || k,
                || {
                    runs.set(runs.get() + 1);
                    k * 10
                },
            );
            assert_eq!(*v, k * 10);
            runs.get() == 1 && m.store.lock().unwrap().kept.last().unwrap().0 == k
        };
        assert!(ask(1) && ask(2));
        let first = m.find(&1, None).unwrap();
        assert!(Arc::ptr_eq(&first, &m.get(|| 1, || 10)));
        assert!(ask(3));
        assert!(m.find(&2, None).is_none() && m.find(&1, None).is_some());
    }

    #[test]
    #[cfg(debug_assertions)]
    #[should_panic(expected = "leaves out an input")]
    fn a_key_that_leaves_out_an_input_is_caught() {
        let (m, n) = (Memo::new(2), Cell::new(0));
        for _ in 0..2 {
            m.get(
                || (),
                || {
                    n.set(n.get() + 1);
                    n.get()
                },
            );
        }
    }

    #[test]
    fn session_counts_first_reuse_and_evicted_entries() {
        let mut m = Memo::tracked(2, true);
        m.begin(false);
        for i in [1, 2] {
            m.get(|| i, || i);
        }
        m.begin(false);
        for i in [3, 2, 2] {
            m.get(|| i, || i);
        }
        let s = m.stats();
        assert_eq!(
            (s.hits, s.reused, s.misses, s.evictions, s.retained),
            (2, 1, 3, 1, 2)
        );
        m.begin(true);
        assert_eq!(m.stats().retained, 0);
    }

    #[test]
    #[should_panic(expected = "leaves out an input")]
    fn verification_refuses_a_stale_hit() {
        let mut m = Memo::tracked(2, true);
        m.begin(false);
        m.get(|| 0, || 1);
        m.begin(false);
        m.get(|| 0, || 2);
    }
}
