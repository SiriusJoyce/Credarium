"""Core constants, schema tables, filesystem/locking primitives, and helpers."""
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

VERSION = "0.2.1"
FORMAT_NAME = "credarium"
FORMAT_VERSION = 2
SUPPORTED_FORMAT_VERSIONS = (1, 2)
DIRNAME = ".credarium"
VENDOR_JS = "vis-network.min.js"
VENDOR_SHA256 = "f53f833ddb9bf97efe856bb0637d4fe88f39e39999c7e94a4b8afc8de8a1a2e5"
VENDOR_VERSION = "9.1.9"
CDN_URL = "https://unpkg.com/vis-network@%s/standalone/umd/vis-network.min.js" % VENDOR_VERSION
MAX_STALE_DAYS = 30
EXIT_OK = 0
EXIT_CHECK_FAILED = 1
EXIT_USER_ERROR = 2
EXIT_INTERNAL_ERROR = 3
PKG_DIR = os.path.dirname(os.path.abspath(__file__))
TOOL_DIR = os.path.dirname(PKG_DIR)
_UMASK_LOCK = threading.Lock()


def _asset_path(*parts):
    """Locate bundled templates/vendor assets in repo checkout or installed
    data-files locations."""
    candidates = [
        os.path.join(TOOL_DIR, *parts),
        os.path.join(PKG_DIR, *parts),
        os.path.join(sys.prefix, "share", "credarium", *parts),
        os.path.join(os.path.dirname(TOOL_DIR), "share", "credarium", *parts),
        os.path.join(sys.base_prefix, "share", "credarium", *parts),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]

# ---------------------------------------------------------------- schema ----

LIMITS = {
    "title": 120, "statement": 800, "result": 800, "limits": 800,
    "rationale": 800, "scope": 500, "question": 500, "why": 500,
    "note": 500, "continue_if": 500, "pivot_if": 500, "stop_if": 500,
    "inquiry_note": 500, "retire_note": 500, "link": 1000, "area": 60,
    "option": 120, "tag": 50, "date": 40, "confidence": 20, "kind": 20,
}
MAX_TAGS = 12
MAX_OPTIONS = 10

# Format v1 limits enforced when writing to un-upgraded v1 stores so v0.1.x
# clients never encounter schema or length violations.
LIMITS_V1 = {
    "title": 80, "statement": 300, "result": 300, "limits": 300,
    "rationale": 300, "scope": 200, "question": 200, "why": 200,
    "note": 200, "continue_if": 200, "pivot_if": 200, "stop_if": 200,
    "inquiry_note": 200, "link": 500, "area": 40, "option": 60, "tag": 30,
    "date": 40, "confidence": 20, "kind": 20,
}
MAX_TAGS_V1 = 8
MAX_OPTIONS_V1 = 6

VERDICTS = ("untested", "supported", "contested", "refuted")
INQUIRIES = ("active", "paused", "closed")
DEC_STATUSES = ("pending", "made", "retired")
CONFIDENCES = ("low", "medium", "high")
EKINDS = ("experiment", "derivation", "literature", "observation")
STRENGTHS = ("weak", "moderate", "strong")
NODE_TYPES = ("claim", "evidence", "decision")

# content fields: immutable in place; change requires `supersede`
# NOTE: evidence subtype is stored as `ekind` (record envelope uses `kind`)
CONTENT_FIELDS = {
    "claim": {"statement", "scope"},
    "evidence": {"ekind", "result", "limits"},
    "decision": {"question", "options", "chosen", "rationale",
                 "continue_if", "pivot_if", "stop_if"},
}
# metadata fields: mutable via `set` (decision.status via `decide`/`retire`)
META_FIELDS = {
    "claim": {"title", "area", "tags", "verdict", "inquiry", "inquiry_note",
              "assumed", "confidence"},
    "evidence": {"title", "area", "tags", "link", "date"},
    "decision": {"title", "area", "tags"},
}
NODE_REQUIRED = {
    "claim": ("statement",),
    "evidence": ("ekind", "result"),
    "decision": ("question",),
}
BASE_NODE_FIELDS = {"kind", "id", "type", "created", "updated", "superseded_by"}
SUPERSEDE_FIELDS = {
    t: (CONTENT_FIELDS[t] | META_FIELDS[t]
        | ({"status", "retire_note"} if t == "decision" else set()))
    for t in NODE_TYPES
}
ALLOWED_NODE_FIELDS = {
    t: (BASE_NODE_FIELDS | SUPERSEDE_FIELDS[t]
        | ({"artifact"} if t == "evidence" else set()))
    for t in NODE_TYPES
}
ALLOWED_NODE_FIELDS_V1 = {
    "claim": ALLOWED_NODE_FIELDS["claim"],
    "evidence": ALLOWED_NODE_FIELDS["evidence"] - {"artifact"},
    "decision": ALLOWED_NODE_FIELDS["decision"] - {"retire_note"},
}
BOOL_FIELDS = {"assumed"}
LIST_FIELDS = {"tags", "options"}
NULLABLE_STR_FIELDS = {
    "area", "scope", "inquiry_note", "retire_note", "confidence", "limits",
    "link", "rationale", "continue_if", "pivot_if", "stop_if", "chosen",
}

