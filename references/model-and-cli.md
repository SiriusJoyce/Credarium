# Credarium model and CLI

Run commands from the research project using `crdm` or `python -m credarium`.
`crdm COMMAND --help` lists available flags.

Examples below are independent unless explicitly marked as a walkthrough.
Substitute IDs from your current graph and inspect existing edges before
modifying them.

## Project initialization

```bash
crdm init --areas gate,robustness
```

| Flag | Effect |
| --- | --- |
| `--areas a,b` | Record initial topic areas |
| `--synthetic` | Mark the project as fictional |
| `--license TEXT` | Store the default dataset license (SPDX URI or text notice) |
| `--no-agents-md` | Leave `AGENTS.md` unchanged |

By default `init` adds or updates a managed `<!-- credarium:block begin -->`
section in `AGENTS.md`.

## Creating records

Every new record requires a non-empty `--title` and non-empty required content.

| Record | Required flags | Common optional flags |
| --- | --- | --- |
| Claim | `--title`, `--statement` | `--scope`, `--area`, `--tag`, `--verdict`, `--assumed`, `--confidence` |
| Evidence | `--title`, `--kind`, `--result` | `--limits`, `--link`, `--date`, `--area`, `--tag` |
| Decision | `--title`, `--question`, at least one `--option` | `--continue-if`, `--pivot-if`, `--stop-if`, `--chosen`, `--rationale`, `--area`, `--tag` |

Repeat `--tag` and `--option` for multiple values.

Evidence kinds are `experiment`, `derivation`, `literature`, and
`observation`. Use `--kind` in individual CLI calls and `ekind` in batch JSON
(`kind` is the storage record discriminator).

```bash
crdm add claim --title "Transfer" --statement "A improves held-out accuracy" --scope "Dataset A"
crdm add evidence --title "Pilot" --kind experiment --result "Accuracy increased by 0.02" --limits "One seed"
crdm add decision --title "Replication" --question "Repeat the study?" --option repeat --option stop
```

Use the returned IDs for subsequent commands.

## Fields and revisions

| Type | Revise with `supersede` | Update with `set` |
| --- | --- | --- |
| Claim | `statement`, `scope` | `title`, `area`, `tags`, `verdict`, `inquiry`, `inquiry_note`, `assumed`, `confidence` |
| Evidence | `ekind`, `result`, `limits` | `title`, `area`, `tags`, `link`, `date` |
| Decision | `question`, `options`, `chosen`, `rationale`, `continue_if`, `pivot_if`, `stop_if` | `title`, `area`, `tags` (`status` via `decide` / `retire` / `supersede`) |

`set` and `supersede` accept `key=value` arguments. Quote the entire argument
when it contains spaces. Use comma-separated lists for `tags` and `options`.

Commands that accept `--note` also accept `--note-file <utf8-path>` (useful for
multi-word or multi-line notes on Windows PowerShell).

### Claims

- Verdict — `untested`, `supported`, `contested`, `refuted`.
- Inquiry — `active`, `paused`, `closed`.
- Confidence — `low`, `medium`, `high`.
- `paused` and `closed` require a non-empty `inquiry_note`.
- An assumed claim cannot have a `refuted` verdict.

Changing `verdict` or `inquiry` requires a transaction note.

```bash
crdm set C-001 inquiry=paused "inquiry_note=Await independent data" --note "Validation paused"
crdm set C-001 tags=validation,holdout
```

### Decisions

A decision starts `pending` unless `--chosen` is supplied during creation (in
which case it is created directly as `made`; `--chosen` must be one of
`--option`).

For an existing `pending` decision, use `decide` to mark it `made`. The choice
must exist in `options` or be added with `--option`. Use `--rationale` for the
reason; if omitted on a decision with no rationale yet, `--note` is used as a
fallback. `retire` archives a `pending` or `made` decision as `retired`.

```bash
crdm decide D-001 --chosen repeat --rationale "Independent confirmation needed"
crdm retire D-001 --note "Research direction discontinued"
```

Decision conditions (`continue_if`, `pivot_if`, `stop_if`) are recorded text;
evaluate them explicitly. Made decisions remain eligible for `view` until
superseded or retired (subject to area filters and display budget).

#### Legacy decisions

Earlier builds could store a `chosen` option on a `pending` decision.

Inspect existing pending records with `crdm list --type decision --status pending --json`
or `crdm list --needs-review --json` (`crdm check --json` reports `PENDING_DECISION_WITH_CHOSEN`).
Confirm the intended status explicitly: use `decide` only when the decision was
actually made, or `supersede D-001 chosen= --note "..."` to keep it pending
without a choice (or `status=made` to confirm it as made).

