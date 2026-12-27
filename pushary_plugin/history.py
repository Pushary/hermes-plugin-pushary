from __future__ import annotations

import hashlib
import contextvars
import importlib.util
import json
import logging
import math
import ntpath
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, NamedTuple

from . import api

if TYPE_CHECKING:
    from persistence_assembly import Persistence

logger = logging.getLogger(__name__)
MAX_DATABASE_ROWS = 25_000
MAX_DATABASE_BYTES = 64_000_000
MAX_SOURCE_BYTES = 64_000_000
MAX_LINEAGE_SEGMENTS = 100
PAGE_ROWS = 1_000
READ_DEADLINE_SECONDS = 2
MAX_SNAPSHOT_ATTEMPTS = 3
POLL_SECONDS = 5
SNAPSHOT_REFRESH_SECONDS = 60
AUTHORIZATION_LIFETIME_SECONDS = 60
SNAPSHOT_RETENTION_SECONDS = 48 * 60 * 60
SNAPSHOT_PRUNE_INTERVAL_SECONDS = 60 * 60
SOURCE_UNAVAILABLE = "source_unavailable"
HISTORY_NOT_ALLOWED_WARNING = ("[pushary] Hermes session history is not saved on this computer; it needs "
                               "`npx -y pushary@latest setup` with the key Hermes uses, or Session history turned on in the Pushary Mac app")
HELPER_ENVIRONMENT_NAMES = frozenset({
    "HOME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
    "SYSTEMROOT", "PATHEXT", "COMSPEC", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
    "PUSHARY_BASE_URL", "PUSHARY_API_URL", "PUSHARY_CONFIG_FILE", "PUSHARY_TRANSCRIPTS", "PUSHARY_TRANSCRIPT_REGISTRY_DIR",
})
NATIVE_HELPER_NAME = "pushary-native-transcripts"
PUSHARY_APP_NAME = "Pushary.app"
PUSHARY_APP_HELPER = Path("Contents") / "Helpers" / NATIVE_HELPER_NAME
SYSTEM_APPLICATIONS = Path("/Applications")
CLI_HELPER_NAME = "pushary-transcript-register"
NPM_PATH_MARKER = ("@npmcli", "run-script", "lib", "node-gyp-bin")
ONE_COMMAND_BIN_FOLDER = ("node_modules", ".bin")
CLI_HELPER_RECORD = "hermes-history-helper.json"
CLI_HELPER_RECORD_VERSION = 1
CLI_HELPER_RECORD_MAX_BYTES = 8192
CLI_HELPER_RECORD_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


class HistoryTooLarge(ValueError):
    pass


class _Authorization(NamedTuple):
    inputs: tuple[object, ...]
    expires_at: float
    command: list[str] | None


_workers: dict[tuple[str, str], tuple[threading.Event, threading.Thread]] = {}
_authorizations: dict[str, _Authorization] = {}
_lock = threading.Lock()
_next_prune_at = 0.0
_history_not_allowed_reported = False


def _visible_text(content: object, role: str) -> list[dict[str, str]]:
    from agent.agent_runtime_helpers import strip_think_blocks
    from agent.memory_context import fence_recalled_context
    from agent.redact import redact_for_egress

    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [block["text"] for block in content if isinstance(block, dict)
                 and block.get("type") in ("text", "input_text", "output_text")
                 and not block.get("thought") and isinstance(block.get("text"), str)]
    else:
        return []
    text = "\n".join(parts)
    if role == "assistant":
        text = fence_recalled_context(strip_think_blocks(None, text))
    if not text.strip() or text.lstrip().startswith("[System:"):
        return []
    return [{"type": "text", "text": redact_for_egress(text, urls=True), "visibility": "hermes-visible-text-v1"}]


