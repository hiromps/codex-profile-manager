"""Local, opt-in supervision of explicitly authorized history entries."""
import base64
import hashlib
from contextlib import closing, suppress
import json
import sqlite3
import subprocess as sp
import tempfile
import threading
import time
import uuid
from pathlib import Path

from manager import (AccountRequestError, ConversationLocked, YOLO_FLAG, account_workspaces, failure_label,
                     open_read, usage_windows)

FLAGS = sp.CREATE_NO_WINDOW
RETRY_AFTER = 10
ALERT_AFTER = 3
DEFAULTS = dict(monitor=False, auto=False, auto_switch=False, background=False, startup=False,
                interval=300, retries=3, days=30, muted=[], profiles={}, handoff=False, since=0,
                prefer_capacity=False)


class Refused(ValueError):
    """A check failed. The message is written for the user and names no path or account."""


def reverse_records(stream):
    """Read complete JSONL records from the end, including large command results."""
    pos = stream.seek(0, 2)
    tail = b""
    while pos:
        size = min(65536, pos)
        pos -= size
        stream.seek(pos)
        parts = (stream.read(size) + tail).split(b"\n")
        tail = parts[0]
        for line in reversed(parts[1:]):
            if line.strip():
                yield json.loads(line)
    if tail.strip():
        yield json.loads(tail)


def shared_rollout(sessions, rollout):
    """Resolve junctions and compare actual directories, including Windows extended paths."""
    path = Path(rollout).resolve(strict=True)
    root = sessions.resolve(strict=True)
    if path.is_relative_to(root) or any(parent.samefile(root) for parent in path.parents):
        return path
    raise ValueError("History is outside shared sessions")


def stopped_turn(path, sid, since, *, source="cli"):
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        # Commands can finish after task_complete. Never cross a newer turn.
        trailing = set()
        for last in reverse_records(stream):
            end = last["payload"]
            if last["type"] != "event_msg":
                return None
            if end["type"] == "task_complete":
                break
            if end["type"] not in ("item_completed", "token_count") or end.get("thread_id", sid) != sid:
                return None
            if end.get("turn_id"):
                trailing.add(end["turn_id"])
        else:
            return None
    meta, end = first["payload"], last["payload"]
    error = end.get("error") or {}
    if (first["type"] == "session_meta" and meta["id"] == sid and meta["source"] == source
            and (not trailing or trailing == {end.get("turn_id")})
            and end.get("completed_at", 0) >= since and isinstance(error, dict)
            and (error.get("codex_error_info") == "usage_limit_exceeded"
                 or error.get("message", "").lower().startswith("your workspace is out of credits"))):
        return meta


def owner(manager, names, meta):
    matches = []
    for name in names:
        try:
            tokens = json.loads((manager.profile_home(name) / "auth.json").read_bytes())["tokens"]
            body = tokens["id_token"].split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(body + "==="))["https://api.openai.com/auth"]
            if (meta.get("creator_account_id") and meta.get("creator_user_id")
                    and tokens["account_id"] == meta["creator_account_id"]
                    and claims["chatgpt_user_id"] == meta["creator_user_id"]):
                matches.append(name)
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
    return matches[0] if len(matches) == 1 else None


def handoff_enabled(cfg):
    return all(cfg[k] for k in ("monitor", "auto", "handoff", "since"))


def classify(result):
    windows = usage_windows(result)
    empty = [w for w in windows if w.remaining == 0]
    if empty:
        reset = max((w.resets_at or 0 for w in empty), default=0)
        return ("WAITING_RESET" if reset > time.time() else "LIMIT_REACHED", reset)
    if not windows or result.get("ordinaryUsageAllowed") is not True:
        return "UNKNOWN", 0
    return ("LOW_QUOTA" if min(w.remaining for w in windows) <= 20 else "AVAILABLE", 0)


