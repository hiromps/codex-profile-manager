"""Local, opt-in supervision of explicitly authorized history entries."""
import hashlib
import json
import sqlite3
import subprocess as sp
import threading
import time
import uuid
from pathlib import Path

from manager import account_workspaces, usage_windows

FLAGS = sp.CREATE_NO_WINDOW
DEFAULTS = dict(monitor=False, auto=False, auto_switch=False, background=False, startup=False,
                interval=300, retries=3, days=30, muted=[], profiles={})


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
                raise ValueError()
            session = account_workspaces(rpc.request("accountSession/list", {"refreshWorkspaceMetadata": False}))
            if not session or not session.current:
                raise ValueError()
            key = hashlib.sha256(session.session_id.encode()).hexdigest()
            return key, session.current, info.get("planType")

        first = identity()
        if not first:
            return dict(state="AUTH_EXPIRED")
        result = rpc.request("account/rateLimits/read", {})
        key, workspace, plan = first
        if first != identity() or result.get("accountId") != workspace.account_id:
            raise ValueError()
        state, reset = classify(result)
        windows = usage_windows(result)
        return dict(state=state, reset=reset, key=key, workspace=workspace.account_id,
                    label=workspace.label, plan=plan, windows=windows,
                    left=min((w.remaining for w in windows), default=None))


