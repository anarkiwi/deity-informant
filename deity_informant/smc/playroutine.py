"""Synthetic play entries for state analysis. Only ungated SID data registers are written."""

from dataclasses import dataclass
from random import Random


@dataclass(frozen=True)
class Case:
    """An :func:`.asm.assemble` input and the play calls following one init."""

    name: str
    source: str
    features: tuple[str, ...]
    plays: int
    origin: int = 0x1000


def _case(name, features, step=1, register=0, bias=0):
    """Advance a timer and accumulate its value in each voice's byte."""
    init = ["init: LDA #0", "STA tick"]
    play = ["play: LDA tick", "CLC", f"ADC #{step}", "AND #7", "STA tick"]
    data = ["tick: .byte 0"]
    voice, helpers = [], []
    if "operand" in features:
        play.append("STA mask+1")
    if "array" in features:
        init += ["LDX #2", "clear: TXA", f"EOR #{bias}", "STA state,X", "DEX", "BPL clear"]
        data.append("state: .byte 0,0,0")
        read = ["LDA state,X"]
        write = "STA state,X"
        if "pointer" in features:
            for half in ("lo", "hi"):
                values = ",".join(f"{half}(state+{i})" for i in range(3))
                data.append(f"ptr{half}: .byte {values}")
            bind = ["LDA ptrlo,X", "STA $FB", "LDA ptrhi,X", "STA $FC"]
            if "helpers" in features:
                helpers += ["bind:", *bind, "RTS"]
                voice.append("JSR bind")
            else:
                voice += bind
            read = ["LDY #0", "LDA ($FB),Y"]
            if "alias" not in features:
                write = "STA ($FB),Y"
        update = [*read, "CLC", "ADC tick", write]
        if "operand" in features:
            update.append("mask: EOR #0")
        if "offsets" in features:
            data.append("offsets: .byte " + ("14,7,0" if "reverse" in features else "0,7,14"))
            update.append("LDY offsets,X")
        if "helpers" in features:
            helpers += ["update:", *update, "RTS"]
            voice.append("JSR update")
        else:
            voice += update
    index = ",Y" if "offsets" in features else ""
    voice.append(f"STA ${0xD400 + register:04X}{index}")
    if "helpers" in features:
        for x in (2, 1, 0):
            play += [f"LDX #{x}", *voice]
    elif "array" in features:
        play += ["LDX #2", "voice:", *voice, "DEX", "BPL voice"]
    else:
        play += voice
    source = "\n".join([*init, "RTS", *play, "RTS", *helpers, *data, "end:", ""])
    return Case(name, source, features, 16)


PROGRESSION = ("timer", "array", "offsets", "reverse", "pointer", "helpers", "operand", "alias")


def cases(seed=0, rounds=0):
    """A fixed progression followed by rounds seeded feature combinations."""
    if rounds < 0:
        raise ValueError("rounds must be nonnegative")
    features = ()
    for stage in PROGRESSION:
        features += (stage,)
        if stage == "helpers":
            features += ("multi_result",)
        yield _case(stage, features)
    rng = Random(seed)
    for i in range(rounds):
        features = ("timer", "array", "offsets")
        if rng.getrandbits(1):
            features += ("reverse",)
        if rng.getrandbits(1):
            features += ("pointer",)
            if rng.getrandbits(1):
                features += ("alias",)
        if rng.getrandbits(1):
            features += ("helpers", "multi_result")
        if rng.getrandbits(1):
            features += ("operand",)
        yield _case(
            f"random_{seed}_{i}",
            features,
            rng.randrange(1, 8, 2),
            rng.choice((0, 1, 2, 3, 5, 6)),
            rng.randrange(256),
        )
