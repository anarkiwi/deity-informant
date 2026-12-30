//! Discovery checkpoints in site order. Access ordinals follow the P-Code template.

use di_lift::analysis::{Flow, Iv, Tg};
use di_lift::dispatch::Index;
use di_lift::Discovery;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

fn sorted<T: Ord>(items: impl IntoIterator<Item = T>) -> Vec<T> {
    let mut v: Vec<_> = items.into_iter().collect();
    v.sort_unstable();
    v
}

fn interval(v: Iv) -> (u32, u32) {
    (v.lo, v.hi)
}

#[derive(IntoPyObject)]
struct Control {
    kind: &'static str,
    computed: bool,
    targets: Vec<u16>,
    fallthrough: Option<u16>,
    ret: Option<u16>,
}

fn control(flow: &Flow) -> Control {
    let (kind, computed, targets, fallthrough, ret): (_, _, &[u16], _, _) = match flow {
        Flow::Next(f) => ("next", false, &[], Some(*f), None),
        Flow::Br { t, f } => ("br", matches!(t, Tg::Calc(_)), t.all(), Some(*f), None),
        Flow::Jmp(t) => ("jmp", matches!(t, Tg::Calc(_)), t.all(), None, None),
        Flow::JmpInd(ts) => ("jmpind", true, ts, None, None),
        Flow::Jsr { t, ret } => ("jsr", matches!(t, Tg::Calc(_)), t.all(), None, Some(*ret)),
        Flow::Rts(ts) => ("rts", true, ts, None, None),
        Flow::Rti(ts) => ("rti", true, ts, None, None),
        Flow::Brk(ts) => ("brk", true, ts, None, None),
        Flow::Jam => ("jam", false, &[], None, None),
    };
    Control {
        kind,
        computed,
        targets: sorted(targets.iter().copied()),
        fallthrough,
        ret,
    }
}

fn variants<'py>(py: Python<'py>, g: &di_lift::analysis::Graph) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    let mut vars: Vec<_> = g
        .vars
        .iter()
        .flat_map(|(&pc, vs)| vs.iter().map(move |v| (pc, v)))
        .collect();
    vars.sort_unstable_by_key(|(pc, v)| (*pc, v.op));
    for (pc, v) in vars {
        let row = PyDict::new(py);
        row.set_item("pc", pc)?;
        row.set_item("op", v.op)?;
        row.set_item("flow", control(&v.flow))?;
        let accesses = PyList::empty(py);
        for (ordinal, a) in v.acc.iter().enumerate() {
            let key = (pc, v.op, ordinal);
            let d = PyDict::new(py);
            d.set_item("ordinal", ordinal)?;
            d.set_item("store", a.store)?;
            d.set_item("addr", interval(a.addr))?;
            d.set_item("val", interval(a.val))?;
            d.set_item("dummy", a.dummy)?;
            d.set_item("back", a.back)?;
            d.set_item("defd", a.defd)?;
            d.set_item("above", a.above)?;
            d.set_item(
                "ptr",
                a.ptr.map(|p| (p.lo.map(interval), interval(p.hi), p.idx)),
            )?;
            d.set_item("zone", a.zone)?;
            d.set_item("zfree", a.zfree)?;
            for (name, map) in [
                ("reach", &g.reach),
                ("proven", &g.proven),
                ("bases", &g.bases),
            ] {
                d.set_item(
                    name,
                    map.get(&key)
                        .map(|&(addr, base)| (interval(addr), interval(base))),
                )?;
            }
            d.set_item("data", g.data.get(&key))?;
            d.set_item("bounded", g.bounded.get(&key))?;
            d.set_item("aimed", g.aimed.get(&key).map(sorted))?;
            d.set_item("nocode", g.nocode.contains(&key))?;
            accesses.append(d)?;
        }
        row.set_item("accesses", accesses)?;
        out.append(row)?;
    }
    Ok(out)
}

pub(super) fn records<'py>(py: Python<'py>, records: &[Discovery]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for record in records {
        let g = &record.graph;
        let d = PyDict::new(py);
        d.set_item("matched", record.matched)?;
        d.set_item("reason", record.reason)?;
        d.set_item("variants", variants(py, g)?)?;
        for (name, bits) in [
            ("cells", &g.cells),
            ("code", &g.code),
            ("cut", &g.cut),
            ("rom_code", &g.rom_code),
            ("free", &g.free),
            ("closed", &g.closed),
            ("written", &g.written),
            ("live", &g.live),
            ("dec", &g.dec),
        ] {
            d.set_item(name, bits.ones().collect::<Vec<_>>())?;
        }
        d.set_item("arms", g.arms.as_ref().map(sorted))?;
        d.set_item("dead", sorted(&g.dead))?;
        d.set_item("guarded", sorted(&g.guarded))?;
        d.set_item("cfg", sorted(&g.cfg))?;
        d.set_item("tables", sorted(&g.tables))?;
        d.set_item("regs", sorted(&g.regs))?;
        d.set_item("pull_clear", g.pull_clear)?;
        d.set_item("narrowed", sorted(&g.narrowed))?;
        d.set_item("disp", sorted(&g.disp))?;
        d.set_item("dispatch", sorted(&g.dispatch))?;
        d.set_item("carried", sorted(&g.carried))?;
        d.set_item("origins", sorted(&g.origins))?;
        d.set_item(
            "addr_sets",
            sorted(g.addr_sets.iter().map(|(k, vs)| (k, sorted(vs)))),
        )?;
        d.set_item(
            "ptr_sets",
            sorted(g.ptr_sets.iter().map(|(k, vs)| (k, sorted(vs)))),
        )?;
        for (name, map) in [("vals", &g.vals), ("known", &g.known)] {
            d.set_item(
                name,
                sorted(
                    map.iter()
                        .map(|(k, vs)| (k, vs.iter().copied().map(u16::from).collect::<Vec<_>>())),
                ),
            )?;
        }
        for (name, map) in [
            ("edges", &g.edges),
            ("joins", &g.joins),
            ("stat", &g.stat),
            ("past", &g.past),
        ] {
            d.set_item(name, sorted(map.iter().map(|(k, vs)| (k, sorted(vs)))))?;
        }
        d.set_item(
            "guards",
            sorted(
                g.guards
                    .iter()
                    .map(|(pc, (reg, v))| (pc, reg, interval(*v))),
            ),
        )?;
        d.set_item(
            "selectors",
            sorted(g.sels.iter().map(|(pc, (index, targets))| {
                let (kind, args) = match *index {
                    Index::Reg(r) => ("reg", vec![r as u32]),
                    Index::Carry(site, r) => ("carry", vec![site as u32, r as u32]),
                    Index::Byte { base, reg, lo, hi } => {
                        ("byte", vec![base as u32, reg as u32, lo, hi])
                    }
                };
                (pc, kind, args, sorted(targets))
            })),
        )?;
        out.append(d)?;
    }
    Ok(out)
}