def inspect_account(manager, name):
    with manager.account_server(name, subscription=True) as rpc:
        def identity():
            info = rpc.request("account/read", {}).get("account")
            if not info:
                return None
            if info["type"] != "chatgpt":
                raise Refused("ChatGPTアカウントでログインしたプロファイルを選んでください。")
            session = account_workspaces(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": False}))
            if not session or not session.current:
                raise Refused("現在のワークスペースを確認できません。「状態を再確認」を押してください。")
            key = hashlib.sha256(session.session_id.encode()).hexdigest()
            return key, session.current, info.get("planType")

        first = identity()
        if not first:
            return dict(state="AUTH_EXPIRED")
        result = rpc.request("account/rateLimits/read", {})
        key, workspace, plan = first
        if first != identity() or result.get("accountId") != workspace.account_id:
            raise Refused("確認中にワークスペースが変わりました。もう一度お試しください。")
        state, reset = classify(result)
        windows = usage_windows(result)
        return dict(state=state, reset=reset, key=key, workspace=workspace.account_id,
                    label=workspace.label, plan=plan, windows=windows,
                    left=min((w.remaining for w in windows), default=None))


def snapshot(folder, rollout, sid):
    path = Path(folder)
    if not path.is_dir() or not Path(rollout).is_file():
        raise Refused("作業フォルダーか会話の履歴ファイルが見つかりません。")
    digest = hashlib.sha256()
    found = False
    with open(rollout, "rb") as stream:
        for line in stream:
            if line.strip():
                record = json.loads(line)
                digest.update(line)
                if record.get("type") == "session_meta":
                    if record["payload"]["id"] != sid:
                        raise Refused("履歴ファイルの内容が選んだ会話と一致しません。")
                    found = True
    if not found:
        raise Refused("履歴ファイルから会話を確認できません。")

    def git(*args):
        try:
            return sp.check_output(["git", "--no-optional-locks", *args], cwd=path,
                                   stderr=sp.DEVNULL, creationflags=FLAGS, timeout=20)
        except (OSError, sp.SubprocessError) as error:
            raise Refused("作業フォルダーがコミット済みのGit案件か確認してください。") from error
    root = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
    for parent in (path.resolve(), *path.resolve().parents):
        if (parent / ".codex/config.toml").exists():
            raise Refused("案件内に .codex/config.toml があるため継続管理の対象外です。")
        if parent.samefile(root):
            break
    lock = path / git("rev-parse", "--git-path", "index.lock").decode().strip()
    if lock.exists():
        raise Refused("Gitの操作中です。終わってからもう一度お試しください。")
    status = git("status", "--porcelain", "-uall").decode(errors="replace")
    diff = git("diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")
    return json.dumps(dict(rollout=digest.hexdigest(), head=git("rev-parse", "HEAD").decode().strip(), branch=git("branch", "--show-current").decode().strip(),
                           status=status, digest=hashlib.sha256(diff).hexdigest(),
                           size=Path(rollout).stat().st_size), ensure_ascii=False)


class ProcessGroup:
    def __init__(self, proc):
        import ctypes as c
        self.api = c.WinDLL("kernel32")
        self.api.CreateJobObjectW.restype = c.c_void_p
        self.handle = c.c_void_p(self.api.CreateJobObjectW(None, None))
        if not self.handle or not self.api.AssignProcessToJobObject(self.handle, c.c_void_p(int(proc._handle))):
            self.close()
            raise OSError()

    def idle(self):
        import ctypes as c
        counters = (c.c_ulong * 12)()
        if not self.api.QueryInformationJobObject(self.handle, 1, counters, c.sizeof(counters), None):
            raise OSError()
        return counters[10] == 0

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)