# relation -> allowed (from_type, to_type); "supersedes" is internal-only
EDGE_RULES = {
    "supports": {("evidence", "claim"), ("claim", "claim")},
    "refutes": {("evidence", "claim"), ("claim", "claim")},
    "requires": {("claim", "claim"), ("decision", "claim")},
    "insufficient": {("evidence", "claim"), ("claim", "claim")},
    "informs": {("evidence", "decision"), ("claim", "decision")},
    "motivates": {("decision", "claim")},
    "supersedes": set(),  # created only by `supersede`, same type enforced there
}
REL_NEED_WHY = {"refutes", "insufficient"}
REL_NEED_STRENGTH = {"supports", "refutes"}
REL_RESOLVABLE = {"refutes", "insufficient"}

ID_RE = re.compile(r"^[CED]-\d{3,}$")
ID_REF_RE = re.compile(r"\b[CED]-\d{3,}\b")
PREFIX = {"claim": "C", "evidence": "E", "decision": "D"}

BLOCK_BEGIN = "<!-- credarium:block begin -->"
BLOCK_END = "<!-- credarium:block end -->"


class CredariumError(Exception):
    pass


def die(msg):
    sys.stderr.write("crdm: error: %s\n" % msg)
    raise SystemExit(EXIT_USER_ERROR)


def _parse_iso_dt(value):
    """Parse an ISO 8601 timestamp string to a timezone-aware datetime
    (assuming local timezone for naive strings), or return None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _ensure_utf8_bytes(text, label="text"):
    """Encode `text` as strict UTF-8, dying cleanly on lone surrogates."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as ex:
        die("%s contains invalid UTF-8 / lone surrogate characters (%s)"
            % (label, ex))


def _node_label(node, limit=60):
    """Compact human-readable identifier + quoted title for write echoes."""
    if not isinstance(node, dict):
        return str(node)
    nid = node.get("id", "?")
    title = node.get("title")
    if isinstance(title, str) and title.strip():
        return '%s ("%s")' % (nid, _short_text(title, limit))
    return str(nid)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def today():
    return datetime.date.today().isoformat()


def est_tokens(text):
    # CJK codepoints count 1 each; everything else ~4 chars per token
    cjk = sum(1 for c in text if ord(c) > 0x2E7F)
    return cjk + (len(text) - cjk + 3) // 4


def rec_key(rec):
    if not isinstance(rec, dict) or "kind" not in rec:
        raise ValueError("record missing 'kind'")
    if rec["kind"] == "edge":
        return ("edge", rec["from"], rec["relation"], rec["to"])
    if rec["kind"] == "node":
        return ("node", rec["id"])
    if rec["kind"] == "meta":
        return ("meta",)
    raise ValueError("unknown record kind %r" % (rec["kind"],))


