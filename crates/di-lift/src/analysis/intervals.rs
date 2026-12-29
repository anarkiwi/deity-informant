//! Interval evaluation of P-Code and memory accesses.

use crate::ir::mask;
use di_pcode::{Op, Opc, Slot, Space, Vn};

/// An unsigned interval of a value.
#[derive(Clone, Copy, PartialEq, Eq, Debug, Hash)]
pub struct Iv {
    pub lo: u32,
    pub hi: u32,
}

impl Iv {
    pub const fn exact(v: u32) -> Self {
        Iv { lo: v, hi: v }
    }
    pub const fn full(size: u32) -> Self {
        Iv {
            lo: 0,
            hi: mask(size),
        }
    }
    pub fn value(self) -> Option<u32> {
        (self.lo == self.hi).then_some(self.lo)
    }
    pub fn meets(self, lo: u32, hi: u32) -> bool {
        self.lo < hi && lo <= self.hi
    }
    /// Whether the interval meets page 1 ([`PAGE1`]).
    pub fn page1(self) -> bool {
        self.meets(PAGE1.0, PAGE1.1)
    }
}

/// The least all-ones value at or above `x`: an or or exclusive or of values at most `x`
/// stays below it.
pub(super) fn ones(x: u32) -> u32 {
    u32::MAX.checked_shr(x.leading_zeros()).unwrap_or(0)
}

/// Interval of `opc(a, b)` with an `out`-sized result and `a` of `size0` bytes.
pub fn iv_op(opc: Opc, a: Iv, b: Iv, out: u32, size0: u32) -> Iv {
    let m = mask(out);
    // A copy to fewer bytes truncates.
    if opc == Opc::Copy {
        return match a.value() {
            Some(x) => Iv::exact(x & m),
            None if a.hi <= m => a,
            None => Iv::full(out),
        };
    }
    if let (Some(x), Some(y)) = (a.value(), b.value()) {
        return Iv::exact(di_pcode::binop(opc, x, y, mask(size0)) & m);
    }
    let full = Iv::full(out);
    let r = match opc {
        Opc::IntAdd if a.hi as u64 + b.hi as u64 <= m as u64 => Iv {
            lo: a.lo + b.lo,
            hi: a.hi + b.hi,
        },
        Opc::IntSub if a.lo >= b.hi => Iv {
            lo: a.lo - b.hi,
            hi: a.hi - b.lo,
        },
        // A mask of low bits keeps the values it covers, or of an interval inside one block
        // of its size their low bits.
        Opc::IntAnd => match (a.value(), b.value()) {
            (_, Some(m)) if m & m.wrapping_add(1) == 0 && a.hi <= m => a,
            (Some(m), _) if m & m.wrapping_add(1) == 0 && b.hi <= m => b,
            (_, Some(m)) | (Some(m), _)
                if m & m.wrapping_add(1) == 0 && {
                    let x = if a.value() == Some(m) { b } else { a };
                    x.lo & !m == x.hi & !m
                } =>
            {
                let x = if a.value() == Some(m) { b } else { a };
                Iv {
                    lo: x.lo & m,
                    hi: x.hi & m,
                }
            }
            _ => Iv {
                lo: 0,
                hi: a.hi.min(b.hi),
            },
        },
        Opc::IntOr => match (a.value(), b.value()) {
            (Some(0), _) => b,
            (_, Some(0)) => a,
            (Some(c), None) | (None, Some(c))
                if {
                    let x = if a.value().is_some() { b } else { a };
                    c != 0 && x.hi < c.isolate_lowest_one()
                } =>
            {
                let x = if a.value().is_some() { b } else { a };
                Iv {
                    lo: x.lo | c,
                    hi: x.hi | c,
                }
            }
            _ => Iv {
                lo: a.lo.max(b.lo),
                hi: m.min(ones(a.hi | b.hi)),
            },
        },
        Opc::IntXor => match (a.value(), b.value()) {
            (Some(0), _) => b,
            (_, Some(0)) => a,
            _ => Iv {
                lo: 0,
                hi: m.min(ones(a.hi | b.hi)),
            },
        },
        Opc::IntLeft => match b.value() {
            Some(s) if s < 32 && (a.hi as u64) << s <= m as u64 => Iv {
                lo: a.lo << s,
                hi: a.hi << s,
            },
            _ => full,
        },
        Opc::IntRight => match b.value() {
            Some(s) if s < 32 => Iv {
                lo: a.lo >> s,
                hi: a.hi >> s,
            },
            _ => full,
        },
        Opc::IntEqual | Opc::IntNotEqual | Opc::IntLess | Opc::IntLessEqual | Opc::IntCarry => {
            Iv { lo: 0, hi: 1 }
        }
        _ => full,
    };
    if r.hi > m {
        full
    } else {
        r
    }
}