class Engine:
    def __init__(self, manager):
        self.manager = manager
        self.db = sqlite3.connect(manager.data / "continuity.sqlite", timeout=3,
                                  isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS jobs(
          sid TEXT PRIMARY KEY, checkpoint TEXT, created REAL, profile TEXT, workspace TEXT,
          identity TEXT, folder TEXT, rollout TEXT, state TEXT, reason TEXT, due REAL,
          tries INTEGER DEFAULT 0, pid INTEGER, code INTEGER, git TEXT, error TEXT);
        CREATE TABLE IF NOT EXISTS events(
          at REAL, level TEXT, event TEXT, profile TEXT, sid TEXT, result TEXT,
          code INTEGER, summary TEXT, tries INTEGER);
        """)
        self.accounts = {}
        self.running = {}
        self.next_scan = 0
        self.scan_from = 0
        self.notify = lambda event, name: None
        self.reload()

    def reload(self):
        row = self.db.execute("SELECT value FROM settings").fetchone()
        self.cfg = DEFAULTS | (json.loads(row[0]) if row else {"profiles": {}})

    def save(self):
        if not (self.cfg["monitor"] and self.cfg["auto"] and self.cfg["handoff"]):
            self.cfg["since"] = 0
        elif not self.cfg["since"]:
            self.cfg["since"] = time.time()
        self.db.execute("REPLACE INTO settings VALUES(1,?)", (json.dumps(self.cfg),))

    def jobs(self):
        return self.db.execute("SELECT * FROM jobs ORDER BY created DESC").fetchall()

    def log(self, event, name, sid="", level="INFO", error="", code=None, *, notify=True):
        self.db.execute("""INSERT INTO events VALUES(?,?,?,?,?,?,?,?,coalesce(
            (SELECT tries FROM jobs WHERE sid=?),0))""",
            (time.time(), level, event, name, sid, "失敗" if error else "記録", code, error, sid))
        self.db.execute("DELETE FROM events WHERE at<?", (time.time()-86400*self.cfg["days"],))
        if notify and event not in self.cfg["muted"]:
            self.notify(event, name)

    def observe(self, name, info):
        old = self.accounts.get(name, {})
        now = time.time()
        state = info["state"]
        info.update(at=now, next=max(now+self.cfg["interval"], info.get("reset", 0)))
        self.accounts[name] = info
        def threshold(a):
            left = a.get("left")
            return None if left is None or left > 20 or not left else (10 if left <= 10 else 20)
        if threshold(info) and threshold(info) != threshold(old):
            self.log(f"残り{threshold(info)}%", name)
        if state != old.get("state"):
            if state in ("AVAILABLE", "LOW_QUOTA"):
                if old.get("state") in ("LIMIT_REACHED", "WAITING_RESET"):
                    self.log("利用枠回復", name)
            else:
                self.log(state, name, level="WARNING")

    def monitor_once(self, enabled):
        active = self.manager.active() if self.cfg["auto_switch"] else None
        for name in enabled:
            previous = self.accounts.get(name, {})
            due = previous.get("next", 0)
            if name == active and previous:
                due = previous["at"] + self.cfg["interval"]
            if time.time() < due:
                continue
            info = probe(self.manager, name)
            self.observe(name, info)
            if name != active or info["state"] not in ("LIMIT_REACHED", "WAITING_RESET"):
                return
            options = self.cfg["profiles"]
            for target in enabled:
                if target == active:
                    continue
                self.reload()
                if (not self.cfg["monitor"] or not self.cfg["auto_switch"]
                        or options != self.cfg["profiles"] or self.manager.active() != active):
                    return
                candidate = probe(self.manager, target)
                self.observe(target, candidate)
                if candidate["state"] not in ("AVAILABLE", "LOW_QUOTA"):
                    continue
                self.reload()
                if not self.cfg["monitor"] or not self.cfg["auto_switch"] or options != self.cfg["profiles"]:
                    return
                try:
                    switched = self.manager.select(target, expected=active)
                except (OSError, ValueError) as error:
                    self.log("自動切り替え失敗", target, level="ERROR", error=failure_label(error))
                    return
                if switched:
                    self.notify("default_changed", (active, target))
                    self.log("自動切り替え", target)
                return
            return

    def discover(self, names, enabled):
        if not handoff_enabled(self.cfg) or time.time() < self.next_scan:
            return
        self.next_scan = time.time() + 5
        index = self.manager.shared / "state_5.sqlite"
        if not index.exists():
            return
        since = max(self.cfg["since"], self.scan_from)
        scanned_at = time.time()
        with closing(open_read(index)) as db:
            rows = db.execute("""SELECT id,cwd,rollout_path,source FROM threads
                              WHERE archived=0 AND source IN ('cli','exec') AND updated_at>=?""",
                              (int(since),)).fetchall()
            forks = db.execute("""SELECT created_at,rollout_path FROM threads
                               WHERE source IN ('cli','exec') AND created_at>=?""", (int(since),)).fetchall()
        # A user may already have continued an interrupted session in another CLI.
        continued = {}
        for created, file in forks:
            try:
                path = shared_rollout(self.manager.sessions, file)
                with path.open("rb") as stream:
                    parent = json.loads(stream.readline())["payload"].get("forked_from_id")
                if parent:
                    continued[parent] = max(created, continued.get(parent, 0))
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                continue
        for sid, folder, rollout, origin in rows:
            existing = self.db.execute("SELECT state,git,checkpoint FROM jobs WHERE sid=?", (sid,)).fetchone()
            if existing and existing["state"] != "DONE":
                continue
            # exec fork retains its origin even after the user opens it in the CLI.
            # Never opt unrelated scripts or manual read-only jobs into YOLO.
            if origin == "exec":
                if existing:
                    if not existing["checkpoint"].startswith("handoff:"):
                        continue
                elif not self.db.execute("""SELECT 1 FROM events WHERE event='分岐先' AND sid=?
                        UNION ALL SELECT 1 FROM jobs WHERE checkpoint LIKE 'handoff:%' AND reason=? LIMIT 1""",
                        (sid, "分岐先 " + sid)).fetchone():
                    continue
            try:
                path = shared_rollout(self.manager.sessions, rollout)
                if str(uuid.UUID(sid)) != sid:
                    continue
                cutoff = max(since, continued.get(sid, 0) + 1)
                meta = stopped_turn(path, sid, cutoff, source=origin)
                if not meta or not Path(folder).samefile(meta["cwd"]):
                    continue
                source = owner(self.manager, names, meta)
                if source not in enabled:
                    continue
                git = snapshot(folder, rollout, sid)
                # A fork leaves the failed parent turn intact even when it edits the project.
                if existing and json.loads(existing["git"])["rollout"] == json.loads(git)["rollout"]:
                    continue
                if not stopped_turn(path, sid, cutoff, source=origin):
                    continue
            except (ValueError, OSError, IndexError, KeyError, TypeError, AttributeError, sp.SubprocessError):
                continue
            self.db.execute("""INSERT INTO jobs(sid,checkpoint,created,profile,workspace,identity,
              folder,rollout,state,reason,due,git) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(sid) DO UPDATE SET checkpoint=excluded.checkpoint,created=excluded.created,
              profile=excluded.profile,workspace=excluded.workspace,identity='',folder=excluded.folder,
              rollout=excluded.rollout,state='WAIT',reason=excluded.reason,due=excluded.due,
              git=excluded.git,tries=0,code=NULL,error=NULL WHERE jobs.state='DONE'""",
              (sid, "handoff:" + source, time.time(), source, meta["creator_account_id"], "",
               folder, rollout, "WAIT", "別アカウントを確認", time.time()+3, git))
            self.log("利用上限を検知", source, sid)
        self.scan_from = scanned_at - 60

    def choose_target(self, job):
        source = job["checkpoint"].split(":", 1)[1]
        options = self.cfg["profiles"]
        names = sorted(self.manager.profiles(), key=lambda n: options.get(n, [100])[0])
        def enabled(name):
            rank, active = options.get(name, [100, True])
            return active and rank > 0
        if not handoff_enabled(self.cfg) or source not in names or not enabled(source):
            raise ValueError()
        best = None
        capacity = self.cfg["prefer_capacity"]
        for name in names:
            if name == source or not enabled(name):
                continue
            info = probe(self.manager, name)
            self.observe(name, info)
            if info["state"] not in ("AVAILABLE", "LOW_QUOTA") or info["workspace"] == job["workspace"]:
                continue
            if not capacity:
                best = name, info
                break
            if info["state"] == "AVAILABLE" and (best is None or info["left"] > best[1]["left"]):
                best = name, info
        self.reload()
        if not handoff_enabled(self.cfg) or options != self.cfg["profiles"] or capacity != self.cfg["prefer_capacity"]:
            raise ValueError()
        return best

    def register(self, name, sid):
        sid = str(uuid.UUID(sid))
        a = inspect_account(self.manager, name)
        if a["state"] == "AUTH_EXPIRED":
            raise Refused("ログインの有効期限が切れています。このプロファイルでログインし直してください。")
        row = next((r for r in self.manager.recent("") if r[0] == sid and not r[4]), None)
        if not row:
            raise Refused("共有履歴にこの会話が見つかりません。保管済みの会話は登録できません。")
        folder, rollout = row[2], row[5]
        git = snapshot(folder, rollout, sid)
        try:
            self.db.execute("""INSERT INTO jobs(sid,checkpoint,created,profile,workspace,identity,
              folder,rollout,state,reason,due,git) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
              (sid, uuid.uuid4().hex, time.time(), name, a["workspace"], a["key"],
               folder, rollout, "WAIT", a["state"], a["reset"], git))
        except sqlite3.IntegrityError as error:
            raise Refused("この会話は登録済みです。「継続管理」の「セッション」で状態を確認してください。") from error
        self.observe(name, a)
        self.log("保存完了", name, sid)

    def action(self, sid, state):
        return self.db.execute("""UPDATE jobs SET state=?,due=0,tries=0
          WHERE sid=? AND state NOT IN ('RUNNING','CHECKING')""", (state, sid)).rowcount

    def start(self, job):
        sid, name = job["sid"], job["profile"]
        if job["state"] == "WAIT" and job["tries"] > self.cfg["retries"]:
            self.fail(job, "再試行上限")
            return
        if not self.db.execute("""UPDATE jobs SET state='CHECKING',error=NULL
          WHERE sid=? AND state=? AND due<=? AND state IN ('WAIT','MANUAL')""",
          (sid, job["state"], time.time())).rowcount:
            return
        try:
            self.manager.resolve(name)
            if str(uuid.UUID(sid)) != sid:
                raise ValueError()
            handoff = job["checkpoint"].startswith("handoff:")
            if handoff:
                settings = self.cfg.copy()
                target = self.choose_target(job)
                if not target:
                    self.db.execute("UPDATE jobs SET state='WAIT',reason=?,due=? WHERE sid=?",
                                    ("候補待ち", time.time()+self.cfg["interval"], sid))
                    return
                name, a = target
                job = dict(job, profile=name, workspace=a["workspace"], identity=a["key"])
                self.manager.resolve(name)
            else:
                a = probe(self.manager, name)
                self.observe(name, a)
            if a["state"] in ("NETWORK_ERROR", "SERVICE_ERROR") and job["tries"] < self.cfg["retries"]:
                self.db.execute("UPDATE jobs SET state='WAIT',reason=?,tries=tries+1,due=? WHERE sid=?",
                                (a["state"], time.time()+self.cfg["interval"]*2**job["tries"], sid))
                return
            if (a.get("key"), a.get("workspace")) != (job["identity"], job["workspace"]):
                raise ValueError()
            if a["state"] == "WAITING_RESET":
                self.log("リセット待機", name, sid)
                self.db.execute("UPDATE jobs SET state='WAIT',reason=?,due=? WHERE sid=?",
                                (a["state"], max(a["reset"], time.time()+300), sid))
                return
            if a["state"] not in ("AVAILABLE", "LOW_QUOTA"):
                raise ValueError()
            operation = "resume"
            try:
                self.manager.guard_resume(["resume", sid], include_shared=True)
            except ConversationLocked:
                if not handoff:
                    self.fail(job, "元の会話が使用中です。閉じてから再開するか、共有履歴から分岐してください")
                    return
                operation = "fork"
                job["forked"] = True
            if snapshot(job["folder"], job["rollout"], sid) != job["git"]:
                raise ValueError()
            args = ["-c", "forced_chatgpt_workspace_id=" + json.dumps(job["workspace"]),
                    "-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"',
                    "exec", "--ignore-user-config"]
            if handoff:
                self.reload()
                if not handoff_enabled(self.cfg) or self.cfg != settings:
                    raise ValueError()
                args.extend([operation, YOLO_FLAG])
                prompt = "利用上限で中断した元の依頼を続けてください。現在の作業状態を確認し、完了済みの操作を重複実行せず、残りの実装と検証を進めてください。"
            else:
                args.extend(["--sandbox", "read-only", operation])
                prompt = "直前の依頼の未完了部分を読み取り専用で続け、変更案を報告してください。外部操作は禁止です。"
            args.extend(["--json", sid, prompt])
            errors = tempfile.TemporaryFile()
            try:
                proc = sp.Popen(self.manager.command(args), cwd=job["folder"],
                                env=self.manager.subscription_environment(name), creationflags=FLAGS,
                                stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=errors)
            except Exception:
                errors.close()
                raise
        except Exception:
            self.fail(job, "認証・権限・CLI・Git・履歴を確認し、共有履歴から手動再開してください")
            return
        try:
            group = ProcessGroup(proc)
        except Exception:
            group = None
        self.running[sid] = proc
        self.db.execute("UPDATE jobs SET state='RUNNING',reason='',profile=?,pid=?,tries=tries+1 WHERE sid=?",
                        (name, proc.pid, sid))
        self.log("分岐開始" if operation == "fork" else "再開開始", name, sid)
        threading.Thread(target=self.watch, args=(proc, job, group, errors), daemon=True).start()

    def fail(self, job, reason):
        self.db.execute("UPDATE jobs SET state='REVIEW',error=? WHERE sid=?", (reason, job["sid"]))
        self.log("要確認", job["profile"], job["sid"], "ERROR", reason)

    def watch(self, proc, job, group, errors):
        success = False
        child = None
        forked = "forked" in job.keys() and job["forked"]
        worker = Engine(self.manager)
        worker.notify = self.notify
        with proc.stdout:
            for line in proc.stdout:
                try:
                    event = json.loads(line)
                    if forked and event.get("type") == "thread.started":
                        child = str(uuid.UUID(event.get("thread_id", "")))
                        if child != job["sid"]:
                            worker.log("分岐先", job["profile"], child)
                            worker.db.execute("UPDATE jobs SET reason=? WHERE sid=?", ("分岐先 " + child, job["sid"]))
                    success = success or event.get("type") == "turn.completed"
                except (ValueError, AttributeError, TypeError):
                    continue
        code = proc.wait()
        sid, name = job["sid"], job["profile"]
        with errors:
            errors.seek(max(0, errors.seek(0, 2) - 4096))
            diagnostic = errors.read().lower()
        try:
            if forked:
                if not child or child == sid:
                    raise ValueError()
            if group is None:
                raise ValueError()
            deadline = time.monotonic() + 30
            while not group.idle():
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                time.sleep(0.5)
            state, reason, due = "DONE", "正常終了", 0
            if forked:
                reason = "分岐先 " + child
            before = snapshot(job["folder"], job["rollout"], sid)
            time.sleep(1)
            if before != snapshot(job["folder"], job["rollout"], sid):
                raise ValueError()
            if (code or not success) and job["checkpoint"].startswith("handoff:"):
                raise ValueError()
            if code or not success:
                a = inspect_account(self.manager, name)
                if a["state"] != "WAITING_RESET" or job["tries"] >= worker.cfg["retries"]:
                    raise ValueError()
                state, reason, due = "WAIT", a["state"], a["reset"]
            worker.db.execute("""UPDATE jobs SET state=?,reason=?,due=?,git=?,code=?,pid=NULL,error=NULL
                              WHERE sid=?""", (state, reason, due, before, code, sid))
            worker.log("再開成功" if state == "DONE" else "リセット待機", name, sid, code=code)
        except Exception:
            worker.db.execute("UPDATE jobs SET code=?,pid=NULL WHERE sid=?", (code, sid))
            reason = "再開失敗。履歴とプロセスを確認してください"
            for marker, message in ((b"locked", "会話が使用中です"), (b"no rollout found", "共有履歴が見つかりません"),
                                    (b"sandbox", "サンドボックス設定を確認してください"),
                                    (b"thread/fork failed", "CLIが分岐を拒否しました"),
                                    (b"thread/resume failed", "CLIが再開を拒否しました")):
                if marker in diagnostic:
                    reason = message
                    break
            worker.fail(job, reason)
        finally:
            if group:
                group.close()
            worker.db.close()
            self.running.pop(sid, None)


