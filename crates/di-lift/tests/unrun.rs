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
    let mut code = CODE.to_vec();
    code.push(0x60);
    let img = image(&[(0x1000, &code)]);
    let opts = Opts {
        ran: ran.map(|r| r.0.to_vec()),
        ran_edges: ran.map_or(Vec::new(), |r| r.1.to_vec()),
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
fn the_code_past_an_instruction_that_never_ran_stays_code() {
    // Only the load and the branch ran: both stores and the RTS lie past the cut.
    let p = lift(Some((&[0x1000, 0x1003], &[(0x1000, 0x1003)])));
    let code: Vec<u16> = p.code.iter().map(|c| c.0).collect();
    assert!((0x1000..0x100c).all(|a| code.contains(&a)));
    assert!(p.unran.contains(&0x100b) && !p.unran.contains(&0x1003));
}
