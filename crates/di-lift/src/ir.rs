//! Lifted-program IR: functions of basic blocks of P-Code ops over di-pcode varnodes.

use di_pcode::{binop, Opc, Space, Vn};
use fixedbitset::FixedBitSet;

/// Exit threshold: the entry returns once `SP >= E` (2 bytes).
pub const E: u16 = 16;
/// Cycles since the entry started, at the start of the next unaccounted instruction (4 bytes).
pub const CY: u16 = 17;
/// The file's carry registers (`FCARRY..NREG`): indices computed transfers switch on past
/// their register's write in another function ([`crate::carry`]), never machine state.
pub const FCARRY: usize = 18;
pub const NFCARRY: usize = 8;
/// Register varnodes: the `lift()` file (0-15), `E`, `CY` and the file's carry registers; a
/// function's promoted stack slots follow (`NREG + i` holds the byte `i` below its entry SP).
pub const NREG: usize = FCARRY + NFCARRY;
/// Registers of the 16-entry file no 6502 template uses: an instance function's copy index
/// and the exit it left by ([`crate::inst`]), never handed back to the machine.
pub const KREG: usize = 4;
pub const XREG: usize = 5;
/// Registers of the file no 6502 template uses: the operand bytes a computed `JSR` hands its
/// dispatch function ([`crate::func::Ctl::CallOp`]) and the return address a call hands a
/// continuation function and takes back from it ([`Function::cont`]), never handed back to the
/// machine.
pub const OPLO: usize = 6;
pub const OPHI: usize = 7;
/// Bit mask of the registers below [`NREG`].
pub const ALL_REGS: u32 = (1 << NREG) - 1;

/// A register varnode.
pub const fn reg(i: u16, size: u8) -> Vn {
    Vn::raw(Space::Reg, i, size)
}
/// A one-byte `lift()` register.
pub const fn r1(i: usize) -> Vn {
    reg(i as u16, 1)
}
/// A temporary.
pub const fn tmp(i: u16, size: u8) -> Vn {
    Vn::raw(Space::Unique, i, size)
}
/// A constant.
pub fn k(v: u32, size: u8) -> Vn {
    let m = mask(size as u32);
    assert!(v & m <= 0xffff, "constant out of range");
    Vn::raw(Space::Const, (v & m) as u16, size)
}
/// The cycle register.
pub const fn cy() -> Vn {
    reg(CY, 4)
}

/// All-ones mask of `size` bytes.
pub const fn mask(size: u32) -> u32 {
    if size >= 4 {
        !0
    } else {
        (1u32 << (8 * size)) - 1
    }
}

/// `CALLOTHER` operations.
pub mod other {
    /// `deopt(pc)`: leave the lifted program for the reference interpreter at `pc` with the
    /// current registers.
    pub const DEOPT: u32 = 0;
    /// `codechk(addr, value)`: 1 when `addr` is a code byte the program treats as constant and
    /// `value` differs from it.
    pub const CODECHK: u32 = 1;
    /// `objchk(p, j)`: 1 when the pointer `p` lies outside object `j`
    /// ([`super::Program::objects`]).
    pub const OBJCHK: u32 = 2;
    pub const NAMES: [&str; 3] = ["deopt", "codechk", "objchk"];
}

/// `aux` of a value op emitted for an instruction at which the decimal flag may be set: its
/// arithmetic is not fused into wider operations.
pub const DECIMAL: u32 = 1;