def normalize_messages(rows: Sequence[object]) -> list[dict[str, object]]:
    messages = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Hermes message")
        if not (row.get("active") or row.get("compacted")):
            continue
        if row.get("role") not in ("user", "assistant"):
            continue
        metadata = row.get("display_metadata")
        if metadata and (not isinstance(metadata, dict) or metadata.get("model_only")):
            continue
        identity = row.get("id")
        stamp = row.get("timestamp")
        if not isinstance(identity, int) or isinstance(identity, bool) or identity <= 0:
            raise ValueError("Invalid Hermes message identity")
        if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp <= 0:
            raise ValueError("Invalid Hermes message timestamp")
        from agent.compaction_display import project_compaction_message_for_display
        projected = project_compaction_message_for_display(row)
        if not projected or projected.get("_compressed_summary"):
            continue
        role = projected.get("role")
        if role not in ("user", "assistant"):
            continue
        value = projected.get("content")
        if role == "user" and projected.get("display_kind") == "steer":
            from agent.conversation_compression import _extract_steer_text_from_message
            value = _extract_steer_text_from_message(projected) or value
        elif projected.get("display_kind"):
            continue
        content = _visible_text(value, role)
        if not content:
            continue
        messages.append({
            "id": f"hermes:{identity}", "role": role,
            "timestamp": datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z"),
            "content": content,
        })
    return messages


def _require_primary_lineage(lineage: Sequence[str], root: dict[str, object] | None) -> None:
    if not lineage or len(lineage) > MAX_LINEAGE_SEGMENTS:
        raise ValueError("Unsupported Hermes compression lineage")
    if not root or root.get("parent_session_id") or root.get("source") in ("subagent", "tool"):
        raise ValueError("Child history is not a primary conversation")


def _row_size(row: dict[str, object]) -> int:
    return sum(len(str(value).encode("utf-8", "surrogatepass")) for value in row.values() if value is not None)


def _page_rows(store: Persistence, session_id: str, deadline: float) -> list[dict[str, object]]:
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    rows: list[dict[str, object]] = []
    size = 0
    while True:
        page = store.messages.read_transcript(
            session_id, TranscriptRead(view=TranscriptView.DISPLAY, limit=PAGE_ROWS, offset=len(rows)))
        wire_rows = [row.as_wire_row() for row in page]
        size += sum(map(_row_size, wire_rows))
        rows.extend(wire_rows)
        if len(rows) > MAX_DATABASE_ROWS or size > MAX_DATABASE_BYTES:
            raise HistoryTooLarge("Hermes history exceeds the bounded reader limit")
        if len(page) < PAGE_ROWS:
            return rows
        if time.monotonic() > deadline:
            raise TimeoutError("Hermes history read passed its deadline")


def _whole_display_rows(store: Persistence, session_id: str) -> list[dict[str, object]]:
    from persistence.conversation.messages import TranscriptRead, TranscriptView

    page = store.messages.read_transcript(session_id, TranscriptRead(view=TranscriptView.DISPLAY, include_lineage=True))
    rows = [row.as_wire_row() for row in page]
    if len(rows) > MAX_DATABASE_ROWS or sum(map(_row_size, rows)) > MAX_DATABASE_BYTES:
        raise HistoryTooLarge("Hermes history exceeds the bounded reader limit")
    return rows


def _require_bounded_rows(store: Persistence, session_id: str) -> None:
    from persistence.conversation.messages import ResumeTooLarge

    try:
        store.messages.assert_resume_safe(session_id, max_messages=MAX_DATABASE_ROWS)
    except ResumeTooLarge as refusal:
        raise HistoryTooLarge("Hermes history exceeds the bounded reader limit") from refusal


class _ConversationState(NamedTuple):
    revision: object
    stored_rows: tuple[int, int, int]
    displayed_messages: tuple[int, ...]
    active_messages: tuple[tuple[int, ...], ...]


def _conversation_state(store: Persistence, session_id: str) -> _ConversationState:
    revision = store.messages.conversation_revision(session_id, include_lineage=True)
    lineage = revision.lineage_ids
    return _ConversationState(
        revision,
        store.messages.transcript_cursor_state(session_id, revision.max_active_id, lineage),
        tuple(store.messages.display_count(segment) for segment in lineage),
        tuple(store.messages.active_message_ids(segment) for segment in lineage),
    )


