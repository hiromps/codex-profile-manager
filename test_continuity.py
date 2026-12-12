import io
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