/// `LOAD`/`STORE` flags in `aux`. A `LOAD` whose output (or a `STORE` whose value) has `n > 1`
/// bytes accesses the `n` consecutive bytes at the address, least significant first; such an
/// access is plain (`aux` 0) and never wraps past $FFFF.
pub mod mem {
    /// The address may be volatile: kept verbatim and in order, at the instruction's cycle.
    pub const VOLATILE: u32 = 1;
    /// A push or pull of the hardware stack.
    pub const STACK: u32 = 2;
    /// RAM under a bank window, bypassing any device there (the bus's `ram_*`).
    pub const RAM: u32 = 4;
    /// A read of the bank map's ROM image.
    pub const ROM: u32 = 8;
    /// Resolved per address in the bank configuration held in bits 8-15.
    pub const BANK: u32 = 16;
    /// A device in a bank's I/O window.
    pub const IO: u32 = 32;
    /// An access the memory map bounds ([`crate::Opts::overrun_zero`]): where its address
    /// lies outside the object ([`obj`], bits 16-31) a load reads 0 and a store does nothing.
    pub const ZERO: u32 = 64;
    /// A store made only where its address lies inside its table object ([`crate::Opts::guarded`]):
    /// a later load of its address reads memory, whether the store was made or not.
    pub const GUARD: u32 = 128;
    /// The configuration of a [`BANK`] access.
    pub const fn config(aux: u32) -> u8 {
        (aux >> 8) as u8
    }
    /// The flags of an access reading 0 or storing nothing outside object `obj` ([`ZERO`]).
    pub const fn zero(obj: u16) -> u32 {
        ZERO | (obj as u32) << 16
    }
    /// The object of a [`ZERO`] access.
    pub const fn obj(aux: u32) -> u16 {
        (aux >> 16) as u16
    }
}

/// An instruction start of the memory map's accesses, its objects' runs `[lo, hi]`, the
/// hull `(lo, hi)` of its addresses and, with [`crate::Opts::overrun_last`], per run the first
/// byte of its last entry and the entry size ([`Program::overruns`]).
pub type Overrun = (u16, Vec<(u32, u32)>, (u32, u32), Vec<(u32, u32)>);

/// One lifted op: `out = opc(ins[0], ins[1])`; `aux` is the target block (`BRANCH`,
/// `CBRANCH`), target table (`BRANCHIND`), function (`CALL`), operation (`CALLOTHER`) or
/// access flags (`LOAD`, `STORE`); `pc` is the instruction it was emitted for (0 for one the
/// optimizer made) and `why` what a deopt or `BRANCHIND` stands for ([`crate::why`]: 0 none,
/// else one plus an index into [`Function::exits`]), provenance only: ops compare equal
/// whatever their `pc` and `why`.
#[derive(Clone, Copy, Debug)]
pub struct LOp {
    pub opc: Opc,
    pub out: Vn,
    pub ins: [Vn; 2],
    pub aux: u32,
    pub pc: u16,
    pub why: u32,
    /// The plan node emitting the op, numbered in its function's emission order (0: none).
    pub node: u32,
}

impl PartialEq for LOp {
    fn eq(&self, o: &Self) -> bool {
        (self.opc, self.out, self.ins, self.aux) == (o.opc, o.out, o.ins, o.aux)
    }
}

impl Eq for LOp {}

impl LOp {
    pub fn new(opc: Opc, out: Vn, a: Vn, b: Vn, aux: u32) -> Self {
        LOp {
            opc,
            out,
            ins: [a, b],
            aux,
            pc: 0,
            why: 0,
            node: 0,
        }
    }
    /// Number of used inputs: the opcode's, plus a throw-away read's predicate.
    pub fn arity(&self) -> usize {
        self.opc.arity() + (self.opc == Opc::Load && !self.ins[1].is_none()) as usize
    }
    /// The used inputs.
    pub fn inputs(&self) -> &[Vn] {
        &self.ins[..self.arity()]
    }
    /// Ends a block (a `CALL` is followed by the `BRANCH` to its return block).
    pub fn is_term(&self) -> bool {
        matches!(self.opc, Opc::Branch | Opc::BranchInd | Opc::Return) || self.is_deopt()
    }
    pub fn is_deopt(&self) -> bool {
        self.opc == Opc::CallOther && self.aux == other::DEOPT
    }
    pub fn volatile(&self) -> bool {
        matches!(self.opc, Opc::Load | Opc::Store) && self.aux & mem::VOLATILE != 0
    }
    /// A memory access the optimizer may forward and remember: not volatile, not a ROM
    /// read or device, not resolved per configuration at run time, not one reading 0 or
    /// storing nothing outside its object, not a guarded store.
    pub fn plain(&self) -> bool {
        self.aux & (mem::VOLATILE | mem::ROM | mem::BANK | mem::IO | mem::ZERO | mem::GUARD) == 0
    }
    /// Has an effect beyond writing `out`.
    pub fn effectful(&self) -> bool {
        match self.opc {
            Opc::Store | Opc::Branch | Opc::CBranch | Opc::BranchInd | Opc::Call | Opc::Return => {
                true
            }
            Opc::Load => self.volatile(),
            Opc::CallOther => self.aux == other::DEOPT,
            _ => false,
        }
    }
}

