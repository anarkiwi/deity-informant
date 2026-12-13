//! Bit rules against concrete execution: an input bit flipped changes an output bit only
//! where a rule lets that source bit reach it.

use std::collections::HashMap;

use di_pcode::{reg, Cpu, Op, Opc, Operands, Template};
use di_sem::{bus_only, BitRule, Sem, Value, LOAD0, NO_GATE, O1, O2, PC_OUT, STORE0};

struct Mem {
    seed: u64,
    over: HashMap<u16, u8>,
    reads: Vec<u16>,
    writes: Vec<(u16, u8)>,
}

fn mix(mut x: u64) -> u64 {
    x ^= x >> 33;
    x = x.wrapping_mul(0xff51_afd7_ed55_8ccd);
    x ^= x >> 33;
    x
}

impl di_pcode::Bus for Mem {
    fn read(&mut self, addr: u16) -> u8 {
        self.reads.push(addr);
        self.over
            .get(&addr)
            .copied()
            .unwrap_or(mix(self.seed ^ addr as u64) as u8)
    }

    fn write(&mut self, addr: u16, val: u8) {
        self.writes.push((addr, val));
        self.over.insert(addr, val);
    }
}

/// One run's data-load addresses and values, and every output's byte by output.
#[derive(Debug, PartialEq)]
struct Run {
    loads: Vec<(u16, u8)>,
    stores: Vec<u16>,
    outs: HashMap<u8, u8>,
}

fn run(op: u8, regs: [u8; 16], b: [u8; 2], seed: u64, over: &HashMap<u16, u8>) -> Run {
    let t = Template::of(op);
    let ops: &[Op] = t.ops();
    let dummy = bus_only(ops);
    let mut cpu = Cpu::new();
    cpu.set_reg(regs);
    let mut mem = Mem {
        seed,
        over: over.clone(),
        reads: vec![],
        writes: vec![],
    };
    let o = Operands::new(b[0], b[1]);
    let (mut loads, mut stores, mut outs) = (vec![], vec![], HashMap::new());
    for (i, p) in ops.iter().enumerate() {
        let (r0, w0) = (mem.reads.len(), mem.writes.len());
        cpu.exec_ops(&mut mem, std::slice::from_ref(p), &o);
        if dummy[i] {
            continue;
        }
        if p.opc == Opc::Load {
            for &a in &mem.reads[r0..] {
                loads.push((
                    a,
                    mem.over
                        .get(&a)
                        .copied()
                        .unwrap_or(mix(seed ^ a as u64) as u8),
                ));
            }
        }
        if p.opc == Opc::Store {
            for &(a, v) in &mem.writes[w0..] {
                outs.insert(STORE0 + stores.len() as u8, v);
                stores.push(a);
            }
        }
        if p.out.space() == di_pcode::Space::Reg {
            outs.insert(p.out.off() as u8, cpu.r(p.out.off() as usize));
        }
    }
    if let di_pcode::CtrlKind::Br { flag, .. } = t.ctrl {
        outs.insert(PC_OUT, cpu.r(flag as usize));
    }
    Run {
        loads,
        stores,
        outs,
    }
}

fn value(sym: u8, regs: &[u8; 16], b: [u8; 2], r: &Run) -> u8 {
    match sym {
        s if s < O1 => regs[s as usize],
        O1 => b[0],
        O2 => b[1],
        l => r.loads[(l - LOAD0) as usize].1,
    }
}

/// Whether some rule of `rules` lets bit `j` of `src` reach bit `i` of `dst`, gates read off
/// the base run.
fn allowed(
    rules: &[BitRule],
    dst: u8,
    i: usize,
    src: u8,
    j: usize,
    gate: impl Fn(u8) -> u8,
) -> bool {
    rules.iter().any(|r| {
        let rows = if r.gate == NO_GATE {
            r.rows
        } else {
            r.gated(gate(r.gate & 0x3F))
        };
        r.dst == dst && r.src == src && rows >> (8 * i + j) & 1 != 0
    })
}

const FLAGS: [usize; 7] = [reg::C, reg::Z, reg::I, reg::D, reg::B, reg::V, reg::N];