def probe(manager, name):
    try:
        return inspect_account(manager, name)
    except (ConnectionError, TimeoutError):
        return dict(state="NETWORK_ERROR")
    except Exception as exc:
        return dict(state=getattr(exc, "category", "UNKNOWN"))


def recover(engine):
    for job in engine.jobs():
        if job["state"] in ("CHECKING", "RUNNING", "MANUAL"):
            engine.fail(job, "前回の処理が中断。PIDと共有履歴を確認してください")


def run_command(engine, op, args, notices):
    """Apply one request from the window. The user is waiting, so explain any failure now."""
    try:
        if op == "register":
            engine.register(*args)
        elif op == "switch":
            engine.log("切り替え", *args)
        elif not engine.action(*args):
            raise Refused("実行中の処理は停止できません")
    except Exception as error:
        # Other exception messages can hold paths or account data.
        explained = isinstance(error, (Refused, AccountRequestError))
        notices.put(("エラー", str(error) if explained else f"操作を完了できませんでした。（{failure_label(error)}）"))


def tick(engine):
    """Run one monitoring pass and start at most one job."""
    cfg = engine.cfg
    options = cfg["profiles"]
    names = sorted(engine.manager.profiles(), key=lambda n: options.get(n, [100])[0])
    enabled = [n for n in names if options.get(n, [100, True])[1]]
    if cfg["monitor"]:
        engine.discover(names, enabled)
        engine.monitor_once(enabled)
    for job in engine.jobs():
        if engine.running:
            break
        name = job["profile"]
        if job["state"] not in ("WAIT", "MANUAL"):
            continue
        if name not in names:
            engine.fail(job, "プロファイルを確認してください")
        elif name in enabled and job["due"] <= time.time() and (
                job["state"] == "MANUAL" or cfg["monitor"] and cfg["auto"]):
            if job["checkpoint"].startswith("handoff:"):
                if not handoff_enabled(cfg):
                    continue
            elif job["state"] == "WAIT" and engine.accounts.get(name, {}).get("reset", 0) > time.time():
                continue
            engine.start(job)
            break