/// `opc(a, b)` over inputs masked to their sizes, into `size` bytes; `size0` is input 0's.
pub fn fold(opc: Opc, a: u32, b: u32, size: u32, size0: u32) -> u32 {
    let m = mask(size);
    match opc {
        Opc::Copy | Opc::IntZext => a & m,
        o => binop(o, a, b, mask(size0)) & m,
    }
}

/// Evaluate a value op over known inputs.
pub fn eval(op: &LOp, a: u32, b: u32) -> u32 {
    fold(op.opc, a, b, op.out.size(), op.ins[0].size())
}

/// A basic block: ops ending in a terminator (`CBRANCH` falls through to the next op).
#[derive(Clone, Debug, Default)]
pub struct Block {
    /// A side exit's continuation: the block that runs in place of its deopt, whose
    /// liveness in the emitted code the deopt inherits when cycles are not counted.
    pub resume: Option<u32>,
    /// The registers (bits below `NREG`) the emitted continuation of a side exit reads,
    /// replacing `resume` once optimization starts.
    pub resume_live: Option<u32>,
    /// The block the instruction a before-instruction side exit deopts to starts at: the
    /// reference re-executes the instruction, so what that block reads is handed over too.
    pub replay: Option<u32>,
    /// The address of the instruction the block starts at (the deopt PC of a cycle-budget
    /// check).
    pub pc: u16,

    /// Upper bound on the cycles the block accounts.
    pub maxcyc: u32,
    /// Starts with a cycle-budget and stack-depth check (after an instruction that sets SP).
    pub check: bool,
    /// Transfers into the block's instruction that the code makes and no run took
    /// ([`crate::analysis::Graph::joins`]): the machine code joins there, so an extended basic
    /// block ends before it.
    pub unrun_in: u32,
    pub ops: Vec<LOp>,
}

impl Block {
    /// Successor blocks of the terminator and any `CBRANCH`es.
    pub fn succs<'a>(&'a self, tables: &'a [Vec<(u16, u32)>]) -> impl Iterator<Item = u32> + 'a {
        self.ops.iter().flat_map(move |op| {
            let (one, many): (Option<u32>, &[(u16, u32)]) = match op.opc {
                Opc::Branch | Opc::CBranch => (Some(op.aux), &[]),
                Opc::BranchInd => (None, &tables[op.aux as usize]),
                _ => (None, &[]),
            };
            one.into_iter().chain(many.iter().map(|&(_, b)| b))
        })
    }
    /// The block after a `CALL` terminator.
    pub fn call_return(&self) -> Option<u32> {
        let n = self.ops.len();
        (n >= 2 && self.ops[n - 2].opc == Opc::Call).then(|| self.ops[n - 1].aux)
    }
}

/// A function: block 0 is the entry.
#[derive(Clone, Debug, Default)]
pub struct Function {
    pub pc: u16,
    /// Exits the program on its entry's return (an entry) rather than returning to a caller.
    pub top: bool,
    pub blocks: Vec<Block>,
    /// `BRANCHIND` tables: `(address, block)` sorted by address; an address not in the table
    /// deopts there.
    pub tables: Vec<Vec<(u16, u32)>>,
    /// The tables (by index) holding every address their jump may take: its targets come
    /// from the code ([`crate::dispatch`]), so the deopt is never taken.
    pub closed: FixedBitSet,
    pub ntemps: u32,
    /// Promoted stack slots (registers `NREG..NREG + nslots`).
    pub nslots: u32,
    /// Carry registers (`NREG + nslots..`): the indices its computed transfers switch on past
    /// the write of their register ([`crate::carry`]); never machine state.
    pub ncarries: u32,
    /// Lane registers (after the carry registers): one bit each of a stack slot that packs
    /// single-bit values ([`crate::lanes`]); never stack bytes.
    pub nlanes: u32,
    /// The slot indices whose stack bytes the function keeps in slot registers (the bytes of
    /// the others stay in memory).
    pub slotted: FixedBitSet,
    /// In a call-graph cycle: checks its own stack depth at entry.
    pub recursive: bool,
    /// A continuation function: the slot index of the low byte of its return address, which
    /// it holds with the high byte in the next slot (the two bytes above its entry SP), handed
    /// in and back in [`OPLO`]/[`OPHI`] ([`crate::func::Ctl::Call`]).
    pub cont: Option<u32>,
    /// Carry chains fused into wide operations.
    pub chains: Vec<crate::wide::Chain>,
    /// An instance function ([`crate::inst`]): the entries of the copies it merges, by index.
    pub copies: Vec<u16>,
    /// Per merged instruction of an instance function, each copy's instruction start (0: a copy
    /// without it).
    pub copy_pcs: Vec<Vec<u16>>,
    /// The guards and transfers its deopts and `BRANCHIND`s stand for ([`crate::why`]).
    pub whys: Vec<crate::why::Why>,
    /// In an instance function, each branch arm taken only as another copy's run took it:
    /// `(branch pc, copy index, arm target)` of the copy whose own run never took it.
    pub class_arms: Vec<(u16, u16, u16)>,
    /// Per tag ([`LOp::why`] less one), the indices into `whys` of what it stands for.
    pub exits: Vec<Vec<u32>>,
    /// The registers (bits below [`NREG`]) a call of it may write, through its own calls
    /// ([`crate::opt::summarize`]); None: every one.
    pub maydef: Option<u32>,
    /// With run facts, the call sites (calls and tail calls) the program without them has of
    /// the function: a site in code no run reached still makes it a procedure. 0 otherwise.
    pub sites: u32,
}

