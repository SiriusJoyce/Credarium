# Model and CLI

Use the CLI from the research project directory. `crdm` is shorthand for the installed `credarium` / `crdm` CLI or the interpreter and absolute script path described in [SKILL.md](../SKILL.md). The node IDs below are illustrative; use IDs returned by the current graph. `crdm COMMAND --help` lists command flags.

Initialize a project with `crdm init [--areas a,b] [--license <URI>] [--no-agents-md]`. By default `init` appends a guarded `<!-- credarium:block begin -->` section to `AGENTS.md`; pass `--no-agents-md` to leave `AGENTS.md` untouched.

When adding individual nodes via `crdm add`:
- `claim`: requires `--title`, `--statement`
- `evidence`: requires `--title`, `--kind` (`experiment`/`derivation`/`literature`/`observation`), `--result`
- `decision`: requires `--title`, `--question`, and at least one `--option`
- Repeatable CLI flags `--tag` and `--option` take one value per flag (`--tag a --tag b`, `--option X --option Y`), whereas `set` / `supersede` take comma-separated values (`tags=a,b`) and batch JSON takes arrays (`"tags": ["a", "b"]`).

## Records and revisions

| Type | Content: change with `supersede` | Metadata: change with `set` |
| --- | --- | --- |
| claim | `statement`, `scope` | `title`, `area`, `tags`, `verdict`, `inquiry`, `inquiry_note`, `assumed`, `confidence` |
| evidence | `ekind`, `result`, `limits` | `title`, `area`, `tags`, `link`, `date` |
| decision | `question`, `options`, `chosen`, `rationale`, `continue_if`, `pivot_if`, `stop_if` | `title`, `area`, `tags`; `status` changes via `decide` |

Claim verdicts are `untested`, `supported`, `contested`, or `refuted`. Inquiry is independently `active`, `paused`, or `closed`; paused/closed requires `inquiry_note`. `assumed` marks an unproven premise being relied on; it cannot coexist with `refuted`. Optional confidence is `low`, `medium`, or `high`.

Evidence kinds are `experiment`, `derivation`, `literature`, and `observation`. The CLI accepts `--kind`; batch JSON uses `ekind` because `kind` is the storage record discriminator. Report links are relative to the research project root or an HTTP(S) URL.

A decision starts `pending`. `decide --chosen` makes it `made`; the choice must belong to `options`, or be added using `--option`. Use `--rationale` for the decision's reason; if omitted on a decision with no rationale yet, `--note` is used as a fallback (and omitting both prints a warning). `retire ID --note "..."` archives a pending or made decision as `retired` (hidden from active frontier views). Current made decisions remain in `view` until superseded or retired. Superseded nodes cannot be mutated by `set`, `decide`, `retire`, `link`, or `resolve`.

`supersede` copies the old fields unless overridden, including statuses and rationale; pass `--dry-run` to preview the new ID, changed fields, and unmigrated edges without writing. It creates a new ID and revision edge, leaves other edges on the old version, and prints every unmigrated edge with suggested `relink` commands. `relink SRC REL DST --as NEW` (or `--to-latest`) automatically replaces whichever endpoint is superseded while verifying revision lineage (pass `--allow-unrelated` only when intentionally crossing lineages; `--from NEW` / `--to NEW` remain supported). `relink` preserves the edge's `resolved` marker, so reopen a gap explicitly if its earlier resolution no longer applies.

To explicitly retract a claim while preserving audit history, use `crdm retract ID --reason "..." [--replacement NEW] [--unassume]`: it sets `verdict=refuted`, `inquiry=closed`, `inquiry_note=<reason>`, and prints affected downstream items without auto-cascading their verdicts. Write commands also accept `--note-file <utf8-path>` as an alternative to `--note` (useful for multi-word/multi-line notes on Windows PowerShell).

For larger graphs, use three-scale navigation (`crdm map` → `crdm view` → `crdm focus ID --hops 2`), reversible structural folding (`crdm fold ID --note "..."` / `crdm fold ID --unfold --note "..."`; refuses 0-member folds when no exclusive upstream nodes exist), preview-first consolidation (`crdm consolidate C-001 C-002 --title ... --statement ... [--apply --carry-scope --note "..."]`, preserving all colliding resolution bases and multi-round provenance while refusing silent truncation or `requires` cycles), full artifact hash verification (`crdm check --artifacts` / `crdm check --deep`; `set link` preserves recorded digests and requires `supersede` when report bytes change), explicit format upgrades for legacy/mixed v1 stores (`crdm upgrade`), and RO-Crate 1.2 export (`crdm export rocrate --license <URI-or-notice> [--out DIR]`, or configure a default dataset license via `crdm init --license ...`). Passing a `.json` path inside the project writes metadata in place; passing a separate `--out DIR` builds a **self-contained standalone package** that copies `.credarium/` and every linked local evidence file (be mindful if evidence links point to large binary/model files).

