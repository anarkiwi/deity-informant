//! Lifting what the run facts show ran (`Opts::ran`): an instruction that never ran is none of
//! the lift, a path to it a deopt naming the instruction it leaves, as is a branch arm the
//! facts record no transfer along.

#[allow(dead_code)]
mod common;
use common::{entries, image};
use di_lift::why::{Kind, Why};
use di_lift::{lift_with, Facts, Opts, Program};

/// `LDA $C000; BEQ skip; STA $2000; skip: STA $C001; RTS` at `$1000`.
const CODE: [u8; 11] = [
    0xad, 0x00, 0xc0, 0xf0, 0x03, 0x8d, 0x00, 0x20, 0x8d, 0x01, 0xc0,
];

/// The instructions that ran and the transfers between them.
type Ran<'a> = (&'a [u16], &'a [(u16, u16)]);

/// The lift of [`CODE`] (with its `RTS`) given what ran, if anything.
fn lift(ran: Option<Ran>) -> Program {
    lift_opts(ran, &[])
}

/// [`lift`], the branch arms `unreachable` ruled out by the code ([`Opts::unreachable`]).
fn lift_opts(ran: Option<Ran>, unreachable: &[(u16, u16)]) -> Program {
    let mut code = CODE.to_vec();
    code.push(0x60);
    let img = image(&[(0x1000, &code)]);
    let opts = Opts {
        ran: ran.map(|r| r.0.to_vec()),
        ran_edges: ran.map_or(Vec::new(), |r| r.1.to_vec()),
        unreachable: unreachable.to_vec(),
        ..Opts::default()
    };
    lift_with(
        &img,
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    )
}

/// Every deopt reason of kind `unrun` the lift's functions hold.
fn unrun(p: &Program) -> Vec<Why> {
    (p.functions.iter())
        .flat_map(|f| f.whys.iter())
        .filter(|w| w.kind == Kind::Unrun)
        .cloned()
        .collect()
}

/// Whether the lift holds a store at `pc`.
fn stores_at(p: &Program, pc: u16) -> bool {
    p.stores.iter().any(|s| s.0 == pc)
}

#[test]
fn without_facts_every_reached_instruction_is_lifted() {
    let p = lift(None);
    assert!(stores_at(&p, 0x1005) && unrun(&p).is_empty());
}

#[test]
fn an_instruction_that_never_ran_is_a_deopt_naming_its_edge() {
    let p = lift(Some((
        &[0x1000, 0x1003, 0x1008, 0x100b],
        &[(0x1000, 0x1003), (0x1003, 0x1008), (0x1008, 0x100b)],
    )));
    let w = unrun(&p);
    assert!(!stores_at(&p, 0x1005) && stores_at(&p, 0x1008));
    assert_eq!(
        w.iter().map(|w| (w.at, w.from)).collect::<Vec<_>>(),
        [(0x1005, Some(0x1003))]
    );
}

#[test]
fn a_branch_arm_no_transfer_takes_is_a_deopt() {
    // Every instruction ran, but the branch only ever fell through.
    let all = [0x1000, 0x1003, 0x1005, 0x1008, 0x100b];
    let p = lift(Some((
        &all,
        &[
            (0x1000, 0x1003),
            (0x1003, 0x1005),
            (0x1005, 0x1008),
            (0x1008, 0x100b),
        ],
    )));
    assert!(stores_at(&p, 0x1005));
    assert_eq!(
        unrun(&p).iter().map(|w| (w.at, w.from)).collect::<Vec<_>>(),
        [(0x1008, Some(0x1003))]
    );
}

#[test]
fn an_unreachable_arm_is_no_deopt() {
    // The branch was always taken, and its fall-through is unreachable.
    let ran: Ran = (
        &[0x1000, 0x1003, 0x1008, 0x100b],
        &[(0x1000, 0x1003), (0x1003, 0x1008), (0x1008, 0x100b)],
    );
    let p = lift_opts(Some(ran), &[(0x1003, 0x1005)]);
    assert!(unrun(&p).is_empty() && !stores_at(&p, 0x1005) && stores_at(&p, 0x1008));
    // An arm the runs took is not dropped for being named: only an untaken one is.
    let p = lift_opts(Some(ran), &[(0x1003, 0x1008)]);
    assert!(stores_at(&p, 0x1008));
    assert_eq!(
        unrun(&p).iter().map(|w| (w.at, w.from)).collect::<Vec<_>>(),
        [(0x1005, Some(0x1003))]
    );
}