impl Function {
    /// Registers including promoted stack slots, carries and lanes.
    pub fn nregs(&self) -> usize {
        NREG + (self.nslots + self.ncarries + self.nlanes) as usize
    }
    /// The first lane register.
    pub fn lane0(&self) -> u32 {
        NREG as u32 + self.nslots + self.ncarries
    }
    /// The lane registers.
    pub fn lanes(&self) -> std::ops::Range<u32> {
        self.lane0()..self.lane0() + self.nlanes
    }
}

/// A varnode's space and offset as one key.
pub fn key(v: Vn) -> u32 {
    (v.space() as u32) << 16 | v.off()
}

/// Counts describing a lift.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Stats {
    /// Instruction variants lifted (summed over functions).
    pub insns: usize,
    /// Template ops of those instructions: the raw per-instruction P-Code.
    pub raw_ops: usize,
    /// Ops as emitted: the program's full semantics (cycles, stack, control, guards) before
    /// optimization.
    pub emitted_ops: usize,
    /// Ops after optimization.
    pub ops: usize,
    pub blocks: usize,
    /// Code bytes read from memory at run time (written by the program).
    pub cells: usize,
    /// Of which opcode bytes.
    pub opcode_cells: usize,
    /// Code bytes the program treats as constant.
    pub code_bytes: usize,
    /// Stores checked against constant code.
    pub code_guards: usize,
    /// `CALL`s emitted (one per `JSR` node).
    pub calls: usize,
    /// Instance functions ([`crate::inst`]) and the copies they merge.
    pub instances: usize,
    pub instance_copies: usize,
    /// Only pushes and pulls reach page 1, given the page-1 guards: stack traffic is removed.
    pub stack_private: bool,
    /// Accesses checked at run time not to reach page 1.
    pub stack_guards: usize,
    /// Checks on zero-page pointer high bytes: entries and stores.
    pub ptr_guards: usize,
    /// Checks keeping pointers in their objects ([`crate::objects`]).
    pub obj_guards: usize,
    /// Checks keeping a pointer access out of page 1 and the volatile pages.
    pub zone_guards: usize,
    /// Accesses that reached page 1 in the facts or cannot be checked (each keeps the stack
    /// in memory).
    pub page1_sites: usize,
    /// Pushes and pulls lifted as stack-slot registers.
    pub slot_ops: usize,
    /// Pushes and pulls left as memory accesses after optimization.
    pub stack_ops: usize,
    /// Instruction starts the facts saw that the lift did not reach.
    pub unreached: usize,
    /// Plan nodes whose stack height relative to their function's entry is unknown.
    pub unknown_heights: usize,
    /// Functions in a call-graph cycle.
    pub recursive: usize,
    /// Plan nodes beyond the first per instruction start (one per further stack height).
    pub split_nodes: usize,
    /// Dispatches on SP after SP-setting instructions.
    pub sp_dispatch: usize,
    /// Entries specialized to (and guarded on) the SP they were called at.
    pub sp_guards: usize,
    /// Dispatches on the bank configuration (entries, after port writes and `CALL`s).
    pub bank_dispatch: usize,
    /// Stack bytes outermost functions push that stay in memory rather than in slots.
    pub kept_bytes: usize,
    /// Blocks spending the iteration budget (without cycles): loop heads, recursive entries.
    pub budget_checks: usize,
    /// Multi-byte carry chains recognized in the optimized code (fused or not).
    pub chains: usize,
    /// Of which fused into wide operations.
    pub fused_chains: usize,
}

