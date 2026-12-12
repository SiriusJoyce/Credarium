# Credarium

Credarium is a local CLI for tracking research claims, evidence,
and decisions across sessions.

**Yesterday's evidence was revised. Which decisions need another
look, and why?**

Credarium records the relationships behind a decision and flags
references that become stale when its supporting evidence changes.
Researchers and AI agents can inspect prior claims and revisit
decisions without losing the original history.

Python 3.9+ · Alpha · MIT · No third-party Python runtime dependencies

## Quickstart

Run the included two-session research example from a source checkout.
No package installation is required.

```bash
git clone https://github.com/SiriusJoyce/Credarium.git
cd Credarium
python examples/synthetic-sensor/handoff_demo.py
```

The example uses fictional sensor experiments in a temporary directory.

1. A researcher records evidence and decides to continue an experiment.
2. Two results are corrected. `crdm check` flags the affected decision
   for review while preserving its original choice.
3. An explicit review records a revised decision and restores consistency.

To keep the resulting graph and offline HTML for inspection, pass a
target directory:

```bash
python examples/synthetic-sensor/handoff_demo.py --dir ../credarium-demo
```

[Read the walkthrough](examples/synthetic-sensor/README.md)

## Installation

From the repository root, install into an active Python environment:

```bash
python -m pip install .
crdm --version
```

Using `uv` or `pipx`? Prefer `uv tool install .` or `pipx install .`
so `crdm` stays isolated across projects instead of colliding with
per-project virtual environments. The package provides `crdm`,
`credarium`, and `python -m credarium`.

<details>
<summary>Alternative installation methods</summary>

Isolated CLI install:

```bash
uv tool install .
# or:
pipx install .
```

Editable development install:

```bash
python -m pip install -e .
```

Offline / HPC machine (with build dependencies such as `setuptools`
already available locally):

```bash
python -m pip install --no-build-isolation --no-deps .
```

You can also run `python -m credarium` directly from a source checkout.

</details>

## A small graph

Start in a new, empty directory with the CLI available:

```bash
crdm init --synthetic --no-agents-md
crdm add claim --title "Held-out gain" --statement "A beats B on held-out data." --scope "Split S"
crdm add evidence --title "Pilot" --kind experiment --result "A scored 0.81 on validation." --limits "B was not evaluated."
crdm link E-001 insufficient C-001 --why "No comparison on split S."
crdm check --strict
crdm why C-001
```

The IDs above assume a fresh graph. In an existing project, use the
IDs returned by the CLI.

`check --strict` prints `ok`. The claim remains `untested`, and
`why C-001` shows the unresolved comparison gap — record consistency
and scientific sufficiency are kept separate.

### Use Credarium in a research project

Run `crdm init` once at the project root. It creates `.credarium/`
and adds a managed instruction block to `AGENTS.md` by default.
Pass `--no-agents-md` to leave project instructions unchanged, and
reserve `--synthetic` for fictional examples.

Existing graphs are discovered in the current directory or the
nearest ancestor containing `.credarium/`.

## Common commands

| Task | Command |
| --- | --- |
| Review current research | `crdm view` |
| Review one topic | `crdm view --area gate` |
| Get a project overview | `crdm map` |
| Inspect a record and its edges | `crdm show C-001 --json` |
| Examine supporting and opposing evidence | `crdm why C-001` |
| Trace affected downstream records | `crdm impact C-001` |
| Find records requiring review | `crdm list --needs-review` |
| Search active records | `crdm search "held-out"` |
| Include historical records in search | `crdm search "held-out" --all` |
| Check consistency | `crdm check --json` |
| Verify local artifact hashes | `crdm check --artifacts` |
| Generate offline HTML | `crdm render` |

Use `crdm COMMAND --help` for available flags.

### Revising a result

Use `supersede` to create a new version of a claim, evidence record,
or decision. Preview the revision before applying it:

```bash
crdm supersede C-001 "scope=Split S (2026)" --dry-run
```

The original record remains in history. Review existing edges and
resolution references individually before migrating (`relink`),
removing (`unlink`), or reopening (`resolve --unresolve`) them.

See the [model and CLI reference](references/model-and-cli.md) for
decision updates, batch input, folding, and consolidation.

## Storage and integrity

Credarium stores project records locally:

| File | Purpose |
| --- | --- |
| `.credarium/journal.jsonl` | Authoritative transaction history |
| `.credarium/graph.jsonl` | Derived graph snapshot |
| `.credarium/graph.html` | Optional offline visualization |

`crdm check` audits the stored state without repairing it.
`crdm check --deep` also replays the journal, compares the snapshot,
and verifies tracked artifact hashes.

If a failed write reports `COMMITTED tx`, do not repeat the write.
Consult the [recovery guide](references/recovery.md).

### Export

`crdm export rocrate` generates RO-Crate 1.2 metadata. Supply a
dataset license with `--license` or configure a default during
`crdm init --license ...`.

The default output writes `ro-crate-metadata.json` at the project
root. Passing a separate `--out DIR` builds a standalone package
containing the graph records and available project-local evidence
files. Review the included files before sharing an export.

<details>
<summary>Suggested .gitignore entries</summary>

```gitignore
.credarium/lock
.credarium/graph.jsonl.tmp
.credarium/.export-in-progress.json
.credarium/graph.html
.credarium/graph.online.html
.credarium/*.bak
.credarium/*.bak.*
*.crdm-rollback-backup-*/
```

Keep independent backups of important research records.

</details>

<details>
<summary>CLI exit codes</summary>

| Code | Meaning |
| --- | --- |
| `0` | Success (a regular `check` may still report warnings) |
| `1` | `check` errors, or remaining warnings under `--strict` |
| `2` | Argument, validation, or operational error |
| `3` | Unexpected internal error |
| `130` | Interrupted operation (`SIGINT`) |

Inspect stderr before retrying a failed write.

</details>

## Project status

Credarium is in alpha. The CLI and storage format may evolve.

The current CLI reads format versions 1 and 2. Some operations require
format version 2; use `crdm upgrade` to migrate an existing v1 store.
Review the [recovery guide](references/recovery.md) before upgrading
important research records.

## Limitations

- A project has one sequential journal. Concurrent writes from
  multiple machines and merging divergent journals are unsupported.
- Claims and decisions require explicit judgment. Consistency checks
  cannot establish whether a scientific conclusion is correct.
- Revisions preserve history; existing references and resolutions
  may require manual review.
- `view` is selective. Mandatory headers and errors can exceed
  `--max-chars`.
- Artifact hashes track eligible existing project-local files.
  Previous versions of those files require separate archival.
- Treat graph content and linked reports as untrusted input when
  using an AI agent.

## Documentation

- [Agent instructions](SKILL.md)
- [Data model and CLI reference](references/model-and-cli.md)
- [Storage and recovery](references/recovery.md)
- [Synthetic sensor handoff demo](examples/synthetic-sensor/README.md)

## Development

Run the test suite from the repository root:

```bash
python -m unittest discover -s tests -v
```

## License

Credarium is distributed under the [MIT License](LICENSE).

The offline visualization bundles vis-network. See
[third-party licenses](THIRD_PARTY_LICENSES.md).
