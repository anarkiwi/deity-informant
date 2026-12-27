//! Bounds the run facts' accesses widen (`Opts::ran_accesses`): a table indexed past the
//! first address another object starts at, where the facts saw it read, extends over every
//! address they saw.

#[allow(dead_code)]
mod common;
use common::{entries, image};
use di_lift::why::{By, Kind, Why};
use di_lift::{lift_with, Facts, Opts, Program};

/// A jump through a word read from two tables at `$1100` and `$1110` by an index the device
/// at `$C000` gives; the loads of `$1102` and `$1112` start other objects inside them.
fn program() -> Box<[u8; 0x10000]> {
    let code: &[u8] = &[
        0xae, 0x00, 0xc0, // LDX $C000
        0xbd, 0x00, 0x11, // LDA $1100,X
        0x85, 0xfb, // STA $FB
        0xbd, 0x10, 0x11, // LDA $1110,X
        0x85, 0xfc, // STA $FC
        0xad, 0x02, 0x11, // LDA $1102
        0xad, 0x12, 0x11, // LDA $1112
        0x6c, 0xfb, 0x00, // JMP ($00FB)
    ];
    let rts = [0x60; 4];
    image(&[
        (0x1000, code),
        (0x1020, &rts),
        (0x1100, &[0x20, 0x21, 0x22, 0x23]),
        (0x1110, &[0x10, 0x10, 0x10, 0x10]),
    ])
}

/// The lift of [`program`] given the addresses each load was seen reading.
fn lift(ran_accesses: Vec<(u16, bool, Vec<u16>)>) -> Program {
    let opts = Opts {
        ran_accesses,
        ..Opts::default()
    };
    lift_with(
        &program(),
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    )
}

/// The index guards of the load at `pc`.
fn guards(p: &Program, pc: u16) -> Vec<Why> {
    (p.functions.iter())
        .flat_map(|f| f.whys.iter())
        .filter(|w| w.kind == Kind::Index && w.at == pc)
        .cloned()
        .collect()
}

#[test]
fn a_table_ends_at_the_next_object_without_facts() {
    let p = lift(Vec::new());
    let g = guards(&p, 0x1003);
    assert!(!g.is_empty());
    assert!(g.iter().all(|w| w.ok == [(0, 1)]));
    assert!(g.iter().flat_map(|w| &w.tables).any(|e| e.by == By::Object));
}

#[test]
fn a_table_extends_over_the_addresses_the_facts_saw_read() {
    let p = lift(vec![
        (0x1003, false, vec![0x1100, 0x1101, 0x1103]),
        (0x1008, false, vec![0x1110, 0x1111, 0x1113]),
    ]);
    let g = guards(&p, 0x1003);
    assert!(g
        .iter()
        .all(|w| w.ok.iter().any(|&(lo, hi)| lo <= 3 && 3 <= hi)));
    assert!(g
        .iter()
        .flat_map(|w| &w.tables)
        .all(|e| e.end > 0x1103 || e.base >= 0x1110));
}

/// A jump through a word read from two overlapping columns at `$1100` and `$1104` by one
/// index: the low column runs into the high one.
fn columns() -> Box<[u8; 0x10000]> {
    let code: &[u8] = &[
        0xae, 0x00, 0xc0, // LDX $C000
        0xbd, 0x00, 0x11, // LDA $1100,X
        0x85, 0xfb, // STA $FB
        0xbd, 0x04, 0x11, // LDA $1104,X
        0x85, 0xfc, // STA $FC
        0x6c, 0xfb, 0x00, // JMP ($00FB)
    ];
    let rts = [0x60; 0x20];
    image(&[
        (0x1000, code),
        (0x1020, &rts),
        (
            0x1100,
            &[
                0x20, 0x21, 0x22, 0x23, 0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x10,
            ],
        ),
    ])
}

fn lift_columns(ran_accesses: Vec<(u16, bool, Vec<u16>)>) -> Program {
    let opts = Opts {
        ran_accesses,
        ..Opts::default()
    };
    lift_with(
        &columns(),
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    )
}

#[test]
fn a_column_ends_where_another_starts_without_facts() {
    let p = lift_columns(Vec::new());
    let g = guards(&p, 0x1003);
    assert!(!g.is_empty() && g.iter().all(|w| w.ok == [(0, 3)]));
}

#[test]
fn a_column_the_facts_saw_read_past_another_is_read_alone() {
    let p = lift_columns(vec![
        (0x1003, false, vec![0x1100, 0x1104, 0x1106]),
        (0x1008, false, vec![0x1104, 0x1108, 0x110a]),
    ]);
    let g = guards(&p, 0x1003);
    assert!(g
        .iter()
        .all(|w| w.ok.iter().any(|&(lo, hi)| lo <= 6 && 6 <= hi)));
}

#[test]
fn a_column_the_facts_saw_read_past_its_partners_extent_is_read_alone() {
    let p = lift_columns(vec![
        (0x1003, false, vec![0x1100, 0x1103]),
        (0x1008, false, vec![0x1104, 0x1108, 0x110a]),
    ]);
    let g = guards(&p, 0x1008);
    assert!(g
        .iter()
        .all(|w| w.ok.iter().any(|&(lo, hi)| lo <= 6 && 6 <= hi)));
    let without = guards(&lift_columns(Vec::new()), 0x1008);
    assert!(!without.is_empty() && without.iter().all(|w| w.ok == [(0, 3)]));
}

/// A store to `$1100` by an index the device gives, in a program loaded up to `$1110` whose
/// table at `$1100` has a second column at `$1108`, read by another index.
#[test]
fn a_store_is_bounded_by_where_it_leaves_the_program_itself() {
    let code: &[u8] = &[
        0xae, 0x00, 0xc0, // LDX $C000
        0xbd, 0x00, 0x11, // LDA $1100,X
        0x5d, 0x08, 0x11, // EOR $1108,X
        0xac, 0x01, 0xc0, // LDY $C001
        0x99, 0x00, 0x11, // STA $1100,Y
        0x60, // RTS
    ];
    let opts = Opts {
        loaded: Some((0x1000, 0x1110)),
        ..Opts::default()
    };
    let p = lift_with(
        &image(&[(0x1000, code)]),
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    );
    let g = guards(&p, 0x100c);
    assert!(!g.is_empty() && g.iter().all(|w| w.ok == [(0, 0x0f)]));
    assert!(g
        .iter()
        .flat_map(|w| &w.tables)
        .all(|e| (e.base, e.end) == (0x1100, 0x1110)));
}
