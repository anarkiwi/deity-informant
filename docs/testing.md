# Testing

## Running

For C replay tests, install the [C toolchain](cgen.md) and make `irbridge-read` available on `PATH` to the standalone compiler.

```bash
pip install -e ".[dev,disasm,quality]" -r docker/provider-requirements.txt
black --check deity_informant/ tests/ tools/ && pylint deity_informant/ tools/*.py tools/lab/
cargo fmt --all --check && cargo clippy --workspace --all-targets -- -D warnings && cargo test --workspace
deity-informant emit-sleigh
maturin develop --profile dev-release   # the coverage gate measures the native build
pytest tests/ -n auto --dist=worksteal --cov=deity_informant --cov=tools --cov-fail-under=85
```

`tools/doclinks.py` (`tests/test_doclinks.py`) resolves every `[text](target)` in `docs/` and
`README.md`: the file, and the `#anchor` against the target's own headings.

The AY, SNDH and Vectrex tests download the files pinned in `fixtures.toml` through
[pyfixturecache](https://github.com/anarkiwi/pyfixturecache) to `.fixturecache/` and skip where
they cannot. `--fixture-required`, which CI passes, fails them instead.

## Guards

Every test runs under two guards, so a lift that runs away fails in seconds with its stacks
rather than holding a worker and the host's memory:

- **Time**: `pytest-timeout` (`[tool.pytest.ini_options]` in `pyproject.toml`) fails a test
  after 30 s with `timeout_method = "thread"`, which dumps every thread's stack. A test that
  legitimately needs longer carries `@pytest.mark.timeout(n)`; `--timeout 0` disables the guard
  for a run. The thread method ends the process, so a native lift stops too; under xdist a test
  that timed out shows as a crashed worker naming it, and run alone it prints the stacks.
  Lifts parallelise over the host's cores, so a test's time scales with them: an override is
  measured on a runner of CI's size (`taskset -c 0-3 pytest -n 4`).
- **Memory**: `tests/conftest.py` sets each test process's `RLIMIT_DATA` to its share of the
  host's RAM among the xdist workers, at most 4 GiB. `RLIMIT_DATA` counts the writable memory a
  process maps but not what it only reserves (thread arenas, JIT pools), so it bounds the heap
  where `RLIMIT_AS` would trip on reservations. A Python allocation over the limit raises
  `MemoryError`; a native one aborts the worker, which xdist reports and replaces.
  `DI_TEST_HEAP=<bytes>` overrides it (`0`: no limit).

A worker xdist reports as crashed has hit one of the two. `tools/heapwatch.py` tells them
apart: `HEAPWATCH=DIR pytest -p heapwatch` (with `tools/` on `PYTHONPATH`) records each
worker's `VmData` after every test, and `python tools/heapwatch.py DIR` ranks the tests by the
heap they leave behind; a flat profile points at the time guard, and `--durations` at the test.

For local runs, `python tools/testimages.py` provisions Docker images before the test timeouts
start.

## Layout

`tests/test_layout_check.py` holds the rules of the [layout check](layout-check.md) and a C
program that breaks each. `tests/test_layout_targets.py` runs it on each target. A case that
breaks the rule today is a strict expected failure with its failing addresses, so it errors
once the lift keeps that layout.

## Boundaries and dependencies

CI runs these in the image of `docker/native.Dockerfile`; each fails on a violation.

| Check | Command | Fails when |
|---|---|---|
| Distribution table | `tests/test_distributions.py` | [distribution boundaries](architecture.md#distribution-boundaries) omit a provider or disagree with a direct family dependency or its extras |
| Imports | `lint-imports` (`[tool.importlinter]`) | the installed package imports `tools`, `tests`, the modules of `tools/lab` or the stoneburner search engine |
| Private modules | `tests/test_boundaries.py` | the package imports a module or name of a sibling package that starts with an underscore |
| Dependencies | `deptry deity_informant` (`[tool.deptry]`) | an import has no declared dependency, comes from a development dependency or from one only installed by another package, or a dependency is unused |
| Extras | `tools/bare_imports.py`, the `bare` stage | a module fails to import where the wheel is installed alone, unless `[tool.boundaries.extras]` names it under the extra it needs; or a module named there imports without its extra |
| Manifests | `git ls-files \| python tools/manifests.py` | a manifest pins a family package with `==`, lacks a Dependabot entry, duplicates a family crate, locks a Rust tag outside its Python range, or `pyproject.toml` and `Cargo.toml` state different versions |

`dejennings` is exempt from the unused-dependency rule (`[tool.deptry.per_rule_ignores]`): the
CLI loads it by name when a disassembling command runs.

## Continuous integration

CI builds one locked release wheel using the CPython stable ABI. Both Python versions
install it outside the checkout in `docker/native.Dockerfile`. A local build of that
Dockerfile builds its own wheel by default. To use a wheel already in `wheels/`, pass
`--build-arg WHEELS=provided`.

`docker/test-native.sh` runs two complementary selections on each interpreter. The
`exhaustive` group covers decimal arithmetic, loop steps and C generation. The
`other` group discovers the rest of the suite, including new files. Only the
Frama-C slicing cases need a host Docker daemon. CI runs those separately with
the same extension. The required `ci` job checks both coverage files from Python
3.12 and combines their execution data before enforcing the coverage threshold.
Use the durations in each test log when reviewing the split.

## Inner loop

Build the native extension with the `dev-release` profile (`Cargo.toml`): optimized like
`release` but without LTO, in many codegen units and incrementally, so a rebuild after an edit
compiles only what changed, across cores. `release` (fat LTO, one codegen unit) is for the
published wheels.

```bash
maturin develop --profile dev-release
```

Run the one test being worked on, under a wall-clock bound:

```bash
timeout 30 pytest tests/test_cgen.py -k name -x -q
```

A test that is slow is profiled, not waited on:

```bash
sudo -n env "PATH=$PATH" py-spy dump --pid N    # N: the pytest (or xdist worker) process
```

`py-spy dump --native` adds the Rust frames of `deity_informant._native`.

The full suite (`pytest tests/ -n auto --dist=worksteal`) is for before a push.

## Generated-output identity

Pull request CI runs `tools/check-generated.sh` with `cgenref` to compare generated C and headers for the same translation calls using the candidate native extension on both sides.

`tools/cgenref.py` checks a change preserves the generated C: for a wheel it records every
`cgen.translate` the cgen tests make (named by a digest of its arguments; `--tests` names the
test files) and diffs the `.c`, `.h` and `info` against a reference made from another wheel:

```bash
python tools/cgenref.py check main.whl out/ref
python tools/cgenref.py check new.whl out/new --ref out/ref
```

`tools/liftref.py` checks a change preserves the lift itself: run under pytest as a plugin, it
writes every program `lift_program` and `lift_many` return (their public attributes as JSON,
named by a digest of the call's arguments) and diffs two such dumps, one per build:

```bash
python tools/liftref.py gen out/ref tests     # on the reference build
python tools/liftref.py gen out/new tests     # on the changed build
python tools/liftref.py diff out/ref out/new
```