/// A pointer load's address hull and its base's (the index registers zero): `(pc, lo, hi,
/// base lo, base hi)`, inclusive.
pub type Reach = (u16, u32, u32, u32, u32);

/// An address set: `(pc, store, [(lo, hi)])` runs, `hi` exclusive.
pub type AddrSet = (u16, bool, Vec<(u32, u32)>);

/// A lifted program: functions plus what the executor needs to check and leave it.
#[derive(Clone, Debug, Default)]
pub struct Program {
    pub functions: Vec<Function>,
    /// `(pc, function)` per requested entry.
    pub entries: Vec<(u16, u32)>,
    /// Constant code bytes `(addr, value)`.
    pub code: Vec<(u16, u8)>,
    /// Opcode cells whose every value is one of their variants `(addr, values)`: no store
    /// the lift contains writes them another.
    pub sets: Vec<(u16, Vec<u8>)>,
    /// Bytes outside page 1 every store that may write has an exact address and a bounded
    /// value: `(addr, lo, hi)`, the hull of its entry byte and the stored values.
    pub bounds: Vec<(u16, u8, u8)>,
    /// Bytes stores write whose values are known `(addr, values)`: the entry byte and the
    /// values of the stores that may write it, each of known addresses and values.
    pub values: Vec<(u16, Vec<u8>)>,
    /// Per byte a once-run entry's every return to the host leaves known whatever the data, its
    /// values (*Init*).
    pub exit: Vec<(u16, Vec<u8>)>,
    /// Bytes `(addr, lo, hi)` whose bound on every run (the hull of their entry byte and the
    /// values stores write) proves an index guard the lift leaves out: each holds a value in
    /// it whenever the lifted code runs.
    pub kept: Vec<(u16, u8, u8)>,
    /// Address sets of data accesses through pointers or with several addresses, as
    /// `(pc, store, [(lo, hi)])` runs (`hi` exclusive).
    pub addr_sets: Vec<AddrSet>,
    /// Per `(zp),Y` access whose pointer holds a set of words on every path, the words.
    pub ptr_sets: Vec<(u16, Vec<u16>)>,
    /// The pointer objects `[lo, hi]` the `objchk` checks name ([`crate::objects`]), each with
    /// the instruction starts of the loads it serves.
    pub objects: Vec<(u16, u16, Vec<u16>)>,
    /// The pointer definitions of the accesses and where they reach ([`crate::pdefs`]).
    pub pdefs: crate::pdefs::PDefs,
    /// Per object of several runs (a data block, [`crate::objects`]), its runs `[lo, hi)`.
    pub parts: Vec<(u16, Vec<(u32, u32)>)>,
    /// Per object of a pointer's check after its definition, the block it checks the pointer
    /// plus `lo` in with `k` bytes past it: `(object, (block, lo, k))` ([`crate::objects`]).
    pub slack: Vec<(u16, (u16, u16, u16))>,
    /// The accesses `(pc, store, runs)` through pointers from the program's data: plain
    /// accesses into the runs `[lo, hi)` of the data block they lie in, their address sets.
    pub data: Vec<AddrSet>,
    /// Address hulls of the loads through pointers and cell operands while the program's
    /// table loads stay inside their extents ([`Reach`], one per load of the instruction).
    pub reach: Vec<Reach>,
    /// The hulls of `reach` that hold on every run.
    pub proven: Vec<Reach>,
    /// Every access of no one address: its address hull and its base's, the index registers
    /// zero, as the pointers' provenance gives them ([`crate::objects`], *Machine model*).
    pub bases: Vec<Reach>,
    /// The instruction starts of the accesses the memory map checks before them.
    pub machine: Vec<u16>,
    /// Per planned instruction start of the memory map's accesses (every copy's of an instance
    /// function), ascending: the runs `[lo, hi]` of the objects they are checked against and
    /// the hull `(lo, hi)` of the addresses they may take ([`crate::Opts::overrun_zero`]).
    pub overruns: Vec<Overrun>,
    /// With [`crate::Opts::overrun_last`], per object its runs' last entries ascending: the
    /// run's last byte, the first byte of its last entry and the entry size (else empty).
    pub last: Vec<Vec<(u32, u32, u32)>>,
    /// With [`crate::Opts::overrun_last`], per indexed load its table `(pc, lo, hi, entry
    /// size)`, bytes inclusive, ascending ([`crate::tables`]).
    pub owned: Vec<(u16, u32, u32, u32)>,
    /// With [`crate::Opts::overrun_last`] in entries from start states, per access through a pointer
    /// cell its region `(pc, lo, hi)`, bytes inclusive, ascending ([`crate::pcells`]).
    pub regions: Vec<(u16, u32, u32)>,
    /// Per pointer access with no region, why ([`crate::pcells`]), ascending.
    pub region_notes: Vec<(u16, String)>,
    /// Per instruction start whose pointer accesses are all exact ([`crate::pcells`]), its
    /// least and greatest base `(pc, lo, hi)`, ascending.
    pub exact: Vec<(u16, u32, u32)>,
    /// Per pointer pair one access reads through, all its accesses in one region: its low
    /// byte, region `[lo, hi]`, the stores of its high byte (instruction start, its low
    /// byte's mate, kind, the kind's operands) and its accesses (instruction start, exact,
    /// the high byte's definitions reaching it, `None` the entry's) ([`crate::pcells`]).
    pub ptr_cells: Vec<PtrCell>,
    /// Per instruction start the values `A`, `X` and `Y` hold on every run (bit `v` for
    /// `v`), ascending by start.
    pub regs: Vec<(u16, [[u64; 4]; 3])>,
    /// Stores from a constant base plus an index the code does not bound, `(pc, lo, hi)`: each
    /// writes the run `[lo, hi)` of data bytes holding its base, and past it is out of bounds.
    pub bounded: Vec<(u16, u32, u32)>,
    /// Volatile ranges `[lo, hi)`.
    pub volatile: Vec<(u32, u32)>,
    /// Runs `[lo, hi)` of the bytes stores with address sets may write.
    pub written: Vec<(u32, u32)>,
    /// Runs `[lo, hi)` of the bytes any store may write ([`crate::analysis::stored`]).
    pub stored: Vec<(u32, u32)>,
    /// The bytes the lift held constant ([`crate::Opts::held`], as [`crate::Opts::hold`]
    /// settled them), ascending.
    pub held: Vec<u16>,
    /// The stores the lift holds, `(pc, lo, hi)`: the address interval (inclusive) of each
    /// store access of the instruction at `pc` (an address set's in `addr_sets`), ascending.
    pub stores: Vec<(u16, u32, u32)>,
    /// The instruction starts the functions plan (every copy's of an instance function),
    /// ascending.
    pub starts: Vec<u16>,
    /// `CALL` pushes no return address; a deopt writes those of the active frames.
    pub elide_ret: bool,
    /// Cycles are counted (`CY`, cycle-budget checks, volatile accesses at their cycle).
    pub cycles: bool,
    /// The bank map memory is seen through (none: flat).
    pub bank: Option<crate::bank::BankMap>,
    /// Carry chains per function: fused, then those left byte-wise.
    pub chains: Vec<(u32, crate::wide::Chain)>,
    /// Induction variables of the discovered program's loops.
    pub induction: Vec<crate::scev::Induction>,
    /// Computed transfers whose targets come from the code, ascending.
    pub jumps: Vec<(u16, Vec<u16>)>,
    /// With [`crate::Opts::ran`], the instructions lifted as run only because the same
    /// instruction of another copy of their class ran: `(pc, copy index)`, ascending.
    pub class_run: Vec<(u16, u16)>,
    /// With [`crate::Opts::ran`], every function's [`Function::class_arms`], ascending.
    pub class_arms: Vec<(u16, u16, u16)>,
    /// With [`crate::Opts::ran`], the code bytes of instructions cut off as never run that
    /// stay the program's constant code, ascending.
    pub unran: Vec<u16>,
    pub stats: Stats,
}

