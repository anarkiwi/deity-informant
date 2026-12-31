//! Whole-program lifting (`di_lift`) for Python: `lift_program`, `lift_many`, `Program`
//! and the reference `reference_call` with the same bus.

use crate::records::{mismatch, Bad, Records, REGS};
use di_lift::ir::{mem, other, Program as LProgram};
use di_lift::{Back, Backend, BankMap, Entry, Exec, Facts, Job, Opts, Outcome, Runner};
use di_pcode::OpcodeExt;
use di_pcode::{reg as R, Bus, Cpu, Halt, Lead, Opc, Space, Vn, RETURN};
use indicatif::{ProgressBar, ProgressStyle};
use pyo3::exceptions::PyValueError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyByteArray, PyBytes, PyDict, PyList};
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

/// A set of copies the fold considered: entries, rule and per merged instruction the starts.
type ClassRow = (
    Vec<u16>,
    String,
    Vec<Vec<Option<u16>>>,
    Option<([u16; 2], String)>,
);

/// A full-address-space bytearray as the bus: volatile ranges optionally logged as
/// `(addr, value, cycle, is_write)`; the `n`th volatile read gives `reads[n]` when replaying
/// (0 past its end; volatile writes then reach only the log), else `(cycle ^ n ^ addr) & 0xff`
/// with `synth`, else the device byte.
/// With `dev` (banked memory) device accesses reach that register file and `ram_*` the
/// bytearray.
struct PyBus<'a> {
    mem: &'a mut [u8; 0x10000],
    dev: Option<Box<[u8; 0x10000]>>,
    volatile: &'a [(u32, u32)],
    log: Option<Vec<(u16, u8, u64, bool)>>,
    synth: bool,
    reads: Option<&'a [u8]>,
    read_addrs: Option<&'a [u16]>,
    now: u64,
    n: u64,
    r: usize,
    pending: VecDeque<Interrupt>,
    nest: Option<Nest<'a>>,
    retired: Vec<u64>,
    taken: usize,
    boundary_bad: Option<usize>,
    /// Per address, whether the run stored to it (when asked for).
    written: Option<Vec<bool>>,
    trace: Option<Vec<u16>>,
}

/// An interrupt entry the machine took inside a call: entry `entry` runs as an interrupt with
/// registers `reg` and `a` after `icount` instructions of the context it interrupts (the call,
/// or the handler `depth` levels down) have retired, and after `pos` volatile accesses of the
/// call (those of the interrupt handlers it took included, in the order the machine made them).
#[derive(Clone, Copy)]
struct Interrupt {
    icount: u64,
    pos: u64,
    depth: usize,
    entry: usize,
    a: u8,
    reg: [u8; 16],
}

/// What runs the pending interrupts of a bus: the lifted program (`exec`) or the reference
/// interpreter (an `Interrupt`'s `entry` is then the entry's address), its return address and
/// budget, and what they left behind.
struct Nest<'a> {
    exec: Option<&'a Exec>,
    bank: Option<&'a BankMap>,
    clocked: bool,
    ret: Option<u16>,
    max_cycles: u64,
    backend: Backend,
    invalid: bool,
    deopts: HashMap<u16, u64>,
    bad: Option<Halt>,
}

impl<'a> PyBus<'a> {
    fn new(mem: &'a mut [u8; 0x10000], volatile: &'a [(u32, u32)], log: bool, synth: bool) -> Self {
        PyBus {
            mem,
            dev: None,
            volatile,
            log: log.then(Vec::new),
            synth,
            reads: None,
            read_addrs: None,
            now: 0,
            n: 0,
            r: 0,
            pending: VecDeque::new(),
            nest: None,
            retired: vec![0],
            taken: 0,
            boundary_bad: None,
            written: None,
            trace: None,
        }
    }
    /// The call returned: interrupts taken after its last instruction run, any other not yet
    /// taken never found its boundary.
    fn finish(&mut self, cpu: &mut Cpu) {
        let n = self.retired[0];
        while (self.pending.front()).is_some_and(|e| e.depth == 0 && e.icount == n) {
            self.take(cpu);
        }
        if !self.pending.is_empty() {
            self.boundary_bad.get_or_insert(self.taken);
        }
    }
    /// Takes the front interrupt, its handler running on the lifted program (or the reference
    /// interpreter) as an interrupt with the machine's registers. At an instruction boundary
    /// (`at`) the registers and volatile access count must be the machine's.
    fn take(&mut self, at: &mut Cpu) {
        let (Some(ev), Some(nest)) = (self.pending.pop_front(), self.nest.as_ref()) else {
            return;
        };
        let (exec, max_cycles, ret, bank) = (nest.exec, nest.max_cycles, nest.ret, nest.bank);
        let (clocked, backend, invalid) = (nest.clocked, nest.backend, nest.invalid);
        if ev.pos != self.n || differs(at, &ev.reg) {
            self.boundary_bad.get_or_insert(self.taken);
        }
        self.taken += 1;
        let mut cpu = cpu_of(Some(ev.reg), self.now);
        let inner = self.pending.front().is_some_and(|e| e.depth > ev.depth);
        self.retired.push(0);
        let Some(exec) = exec else {
            let to = (ev.entry as u16, ev.a, ret, true);
            let h = reference_run(&mut cpu, self, bank, clocked, to, max_cycles);
            self.retired.pop();
            if let Some(nest) = self.nest.as_mut() {
                nest.bad = nest.bad.or((h != Halt::Sp).then_some(h));
            }
            cpu.pc = at.pc;
            *at = cpu;
            return;
        };
        let mut run = Runner::new(exec);
        (run.backend, run.invalid, run.precise) = (backend, invalid, inner);
        (run.ret, run.irq) = (ret, true);
        let o = run.call(ev.entry, ev.a, &mut cpu, self, max_cycles);
        self.retired.pop();
        if let Some(nest) = self.nest.as_mut() {
            nest.invalid |= run.invalid;
            add_deopts(&mut nest.deopts, run.deopts);
            nest.bad = nest.bad.or((o.halt != Halt::Sp).then_some(o.halt));
        }
        cpu.pc = at.pc;
        *at = cpu;
    }
    fn device(&mut self) -> &mut [u8; 0x10000] {
        self.dev.as_deref_mut().unwrap_or(self.mem)
    }
    fn volatile(&self, a: u16) -> bool {
        self.volatile
            .iter()
            .any(|&(lo, hi)| (lo..hi).contains(&(a as u32)))
    }
}

/// Whether the registers of `cpu` (the flags bar B) differ from the register file `reg`.
fn differs(cpu: &Cpu, reg: &[u8; 16]) -> bool {
    let mine = cpu.reg();
    REGS.iter().any(|&i| mine[i] != reg[i])
}

/// Adds the deopt counts `from` into `into`.
fn add_deopts(into: &mut HashMap<u16, u64>, from: impl IntoIterator<Item = (u16, u64)>) {
    for (k, v) in from {
        *into.entry(k).or_default() += v;
    }
}

impl Bus for PyBus<'_> {
    #[inline]
    fn boundary(&mut self, cpu: &mut Cpu) -> Option<Halt> {
        if self.retired.len() == 1
            && (self.nest.as_ref())
                .is_some_and(|n| n.ret.is_some_and(|r| cpu.pc == r.wrapping_add(1)))
        {
            return Some(Halt::Sp);
        }
        if let Some(pcs) = self.trace.as_mut() {
            pcs.push(cpu.pc);
        }
        if self.pending.is_empty() {
            return None;
        }
        let d = self.retired.len() - 1;
        let n = self.retired[d];
        while self
            .pending
            .front()
            .is_some_and(|e| e.depth == d && e.icount == n)
        {
            self.take(cpu);
            if let Some(h) = self.nest.as_ref().and_then(|n| n.bad) {
                return Some(h);
            }
        }
        self.retired[d] = n + 1;
        None
    }
    #[inline]
    fn read(&mut self, a: u16) -> u8 {
        if self.volatile(a) {
            self.n += 1;
            let v = if let Some(r) = self.reads {
                self.r += 1;
                r.get(self.r - 1).copied().unwrap_or(0)
            } else if self.synth {
                (self.now ^ self.n) as u8 ^ a as u8
            } else {
                self.device()[a as usize]
            };
            if let Some(l) = &mut self.log {
                l.push((a, v, self.now, false));
            }
            v
        } else {
            self.device()[a as usize]
        }
    }
    #[inline]
    fn write(&mut self, a: u16, v: u8) {
        if let Some(w) = self.written.as_mut() {
            w[a as usize] = true;
        }
        let vol = self.volatile(a);
        self.n += vol as u64;
        if let (Some(l), true) = (self.log.as_mut(), vol) {
            l.push((a, v, self.now, true));
        }
        if !(vol && self.reads.is_some()) {
            self.device()[a as usize] = v;
        }
    }
    #[inline]
    fn ram_read(&mut self, a: u16) -> u8 {
        self.mem[a as usize]
    }
    #[inline]
    fn ram_write(&mut self, a: u16, v: u8) {
        if let Some(w) = self.written.as_mut() {
            w[a as usize] = true;
        }
        self.mem[a as usize] = v;
    }
    #[inline]
    fn fetch(&mut self, a: u16) -> u8 {
        self.mem[a as usize]
    }
    fn lead(&mut self, pc: u16) -> Lead {
        let ahead = |k: usize| self.read_addrs?.get(self.r + k).copied();
        match (self.volatile(pc), ahead(0), ahead(1)) {
            (true, Some(a), b) if a == pc.wrapping_add(1) => {
                if b == Some(pc) {
                    Lead::Implied
                } else {
                    Lead::Brk
                }
            }
            _ => Lead::Fetch,
        }
    }
    #[inline]
    fn now(&mut self, c: u64) {
        self.now = c;
    }
    fn flat(&mut self) -> Option<(*mut u8, *mut u8)> {
        let ram = self.mem.as_mut_ptr();
        Some((self.dev.as_mut().map_or(ram, |d| d.as_mut_ptr()), ram))
    }
}

