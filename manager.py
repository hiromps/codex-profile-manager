"""Local Codex account registry, sharing and launcher for Windows."""

import base64
import contextlib
import hashlib
import json
import msvcrt
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import traceback
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

PROJECT = Path(__file__).resolve().parent
INSTALL_DATA = Path(os.environ["LOCALAPPDATA"]) / "CodexProfileManager"
DIRECTORIES = ("rules", "skills", "plugins", "memories", "thread-writer-locks", "mcp-oauth-locks")
LOGS = ("history.jsonl", "session_index.jsonl")
LOCK_DIRS = ("thread-writer-locks", "mcp-oauth-locks")
OPTIONAL_SETTINGS = ("AGENTS.md", "AGENTS.override.md", "hooks.json")
AUTH_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_REFRESH_TOKEN",
            "CODEX_ID_TOKEN", "OPENAI_CODEX_ACCOUNT_ID", "CODEX_AUTH_FILE")
KEEP_OPEN = "--codex-manager-keep-open"
YOLO_FLAG = "--dangerously-bypass-approvals-and-sandbox"
PROFILE_TRANSFER_FORMAT = "codex-profile-manager"
# How each message in Update.ps1 starts, and what the window says instead.
UPDATE_ERRORS = {
    "Close all": "開いているプロファイルの端末（codex-…）を閉じてから、もう一度更新してください。",
    "Install Git": "Git for Windows が必要です。インストールしてから管理画面を開き直してください。",
    "Switch to": "アプリのフォルダーが main 以外のブランチです。main に切り替えてから更新してください。",
    "Local changes": "アプリのフォルダーに未コミットの変更があります。コミットするか退避してから更新してください。",
    "Local commits": "アプリのフォルダーに GitHub にないコミットがあるため、更新を中止しました。",
}


@dataclass(frozen=True)
class Workspace:
    kind: str | None
    name: str | None
    account_id: str = ""

    @property
    def label(self):
        if self.kind == "personal":
            return "個人用ワークスペース"
        if self.name:
            return self.name
        return "組織のワークスペース（名称未取得）" if self.kind == "workspace" else "取得できません"

    @property
    def short_label(self):
        if self.kind == "personal":
            return "個人用"
        if self.name:
            short = self.name.removesuffix("のワークスペース").removesuffix("株式会社")
            return short or self.name
        return "組織" if self.name or self.kind == "workspace" else "取得不可"


@dataclass(frozen=True)
class AccountWorkspaces:
    session_id: str
    current: Workspace | None
    options: tuple[Workspace, ...]


@dataclass(frozen=True)
class UsageWindow:
    bucket: str
    slot: int
    remaining: int
    minutes: int | None
    resets_at: int | None


@dataclass(frozen=True)
class AccountUsage:
    windows: tuple[UsageWindow, ...]
    fetched_at: datetime
    ordinary_allowed: bool | None


@dataclass(frozen=True)
class Favorite:
    id: str
    name: str
    folder: str
    profile: str | None
    workspace_id: str | None
    workspace_label: str | None


@dataclass(frozen=True)
class ModelOption:
    id: str
    label: str
    efforts: tuple[str, ...]


@dataclass(frozen=True)
class ProfileImport:
    added: tuple[str, ...]
    skipped: tuple[str, ...]


def account_workspaces(result):
    active_id = result.get("activeSessionId")
    if not active_id:
        return None
    for session in result.get("sessions", []):
        if session.get("sessionId") != active_id:
            continue
        options = tuple(
            Workspace(item.get("kind"), (item.get("name") or "").strip() or None, item["accountId"])
            for item in session.get("workspaces", []) if item.get("accountId")
        )
        current = next((item for item in options if item.account_id == session.get("selectedWorkspaceAccountId")), None)
        return AccountWorkspaces(active_id, current, options)
    return None


def selected_workspace(result):
    account = account_workspaces(result)
    return account.current if account else None


def usage_windows(result):
    buckets = result.get("rateLimitsByLimitId")
    if not buckets:
        snapshot = result.get("rateLimits")
        buckets = {(snapshot.get("limitId") or "Codex"): snapshot} if snapshot else {}
    return tuple(
        UsageWindow(snapshot.get("limitName") or key, index, max(0, 100 - part["usedPercent"]),
                    part.get("windowDurationMins"), part.get("resetsAt"))
        for key, snapshot in buckets.items()
        for index, part in enumerate((snapshot.get("primary"), snapshot.get("secondary")), 1)
        if part and type(part.get("usedPercent")) is int and part["usedPercent"] >= 0
    )