Example mutations, applied only when the stated change is justified:

```text
crdm set C-001 inquiry=paused "inquiry_note=Await independent data" --note "Validation paused"
crdm set C-001 tags=validation,holdout
crdm decide D-001 --chosen continue --rationale "Proceed subject to held-out confirmation"
crdm supersede D-001 options=continue,stop chosen=stop "rationale=Replication failed" --note "Revise decision"
crdm supersede C-001 "scope=MyGene2 n=121 only" --dry-run
crdm relink D-001 requires C-001 --as D-002 --note "Reviewed replacement decision dependency"
crdm retract C-007 --reason "Overgeneralized beyond MyGene2 subset" --replacement C-008
crdm resolve E-001 insufficient C-001 --by E-002 --note "Independent validation addressed this gap"
crdm resolve E-001 insufficient C-001 --unresolve --note "Revised scope reopens the gap"
crdm check --since-tx 3 --strict --json
```

`set` on verdict/inquiry and every `supersede`, `relink`, `unlink`, or `resolve` operation require a note. `tags` accepts comma-separated values in `set` and `supersede`; changing `options` in place is disallowed, so use `supersede`. Quote a whole `key=value` argument when it contains spaces.

## Relations

| Relation | Direction | Required fields |
| --- | --- | --- |
| supports | evidence/claim -> claim | `strength`: weak, moderate, strong |
| refutes | evidence/claim -> claim | `strength`, `why` |
| insufficient | evidence/claim -> claim | `why`: what remains missing |
| requires | claim/decision -> claim | none |
| informs | evidence/claim -> decision | none |
| motivates | decision -> claim | none |
| supersedes | new -> old, same type | created by `supersede` |

An edge is unique by `(from, relation, to)`. Only `refutes` and `insufficient` can be resolved; their resolution records a note, time, and optional existing `--by` node. Resolution records a judgment that the issue was addressed, not an automatic proof or verdict update.

## Batch input

Use `crdm add --json-file batch.json` for an atomic batch (on Windows/PowerShell, write a UTF-8 `.json` file and pass its path rather than piping via `-` stdin). Local `$ref` names refer only to nodes within that batch; existing nodes use their actual IDs, and on success the CLI prints `refs: $ref->ID, ...` so follow-up commands can reference the assigned IDs immediately. This small example illustrates claims, evidence, decisions, tags, and typed edges (fictional):

```json
{
  "nodes": [
    {"ref": "$claim", "type": "claim", "title": "Transfer benefit", "statement": "The method improves held-out prediction", "tags": ["transfer", "pilot"]},
    {"ref": "$pilot", "type": "evidence", "title": "Pilot", "ekind": "experiment", "result": "Exploratory positive signal", "limits": "No held-out confirmation", "link": "reports/pilot.md"},
    {"ref": "$dec", "type": "decision", "title": "Scale benchmark", "question": "Run full held-out benchmark?", "options": ["run-full", "hold"], "continue_if": "Pilot beats baseline", "stop_if": "Gain < 0.02"}
  ],
  "edges": [
    {"from": "$pilot", "relation": "supports", "to": "$claim", "strength": "weak"},
    {"from": "$pilot", "relation": "insufficient", "to": "$claim", "why": "Held-out confirmation missing"},
    {"from": "$pilot", "relation": "informs", "to": "$dec"}
  ]
}
```

## Reading the result

`view --area NAME` includes pending and made decisions with their required premises. It emits as many entries as fit the default 6000-character budget and marks omissions; mandatory headers and errors can exceed the budget. `--all` removes the budget restriction, not the area or lifecycle filters. Use `show ID [--json]` for full node detail, `list [--retracted] [--needs-review] [--json]`, `search QUERY [--all] [--field F] [--type T] [--area A] [--exact|--any] [--json]` (active-view only by default; tombstones hidden unless `--all`), `why ID` for evidence, and `impact ID` for affected downstream work. Counts are navigation aids, not evidence weights; `est_tokens` is an estimate.

`check` supports `--json` (stable machine-readable issue codes, `node_ids`, `edge_key`, `suggested_action`), `--since-tx N` (delta diagnostics for nodes touched after transaction `N`), `--baseline FILE` (suppress issues already recorded in a prior `check --json` output), and `--strict` (exit 1 on any remaining warning). Exit codes: `0` OK, `1` check errors / strict warnings, `2` user/validation/I/O error, `3` internal error, `130` interrupted.