/// Volatile reads to replay: their values (bytes), or ``(address, value)`` pairs, whose
/// addresses let the interpreter place an opcode fetch among the machine's throw-away reads.
struct Replay {
    vals: Vec<u8>,
    addrs: Option<Vec<u16>>,
}

#[derive(FromPyObject)]
pub enum ReplayArg {
    Values(Vec<u8>),
    Entries(Vec<(u16, u8)>),
}

impl From<ReplayArg> for Replay {
    fn from(a: ReplayArg) -> Self {
        match a {
            ReplayArg::Values(vals) => Replay { vals, addrs: None },
            ReplayArg::Entries(e) => {
                let (addrs, vals) = e.into_iter().unzip();
                Replay {
                    vals,
                    addrs: Some(addrs),
                }
            }
        }
    }
}

impl<'a> PyBus<'a> {
    fn replay(&mut self, r: &'a Option<Replay>) {
        self.reads = r.as_ref().map(|r| &r.vals[..]);
        self.read_addrs = r.as_ref().and_then(|r| r.addrs.as_deref());
    }
}

/// A bank map from its dict: ``dir``, ``data``, ``mask``, ``pull``, ``lut`` (configuration per
/// effective port value), ``configs`` (per configuration 256 page kinds: 0 RAM, 1 ROM,
/// 2 I/O) and ``rom`` (ROM bytes at their addresses over the whole address space).
fn bank_of(d: Option<&Bound<'_, PyDict>>) -> PyResult<Option<BankMap>> {
    let Some(d) = d else { return Ok(None) };
    let get = |k: &str| {
        d.get_item(k)?
            .ok_or_else(|| PyValueError::new_err(format!("bank map lacks {k}")))
    };
    let configs: Vec<Vec<u8>> = get("configs")?.extract()?;
    let configs = configs
        .into_iter()
        .map(|c| {
            let c: [u8; 256] = c
                .try_into()
                .map_err(|_| PyValueError::new_err("a configuration maps 256 pages"))?;
            c.map(|b| match b {
                0 => Ok(Back::Ram),
                1 => Ok(Back::Rom),
                2 => Ok(Back::Io),
                _ => Err(PyValueError::new_err("page kind must be 0, 1 or 2")),
            })
            .into_iter()
            .collect::<PyResult<Vec<Back>>>()
            .map(|v| v.try_into().unwrap())
        })
        .collect::<PyResult<Vec<[Back; 256]>>>()?;
    let lut: Vec<u8> = get("lut")?.extract()?;
    if lut.iter().any(|&c| c as usize >= configs.len()) {
        return Err(PyValueError::new_err("lut names a missing configuration"));
    }
    let mask: u8 = get("mask")?.extract()?;
    if lut.len() <= mask as usize {
        return Err(PyValueError::new_err(
            "lut must cover every masked port value",
        ));
    }
    let rom: Vec<u8> = get("rom")?.extract()?;
    Ok(Some(BankMap {
        dir: get("dir")?.extract()?,
        data: get("data")?.extract()?,
        mask,
        pull: get("pull")?.extract()?,
        lut,
        configs,
        rom: image(&rom)?,
    }))
}

fn image(b: &[u8]) -> PyResult<Box<[u8; 0x10000]>> {
    let v: Box<[u8]> = b.into();
    v.try_into()
        .map_err(|_| PyValueError::new_err("image must be 65536 bytes"))
}

fn facts(d: Option<&Bound<'_, PyDict>>) -> PyResult<Facts> {
    let Some(d) = d else {
        return Ok(Facts::default());
    };
    let get = |k: &str| d.get_item(k);
    let mut f = Facts::default();
    if let Some(s) = get("starts")? {
        f.starts = s.extract()?;
    }
    if let Some(e) = get("edges")? {
        f.edges = e
            .extract::<Vec<[u16; 2]>>()?
            .into_iter()
            .map(|[p, q]| (p, q))
            .collect();
    }
    if let Some(w) = get("writes")? {
        f.writes = match w.cast::<PyDict>() {
            Ok(m) => m.extract::<BTreeMap<u16, Vec<u8>>>()?.into_iter().collect(),
            Err(_) => w.extract()?,
        };
    }
    if let Some(p) = get("page1")? {
        f.page1 = match p.cast::<PyDict>() {
            Ok(m) => m
                .extract::<HashMap<u16, [u16; 2]>>()?
                .into_iter()
                .map(|(a, [lo, hi])| (a, lo, hi))
                .collect(),
            Err(_) => p.extract()?,
        };
        f.page1.sort_unstable();
    }
    if let Some(h) = get("heights")? {
        f.heights = match h.cast::<PyDict>() {
            Ok(m) => m.extract::<HashMap<u16, Vec<i16>>>()?.into_iter().collect(),
            Err(_) => h.extract()?,
        };
        f.heights.sort_unstable_by_key(|e| e.0);
    }
    if let Some(s) = get("entry_sp")? {
        f.entry_sp = match s.cast::<PyDict>() {
            Ok(m) => m.extract::<HashMap<u16, Vec<u8>>>()?.into_iter().collect(),
            Err(_) => s.extract()?,
        };
        f.entry_sp.sort_unstable_by_key(|e| e.0);
    }
    if let Some(b) = get("banks")? {
        f.banks = match b.cast::<PyDict>() {
            Ok(m) => m.extract::<HashMap<u16, Vec<u8>>>()?.into_iter().collect(),
            Err(_) => b.extract()?,
        };
        f.banks.sort_unstable_by_key(|e| e.0);
    }
    if let Some(p) = get("entry_port")? {
        f.entry_port = match p.cast::<PyDict>() {
            Ok(m) => m
                .extract::<HashMap<u16, Vec<[u8; 2]>>>()?
                .into_iter()
                .map(|(a, v)| (a, v.into_iter().map(|[d, x]| (d, x)).collect()))
                .collect(),
            Err(_) => p.extract()?,
        };
        f.entry_port.sort_unstable_by_key(|e| e.0);
    }
    Ok(f)
}

type PyEntry = (u16, Vec<(usize, Vec<u8>)>);
type PyJob<'py> = (
    Vec<u8>,
    Vec<PyEntry>,
    Vec<(u32, u32)>,
    Option<Bound<'py, PyDict>>,
);

/// ``{pc: (lo, hi, base_lo, base_hi)}`` of `r`, each the hull over the instruction's loads.
fn hulls(r: &[di_lift::ir::Reach]) -> HashMap<u16, (u32, u32, u32, u32)> {
    let mut m: HashMap<u16, (u32, u32, u32, u32)> = HashMap::new();
    for &(pc, lo, hi, blo, bhi) in r {
        let e = m.entry(pc).or_insert((lo, hi, blo, bhi));
        *e = (e.0.min(lo), e.1.max(hi), e.2.min(blo), e.3.max(bhi));
    }
    m
}

/// The inclusive runs of the values of a 256-bit set.
fn values(b: &di_lift::vsa::Bits) -> Vec<(u32, u32)> {
    di_lift::inclusive_runs(b.values())
}

/// The name of register `r` (`a`, `x`, `y`, `sp`, a flag `c`, `z`, `i`, `d`, `b`, `v`, `n`).
fn reg_name(r: u8) -> String {
    const NAMES: [&str; 15] = [
        "a", "x", "y", "sp", "r4", "r5", "r6", "r7", "c", "z", "i", "d", "b", "v", "n",
    ];
    NAMES
        .get(r as usize)
        .map_or_else(|| format!("r{r}"), std::string::ToString::to_string)
}

