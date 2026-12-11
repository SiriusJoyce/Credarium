---
name: credarium
description: Maintain credarium research records when reviewing project progress or recording claims, evidence, and decisions in a .credarium graph.
metadata:
  version: "0.2.1"
  platforms: "linux, macos, windows"
  prerequisites: "Python >=3.9"
---

# credarium

Keep the research state usable across sessions: what is claimed, what evidence establishes or leaves unresolved, and which decision and validation conditions currently govern the work.

## Work in the research project

Run commands from the target research project, where the CLI finds `.credarium/` in the current directory or an ancestor. Prefer an isolated CLI install (`uv tool install -e <path>`, `pipx install -e <path>`, or `pip install --no-build-isolation -e <path>` offline); otherwise invoke `python -m credarium` with the repository on `PYTHONPATH`. Below, `crdm` means that CLI invoked with an available Python >=3.9 interpreter, such as `py -3 -X utf8` on Windows or `python3` elsewhere; do not assume a `crdm` alias exists.

For an existing graph, start the relevant review or update with `crdm view`, optionally `--area NAME`. Use `show`, `why`, `impact`, or `search` (active-view search by default—hides superseded, retracted, and retired tombstones unless `--all` is passed; supports multi-word matching, `--field`, `--type`, `--area`, snippets, and `--json`) for the nodes needed by the task. Initialize a graph with `crdm init` when adopting credarium is part of the request; `init` also appends a guarded block to `AGENTS.md` unless `--no-agents-md` is passed, and `--synthetic` marks fictional examples.

A progress review reads records. Update records when requested or as part of authorized research work. Recording a decision does not itself authorize a new experiment or a change to scientific criteria.

## Preserve the research meaning

- Keep claims precise and scoped, evidence tied to actual results and limits, and decisions explicit about their choice, rationale, and continue/pivot/stop conditions. Search for existing records before adding overlapping ones.
- Use `requires` for a premise that needs to hold; use `informs` for a result that influences a choice, including a negative result. Use `insufficient` with a concrete `why` when evidence leaves a gap.
- Treat `verdict` and `inquiry` separately: closing an investigation does not validate its claim. Statuses are judgments; edge counts and a successful `check` do not establish scientific truth.
- Before overturning a claim, use `impact` to identify affected work. Use `retract ID --reason "..." [--replacement NEW]` for auditable retraction (`refuted + closed`, printing affected downstream items without auto-cascading). Revise content through `supersede` (optionally `--dry-run` first); review each unmigrated reference before using `relink ... --as NEW` / `--to-latest` or `unlink`. Keep graph writes in the CLI so journal history is preserved.
- Keep reports, plots, and logs in project files and link them from evidence (local artifact hashes are captured only for files inside the project root). Distinguish verified results from provisional interpretations and placeholder links.

## Finish the requested record update

After related updates, run `crdm check` (use `--since-tx N --strict` or `--json` to catch newly introduced orphan evidence or unsupported claims without baseline noise) and inspect the affected `view` or `show` output. Confirm that the evidence is connected, unresolved limitations remain visible, and the intended decision and conditions are represented. Use `check --deep` when checking recovery or suspected storage inconsistency.

Explain errors that affect the requested conclusion. Address them within the authorized scope or report the unresolved dependency; unrelated work need not stop. End with the relevant node IDs, the decision or evidence change, and any remaining validation gap.

## Read details when needed

- [Model and CLI](references/model-and-cli.md): field mutability, edge directions, revision syntax, and batch input. Consult it when creating or revising records.
- [Recovery](references/recovery.md): journal/snapshot behavior, backups, and the limits of forced rebuilding. Consult it for storage errors or recovery work.

`crdm COMMAND --help` provides flags. `view` is a bounded selection, not a full record dump; follow referenced IDs when a conclusion needs more context. `crdm render` generates an offline HTML view using the bundled template and vendor library; request `--cdn` only when online rendering is intended.
