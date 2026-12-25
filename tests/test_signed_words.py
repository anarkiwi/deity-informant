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


TOTAL = """
if ((int8_t)d <= -1) { hi[i] = hi[i] - 1; }
w = (((uint16_t)hi[i] << 8) | lo[i]) + d;
lo[i] = w;
hi[i] = w >> 8;
"""


def _total(src):
    code = "typedef signed char int8_t; typedef unsigned short uint16_t;"
    body = c_parser.CParser().parse(code + "void update(void) {" + src + "}").ext[-1].body
    types = {"d": "uint8_t", "w": "uint16_t"}
    got = printer._signed_words(body.block_items, lambda: "total", types, {"lo", "hi"})
    return CGenerator().visit(c_ast.Compound(got))


@pytest.mark.parametrize(
    "src",
    [
        TOTAL,
        TOTAL.replace(
            "(((uint16_t)hi[i] << 8) | lo[i]) + d", "d + (lo[i] | ((uint16_t)hi[i] << 8))"
        ),
    ],
)
def test_signed_word_total(src, tmp_path):
    """A sign step before a word sum of the bytes is the sum of the sign-extended delta."""
    body = _total(src)
    assert "if" not in body and "(int8_t) d" in body, body
    source = f"""
#include <stdint.h>
int main(void) {{
  uint8_t lo[1], hi[1], i = 0;
  for (unsigned v = 0; v < 65536; v++) {{
    for (unsigned d = 0; d < 256; d++) {{
      uint16_t w;
      hi[0] = v >> 8;
      lo[0] = v;
      {body}
      if ((uint16_t)(lo[0] | hi[0] << 8) != (uint16_t)(v + (d < 128 ? d : d - 256))) return 1;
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
        TOTAL.replace("w >> 8", "w >> 7"),
        TOTAL.replace("lo[i] = w", "lo[i] = d"),
        TOTAL.replace(" <= -1", " <= 0"),
        TOTAL.replace("hi[i] << 8", "hi[j] << 8"),
        TOTAL.replace("+ d", "+ e"),
        TOTAL.replace("+ d", "- d"),
    ],
)
def test_other_totals_remain(src):
    """A sign step whose word, delta or stores differ stays."""
    assert "if" in _total(src)