/// A [`di_lift::why::Why`] as a dict.
fn why<'py>(py: Python<'py>, w: &di_lift::why::Why) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("kind", w.kind.name())?;
    d.set_item("at", w.at)?;
    if let Some(f) = w.from {
        d.set_item("from", f)?;
    }
    d.set_item("reg", w.reg.map(reg_name))?;
    d.set_item("ok", w.ok.clone())?;
    let tables = PyList::empty(py);
    for e in &w.tables {
        let t = PyDict::new(py);
        t.set_item("of", e.of.name())?;
        t.set_item("base", e.base)?;
        t.set_item("end", e.end)?;
        t.set_item("by", e.by.name())?;
        t.set_item("store", e.store)?;
        tables.append(t)?;
    }
    d.set_item("tables", tables)?;
    d.set_item("addr", w.addr.map(|a| (a.lo, a.hi)))?;
    d.set_item("seen", w.seen.as_ref().map(values))?;
    match &w.held {
        Some((v, by, src)) => {
            let h = PyDict::new(py);
            h.set_item("vals", values(v))?;
            h.set_item("by", by.clone())?;
            h.set_item("src", src.map(reg_name))?;
            d.set_item("held", h)?;
        }
        None => d.set_item("held", py.None())?,
    }
    Ok(d)
}

fn entries(e: Vec<PyEntry>) -> Vec<Entry> {
    e.into_iter().map(|(pc, regs)| Entry { pc, regs }).collect()
}

/// A lifted program. ``functions`` lists each function's blocks of P-Code ops as
/// ``[mnemonic, out, [inputs], aux]``; ``call``/``run`` execute it over a full-address-space bytearray.
#[pyclass(module = "deity_informant._native", frozen)]
pub struct Program {
    prog: Arc<LProgram>,
    discovery: Vec<di_lift::Discovery>,
    exec: Arc<Exec>,
    state: std::sync::Mutex<(bool, HashMap<u16, u64>)>,
    interp: AtomicBool,
}

impl Program {
    fn new(p: LProgram) -> Self {
        let exec = Arc::new(Exec::new(&p));
        Program {
            prog: Arc::new(p),
            discovery: Vec::new(),
            exec,
            state: Default::default(),
            interp: AtomicBool::new(false),
        }
    }
}

fn backend_of(name: &str) -> PyResult<Backend> {
    match name {
        "jit" => Ok(Backend::Jit),
        "interp" => Ok(Backend::Interp),
        _ => Err(PyValueError::new_err("backend must be 'jit' or 'interp'")),
    }
}

pub(crate) fn halt_name(h: Halt) -> &'static str {
    match h {
        Halt::Sp => "return",
        Halt::Cycles => "cycles",
        Halt::Jam => "jam",
    }
}

fn result<'py>(
    py: Python<'py>,
    cpu: &Cpu,
    halt: Halt,
    deopt: Option<u16>,
    log: Option<Vec<(u16, u8, u64, bool)>>,
) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("reg", cpu.reg().to_vec())?;
    d.set_item("pc", cpu.pc)?;
    d.set_item("cycles", cpu.cycles)?;
    d.set_item("halt", halt_name(halt))?;
    d.set_item("deopt", deopt)?;
    d.set_item("log", log)?;
    Ok(d)
}

/// An interrupt entry as Python gives it: `(icount, pos, entry, a, reg, depth)`; `entry` is the
/// lifted program's entry number, or the entry's address for the reference interpreter.
type NestedArg = (u64, u64, usize, u8, [u8; 16], usize);

fn interrupts_of(nested: Option<Vec<NestedArg>>) -> VecDeque<Interrupt> {
    nested
        .into_iter()
        .flatten()
        .map(|(icount, pos, entry, a, reg, depth)| Interrupt {
            icount,
            pos,
            depth,
            entry,
            a,
            reg,
        })
        .collect()
}

/// The register file of ``a, x, y, sp, p``: the status ``p`` as flags.
pub(crate) fn start_reg(r: &[u8]) -> [u8; 16] {
    let mut c = Cpu::new();
    for (i, &v) in [R::A, R::X, R::Y, R::SP].iter().zip(r) {
        c.set_r(*i, v);
    }
    c.set_status(r[4]);
    c.reg()
}

fn vn<'py>(py: Python<'py>, v: Vn) -> PyResult<Bound<'py, PyAny>> {
    if v.is_none() {
        return Ok(py.None().into_bound(py));
    }
    let sp = match v.space() {
        Space::Const => intern!(py, "c"),
        Space::Reg => intern!(py, "r"),
        Space::Unique => intern!(py, "u"),
        Space::Ram => intern!(py, "m"),
    };
    Ok((sp, v.off(), v.size())
        .into_pyobject(py)?
        .to_list()
        .into_any())
}

fn cpu_of(reg: Option<[u8; 16]>, cycles: u64) -> Cpu {
    let mut c = Cpu::new();
    if let Some(r) = reg {
        c.set_reg(r);
    }
    c.cycles = cycles;
    c
}

fn with_mem<R>(
    mem: &Bound<'_, PyByteArray>,
    f: impl FnOnce(&mut [u8; 0x10000]) -> R,
) -> PyResult<R> {
    // SAFETY: the GIL is held and `f` runs no Python code while the slice is borrowed.
    let bytes = unsafe { mem.as_bytes_mut() };
    let img = bytes
        .try_into()
        .map_err(|_| PyValueError::new_err("memory must be a 65536-byte bytearray"))?;
    Ok(f(img))
}

