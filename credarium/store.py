"""Journal-authoritative store, OS locking, snapshot persistence, and replay."""
import copy
import json
import os
import sys
from contextlib import contextmanager

from . import core
from .core import (
    DIRNAME,
    LIMITS,
    PREFIX,
    die,
    jdump,
    now_iso,
    rec_key,
)
from .schema import (
    _check_v1_compat_ops,
    _latest_journal_meta,
    _validate_meta_record,
    edge_schema_errors,
    node_schema_errors,
)

def find_root(start):
    d = os.path.abspath(start)
    while True:
        if os.path.isdir(os.path.join(d, DIRNAME)):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


class Store:
    def __init__(self, root):
        self.root = root
        self.dir = os.path.join(root, DIRNAME)
        self.journal_path = os.path.join(self.dir, "journal.jsonl")
        self.graph_path = os.path.join(self.dir, "graph.jsonl")
        self.lock_path = os.path.join(self.dir, "lock")
        self.journal = []              # list of tx dicts
        self.truncated = False         # journal tail was repaired this session
        self.partial_backup_path = None
        self._has_partial_tail = False
        self._missing_trailing_newline = False
        self._journal_raw = b""
        self._journal_good_end = 0
        self._snap_raw = b""
        self.meta = {}
        self.nodes = {}                # id -> rec
        self.edges = {}                # (from,rel,to) -> rec
        self._in_edges = {}            # to_id -> {edge_key: rec}
        self._out_edges = {}           # from_id -> {edge_key: rec}
        self.tx_gaps = []              # missing tx numbers (for check)
        self.tx_order_errors = []      # duplicate / non-monotonic tx errors
        self.snap_tx = 0               # meta.last_tx read from snapshot on disk
        self._in_memory_replayed = 0   # txs replayed in memory by _load()
        self._lock_depth = 0
        self._lock_exclusive = False
        self.as_of_tx = None
        self.as_of_at = None
        self.as_of_dt = None
        self._is_historical = False

    def _clear_state(self):
        self.meta = {}
        self.nodes = {}
        self.edges = {}
        self._in_edges = {}
        self._out_edges = {}

    def _index_put_edge(self, ek, rec):
        self.edges[ek] = rec
        self._out_edges.setdefault(ek[0], {})[ek] = rec
        self._in_edges.setdefault(ek[2], {})[ek] = rec

    def _index_del_edge(self, ek):
        if ek in self.edges:
            del self.edges[ek]
        out_bucket = self._out_edges.get(ek[0])
        if out_bucket is not None:
            out_bucket.pop(ek, None)
            if not out_bucket:
                del self._out_edges[ek[0]]
        in_bucket = self._in_edges.get(ek[2])
        if in_bucket is not None:
            in_bucket.pop(ek, None)
            if not in_bucket:
                del self._in_edges[ek[2]]

    def _rebuild_edge_index(self):
        self._in_edges = {}
        self._out_edges = {}
        for ek, rec in self.edges.items():
            self._out_edges.setdefault(ek[0], {})[ek] = rec
            self._in_edges.setdefault(ek[2], {})[ek] = rec

    # -- format signature & version verification -----------------------------
    def verify_store(self, allow_corrupt_snapshot=False):
        """Read-only signature and format-version check. Must run before
        locking or writing so foreign .credarium/ directories and newer
        format versions remain completely untouched. When a lock file already
        exists (a real initialized store), acquire a non-creating read lock so
        concurrent Windows atomic snapshot replacements never race."""
        if not os.path.isdir(self.dir):
            die("no %s directory found (run crdm init first)" % DIRNAME)
        if self._lock_depth == 0 and os.path.exists(self.lock_path):
            with self.locked(create=False):
                return self._verify_store_unlocked(allow_corrupt_snapshot)
        return self._verify_store_unlocked(allow_corrupt_snapshot)

    def _verify_store_unlocked(self, allow_corrupt_snapshot=False):
        has_graph = os.path.exists(self.graph_path)
        has_journal = os.path.exists(self.journal_path)
        if not has_graph and not has_journal:
            die("%s does not look like a credarium store "
                "(missing graph.jsonl and journal.jsonl); "
                "it may belong to another tool" % self.dir)

        found_meta = False
        snap_error = None
        if has_graph:
            try:
                raw_g = core._read_bytes_retry(self.graph_path)
                if raw_g.strip():
                    snap_meta = None
                    for lineno, lb in enumerate(raw_g.split(b"\n"), 1):
                        if not lb.strip():
                            continue
                        rec = json.loads(lb.decode("utf-8"))
                        if not isinstance(rec, dict) or "kind" not in rec:
                            raise ValueError("invalid record at line %d"
                                             % lineno)
                        if rec["kind"] == "meta":
                            _validate_meta_record(rec, self.graph_path,
                                                  raise_on_corrupt=True)
                            snap_meta = rec
                            found_meta = True
                    if snap_meta is None:
                        raise ValueError("missing meta record")
            except SystemExit:
                raise
            except (json.JSONDecodeError, UnicodeDecodeError, OSError,
                    ValueError, TypeError, KeyError) as ex:
                snap_error = ex

        journal_has_content = False
        if has_journal:
            try:
                raw_j = core._read_bytes_retry(self.journal_path)
            except OSError as ex:
                die("cannot read %s: %s" % (self.journal_path, ex))
            if raw_j.strip():
                journal_has_content = True
                for lb in raw_j.split(b"\n"):
                    if not lb.strip():
                        continue
                    try:
                        entry = json.loads(lb.decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        # defer exact tail/mid-line diagnostics to _parse_journal
                        continue
                    if (isinstance(entry, dict)
                            and isinstance(entry.get("tx"), int)
                            and not isinstance(entry.get("tx"), bool)
                            and isinstance(entry.get("ops"), list)):
                        for op in entry["ops"]:
                            if isinstance(op, dict) and op.get("op") == "put":
                                rec = op.get("rec")
                                if (isinstance(rec, dict)
                                        and rec.get("kind") == "meta"):
                                    _validate_meta_record(
                                        rec, self.journal_path)
                                    found_meta = True

        if snap_error is not None and not allow_corrupt_snapshot:
            if found_meta:
                die("snapshot %s is unreadable (%s); run crdm rebuild to "
                    "restore from journal" % (self.graph_path, snap_error))
            die("%s is not a valid credarium store (%s)"
                % (self.dir, snap_error))

        if not found_meta:
            if allow_corrupt_snapshot and has_graph and not journal_has_content:
                die("journal missing/empty and %s has no valid credarium "
                    "meta; refusing to overwrite %s"
                    % (self.graph_path, self.graph_path))
            die("%s does not look like a credarium store "
                "(no valid credarium meta found)" % self.dir)

    # -- journal -------------------------------------------------------------
    def _parse_journal(self):
        """Pure read-only byte-wise journal scan. Never modifies disk.
        An unparseable final line without a trailing newline is recorded as an
        uncommitted partial tail; any bad line terminated by a newline is
        committed-history corruption and aborts immediately."""
        self.journal = []
        self.tx_gaps = []
        self.tx_order_errors = []
        self.truncated = False
        self.partial_backup_path = None
        self._has_partial_tail = False
        self._missing_trailing_newline = False
        self._journal_raw = b""
        self._journal_good_end = 0
        if not os.path.exists(self.journal_path):
            return
        raw = core._read_bytes_retry(self.journal_path)
        self._journal_raw = raw
        if not raw:
            return
        lines = raw.split(b"\n")
        last_idx = len(lines) - 1
        good_end = len(raw)
        off = 0
        for i, lb in enumerate(lines):
            has_newline = (i < last_idx)
            line_end = off + len(lb) + (1 if has_newline else 0)
            if not lb.strip():
                off = line_end
                continue
            bad = False
            try:
                entry = json.loads(lb.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                bad = True
                entry = None
            if not bad:
                if (not isinstance(entry, dict)
                        or not isinstance(entry.get("tx"), int)
                        or isinstance(entry.get("tx"), bool)
                        or not isinstance(entry.get("ops"), list)):
                    bad = True
            if bad:
                if not has_newline:
                    good_end = off
                    self._has_partial_tail = True
                    break
                die("journal corrupt at line %d (committed record, not the "
                    "tail fragment); refusing to truncate committed history "
                    "— inspect %s" % (i + 1, self.journal_path))
            self.journal.append(entry)
            off = line_end
        self._journal_good_end = good_end
        if not self._has_partial_tail and not raw.endswith(b"\n"):
            self._missing_trailing_newline = True
        # O(N) strict monotonic tx validation and gap detection
        prev_tx = 0
        for idx, e in enumerate(self.journal, 1):
            t = e["tx"]
            if t < 1:
                self.tx_order_errors.append(
                    "invalid tx %r at entry %d (must be >= 1)" % (t, idx))
            elif t <= prev_tx:
                self.tx_order_errors.append(
                    "non-monotonic tx %d after %d at entry %d"
                    % (t, prev_tx, idx))
            else:
                if t > prev_tx + 1:
                    if t - prev_tx - 1 <= 1000:
                        self.tx_gaps.extend(range(prev_tx + 1, t))
                    else:
                        self.tx_gaps.append("%d..%d" % (prev_tx + 1, t - 1))
                prev_tx = t

    def _repair_journal_tail(self):
        """Persist journal tail repair (numbered fsynced backup + truncate, or
        append missing trailing newline). Call only after rollback/gap guards."""
        if self._has_partial_tail:
            bak = core._numbered_backup(
                self.journal_path + ".partial.bak", self._journal_raw)
            with open(self.journal_path, "r+b") as f:
                f.truncate(self._journal_good_end)
                f.flush()
                os.fsync(f.fileno())
            self.truncated = True
            self.partial_backup_path = bak
            self._has_partial_tail = False
        elif self._missing_trailing_newline:
            with open(self.journal_path, "ab") as f:
                f.write(b"\n")
                f.flush()
                os.fsync(f.fileno())
            self._missing_trailing_newline = False

    def _read_journal(self, readonly=False):
        self._parse_journal()
        if not readonly:
            self._repair_journal_tail()

    def _append_journal(self, entry):
        line_bytes = core._ensure_utf8_bytes(jdump(entry) + "\n", "journal entry")
        creating = not os.path.exists(self.journal_path)
        with open(self.journal_path, "a+b") as f:
            # guarantee the previous record is newline-terminated first
            f.seek(0, os.SEEK_END)
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(line_bytes)
            f.flush()
            os.fsync(f.fileno())
        if creating:
            core._fsync_dir(self.dir)

    # -- snapshot ------------------------------------------------------------
    def _read_snapshot(self, raise_on_corrupt=False):
        self._clear_state()
        self._snap_raw = b""
        if not os.path.exists(self.graph_path):
            return
        raw = core._read_bytes_retry(self.graph_path)
        self._snap_raw = raw
        # Split strictly on physical LF bytes so valid Unicode line/paragraph
        # separators inside JSON strings (U+2028, U+2029, U+0085) never break
        # JSONL record boundaries.
        for lineno, lb in enumerate(raw.split(b"\n"), 1):
            lb = lb.strip(b"\r \t")
            if not lb:
                continue
            try:
                rec = json.loads(lb.decode("utf-8"))
                k = rec_key(rec)
            except (json.JSONDecodeError, UnicodeDecodeError,
                    KeyError, ValueError, TypeError) as ex:
                if raise_on_corrupt:
                    raise ValueError("line %d: %s" % (lineno, ex)) from ex
                die("snapshot %s is corrupt at line %d (%s); "
                    "run `crdm rebuild` to restore from journal"
                    % (self.graph_path, lineno, ex))
            if k[0] == "meta":
                self.meta = rec
            elif k[0] == "node":
                self.nodes[k[1]] = rec
            else:
                self._index_put_edge((k[1], k[2], k[3]), rec)

    def _apply_op(self, op):
        if not isinstance(op, dict):
            die("invalid journal op: expected object, got %r" % (type(op).__name__,))
        kind_op = op.get("op")
        if kind_op == "put":
            rec = copy.deepcopy(op.get("rec"))
            try:
                k = rec_key(rec)
            except (ValueError, KeyError, TypeError) as ex:
                die("invalid journal put record: %s" % ex)
            if k[0] == "meta":
                self.meta = rec
            elif k[0] == "node":
                self.nodes[k[1]] = rec
            else:
                self._index_put_edge((k[1], k[2], k[3]), rec)
        elif kind_op == "del":
            k = op.get("key")
            if not isinstance(k, (list, tuple)) or not k:
                die("invalid journal del key: %r" % (k,))
            if k[0] == "node" and len(k) == 2:
                self.nodes.pop(k[1], None)
            elif k[0] == "edge" and len(k) == 4:
                self._index_del_edge((k[1], k[2], k[3]))
            else:
                die("invalid journal del key: %r" % (k,))
        else:
            die("unsupported journal operation %r (expected 'put' or 'del')"
                % (kind_op,))

    def _save_snapshot(self):
        self.meta["last_tx"] = self.last_tx()
        text = _serialize_snapshot_text(self)
        raw = core._ensure_utf8_bytes(text, "snapshot")
        tmp = self.graph_path + ".tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            core._os_replace_retry(tmp, self.graph_path)
            core._fsync_dir(self.dir)
        except OSError:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise

    # -- load / recover ------------------------------------------------------
    def last_tx(self):
        return self.journal[-1]["tx"] if self.journal else 0

    def load(self, readonly=False):
        self.verify_store(allow_corrupt_snapshot=False)
        self._parse_journal()
        self._read_snapshot()
        snap_tx = self.meta.get("last_tx", 0)
        self.snap_tx = snap_tx
        jtx = self.last_tx()
        if readonly:
            return
        if self.tx_order_errors:
            die("journal has invalid transaction order: %s — inspect %s"
                % ("; ".join(self.tx_order_errors), self.journal_path))
        if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
            die("invalid snapshot meta.last_tx: %r" % (snap_tx,))
        has_snap_records = bool(self.nodes or self.edges or snap_tx > 0)
        if (not self.journal and has_snap_records) or snap_tx > jtx:
            die("journal behind snapshot (snapshot last_tx=%d, journal "
                "last_tx=%d); refusing to proceed — restore the journal or "
                "inspect with crdm check" % (snap_tx, jtx))
        if self.tx_gaps:
            die("journal has tx gap(s) %s; refusing to mutate — inspect "
                "with crdm check or recover with crdm rebuild" % self.tx_gaps)
        self._repair_journal_tail()
        if snap_tx < jtx:
            # snapshot behind journal: replay missing transactions
            for entry in self.journal:
                if entry["tx"] > snap_tx:
                    for op in entry["ops"]:
                        self._apply_op(op)
            self._save_snapshot()
            self.snap_tx = jtx
            sys.stderr.write(
                "crdm: recovered %d transaction(s) from journal\n"
                % (jtx - snap_tx))
        if self.truncated:
            sys.stderr.write(
                "crdm: journal tail was truncated (backup: %s)\n"
                % os.path.basename(self.partial_backup_path))

    # -- lock ----------------------------------------------------------------
    # OS-level byte/file locks are released automatically on process death,
    # so a killed process can never leave a stale lockfile behind.
    @contextmanager
    def locked(self, wait=5.0, create=True):
        if self._lock_depth > 0 and (not create or self._lock_exclusive):
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        with core._file_lock(
            self.lock_path,
            wait=wait,
            exclusive=create,
            create=create,
            timeout_msg="another crdm process holds .credarium/lock",
            poll_interval=0.05,
        ):
            prev_excl = self._lock_exclusive
            self._lock_depth += 1
            if create:
                self._lock_exclusive = True
            try:
                yield
            finally:
                self._lock_depth -= 1
                self._lock_exclusive = prev_excl

    # -- commit --------------------------------------------------------------
    def commit(self, ops, cmd, note=None):
        if note is not None and len(note) > LIMITS["note"]:
            die("--note exceeds %d chars" % LIMITS["note"])
        if self.tx_order_errors:
            die("refusing to commit: journal has invalid transaction order: %s"
                % "; ".join(self.tx_order_errors))
        if self.tx_gaps:
            die("refusing to commit: journal has tx gap(s) %s" % self.tx_gaps)
        if self.meta:
            _validate_meta_record(self.meta, self.graph_path)
        for op in ops:
            if (isinstance(op, dict) and op.get("op") == "put"
                    and isinstance(op.get("rec"), dict)
                    and op["rec"].get("kind") == "meta"):
                _validate_meta_record(op["rec"], "commit")
        snap_tx = self.meta.get("last_tx", 0)
        jtx = self.last_tx()
        if not isinstance(snap_tx, int) or isinstance(snap_tx, bool):
            die("refusing to commit: invalid snapshot last_tx %r" % (snap_tx,))
        if snap_tx > jtx:
            die("refusing to commit: snapshot last_tx (%d) is ahead of "
                "journal last_tx (%d)" % (snap_tx, jtx))
        if snap_tx < jtx:
            die("refusing to commit: snapshot last_tx (%d) is behind "
                "journal last_tx (%d)" % (snap_tx, jtx))
        if jtx > 0:
            j_meta = _latest_journal_meta(self.journal)
            if not isinstance(j_meta, dict) or j_meta.get("kind") != "meta":
                die("refusing to commit: journal has no valid meta record "
                    "(run `crdm check --deep` to inspect)")
            base_meta = self.meta
            for op in ops:
                if (isinstance(op, dict) and op.get("op") == "put"
                        and isinstance(op.get("rec"), dict)
                        and op["rec"].get("kind") == "meta"):
                    prev_m = op.get("prev")
                    if (not isinstance(prev_m, dict)
                            or prev_m.get("kind") != "meta"):
                        die("refusing to commit: meta update missing valid "
                            "prev meta")
                    base_meta = prev_m
                    break
            base_norm = {k: v for k, v in base_meta.items() if k != "last_tx"}
            j_norm = {k: v for k, v in j_meta.items() if k != "last_tx"}
            if base_norm != j_norm:
                diff_keys = sorted(
                    k for k in (set(base_norm) | set(j_norm))
                    if base_norm.get(k) != j_norm.get(k)
                )
                die("refusing to commit: snapshot meta differs from journal "
                    "on %s; run `crdm check --deep` / `crdm rebuild` before "
                    "writing" % ", ".join(diff_keys))
        _check_v1_compat_ops(self, ops, note=note)
        tx = jtx + 1
        entry = {"tx": tx, "at": now_iso(), "cmd": cmd, "note": note,
                 "ops": ops}
        with core._defer_sigint():
            self._append_journal(entry)
            self.journal.append(entry)
            for op in ops:
                self._apply_op(op)
            try:
                self._save_snapshot()
            except SystemExit:
                raise
            except BaseException as ex:
                committed_ids = []
                for op in ops:
                    if (isinstance(op, dict) and op.get("op") == "put"
                            and isinstance(op.get("rec"), dict)
                            and op["rec"].get("kind") == "node"):
                        nid = op["rec"].get("id")
                        if nid and nid not in committed_ids:
                            committed_ids.append(nid)
                ids_part = (" (ids: %s)" % ", ".join(committed_ids)
                            if committed_ids else "")
                die("COMMITTED tx %d to journal.jsonl%s, but failed to refresh "
                    "snapshot graph.jsonl (%s: %s). DO NOT re-run the write "
                    "command — the transaction is already committed. Close any "
                    "reader holding graph.jsonl and run `crdm rebuild` to "
                    "refresh the snapshot."
                    % (tx, ids_part, type(ex).__name__, ex))
        self.snap_tx = tx
        return tx

    # -- helpers -------------------------------------------------------------
    def node(self, nid):
        rec = self.nodes.get(nid)
        if rec is None:
            die("no such node: %s" % nid)
        return rec

    def latest_id(self, nid):
        """Follow superseded_by chain to the latest version (cycle-safe)."""
        cur = nid
        seen = {cur}
        while True:
            nxt = self.nodes.get(cur, {}).get("superseded_by")
            if not nxt or nxt in seen:
                return cur
            seen.add(nxt)
            cur = nxt

    def alloc_id(self, ntype):
        # never reuse a live id even if the counter has rolled back;
        # `check --deep` still flags the drift so it stays visible
        counters = self.meta.setdefault("counters", {})
        p = PREFIX[ntype]
        while True:
            counters[p] = counters.get(p, 0) + 1
            nid = "%s-%03d" % (p, counters[p])
            if nid not in self.nodes:
                return nid

    def incoming(self, nid):
        return list(self._in_edges.get(nid, {}).values())

    def outgoing(self, nid):
        return list(self._out_edges.get(nid, {}).values())


def _store():
    root = find_root(".")
    if root is None:
        die("no %s directory found (run crdm init first)" % DIRNAME)
    return Store(root)


def _extract_snapshot_meta_tx(snap_bytes):
    """Best-effort extraction of verified meta.last_tx from raw snapshot bytes
    even if later lines in the snapshot are truncated or corrupt."""
    best = None
    for lb in snap_bytes.split(b"\n"):
        if not lb.strip():
            continue
        try:
            rec = json.loads(lb.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(rec, dict) and rec.get("kind") == "meta":
            ltx = rec.get("last_tx")
            if isinstance(ltx, int) and not isinstance(ltx, bool) and ltx >= 0:
                if best is None or ltx > best:
                    best = ltx
    return best


def _load_readonly():
    store = _store()
    store.verify_store(allow_corrupt_snapshot=False)
    with store.locked(create=False):
        store.load(readonly=True)
    return store


def _load():
    """Read-only loader for business queries and exports. Never modifies disk.
    Refuses rolled-back/corrupt journals; if disk snapshot lags committed
    journal transactions (and journal is gapless), replays committed entries
    in memory so queries/exports never return stale pre-commit decisions."""
    store = _load_readonly()
    if store.tx_order_errors:
        die("journal has invalid transaction order: %s — inspect %s"
            % ("; ".join(store.tx_order_errors), store.journal_path))
    snap_tx = (store.snap_tx if store._in_memory_replayed
               else store.meta.get("last_tx", 0))
    jtx = store.last_tx()
    has_snap_records = bool(store.nodes or store.edges or snap_tx > 0)
    if (not store.journal and has_snap_records) or snap_tx > jtx:
        die("journal behind snapshot (snapshot last_tx=%d, journal "
            "last_tx=%d); refusing to proceed — restore the journal or "
            "inspect with crdm check" % (snap_tx, jtx))
    if snap_tx < jtx:
        if store.tx_gaps:
            die("snapshot behind journal (snapshot last_tx=%d < journal "
                "last_tx=%d) and journal has tx gap(s) %s; run crdm check / "
                "crdm rebuild" % (snap_tx, jtx, store.tx_gaps))
        for entry in store.journal:
            if entry["tx"] > snap_tx:
                for op in entry["ops"]:
                    store._apply_op(op)
        store.meta["last_tx"] = jtx
        store._in_memory_replayed = jtx - snap_tx
        sys.stderr.write(
            "crdm: notice: snapshot (tx %d) lags journal (tx %d); serving "
            "replayed journal state (run `crdm rebuild` to refresh snapshot)\n"
            % (snap_tx, jtx))
    return store


def replay_at_tx(store, tx_target):
    """Build a read-only in-memory Store snapshot replayed deterministically
    through transaction `tx_target` (`0 <= tx_target <= store.last_tx()`).
    `tx_target == 0` yields an empty pre-init snapshot for diffing from origin."""
    if not isinstance(tx_target, int) or isinstance(tx_target, bool):
        die("tx must be an integer, got %r" % (tx_target,))
    if store.tx_order_errors:
        die("journal has invalid transaction order: %s — inspect %s"
            % ("; ".join(store.tx_order_errors), store.journal_path))
    jtx = store.last_tx()
    if tx_target < 0 or tx_target > jtx:
        die("tx %d out of range (valid: 0..%d)" % (tx_target, jtx))
    if tx_target == 0:
        hist = Store(store.root)
        hist.meta = {"kind": "meta", "format": core.FORMAT_NAME,
                     "version": store.meta.get("version", core.FORMAT_VERSION),
                     "counters": {"C": 0, "E": 0, "D": 0}, "last_tx": 0}
        hist.snap_tx = 0
        hist.as_of_tx = 0
        hist.as_of_at = store.journal[0].get("at") if store.journal else None
        hist.as_of_dt = core._parse_iso_dt(hist.as_of_at)
        hist._is_historical = True
        return hist
    entries = [e for e in store.journal if e["tx"] <= tx_target]
    if not entries or entries[-1]["tx"] != tx_target:
        die("tx %d not found in journal (journal may have gaps)" % tx_target)
    prev = 0
    for e in entries:
        t = e["tx"]
        if t != prev + 1:
            die("journal has tx gap before tx %d (missing tx %d); cannot "
                "deterministically replay" % (tx_target, prev + 1))
        prev = t
    rep_meta, rep_nodes, rep_edges, errs = _replay_journal_strict(entries)
    if errs:
        die("cannot replay journal at tx %d: %s"
            % (tx_target, "; ".join(errs[:3])))
    hist = Store(store.root)
    hist.meta = copy.deepcopy(rep_meta)
    hist.meta["last_tx"] = tx_target
    hist.snap_tx = tx_target
    hist.nodes = copy.deepcopy(rep_nodes)
    for ek, rec in rep_edges.items():
        hist._index_put_edge(ek, copy.deepcopy(rec))
    hist.journal = copy.deepcopy(entries)
    hist.as_of_tx = tx_target
    hist.as_of_at = entries[-1].get("at")
    hist.as_of_dt = core._parse_iso_dt(hist.as_of_at)
    hist._is_historical = True
    return hist


def _load_maybe_at_tx(at_tx=None):
    """Load current store (`at_tx is None`) or deterministic historical replay
    at transaction `at_tx` (`>= 1`). Never mutates disk."""
    if at_tx is None:
        return _load()
    if at_tx < 1:
        die("--at-tx must be >= 1")
    store = _load_readonly()
    return replay_at_tx(store, at_tx)


def _replay_journal_strict(journal):
    """Deterministically replay `journal` onto empty state while validating
    every transaction operation and every resulting record. Returns
    `(meta, nodes, edges, errors)` — used identically by `check --deep` and
    `rebuild` so unknown ops or incomplete nodes are never silently accepted."""
    meta, nn, ee, errs = {}, {}, {}, []
    for entry in journal:
        tx = entry.get("tx", "?")
        ops = entry.get("ops")
        if not isinstance(ops, list):
            errs.append("tx%s: journal ops must be a list" % tx)
            continue
        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                errs.append("tx%s op#%d: op must be an object" % (tx, idx))
                continue
            kind_op = op.get("op")
            if kind_op == "put":
                rec = op.get("rec")
                try:
                    k = rec_key(rec)
                except (ValueError, KeyError, TypeError) as ex:
                    errs.append("tx%s op#%d: invalid put record (%s)"
                                % (tx, idx, ex))
                    continue
                if k[0] == "meta":
                    try:
                        _validate_meta_record(
                            rec, "tx%s op#%d" % (tx, idx),
                            raise_on_corrupt=True)
                    except ValueError as ex:
                        errs.append("tx%s op#%d: %s" % (tx, idx, ex))
                        continue
                    meta = rec
                elif k[0] == "node":
                    nn[k[1]] = rec
                else:
                    ee[(k[1], k[2], k[3])] = rec
            elif kind_op == "del":
                k = op.get("key")
                if not isinstance(k, (list, tuple)) or not k:
                    errs.append("tx%s op#%d: invalid del key %r"
                                % (tx, idx, k))
                    continue
                if (k[0] == "node" and len(k) == 2
                        and isinstance(k[1], str) and k[1]):
                    nn.pop(k[1], None)
                elif (k[0] == "edge" and len(k) == 4
                        and all(isinstance(x, str) and x for x in k[1:])):
                    ee.pop((k[1], k[2], k[3]), None)
                else:
                    errs.append("tx%s op#%d: invalid del key %r"
                                % (tx, idx, k))
            else:
                errs.append(
                    "tx%s op#%d: unsupported journal operation %r "
                    "(expected 'put' or 'del')" % (tx, idx, kind_op))
    for nid, n in sorted(nn.items()):
        for prob in node_schema_errors(n):
            errs.append("replayed node %s: %s" % (nid, prob))
    for ek, e in sorted(ee.items()):
        if e.get("kind") != "edge":
            errs.append("replayed edge %s -%s-> %s: kind must be 'edge'" % ek)
        for prob in edge_schema_errors(e):
            errs.append("replayed edge %s -%s-> %s: %s"
                        % (ek[0], ek[1], ek[2], prob))
    return meta, nn, ee, errs


def _serialize_snapshot_text(store):
    """Serialize `store`'s current consistent state in graph.jsonl format."""
    meta = dict(store.meta)
    meta["last_tx"] = store.last_tx()
    lines = [jdump(meta)]
    for nid in sorted(store.nodes):
        lines.append(jdump(store.nodes[nid]))
    for k in sorted(store.edges):
        lines.append(jdump(store.edges[k]))
    return "\n".join(lines) + "\n"