def _display_rows(store: Persistence, session_id: str, deadline: float) -> list[dict[str, object]]:
    if store.sessions.get(session_id) is None:
        raise ValueError("Hermes session is not in this profile")
    lineage = store.lineage.resume_lineage_ids(session_id)
    root = store.sessions.get(lineage[0]) if lineage else None
    _require_primary_lineage(lineage, root.as_session_row() if root else None)
    if len(lineage) == 1 and store.messages.display_index_complete(session_id):
        return _page_rows(store, session_id, deadline)
    return _whole_display_rows(store, session_id)


def _read_through_storage_interface(store: Persistence, session_id: str) -> list[dict[str, object]]:
    deadline = time.monotonic() + READ_DEADLINE_SECONDS
    for _ in range(MAX_SNAPSHOT_ATTEMPTS):
        refusal: ValueError | None = None
        rows: list[dict[str, object]] = []
        with store.messages.read_snapshot():
            _require_bounded_rows(store, session_id)
            before = _conversation_state(store, session_id)
            try:
                rows = _display_rows(store, session_id, deadline)
            except HistoryTooLarge:
                raise
            except ValueError as error:
                refusal = error
            unchanged = _conversation_state(store, session_id) == before
        if unchanged and refusal is not None:
            raise refusal
        if unchanged:
            return rows
        if time.monotonic() > deadline:
            break
    raise TimeoutError("Hermes history kept changing while it was read")


def _read_through_session_database(database_path: Path, session_id: str) -> list[dict[str, object]]:
    from hermes_state import SessionDB

    database = SessionDB(db_path=database_path, read_only=True)
    try:
        connection = database._conn
        deadline = time.monotonic() + READ_DEADLINE_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        connection.execute("BEGIN")
        if database.get_session(session_id) is None:
            raise ValueError("Hermes session is not in this profile")
        lineage = database._resume_lineage_ids(session_id)
        _require_primary_lineage(lineage, database.get_session(lineage[0]) if lineage else None)
        columns = [row[1] for row in connection.execute("PRAGMA table_info(messages)")]
        required = {"id", "session_id", "role", "content", "timestamp", "active", "compacted", "display_kind", "message_uid"}
        if not required.issubset(columns):
            raise ValueError("Unsupported Hermes history schema")
        identifiers = ['"' + column.replace('"', '""') + '"' for column in columns]
        row_bytes = " + ".join(f"COALESCE(length(CAST({column} AS BLOB)), 0)" for column in identifiers)
        placeholders = ",".join("?" for _ in lineage)
        count, size = connection.execute(
            f"SELECT COUNT(*), SUM({row_bytes}) FROM messages WHERE session_id IN ({placeholders})", lineage
        ).fetchone()
        if count > MAX_DATABASE_ROWS or (size or 0) > MAX_DATABASE_BYTES:
            raise HistoryTooLarge("Hermes history exceeds the bounded reader limit")
        return database.get_messages(session_id, include_compacted=True, include_ancestors=True, limit=MAX_DATABASE_ROWS)
    finally:
        database.close()


def _has_storage_interface() -> bool:
    return importlib.util.find_spec("persistence_assembly") is not None


def read_display_history(database_path: Path, session_id: str) -> list[dict[str, object]]:
    if not _has_storage_interface():
        return normalize_messages(_read_through_session_database(database_path, session_id))
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(database_path, patience_s=READ_DEADLINE_SECONDS) as store:
        return normalize_messages(_read_through_storage_interface(store, session_id))


def write_snapshot(path: Path, session_id: str, messages: list[dict[str, object]], error: str | None = None, completed: bool = False) -> None:
    value = {"version": 1, "sessionId": session_id, "updatedAtMs": int(time.time() * 1000), "messages": messages, "completed": completed}
    if error:
        value["error"] = error
    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_SOURCE_BYTES:
        raise ValueError("Hermes history export exceeds its size limit")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".history-")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _helper_environment() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name in HELPER_ENVIRONMENT_NAMES}


def _helper_folder(command: list[str]) -> str | None:
    return os.path.dirname(command[0]) if os.name == "nt" else None


def registration_environment(key: str) -> dict[str, str]:
    return {**_helper_environment(), "PUSHARY_API_KEY": key, "PUSHARY_BASE_URL": api.BASE_URL}


