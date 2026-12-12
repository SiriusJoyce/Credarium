# Storage and recovery

Use this guide for failed writes, interrupted operations, or suspected
storage corruption. Routine research updates follow [SKILL.md](../SKILL.md).

## First response

Stop further writes until the committed state is understood.

```bash
crdm check --json
crdm check --deep
```

Both commands are read-only: they never truncate `journal.jsonl`, write
backups, or rewrite `graph.jsonl`. Some storage failures prevent structured
JSON output; inspect stderr as well.

| Observation | Recommended action |
| --- | --- |
| `COMMITTED tx` after a failed write | Do not repeat the write. Inspect the reported IDs and transaction. |
| Snapshot behind journal | Inspect the committed records. Consider rebuilding the snapshot. |
| Partial journal tail | Preserve the original files and review the recovery procedure. |
| Missing or older journal | Restore a complete journal from a trusted backup when available. |
| Duplicate or non-monotonic transactions | Stop and inspect the journal history. |
| Artifact hash mismatch | Inspect the linked report before accepting a revision via `supersede`. |

## Storage model

`.credarium/journal.jsonl` is the authoritative transaction history.
`graph.jsonl` is a derived snapshot.

When the snapshot lags a valid journal, read queries can replay committed
transactions in memory without modifying disk. The stored snapshot remains
unchanged until a successful repair or write.

Local write operations serialize access with an OS-level lock (released on
process exit). Read-only paths may read without creating a lock file when none
exists. Maintain one sequential history per project; merging divergent journals
from multiple machines is unsupported.

## Rebuilding

With authorization to repair the store, run:

```bash
crdm rebuild
```

- `rebuild` validates journal replay before replacing `graph.jsonl`, and saves
  a nonempty existing snapshot to a numbered, fsynced backup
  (`graph.jsonl.pre-rebuild.bak`, `.bak.2`, ...) first.
- An unreadable final journal fragment without a trailing newline is backed up
  (`journal.jsonl.partial.bak`, `.bak.2`, ...) before truncation. Any corrupted
  line terminated by a newline is treated as committed-history corruption and
  aborts.
- Ordinary `rebuild` refuses a missing/empty journal when the snapshot contains
  data, non-monotonic/duplicated transactions, transaction gaps, or a journal
  behind `meta.last_tx`.

### Forced rebuilding

`crdm rebuild --force` overrides only transaction-gap and older-journal
refusals. It backs up the existing snapshot first and reconstructs from
surviving transactions. It cannot restore missing transactions or bypass
malformed committed lines or schema failures.

Use `--force` only after the user explicitly accepts the potential loss of
records. Never apply it as an automatic retry.

## After recovery

Run `crdm check --deep`, inspect the reported backup paths and affected
records, and report any remaining errors or gaps instead of claiming full
recovery.

Retain recovery backups until their contents have been reviewed. Numbered
backups do not substitute for independent project backups.