## Relations

| Relation | Source | Target | Required arguments |
| --- | --- | --- | --- |
| `supports` | Evidence or claim | Claim | `--strength` |
| `refutes` | Evidence or claim | Claim | `--strength`, `--why` |
| `insufficient` | Evidence or claim | Claim | `--why` |
| `requires` | Claim or decision | Claim | None |
| `informs` | Evidence or claim | Decision | None |
| `motivates` | Decision | Claim | None |
| `supersedes` | New revision | Previous revision | Managed internally by `supersede` |

Strength values are `weak`, `moderate`, and `strong`.

```bash
crdm link E-001 supports C-001 --strength weak
crdm link D-001 requires C-001
crdm link E-001 informs D-001
```

An edge is unique by `(from, relation, to)`. Only `refutes` and `insufficient`
edges can be resolved. Resolution records a judgment; it does not automatically
update a claim verdict.

### Resolving an evidence gap (walkthrough)

Starting from a freshly initialized graph:

```bash
crdm add claim --title "Transfer" --statement "A beats B on split S."
crdm add evidence --title "Pilot" --kind experiment --result "A scored 0.81. B was not tested."
crdm link E-001 insufficient C-001 --why "Missing B on split S."
crdm add evidence --title "Comparison" --kind experiment --result "On split S, A scored 0.81 and B scored 0.76."
crdm link E-002 supports C-001 --strength weak
crdm resolve E-001 insufficient C-001 --by E-002 --note "Both models evaluated on split S."
crdm check --strict --deep
```

To reopen a previously resolved gap if the resolving evidence is later revised:

```bash
crdm resolve E-001 insufficient C-001 --unresolve --note "Comparison result revised"
```

## Revising and retracting records

Preview a content revision before committing it (`--dry-run` does not require
a note; committing `supersede` requires `--note` or `--note-file`).

```bash
crdm supersede C-001 "scope=Dataset A only" --dry-run
crdm supersede C-001 "scope=Dataset A only" --note "Correct scope"
```

A revision receives a new ID and inherits previous fields unless overridden
(new revisions must still satisfy required non-empty fields). Existing edges
stay on the old version. Superseded nodes cannot be mutated by `set`, `decide`,
`retire`, `link`, or `resolve`.

Review each unmigrated edge before migrating it.

```bash
crdm relink D-001 requires C-001 --as C-002 --note "Reviewed revised premise"
```

- `--as NEW` and `--to-latest` infer the endpoint only when **exactly one**
  endpoint is superseded, and verify revision lineage (pass `--allow-unrelated`
  only when intentionally crossing lineages).
- Use `--from NEW` or `--to NEW` to replace one endpoint explicitly (if both
  endpoints were superseded, migrate one endpoint at a time).
- `relink` preserves any `resolved` marker; recheck whether the earlier
  resolution still applies, and use `resolve --unresolve` if not.
- Use `unlink` with a note when an edge no longer applies.

Retract a claim explicitly (using an active, non-superseded claim ID):

```bash
crdm impact C-001
crdm retract C-001 --reason "Claim exceeded the evaluated scope"
```

Retraction sets `verdict=refuted`, `inquiry=closed`, and `inquiry_note`, then
prints downstream impact without auto-cascading. An `assumed` claim also
requires `--unassume`. `--replacement NEW` records a replacement claim ID in
`inquiry_note` without migrating dependencies (refusing to commit if `--reason`
plus the replacement tag would exceed the `inquiry_note` length limit).

## Batch input

Use `crdm add --json-file batch.json` to submit related records and edges in
one atomic transaction (on Windows PowerShell, write a UTF-8 `.json` file and
pass its path rather than piping via `-` stdin).

Use UTF-8 JSON, arrays for list fields (`tags`, `options`), and local `$ref`
names for new nodes within the batch. Existing nodes use their actual IDs.

```json
{
  "nodes": [
    {
      "ref": "$c",
      "type": "claim",
      "title": "Held-out gain",
      "statement": "A beats B on held-out data.",
      "scope": "Split S"
    },
    {
      "ref": "$e",
      "type": "evidence",
      "title": "Pilot",
      "ekind": "experiment",
      "result": "A scored 0.81 on validation.",
      "limits": "B was not evaluated."
    }
  ],
  "edges": [
    {
      "from": "$e",
      "relation": "insufficient",
      "to": "$c",
      "why": "No comparison on split S."
    }
  ]
}
```