def edge_key(e):
    return (e["from"], e["relation"], e["to"])


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _os_replace_retry(src, dst, delays=(0.02, 0.05, 0.1, 0.15, 0.2)):
    """Atomic os.replace with short bounded retries for transient Windows
    sharing/permission locks (WinError 5 / WinError 32)."""
    for attempt in range(len(delays) + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as ex:
            winerr = getattr(ex, "winerror", None)
            transient = (os.name == "nt" and (
                isinstance(ex, PermissionError) or winerr in (5, 32)))
            if not transient or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _os_remove_retry(path, delays=(0.02, 0.05, 0.1, 0.15, 0.2)):
    """Remove file with short bounded retries for transient Windows locks."""
    for attempt in range(len(delays) + 1):
        try:
            os.remove(path)
            return
        except OSError as ex:
            winerr = getattr(ex, "winerror", None)
            transient = (os.name == "nt" and (
                isinstance(ex, PermissionError) or winerr in (5, 32)))
            if not transient or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _read_bytes_retry(path, delays=(0.02, 0.05, 0.1, 0.15, 0.2)):
    """Read `path` as raw bytes with short bounded retries for transient
    Windows sharing/permission locks (WinError 5 / WinError 32) during
    concurrent atomic replacement or antivirus scans."""
    for attempt in range(len(delays) + 1):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError as ex:
            winerr = getattr(ex, "winerror", None)
            transient = (os.name == "nt" and (
                isinstance(ex, PermissionError) or winerr in (5, 32)))
            if not transient or attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _numbered_backup(base_path, raw_bytes):
    """Write raw_bytes to base_path (or base_path.2, .3, ...) without
    overwriting earlier backups, flushing and fsyncing before return."""
    bak_name = base_path
    i = 2
    while os.path.exists(bak_name):
        bak_name = "%s.%d" % (base_path, i)
        i += 1
    with open(bak_name, "wb") as bf:
        bf.write(raw_bytes)
        bf.flush()
        os.fsync(bf.fileno())
    return bak_name


def _rmtree_force(path):
    """Remove directory tree `path` cleanly on Windows even if staged copies
    inherited the Windows read-only attribute."""
    def _on_err(func, p, _exc_info):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass
    try:
        shutil.rmtree(path, onerror=_on_err)
    except OSError:
        pass


@contextmanager
def _defer_sigint():
    """Defer SIGINT (Ctrl+C) while critical rollback runs so a second
    interrupt cannot leave files half-restored. No-op off the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    def _handler(_signum, _frame):
        pass
    try:
        prev = signal.signal(signal.SIGINT, _handler)
    except (ValueError, OSError):
        yield
        return
    try:
        yield
    finally:
        try:
            signal.signal(signal.SIGINT, prev)
        except (ValueError, OSError):
            pass


def _is_remote_link(link):
    if not isinstance(link, str) or not link.strip():
        return False
    return bool(re.match(r"^https?://", link.strip(), re.I))


def _resolve_local_artifact(root, link, allow_outside=False):
    """Return absolute normalized path for a local evidence link, or None if
    empty, an HTTP(S) URL, or (unless `allow_outside=True`) outside `root`.
    Supports Markdown/doc fragment anchors such as `docs/report.md#section`
    (only stripping `#fragment` when the literal path containing `#` does not
    exist on disk)."""
    if not isinstance(link, str) or not link.strip() or _is_remote_link(link):
        return None
    raw = link.strip()
    def _norm(p):
        if os.path.isabs(p):
            return os.path.normpath(p)
        return os.path.normpath(os.path.join(root, p))
    full = _norm(raw)
    if "#" in raw and not os.path.exists(full):
        base = raw.split("#", 1)[0]
        if base:
            full = _norm(base)
    if not allow_outside and not _is_subpath(full, root):
        return None
    return full


def _is_outside_root_link(root, link):
    """Return True if `link` is a non-remote local path that resolves outside
    the project root `root`."""
    raw_path = _resolve_local_artifact(root, link, allow_outside=True)
    if raw_path is None:
        return False
    return not _is_subpath(raw_path, root)


def _hash_file(path):
    """Compute SHA-256 hex digest streaming in 64 KiB chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _capture_artifact(root, link):
    """Capture {sha256, size, mtime_ns} for an existing project-local artifact
    file; returns None if link is empty, remote, outside project root, or does
    not exist locally."""
    if _is_outside_root_link(root, link):
        sys.stderr.write(
            "crdm: warning: link %r resolves outside project root; skipping "
            "local artifact hash capture\n" % (link,))
        return None
    path = _resolve_local_artifact(root, link, allow_outside=False)
    if path is None or not os.path.isfile(path):
        return None
    st = os.stat(path)
    return {
        "sha256": _hash_file(path),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def _short_text(s, limit=100):
    s = " ".join(str(s).split())
    if len(s) <= limit:
        return s
    return s[:limit - 1].rstrip() + "…"


def _is_dir_case_insensitive(directory):
    """Return True if the filesystem hosting `directory` is case-insensitive
    (Windows NTFS/FAT, default macOS APFS/HFS+, or mounted case-insensitive
    volumes). Strictly read-only: never creates temporary files."""
    if os.name == "nt":
        return True
    d = os.path.realpath(os.path.abspath(directory))
    while d and not os.path.exists(d):
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    if not d or not os.path.exists(d):
        return sys.platform == "darwin"
    try:
        d_dev = os.stat(d).st_dev
    except OSError:
        return sys.platform == "darwin"
    if os.path.isdir(d):
        try:
            for name in os.listdir(d):
                swapped = name.swapcase()
                if swapped != name:
                    p1 = os.path.join(d, name)
                    p2 = os.path.join(d, swapped)
                    try:
                        return os.path.exists(p2) and os.path.samefile(p1, p2)
                    except OSError:
                        continue
        except OSError:
            pass
    cur = d
    while cur:
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        base = os.path.basename(cur)
        swapped = base.swapcase()
        if swapped != base:
            try:
                if os.stat(parent).st_dev != d_dev:
                    break
                alt = os.path.join(parent, swapped)
                return os.path.exists(alt) and os.path.samefile(cur, alt)
            except OSError:
                pass
        cur = parent
    return sys.platform == "darwin"


def _path_key(path, case_insensitive=False):
    norm = os.path.normcase(path)
    return norm.lower() if case_insensitive else norm


def _same_lexical_path(a, b, case_insensitive=False):
    """Compare two paths lexically without dereferencing symlinks/junctions."""
    return _path_key(os.path.abspath(a), case_insensitive) == _path_key(
        os.path.abspath(b), case_insensitive
    )


def _is_lexical_subpath(path, parent, case_insensitive=False):
    ap = _path_key(os.path.abspath(path), case_insensitive)
    aparent = _path_key(os.path.abspath(parent), case_insensitive)
    try:
        rel = os.path.relpath(ap, aparent)
    except ValueError:
        return False
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    return not parts or parts[0] != ".."


def _same_path(a, b):
    ra = os.path.realpath(os.path.abspath(a))
    rb = os.path.realpath(os.path.abspath(b))
    if os.path.exists(ra) and os.path.exists(rb):
        try:
            return os.path.samefile(ra, rb)
        except OSError:
            pass
    ci = _is_dir_case_insensitive(ra)
    return _path_key(ra, ci) == _path_key(rb, ci)


def _is_subpath(path, parent):
    """Return True if `path` is equal to or nested inside `parent` (resolving
    symlinks such as macOS `/var` -> `/private/var`)."""
    rp = os.path.realpath(os.path.abspath(path))
    rparent = os.path.realpath(os.path.abspath(parent))
    if _is_dir_case_insensitive(rparent):
        rp = _path_key(rp, True)
        rparent = _path_key(rparent, True)
    try:
        rel = os.path.relpath(rp, rparent)
    except ValueError:
        return False
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    return not parts or parts[0] != ".."


def _current_umask():
    with _UMASK_LOCK:
        u = os.umask(0)
        os.umask(u)
    return u


def _apply_dir_umask(path):
    """On POSIX, adjust a `tempfile.mkdtemp()` directory from 0700 to
    `0o777 & ~umask` so exported packages respect process permissions."""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o777 & ~_current_umask())
    except OSError:
        pass


def _fsync_dir(path):
    """Best-effort directory fsync on POSIX so newly created/renamed entries
    survive sudden power loss."""
    if os.name == "nt" or not path:
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def _file_lock(lock_path, wait=5.0, exclusive=True, create=True,
               timeout_msg=None, poll_interval=0.1, nofollow=False):
    """Cross-platform OS-level file lock (flock on POSIX, msvcrt on Windows).
    Uses monotonic clock for timeout and optional O_NOFOLLOW hardening."""
    if not create:
        if not os.path.exists(lock_path):
            yield
            return
        try:
            if os.name == "nt":
                if os.path.getsize(lock_path) == 0:
                    yield
                    return
                f = open(lock_path, "r+b")
            else:
                f = open(lock_path, "rb")
        except OSError:
            yield
            return
    else:
        if nofollow and os.path.islink(lock_path):
            die("refusing to use symlink lock file: %s" % lock_path)
        if nofollow and os.name != "nt":
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(lock_path, flags, 0o600)
            except OSError as ex:
                die("cannot open lock file %s safely: %s" % (lock_path, ex))
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    os.close(fd)
                    die("lock path is not a regular file: %s" % lock_path)
                f = os.fdopen(fd, "r+b")
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        else:
            f = open(lock_path, "a+b")
    try:
        deadline = time.monotonic() + wait
        held = False
        while not held:
            if os.name == "nt":
                import msvcrt
                if create:
                    f.seek(0, os.SEEK_END)
                    if f.tell() == 0:
                        f.write(b"0")
                        f.flush()
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    held = True
                except OSError:
                    pass
            else:
                import fcntl
                mode = (fcntl.LOCK_EX if (exclusive or create) else fcntl.LOCK_SH)
                try:
                    fcntl.flock(f.fileno(), mode | fcntl.LOCK_NB)
                    held = True
                except OSError:
                    pass
            if not held:
                if time.monotonic() > deadline:
                    die(timeout_msg or ("another crdm process holds %s" % lock_path))
                time.sleep(poll_interval)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        f.close()


def _atomic_write_bytes(path, data):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    existing_mode = None
    if os.name != "nt":
        try:
            existing_mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            existing_mode = None
    fd, tmp_path = tempfile.mkstemp(prefix=".crdm-tmp-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            try:
                target_mode = (
                    existing_mode if existing_mode is not None
                    else (0o666 & ~_current_umask())
                )
                os.chmod(tmp_path, target_mode)
            except OSError:
                pass
        _os_replace_retry(tmp_path, path)
        _fsync_dir(parent)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _atomic_write_text(path, text):
    _atomic_write_bytes(path, _ensure_utf8_bytes(text, path))


def _restore_file_bytes(path, raw):
    """Restore `path` to exact `raw` bytes and verify on-disk content matches.
    Tries atomic replace first, then in-place binary write fallback (which can
    succeed on Windows when a reader lacks FILE_SHARE_DELETE), preserves file
    permissions, and ALWAYS reads back to verify exact byte equality."""
    par = os.path.dirname(os.path.abspath(path))
    if par:
        os.makedirs(par, exist_ok=True)
    orig_mode = None
    if os.name != "nt":
        try:
            orig_mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            orig_mode = None
    last_err = None
    try:
        _atomic_write_bytes(path, raw)
    except OSError as ex:
        last_err = ex
        try:
            with open(path, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
        except OSError as ex2:
            raise ex2 from last_err
    if orig_mode is not None and os.name != "nt":
        try:
            os.chmod(path, orig_mode)
        except OSError:
            pass
    with open(path, "rb") as vf:
        actual = vf.read()
    if actual != raw:
        raise OSError("restored file %s failed byte-equality verification" % path)


def _write_exclusive_new_file(src_f, dst_f, created_tracker, rel_posix):
    """Create `dst_f` strictly exclusively (`O_CREAT | O_EXCL`) from `src_f`
    so a concurrently created unmanaged file can NEVER be overwritten."""
    with open(src_f, "rb") as sf:
        data = sf.read()
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_BINARY", 0))
    fd = os.open(dst_f, flags, 0o666)
    created_tracker.append((dst_f, rel_posix))
    with os.fdopen(fd, "wb") as df:
        df.write(data)
        df.flush()
        os.fsync(df.fileno())
    try:
        shutil.copystat(src_f, dst_f)
    except OSError:
        pass


def _clear_readonly_if_needed(path):
    """If `path` has its write bit cleared (e.g. Windows read-only attribute),
    make it writable and return the original st_mode; otherwise return None."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return None
    if not (mode & stat.S_IWRITE):
        try:
            os.chmod(path, mode | stat.S_IWRITE)
            return mode
        except OSError:
            return None
    return None


def _fmt_bytes(n):
    if n < 1024:
        return "%d B" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024.0)
    return "%.2f MB" % (n / (1024.0 * 1024.0))


def _resolve_note(args):
    """Resolve --note or --note-file into a trimmed non-empty note or None."""
    note = getattr(args, "note", None)
    note_file = getattr(args, "note_file", None)
    if note is not None and note_file is not None:
        die("specify at most one of --note or --note-file")
    if note_file is not None:
        try:
            with open(note_file, encoding="utf-8") as f:
                note = f.read().strip()
        except (OSError, UnicodeError) as ex:
            die("cannot read --note-file %s: %s" % (note_file, ex))
        if not note:
            die("--note-file %s is empty" % note_file)
    elif note is not None:
        note = note.strip()
        if not note:
            die("--note must be non-empty")
    return note