def snapshot(folder, rollout, sid):
    path = Path(folder)
    if not path.is_dir() or not Path(rollout).is_file():
        raise ValueError()
    digest = hashlib.sha256()
    found = False
    with open(rollout, "rb") as stream:
        for line in stream:
            if line.strip():
                record = json.loads(line)
                digest.update(line)
                if record.get("type") == "session_meta":
                    if record["payload"]["id"] != sid:
                        raise ValueError()
                    found = True
    if not found:
        raise ValueError()

    def git(*args):
        return sp.check_output(["git", "--no-optional-locks", *args], cwd=path,
                               stderr=sp.DEVNULL, creationflags=FLAGS, timeout=20)
    root = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
    for parent in (path.resolve(), *path.resolve().parents):
        if (parent / ".codex/config.toml").exists():
            raise ValueError()
        if parent == root:
            break
    lock = path / git("rev-parse", "--git-path", "index.lock").decode().strip()
    if lock.exists():
        raise ValueError()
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

        self.notify = lambda event, name: None
        self.reload()

    def reload(self):
        row = self.db.execute("SELECT value FROM settings").fetchone()
        self.cfg = DEFAULTS | (json.loads(row[0]) if row else {"profiles": {}})

    def save(self):
        self.db.execute("REPLACE INTO settings VALUES(1,?)", (json.dumps(self.cfg),))

    def jobs(self):
        return self.db.execute("SELECT * FROM jobs ORDER BY created DESC").fetchall()

    def log(self, event, name, sid="", level="INFO", error="", code=None):
        self.db.execute("""INSERT INTO events VALUES(?,?,?,?,?,?,?,?,coalesce(
            (SELECT tries FROM jobs WHERE sid=?),0))""",
            (time.time(), level, event, name, sid, "失敗" if error else "記録", code, error, sid))
        self.db.execute("DELETE FROM events WHERE at<?", (time.time()-86400*self.cfg["days"],))
        if event not in self.cfg["muted"]:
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
                if (self.cfg["monitor"] and self.cfg["auto_switch"] and options == self.cfg["profiles"]
                        and self.manager.select(target, expected=active)):
                    self.notify("default_changed", (active, target))
                    self.log("自動切り替え", target)
                return
            return

    def register(self, name, sid):
        sid = str(uuid.UUID(sid))
        a = inspect_account(self.manager, name)
        row = next(r for r in self.manager.recent("") if r[0] == sid and not r[4])
        folder, rollout = row[2], row[5]
        git = snapshot(folder, rollout, sid)
        self.db.execute("""INSERT INTO jobs(sid,checkpoint,created,profile,workspace,identity,
          folder,rollout,state,reason,due,git) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
          (sid, uuid.uuid4().hex, time.time(), name, a["workspace"], a["key"],
           folder, rollout, "WAIT", a["state"], a["reset"], git))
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
            self.manager.guard_resume(["resume", sid])
            if snapshot(job["folder"], job["rollout"], sid) != job["git"]:
                raise ValueError()
            args = ["-c", "forced_chatgpt_workspace_id=" + json.dumps(job["workspace"]),"-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"',
                    "exec", "--ignore-user-config", "--sandbox", "read-only", "resume",
                    "--json", sid, "直前の依頼の未完了部分を読み取り専用で続け、変更案を報告してください。外部操作は禁止です。"]
            proc = sp.Popen(self.manager.command(args), cwd=job["folder"],
                            env=self.manager.subscription_environment(name), creationflags=FLAGS,
                            stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL)
        except Exception:
            self.fail(job, "認証・権限・CLI・Git・履歴を確認し、共有履歴から手動再開してください")
            return
        try:
            group = ProcessGroup(proc)
        except Exception:
            group = None
        self.running[sid] = proc
        self.db.execute("UPDATE jobs SET state='RUNNING',pid=?,tries=tries+1 WHERE sid=?",
                        (proc.pid, sid))
        self.log("再開開始", name, sid)
        threading.Thread(target=self.watch, args=(proc, job, group), daemon=True).start()

    def fail(self, job, reason):
        self.db.execute("UPDATE jobs SET state='REVIEW',error=? WHERE sid=?", (reason, job["sid"]))
        self.log("要確認", job["profile"], job["sid"], "ERROR", reason)

    def watch(self, proc, job, group):
        success = False
        with proc.stdout:
            for line in proc.stdout:
                try:
                    success = success or json.loads(line).get("type") == "turn.completed"
                except (ValueError, AttributeError):
                    continue
        code = proc.wait()
        sid, name = job["sid"], job["profile"]
        worker = Engine(self.manager)
        worker.notify = self.notify
        try:
            if group is None:
                raise ValueError()
            deadline = time.monotonic() + 30
            while not group.idle():
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                time.sleep(0.5)
            state, reason, due = "DONE", "正常終了", 0
            before = snapshot(job["folder"], job["rollout"], sid)
            time.sleep(1)
            if before != snapshot(job["folder"], job["rollout"], sid):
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
            worker.fail(job, "再開失敗。履歴とプロセスを確認してください")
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


def supervise(engine, commands, notices):
    import msvcrt
    with (engine.manager.data / "monitor.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            notices.put(("エラー", "別の画面で監視中です。監視操作は先に開いた画面で行ってください"))
            notices.put(("secondary", ""))
            return
        recover(engine)
        while True:
            try:
                engine.reload()
                if not commands.empty():
                    op, args = commands.get()
                    if op == "exit":
                        if engine.running:
                            notices.put(("エラー", "管理中の処理が終了するまでお待ちください"))
                            continue
                        notices.put(("exit", ""))
                        return
                    if op == "register":
                        engine.register(*args)
                    elif op == "switch":
                        engine.log("切り替え", *args)
                    elif not engine.action(*args):
                        notices.put(("エラー", "実行中の処理は停止できません"))
                cfg = engine.cfg
                options = cfg["profiles"]
                names = sorted(engine.manager.profiles(), key=lambda n: options.get(n, [100])[0])
                enabled = [n for n in names if options.get(n, [100, True])[1]]
                if cfg["monitor"]:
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
                        if job["state"] == "WAIT" and engine.accounts.get(name, {}).get("reset",0) > time.time():
                            continue
                        engine.start(job)
                        break
            except Exception:
                notices.put(("エラー", "登録・監視失敗。重複、ログイン、Git、履歴、保存先を確認してください"))
                time.sleep(10)
            time.sleep(1)