#[test]
fn a_self_modified_operand_reads_the_addresses_the_runs_give_it() {
    // `LDA $C000; STA $100E; LDA $C001; STA $100D; LDA $2000; STA $C002; RTS`: the load at
    // `$100C` reads through operand bytes the code writes from I/O.
    let code = [
        0xad, 0x00, 0xc0, 0x8d, 0x0e, 0x10, 0xad, 0x01, 0xc0, 0x8d, 0x0d, 0x10, 0xad, 0x00, 0x20,
        0x8d, 0x02, 0xc0, 0x60,
    ];
    let img = image(&[(0x1000, &code)]);
    let pcs = [0x1000, 0x1003, 0x1006, 0x1009, 0x100c, 0x100f, 0x1012];
    let opts = Opts {
        ran: Some(pcs.to_vec()),
        ran_edges: pcs.windows(2).map(|w| (w[0], w[1])).collect(),
        ran_accesses: vec![(0x100c, false, vec![0x3000, 0x3005])],
        ..Opts::default()
    };
    let p = lift_with(
        &img,
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    );
    let set = p.addr_sets.iter().find(|s| s.0 == 0x100c && !s.1);
    assert_eq!(
        set.map(|s| s.2.clone()),
        Some(vec![(0x3000, 0x3001), (0x3005, 0x3006)])
    );
}

#[test]
fn copies_fold_over_the_sides_they_never_take() {
    // Three unrolled copies: `LDA #imm; BEQ +3; INC $2010+k; LDA $2000+k; STA $C000+7k`, then
    // `JMP` to the next copy (the last `RTS`). The immediate fixes each copy's branch: the
    // first two always fall through, the last always skips its `INC`.
    let copy = |k: u8, imm: u8, tail: &[u8]| {
        let mut c = vec![
            0xa9,
            imm,
            0xf0,
            0x03,
            0xee,
            0x10 + k,
            0x20,
            0xad,
            k,
            0x20,
            0x8d,
            7 * k,
            0xc0,
        ];
        c.extend_from_slice(tail);
        c
    };
    let (c0, c1, c2) = (
        copy(0, 1, &[0x4c, 0x20, 0x10]),
        copy(1, 1, &[0x4c, 0x30, 0x10]),
        copy(2, 0, &[0x60]),
    );
    let img = image(&[(0x1010, &c0), (0x1020, &c1), (0x1030, &c2)]);
    let mut ran = Vec::new();
    let mut edges = Vec::new();
    for (base, skips) in [(0x1010u16, false), (0x1020, false), (0x1030, true)] {
        let path: &[u16] = if skips {
            &[0, 2, 7, 10, 13]
        } else {
            &[0, 2, 4, 7, 10, 13]
        };
        ran.extend(path.iter().map(|o| base + o));
        edges.extend(path.windows(2).map(|w| (base + w[0], base + w[1])));
        if base != 0x1030 {
            edges.push((base + 13, base + 0x10));
        }
    }
    let unreachable = vec![(0x1012, 0x1017), (0x1022, 0x1027), (0x1032, 0x1034)];
    let opts = Opts {
        fold: true,
        ran: Some(ran),
        ran_edges: edges,
        unreachable,
        ..Opts::default()
    };
    let p = lift_with(
        &img,
        &entries(&[0x1010]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    );
    let inst = p.functions.iter().find(|f| f.copies.len() == 3);
    assert_eq!(
        inst.map(|f| f.copies.clone()),
        Some(vec![0x1010, 0x1020, 0x1030])
    );
    // The last copy's `INC` is the class's, though that copy never runs it.
    let incs = inst.and_then(|f| f.copy_pcs.iter().find(|r| r[0] == 0x1014));
    assert_eq!(incs, Some(&vec![0x1014, 0x1024, 0x1034]));
    assert!(unrun(&p).is_empty());
}

#[test]
fn patched_opcodes_must_match_the_recorded_transfers() {
    let img = image(&[
        (0x0ffd, &[0x8d, 1, 0x10, 0xea, 0xea, 0x60, 0x60]),
        (0x2000, &[0x40]),
        (0xfffe, &[0, 0x20]),
    ]);
    let variants = |targets: &[u16]| {
        let mut edges = vec![(0x0ffd, 0x1000), (0x1000, 0x1001)];
        edges.extend(targets.iter().map(|&t| (0x1001, t)));
        let opts = Opts {
            free: vec![(0x1000, vec![0xea, 0x18]), (0x1001, vec![0xea, 0])],
            ran: Some(vec![0x0ffd, 0x1000, 0x1001, 0x1002, 0x1003, 0x2000]),
            ran_edges: edges,
            ran_accesses: vec![(0x0ffd, true, vec![0x1001])],
            ran_fetches: vec![(0x1001, vec![0, 0xea])],
            ..Opts::default()
        };
        lift_with(&img, &entries(&[0x0ffd]), &[], &Facts::default(), opts)
            .opcodes
            .into_iter()
            .find(|e| e.0 == 0x1001)
            .unwrap()
            .1
    };
    assert_eq!(variants(&[0x1002]), [0xea]);
    assert_eq!(variants(&[0x1002, 0x2000]), [0, 0xea]);
    assert_eq!(variants(&[0x2000]), [0]);
}