class AccountRequestError(RuntimeError):
    pass


class AccountServer:
    def __init__(self, process):
        self.process = process
        self.messages = queue.Queue()
        self.login_results = {}
        self.request_id = 0
        self.reader = threading.Thread(target=self.read_messages, daemon=True)
        self.reader.start()

    def read_messages(self):
        try:
            for line in self.process.stdout:
                try:
                    reply = json.loads(line)
                except ValueError:
                    continue
                if isinstance(reply, dict) and ("id" in reply or reply.get("method") == "account/login/completed"):
                    self.messages.put(reply)
        finally:
            self.messages.put(None)

    def send(self, method, params, request_id=None):
        message = {"method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self, deadline):
        try:
            reply = self.messages.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as error:
            raise AccountRequestError("ChatGPTの応答を確認できませんでした。状態を再確認してください。") from error
        if reply is None:
            raise AccountRequestError("Codexとの接続が終了しました。状態を再確認してください。")
        return reply

    def request(self, method, params, *, timeout=18):
        self.request_id += 1
        self.send(method, params, self.request_id)
        deadline = time.monotonic() + timeout
        while True:
            reply = self.receive(deadline)
            if reply.get("id") == self.request_id:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    details = reply.get("error") or {}
                    data = details.get("data") if isinstance(details, dict) else None
                    status = data.get("statusCode") if isinstance(data, dict) else None
                    if status in (401, 500, 502, 503, 504):
                        error = AccountRequestError("Codexの接続を確認してください。")
                        error.category = "AUTH_EXPIRED" if status == 401 else "SERVICE_ERROR"
                        raise error
                    raise AccountRequestError("Codexが処理を完了できませんでした。接続と認証状態を確認してください。")
                return reply["result"]
            if reply.get("method") == "account/login/completed":
                details = reply["params"]
                self.login_results[details.get("loginId")] = details.get("success")

    def wait_for_login(self, login_id):
        deadline = time.monotonic() + 180
        while login_id not in self.login_results:
            reply = self.receive(deadline)
            if reply.get("method") == "account/login/completed":
                details = reply["params"]
                self.login_results[details.get("loginId")] = details.get("success")
        if not self.login_results.pop(login_id):
            raise AccountRequestError("ブラウザー認証を確認できませんでした。ログイン状態を確認してください。")


def lexists(path):
    return os.path.lexists(path)


def stamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def failure_label(error):
    """Name a failure by type, code and call path. Messages can hold paths or account data."""
    codes = (getattr(error, key, None) for key in ("sqlite_errorname", "winerror", "errno"))
    calls = [f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(error.__traceback__)
             if Path(frame.filename).parent == PROJECT]
    return " ".join(filter(None, (type(error).__name__, str(next(filter(None, codes), "")), " > ".join(calls[-4:]))))


def retry_briefly(operation, transient):
    """Repeat an operation for about half a second while another process releases a file."""
    for _ in range(19):
        try:
            return operation()
        except (OSError, sqlite3.OperationalError) as error:
            if not transient(error):
                raise
        time.sleep(0.025)
    return operation()


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        # Windows refuses the replacement while another process is reading the target.
        retry_briefly(lambda: os.replace(temporary, path), lambda error: isinstance(error, PermissionError))
    finally:
        temporary.unlink(missing_ok=True)


def clean_name(name):
    name = name.strip().lower()
    reserved = {"profile", "aux", "con", "prn", "nul", *(f"com{i}" for i in range(10)),
                *(f"lpt{i}" for i in range(10))}
    if name in reserved or not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", name):
        raise ValueError("a～z、数字、ハイフンで指定してください。先頭は英字、24文字までです。")
    return name


def same_path(left, right):
    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def merge_jsonl(target, sources, *, by_id=False):
    selected = {}
    for path in (target, *sources):
        if not path.is_file():
            continue
        for raw in path.read_bytes().splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                selected[raw] = ("", raw)
                continue
            if not isinstance(row, dict):
                selected[raw] = ("", raw)
                continue
            key = row.get("id") if by_id else json.dumps(row, sort_keys=True)
            key = key if isinstance(key, str) else raw
            time = row.get("updated_at" if by_id else "ts", "")
            time = f"{time:020d}" if isinstance(time, int) else str(time)
            if key not in selected or time > selected[key][0]:
                selected[key] = (time, raw)
    result = b"".join(raw + b"\n" for _, raw in sorted(selected.values(), key=lambda x: x[0]))
    if not target.exists() or result != target.read_bytes():
        atomic_write(target, result)


def sql_id(value):
    return '"' + value.replace('"', '""') + '"'


def open_read(path):
    def connect():
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=15)
        try:
            # The first statement maps the WAL index. It fails with an I/O error for a few
            # milliseconds after any Codex process exits. Later statements reuse the mapping.
            db.execute("select 1 from sqlite_master limit 1").fetchone()
        except BaseException:
            db.close()
            raise
        return db

    return retry_briefly(connect, lambda error: getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_IOERR)


