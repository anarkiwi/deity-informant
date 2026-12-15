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
    lift_opts(ran, false, &[])
}

/// [`lift`], with `uncut` the discovery without the run facts too ([`Opts::uncut`]).
fn lift_uncut(ran: Option<Ran>, uncut: bool) -> Program {
    lift_opts(ran, uncut, &[])
}

/// [`lift_uncut`], the branch arms `infeasible` proven infeasible ([`Opts::infeasible`]).
fn lift_opts(ran: Option<Ran>, uncut: bool, infeasible: &[(u16, u16)]) -> Program {
    let mut code = CODE.to_vec();
    code.push(0x60);
    let img = image(&[(0x1000, &code)]);
    let opts = Opts {
        ran: ran.map(|r| r.0.to_vec()),
        ran_edges: ran.map_or(Vec::new(), |r| r.1.to_vec()),
        infeasible: infeasible.to_vec(),
        uncut,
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
fn an_infeasible_arm_is_no_deopt() {
    // The branch was always taken, and its fall-through is proven infeasible.
    let ran: Ran = (
        &[0x1000, 0x1003, 0x1008, 0x100b],
        &[(0x1000, 0x1003), (0x1003, 0x1008), (0x1008, 0x100b)],
    );
    let p = lift_opts(Some(ran), false, &[(0x1003, 0x1005)]);
    assert!(unrun(&p).is_empty() && !stores_at(&p, 0x1005) && stores_at(&p, 0x1008));
    // An arm the runs took is not dropped for being named: only an untaken one is.
    let p = lift_opts(Some(ran), false, &[(0x1003, 0x1008)]);
    assert!(stores_at(&p, 0x1008));
    assert_eq!(
        unrun(&p).iter().map(|w| (w.at, w.from)).collect::<Vec<_>>(),
        [(0x1005, Some(0x1003))]
    );
}

#[test]
fn the_code_past_an_instruction_that_never_ran_stays_code() {
    // Only the load and the branch ran: both stores and the RTS lie past the cut, code the
    // discovery without the run facts finds.
    let p = lift_uncut(Some((&[0x1000, 0x1003], &[(0x1000, 0x1003)])), true);
    let code: Vec<u16> = p.code.iter().map(|c| c.0).collect();
    assert!((0x1000..0x100c).all(|a| code.contains(&a)));
    assert!(p.unran.contains(&0x100b) && !p.unran.contains(&0x1003));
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
