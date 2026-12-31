"""Integer MLIR operations shared by both lowering paths."""

BIN = {
    "INT_ADD": "addi",
    "INT_SUB": "subi",
    "INT_AND": "andi",
    "INT_OR": "ori",
    "INT_XOR": "xori",
    "INT_MULT": "muli",
}
SHIFT = {"INT_LEFT": "shli", "INT_RIGHT": "shrui"}
CMP = {"INT_EQUAL": "eq", "INT_NOTEQUAL": "ne", "INT_LESS": "ult", "INT_LESSEQUAL": "ule"}


def ty(size):
    """The MLIR integer type of ``size`` bytes."""
    return f"i{8 * size}"
