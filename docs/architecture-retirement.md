# Consumer migration and retirement

DI can finish switching its own imports before the ecosystem is ready to retire an upstream. Track **direct cutover**, **clean installation** and **ecosystem retirement** separately. The three existing repositories remain read-only throughout the [migration](architecture.md). Retain historical releases for pinned clients and reproducibility. Archiving a repository or changing its publication settings is a separate owner decision.

## Consumer inventory

The table records public consumers found in the owner's default-branch manifests during the study. Versions identify the audited snapshots. Refresh the list before removal. Code search can miss generated code, private users, mirrors, plugins, vendored sources, indirect dependencies and unindexed branches. Maintain a separate owner-side list for private consumers.

| Release wave | Consumer | Old dependency surface | Migration and check |
| --- | --- | --- | --- |
| 1 | Jennings 0.58.0 | Python runtime requires cloudchaymber. Its Rust CPU uses generated semantics even though the core manifest lists no dependencies. | Move generator, opcode source, assembler, compatibility VM and flow imports to the 6502 provider and analysis. Regenerate and compare all opcode effects. Verify the base decoder installs without Jennings to avoid a dependency cycle. |
| 2 | vagrant-moses 0.69.0 | cloudchaymber in monitor, CPU and development extras, awhbitahl in freerun and development | Update CPU and VM adapters, then the evidence adapter. Compare bank transitions, callbacks, traces and snapshots for each extra. |
| 2 | dejennings 0.14.0 | cloudchaymber runtime | Use 6502 decoding, analysis control flow, frontier and target resolution. Round-trip disassembly and compare unresolved targets. Keep the disassembler out of the semantics package. |
| 2 | stairclymer 0.1.3 | cloudchaymber runtime | Compare instruction effects and equivalence tests against the replacement semantics. |
| 2 | pysidtracker 0.80.1, pydmcsid 0.6.0, pysoundmonitor 0.11.0, unitracker-grammar 0.23.0, unitracker-player 0.32.0 | cloudchaymber runtime | Inventory actual imports per product. Migrate each to its smallest provider set. Run the product's parser, player or round-trip fixtures on clean wheels. |
| 2 | pygoattracker 0.15.0, pymusicassembler 0.17.0, pydefmon 0.18.0 | First two require cloudchaymber at runtime. All use awhbitahl for development. pydefmon uses cloudchaymber for development. | Replace test and coverage imports as well as runtime ones. Compare decoded bytes and evidence-derived expectations. |
| 2 | undefmon, undubcrt | Requirements pin cloudchaymber 0.21.0 and 0.19.0 respectively. | Freeze their actual pinned behavior before upgrading. Use their own regression inputs. |
| 3 | jennings-handler 0.51.0 | All three at runtime plus optional DI reference integration | Migrate disassembly, evidence sources, peripheral and coverage reporting, layout and explanation APIs. Compare CLI output and explanation witnesses. |
| 3 | levytayshun 0.3.2 | DI, awhbitahl and cloudchaymber. Its development pin is DI 0.95.3. | Port the device and frame host, trace and coverage adapters. Explicitly migrate from its pinned C API before updating trap expectations. |
| 4 | gravity-inversion | Exact pins including DI 0.101.0, cloudchaymber 0.24.0, awhbitahl 0.20.1 and darc-cyty 0.13.2 | Update the complete compatible pin set at once. Exercise state gathering, certification, synthesis, table declarations, new C ABI, device replay and metadata. |

Apply the actual dependency order within a wave. Re-evaluate the graph after publishing each provider. A package that still needs a missing upstream feature stays on its previous working pins. Keep current clients of a retired API on tested release lines until their adapters pass.

## Additional work outside the DI dependency closure

The first DI cutover does not replace every product in these upstreams. For each of the following, port the named implementation and tests, or record that all consumers have retired the feature.

* Cloudchaymber's SLEIGH definitions, opcode classification, instruction timings and VM compatibility belong in the CPU provider. Move frontier, unconstrained replay, operand resolution, bit rules that are independent of CPU roles and graph APIs into analysis. Static assembly and disassembly tools remain with their respective owners.
* Preserve awhbitahl coverage data, plugin entry points, evidence source tracing, cost reports and free-running adapters for supported clients. Put optional tooling behind explicit extras. Keep the default evidence import free of coverage hooks. Keep machine-specific drivers with their machine adapter.
* Preserve darc-cyty's declaration, explanation, typed data and display APIs for reporting clients. Resolve hardware register roles in the host adapter. Keep generic partitioning independent of device names.

## Check each release

1. Capture the consumer commit, resolved Python and Rust dependency versions, installed extras and generated-source provenance. Search source, examples, workflows, build scripts and manifests. Audit both distribution names and Python/Rust identifiers, including the aliases `di-sem`, `di-flow` and `di-pcode`.
2. Port imports, serialization and generator inputs in a consumer branch. Keep a reference environment with the old wheels. Test the candidate in a new environment built only from the proposed release set. Avoid editable sibling checkouts and aliases that make a retired module importable.
3. Compare public output, failure behavior and coverage with the reference. Rebuild generated artifacts. Run both isolated and integration tests, including development extras. Install from wheels and source distributions using the supported toolchain. Inspect package metadata as well as reachable code.
4. Record the candidate version, baseline and candidate results, reverse dependencies and rollback version. Release the consumer only after its providers are available. Re-run the aggregate dependency audit on the final locked environment.

Useful commands from each checkout follow. Classify source hits separately from historical documentation and migration fixtures. An empty direct search cannot certify the transitive graph.

```bash
git grep -nEi 'cloudchaymber|awhbitahl|darc[-_]cyty|di-(sem|flow|pcode)' -- \
  '*.py' '*.rs' '*.toml' '*.lock' '*.yml' '*.yaml' '*.sh' '*requirements*.txt' 'Dockerfile*'
python -m pip check
python -m pip inspect
python3 /usr/local/lib/agent-guards/agent_cache.py -- cargo tree --locked --workspace --all-features
python3 /usr/local/lib/agent-guards/agent_cache.py -- cargo tree --locked --workspace --duplicates
```

Apply Cargo checks to Rust workspaces. Inspect the actual package sources in Cargo.lock and the wheel build logs. For each supported runtime test that importing a legacy name fails in a clean candidate environment and that running the candidate still succeeds. Check the scripts that regenerate the opcode templates as well as the compiled binary.

## Retirement criteria

* Direct cutover requires no production imports or direct dependency declarations in DI. Keep old comparison drivers in an isolated reference environment. Replace the old side of `tools/compare_ranges.py` with recorded normalized expectations before removing the final imports.
* Clean installation requires no old package in DI's installed dependency graph, including optional supported configurations and build dependencies. Jennings and dejennings both currently pull in cloudchaymber. Upgrading only DI's three direct requirements cannot meet this gate.
* Ecosystem retirement requires zero remaining supported consumers for that particular provider, including tests, extras, generators and private products. Verify old serialized artifacts through explicit readers and preserve the source-revision manifest. Retire darc-cyty and awhbitahl independently when consumers are ready. Recheck both of their release lines before declaring cloudchaymber unused.
* If a release regresses a client, restore the compatible pin set and keep its status open. Do not unpublish old wheels, rewrite tags or replace the upstream packages with import shims.