/// Interval of operand slot `slot` whose operand bytes lie in `bi` (a cell's values).
pub fn slot_range(slot: Slot, bi: [Iv; 2], size: u32) -> Iv {
    let inc = |x: Iv| match (x.hi < 0xff, x.value()) {
        (true, _) => Iv {
            lo: x.lo + 1,
            hi: x.hi + 1,
        },
        (false, Some(_)) => Iv::exact(0),
        (false, None) => Iv::full(1),
    };
    let iv = match slot {
        Slot::Fixed => unreachable!(),
        Slot::B1 => bi[0],
        Slot::Word => Iv {
            lo: bi[1].lo << 8 | bi[0].lo,
            hi: bi[1].hi << 8 | bi[0].hi,
        },
        Slot::B1Inc => inc(bi[0]),
        Slot::B2Inc => inc(bi[1]),
    };
    if iv.hi > mask(size) {
        Iv::full(size)
    } else {
        iv
    }
}

/// The interval of each operand byte of `b`: any byte where it is not known (a cell).
pub fn byte_ivs(b: [Option<u8>; 2]) -> [Iv; 2] {
    b.map(|x| x.map_or(Iv::full(1), |v| Iv::exact(v as u32)))
}

/// [`slot_range`] of an instruction whose operand bytes are `b` (`None` for a cell).
pub fn slot_iv(slot: Slot, b: [Option<u8>; 2], size: u32) -> Iv {
    slot_range(slot, byte_ivs(b), size)
}

/// Register intervals (the `lift()` file).
pub type Env = [Iv; 16];

pub const TOP_ENV: Env = {
    let mut e = [Iv { lo: 0, hi: 0xff }; 16];
    let mut i = 8;
    while i < 15 {
        e[i] = Iv { lo: 0, hi: 1 };
        i += 1;
    }
    e
};

/// A zero-page pointer an address is built from: the address of its low byte (when the
/// address uses it), of its high byte, and the largest byte added to it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ptr {
    pub lo: Option<Iv>,
    pub hi: Iv,
    pub idx: u32,
}

/// Page 1.
pub const PAGE1: (u32, u32) = (0x100, 0x200);
/// [`PAGE1`] as an interval.
pub const PAGE1_IV: Iv = Iv {
    lo: PAGE1.0,
    hi: PAGE1.1 - 1,
};

/// Page 1 and the pages of the volatile ranges.
pub fn zones(volatile: &[(u32, u32)]) -> Vec<(u32, u32)> {
    let mut z = vec![PAGE1];
    z.extend(
        volatile
            .iter()
            .map(|&(lo, hi)| (lo & 0xff00, ((hi + 0xff) & !0xff).min(0x10000)))
            .filter(|&(lo, hi)| lo < hi),
    );
    z
}

/// Whether opcode `op`'s template reads an index register.
pub(crate) fn indexed(op: u8) -> bool {
    use di_pcode::reg::{X, Y};
    let ops = di_pcode::Template::of(op).ops();
    (ops.iter().flat_map(|o| o.ins))
        .any(|v| v.space() == Space::Reg && matches!(v.off() as usize, X | Y))
}

/// A memory access of an instruction's template: address interval and value interval
/// (stores); `dummy` for a throw-away read, which has no effect on memory.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Access {
    pub store: bool,
    pub addr: Iv,
    pub val: Iv,
    pub dummy: bool,
    /// A store of the value just loaded from the same address.
    pub back: bool,
    /// Every high byte of `ptr` was stored on every path to the access.
    pub defd: bool,
    /// A store to a zero-page address whose next byte was stored on every path to it.
    pub above: bool,
    /// The zero-page pointer the address is, or is plus a byte.
    pub ptr: Option<Ptr>,
    /// A check before the instruction keeps the address out of every zone (page 1 and the
    /// volatile pages): a static lift's pointer access.
    pub zone: bool,
    /// The zone check is proved: every page the address may name is outside the zones.
    pub zfree: bool,
}

impl Access {
    /// Whether the access may reach page 1 unchecked.
    pub fn page1(&self) -> bool {
        self.addr.page1() && !self.zone
    }
}

/// What an address temporary was built from.
#[derive(Clone, Copy, Default)]
enum Tag {
    #[default]
    No,
    /// A byte loaded from the zero-page addresses.
    Byte(Iv),
    /// That byte as a word.
    Word(Iv),
    /// That byte shifted to the high half of a word.
    High(Iv),
    /// The high half with a byte below it (loaded from the given addresses, when known):
    /// the page is the high byte.
    Page(Ptr),
    /// A `Page` plus a byte: the page is the byte or the next.
    Near(Ptr),
}

