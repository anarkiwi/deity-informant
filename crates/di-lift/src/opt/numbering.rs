//! Value numbering and store forwarding over extended basic blocks.

use super::checkpoints::preds;
use super::Ctx;
use crate::analysis::{iv_op, Iv};
use crate::ir::{fold, k, key, mask, mem, other, Block, Function, LOp};
use di_pcode::{Opc, Space, Vn};
use fixedbitset::FixedBitSet;
use rustc_hash::FxHashMap;

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
enum Val {
    K(u32),
    S(u32),
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct SKey {
    opc: Opc,
    a: Val,
    b: Val,
    size: u8,
    size0: u8,
}

#[derive(Clone, Copy, Debug)]
struct Sym {
    key: Option<SKey>,
    size: u8,
    iv: Iv,
    /// The bits that may be set.
    bits: u32,
}

impl Sym {
    fn is_bool(&self) -> bool {
        self.size == 1 && self.iv.hi <= 1
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum MemKey {
    Const(u16),
    /// Stack-relative address with a wrapping offset.
    Stack(u32, u8),
    Other(u32),
}

/// A known memory byte: key and value.
type Known = (MemKey, Val);

#[derive(Default)]
struct St {
    vmap: FxHashMap<u32, Val>,
    mem: Vec<Known>,
    /// Changes to undo when leaving a block of the extended basic block.
    undo: Vec<Undo>,
}

enum Undo {
    Var(u32, Option<Val>),
    MemPush,
    MemKill(usize, Known),
}

impl St {
    fn set(&mut self, k: u32, v: Val) {
        let old = self.vmap.insert(k, v);
        self.undo.push(Undo::Var(k, old));
    }
    fn remember(&mut self, e: Known) {
        self.mem.push(e);
        self.undo.push(Undo::MemPush);
    }
    fn forget(&mut self, mut dead: impl FnMut(MemKey) -> bool) {
        let mut i = 0;
        while i < self.mem.len() {
            if dead(self.mem[i].0) {
                let e = self.mem.remove(i);
                self.undo.push(Undo::MemKill(i, e));
            } else {
                i += 1;
            }
        }
    }
    fn rewind(&mut self, mark: usize) {
        while self.undo.len() > mark {
            match self.undo.pop().unwrap() {
                Undo::Var(k, Some(v)) => {
                    self.vmap.insert(k, v);
                }
                Undo::Var(k, None) => {
                    self.vmap.remove(&k);
                }
                Undo::MemPush => {
                    self.mem.pop();
                }
                Undo::MemKill(i, e) => self.mem.insert(i, e),
            }
        }
    }
}

struct Lvn<'a> {
    cx: &'a Ctx<'a>,
    /// The function's lane registers, which hold 0 or 1.
    lanes: std::ops::Range<u32>,
    syms: Vec<Sym>,
    hc: FxHashMap<SKey, u32>,
    holders: FxHashMap<u32, Vec<Vn>>,
}

impl Lvn<'_> {
    fn leaf(&mut self, size: u8, iv: Iv) -> u32 {
        self.syms.push(Sym {
            key: None,
            size,
            iv,
            bits: below(iv.hi),
        });
        (self.syms.len() - 1) as u32
    }
    fn iv(&self, v: Val) -> Iv {
        match v {
            Val::K(x) => Iv::exact(x),
            Val::S(s) => self.syms[s as usize].iv,
        }
    }
    fn is_bool(&self, v: Val) -> bool {
        match v {
            Val::K(x) => x <= 1,
            Val::S(s) => self.syms[s as usize].is_bool(),
        }
    }
    /// The bits of `v` that may be set.
    fn bits(&self, v: Val) -> u32 {
        match v {
            Val::K(x) => x,
            Val::S(s) => self.syms[s as usize].bits,
        }
    }
    /// The operands of `v` when it is `opc(x, y)` of its own size.
    fn split(&self, v: Val, opc: Opc, size: u8) -> Option<(Val, Val)> {
        match self.skey(v) {
            Some(SKey {
                opc: o,
                a,
                b,
                size: sz,
                ..
            }) if o == opc && sz == size => Some((a, b)),
            _ => None,
        }
    }
    fn skey(&self, v: Val) -> Option<SKey> {
        match v {
            Val::S(s) => self.syms[s as usize].key,
            Val::K(_) => None,
        }
    }
    fn val(&mut self, st: &mut St, v: Vn) -> Val {
        if v.space() == Space::Const {
            return Val::K(v.off());
        }
        if let Some(&x) = st.vmap.get(&key(v)) {
            return x;
        }
        let flag = v.space() == Space::Reg
            && ((8..15).contains(&v.off()) || self.lanes.contains(&v.off()));
        let iv = if flag {
            Iv { lo: 0, hi: 1 }
        } else {
            Iv::full(v.size())
        };
        let s = self.leaf(v.size() as u8, iv);
        st.set(key(v), Val::S(s));
        self.holders.entry(s).or_default().push(v);
        Val::S(s)
    }
    /// A varnode holding `x` now, else `orig`.
    fn vn(&self, st: &St, x: Val, size: u32, orig: Vn) -> Vn {
        match x {
            Val::K(c) if c & mask(size) <= 0xffff => k(c, size as u8),
            Val::K(_) => orig,
            Val::S(s) => self
                .holders
                .get(&s)
                .and_then(|h| {
                    h.iter()
                        .copied()
                        .find(|&h| st.vmap.get(&key(h)) == Some(&x) && h.size() == size)
                })
                .unwrap_or(orig),
        }
    }
    /// The value of `opc(a, b)`: a constant, an existing symbol, or a new one (`true`).
    fn simplify(&mut self, opc: Opc, a: Val, b: Val, size: u8, size0: u8) -> (Val, bool) {
        let m = mask(size as u32);
        use Val::{K, S};
        if let (K(x), K(y)) = (a, b) {
            return (K(fold(opc, x, y, size as u32, size0 as u32)), false);
        }
        let commutes = matches!(
            opc,
            Opc::IntAdd | Opc::IntAnd | Opc::IntOr | Opc::IntXor | Opc::IntEqual | Opc::IntNotEqual
        );
        let (a, b) = match (a, b) {
            (K(_), S(_)) if commutes => (b, a),
            (S(x), S(y)) if commutes && y < x => (b, a),
            _ => (a, b),
        };
        let same = a == b;
        let r = match (opc, a, b) {
            (Opc::Copy | Opc::IntZext, S(s), _) if self.syms[s as usize].size == size => Some(a),
            (Opc::IntSub, _, _) if same => Some(K(0)),
            (Opc::IntSub, _, K(c)) => {
                return self.simplify(Opc::IntAdd, a, K(c.wrapping_neg() & m), size, size0)
            }
            (Opc::IntAdd, _, K(0)) => Some(a),
            (Opc::IntAdd, S(_), K(c)) => match self.skey(a) {
                Some(SKey {
                    opc: Opc::IntAdd,
                    a: x,
                    b: K(d),
                    size: sz,
                    ..
                }) if sz == size => {
                    return self.simplify(Opc::IntAdd, x, K((c + d) & m), size, size0)
                }
                _ => None,
            },
            (Opc::IntAnd, _, K(0)) => Some(K(0)),
            (Opc::IntAnd, S(_), K(c)) if self.bits(a) & c == 0 => Some(K(0)),
            (Opc::IntAnd, S(_), K(c)) if self.bits(a) & !c & m == 0 => Some(a),
            // Terms of an or with no bit in the mask drop out.
            (Opc::IntAnd, S(_), K(c)) if matches!(self.split(a, Opc::IntOr, size), Some((x, y)) if self.bits(x) & c == 0 || self.bits(y) & c == 0) =>
            {
                let (x, y) = self.split(a, Opc::IntOr, size).unwrap();
                let z = if self.bits(x) & c == 0 { y } else { x };
                return self.simplify(Opc::IntAnd, z, K(c), size, size0);
            }
            (Opc::IntRight, S(_), K(c)) if c < 32 && self.bits(a) >> c == 0 => Some(K(0)),
            // A right shift distributes over an or and undoes a left shift losing no bits.
            (Opc::IntRight, S(_), K(c)) if c < 32 && self.split(a, Opc::IntOr, size).is_some() => {
                let (x, y) = self.split(a, Opc::IntOr, size).unwrap();
                let x = self.simplify(Opc::IntRight, x, K(c), size, size0).0;
                let y = self.simplify(Opc::IntRight, y, K(c), size, size0).0;
                return self.simplify(Opc::IntOr, x, y, size, size0);
            }
            (Opc::IntRight, S(_), K(c)) if matches!(self.split(a, Opc::IntLeft, size), Some((x, K(d))) if d < 32 && (self.bits(x) as u64) << d & !(m as u64) == 0) =>
            {
                let Some((x, K(d))) = self.split(a, Opc::IntLeft, size) else {
                    unreachable!()
                };
                return match d.cmp(&c) {
                    std::cmp::Ordering::Equal => (x, false),
                    std::cmp::Ordering::Greater => {
                        self.simplify(Opc::IntLeft, x, K(d - c), size, size0)
                    }
                    std::cmp::Ordering::Less => {
                        self.simplify(Opc::IntRight, x, K(c - d), size, size0)
                    }
                };
            }
            (Opc::IntAnd, S(_), K(c)) if self.iv(a).hi < c.isolate_lowest_one() => Some(K(0)),
            (Opc::IntAnd | Opc::IntOr | Opc::IntXor, S(_), K(c)) if matches!(self.skey(a), Some(SKey { opc: o, b: K(_), size: sz, .. }) if o == opc && sz == size) =>
            {
                let Some(SKey { a: x, b: K(d), .. }) = self.skey(a) else {
                    unreachable!()
                };
                let e = match opc {
                    Opc::IntAnd => c & d,
                    Opc::IntOr => c | d,
                    _ => c ^ d,
                };
                return self.simplify(opc, x, K(e), size, size0);
            }
            // `x & m | c` is `x` when `x` lies in the aligned block `[c, c | m]`.
            (Opc::IntOr, S(_), K(c)) if matches!(self.skey(a), Some(SKey { opc: Opc::IntAnd, a: x, b: K(k), .. }) if k & k.wrapping_add(1) == 0 && c & k == 0 && { let i = self.iv(x); i.lo >= c && i.hi <= c | k }) => {
                self.skey(a).map(|k| k.a)
            }
            (Opc::IntAnd, _, K(c)) if c == m => Some(a),
            (Opc::IntAnd, _, K(1)) if self.is_bool(a) => Some(a),
            (Opc::IntAnd | Opc::IntOr, _, _) if same => Some(a),
            (Opc::IntOr | Opc::IntXor, _, K(0)) => Some(a),
            (Opc::IntXor, _, _) if same => Some(K(0)),
            (Opc::IntLeft | Opc::IntRight, _, K(0)) => Some(a),
            (Opc::IntEqual | Opc::IntNotEqual, S(_), K(c)) if matches!(self.skey(a), Some(SKey { opc: Opc::IntAdd, b: K(_), size: sz, .. }) if sz == size0) =>
            {
                let Some(SKey { a: x, b: K(d), .. }) = self.skey(a) else {
                    unreachable!()
                };
                let m0 = mask(size0 as u32);
                return self.simplify(opc, x, K(c.wrapping_sub(d) & m0), size, size0);
            }
            (Opc::IntEqual, _, _) if same => Some(K(1)),
            (Opc::IntNotEqual, _, _) if same => Some(K(0)),
            (Opc::IntEqual, _, K(1)) | (Opc::IntNotEqual, _, K(0)) if self.is_bool(a) => Some(a),
            (Opc::IntEqual, _, K(0)) | (Opc::IntNotEqual, _, K(1)) if self.is_bool(a) => {
                return self.simplify(Opc::IntXor, a, K(1), 1, 1)
            }
            (Opc::IntXor, _, K(1)) if self.is_bool(a) => match self.skey(a) {
                Some(SKey {
                    opc: Opc::IntXor,
                    a: x,
                    b: K(1),
                    ..
                }) => Some(x),
                _ => None,
            },
            (Opc::IntCarry, _, K(0)) | (Opc::IntCarry, K(0), _) => Some(K(0)),
            _ => self.range_fold(opc, a, b, size0),
        };
        // An identity of a wider value is a truncation, not the value.
        let r = r.filter(|v| !matches!(v, S(s) if self.syms[*s as usize].size != size));
        if let Some(v) = r {
            return (v, false);
        }
        let sk = SKey {
            opc,
            a,
            b,
            size,
            size0,
        };
        if let Some(&s) = self.hc.get(&sk) {
            return (S(s), false);
        }
        let iv = match opc {
            Opc::IntZext => self.iv(a),
            _ => iv_op(opc, self.iv(a), self.iv(b), size as u32, size0 as u32),
        };
        let (p, q) = (self.bits(a), self.bits(b));
        let bits = below(iv.hi)
            & match (opc, b) {
                (Opc::Copy | Opc::IntZext, _) => p,
                (Opc::IntAnd, _) => p & q,
                (Opc::IntOr | Opc::IntXor, _) => p | q,
                (Opc::IntLeft, K(c)) if c < 32 => p << c & m,
                (Opc::IntRight, K(c)) if c < 32 => p >> c,
                _ => m,
            };
        self.syms.push(Sym {
            key: Some(sk),
            size,
            iv,
            bits,
        });
        let s = (self.syms.len() - 1) as u32;
        self.hc.insert(sk, s);
        (S(s), true)
    }
    /// Comparisons and carries decided by the operands' intervals.
    fn range_fold(&self, opc: Opc, a: Val, b: Val, size0: u8) -> Option<Val> {
        let (x, y) = (self.iv(a), self.iv(b));
        let m = mask(size0 as u32) as u64;
        let (lo, hi) = match opc {
            Opc::IntCarry => (x.lo as u64 + y.lo as u64 > m, x.hi as u64 + y.hi as u64 > m),
            Opc::IntLess => (x.hi < y.lo, x.lo < y.hi),
            Opc::IntLessEqual => (x.hi <= y.lo, x.lo <= y.hi),
            Opc::IntEqual | Opc::IntNotEqual if x.hi < y.lo || y.hi < x.lo => {
                let ne = (opc == Opc::IntNotEqual) as u32;
                return Some(Val::K(ne));
            }
            _ => return None,
        };
        (lo == hi).then_some(Val::K(lo as u32))
    }
    fn memkey(&self, a: Val) -> MemKey {
        match a {
            Val::K(x) => MemKey::Const(x as u16),
            Val::S(s) => {
                if let Some(SKey {
                    opc: Opc::IntOr,
                    a: Val::S(z),
                    b: Val::K(crate::ir::STACK_BASE),
                    ..
                }) = self.syms[s as usize].key
                {
                    if let Some(SKey {
                        opc: Opc::IntZext,
                        a: Val::S(w),
                        ..
                    }) = self.syms[z as usize].key
                    {
                        if self.syms[w as usize].size == 1 {
                            return match self.syms[w as usize].key {
                                Some(SKey {
                                    opc: Opc::IntAdd,
                                    a: Val::S(base),
                                    b: Val::K(c),
                                    ..
                                }) => MemKey::Stack(base, c as u8),
                                _ => MemKey::Stack(w, 0),
                            };
                        }
                    }
                }
                MemKey::Other(s)
            }
        }
    }
    fn key_iv(&self, m: MemKey) -> Iv {
        match m {
            MemKey::Const(a) => Iv::exact(a as u32),
            MemKey::Stack(..) => crate::analysis::PAGE1_IV,
            MemKey::Other(s) => self.syms[s as usize].iv,
        }
    }
    /// [`Self::alias`] of byte `x` with the `w` bytes at `y`.
    fn alias_w(&self, x: MemKey, y: MemKey, w: u32) -> bool {
        match y {
            _ if w == 1 => self.alias(x, y),
            MemKey::Const(c) => {
                (0..w).any(|i| self.alias(x, MemKey::Const(c.wrapping_add(i as u16))))
            }
            _ => {
                let (p, q) = (self.key_iv(x), self.key_iv(y));
                p.lo < q.hi + w && q.lo <= p.hi
            }
        }
    }
    fn alias(&self, x: MemKey, y: MemKey) -> bool {
        match (x, y) {
            (MemKey::Const(a), MemKey::Const(b)) => a == b,
            (MemKey::Stack(b1, o1), MemKey::Stack(b2, o2)) if b1 == b2 => o1 == o2,
            (MemKey::Other(a), MemKey::Other(b)) if a == b => true,
            _ => {
                let (p, q) = (self.key_iv(x), self.key_iv(y));
                p.lo <= q.hi && q.lo <= p.hi
            }
        }
    }
}

/// The bits of values up to `hi`.
pub(super) fn below(hi: u32) -> u32 {
    u32::MAX >> hi.leading_zeros()
}

/// Extended-basic-block roots: the entry, blocks without exactly one predecessor (counting
/// the branch arms no run takes, [`crate::ir::Block::unrun_in`]), and `CALL` returns.
pub(super) fn roots(f: &Function) -> FixedBitSet {
    let p = preds(f);
    let mut root = FixedBitSet::with_capacity(f.blocks.len());
    root.insert(0);
    for (i, &c) in p.iter().enumerate() {
        if c + f.blocks[i].unrun_in != 1 {
            root.insert(i);
        }
    }
    for b in &f.blocks {
        if let Some(r) = b.call_return() {
            root.insert(r as usize);
        }
    }
    root
}

/// Children of `b` in its extended basic block.
fn ebb_children(f: &Function, root: &FixedBitSet, b: u32) -> Vec<u32> {
    let mut succ: Vec<u32> = f.blocks[b as usize].succs(&f.tables).collect();
    succ.sort_unstable();
    succ.dedup();
    succ.retain(|&s| !root.contains(s as usize));
    succ
}

/// Give every temporary definition its own number within its extended basic block, so value
/// numbering can keep using values the emitted code overwrote.
pub(super) fn rename(f: &mut Function) {
    let root = roots(f);
    let mut most = 0u32;
    for r in root.ones() {
        // Ops of the extended basic block bound its definitions; a larger one keeps the
        // emitted numbering.
        let mut size = 0usize;
        let mut work = vec![r as u32];
        while let Some(b) = work.pop() {
            size += 2 * f.blocks[b as usize].ops.len();
            work.extend(ebb_children(f, &root, b));
        }
        if size >= 0xffff {
            most = most.max(f.ntemps);
            continue;
        }
        let mut next = 0u32;
        let mut stack = vec![(r as u32, FxHashMap::<u32, u16>::default())];
        while let Some((b, mut map)) = stack.pop() {
            for op in &mut f.blocks[b as usize].ops {
                let arity = op.arity();
                for v in op.ins[..arity].iter_mut() {
                    if v.space() == Space::Unique {
                        let n = *map.entry(v.off()).or_insert_with(|| {
                            next += 1;
                            (next - 1) as u16
                        });
                        *v = crate::ir::tmp(n, v.size() as u8);
                    }
                }
                if op.out.space() == Space::Unique {
                    next += 1;
                    map.insert(op.out.off(), (next - 1) as u16);
                    op.out = crate::ir::tmp((next - 1) as u16, op.out.size() as u8);
                }
            }
            let kids = ebb_children(f, &root, b);
            for k in kids {
                stack.push((k, map.clone()));
            }
        }
        most = most.max(next);
    }
    f.ntemps = most;
}

/// Value numbering over extended basic blocks, seeded with `consts` at their roots.
pub(super) fn number(f: &mut Function, cx: &Ctx, consts: &[Vec<(u16, u32)>]) {
    let root = roots(f);
    let mut lv = Lvn {
        cx,
        lanes: f.lanes(),
        syms: Vec::new(),
        hc: FxHashMap::default(),
        holders: FxHashMap::default(),
    };
    let mut st = St::default();
    for r in root.ones() {
        st.vmap.clear();
        st.mem.clear();
        st.undo.clear();
        for &(i, v) in &consts[r] {
            st.vmap.insert(key(crate::ir::reg(i, 1)), Val::K(v));
        }
        // Depth-first over the tree, undoing each block's changes after its subtree.
        let mut stack: Vec<(u32, Option<usize>)> = vec![(r as u32, None)];
        while let Some((b, mark)) = stack.pop() {
            if let Some(m) = mark {
                st.rewind(m);
                continue;
            }
            stack.push((b, Some(st.undo.len())));
            number_block(&mut lv, &mut f.blocks[b as usize], &f.tables, &mut st);
            for s in ebb_children(f, &root, b) {
                stack.push((s, None));
            }
        }
    }
}

fn number_block(lv: &mut Lvn, blk: &mut Block, tables: &[Vec<(u16, u32)>], st: &mut St) {
    let cx = lv.cx;
    let ops = std::mem::take(&mut blk.ops);
    let mut out: Vec<LOp> = Vec::with_capacity(ops.len());
    for mut op in ops {
        let arity = op.arity();
        let a = if arity > 0 {
            lv.val(st, op.ins[0])
        } else {
            Val::K(0)
        };
        let b = if arity > 1 {
            lv.val(st, op.ins[1])
        } else {
            Val::K(0)
        };
        for (i, slot) in op.ins.iter_mut().enumerate().take(arity) {
            let x = if i == 0 { a } else { b };
            *slot = lv.vn(st, x, slot.size(), *slot);
        }
        let mut result: Option<(Val, bool)> = None;
        match op.opc {
            Opc::Load if op.out.is_none() => {
                let quiet = matches!(a, Val::K(x) if !cx.volatile.iter().any(|&(lo, hi)| (lo..hi).contains(&x)));
                if quiet || arity > 1 && b == Val::K(0) {
                    continue;
                }
                if matches!(b, Val::K(_)) {
                    op.ins[1] = Vn::NONE;
                }
            }
            Opc::Load => {
                if let Val::K(x) = a {
                    if !cx.volatile.iter().any(|&(lo, hi)| (lo..hi).contains(&x)) {
                        op.aux &= !mem::VOLATILE;
                    }
                }
                let mk = lv.memkey(a);
                let w = op.out.size();
                let byte = w == 1 && op.plain();
                let hit = byte
                    .then(|| st.mem.iter().find(|e| e.0 == mk).copied())
                    .flatten();
                if let Some((_, v)) = hit {
                    result = Some((v, false));
                } else {
                    let held = match a {
                        Val::K(x) if byte && op.aux & mem::VOLATILE == 0 => {
                            let i = cx.steady.binary_search_by_key(&x, |e| e.0 as u32);
                            i.ok().map(|i| cx.steady[i].1)
                        }
                        _ => None,
                    };
                    let s = lv.leaf(w as u8, held.unwrap_or(Iv::full(w)));
                    if byte {
                        st.remember((mk, Val::S(s)));
                    }
                    result = Some((Val::S(s), true));
                }
            }
            Opc::Store => {
                if let Val::K(x) = a {
                    if !cx.volatile.iter().any(|&(lo, hi)| (lo..hi).contains(&x)) {
                        op.aux &= !mem::VOLATILE;
                    }
                }
                let mk = lv.memkey(a);
                let w = op.ins[1].size();
                let byte = op.plain() && w == 1;
                if byte && st.mem.contains(&(mk, b)) {
                    continue;
                }
                st.forget(|e| lv.alias_w(e, mk, w));
                if byte {
                    st.remember((mk, b));
                }
            }
            Opc::CBranch => {
                if let Val::K(c) = a {
                    if c != 0 {
                        out.push(LOp::new(Opc::Branch, Vn::NONE, Vn::NONE, Vn::NONE, op.aux));
                        break;
                    }
                    continue;
                }
            }
            Opc::BranchInd => {
                if let Val::K(t) = a {
                    let tb = &tables[op.aux as usize];
                    op = match tb.binary_search_by_key(&(t as u16), |e| e.0) {
                        Ok(i) => LOp::new(Opc::Branch, Vn::NONE, Vn::NONE, Vn::NONE, tb[i].1),
                        Err(_) => LOp {
                            why: op.why,
                            ..LOp::new(Opc::CallOther, Vn::NONE, k(t, 2), Vn::NONE, other::DEOPT)
                        },
                    };
                }
            }
            Opc::CallOther if op.aux == other::CODECHK => {
                let c = match (a, b) {
                    (Val::K(x), _) if !cx.constcode.contains(x as usize) => Some(0),
                    (Val::K(x), Val::K(y)) => Some((cx.img[x as usize] as u32 != y) as u32),
                    _ => None,
                };
                result = Some(match c {
                    Some(c) => (Val::K(c), false),
                    None => (Val::S(lv.leaf(1, Iv { lo: 0, hi: 1 })), true),
                });
            }
            Opc::CallOther | Opc::Branch | Opc::Return | Opc::Call => {}
            opc => {
                let size0 = if arity > 0 { op.ins[0].size() as u8 } else { 0 };
                result = Some(lv.simplify(opc, a, b, op.out.size() as u8, size0));
            }
        }
        if let Some((v, fresh)) = result {
            let dst = op.out;
            if !fresh {
                let src = lv.vn(st, v, dst.size(), Vn::NONE);
                if src == dst {
                    continue;
                }
                if !src.is_none() {
                    op = LOp::new(Opc::Copy, dst, src, Vn::NONE, 0);
                }
            }
            st.set(key(dst), v);
            if let Val::S(s) = v {
                let h = lv.holders.entry(s).or_default();
                if !h.contains(&dst) {
                    h.push(dst);
                }
            }
        }
        out.push(op);
        if op.is_term() {
            break;
        }
    }
    blk.ops = out;
}

/// Combine `R = R + c` adds of a register that nothing reads in between (adds of other
/// values commute past them).
pub(super) fn combine_adds(f: &mut Function) {
    for blk in &mut f.blocks {
        let mut last: FxHashMap<u32, usize> = FxHashMap::default();
        let mut drop: Vec<usize> = Vec::new();
        for i in 0..blk.ops.len() {
            let op = blk.ops[i];
            let r = op.out;
            let selfadd = matches!(op.opc, Opc::IntAdd | Opc::IntSub)
                && r.space() == Space::Reg
                && op.ins[0] == r
                && op.ins[1] != r;
            if selfadd && op.ins[1].space() == Space::Const {
                let c = op.ins[1].off();
                let c = if op.opc == Opc::IntSub {
                    c.wrapping_neg()
                } else {
                    c
                } & mask(r.size());
                let sum = last.get(&key(r)).map(|&j| {
                    let p = &blk.ops[j];
                    let pc = if p.opc == Opc::IntSub {
                        p.ins[1].off().wrapping_neg()
                    } else {
                        p.ins[1].off()
                    };
                    (j, pc.wrapping_add(c) & mask(r.size()))
                });
                if let Some((j, v)) = sum.filter(|&(_, v)| v <= 0xffff) {
                    blk.ops[j] = LOp::new(Opc::IntAdd, r, r, k(v, r.size() as u8), 0);
                    drop.push(i);
                } else {
                    last.insert(key(r), i);
                }
                continue;
            }
            if matches!(op.opc, Opc::Call | Opc::Return | Opc::CBranch) || op.is_deopt() {
                last.clear();
                continue;
            }
            if op.volatile() {
                last.remove(&key(crate::ir::cy()));
            }
            for v in op.inputs() {
                if !(selfadd && *v == r) {
                    last.remove(&key(*v));
                }
            }
            if !selfadd && !r.is_none() {
                last.remove(&key(r));
            }
        }
        for i in drop.into_iter().rev() {
            blk.ops.remove(i);
        }
        blk.ops.retain(|op| {
            !(op.opc == Opc::IntAdd
                && op.ins[0] == op.out
                && op.ins[1].space() == Space::Const
                && op.ins[1].off() == 0)
        });
    }
}