def normalize_rollout(raw, roots):
    path = Path(raw)
    for source, destination in roots.items():
        try:
            relative = path.relative_to(source)
        except ValueError:
            continue
        if relative.parts and relative.parts[0] in ("sessions", "archived_sessions"):
            canonical = destination / relative
            if canonical.is_file():
                return canonical
    return path if path.is_file() else None


def merge_index(target, sources, roots, backup):
    """Reconcile only thread metadata. Codex rebuilds projections from the original rollouts."""
    if not target.is_file():
        return
    with contextlib.closing(sqlite3.connect(target, timeout=15)) as db:
        with contextlib.closing(sqlite3.connect(backup, timeout=15)) as copy:
            db.backup(copy)
        db.row_factory = sqlite3.Row
        columns = {row[1] for row in db.execute("pragma table_info(threads)")}
        if not {"id", "rollout_path"} <= columns:
            return
        candidates = {}
        for source in sources:
            if not source.is_file() or same_path(source, target):
                continue
            with contextlib.closing(open_read(source)) as other:
                other.row_factory = sqlite3.Row
                source_columns = {row[1] for row in other.execute("pragma table_info(threads)")}
                if not {"id", "rollout_path"} <= source_columns:
                    continue
                for entry in other.execute("select * from threads"):
                    row = dict(entry)
                    path = normalize_rollout(row["rollout_path"], roots)
                    if path is None:
                        continue
                    row["rollout_path"] = str(path)
                    current = candidates.get(row["id"], {})
                    if (row.get("updated_at") or 0) >= (current.get("updated_at") or 0):
                        candidates[row["id"]] = row
        db.execute("begin immediate")
        with db:
            for row in db.execute("select id, rollout_path from threads").fetchall():
                source = candidates.pop(row["id"], None)
                path = normalize_rollout(row["rollout_path"], roots)
                if path is None and source:
                    path = Path(source["rollout_path"])
                if path and str(path) != row["rollout_path"]:
                    db.execute("update threads set rollout_path = ? where id = ?", (str(path), row["id"]))
            for row in candidates.values():
                values = {k: v for k, v in row.items() if k in columns}
                for key in ("project_id", "thread_section_id", "section_position", "section_entered_at_ms"):
                    values.pop(key, None)
                names = ", ".join(map(sql_id, values))
                placeholders = ", ".join("?" for _ in values)
                db.execute(f"insert or ignore into threads ({names}) values ({placeholders})",
                           tuple(values.values()))


