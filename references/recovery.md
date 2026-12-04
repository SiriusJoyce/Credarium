# Recovery

Use this reference for storage failures or suspected inconsistency. Routine research updates use the workflow in [SKILL.md](../SKILL.md).

## Storage behavior

`.credarium/journal.jsonl` is the transaction history; `graph.jsonl` is its derived snapshot. Each CLI command serializes access with a local file lock. The supported model is one sequential history; merging concurrent histories from different machines is outside this tool's scope.

`crdm check` is strictly read-only: it never truncates `journal.jsonl`, writes backups, or rewrites `graph.jsonl`, and instead reports journal/snapshot mismatches, tx gaps/order errors, and uncommitted partial tails. Write commands and `crdm rebuild` perform tail recovery when safe: an unreadable final journal fragment (without a trailing newline) is backed up to a numbered, fsynced `journal.jsonl.partial.bak` (`.bak.2`, `.bak.3`, ...) before truncation; any corrupted line terminated by a newline is treated as committed-history corruption and aborts.

## Rebuild a snapshot

With a usable journal, `crdm rebuild` reconstructs the snapshot even when its JSON cannot be parsed or lacks required fields. Before replacing a nonempty snapshot, it saves the original bytes to `graph.jsonl.pre-rebuild.bak`; subsequent backups use `.bak.2`, `.bak.3`, and so on. The backup is flushed and fsynced before snapshot replacement.

- If the journal is missing/empty while the snapshot file contains data, rebuilding is refused, regardless of whether the snapshot parses.
- If journal transaction IDs are non-monotonic/duplicated, rebuilding is refused.
- If journal transaction IDs have gaps, or the journal is behind `meta.last_tx` (e.g., an older backup replaced the journal), ordinary rebuilding is refused and both files remain byte-identical.
- `crdm rebuild --force` overrides the gap and older-journal refusals only. It backs up the existing snapshot first and reconstructs from surviving transactions; missing records are not recovered, and `check --deep` can still report journal gaps. Use it only when the user has authorized this recovery tradeoff, not as an automatic retry.

After rebuilding, inspect the reported backup path, affected records, and `crdm check --deep`. Report any remaining gaps or corruption instead of claiming full recovery. Keep backups until their remaining records have been reviewed. Numbered backups preserve earlier snapshots; they are not a substitute for an independent project backup or a guarantee against every storage failure.