Successful batches print `refs: $ref->ID, ...` so follow-up commands can use
the assigned IDs directly.

## Reading records

| Command | Purpose |
| --- | --- |
| `map` | Project overview (default 4,000 chars; optional `--at-tx N`) |
| `view` | Current research frontier (default 6,000 chars; optional `--area`, `--at-tx N`) |
| `focus ID` | Local expansion (default `--hops 2`, 8,000 chars; optional `--at-tx N`) |
| `diff` | Compare graph state and diagnostics across transactions (`--tx A..B`, `--tx A`, `--json`) |
| `show ID --json` | Full record with incoming and outgoing edges |
| `list --needs-review --json` | Active review candidates (also `--retracted`, `--superseded`, `--type`, `--area`) |
| `search QUERY --json` | Search indexed node fields and edge `why` (`--field`, `--type`, `--area`, `--exact`, `--any`) |
| `why ID` | Evidence tree and immediate required premises |
| `impact ID` | Trace downstream dependencies through reverse `requires`, forward `supports`, `refutes`, `informs`, and resolution references (`resolved.by`) |

`impact` does not traverse `motivates` or `insufficient` edges directly. Use
`crdm show ID --json` to inspect all incident edges.

For `map`, `view`, and `focus`, `--all` removes the display budget (not area or
lifecycle filters). Mandatory headers and errors can exceed `--max-chars`.
`est_tokens` is an estimate (CJK = 1/codepoint, else ~4 chars/token).

`search` excludes superseded, retracted (`refuted + closed`), and retired
records by default; pass `--all` to include history. Search does not index
every field (for example decision `continue_if`/`pivot_if`/`stop_if`); inspect
those via `show` or `list`.

## Larger graphs

- `fold ID --note "..."` collapses a claim branch (exclusive upstream closure
  by default, or explicit `--members`; refuses 0-member folds and decision
  members).
- `fold ID --unfold --note "..."` restores visibility.
- `consolidate C-001 C-002` previews a claim consolidation without writing
  (there is no `--dry-run` flag; omit `--apply` to preview).
- Applying a consolidation requires `--apply`, `--title`, `--statement`, and
  `--note` (or `--note-file`).

Inspect internal edges, scope differences, merged objections/resolutions,
`why`-length overflows, and potential `requires` cycles before applying. Use
`--carry-scope` to preserve differing source scopes on migrated edges, or
`--confirm-scope-merge` only after reviewing the scientific implications.

## Validation

| Flag | Effect |
| --- | --- |
| `--json` | Structured diagnostic output (`summary`, `errors`, `warnings`, issue codes) |
| `--strict` | Exit 1 if any warning remains (not only errors) |
| `--since-tx N` | Filter node-scoped diagnostics to nodes touched after tx `N` (global errors always kept) |
| `--at-tx N` | Deterministically audit historical state replayed at tx `N` (using tx `N`'s timestamp; skips live disk artifact checks) |
| `--baseline FILE` | Suppress diagnostics matching fingerprints from a prior `check --json` output |
| `--artifacts` | Verify tracked local artifact SHA-256 digests and check missing local paths |
| `--deep` | Replay journal, compare snapshot, and verify recorded artifact hashes |

In synthetic projects, `--deep` skips missing local files without recorded hash
baselines. Pass `--artifacts` to check those paths explicitly.

Inspect an unfiltered `crdm check` when assessing overall project integrity.
`--since-tx` filters by touched nodes rather than computing a full diagnostic
diff.

## Artifacts, rendering, and export

Prefer project-relative report paths (with optional `#anchor`) or HTTP(S) URLs.

Format v2 stores capture `sha256`, `size`, and `mtime_ns` for existing local
files inside the project root (`crdm upgrade` migrates legacy v1 stores). Use
`supersede` to accept revised report bytes when a hash baseline exists.

`crdm render` writes an offline interactive HTML graph (`.credarium/graph.html`
by default; supports `--at-tx N` for historical snapshots; pass `--cdn` only
when online rendering is intended).

`crdm export rocrate --license TEXT` writes RO-Crate 1.2 metadata. Targeting
the project root writes `ro-crate-metadata.json` in place; targeting a separate
`--out DIR` builds a standalone package containing the reconstructed graph
snapshot, committed journal, and available project-local evidence files (note
disk usage if linked artifacts are large). Missing files, remote URLs, and
unavailable historical file contents are not archived by the export.

See [Recovery](recovery.md) for storage diagnostics and repairs.