#[pymethods]
impl Program {
    /// Discovery attempts in order, empty unless requested at lift time.
    #[getter]
    fn discovery<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        crate::discovery::records(py, &self.discovery)
    }

    /// Functions: ``{"pc", "entry", "blocks": [{"pc", "ops"}], "tables", "whys", "exits"}``;
    /// an op is ``[name, out, ins, aux, pc]``, varnodes ``[space, offset, size]``; ``aux`` is
    /// the target block, table, callee, ``CALLOTHER`` name,
    /// ``"volatile"``, ``"bus_read"``, ``"bus_write"`` or of a two-byte access the instruction of each byte, ``pc`` the instruction the op was emitted for (0: made by the optimizer); a deopt or
    /// ``BRANCHIND`` standing for guards or a transfer has a sixth element, its index into
    /// ``exits``, each a list of indices into ``whys``, the guards (``docs/cgen.md``, *Trap
    /// metadata*).
    #[getter]
    fn functions<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let fs = PyList::empty(py);
        for f in &self.prog.functions {
            let blocks = PyList::empty(py);
            for b in &f.blocks {
                let ops = PyList::empty(py);
                for op in &b.ops {
                    let ins = PyList::empty(py);
                    for &v in op.inputs() {
                        ins.append(vn(py, v)?)?;
                    }
                    let (name, aux): (&str, Bound<'py, PyAny>) = match op.opc {
                        Opc::CallOther => (
                            op.opc.name(),
                            other::NAMES[op.aux as usize].into_pyobject(py)?.into_any(),
                        ),
                        Opc::Load | Opc::Store => (
                            op.opc.name(),
                            if op.aux & mem::VOLATILE != 0 {
                                let kind = if op.aux & mem::BUS_ONLY != 0 {
                                    if op.opc == Opc::Load {
                                        "bus_read"
                                    } else {
                                        "bus_write"
                                    }
                                } else {
                                    "volatile"
                                };
                                kind.into_pyobject(py)?.into_any()
                            } else {
                                py.None().into_bound(py)
                            },
                        ),
                        Opc::Branch | Opc::CBranch | Opc::BranchInd | Opc::Call => {
                            (op.opc.name(), op.aux.into_pyobject(py)?.into_any())
                        }
                        _ => (op.opc.name(), py.None().into_bound(py)),
                    };
                    let mut row = vec![
                        name.into_pyobject(py)?.into_any(),
                        vn(py, op.out)?,
                        ins.into_any(),
                        aux,
                        op.pc.into_pyobject(py)?.into_any(),
                    ];
                    if op.why > 0 {
                        row.push((op.why - 1).into_pyobject(py)?.into_any());
                    }
                    ops.append(PyList::new(py, row)?)?;
                }
                let d = PyDict::new(py);
                d.set_item("pc", b.pc)?;
                d.set_item("nodes", b.ops.iter().map(|o| o.node).collect::<Vec<_>>())?;
                if b.ops.iter().any(|o| o.copied_to.is_some()) {
                    d.set_item(
                        "copied_to",
                        b.ops.iter().map(|o| o.copied_to).collect::<Vec<_>>(),
                    )?;
                }
                d.set_item("ops", ops)?;
                blocks.append(d)?;
            }
            let d = PyDict::new(py);
            d.set_item("pc", f.pc)?;
            d.set_item("entry", f.top)?;
            d.set_item("recursive", f.recursive)?;
            d.set_item("continuation", f.cont.is_some())?;
            d.set_item("sites", f.sites)?;
            d.set_item("copies", f.copies.clone())?;
            d.set_item("served", f.served.clone())?;
            let maydef = f
                .maydef
                .map(|m| (0..32u8).filter(|r| m >> r & 1 != 0).collect::<Vec<_>>());
            d.set_item("maydef", maydef)?;
            d.set_item("copy_pcs", f.copy_pcs.clone())?;
            d.set_item("blocks", blocks)?;
            d.set_item("tables", f.tables.clone())?;
            d.set_item("closed", f.closed.ones().collect::<Vec<_>>())?;
            let whys = PyList::empty(py);
            for w in &f.whys {
                whys.append(why(py, w)?)?;
            }
            d.set_item("whys", whys)?;
            d.set_item("exits", f.exits.clone())?;
            fs.append(d)?;
        }
        Ok(fs)
    }

    /// Lift counts: instructions, raw template ops, optimized ops, cells, guards, calls.
    #[getter]
    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let s = &self.prog.stats;
        let d = PyDict::new(py);
        d.set_item("insns", s.insns)?;
        d.set_item("raw_ops", s.raw_ops)?;
        d.set_item("emitted_ops", s.emitted_ops)?;
        d.set_item("ops", s.ops)?;
        d.set_item("blocks", s.blocks)?;
        d.set_item("functions", self.prog.functions.len())?;
        d.set_item("cells", s.cells)?;
        d.set_item("opcode_cells", s.opcode_cells)?;
        d.set_item("code_bytes", s.code_bytes)?;
        d.set_item("code_guards", s.code_guards)?;
        d.set_item("calls", s.calls)?;
        d.set_item("instances", s.instances)?;
        d.set_item("instance_copies", s.instance_copies)?;
        d.set_item("stack_private", s.stack_private)?;
        d.set_item("stack_guards", s.stack_guards)?;
        d.set_item("zone_guards", s.zone_guards)?;
        d.set_item("guard_evals", self.exec.guard_evals())?;
        d.set_item("page1_sites", s.page1_sites)?;
        d.set_item("slot_ops", s.slot_ops)?;
        d.set_item("stack_ops", s.stack_ops)?;
        d.set_item("unreached", s.unreached)?;
        d.set_item("unknown_heights", s.unknown_heights)?;
        d.set_item("recursive", s.recursive)?;
        d.set_item("split_nodes", s.split_nodes)?;
        d.set_item("sp_dispatch", s.sp_dispatch)?;
        d.set_item("sp_guards", s.sp_guards)?;
        d.set_item("bank_dispatch", s.bank_dispatch)?;
        d.set_item("kept_bytes", s.kept_bytes)?;
        d.set_item("budget_checks", s.budget_checks)?;
        Ok(d)
    }

    /// Induction variables of the loops: ``{"head", "reg", "addr", "lo", "hi", "step",
    /// "trips"}`` with ``reg`` ``a``/``x``/``y`` (``addr`` the byte's address otherwise),
    /// ``lo``/``hi`` its interval entering the loop, ``step`` its signed change per iteration
    /// and ``trips`` the most head visits per entry (``None``: unbounded).
    #[getter]
    fn induction<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        use di_lift::scev::Place;
        let out = PyList::empty(py);
        let mut ivs: Vec<_> = self.prog.induction.iter().collect();
        ivs.sort_by_key(|iv| (iv.head, iv.var));
        for iv in ivs {
            let d = PyDict::new(py);
            d.set_item("head", iv.head)?;
            let (r, a) = match iv.var {
                Place::Reg(r) => (Some(["a", "x", "y"][r as usize]), None),
                Place::Mem(a) => (None, Some(a)),
            };
            d.set_item("reg", r)?;
            d.set_item("addr", a)?;
            d.set_item("lo", iv.start.lo)?;
            d.set_item("hi", iv.start.hi)?;
            d.set_item("step", iv.step as i8)?;
            d.set_item("trips", iv.trips)?;
            out.append(d)?;
        }
        Ok(out)
    }

    /// Whether the program counts cycles.
    #[getter]
    fn cycles(&self) -> bool {
        self.prog.cycles
    }

    /// The code bytes the program treats as constant, ascending.
    #[getter]
    fn code(&self) -> Vec<u16> {
        self.prog.code.iter().map(|e| e.0).collect()
    }

    /// The closed cells' value sets: ``{address: [value, ...]}``.
    #[getter]
    fn sets(&self) -> HashMap<u16, Vec<u8>> {
        self.prog.sets.iter().cloned().collect()
    }

    /// The bytes the certified runs only execute, where the start states differ in them:
    /// ``{address: value}``, what the states that run them hold.
    #[getter]
    fn ran_code(&self) -> HashMap<u16, u8> {
        self.prog.ran_code.iter().copied().collect()
    }

    /// The opcodes lifted at each instruction start no one opcode is held for:
    /// ``{address: [opcode, ...]}``.
    #[getter]
    fn opcodes(&self) -> HashMap<u16, Vec<u8>> {
        self.prog.opcodes.iter().cloned().collect()
    }

    /// The bytes stores write whose values are known: ``{address: [value, ...]}``, the entry
    /// byte and the values of every store that may write it, each of known addresses and
    /// values.
    #[getter]
    fn values(&self) -> HashMap<u16, Vec<u8>> {
        self.prog.values.iter().cloned().collect()
    }

    /// Per byte every return of a once-run entry to the host leaves known whatever the data:
    /// ``{address: [value, ...]}``, of immediates and device answers, never a table's.
    #[getter]
    fn exit(&self) -> HashMap<u16, Vec<u8>> {
        self.prog.exit.iter().cloned().collect()
    }

    /// The instruction starts the functions plan, ascending.
    #[getter]
    fn starts(&self) -> Vec<u16> {
        self.prog.starts.clone()
    }

    /// With ``ran``, the instructions lifted as run only because the same instruction of
    /// another copy of their class ran: ``[(pc, copy index)]``, ascending.
    #[getter]
    fn class_run(&self) -> Vec<(u16, u16)> {
        self.prog.class_run.clone()
    }

    /// With ``fold``, every set of copies the fold considered: ``[(entries, rule, nodes,
    /// pair)]``, ``rule`` ``class`` where it is a class, else the first check it failed,
    /// ``nodes`` per merged instruction each copy's start (``None``: one the copy lacks),
    /// ``pair`` with ``pairs`` a pair of them and the check it failed.
    #[getter]
    fn classes(&self) -> Vec<ClassRow> {
        (self.prog.classes.iter())
            .map(|c| {
                let pair = c.pair.map(|(p, r)| (p, r.to_string()));
                (c.entries.clone(), c.rule.to_string(), c.nodes.clone(), pair)
            })
            .collect()
    }

    /// With ``ran``, each instance branch arm taken only as another copy's run took it:
    /// ``[(branch pc, copy index, arm target)]`` of the copy whose own run never took it.
    #[getter]
    fn class_arms(&self) -> Vec<(u16, u16, u16)> {
        self.prog.class_arms.clone()
    }

    /// Runs ``[(lo, hi)]`` (``hi`` exclusive) of the bytes stores with address sets may write.
    #[getter]
    fn written(&self) -> Vec<(u32, u32)> {
        self.prog.written.clone()
    }

    /// Runs ``[(lo, hi)]`` (``hi`` exclusive) of the bytes any store may write: its address
    /// set, else its address interval.
    #[getter]
    fn stored(&self) -> Vec<(u32, u32)> {
        self.prog.stored.clone()
    }

    /// The bytes the lift held constant, ascending: ``held`` as given, or those ``hold``
    /// settled.
    #[getter]
    fn held(&self) -> Vec<u16> {
        self.prog.held.clone()
    }

    /// The stores the lift holds: ``[(pc, lo, hi)]``, the address interval (inclusive) of
    /// each store access of the instruction at ``pc`` (``addr_sets`` its set, if one).
    #[getter]
    fn stores(&self) -> Vec<(u16, u32, u32)> {
        self.prog.stores.clone()
    }

    /// Address sets of data accesses through pointers or with several addresses:
    /// ``{(pc, store): [(lo, hi), ...]}`` runs, ``hi`` exclusive.
    #[getter]
    fn addr_sets(&self) -> HashMap<(u16, bool), Vec<(u32, u32)>> {
        self.prog
            .addr_sets
            .iter()
            .map(|(pc, st, r)| ((*pc, *st), r.clone()))
            .collect()
    }

    /// The words the pointer of each `(zp),Y` access may hold, where a set of them reaches it on
    /// every path: ``{pc: [word, ...]}``.
    #[getter]
    fn ptr_sets(&self) -> HashMap<u16, Vec<u16>> {
        self.prog.ptr_sets.iter().cloned().collect()
    }

    /// The accesses through pointers from the program's data, plain accesses into the data
    /// block: ``{(pc, store): [(lo, hi), ...]}``, its runs (``hi`` exclusive).
    #[getter]
    fn data(&self) -> HashMap<(u16, bool), Vec<(u32, u32)>> {
        (self.prog.data.iter())
            .map(|(pc, st, r)| ((*pc, *st), r.clone()))
            .collect()
    }

    /// Address hulls of the loads through pointers and cell operands while the program's
    /// table loads stay inside their extents, and of their bases (the index registers zero):
    /// ``{pc: (lo, hi, base_lo, base_hi)}``, each the hull over the instruction's loads.
    #[getter]
    fn reach(&self) -> HashMap<u16, (u32, u32, u32, u32)> {
        hulls(&self.prog.reach)
    }

    /// The hulls of ``reach`` that hold on every run: no table load taken to stay inside its
    /// extent.
    #[getter]
    fn proven(&self) -> HashMap<u16, (u32, u32, u32, u32)> {
        hulls(&self.prog.proven)
    }

    /// Every access of no one address: ``{pc: (lo, hi, base_lo, base_hi)}``, its address hull
    /// and its base's (the index registers zero, the pointers' words as their provenance gives
    /// them), each the hull over the instruction's accesses.
    #[getter]
    fn bases(&self) -> HashMap<u16, (u32, u32, u32, u32)> {
        hulls(&self.prog.bases)
    }

    /// Stores from a constant base plus an index the code does not bound: ``{pc: (lo, hi)}``,
    /// the run of data bytes holding the base (``hi`` exclusive) each writes, past which a
    /// write is out of bounds.
    #[getter]
    fn bounded(&self) -> HashMap<u16, (u32, u32)> {
        self.prog
            .bounded
            .iter()
            .map(|&(pc, lo, hi)| (pc, (lo, hi)))
            .collect()
    }

    /// Per instruction start the values ``A``, ``X`` and ``Y`` hold on every run (no table load
    /// taken to stay inside its extent): ``{pc: (a, x, y)}``, each the ascending values as
    /// ``bytes``.
    #[getter]
    fn regs(&self) -> HashMap<u16, [Vec<u8>; 3]> {
        let vals = |b: &[u64; 4]| -> Vec<u8> {
            let b = di_lift::vsa::Bits::from_words(*b);
            b.values().map(|v| v as u8).collect()
        };
        self.prog
            .regs
            .iter()
            .map(|(pc, r)| (*pc, std::array::from_fn(|i| vals(&r[i]))))
            .collect()
    }

    /// Bytes every store into which has an exact address and a bounded value:
    /// ``{address: (lo, hi)}``, the hull of the entry byte and the stored values.
    #[getter]
    fn bounds(&self) -> HashMap<u16, (u8, u8)> {
        self.prog
            .bounds
            .iter()
            .map(|&(a, lo, hi)| (a, (lo, hi)))
            .collect()
    }

    /// The computed transfers whose targets come from the code: ``{pc: [target, ...]}``.
    #[getter]
    fn jumps(&self) -> HashMap<u16, Vec<u16>> {
        self.prog.jumps.iter().cloned().collect()
    }

    /// Entry PCs in request order.
    #[getter]
    fn entries(&self) -> Vec<u16> {
        self.prog.entries.iter().map(|e| e.0).collect()
    }

    #[getter]
    fn backend(&self) -> &'static str {
        if self.interp.load(Ordering::Relaxed) {
            "interp"
        } else {
            "jit"
        }
    }
    #[setter]
    fn set_backend(&self, name: &str) -> PyResult<()> {
        let b = backend_of(name)?;
        self.interp.store(b == Backend::Interp, Ordering::Relaxed);
        Ok(())
    }

    /// Compile the native code now (otherwise on the first ``"jit"`` call): its compile
    /// seconds, or None when there is none (programs counting cycles).
    fn compile(&self, py: Python<'_>) -> Option<f64> {
        py.detach(|| self.exec.jit().map(|j| j.secs))
    }

    /// Guards the interpreter backend has evaluated so far (conditional branches to a deopt).
    #[getter]
    fn guard_evals(&self) -> u64 {
        self.exec.guard_evals()
    }

    /// Deopts so far per PC.
    #[getter]
    fn deopts(&self) -> HashMap<u16, u64> {
        self.state.lock().unwrap().1.clone()
    }

    /// ``run_to_rts`` of entry ``entry`` with ``A = a``: push the return address (``ret``,
    /// else ``$0001``), run until it returns (SP above its start; with ``ret``, at ``ret + 1``
    /// as a host trapping that address sees it), ``max_cycles`` elapse, or a JAM.
    /// ``reg``/``cycles`` set the starting state.
    /// Returns ``{"reg", "pc", "cycles", "halt", "deopt", "log"}``. Without cycle counting
    /// the lifted code runs to its return and ``cycles`` counts only the reference
    /// interpreter's part after a deopt. A banked program's non-volatile devices read and
    /// write a copy of ``mem``; ``reads`` (bytes) replays the volatile reads in order.
    /// ``backend`` overrides :attr:`backend` for this call. With ``irq`` the call enters as
    /// an interrupt: it pushes the PC ``ret + 1``, the status (B clear) and sets I, and returns
    /// by ``RTI`` to that PC. ``nested`` lists the interrupt entries the machine took inside
    /// the call in its order, ``(icount, pos, entry, a, reg, depth)``: entry ``entry`` runs as
    /// an interrupt (as ``irq``, returning to ``ret + 1``) with registers ``reg`` and ``A = a``
    /// at the boundary after ``icount`` instructions of the context it interrupts (``depth``
    /// 0: the call, ``n``: the handler of the last interrupt taken at depth ``n - 1``) have
    /// retired. A call with interrupts runs on the reference interpreter, instruction by
    /// instruction, and its handlers on the lifted program (a handler interrupted in turn
    /// on the reference too). The result's ``boundary`` is None, or the index of the first
    /// interrupt whose boundary was not the machine's: ``reg`` differs from the registers the
    /// interpreter has there or ``pos`` from the volatile accesses it has made (those of the
    /// handlers it ran included), or it never came. A handler that does not return ends the
    /// call with its halt.
    #[pyo3(signature = (mem, entry=0, a=0, reg=None, cycles=0, max_cycles=10_000_000, log=false, synth=false, reads=None, backend=None, ret=None, irq=false, nested=None))]
    #[allow(clippy::too_many_arguments)]
    fn call<'py>(
        &self,
        py: Python<'py>,
        mem: &Bound<'py, PyByteArray>,
        entry: usize,
        a: u8,
        reg: Option<[u8; 16]>,
        cycles: u64,
        max_cycles: u64,
        log: bool,
        synth: bool,
        reads: Option<ReplayArg>,
        backend: Option<&str>,
        ret: Option<u16>,
        irq: bool,
        nested: Option<Vec<NestedArg>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let backend = self.backend_or(backend)?;
        self.entry(entry)?;
        for e in nested.iter().flatten() {
            self.entry(e.2)?;
        }
        let reads: Option<Replay> = reads.map(Into::into);
        let mut cpu = cpu_of(reg, cycles);
        let dev = devices(self.prog.bank.is_some(), mem)?;
        let (o, lg, bad) = with_mem(mem, |m| {
            let mut bus = PyBus::new(m, &self.prog.volatile, log, synth);
            bus.dev = dev;
            bus.replay(&reads);
            bus.pending = interrupts_of(nested);
            let o = self.run(
                &mut bus,
                &mut cpu,
                (entry, a, ret, irq),
                max_cycles,
                backend,
            );
            (o, bus.log, bus.boundary_bad)
        })?;
        let d = result(py, &cpu, o.halt, o.deopt, lg)?;
        d.set_item("boundary", bad)?;
        Ok(d)
    }

    /// ``deity_informant.records.check`` over packed machine records
    /// (:class:`deity_informant.records.Records`, ``docs/records.md``): entry 0 runs once per
    /// record from ``first`` on, from ``mem`` and ``reg``, with A from ``accs`` (0 past its
    /// end), ``port`` (when given) stored to $01 first and the record's device reads replayed;
    /// the machine's RAM is the records' ``origin`` plus each record's changes (``mem`` when
    /// there are none); ``ret`` as :meth:`call`. ``(bad, reg)``: ``[call, *mismatch]`` of the
    /// first record the lift differs from or reaches the halt of, or None, and the lift's
    /// registers after its last call, so the records of one run checked in pieces check as one.
    ///
    /// With ``starts`` (7 bytes per record: entry u16, then a, x, y, sp, p) each record is an
    /// interrupt entered as :meth:`call` with ``irq`` from those registers (``reg`` and ``accs``
    /// are unused; page 1 is not compared, the interrupted code's stack being its own), and
    /// ``nested`` (20 bytes per interrupt taken inside a record: record u32, icount u32, pos
    /// u32, entry u16, a, x, y, sp, p, depth, in record order) lists the entries taken inside
    /// it as :meth:`call`'s ``nested`` does.
    #[pyo3(signature = (mem, reg, records, first, port=None, max_cycles=10_000_000, accs=None, ret=None, starts=None, nested=None))]
    #[allow(clippy::too_many_arguments)]
    fn check<'py>(
        &self,
        py: Python<'py>,
        mem: &Bound<'py, PyByteArray>,
        reg: [u8; 16],
        records: Records<'py>,
        first: usize,
        port: Option<u8>,
        max_cycles: u64,
        accs: Option<Vec<u8>>,
        ret: Option<u16>,
        starts: Option<Vec<u8>>,
        nested: Option<Vec<u8>>,
    ) -> PyResult<(Option<Bound<'py, PyList>>, [u8; 16])> {
        let backend = self.backend_or(None)?;
        let r = records.view()?;
        let starts = starts.as_deref().map(|b| b.as_chunks::<7>().0);
        if starts.is_some_and(|s| s.len() != r.len()) {
            return Err(PyValueError::new_err("one start per record"));
        }
        let mut events = nested
            .as_deref()
            .unwrap_or_default()
            .as_chunks::<20>()
            .0
            .iter();
        let mut event = events.next();
        let entries = starts.into_iter().flatten().map(|s| [s[0], s[1]]);
        let entries = entries.chain(events.clone().map(|e| [e[12], e[13]]));
        for e in entries.chain(event.map(|e| [e[12], e[13]])) {
            self.entry(u16::from_le_bytes(e) as usize)?;
        }
        let banked = self.prog.bank.is_some();
        let origin = <&[u8; 0x10000]>::try_from(records.origin.as_bytes()).ok();
        let mut reg = reg;
        let bad = with_mem(mem, |m| {
            let mut refm = Box::new(*origin.unwrap_or(m));
            for k in 0..first.min(r.len()) {
                for (a, v) in r.delta(k) {
                    refm[a as usize] = v;
                }
            }
            let (mut vals, mut addrs) = (Vec::new(), Vec::new());
            for k in first..r.len() {
                let n = k - first;
                for (a, v) in r.delta(k) {
                    refm[a as usize] = v;
                }
                if let Some(p) = port {
                    m[1] = p;
                }
                let a = accs.as_ref().and_then(|v| v.get(n).copied()).unwrap_or(0);
                vals.clear();
                addrs.clear();
                for (a, v, _) in r.log(k).filter(|e| !e.2) {
                    vals.push(v);
                    addrs.push(a);
                }
                let (entry, a, irq) = match starts {
                    Some(s) => {
                        let s = &s[k];
                        reg = start_reg(&s[2..7]);
                        (u16::from_le_bytes([s[0], s[1]]) as usize, s[2], true)
                    }
                    None => (0, a, false),
                };
                let mut cpu = cpu_of(Some(reg), 0);
                let mut events_of_k = VecDeque::new();
                let dev = banked.then(|| Box::new(*m));
                let mut bus = PyBus::new(m, &self.prog.volatile, true, false);
                bus.dev = dev;
                (bus.reads, bus.read_addrs) = (Some(&vals[..]), Some(&addrs[..]));
                while let Some(e) =
                    event.filter(|e| u32::from_le_bytes([e[0], e[1], e[2], e[3]]) as usize <= k)
                {
                    if u32::from_le_bytes([e[0], e[1], e[2], e[3]]) as usize == k {
                        events_of_k.push_back(Interrupt {
                            icount: u32::from_le_bytes([e[4], e[5], e[6], e[7]]) as u64,
                            pos: u32::from_le_bytes([e[8], e[9], e[10], e[11]]) as u64,
                            entry: u16::from_le_bytes([e[12], e[13]]) as usize,
                            a: e[14],
                            reg: start_reg(&e[14..19]),
                            depth: e[19] as usize,
                        });
                    }
                    event = events.next();
                }
                bus.pending = std::mem::take(&mut events_of_k);
                let o = self.run(
                    &mut bus,
                    &mut cpu,
                    (entry, a, ret, irq),
                    max_cycles,
                    backend,
                );
                let out = bus.log.take().unwrap_or_default();
                if let Some(i) = bus.boundary_bad {
                    return Some((n, Bad::Boundary(("boundary", i))));
                }
                if let Some(bad) = mismatch(
                    &r,
                    k,
                    (o.halt, starts.is_some()),
                    &out,
                    &cpu.reg(),
                    m,
                    &refm,
                ) {
                    return Some((n, bad));
                }
                reg = cpu.reg();
            }
            None
        })?;
        let bad = bad
            .map(|(n, b)| {
                let l = PyList::empty(py);
                l.append(n)?;
                for x in b.into_pyobject(py)?.try_iter()? {
                    l.append(x?)?;
                }
                Ok::<_, PyErr>(l)
            })
            .transpose()?;
        Ok((bad, reg))
    }

    /// A :class:`Session` over ``mem``: repeated ``call``s from one CPU state (``reg``),
    /// cheaper than ``Program.call`` per call. A banked program's devices start as a copy of
    /// ``mem`` and persist across the session's calls.
    #[pyo3(signature = (mem, max_cycles=10_000_000, reg=None, backend=None))]
    fn session(
        slf: &Bound<'_, Self>,
        mem: &Bound<'_, PyByteArray>,
        max_cycles: u64,
        reg: Option<[u8; 16]>,
        backend: Option<&str>,
    ) -> PyResult<Session> {
        let p = slf.get();
        with_mem(mem, |_| ())?;
        Ok(Session {
            prog: slf.clone().unbind(),
            mem: mem.clone().unbind(),
            dev: devices(p.prog.bank.is_some(), mem)?,
            cpu: cpu_of(reg, 0),
            max_cycles,
            backend: p.backend_or(backend)?,
        })
    }

    /// True when every byte the program treats as constant code holds its lifted value in
    /// ``mem``, every closed opcode cell one of its values and every byte whose bound proves a
    /// guard the lift leaves out a value inside it (a host that writes code between calls
    /// checks this or re-lifts).
    fn matches(&self, mem: &Bound<'_, PyByteArray>) -> PyResult<bool> {
        with_mem(mem, |m| self.exec.matches(m))
    }

    /// The program as text.
    fn __str__(&self) -> String {
        self.prog.to_string()
    }
}