def link(source, target, backup, *, directory=False):
    if same_path(source, target) or (source.is_file() and target.is_file() and source.samefile(target)):
        return
    moved = False
    if lexists(source):
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, backup)
        moved = True
    try:
        if directory:
            # mklink /J creates a junction without administrative privileges.
            cmd = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
            # Pass paths through environment expansion after cmd has parsed its syntax.
            if any(char in str(source) + str(target) for char in '"\r\n'):
                raise ValueError("共有フォルダーのパスに使用できない文字があります。")
            env = dict(os.environ, CPM_LINK_SOURCE=str(source), CPM_LINK_TARGET=str(target))
            result = subprocess.run(
                f'"{cmd}" /d /v:on /c mklink /J "!CPM_LINK_SOURCE!" "!CPM_LINK_TARGET!"',
                executable=cmd, env=env, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode != 0:
                raise OSError(f"ジャンクションを作成できませんでした ({result.returncode})。")
        else:
            os.link(target, source)
    except Exception:
        if moved:
            os.replace(backup, source)
        raise


def copy_missing(source, destination):
    if not source.is_dir() or same_path(source, destination):
        return
    destination.mkdir(parents=True, exist_ok=True)
    for child in source.iterdir():
        if child.is_symlink() or child.is_junction():
            continue
        target = destination / child.name
        if child.is_dir() and not target.is_symlink() and not target.is_junction():
            if not target.exists() or target.is_dir():
                copy_missing(child, target)
        elif child.is_file() and not lexists(target):
            try:
                with child.open("rb") as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
            except FileExistsError:
                pass


class ConversationLocked(ValueError):
    """A Codex process holds the session writer lock."""


class Manager:
    def __init__(self, home=None, data=None, shims=None):
        self.home = home or Path.home()
        self.data = data or INSTALL_DATA
        self.desktop = self.home / ".codex"
        self.registry = self.data / "profiles.json"
        # Installations created before layout version 2 used the old shared home.
        self.legacy = self.registry.is_file() and self.state().get("layout", 1) == 1
        self.shared = self.home / ".codex-b" if self.legacy else self.data / "shared"
        self.session_root = self.desktop if self.legacy else self.shared
        self.sessions = self.session_root / "sessions"
        self.config = self.shared / "config.toml"
        self.shims = shims

    @classmethod
    def installed(cls):
        manager = cls()
        manager.shims = Path(os.environ["APPDATA"]) / "npm" if manager.legacy else manager.data / "bin"
        return manager

    @contextlib.contextmanager
    def lock(self):
        self.data.mkdir(parents=True, exist_ok=True)
        with (self.data / "manager.lock").open("a+b") as guard:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)

    def state(self):
        if self.registry.is_file():
            # Reading fails for a moment while another process replaces the file.
            contents = retry_briefly(lambda: self.registry.read_text(encoding="utf-8"),
                                     lambda error: isinstance(error, PermissionError))
            return json.loads(contents)
        return {"profiles": [], "active": None, "layout": 2}

    def save(self, state):
        atomic_write(self.registry, (json.dumps(state, indent=2) + "\n").encode("utf-8"))

    def profiles(self):
        return self.state()["profiles"]

    def active(self):
        return self.state()["active"]

    def profile_home(self, name):
        name = clean_name(name)
        return self.home / (".codex-" + name) if self.legacy else self.data / "accounts" / name

    def base_layout(self):
        self.shared.mkdir(parents=True, exist_ok=True)
        self.sessions.mkdir(parents=True, exist_ok=True)
        for key in ("archived_sessions", "attachments"):
            self.session_root.joinpath(key).mkdir(exist_ok=True)
        for key in DIRECTORIES:
            self.shared.joinpath(key).mkdir(exist_ok=True)
        if not self.config.exists():
            atomic_write(self.config, b'cli_auth_credentials_store = "file"\n')
        for name in LOGS:
            self.shared.joinpath(name).touch(exist_ok=True)
            self.shared.joinpath(name + ".lock").touch(exist_ok=True)

    def attach(self, name, backup):
        path = self.profile_home(name)
        if path.is_symlink() or path.is_junction():
            raise ValueError("アカウントの保存先は独立したフォルダーにしてください。")
        path.mkdir(parents=True, exist_ok=True)
        auth = path / "auth.json"
        if auth.is_symlink() or (auth.is_file() and auth.stat().st_nlink > 1):
            raise ValueError("認証ファイルがリンクされています。既存の認証設定を確認してください。")
        for key in ("sessions", "archived_sessions", "attachments"):
            destination = self.session_root / key
            copy_missing(path / key, destination)
            link(path / key, destination, backup / key, directory=True)
        if path != self.shared:
            for key in (*(item for item in DIRECTORIES if item not in LOCK_DIRS),
                        *LOGS, *(name + ".lock" for name in LOGS)):
                destination = self.shared / key
                directory = key in DIRECTORIES
                if directory:
                    copy_missing(path / key, destination)
                link(path / key, destination, backup / key, directory=directory)
        self.sync_locks(name, backup)
        self.sync_named_profiles(name, backup)
        return path

    def sync_locks(self, name, backup):
        path = self.profile_home(name)
        pending = []
        for key in LOCK_DIRS:
            try:
                link(path / key, self.shared / key, backup / key, directory=True)
            except PermissionError as error:
                if getattr(error, "winerror", None) not in (5, 32):
                    raise
                pending.append(key)
        return pending

    def guard_resume(self, args, *, include_shared=False):
        if "resume" not in args:
            return
        thread_id = None
        for arg in args[args.index("resume") + 1:]:
            try:
                thread_id = str(uuid.UUID(arg))
                break
            except ValueError:
                continue
        if not thread_id:
            return
        common = self.shared / "thread-writer-locks"
        homes = [self.session_root, *(self.profile_home(name) for name in self.profiles())]
        if include_shared:
            homes.append(self.shared)
        for home in homes:
            directory = home / "thread-writer-locks"
            if not include_shared and same_path(directory, common):
                continue
            try:
                with (directory / (thread_id + ".lock")).open("r+b") as lock:
                    try:
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    except PermissionError as error:
                        raise ConversationLocked("会話は使用中です。共有履歴から分岐できます。") from error
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise ValueError("このセッションは別のCodexで開いています。そちらを閉じてから再開してください。") from error

    def sync_named_profiles(self, name, backup):
        path = self.profile_home(name)
        if path == self.shared:
            return
        local = [*path.glob("*.config.toml"), *(path / name for name in OPTIONAL_SETTINGS)]
        for item in local:
            target = self.shared / item.name
            if not target.exists() and item.is_file():
                atomic_write(target, item.read_bytes())
        common = [self.config, *self.shared.glob("*.config.toml"),
                  *(self.shared / key for key in OPTIONAL_SETTINGS)]
        for target in common:
            if target.is_file():
                self.sync_setting(name, path / target.name, target, backup / target.name)

    def sync_history_links(self, name, backup):
        path = self.profile_home(name)
        if path == self.shared:
            return
        for key in LOGS:
            local, common = path / key, self.shared / key
            if local.is_file() and (not common.is_file() or not local.samefile(common)):
                merge_jsonl(common, [local], by_id=key == "session_index.jsonl")
            elif not common.exists():
                common.touch()
            link(local, common, backup / key)

    def sync_setting(self, name, local, target, backup):
        if local.is_symlink() and same_path(local, target):
            return
        marker = self.data / "settings-sync" / name / target.name
        shared_content = target.read_bytes()
        shared_hash = hashlib.sha256(shared_content).hexdigest()
        previous = marker.read_text(encoding="ascii") if marker.is_file() else None
        linked = local.is_file() and local.samefile(target)
        if not linked:
            if previous and local.is_file() and not local.is_symlink():
                content = local.read_bytes()
                local_hash = hashlib.sha256(content).hexdigest()
                if shared_hash == previous and local_hash != previous:
                    atomic_write(target, content)
                    shared_hash = local_hash
                elif local_hash not in (previous, shared_hash):
                    print(f"Codex Profile Manager: 設定の競合。プロファイル側の変更を {backup} に保存します。",
                          file=sys.stderr)
            link(local, target, backup)
        if previous != shared_hash:
            marker.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(marker, shared_hash.encode("ascii"))

    def shim(self, name):
        if self.shims is None:
            return
        self.shims.mkdir(parents=True, exist_ok=True)
        source = self.data / "launcher.exe"
        target = self.shims / f"codex-{name}.exe"
        payload = source.read_bytes()
        if target.is_file():
            if target.read_bytes() == payload:
                return
            backup = self.data / "backups" / stamp() / target.name
            backup.parent.mkdir(parents=True)
            shutil.copy2(target, backup)
        atomic_write(target, payload)

    def install(self):
        with self.lock():
            state = self.state()
            self.base_layout()
            if not self.registry.is_file():
                self.save(state)
            for name in ("profile", *state["profiles"]):
                self.shim(name)

    def add(self, name):
        name = clean_name(name)
        with self.lock():
            state = self.state()
            if name in state["profiles"]:
                raise ValueError(f"codex-{name} は登録済みです。")
            self.base_layout()
            return self.register_profile(name, state)

    def register_profile(self, name, state):
        backup = self.data / "backups" / stamp() / name
        existing = self.profile_home(name)
        if existing.is_dir() and existing != self.shared:
            for key in LOGS:
                entry = existing / key
                common = self.shared / key
                if entry.is_file() and not same_path(entry, common):
                    backup.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(common, backup / f"previous-shared-{key}")
                    merge_jsonl(common, [entry], by_id=key == "session_index.jsonl")
        path = self.attach(name, backup)
        previous_index = path / "state_5.sqlite"
        if path != self.shared and previous_index.is_file():
            backup.mkdir(parents=True, exist_ok=True)
            merge_index(self.shared / "state_5.sqlite", [previous_index],
                        {path: self.session_root}, backup / "previous-shared-state_5.sqlite")
        self.shim(name)
        state["profiles"] = sorted([*state["profiles"], name])
        state["active"] = state["active"] or name
        self.save(state)
        return path

    def export_profiles(self, path):
        path = Path(path)
        destination = path.resolve()
        if destination.suffix.lower() != ".json" or destination.name.lower() in {
            "auth.json", "profiles.json", "favorites.json",
        }:
            raise ValueError("書き出し用のJSONファイル名を指定してください。")
        state = self.state()
        record = {"format": PROFILE_TRANSFER_FORMAT, "version": 1,
                  "profiles": state["profiles"], "default": state["active"]}
        atomic_write(path, (json.dumps(record, indent=2) + "\n").encode("utf-8"))

    def import_profiles(self, path):
        with Path(path).open("rb") as source:
            contents = source.read(65537)
        if len(contents) > 65536:
            raise ValueError("プロファイル移行ファイルのサイズが上限（64 KB）を超えています。")
        try:
            record = json.loads(contents.decode("utf-8-sig"))
        except (ValueError, UnicodeError, RecursionError) as error:
            raise ValueError("プロファイル移行ファイルを読み込めませんでした。") from error
        if (not isinstance(record, dict) or set(record) != {"format", "version", "profiles", "default"}
                or record["format"] != PROFILE_TRANSFER_FORMAT
                or type(record["version"]) is not int or record["version"] != 1
                or not isinstance(record["profiles"], list)
                or any(not isinstance(name, str) for name in record["profiles"])):
            raise ValueError("対応するCodex Profile Manager移行ファイルを選んでください。")
        names = tuple(clean_name(name) for name in record["profiles"])
        default = record["default"]
        if isinstance(default, str):
            default = clean_name(default)
        if len(set(names)) != len(names) or (default is not None and default not in names):
            raise ValueError("重複したプロファイル名、または無効な既定プロファイルがあります。")

        added, skipped = [], []
        with self.lock():
            state = self.state()
            restore_default = not state["active"]
            if names:
                self.base_layout()
            for name in names:
                if name in state["profiles"]:
                    skipped.append(name)
                    continue
                try:
                    self.register_profile(name, state)
                except (OSError, ValueError, sqlite3.Error) as error:
                    raise RuntimeError(f"codex-{name} を取り込めませんでした。追加済み {len(added)} 件。\n{error}") from error
                added.append(name)
            if restore_default and default is not None and default != state["active"]:
                state["active"] = default
                self.save(state)
        return ProfileImport(tuple(added), tuple(skipped))

    def select(self, name, *, expected=None):
        with self.lock():
            state = self.state()
            if expected is not None and state["active"] != expected:
                return False
            if name not in state["profiles"]:
                raise ValueError("このアカウントは登録されていません。")
            state["active"] = name
            self.save(state)
            return True

    def unregister(self, name):
        with self.lock():
            state = self.state()
            state["profiles"].remove(name)
            if state["active"] == name:
                state["active"] = next(iter(state["profiles"]), None)
            self.save(state)
            if self.shims:
                launcher = self.shims / f"codex-{name}.exe"
                try:
                    if launcher.read_bytes() == (self.data / "launcher.exe").read_bytes():
                        launcher.unlink()
                except (FileNotFoundError, PermissionError):
                    # An open console may still hold the launcher. The registry blocks new launches.
                    pass

    def environment(self, name, original=None):
        source = os.environ if original is None else original
        env = {key: val for key, val in source.items() if key.upper() not in AUTH_ENV}
        env.update(CODEX_HOME=str(self.profile_home(name)), CODEX_SQLITE_HOME=str(self.shared))
        return env

    def resolve(self, name):
        state = self.state()
        if name == "profile":
            name = state["active"]
        if name not in state["profiles"]:
            raise ValueError("アカウントが未登録です。Codex Profile Managerから追加してください。")
        return name

    def command(self, args):
        # Launch the native client to preserve prompts, actual console input and exit status.
        architecture = "arm64" if os.environ.get("PROCESSOR_ARCHITECTURE") == "ARM64" else "x64"
        triple = "aarch64" if architecture == "arm64" else "x86_64"
        relative = (f"node_modules/@openai/codex/node_modules/@openai/codex-win32-{architecture}"
                    f"/vendor/{triple}-pc-windows-msvc/bin/codex.exe")
        npm_shim = shutil.which("codex.cmd")
        npm_root = Path(npm_shim).parent if npm_shim else Path(os.environ["APPDATA"]) / "npm"
        direct = npm_root / relative
        native = str(direct) if direct.is_file() else shutil.which("codex.exe")
        if not native:
            raise FileNotFoundError("Codex CLI本体が見つかりません。")
        return [native, "--no-daemon", "-c", 'cli_auth_credentials_store="file"', *args]

    def run(self, name, args, **options):
        # Per-invocation SQLite location wins over the default. Reject config paths that
        # would silently replace it. Existing unscoped processes can finish independently.
        settings = tomllib.loads(self.config.read_text(encoding="utf-8-sig"))
        if settings.get("sqlite_home"):
            raise ValueError("共通設定の sqlite_home を外してください。履歴の保存先はアプリが指定します。")
        return subprocess.run(self.command(args), env=self.environment(name), **options)

    def status(self, name):
        result = self.run(name, ["login", "status"], capture_output=True, encoding="utf-8",
                          errors="replace", timeout=12, creationflags=subprocess.CREATE_NO_WINDOW)
        logged = result.returncode == 0
        if not logged:
            output = (result.stdout + result.stderr).lower()
            if "not logged in" not in output:
                return ("認証状態を取得できません", "")
        identity = ""
        if logged:
            try:
                tokens = json.loads((self.profile_home(name) / "auth.json").read_bytes())["tokens"]
                payload = tokens["id_token"].split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                email = claims.get("email")
                if isinstance(email, str) and email.isprintable():
                    identity = email[:120]
            except (OSError, KeyError, ValueError, TypeError, IndexError):
                pass
        return ("接続済み" if logged else "未認証", identity)

    def subscription_environment(self, name):
        return {k: v for k, v in self.environment(name).items()
                if not k.upper().startswith(("OPENAI_", "AZURE_OPENAI_", "CODEX_API_"))
                and k.upper() not in ("CODEX_BASE_URL", "CHATGPT_BASE_URL")}

    @contextlib.contextmanager
    def account_server(self, name, *, subscription=False):
        flags = ["-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"'] if subscription else []
        with subprocess.Popen(
            self.command([*flags, "app-server", "--listen", "stdio://"]),
            env=self.subscription_environment(name) if subscription else self.environment(name),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW,
        ) as server:
            rpc = AccountServer(server)
            try:
                rpc.request("initialize", {"clientInfo": {"name": "codex-profile-manager", "version": "1.0"},
                                           "capabilities": {"experimentalApi": True}})
                rpc.send("initialized", {})
                yield rpc
            finally:
                if server.poll() is None:
                    server.kill()
                rpc.reader.join(timeout=1)

    def account_options(self, name):
        try:
            with self.account_server(name) as rpc:
                return account_workspaces(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": True}))
        except (OSError, AccountRequestError):
            return None

    def workspace(self, name):
        result = self.account_options(name)
        return result.current if result else None

    def switch_workspace(self, name, session_id, current_id, target_id, *, open_login=os.startfile):
        with self.account_server(name) as rpc:
            current = account_workspaces(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": True}))
            if not current or not current.current or current.session_id != session_id or current.current.account_id != current_id:
                raise ValueError("ログイン中のワークスペースが変わりました。状態を再確認してください。")
            if target_id not in {option.account_id for option in current.options}:
                raise ValueError("このログインで選べるワークスペースを確認できません。")
            if target_id == current_id:
                return current
            reply = rpc.request("accountSession/switch", {
                "sessionId": session_id, "accountId": target_id, "allowBrowserLogin": True,
            }, timeout=30)
            if "auth_url" in reply:
                url = urlsplit(reply["auth_url"])
                if url.scheme != "https" or not url.hostname or url.username or not reply.get("login_id"):
                    raise AccountRequestError("Codexから返された認証先を確認できませんでした。")
                open_login(reply["auth_url"])
                rpc.wait_for_login(reply["login_id"])
            elif (switched := selected_workspace(reply)) and switched.account_id != target_id:
                raise AccountRequestError("Codexが選択先と異なるワークスペースを返しました。状態を再確認してください。")
        confirmed = self.account_options(name)
        if not confirmed or not confirmed.current or confirmed.current.account_id != target_id:
            raise AccountRequestError("切り替え後のワークスペースを確認できませんでした。状態を再確認してください。")
        return confirmed

    def account_usage(self, name, workspace_id):
        try:
            with self.account_server(name) as rpc:
                before = selected_workspace(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": False}))
                if not before or before.account_id != workspace_id:
                    return None
                result = rpc.request("account/rateLimits/read", {})
                received_id = result.get("accountId")
                if received_id and received_id != workspace_id:
                    return None
                after = selected_workspace(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": False}))
                if not after or after.account_id != workspace_id:
                    return None
        except (OSError, AccountRequestError):
            return None
        windows = usage_windows(result)
        return AccountUsage(windows, datetime.now().astimezone(), result.get("ordinaryUsageAllowed")) if windows else None

    def models(self, name):
        with self.account_server(name) as rpc:
            return tuple(
                ModelOption(item["model"], item["displayName"],
                            tuple(option["reasoningEffort"] for option in item["supportedReasoningEfforts"]))
                for item in rpc.request("model/list", {})["data"]
            )

    def saved_model(self, thread_id):
        with contextlib.closing(open_read(self.shared / "state_5.sqlite")) as db:
            row = db.execute("select model from threads where id = ?", (thread_id,)).fetchone()
        return row[0] if row else None

    def favorites(self):
        path = self.data / "favorites.json"
        if not path.is_file():
            return []
        return [Favorite(**record) for record in json.loads(path.read_text(encoding="utf-8"))]

    def save_favorite(self, name, folder, profile=None, workspace_id=None, workspace_label=None, *, favorite_id=None):
        name = name.strip()
        if not name or not str(folder).strip():
            raise ValueError("案件名と存在する作業フォルダーを指定してください。")
        folder = Path(folder).expanduser().resolve()
        if not folder.is_dir():
            raise ValueError("案件名と存在する作業フォルダーを指定してください。")
        with self.lock():
            if profile and profile not in self.profiles():
                raise ValueError("登録済みのプロファイルを選んでください。")
            if not profile and workspace_id:
                raise ValueError("ワークスペースを固定する場合はプロファイルを指定してください。")
            records = self.favorites()
            item = Favorite(favorite_id or str(uuid.uuid4()), name, str(folder), profile, workspace_id, workspace_label)
            if favorite_id:
                if favorite_id not in {record.id for record in records}:
                    raise ValueError("この案件はすでに削除されています。")
                records = [item if record.id == favorite_id else record for record in records]
            else:
                records.append(item)
            self.write_favorites(records)
            return item

    def delete_favorite(self, favorite_id):
        with self.lock():
            records = self.favorites()
            self.write_favorites([record for record in records if record.id != favorite_id])

    def write_favorites(self, records):
        payload = json.dumps([asdict(record) for record in records], ensure_ascii=False, indent=2)
        atomic_write(self.data / "favorites.json", (payload + "\n").encode("utf-8"))

    def recent(self, search="", *, folder=None):
        path = self.shared / "state_5.sqlite"
        if not path.is_file():
            return []
        with contextlib.closing(open_read(path)) as db:
            pattern = f"%{search.strip()}%"
            rows = db.execute(
                "select id, coalesce(nullif(title,''), nullif(preview,''), id), cwd, "
                "updated_at, archived, rollout_path from threads "
                "where title like ? or preview like ? or cwd like ? or id like ? "
                "order by updated_at desc", (pattern,) * 4
            ).fetchall()
        if folder is not None:
            rows = [row for row in rows if row[2] and same_path(Path(row[2]), folder)]
        return rows


def update_app():
    """Install the latest main from GitHub and return the command that opens the updated app."""
    script = ("[Console]::OutputEncoding = [Text.Encoding]::UTF8; try { & $env:CPM_UPDATE } "
              "catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }")
    # No timeout: stopping halfway through setup is worse than a slow download.
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        env=dict(os.environ, CPM_UPDATE=str(PROJECT / "Update.ps1"), GIT_TERMINAL_PROMPT="0"),
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        lines = result.stderr.strip().splitlines()[-3:]
        known = (text for start, text in UPDATE_ERRORS.items() if lines and lines[-1].startswith(start))
        raise RuntimeError(next(known, "更新できませんでした。インターネット接続を確認して、もう一度お試しください。\n\n"
                                + "\n".join(lines)))
    # The first update of a ZIP install moves the app to another folder.
    python, manager = (INSTALL_DATA / "runtime.txt").read_text(encoding="utf-8-sig").splitlines()
    return [str(Path(python).with_name("pythonw.exe")), str(Path(manager).with_name("app.pyw"))]


def main():
    manager = Manager.installed()
    args = sys.argv[1:]
    if args == ["--install"]:
        manager.install()
        return 0
    if not args:
        return 2
    keep_open = args[0] == KEEP_OPEN
    if keep_open:
        args.pop(0)
    code = 1
    try:
        with manager.lock():
            name = manager.resolve(args[0])
            backup = manager.data / "backups" / stamp() / name
            manager.sync_named_profiles(name, backup)
            manager.sync_history_links(name, backup)
            pending = manager.sync_locks(name, backup)
            manager.guard_resume(args[1:])
        if "resume" in args[1:] and pending:
            print(f"codex-{name}: 以前のCodexウィンドウが使っているセッションは、閉じてから再開してください。",
                  file=sys.stderr)
        try:
            code = manager.run(name, args[1:]).returncode
        finally:
            with manager.lock():
                if name in manager.profiles():
                    backup = manager.data / "backups" / stamp() / name
                    manager.sync_named_profiles(name, backup)
                    manager.sync_history_links(name, backup)
    except KeyboardInterrupt:
        code = 130
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Codex Profile Manager: {error}", file=sys.stderr)
    if keep_open:
        try:
            input("\nEnter で閉じる… ")
        except (KeyboardInterrupt, EOFError):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