/// Abstractly execute `ops` from `env` with operand bytes `b` (`None` for cells); the
/// memory accesses in op order.
pub fn absint(ops: &[Op], b: [Option<u8>; 2], env: &mut Env, acc: &mut Vec<Access>) {
    absint_known(ops, b, env, acc, &|_| None)
}

/// [`absint`] with the bytes `known` gives (by address) known.
pub fn absint_known(
    ops: &[Op],
    b: [Option<u8>; 2],
    env: &mut Env,
    acc: &mut Vec<Access>,
    known: &dyn Fn(u32) -> Option<u8>,
) {
    let load = |a: Iv| a.value().and_then(known).map(|x| Iv::exact(x as u32));
    absint_ranges(ops, byte_ivs(b), env, acc, &load)
}

/// [`absint`] with operand bytes in the intervals `bi` and byte loads from an address
/// interval in the values `load` gives.
pub fn absint_ranges(
    ops: &[Op],
    bi: [Iv; 2],
    env: &mut Env,
    acc: &mut Vec<Access>,
    load: &dyn Fn(Iv) -> Option<Iv>,
) {
    let mut uniq = [Iv::full(4); di_pcode::UNIQUE_SIZE];
    let mut tag = [Tag::No; di_pcode::UNIQUE_SIZE];
    let mut loaded: Vec<(Vn, Vn)> = Vec::new();
    for op in ops {
        let tg = |v: Vn| match v.space() {
            Space::Unique => tag[v.off() as usize],
            _ => Tag::No,
        };
        let get = |v: Vn, u: &[Iv], env: &Env| -> Iv {
            match v.space() {
                Space::Const if v.slot() == Slot::Fixed => Iv::exact(v.off()),
                Space::Const => slot_range(v.slot(), bi, v.size()),
                Space::Reg => env[v.off() as usize],
                Space::Unique => u[v.off() as usize],
                Space::Ram => Iv::full(v.size()),
            }
        };
        let a = get(op.ins[0], &uniq, env);
        let y = if op.ins[1].is_none() {
            Iv::full(1)
        } else {
            get(op.ins[1], &uniq, env)
        };
        let ptr = match tg(op.ins[0]) {
            Tag::Page(p) | Tag::Near(p) => Some(p),
            _ => None,
        };
        let word = op.out.size() == 2;
        let low = |t: Tag| match t {
            Tag::Word(r) => Some(r),
            _ => None,
        };
        let page = |hi, t| Ptr {
            lo: low(t),
            hi,
            idx: 0,
        };
        let t = match (op.opc, tg(op.ins[0]), tg(op.ins[1])) {
            (Opc::Load, _, _) if a.hi < 0x100 && op.out.size() == 1 => Tag::Byte(a),
            (Opc::IntZext, Tag::Byte(r), _) if word => Tag::Word(r),
            (Opc::IntLeft, Tag::Word(r), _) if word && y.value() == Some(8) => Tag::High(r),
            (Opc::IntOr, Tag::High(r), t) if word && y.hi < 0x100 => Tag::Page(page(r, t)),
            (Opc::IntOr, t, Tag::High(r)) if word && a.hi < 0x100 => Tag::Page(page(r, t)),
            (Opc::IntAdd, Tag::Page(p), _) if word && y.hi < 0x100 => {
                Tag::Near(Ptr { idx: y.hi, ..p })
            }
            _ => Tag::No,
        };
        let r = match op.opc {
            Opc::Store => {
                acc.push(Access {
                    store: true,
                    addr: a,
                    val: y,
                    dummy: false,
                    back: loaded.contains(&(op.ins[0], op.ins[1])),
                    defd: false,
                    above: false,
                    ptr,
                    zone: false,
                    zfree: false,
                });
                continue;
            }
            Opc::Load => {
                loaded.push((op.ins[0], op.out));
                acc.push(Access {
                    store: false,
                    addr: a,
                    val: Iv::full(1),
                    dummy: op.out.is_none(),
                    back: false,
                    defd: false,
                    above: false,
                    ptr,
                    zone: false,
                    zfree: false,
                });
                match (op.out.size() == 1).then(|| load(a)).flatten() {
                    Some(x) => x,
                    None => Iv::full(op.out.size()),
                }
            }
            Opc::Copy | Opc::IntZext => a,
            o => iv_op(
                o,
                a,
                get(op.ins[1], &uniq, env),
                op.out.size(),
                op.ins[0].size(),
            ),
        };
        match op.out.space() {
            Space::Reg => env[op.out.off() as usize] = r,
            Space::Unique => {
                uniq[op.out.off() as usize] = r;
                tag[op.out.off() as usize] = t;
            }
            _ => {}
        }
    }
}