impl Program {
    fn backend_or(&self, name: Option<&str>) -> PyResult<Backend> {
        match name {
            Some(b) => backend_of(b),
            None if self.interp.load(Ordering::Relaxed) => Ok(Backend::Interp),
            None => Ok(Backend::Jit),
        }
    }
    fn entry(&self, entry: usize) -> PyResult<()> {
        if entry >= self.prog.entries.len() {
            return Err(PyValueError::new_err("no such entry"));
        }
        Ok(())
    }
    /// ``run_to_rts`` of `entry` with A `a` and return address `ret` over `bus` from `cpu`,
    /// keeping the invalidation and deopts.
    fn run<'a>(
        &'a self,
        bus: &mut PyBus<'a>,
        cpu: &mut Cpu,
        (entry, a, ret, irq): (usize, u8, Option<u16>, bool),
        max_cycles: u64,
        backend: Backend,
    ) -> Outcome {
        bus.now = cpu.cycles;
        let invalid = self.state.lock().unwrap().0;
        let mut run = Runner::new(&self.exec);
        run.backend = backend;
        run.invalid = invalid;
        run.ret = ret;
        run.irq = irq;
        run.precise = !bus.pending.is_empty();
        if !bus.pending.is_empty() {
            bus.nest = Some(Nest {
                exec: Some(&self.exec),
                bank: None,
                clocked: false,
                ret,
                max_cycles,
                backend,
                invalid,
                deopts: HashMap::new(),
                bad: None,
            });
        }
        let mut o = run.call(entry, a, cpu, bus, max_cycles);
        if o.halt == Halt::Sp {
            bus.finish(cpu);
        }
        let mut st = self.state.lock().unwrap();
        st.0 = run.invalid;
        add_deopts(&mut st.1, run.deopts);
        if let Some(nest) = bus.nest.take() {
            st.0 |= nest.invalid;
            add_deopts(&mut st.1, nest.deopts);
            if let (Some(h), Halt::Sp) = (nest.bad, o.halt) {
                o.halt = h;
            }
        }
        o
    }
}

