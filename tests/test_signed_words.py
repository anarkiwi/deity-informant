"""Recover split-word updates from the sign adjustment and low-byte carry."""

import subprocess

import pytest
from pycparser import c_ast, c_parser
from pycparser.c_generator import CGenerator

from deity_informant.cgen import printer

STEP = """
if ((int8_t)d <= -1) { hi[i] = hi[i] - 1; }
v = d + lo[i];
lo[i] = v;
if (v < d) { hi[i] = hi[i] + 1; }
"""


def _rewrite(src, arrays=("lo", "hi"), result="uint8_t"):
    code = "typedef signed char int8_t; void update(void) {" + src + "}"
    body = c_parser.CParser().parse(code).ext[-1].body.block_items
    types = {"d": "uint8_t", "v": result}
    got = printer._signed_words(body, lambda: "total", types, set(arrays))
    return CGenerator().visit(c_ast.Compound(got)), types


@pytest.mark.parametrize("index", ["i", "i / 7"])
def test_signed_byte_update(index, tmp_path):
    body, types = _rewrite("if (i) {" + STEP.replace("[i]", f"[{index}]") + "}")
    assert types["total"] == "uint16_t" and "total >> 8" in body
    source = f"""
#include <stdint.h>
int main(void) {{
  uint8_t lo[8], hi[8], v, i = 7;
  for (unsigned w = 0; w < 65536; w++) {{
    for (unsigned d = 0; d < 256; d++) {{
      hi[{index}] = w >> 8;
      lo[{index}] = w;
      uint16_t total;
      {body}
      uint16_t expected = w + (d < 128 ? d : d - 256);
      if (lo[{index}] != (uint8_t) expected || hi[{index}] != expected >> 8 ||
          v != lo[{index}]) return 1;
    }}
  }}
  return 0;
}}
"""
    exe = tmp_path / "word"
    subprocess.run(["gcc", "-x", "c", "-", "-o", exe], input=source, text=True, check=True)
    subprocess.run([exe], check=True)


@pytest.mark.parametrize(
    "src",
    [
        STEP.replace("v < d", "v <= d"),
        STEP.replace("hi[i] +", "lo[i] +"),
        STEP.replace("hi[i]", "hi[j]"),
        STEP.replace("lo[i]", "hi[i]"),
        STEP.replace("[i]", "[v]"),
        STEP.replace(" <= -1", " <= 0"),
        STEP.replace("lo[i] = v", "lo[i] = d"),
        STEP.replace("v = d", "v = g()"),
        STEP.replace("v = d", "use(d); v = d"),
    ],
)
def test_other_updates_remain(src):
    assert "total" not in _rewrite(src)[1]


def test_require_known_storage_and_byte_sum():
    assert "total" not in _rewrite(STEP, arrays=("hi",))[1]
    assert "total" not in _rewrite(STEP, result="uint16_t")[1]
