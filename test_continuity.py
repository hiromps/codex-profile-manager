import io
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

import continuity as c


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = Mock(data=Path(tmp.name))
        self.e = c.Engine(self.m)
        self.addCleanup(self.e.db.close)
        self.sid = str(uuid.uuid4())
        self.m.recent.return_value = [(self.sid, "", tmp.name, 0, False, "session")]
        self.account = dict(workspace="org", key="hash", state="AVAILABLE", reset=0)

    def register(self):
        with patch("continuity.inspect_account",return_value=self.account), patch("continuity.snapshot",return_value="clean"):
            self.e.register("local",self.sid)
        return self.e.jobs()[0]

    def test_switch_by_priority(self):
        self.m.active.return_value = "local"
        self.e.cfg.update(monitor=True, auto_switch=True)
        self.e.save()
        with patch("continuity.probe", side_effect=[
                dict(state="WAITING_RESET", reset=time.time()+3600),
                dict(state="UNKNOWN"), dict(state="LOW_QUOTA")]):
            self.e.monitor_once(["local", "unknown", "work", "last"])
        self.m.select.assert_called_once_with("work", expected="local")

    def test_switch_requires_limit_and_usable_target(self):
        self.m.active.return_value = "local"
        self.e.cfg.update(monitor=True, auto_switch=True)
        self.e.save()
        for state in ("NETWORK_ERROR", "LOW_QUOTA", "LIMIT_REACHED"):
            self.e.accounts.clear()
            with patch("continuity.probe", side_effect=[dict(state=state), dict(state="AUTH_EXPIRED")]):
                self.e.monitor_once(["local", "work"])
        self.m.select.assert_not_called()

    def test_quota(self):
        part = dict(usedPercent=100,resetsAt=time.time()+600)
        data = dict(rateLimits=dict(primary=part),ordinaryUsageAllowed=True)
        self.assertEqual(c.classify(data),("WAITING_RESET",part["resetsAt"]))
        for used, state in [(100,"LIMIT_REACHED"),(85,"LOW_QUOTA"),(5,"AVAILABLE")]:
            part.update(usedPercent=used,resetsAt=0)
            self.assertEqual(c.classify(data)[0],state)
        data.pop("ordinaryUsageAllowed")
        self.assertEqual(c.classify(data)[0],"UNKNOWN")

    def test_restart(self):
        job = self.register()
        second = c.Engine(self.m)
        self.addCleanup(second.db.close)
        c.recover(second)
        self.assertEqual(second.jobs()[0]["checkpoint"],job["checkpoint"])
        self.e.db.execute("UPDATE jobs SET state='RUNNING'")
        c.recover(second)
        self.assertEqual(self.e.jobs()[0]["state"],"REVIEW")

    def test_binding(self):
        job = self.register()
        with patch("continuity.inspect_account",return_value=self.account | dict(workspace="other")):
            self.e.start(job)
        self.assertEqual(self.e.jobs()[0]["state"],"REVIEW")
        self.m.command.assert_not_called()

    def test_errors(self):
        error = RuntimeError("SECRET")
        error.category = "SERVICE_ERROR"
        with patch("continuity.inspect_account",side_effect=[TimeoutError(),error]):
            for state in ("NETWORK_ERROR","SERVICE_ERROR"):
                info = c.probe(self.m,"local")
                self.assertEqual(info["state"],state)
                self.e.observe("local",info)
        self.assertNotIn("SECRET",str(list(self.e.db.iterdump())))

    def test_no_account(self):
        rpc = self.m.account_server.return_value = unittest.mock.MagicMock()
        rpc.__enter__.return_value.request.return_value = {"account":None}
        self.assertEqual(c.probe(self.m,"local")["state"],"AUTH_EXPIRED")

    def test_retry_limit(self):
        self.register()
        self.e.db.execute("UPDATE jobs SET tries=4")
        self.e.start(self.e.jobs()[0])
        self.assertEqual(self.e.jobs()[0]["state"],"REVIEW")

    def test_resume_once(self):
        job = self.register()
        proc = Mock(pid=321,stdout=io.BytesIO(b'{"type":"turn.completed"}\n'))
        proc.wait.return_value = 0
        with patch("continuity.inspect_account",return_value=self.account), patch("continuity.snapshot",return_value="clean"), patch("continuity.ProcessGroup"), patch("continuity.sp.Popen",return_value=proc) as launch:
            self.e.start(job)
            self.e.start(job)
            launch.assert_called_once()
            self.assertIn(self.sid,self.m.command.call_args.args[0])
            for _ in range(60):
                if not self.e.running:
                    break
                time.sleep(.05)
            self.assertEqual(self.e.jobs()[0]["state"],"DONE")

    def handoff_job(self):
        self.m.shared = self.m.sessions = self.m.data
        self.m.profiles.return_value = ["b", "a", "c"]
        self.e.cfg.update(monitor=True, auto=True, handoff=True, profiles={"a":[1, True]})
        self.e.save()
        now = int(time.time()) + 1
        path = self.m.data / "session.jsonl"
        meta = dict(id=self.sid, source="cli", cwd=str(self.m.data), creator_account_id="org")
        end = dict(type="task_complete", completed_at=now,
                   error=dict(codex_error_info="usage_limit_exceeded"))
        path.write_text(json.dumps(dict(type="session_meta", payload=meta)) + "\n" +
                        json.dumps(dict(type="event_msg", payload=end)))
        self.assertIsNone(c.stopped_turn(path, self.sid, now+1))
        db = c.sqlite3.connect(self.m.data / "state_5.sqlite")
        db.execute("CREATE TABLE threads(id,cwd,rollout_path,archived,updated_at)")
        db.execute("INSERT INTO threads VALUES(?,?,?,0,?)",(self.sid,str(self.m.data),str(path),now))
        db.commit()
        db.close()
        with patch("continuity.owner",return_value="b"), patch("continuity.snapshot",return_value="clean"):
            for _ in range(2):
                self.e.next_scan = 0
                self.e.discover(self.m.profiles(), self.m.profiles())
        self.assertEqual(len(self.e.jobs()),1)
        self.e.db.execute("UPDATE jobs SET due=0")
        return self.e.jobs()[0]

    def test_handoff_non_default_once(self):
        job = self.handoff_job()
        self.m.active.return_value = "a"
        with patch("continuity.probe",return_value=dict(self.account,workspace="other")), \
             patch("continuity.snapshot",return_value="clean"), patch("continuity.ProcessGroup"), \
             patch("continuity.threading.Thread"), patch("continuity.sp.Popen",return_value=Mock(pid=42)) as run:
            self.e.start(job)
            self.e.start(job)
            run.assert_called_once()
            self.m.subscription_environment.assert_called_once_with("a")
            args = self.m.command.call_args.args[0]
            self.assertIn("resume",args)
            self.assertIn(self.sid,args)
            self.assertIn("workspace-write",args)
            self.m.select.assert_not_called()

    def test_handoff_no_other_workspace(self):
        job = self.handoff_job()
        with patch("continuity.probe",return_value=self.account), patch("continuity.sp.Popen") as run:
            self.e.start(job)
            run.assert_not_called()
            self.assertEqual(self.e.jobs()[0]["state"],"WAIT")

    def test_handoff_locked_forks_once(self):
        job = self.handoff_job()
        child = str(uuid.uuid4())
        events = json.dumps(dict(type="thread.started", thread_id=child)) + '\n{"type":"turn.completed"}\n'
        proc = Mock(pid=42, stdout=io.BytesIO(events.encode()))
        proc.wait.return_value = 0
        self.m.guard_resume.side_effect = c.ConversationLocked()
        with patch("continuity.probe",return_value=dict(self.account,workspace="other")), \
             patch("continuity.snapshot",return_value="clean"), patch("continuity.ProcessGroup"), \
             patch("continuity.sp.Popen",return_value=proc) as run:
            self.e.start(job)
            self.e.start(job)
            run.assert_called_once()
            args = self.m.command.call_args.args[0]
            self.assertEqual(args[-4:-1], ["fork","--json",self.sid])
            for _ in range(60):
                if not self.e.running:
                    break
                time.sleep(.05)
            result = self.e.jobs()[0]
            self.assertEqual(result["state"],"DONE")
            self.assertIn(child,result["reason"])
            self.assertEqual(result["sid"],self.sid)

    def test_completed_fork_does_not_repeat_when_only_files_change(self):
        self.handoff_job()
        previous = json.dumps(dict(rollout="same",digest="before"))
        self.e.db.execute("UPDATE jobs SET state='DONE',git=?", (previous,))
        self.e.next_scan = 0
        current = json.dumps(dict(rollout="same",digest="after"))
        with patch("continuity.owner",return_value="b"), patch("continuity.snapshot",return_value=current):
            self.e.discover(self.m.profiles(),self.m.profiles())
        self.assertEqual(self.e.jobs()[0]["state"],"DONE")

    def test_handoff_locked_and_changed(self):
        job = self.handoff_job()
        with patch("continuity.probe",return_value=dict(self.account,workspace="other")), \
             patch("continuity.snapshot",return_value="changed"), patch("continuity.sp.Popen") as run:
            self.m.guard_resume.side_effect = c.ConversationLocked()
            self.e.start(job)
            self.assertEqual(self.e.jobs()[0]["state"],"REVIEW")
            run.assert_not_called()

    def test_notifications(self):
        self.e.notify = Mock()
        for left in [20,19,10,9]:
            self.e.observe("local",dict(state="LOW_QUOTA",left=left))
        self.assertEqual(self.e.notify.call_count,2)

    def test_settings(self):
        self.e.cfg["days"]=7
        self.e.save()
        self.e.reload()
        self.assertEqual(self.e.cfg["days"],7)
        self.assertFalse(self.e.cfg["auto"])

    def test_git_and_rollout(self):
        import subprocess
        folder = self.m.data
        def git(*args):
            subprocess.check_call(["git",*args],cwd=folder,stdout=subprocess.DEVNULL)
        git("init")
        git("-c","user.name=test","-c","user.email=test@example.invalid","commit","--allow-empty","-m","base")
        rollout = folder / "history.jsonl"
        rollout.write_text(c.json.dumps(dict(type="session_meta",payload=dict(id=self.sid))))
        data = c.snapshot(folder,rollout,self.sid)
        self.assertIn("history.jsonl",data)
        rollout.write_text("{")
        with self.assertRaises(ValueError):
            c.snapshot(folder,rollout,self.sid)

    def test_wait_before_reset(self):
        job = self.register()
        due = time.time()+500
        with patch("continuity.inspect_account",return_value=self.account | dict(state="WAITING_RESET",reset=due)):
            self.e.start(job)
        self.assertEqual(self.e.jobs()[0]["due"],due)
        self.e.start(self.e.jobs()[0])
        self.m.command.assert_not_called()

    def test_backoff(self):
        job = self.register()
        with patch("continuity.inspect_account",side_effect=TimeoutError):
            self.e.start(job)
        current=self.e.jobs()[0]
        self.assertEqual(current["tries"],1)
        self.assertGreater(current["due"],time.time())
        self.m.command.assert_not_called()