def _cached_pushary_app(root: Path) -> Path | None:
    try:
        lines = (root / "bin" / ".bridge-cache").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return None
    cached = Path(lines[0].strip()) if lines and lines[0].strip() else None
    return cached if cached is not None and cached.is_absolute() else None


def is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _native_helper(root: Path) -> Path | None:
    bridge = (root / "bin" / "pushary-bridge").resolve(strict=True)
    apps = (SYSTEM_APPLICATIONS / PUSHARY_APP_NAME, Path.home() / "Applications" / PUSHARY_APP_NAME, _cached_pushary_app(root))
    candidates = (bridge.parent / NATIVE_HELPER_NAME, *(app / PUSHARY_APP_HELPER for app in apps if app is not None))
    return next((helper for helper in candidates if is_executable_file(helper)), None)


def _is_owner_only_file(info: os.stat_result) -> bool:
    if not stat.S_ISREG(info.st_mode):
        return False
    return info.st_mode & 0o077 == 0 and info.st_uid == os.getuid()


def _owner_only_record_text(path: Path) -> str | None:
    if not stat.S_ISREG(path.lstat().st_mode):
        return None
    with os.fdopen(os.open(path, CLI_HELPER_RECORD_OPEN_FLAGS), "rb") as record:
        info = os.fstat(record.fileno())
        if not _is_owner_only_file(info) or info.st_size > CLI_HELPER_RECORD_MAX_BYTES:
            return None
        return record.read(CLI_HELPER_RECORD_MAX_BYTES + 1).decode("utf-8")


def _is_recorded_command(value: object) -> bool:
    if not isinstance(value, dict) or type(value.get("version")) is not int or value.get("version") != CLI_HELPER_RECORD_VERSION:
        return False
    command = value.get("command")
    return isinstance(command, list) and len(command) == 2 and all(isinstance(part, str) and part for part in command)


def _runnable_recorded_command(command: list[str]) -> list[str] | None:
    runtime, entry = (Path(part) for part in command)
    if not runtime.is_absolute() or not entry.is_absolute() or not is_executable_file(runtime) or not entry.is_file():
        return None
    return [str(runtime), str(entry)]


def recorded_cli_helper(root: Path) -> list[str] | None:
    if os.name == "nt":
        return None
    try:
        text = _owner_only_record_text(root / CLI_HELPER_RECORD)
        value = None if text is None else json.loads(text)
    except (OSError, ValueError, RecursionError):
        return None
    return _runnable_recorded_command(value["command"]) if _is_recorded_command(value) else None


def _ends_with_segments(entry: str, tail: tuple[str, ...]) -> bool:
    segments = tuple(segment.lower() for segment in ntpath.normpath(entry).split("\\") if segment)
    return segments[-len(tail):] == tail


def _path_before_npm_changed_it(entries: list[str]) -> list[str]:
    markers = [index for index, entry in enumerate(entries) if _ends_with_segments(entry, NPM_PATH_MARKER)]
    return entries[markers[-1] + 1:] if markers else entries


def command_on_path(name: str) -> str | None:
    if os.name != "nt":
        return shutil.which(name)
    extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
    for entry in _path_before_npm_changed_it(os.get_exec_path()):
        directory = PureWindowsPath(entry)
        if not directory.is_absolute() or _ends_with_segments(entry, ONE_COMMAND_BIN_FOLDER):
            continue
        for extension in extensions:
            if extension.upper() not in {".EXE", ".COM", ".CMD", ".BAT"}:
                continue
            candidate = str(directory / (name + extension))
            if os.path.isfile(candidate):
                return candidate
    return None


def _cli_helper(root: Path) -> list[str] | None:
    recorded = recorded_cli_helper(root)
    if recorded is not None:
        return recorded
    on_path = command_on_path(CLI_HELPER_NAME)
    return [on_path] if on_path else None


