//! What an opcode's roles ([`di_sem`]) say of its operand, index register, data accesses and
//! registers.

use di_pcode::reg;
use di_sem::{Role, Sem, Stack};

fn role(op: u8) -> &'static Role {
    &Sem::of(op).role
}

/// The addressing mode of opcode `op` where its operand and index register alone give the
/// address: none for a store whose address depends on the byte it stores.
fn mode(op: u8) -> Option<&'static str> {
    let r = role(op);
    (!r.wild).then_some(r.mode)
}

/// The index register the addressing mode of opcode `op` ([`mode`]) adds, if any: not one it
/// only stores.
pub(crate) fn index_reg(op: u8) -> Option<usize> {
    match mode(op)? {
        "zpx" | "absx" | "indx" => Some(reg::X),
        "zpy" | "absy" | "indy" => Some(reg::Y),
        _ => None,
    }
}

/// Whether opcode `op` accesses memory through a zero-page pointer.
pub(crate) fn through_pointer(op: u8) -> bool {
    matches!(role(op).mode, "indx" | "indy")
}

/// The zero-page address of the pointer the `(zp),Y` access of opcode `op` with operand bytes
/// `b` adds `Y` to ([`mode`]).
pub(crate) fn zpy(op: u8, b: [Option<u8>; 2]) -> Option<u8> {
    b[0].filter(|_| mode(op) == Some("indy"))
}

/// The address the operand bytes `b` of opcode `op` ([`mode`]) name, its index register
/// zero: none through a pointer or where one of them is not known.
pub(crate) fn address(op: u8, b: [Option<u8>; 2]) -> Option<u16> {
    match mode(op)? {
        "zp" | "zpx" | "zpy" => b[0].map(u16::from),
        "abs" | "absx" | "absy" => Some(u16::from_le_bytes([b[0]?, b[1]?])),
        _ => None,
    }
}

/// [`address`] where no index register moves it: the one address opcode `op` accesses.
pub(crate) fn fixed_address(op: u8, b: [Option<u8>; 2]) -> Option<u16> {
    address(op, b).filter(|_| index_reg(op).is_none())
}

/// [`address`] of a three-byte opcode `op` that makes one store and no load.
pub(crate) fn store_base(op: u8, b: [Option<u8>; 2]) -> Option<u16> {
    let r = role(op);
    (r.len == 3 && r.stores == 1 && !r.rmw).then(|| address(op, b))?
}

/// Whether opcode `op` reads register `r` as the instruction found it.
pub(crate) fn reads(op: u8, r: usize) -> bool {
    role(op).reads >> r & 1 == 1
}

/// Whether opcode `op` writes register `r`.
pub(crate) fn writes(op: u8, r: usize) -> bool {
    role(op).writes >> r & 1 == 1
}

/// The data register opcode `op` stores as the instruction found it.
pub(crate) fn stored_reg(op: u8) -> Option<usize> {
    role(op).stored.map(usize::from)
}

/// Whether the accesses of opcode `op` are pushes or pulls.
pub(crate) fn is_stack_op(op: u8) -> bool {
    role(op).stack.is_some()
}

/// Stack-pointer effect of a `Next` instruction: pushes and pulls by count, `None` for an
/// instruction that sets SP (TXS, TAS, LAS).
pub(crate) fn stack_delta(op: u8) -> Option<i32> {
    match role(op).stack {
        Some(Stack::Push) => Some(-1),
        Some(Stack::Pull) => Some(1),
        None => (!writes(op, reg::SP)).then_some(0),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::analysis::{absint, Access, Iv, TOP_ENV};
    use di_pcode::Template;

    /// The accesses the template of `op` makes with `Y` in `y` and `X` zero.
    fn accesses(op: u8, b: [Option<u8>; 2], y: Iv) -> Vec<Access> {
        let mut env = TOP_ENV;
        (env[reg::X], env[reg::Y]) = (Iv::exact(0), y);
        let mut acc = Vec::new();
        absint(Template::of(op).ops(), b, &mut env, &mut acc);
        acc.retain(|a| !a.dummy);
        acc
    }

    #[test]
    fn addresses_are_those_the_templates_access() {
        for op in 0..=255u8 {
            for b in [[Some(0xff), Some(0x12)], [None, Some(0x12)], [None; 2]] {
                let len = Template::of(op).len;
                let b = [b[0].filter(|_| len > 1), b[1].filter(|_| len > 2)];
                let acc = accesses(op, b, Iv::exact(0));
                let at = |a: &Access| a.addr.value().map(|x| x as u16);
                if acc.is_empty() || is_stack_op(op) {
                    continue;
                }
                if role(op).wild {
                    assert_eq!((index_reg(op), address(op, b)), (None, None), "{op:02x}");
                    continue;
                }
                if !matches!(role(op).mode, "indx" | "indy") {
                    assert!(acc.iter().all(|a| at(a) == address(op, b)), "{op:02x}");
                }
                let [a] = &acc[..] else {
                    assert_eq!(store_base(op, b), None, "{op:02x}");
                    continue;
                };
                let base = at(a).filter(|_| a.store && len == 3);
                assert_eq!(store_base(op, b), base, "{op:02x}");
            }
        }
    }

    #[test]
    fn a_zpy_pointer_is_the_one_the_template_adds_y_to() {
        for op in 0..=255u8 {
            let y = Iv { lo: 0, hi: 7 };
            let acc = accesses(op, [Some(0xff), None], y);
            let ptr = acc.iter().find_map(|a| a.ptr).filter(|p| p.idx == 7);
            let q = ptr.and_then(|p| p.lo?.value()).map(|q| q as u8);
            assert_eq!(zpy(op, [Some(0xff), None]), q, "{op:02x}");
        }
    }

    #[test]
    fn registers_and_stack() {
        let found = |f: &dyn Fn(u8) -> bool| (0..=255).filter(|&op| f(op)).collect::<Vec<u8>>();
        assert_eq!(found(&is_stack_op), [0x08, 0x28, 0x48, 0x68]);
        assert_eq!(found(&|op| stack_delta(op).is_none()), [0x9a, 0x9b, 0xbb]);
        assert_eq!((stack_delta(0x48), stack_delta(0x28)), (Some(-1), Some(1)));
        assert_eq!(stored_reg(0x96), Some(reg::X));
        assert_eq!((stored_reg(0x87), stored_reg(0xe6)), (None, None));
        assert!(reads(0x96, reg::X) && reads(0x96, reg::Y) && !reads(0xb6, reg::X));
        assert!(writes(0xb6, reg::X) && !writes(0x96, reg::X));
        assert_eq!((index_reg(0x96), index_reg(0x8e)), (Some(reg::Y), None));
    }
}
