# Credarium

Research-memory graph for long-running AI-assisted research: **claims** with
precise scope and status, **evidence** linked to reports, and **decisions**
with explicit continue/pivot/stop triggers — connected by `supports`,
`refutes`, `requires`, `insufficient` ("related but does not yet establish"),
`informs`, `motivates`, and `supersedes` edges.

Inspired by the Prove2Me DAG used in Claude's FLT formalization: the graph is
the shared external state agents read and write, so work survives context
resets and hypotheses can be overturned cleanly.

## Properties

- **Single file, stdlib only** — `credarium.py`, Python ≥ 3.9, no deps.
- **Journal-authoritative** — `journal.jsonl` is the source of truth;
  `graph.jsonl` is a deterministically rewritten snapshot. `crdm check` is
  strictly read-only and audits journal/snapshot alignment without rewriting
  files; read/export queries replay any committed journal entries in memory
  (without mutating disk) when the snapshot lags; OS-level locks die with the
  process. `crdm rebuild` repairs partial tails and regenerates the snapshot
  from the journal — it refuses to run on a missing/empty/gapped/rolled-back
  journal (even when a snapshot tail line is damaged) and always writes
  numbered, fsynced backups first. Format version 2 stores require explicit
  `crdm upgrade` from legacy format version 1 stores before writing v2-only
  features.
- **Three-scale views & reversible folding** — `crdm map` (top-level claims,
  transitive blocker counts, and global decision outline) → `crdm view`
  (urgency/recency-sorted frontier strictly within `--max-chars`, with
  one-line fallback on oversized entries) → `crdm focus ID [--hops 2]`
  (multi-hop local expansion). `crdm fold ID` / `--unfold` collapses settled
  subgraphs while projecting cross-boundary `requires` and guaranteeing
  automatic bleed-through in `crdm view` / `crdm map` (including cross-area
  `--area` filters) if new refutations or stale bases hit the folded branch.
- **Scope-preserving consolidation** — `crdm consolidate` defaults to
  `--dry-run`, previewing source vs. target `scope`, multi-basis resolution
  preservation, `why`-length overflow checks (refusing silent truncation), and
  `requires`-cycle detection before `--apply`.
- **Fast/slow artifact verification & RO-Crate 1.2 export** — recording local
  evidence captures `sha256`, `size`, and `mtime_ns`; daily `view`/`check`
  only do lightweight `stat` checks while `crdm check --artifacts` and
  `crdm check --deep` verify full SHA-256 digests and flag missing local paths
  (synthetic demo stores skip unbaselined fictional paths unless `--artifacts`
  is explicitly passed). `crdm export rocrate --license <URI-or-notice>` (or
  `crdm init --license ...`) emits RO-Crate 1.2 JSON-LD at the project root
  (`ro-crate-metadata.json`, re-verifying transactional consistency under
  concurrent commits and preserving independently authored project metadata)
  or stages a transactionally consistent standalone crate into `--out DIR`
  with an explicit `crdm:managedFiles` manifest and target lock (refusing
  gapped journals, alias/evidence collisions, symlink escapes, concurrent
  cross-project races, recipient-modified exports, or deleting unrelated user
  files), hashing actual delivered files and recording per-evidence historical
  digests separately from the tool's MIT license.
- **Manual status, checked consistency** — `verdict`/`inquiry` are human/agent
  judgment; `crdm check` reports errors (unsupported `supported`, refuted
  premises, stale refs to superseded nodes, stale `resolved.by` / decision
  bases, requires-cycles) and warnings without silently rewriting state.
- **Revisions preserved** — content fields can only change via `supersede`;
  old nodes keep their edges and `check` flags every reference that still
  needs review. `insufficient` edges are first-class and always require a
  `why` describing the gap.
- **Offline HTML** — `crdm render` produces a self-contained interactive
  `graph.html` (pinned vis-network 9.1.9, sha256
  `f53f833d…a2e5`, vendored in `vendor/`). No CDN unless `--cdn` is passed
  explicitly.

## Quickstart

Install the `credarium` (`crdm`) CLI — both commands are equivalent. Using an
isolated CLI tool installer (`uv tool` or `pipx`) keeps `crdm` available across
projects without colliding with per-project `uv sync` virtual environments (on
offline/HPC machines without internet access, add `--no-build-isolation`; you
can also invoke `python /path/to/credarium.py` directly):

```bash
git clone https://github.com/SiriusJoyce/credarium.git
uv tool install -e ./credarium
# alternatives:
#   pipx install -e ./credarium
#   pip install --no-build-isolation -e ./credarium   # offline / HPC friendly

cd my-research-project
crdm init --areas gate,robustness
crdm add claim --title "reconstruction gate works" \
    --statement "autoencoder reconstruction error achieves OOD AUC > 0.85 on held-out fault families" \
    --scope "held-out fault families" --area gate
crdm add evidence --title "pilot run" \
    --kind experiment --result "AUC 0.81 across 3 seeds" \
    --link reports/pilot.md --limits "3 seeds only, no baseline comparison"
crdm link E-001 insufficient C-001 \
    --why "no baseline comparison yet"
crdm view
crdm render --open
```

`init` also writes/appends a guarded contract block into `AGENTS.md` so agents
know the rules (pass `--no-agents-md` to skip). Add local transient/backup
files to your repository `.gitignore`:

```gitignore
.credarium/lock
.credarium/.export-in-progress.json
.credarium/graph.html
.credarium/graph.online.html
.credarium/*.bak
.credarium/*.bak.*
*.crdm-rollback-backup-*/
```

See `SKILL.md` for the full data model and agent contract, and
`examples/synthetic-sensor/` for a worked (fully fictional) example including a
5-minute two-session handoff benchmark demo:

```bash
python examples/synthetic-sensor/handoff_demo.py
```

## Layout

```
credarium.py                   the whole tool
pyproject.toml                 PEP 621 package & `credarium` / `crdm` CLI entry points
vendor/vis-network.min.js      pinned render dependency (sha256-verified)
templates/graph.html           render template
LICENSE                        MIT license for credarium
THIRD_PARTY_LICENSES.md        license notices for bundled vendor assets
SKILL.md                       agent-installable contract
references/                    model/CLI reference and storage recovery guide
tests/                         unittest suite
examples/synthetic-sensor/     fictional example & 5-minute handoff demo
.github/workflows/ci.yml       cross-platform CI test & packaging checks
```

## Current Limitations

- Single-writer history: sequential `C-###/E-###/D-###` ids assume one writer
  at a time; multi-machine concurrent writes are not supported (OS-level lock
  serializes on one machine and is released on process death; merging
  journals is out of scope).
- Statuses are manual. `check` reports inconsistencies; nothing auto-cascades.
- `est_tokens` is an estimate (CJK=1/codepoint, else ~4 chars/token); the hard
  budget is `--max-chars`.

## Tests

```bash
python -m unittest discover -s tests -v
```