def _registration_command(key: str) -> list[str] | None:
    root = Path.home() / ".pushary"
    try:
        if (root / "native-transcript-consent.json").exists():
            native_helper = _native_helper(root)
            if native_helper is None:
                return None
            helper = [str(native_helper)]
            command = [*helper, "register", "hermes"]
        else:
            helper = _cli_helper(root)
            if helper is None:
                return None
            command = [*helper, "hermes"]
        result = subprocess.run([*helper, "authorize-export"],
                                input=json.dumps({"apiKey": key, "baseUrl": api.BASE_URL}), text=True,
                                env=_helper_environment(), cwd=_helper_folder(helper), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        if result.returncode != 0:
            return None
        authorization = json.loads(result.stdout)
        if not isinstance(authorization, dict) or type(authorization.get("version")) is not int or authorization.get("version") != 1 or authorization.get("authorized") is not True:
            return None
        return command
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _file_state(path: Path | None) -> tuple[int, ...] | None:
    if path is None:
        return None
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _authorization_inputs(key: str) -> tuple[object, ...]:
    root = Path.home() / ".pushary"
    helper = command_on_path(CLI_HELPER_NAME)
    sources = (root / "native-transcript-consent.json", root / "bridge-auth", root / "bridge-auth" / "agent-key.json",
               root / "machine-id", root / "bin" / "pushary-bridge", api.pushary_config_path(),
               Path(helper) if helper else None, root / CLI_HELPER_RECORD if os.name != "nt" else None)
    return (key, api.BASE_URL, os.environ.get("PUSHARY_TRANSCRIPTS"), helper, *(_file_state(source) for source in sources))


def _authorized_command(key: str) -> list[str] | None:
    inputs = _authorization_inputs(key)
    now = time.monotonic()
    with _lock:
        cached = _authorizations.get(key)
    if cached is not None and cached.inputs == inputs and now < cached.expires_at:
        return cached.command
    command = _registration_command(key)
    with _lock:
        _authorizations[key] = _Authorization(inputs, now + AUTHORIZATION_LIFETIME_SECONDS, command)
    return command


def _report_history_not_allowed_once() -> None:
    global _history_not_allowed_reported
    with _lock:
        if _history_not_allowed_reported:
            return
        _history_not_allowed_reported = True
    logger.warning(HISTORY_NOT_ALLOWED_WARNING)


def _history_root() -> Path:
    return Path.home() / ".pushary" / "hermes-history"


def _snapshot_expired(path: Path, now: float) -> bool:
    return now - path.lstat().st_mtime > SNAPSHOT_RETENTION_SECONDS


def _prune_expired_snapshots(root: Path, now: float) -> None:
    try:
        bindings = [entry for entry in root.iterdir() if not entry.is_symlink() and entry.is_dir()]
    except OSError:
        return
    for binding in bindings:
        try:
            snapshots = list(binding.iterdir())
        except OSError:
            continue
        for snapshot in snapshots:
            try:
                if _snapshot_expired(snapshot, now):
                    snapshot.unlink()
            except OSError:
                continue


def _prune_expired_snapshots_periodically() -> None:
    global _next_prune_at
    now = time.monotonic()
    with _lock:
        if now < _next_prune_at:
            return
        _next_prune_at = now + SNAPSHOT_PRUNE_INTERVAL_SECONDS
    _prune_expired_snapshots(_history_root(), time.time())


def _source_state(database_path: Path) -> tuple[object, ...]:
    return (_file_state(database_path), _file_state(database_path.with_name(database_path.name + "-wal")))


def _snapshot_refresh_due(written_at: float | None, now: float) -> bool:
    return written_at is None or not 0 <= now - written_at < SNAPSHOT_REFRESH_SECONDS


def _is_permanent_source_failure(failure: Exception) -> bool:
    return isinstance(failure, ValueError)


def _snapshot_digest(messages: list[dict[str, object]], error: str | None, completed: bool) -> str:
    encoded = json.dumps([messages, error, completed], ensure_ascii=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _write_changed_snapshot(path: Path, session_id: str, messages: list[dict[str, object]], error: str | None,
                            completed: bool, written: str | None, refresh_due: bool) -> str | None:
    digest = _snapshot_digest(messages, error, completed)
    if not refresh_due and digest == written:
        return None
    write_snapshot(path, session_id, messages, error=error, completed=completed)
    return digest


def _key_was_replaced(key: str) -> bool:
    try:
        return api._get_api_key() != key
    except api.MalformedKeyError:
        return True


def _export_loop(database_path: Path, session_id: str, key: str, command: list[str], stop: threading.Event) -> None:
    binding = hashlib.sha256((api.BASE_URL.rstrip("/") + "\0" + key + "\0" + str(database_path)).encode()).hexdigest()
    path = _history_root() / binding / f"{session_id}.json"
    next_registration = 0
    written_at = None
    source_state = None
    written = None
    warned = False
    too_large = False
    revoked = False
    try:
        while True:
            if _key_was_replaced(key) or _authorized_command(key) != command:
                revoked = True
                break
            ending = stop.is_set()
            now = time.time()
            refresh_due = ending or _snapshot_refresh_due(written_at, now)
            current_state = _source_state(database_path)
            if refresh_due or (current_state != source_state and not too_large):
                source_state = current_state
                error = None
                too_large = False
                try:
                    messages = read_display_history(database_path, session_id)
                except Exception as failure:
                    messages, error = [], SOURCE_UNAVAILABLE
                    too_large = isinstance(failure, HistoryTooLarge)
                    if not _is_permanent_source_failure(failure):
                        source_state = None
                try:
                    digest = _write_changed_snapshot(path, session_id, messages, error, ending and error is None, written, refresh_due)
                except ValueError:
                    messages, error = [], SOURCE_UNAVAILABLE
                    digest = _write_changed_snapshot(path, session_id, messages, error, False, written, refresh_due)
                if digest is not None:
                    written, written_at = digest, now
                if error is not None and not warned:
                    logger.warning("[pushary] Hermes history source is unavailable; existing phone history is preserved")
                warned = error is not None
            if ending or time.monotonic() >= next_registration:
                payload = {"session_id": session_id, "cwd": str(database_path.parent), "transcript_path": str(path),
                           "hook_event_name": "SessionEnd" if ending else "SessionStart"}
                result = subprocess.run(command, input=json.dumps(payload), text=True, env=registration_environment(key),
                                        cwd=_helper_folder(command), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=5, check=False)
                if result.returncode != 0:
                    logger.warning("[pushary] Hermes history reader could not register")
                next_registration = time.monotonic() + 60
            if ending:
                break
            stop.wait(POLL_SECONDS)
    except Exception:
        logger.warning("[pushary] Hermes history reader stopped; reopen the session to retry")
    finally:
        if revoked:
            path.unlink(missing_ok=True)
        with _lock:
            _workers.pop((str(database_path), session_id), None)


def start_history(session_id: object, parent_session_id: object = None) -> None:
    if parent_session_id or not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        return
    try:
        from hermes_constants import get_hermes_home

        _prune_expired_snapshots_periodically()
        database_path = (get_hermes_home() / "state.db").resolve()
        identity = (str(database_path), session_id)
        with _lock:
            if identity in _workers or len(_workers) >= 32:
                return
        try:
            key = api._get_api_key()
        except ValueError:
            return
        command = _authorized_command(key)
        if command is None:
            _report_history_not_allowed_once()
            return
        stop = threading.Event()
        context = contextvars.copy_context()
        thread = threading.Thread(target=context.run, args=(_export_loop, database_path, session_id, key, command, stop),
                                  name="pushary-history", daemon=True)
        with _lock:
            if identity in _workers or len(_workers) >= 32:
                return
            _workers[identity] = (stop, thread)
        try:
            thread.start()
        except Exception:
            with _lock:
                _workers.pop(identity, None)
            raise
    except Exception:
        logger.warning("[pushary] Hermes history reader could not start")


def stop_history(session_id: str) -> None:
    try:
        from hermes_constants import get_hermes_home
        database_path = str((get_hermes_home() / "state.db").resolve())
    except Exception:
        return
    with _lock:
        worker = _workers.get((database_path, session_id))
    if worker:
        stop, thread = worker
        stop.set()
        thread.join(timeout=8)
        if thread.is_alive():
            logger.warning("[pushary] Hermes final history export is still pending")