/// ``Program.session``: ``run_to_rts`` calls on one memory and CPU state.
#[pyclass(module = "deity_informant._native")]
pub struct Session {
    prog: Py<Program>,
    mem: Py<PyByteArray>,
    dev: Option<Box<[u8; 0x10000]>>,
    cpu: Cpu,
    max_cycles: u64,
    backend: Backend,
}

#[pymethods]
impl Session {
    /// ``run_to_rts`` of entry ``entry`` with ``A = a``; the halt (``return``, ``cycles``
    /// or ``jam``).
    #[pyo3(signature = (entry=0, a=0))]
    fn call(&mut self, py: Python<'_>, entry: usize, a: u8) -> PyResult<&'static str> {
        let p = self.prog.get();
        p.entry(entry)?;
        let (cpu, dev, mc, b) = (&mut self.cpu, &mut self.dev, self.max_cycles, self.backend);
        let o = with_mem(self.mem.bind(py), |m| {
            let mut bus = PyBus::new(m, &p.prog.volatile, false, false);
            bus.dev = dev.take();
            let o = p.run(&mut bus, cpu, (entry, a, None, false), mc, b);
            *dev = bus.dev;
            o
        })?;
        Ok(halt_name(o.halt))
    }
    /// The registers.
    #[getter]
    fn reg(&self) -> Vec<u8> {
        self.cpu.reg().to_vec()
    }
}

/// The device register file of a banked run: a copy of ``mem``.
fn devices(banked: bool, mem: &Bound<'_, PyByteArray>) -> PyResult<Option<Box<[u8; 0x10000]>>> {
    if !banked {
        return Ok(None);
    }
    with_mem(mem, |d| Some(Box::new(*d)))
}

/// ``run_to_rts`` on the reference interpreter with the same bus as ``Program.call``;
/// ``clocked=False`` gives volatile accesses no cycle, as a program lifted without cycles.
/// ``bank`` (a bank map dict, see ``lift_program``) sees memory through it; ``reads`` as
/// ``Program.call``, ``ret`` and ``irq`` as ``Program.call``; ``written=True`` also gives
/// ``written``, the addresses the run stored to, ascending. With ``bank``, ``dev`` holds the
/// devices' bytes from call to call; without it they start as ``mem``.
/// With ``trace=True``, ``pcs`` lists the instruction addresses in execution order.
#[pyfunction]
#[pyo3(signature = (mem, pc, a=0, reg=None, cycles=0, max_cycles=10_000_000, volatile=vec![], log=false, synth=false, clocked=true, bank=None, reads=None, ret=None, irq=false, nested=None, written=false, dev=None, trace=false))]
#[allow(clippy::too_many_arguments)]
pub fn reference_call<'py>(
    py: Python<'py>,
    mem: &Bound<'py, PyByteArray>,
    pc: u16,
    a: u8,
    reg: Option<[u8; 16]>,
    cycles: u64,
    max_cycles: u64,
    volatile: Vec<(u32, u32)>,
    log: bool,
    synth: bool,
    clocked: bool,
    bank: Option<&Bound<'py, PyDict>>,
    reads: Option<ReplayArg>,
    ret: Option<u16>,
    irq: bool,
    nested: Option<Vec<NestedArg>>,
    written: bool,
    dev: Option<&Bound<'py, PyByteArray>>,
    trace: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let reads: Option<Replay> = reads.map(Into::into);
    let mut cpu = cpu_of(reg, cycles);
    let bank = bank_of(bank)?;
    let held = devices(bank.is_some(), dev.unwrap_or(mem))?;
    let (h, lg, bad, w, held, pcs) = with_mem(mem, |m| {
        let mut bus = PyBus::new(m, &volatile, log, synth);
        bus.now = cycles;
        bus.dev = held;
        bus.replay(&reads);
        bus.trace = trace.then(Vec::new);
        bus.written = written.then(|| vec![false; 0x10000]);
        bus.pending = interrupts_of(nested);
        if !bus.pending.is_empty() {
            bus.nest = Some(Nest {
                exec: None,
                bank: bank.as_ref(),
                clocked,
                ret,
                max_cycles,
                backend: Backend::Interp,
                invalid: false,
                deopts: HashMap::new(),
                bad: None,
            });
        }
        let mut h = reference_run(
            &mut cpu,
            &mut bus,
            bank.as_ref(),
            clocked,
            (pc, a, ret, irq),
            max_cycles,
        );
        if h == Halt::Sp {
            bus.finish(&mut cpu);
        }
        h = bus
            .nest
            .take()
            .and_then(|n| n.bad)
            .filter(|_| h == Halt::Sp)
            .unwrap_or(h);
        let w: Option<Vec<u16>> = bus.written.map(|w| {
            (0..0x10000u32)
                .filter(|&a| w[a as usize])
                .map(|a| a as u16)
                .collect()
        });
        (h, bus.log, bus.boundary_bad, w, bus.dev, bus.trace)
    })?;
    if let (Some(dev), Some(held)) = (dev, held) {
        with_mem(dev, |d| *d = *held)?;
    }
    let d = result(py, &cpu, h, None, lg)?;
    d.set_item("boundary", bad)?;
    d.set_item("written", w)?;
    if let Some(pcs) = pcs {
        d.set_item("pcs", pcs)?;
    }
    Ok(d)
}

