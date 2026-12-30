"""Wire format of the machine call records read by Program.check."""

from struct import pack

from deity_informant import records


def test_empty_run():
    origin = bytes(65536)
    packed = records.pack(origin, [])
    assert packed == (origin, b"", b"", b"", b"", b"", b"")
    assert not records.unpack(packed)
    assert records.first_call(packed) == 0


def test_streamed_records_keep_the_initial_ram_and_cumulative_offsets():
    ram = bytearray(65536)
    reg = [0] * 16
    reg[8] = 1

    def run():
        ram[0xFFFF] = 5
        row = {"phase": "call", "halt": "return", "reg": reg, "ram": ram, "log": []}
        yield {**row, "phase": "init", "log": [(0xC001, 3, True)]}
        yield row
        ram[0] = 6
        ram[0xFFFF] = 7
        yield {**row, "halt": "cycles", "log": iter([(0xC003, 4, False)])}

    packed = records.pack(ram, run())
    assert packed.origin == bytes(65536)
    assert packed.log == bytes.fromhex("01 c0 03 01 03 c0 04 00")
    assert packed.log_end == pack("<3Q", 1, 1, 2)
    assert packed.delta_end == pack("<3Q", 1, 1, 3)
    assert packed.idx == pack("<3H", 0xFFFF, 0, 0xFFFF)
    assert packed.vals == bytes([5, 6, 7])
    assert records.first_call(packed) == 1
    rows = records.unpack(packed)
    assert rows[0]["ram"] == rows[1]["ram"] == bytes(65535) + b"\x05"
    assert not rows[1]["log"]
    assert rows[2]["ram"] == bytes(ram)
    assert rows[2]["reg"] == reg


def test_interrupt_layouts():
    start = [0x1234, 1, 2, 3, 4, 5]
    assert records.starts(iter([start])) == pack("<H5B", *start)
    nested = [256, 257, 258, *start, 6]
    assert records.nested(iter([nested])) == pack("<3IH6B", *nested)