def supervise(engine, commands, notices):
    import msvcrt
    with (engine.manager.data / "monitor.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            notices.put(("エラー", "別の Codex Profile Manager が監視中です。先に開いた画面を終了してから開き直してください。"))
            notices.put(("secondary", ""))
            return
        recovered = False
        failures, recorded, retry_at = 0, None, 0
        while True:
            # Commands come first so the window can close even when monitoring keeps failing.
            if not commands.empty():
                op, args = commands.get()
                if op != "exit":
                    run_command(engine, op, args, notices)
                elif engine.running:
                    notices.put(("エラー", "管理中の処理が終了するまでお待ちください"))
                else:
                    notices.put(("exit", args))
                    return
            if time.monotonic() >= retry_at:
                try:
                    engine.reload()
                    if not recovered:
                        recover(engine)
                        recovered = True
                    tick(engine)
                except Exception as error:
                    failures += 1
                    retry_at = time.monotonic() + RETRY_AFTER
                    label = failure_label(error)
                    if label != recorded:
                        recorded = label
                        # The database may be what failed. The alert below still reaches the user.
                        with suppress(sqlite3.Error):
                            engine.log("監視エラー", "", level="ERROR", error=label, notify=False)
                    if failures == ALERT_AFTER:
                        notices.put(("監視エラー", f"監視に続けて失敗しています。自動で再試行します。（{label}）"))
                else:
                    if failures >= ALERT_AFTER:
                        notices.put(("監視を再開", "継続管理は正常に戻りました"))
                    failures, recorded = 0, None
            time.sleep(1)