/// ``run_to_rts`` of ``pc`` with ``A = a`` and return address ``ret`` (as ``Program.call``)
/// on the reference interpreter over ``bus``.
fn reference_run(
    cpu: &mut Cpu,
    bus: &mut PyBus<'_>,
    bank: Option<&BankMap>,
    clocked: bool,
    (pc, a, ret, irq): (u16, u8, Option<u16>, bool),
    max_cycles: u64,
) -> Halt {
    let start = cpu.r(R::SP);
    cpu.push_frame(bus, ret.unwrap_or(RETURN), irq);
    cpu.set_r(R::A, a);
    cpu.pc = pc;
    let end = cpu.cycles.saturating_add(max_cycles).saturating_add(1);
    let above = start as i32 - 1;
    di_lift::exec::reference(cpu, bus, bank, clocked, above, end, ret)
}

/// ``n`` :func:`reference_call` s of ``pc`` (A 0) on ``mem``, each from the registers the last
/// left (the first from ``reg``) and ``port`` (when given) stored to $01 before it:
/// ``(calls, cycles, halt)``, stopping after the first that does not return.
#[pyfunction]
#[pyo3(signature = (mem, pc, n, reg=None, max_cycles=10_000_000, volatile=vec![], bank=None, port=None))]
#[allow(clippy::too_many_arguments)]
pub fn reference_calls(
    mem: &Bound<'_, PyByteArray>,
    pc: u16,
    n: u64,
    reg: Option<[u8; 16]>,
    max_cycles: u64,
    volatile: Vec<(u32, u32)>,
    bank: Option<&Bound<'_, PyDict>>,
    port: Option<u8>,
) -> PyResult<(u64, u64, &'static str)> {
    let bank = bank_of(bank)?;
    with_mem(mem, |m| {
        let (mut reg, mut cycles) = (reg, 0);
        for i in 1..=n {
            if let Some(p) = port {
                m[1] = p;
            }
            let mut cpu = cpu_of(reg, 0);
            let dev = bank.is_some().then(|| Box::new(*m));
            let mut bus = PyBus::new(m, &volatile, false, false);
            bus.dev = dev;
            let h = reference_run(
                &mut cpu,
                &mut bus,
                bank.as_ref(),
                true,
                (pc, 0, None, false),
                max_cycles,
            );
            (reg, cycles) = (Some(cpu.reg()), cycles + cpu.cycles);
            if h != Halt::Sp {
                return (i, cycles, halt_name(h));
            }
        }
        (n, cycles, "return")
    })
}

#[derive(FromPyObject)]
pub struct Runs {
    ran: Option<Vec<u16>>,
    ran_edges: Vec<(u16, u16)>,
    unreachable: Vec<(u16, u16)>,
    ran_accesses: Vec<(u16, bool, Vec<u16>)>,
    ran_data: Vec<(u16, Vec<u16>)>,
    ran_states: Vec<Vec<(u16, bool, Vec<u16>)>>,
    ran_fetches: Vec<(u16, Vec<u8>)>,
    guarded: Vec<u16>,
    fields: Vec<(u16, u32)>,
    unproven: Vec<u16>,
    proving: Vec<u16>,
}

#[derive(FromPyObject)]
pub struct Host<'py> {
    bank: Option<Bound<'py, PyDict>>,
    entry_sp: Option<u8>,
    loaded: Option<(u32, u32)>,
    free: Vec<(u16, Vec<u8>)>,
    once: bool,
    held: Vec<u16>,
    hold: bool,
    devices: Option<Lowered>,
    holds: Vec<(u32, u32)>,
    known: Vec<(u16, Vec<u8>)>,
    driven: Option<Vec<(u16, Vec<u8>)>>,
    started: bool,
}

#[derive(FromPyObject)]
pub struct Options {
    optimize: bool,
    cycles: bool,
    fold: bool,
    sensitive: Option<Vec<u16>>,
    checked: bool,
}

/// VSA memo for the native calls of one field refinement.
#[pyclass(module = "deity_informant._native")]
pub struct LiftSession(di_lift::LiftSession);

#[pymethods]
impl LiftSession {
    #[new]
    #[pyo3(signature=(*,verify=false))]
    fn new(verify: bool) -> Self {
        Self(di_lift::LiftSession::new(verify))
    }

    /// Cumulative lookup counts, current occupancy and key construction nanoseconds.
    #[getter]
    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let s = self.0.stats();
        let d = PyDict::new(py);
        d.set_item("lifts", s.lifts)?;
        d.set_item("invalidations", s.invalidations)?;
        d.set_item("attempts", s.hits + s.misses)?;
        d.set_item("hits", s.hits)?;
        d.set_item("reused", s.reused)?;
        d.set_item("misses", s.misses)?;
        d.set_item("recomputations", s.recomputations)?;
        d.set_item("evictions", s.evictions)?;
        d.set_item("retained", s.retained)?;
        d.set_item("key_ns", s.key_ns)?;
        Ok(d)
    }
}

