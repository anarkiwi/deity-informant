//! Encodings used by native stack and control-flow specializations.

use deity_informant_ir::{Address, Instruction, InstructionEffects, Opcode, Site};
use di_pcode::{sem::OPCODES, Nmos, Template};
use std::sync::LazyLock;

fn code(mnemonic: &str, mode: &str) -> u8 {
    OPCODES
        .iter()
        .position(|&op| op == (mnemonic, mode))
        .expect("missing provider opcode") as u8
}

pub static LDX_ABS: LazyLock<u8> = LazyLock::new(|| code("LDX", "abs"));
pub static STX_ABS: LazyLock<u8> = LazyLock::new(|| code("STX", "abs"));
pub static TSX: LazyLock<u8> = LazyLock::new(|| code("TSX", "impl"));
pub static TXS: LazyLock<u8> = LazyLock::new(|| code("TXS", "impl"));
pub static PHP: LazyLock<u8> = LazyLock::new(|| code("PHP", "impl"));
pub static PLP: LazyLock<u8> = LazyLock::new(|| code("PLP", "impl"));
pub static RTS: LazyLock<u8> = LazyLock::new(|| code("RTS", "impl"));

/// Constant control data projected from a call at address zero.
pub struct Frame {
    pub bytes: u8,
    pub saved: u16,
    pub bias: u16,
}

fn frame(ins: &Instruction) -> Frame {
    let mut stack = ins.accesses.iter().filter(|a| a.role == "stack");
    let bytes = stack.clone().count() as u8;
    let saved = u16::from_be_bytes(std::array::from_fn(|_| {
        let store = &ins.operations[stack.next().unwrap().operation as usize];
        let byte = &store.inputs[1];
        assert_eq!(byte.space, "c");
        byte.offset as u8
    }));
    let transfer = ins.operations.last().unwrap();
    let bias = if transfer.opcode == Opcode::Call {
        (transfer.inputs[0].offset as u16).wrapping_sub(saved)
    } else {
        0
    };
    Frame { bytes, saved, bias }
}

fn effects(op: u8) -> Instruction {
    let site = Site {
        pc: Address {
            space: "m".into(),
            offset: 0,
        },
        mapping: "flat".into(),
        variant: 0,
    };
    let mut data = vec![0; Template::of(op).len.into()];
    data[0] = op;
    Nmos.effects(&site, &data).unwrap()
}

pub static CALL: LazyLock<Frame> = LazyLock::new(|| frame(&effects(code("JSR", "abs"))));
static BRK: LazyLock<Instruction> = LazyLock::new(|| effects(code("BRK", "impl")));
pub static INTERRUPT: LazyLock<Frame> = LazyLock::new(|| frame(&BRK));
pub static VECTOR: LazyLock<crate::analysis::Iv> = LazyLock::new(|| {
    let at = |role| {
        BRK.accesses
            .iter()
            .find(|a| a.role == role)
            .unwrap()
            .address
            .offset as u32
    };
    crate::analysis::Iv {
        lo: at("pointer-low"),
        hi: at("pointer-high"),
    }
});