#[test]
fn flipped_inputs_reach_outputs_only_by_rules() {
    let mut rng = 0x9E37_79B9_7F4A_7C15u64;
    let mut next = || {
        rng = mix(rng.wrapping_add(0x9E37_79B9_7F4A_7C15));
        rng
    };
    let mut checked = 0usize;
    for op in 0..=255u8 {
        let sem = Sem::of(op);
        for _ in 0..64 {
            let mut regs = [0u8; 16];
            for (k, r) in regs.iter_mut().enumerate() {
                *r = if FLAGS.contains(&k) {
                    (next() & 1) as u8
                } else {
                    next() as u8
                };
            }
            let b = [next() as u8, next() as u8];
            let seed = next();
            let base = run(op, regs, b, seed, &HashMap::new());
            let gate = |g: u8| value(g, &regs, b, &base);
            let mut syms: Vec<u8> = (0..16).collect();
            syms.extend([O1, O2]);
            syms.extend((0..base.loads.len() as u8).map(|k| LOAD0 + k));
            for &s in &syms {
                for j in 0..8 {
                    if s < O1 && FLAGS.contains(&(s as usize)) && j > 0 {
                        continue;
                    }
                    let (mut r2, mut b2, mut over) = (regs, b, HashMap::new());
                    match s {
                        r if r < O1 => r2[r as usize] ^= 1 << j,
                        O1 => b2[0] ^= 1 << j,
                        O2 => b2[1] ^= 1 << j,
                        l => {
                            let (a, v) = base.loads[(l - LOAD0) as usize];
                            over.insert(a, v ^ 1 << j);
                        }
                    }
                    let got = run(op, r2, b2, seed, &over);
                    let addrs = |r: &Run| r.loads.iter().map(|l| l.0).collect::<Vec<_>>();
                    if addrs(&got) != addrs(&base) || got.stores != base.stores {
                        continue;
                    }
                    for (&dst, &v) in &base.outs {
                        let diff = v ^ got.outs[&dst];
                        for i in (0..8).filter(|i| diff >> i & 1 != 0) {
                            assert!(
                                allowed(&sem.bits, dst, i, s, j, gate),
                                "{op:02X}: output {dst} bit {i} changed with symbol {s} bit {j}"
                            );
                            checked += 1;
                        }
                    }
                }
            }
        }
    }
    assert!(checked > 100_000, "{checked}");
}

/// The rows a rule set gives `dst` from `src`, ungated and gated apart.
fn rows(op: u8, dst: u8, src: u8) -> (u64, u64) {
    let mut out = (0, 0);
    for r in Sem::of(op)
        .bits
        .iter()
        .filter(|r| r.dst == dst && r.src == src)
    {
        if r.gate == NO_GATE {
            out.0 |= r.rows;
        } else {
            out.1 |= r.rows;
        }
    }
    out
}

/// The rows where output bit `i` depends on source bits `0..=i`.
fn upward() -> u64 {
    (0..8).fold(0, |m, i| m | ((1u64 << (i + 1)) - 1) << (8 * i))
}

#[test]
fn increments_carry_only_upward() {
    let inc = 0xE6; // INC zp
    assert_eq!(rows(inc, STORE0, LOAD0), (upward(), 0));
    let dex = 0xCA; // DEX
    assert_eq!(rows(dex, reg::X as u8, reg::X as u8), (upward(), 0));
}

#[test]
fn an_and_keeps_the_bits_its_operand_keeps() {
    let and = 0x29; // AND #imm
    let diagonal = (0..8).fold(0u64, |m, i| m | 1 << (9 * i));
    assert_eq!(rows(and, reg::A as u8, reg::A as u8), (0, diagonal));
    let rule = (Sem::of(and).bits.iter())
        .find(|r| r.dst == reg::A as u8 && r.src == reg::A as u8)
        .unwrap();
    assert_eq!(rule.gate, O1);
    assert_eq!(rule.gated(0x07), 0x04_02_01);
    let z = (Sem::of(and).bits.iter())
        .find(|r| r.dst == reg::Z as u8 && r.src == reg::A as u8)
        .unwrap();
    assert_eq!(z.gated(0x07), 0x07);
    let ora = Sem::of(0x09)
        .bits
        .iter()
        .find(|r| r.dst == 0 && r.src == 0)
        .unwrap();
    assert_eq!(ora.gated(0xF0), 0x08_04_02_01);
}

#[test]
fn shifts_and_rotates_move_bits() {
    let lsr = 0x4A; // LSR A
    let down = (0..7).fold(0u64, |m, i| m | 1 << (8 * i + i + 1));
    assert_eq!(rows(lsr, 0, 0), (down, 0));
    assert_eq!(rows(lsr, reg::C as u8, 0), (1, 0));
    let rol = 0x2A; // ROL A
    let up = (1..8).fold(0u64, |m, i| m | 1 << (8 * i + i - 1));
    assert_eq!(rows(rol, 0, 0), (up, 0));
    assert_eq!(rows(rol, 0, reg::C as u8), (1, 0));
}

#[test]
fn roles_name_value_classes() {
    assert_eq!(Sem::of(0x29).role.value, Value::Logic(di_sem::Bitwise::And));
    assert_eq!(Sem::of(0xE6).role.mstep, 1);
    assert_eq!(Sem::of(0x48).role.stack, Some(di_sem::Stack::Push));
}