/// Lift ``entries`` of the program in ``image`` (the whole address space at entry): ``entries`` as
/// ``[(pc, [(reg, values)])]``, ``volatile`` as ``[(lo, hi)]``, ``facts`` as a dict with
/// ``starts``, ``edges``, ``writes``, ``page1`` and ``heights``; ``optimize=False`` keeps the emitted
/// P-Code; ``cycles=True`` counts cycles; ``entry_sp`` declares the SP every entry is called
/// at (a calling convention: pointer stores are also checked to stay out of the volatile pages,
/// stack checks against the stack's extent); ``sensitive`` the volatile addresses whose reads
/// have effects (a throw-away read reaching none of them is not made);
/// ``loaded`` the ``(lo, hi)`` the program was loaded to, where tables end at the latest;
/// ``fold=True`` lifts copies of one routine as one function of the copy's index; ``free``
/// ``[(addr, values)]`` the variables the host's init leaves, of unknown value (their values
/// over its runs); ``once=True`` runs each entry once from ``image`` (a host's init): a store
/// into code makes cells only of the instructions that may run after it; ``held`` the bytes
/// the host's init stored that hold one value after it, the image's; ``hold=True`` holds
/// besides the bytes of ``free`` of one value on every run no store may write, and both bytes
/// of a pointer pair or neither (``Program.held``); ``devices`` what the
/// volatile addresses answer (``deity_informant.devices.Model.lower``); ``holds``
/// ``[(lo, hi)]`` runs past the program the host holds as data besides those the lift's stores
/// write; ``checked=True`` that the host checks the entries' declared ``A``, ``X`` and ``Y``
/// values before each call (no entry guard); ``known`` ``[(addr, values)]`` the values each
/// of ``free`` may hold that the host's init's lift bounds it to; ``driven``
/// ``[(addr, values)]``, where the host calls the entries in a loop after its init, what init
/// leaves whatever the data (``Program.exit`` of its lift); ``started=True`` that the entries are
/// lifted from start states;
/// ``ran`` the instruction starts the run facts show ran: any other is lifted as a deopt
/// (kind ``unrun``, naming the instruction a path to it leaves); None: every reached one;
/// ``ran_edges`` ``[(from, to)]`` with ``ran`` the transfers the facts record, a branch arm
/// none records a deopt of the same kind, unless ``unreachable`` ``[(from, to)]`` holds it:
/// the code alone rules it out, so its branch goes to the other arm; ``ran_accesses``
/// ``[(pc, store, addresses)]`` with
/// ``ran`` the addresses each access site reached, its proven bound; ``ran_data``
/// ``[(pc, addresses)]`` those the data access of a load through a pointer took, apart from
/// the pointer's bytes; ``ran_states`` those of
/// each start state's own runs, in the order of ``free``'s values; ``ran_fetches``
/// ``[(addr, values)]`` ascending the values the runs fetch of patched code bytes; ``guarded``
/// the store instructions made only inside their table objects, none forwarded into a load;
/// ``fields`` ``[(addr, field)]`` the field of each byte of the fields the translation
/// decides: copies whose cells lie in different fields are no instance class; ``unproven`` the
/// instructions left out of ``ran`` that ran where a class pairs them with one of
/// ``proving``.
/// ``bank`` is a bank map: ``dir``/``data`` port
/// cells, ``mask`` and ``pull`` bits, ``lut`` (configuration per effective port value),
/// ``configs`` (per configuration 256 page kinds: 0 RAM, 1 ROM, 2 I/O) and ``rom``.
/// ``capture=True`` stores pre-layout graphs in ``Program.discovery`` for parity tests.
/// ``session`` retains equal VSA solves across field changes within a lift.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature=(image,entries,volatile,facts,runs,host,options,*,capture=false,session=None))]
pub fn lift_program(
    image: &Bound<'_, PyBytes>,
    entries: Vec<PyEntry>,
    volatile: Vec<(u32, u32)>,
    facts: Option<&Bound<'_, PyDict>>,
    runs: Runs,
    host: Host<'_>,
    options: Options,
    capture: bool,
    session: Option<&mut LiftSession>,
) -> PyResult<Program> {
    let py = image.py();
    let img = self::image(image.as_bytes())?;
    let es = self::entries(entries);
    let f = self::facts(facts)?;
    let bank = bank_of(host.bank.as_ref())?;
    let opts = Opts {
        ran: runs.ran,
        ran_edges: runs.ran_edges,
        unreachable: runs.unreachable,
        ran_accesses: runs.ran_accesses,
        ran_data: runs.ran_data,
        ran_states: runs.ran_states,
        ran_fetches: runs.ran_fetches,
        guarded: runs.guarded,
        fields: runs.fields,
        unproven: runs.unproven,
        proving: runs.proving,
        entry_sp: host.entry_sp,
        loaded: host.loaded,
        free: host.free,
        once: host.once,
        held: host.held,
        hold: host.hold,
        devices: devices_of(host.devices)?,
        holds: host.holds,
        known: host.known,
        driven: host.driven,
        started: host.started,
        optimize: options.optimize,
        cycles: options.cycles,
        fold: options.fold,
        sensitive: options.sensitive,
        checked: options.checked,
    };
    let mut records = Vec::new();
    let mut program = Program::new(py.detach(|| {
        let checkpoints = capture.then_some(&mut records);
        if let Some(session) = session {
            session.0.lift(
                Job {
                    img,
                    entries: es,
                    volatile,
                    facts: f,
                },
                bank,
                opts,
                checkpoints,
            )
        } else {
            di_lift::lift_observed(&img, &es, &volatile, &f, opts, bank.as_ref(), checkpoints)
        }
    }));
    program.discovery = records;
    Ok(program)
}

/// A lowered device model: per canonical register `(canon, latch, ones, live, ctrl, cmask,
/// sets)` (`ctrl` -1: none; `sets` 32-byte bitmaps), and `(addr, canon)` per described address.
type Lowered = (
    Vec<(u16, u8, u8, u8, i32, u8, Vec<Vec<u8>>)>,
    Vec<(u16, u16)>,
);

fn devices_of(d: Option<Lowered>) -> PyResult<di_lift::dev::Devices> {
    let mut out = di_lift::dev::Devices::default();
    let Some((regs, addrs)) = d else {
        return Ok(out);
    };
    for (c, latch, ones, live, ctrl, cmask, sets) in regs {
        let sets = sets
            .iter()
            .map(|b| {
                let b: &[u8; 32] = (b.as_slice().try_into())
                    .map_err(|_| PyValueError::new_err("a set is 32 bytes"))?;
                Ok(di_lift::vsa::Bits::from_bitmap(b))
            })
            .collect::<PyResult<Vec<_>>>()?;
        let ctrl = u16::try_from(ctrl).ok();
        if ctrl.is_some() && sets.len() > 1 && sets.len() != 1 << cmask.count_ones() {
            return Err(PyValueError::new_err(format!(
                "register {c:#06x} has {} sets for control bits {cmask:#04x}",
                sets.len()
            )));
        }
        let reg = di_lift::dev::Reg {
            latch,
            ones,
            live,
            ctrl,
            cmask,
            sets,
        };
        out.regs.insert(c, reg);
    }
    if let Some((a, c)) = addrs.iter().find(|(_, c)| !out.regs.contains_key(c)) {
        return Err(PyValueError::new_err(format!(
            "address {a:#06x} names register {c:#06x}, which is not described"
        )));
    }
    out.canon.extend(addrs);
    Ok(out)
}

/// Lift ``[(image, entries, volatile, facts)]`` in parallel (rayon), with a progress bar on
/// stderr unless ``progress`` is false.
#[pyfunction]
#[pyo3(signature = (jobs, progress=true, optimize=true, cycles=false))]
pub fn lift_many(
    py: Python<'_>,
    jobs: Vec<PyJob<'_>>,
    progress: bool,
    optimize: bool,
    cycles: bool,
) -> PyResult<Vec<Program>> {
    let jobs: Vec<Job> = jobs
        .into_iter()
        .map(|(img, e, v, f)| {
            Ok(Job {
                img: image(&img)?,
                entries: entries(e),
                volatile: v,
                facts: facts(f.as_ref())?,
            })
        })
        .collect::<PyResult<_>>()?;
    let bar = if progress {
        ProgressBar::new(jobs.len() as u64)
    } else {
        ProgressBar::hidden()
    };
    bar.set_style(
        ProgressStyle::with_template("lift {bar:40} {pos}/{len} [{elapsed}<{eta}, {per_sec}]")
            .unwrap(),
    );
    let opts = Opts {
        optimize,
        cycles,
        ..Opts::default()
    };
    let progs = py.detach(|| di_lift::lift_many(&jobs, opts, || bar.inc(1)));
    bar.finish();
    Ok(progs.into_iter().map(Program::new).collect())
}
