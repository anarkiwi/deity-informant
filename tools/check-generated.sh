#!/usr/bin/env bash
# Compare the same translation calls against the PR base and working tree.
set -euo pipefail
root="$PWD"
mkdir -p "$root/build"
out=$(mktemp -d "$root/build/identity.XXXXXX")
mkdir "$out/base"
git archive "$1" deity_informant tools tests pyproject.toml | tar -x -C "$out/base"
cp deity_informant/_native*.so "$out/base/deity_informant/"
cd "$out/base"
for tree in "$out/base" "$root"; do
    target="$out/$(basename "$tree")-output"
    CGENREF_DUMP="$target" CGENREF_BY_TEST=1 PYTHONPATH="$tree:$out/base/tools" \
        pytest -q -p cgenref tests/test_options.py tests/test_cgen.py::test_split_units_replay_each_state \
        tests/test_cgen.py::test_cursor_stepped_by_a_modelled_read_replays
    files=("$target"/*.c)
    test -s "${files[0]}"
done
diff -ru --exclude='*.json' "$out/base-output" "$out/$(basename "$root")-output"