impl std::fmt::Display for Program {
    fn fmt(&self, w: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let vn = |v: Vn| -> String {
            match v.space() {
                _ if v.is_none() => "-".into(),
                Space::Const => format!("#{:x}", v.off()),
                Space::Reg => match v.off() {
                    0 => "A".into(),
                    1 => "X".into(),
                    2 => "Y".into(),
                    3 => "SP".into(),
                    i @ 8..=14 => ["C", "Z", "I", "D", "B", "V", "N"][i as usize - 8].into(),
                    16 => "E".into(),
                    17 => "CY".into(),
                    i if i >= NREG as u32 => format!("s{}", i - NREG as u32),
                    i => format!("r{i}"),
                },
                Space::Unique => format!("t{}:{}", v.off(), v.size()),
                Space::Ram => format!("m{:x}", v.off()),
            }
        };
        for (fi, f) in self.functions.iter().enumerate() {
            writeln!(
                w,
                "fn {fi} @{:04x}{}",
                f.pc,
                if f.top { " (entry)" } else { "" }
            )?;
            for (bi, b) in f.blocks.iter().enumerate() {
                writeln!(w, "  b{bi} @{:04x}:", b.pc)?;
                for op in &b.ops {
                    let ins: Vec<String> = op.inputs().iter().map(|&v| vn(v)).collect();
                    let name = if op.opc == Opc::CallOther {
                        other::NAMES[op.aux as usize]
                    } else {
                        op.opc.name()
                    };
                    let aux = match op.opc {
                        Opc::Branch | Opc::CBranch => format!(" ->b{}", op.aux),
                        Opc::BranchInd => format!(" {:x?}", f.tables[op.aux as usize]),
                        Opc::Call => format!(" fn{}", op.aux),
                        Opc::Load | Opc::Store if op.aux & mem::VOLATILE != 0 => " volatile".into(),
                        Opc::Load | Opc::Store if op.aux & mem::ROM != 0 => " rom".into(),
                        Opc::Load | Opc::Store if op.aux & mem::RAM != 0 => " ram".into(),
                        Opc::Load | Opc::Store if op.aux & mem::BANK != 0 => {
                            format!(" bank{}", mem::config(op.aux))
                        }
                        _ => String::new(),
                    };
                    let aux = match op.opc {
                        Opc::Load | Opc::Store if op.aux & mem::ZERO != 0 => {
                            format!("{aux} zero{}", mem::obj(op.aux))
                        }
                        _ => aux,
                    };
                    let aux = match op.opc {
                        Opc::Store if op.aux & mem::GUARD != 0 => format!("{aux} guard"),
                        _ => aux,
                    };
                    let out = if op.out.is_none() {
                        String::new()
                    } else {
                        format!("{} = ", vn(op.out))
                    };
                    writeln!(w, "    {out}{name} {}{aux}", ins.join(", "))?;
                }
            }
        }
        Ok(())
    }
}

/// A pointer pair as [`Program::ptr_cells`] lists it: its low byte, region `(lo, hi)`, the
/// stores of its high byte `(pc, low byte's mate, kind, operands)`, the stores of its low byte
/// `(pc, high byte's mate)`, its accesses, its other reads `(pc, low byte's defs, high byte's
/// defs)` and the low and high byte's defs reaching the returns out of the program.
pub type PtrCell = (
    u16,
    (u32, u32),
    Vec<(u16, Option<u16>, String, Vec<u32>)>,
    Vec<(u16, Option<u16>)>,
    Vec<PtrAccess>,
    Vec<PtrRead>,
    (Vec<Option<u16>>, Vec<Option<u16>>),
);

/// A read of a pointer pair's bytes: its pc and the definitions of its low and high byte.
pub type PtrRead = (u16, Vec<Option<u16>>, Vec<Option<u16>>);

/// An access through a pointer pair: its pc, whether exact, the definitions of its low and
/// high byte reaching it (`None`: the entry's), whether a word init leaves is a base, and its
/// least and greatest index.
pub type PtrAccess = (
    u16,
    bool,
    Vec<Option<u16>>,
    Vec<Option<u16>>,
    bool,
    (u8, u8),
);
