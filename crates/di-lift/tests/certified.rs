//! Data accesses bounded by the addresses the certified runs take (`Opts::ran_accesses`), in
//! place of the static pointer model's checks.

#[allow(dead_code)]
mod common;
use common::{entries, image};
use di_lift::why::Kind;
use di_lift::{lift_with, Facts, Opts, Program};

type Accesses = Vec<(u16, bool, Vec<u16>)>;

const PCS: [u16; 9] = [
    0x1000, 0x1003, 0x1005, 0x1008, 0x100a, 0x100c, 0x100e, 0x1010, 0x1013,
];

/// A store through the pointer the device at `$C000` gives, and a store indexed by
/// its low byte.
fn program() -> Box<[u8; 0x10000]> {
    let code: &[u8] = &[
        0xad, 0x00, 0xc0, // LDA $C000
        0x85, 0xfb, // STA $FB
        0xad, 0x01, 0xc0, // LDA $C001
        0x85, 0xfc, // STA $FC
        0xa0, 0x00, // LDY #0
        0x91, 0xfb, // STA ($FB),Y
        0xa6, 0xfb, // LDX $FB
        0x9d, 0x80, 0x0f, // STA $0F80,X
        0x60, // RTS
    ];
    image(&[(0x1000, code)])
}

fn lift(ran: bool, ran_accesses: Accesses) -> Program {
    let opts = Opts {
        entry_sp: Some(0xfd),
        ran: ran.then(|| PCS.to_vec()),
        ran_edges: match ran {
            true => PCS.windows(2).map(|w| (w[0], w[1])).collect(),
            false => Vec::new(),
        },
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

/// The accesses of runs whose pointer takes the words `at`.
fn accesses(at: &[u16]) -> Accesses {
    let indexed = |p: &u16| 0x0f80 + (p & 0xff);
    vec![
        (0x1000, false, vec![0xc000]),
        (0x1003, true, vec![0xfb]),
        (0x1005, false, vec![0xc001]),
        (0x1008, true, vec![0xfc]),
        (0x100c, false, vec![0xfb, 0xfc]),
        (0x100c, true, at.to_vec()),
        (0x100e, false, vec![0xfb]),
        (0x1010, true, at.iter().map(indexed).collect()),
    ]
}

/// The kinds of the static checks of the data access at `pc`.
fn checks(p: &Program, pc: u16) -> Vec<Kind> {
    let of = [Kind::Code, Kind::Zone, Kind::Stack];
    (p.functions.iter())
        .flat_map(|f| f.whys.iter())
        .filter(|w| w.at == pc && of.contains(&w.kind))
        .map(|w| w.kind)
        .collect()
}

#[test]
fn accesses_the_runs_bound_need_no_static_check() {
    let bare = lift(false, Vec::new());
    assert!(!checks(&bare, 0x100c).is_empty());
    assert!(checks(&bare, 0x1010).contains(&Kind::Code));
    let p = lift(true, accesses(&[0x3000, 0x3005]));
    assert!(PCS.iter().all(|&pc| checks(&p, pc).is_empty()));
    let set = p.addr_sets.iter().find(|s| s.0 == 0x100c && s.1);
    assert_eq!(
        set.map(|s| s.2.clone()),
        Some(vec![(0x3000, 0x3001), (0x3005, 0x3006)])
    );
}

#[test]
fn code_the_runs_store_to_is_checked_where_it_runs() {
    // `$0F80 + $80` is the program's first byte.
    let p = lift(true, accesses(&[0x3000, 0x3080]));
    let opcode = |w: &&di_lift::why::Why| w.kind == Kind::Opcode && w.at == 0x1000;
    let guard = p.functions.iter().flat_map(|f| &f.whys).find(opcode);
    assert_eq!(guard.map(|w| w.ok.clone()), Some(vec![(0xad, 0xad)]));
    assert!(checks(&p, 0x100c).is_empty());
}

#[test]
fn instructions_that_ran_without_address_facts_keep_their_checks() {
    let p = lift(true, Vec::new());
    assert!(!checks(&p, 0x100c).is_empty());
    let mut some = accesses(&[0x3000]);
    some.retain(|a| a.0 != 0x1010);
    assert!(checks(&lift(true, some), 0x1010).contains(&Kind::Code));
}

#[test]
fn a_plain_indexed_store_has_its_hull_and_no_address_set() {
    let p = lift(true, accesses(&[0x3000, 0x3005]));
    assert!(!p.addr_sets.iter().any(|s| s.0 == 0x1010 && s.1));
    assert!(p.stores.contains(&(0x1010, 0x0f80, 0x0f85)));
}

/// A pointer is loaded from two tables, and one of them is stored to at an index the device
/// gives.
#[test]
fn a_table_only_the_runs_store_to_is_no_constant() {
    let code: &[u8] = &[
        0xa2, 0x01, // LDX #1
        0xbd, 0x40, 0x10, // LDA $1040,X
        0x85, 0xfb, // STA $FB
        0xbd, 0x42, 0x10, // LDA $1042,X
        0x85, 0xfc, // STA $FC
        0xa0, 0x00, // LDY #0
        0xb1, 0xfb, // LDA ($FB),Y
        0x8d, 0x10, 0xc0, // STA $C010
        0xca, // DEX
        0x10, 0xec, // BPL $1002
        0xae, 0x00, 0xc0, // LDX $C000
        0xad, 0x01, 0xc0, // LDA $C001
        0x9d, 0x40, 0x10, // STA $1040,X
        0x60, // RTS
    ];
    let pcs = [
        0x1000, 0x1002, 0x1005, 0x1007, 0x100a, 0x100c, 0x100e, 0x1010, 0x1013, 0x1014, 0x1016,
        0x1019, 0x101c, 0x101f,
    ];
    let mut edges: Vec<(u16, u16)> = pcs.windows(2).map(|w| (w[0], w[1])).collect();
    edges.push((0x1014, 0x1002));
    let opts = Opts {
        entry_sp: Some(0xfd),
        loaded: Some((0x1000, 0x1064)),
        ran: Some(pcs.to_vec()),
        ran_edges: edges,
        ran_accesses: vec![
            (0x1002, false, vec![0x1040, 0x1041]),
            (0x1005, true, vec![0xfb]),
            (0x1007, false, vec![0x1042, 0x1043]),
            (0x100a, true, vec![0xfc]),
            (0x100e, false, vec![0xfb, 0xfc, 0x1050, 0x1060]),
            (0x1010, true, vec![0xc010]),
            (0x1016, false, vec![0xc000]),
            (0x1019, false, vec![0xc001]),
            (0x101c, true, vec![0x1040, 0x1041]),
        ],
        ..Opts::default()
    };
    let p = lift_with(
        &image(&[(0x1000, code), (0x1040, &[0x50, 0x60, 0x10, 0x10])]),
        &entries(&[0x1000]),
        &[(0xc000, 0xc100)],
        &Facts::default(),
        opts,
    );
    let constant = |a: u16| p.code.iter().any(|c| c.0 == a);
    assert!(!constant(0x1040) && !constant(0x1041));
}

/// A load through the pointer the device gives, whose data is a byte of the pointer itself in
/// some runs: told apart from the pointer's bytes, those runs' addresses are the access's.
#[test]
fn a_pointers_own_bytes_are_data_where_the_facts_tell_them_apart() {
    let code: &[u8] = &[
        0xad, 0x00, 0xc0, // LDA $C000
        0x85, 0xfb, // STA $FB
        0xad, 0x01, 0xc0, // LDA $C001
        0x85, 0xfc, // STA $FC
        0xa0, 0x00, // LDY #0
        0xb1, 0xfb, // LDA ($FB),Y
        0x8d, 0x02, 0xc0, // STA $C002
        0x60, // RTS
    ];
    let pcs = [
        0x1000, 0x1003, 0x1005, 0x1008, 0x100a, 0x100c, 0x100e, 0x1011,
    ];
    let set = |at: &[u16], data: Vec<(u16, Vec<u16>)>| {
        let opts = Opts {
            entry_sp: Some(0xfd),
            ran: Some(pcs.to_vec()),
            ran_edges: pcs.windows(2).map(|w| (w[0], w[1])).collect(),
            ran_accesses: vec![
                (0x1000, false, vec![0xc000]),
                (0x1003, true, vec![0xfb]),
                (0x1005, false, vec![0xc001]),
                (0x1008, true, vec![0xfc]),
                (0x100c, false, [&[0xfb, 0xfc], at].concat()),
                (0x100e, true, vec![0xc002]),
            ],
            ran_data: data,
            ..Opts::default()
        };
        let p = lift_with(
            &image(&[(0x1000, code)]),
            &entries(&[0x1000]),
            &[(0xc000, 0xc100)],
            &Facts::default(),
            opts,
        );
        let found = p.addr_sets.iter().find(|s| s.0 == 0x100c && !s.1);
        found.map(|s| s.2.clone())
    };
    let data = |at: &[u16]| vec![(0x100c, at.to_vec())];
    assert_eq!(set(&[], Vec::new()), None);
    assert_eq!(set(&[], data(&[0xfb])), Some(vec![(0xfb, 0xfc)]));
    assert_eq!(
        set(&[0x3000], data(&[0xfc, 0x3000])),
        Some(vec![(0xfc, 0xfd), (0x3000, 0x3001)])
    );
}
