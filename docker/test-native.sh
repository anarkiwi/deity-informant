#!/bin/bash
set -euo pipefail

exhaustive=(tests/test_decimal*.py tests/test_steps.py tests/test_cgen.py)
case "$1" in
  exhaustive) selection=("${exhaustive[@]}") ;;
  other) selection=(tests "${exhaustive[@]/#/--ignore=}") ;;
  *) exit 2 ;;
esac

options=()
if [[ $PYTHON_VERSION == 3.12.* ]]; then
  export COVERAGE_FILE="/reports/coverage.$1"
  options=(--cov=deity_informant --cov=tools --cov-report=)
fi
exec pytest -n auto --dist=worksteal --fixture-required -q --durations=10 \
  --deselect=tests/test_pcode2mlir.py::test_slice_matches_reference_and_shrinks \
  "${options[@]}" "${selection[@]}"
