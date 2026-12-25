//! Results kept by the whole of what they were computed from.

use std::sync::{Arc, Mutex};

/// The results of the last keys asked, each for a key equal to its own only. A build with
/// debug assertions computes each kept result again and holds it to be the same.
pub(crate) struct Memo<K, V> {
    /// Least recently asked first.
    kept: Mutex<Vec<(K, Arc<V>)>>,
    limit: usize,
}

impl<K: PartialEq, V: PartialEq> Memo<K, V> {
    /// Keeps at most `limit` results.
    pub(crate) fn new(limit: usize) -> Self {
        Memo {
            kept: Mutex::new(Vec::new()),
            limit,
        }
    }

    /// The result kept for `key`, moved to the last asked.
    fn find(&self, key: &K) -> Option<Arc<V>> {
        let mut kept = self.kept.lock().unwrap_or_else(|e| e.into_inner());
        let i = kept.iter().rposition(|e| e.0 == *key)?;
        kept[i..].rotate_left(1);
        kept.last().map(|e| e.1.clone())
    }

    /// What `compute` gives for `key`, all it depends on: threads asking one key at once may
    /// each compute it.
    pub(crate) fn get(&self, key: K, compute: impl Fn() -> V) -> Arc<V> {
        if let Some(v) = self.find(&key) {
            debug_assert!(*v == compute(), "a kept result's key leaves out an input");
            return v;
        }
        let v = Arc::new(compute());
        let mut kept = self.kept.lock().unwrap_or_else(|e| e.into_inner());
        kept.push((key, v.clone()));
        let over = kept.len().saturating_sub(self.limit);
        kept.drain(..over);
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
            let v = m.get(k, || {
                runs.set(runs.get() + 1);
                k * 10
            });
            assert_eq!(*v, k * 10);
            runs.get() == 1 && m.kept.lock().unwrap().last().unwrap().0 == k
        };
        assert!(ask(1) && ask(2));
        let first = m.find(&1).unwrap();
        assert!(Arc::ptr_eq(&first, &m.get(1, || 10)));
        assert!(ask(3));
        assert!(m.find(&2).is_none() && m.find(&1).is_some());
    }

    #[test]
    #[cfg(debug_assertions)]
    #[should_panic(expected = "leaves out an input")]
    fn a_key_that_leaves_out_an_input_is_caught() {
        let (m, n) = (Memo::new(2), Cell::new(0));
        for _ in 0..2 {
            m.get((), || {
                n.set(n.get() + 1);
                n.get()
            });
        }
    }
}
