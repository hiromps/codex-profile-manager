import io
import json
import queue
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
            self.assertIn("read-only",self.m.command.call_args.args[0])
            self.assertNotIn(c.YOLO_FLAG,self.m.command.call_args.args[0])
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
        db.execute("CREATE TABLE threads(id,cwd,rollout_path,archived,updated_at,created_at,source)")
        db.execute("INSERT INTO threads VALUES(?,?,?,0,?,?,'cli')",(self.sid,str(self.m.data),str(path),now,now))
        db.commit()
        db.close()
        with patch("continuity.owner",return_value="b"), patch("continuity.snapshot",return_value="clean"):
            for _ in range(2):
                self.e.next_scan = 0
                self.e.discover(self.m.profiles(), self.m.profiles())
        self.assertEqual(len(self.e.jobs()),1)
        self.e.db.execute("UPDATE jobs SET due=0")
        return self.e.jobs()[0]

    def test_late_completion(self):
        job = self.handoff_job()
        path = Path(job["rollout"])
        meta, end = map(json.loads, path.read_text().splitlines())
        end["payload"]["turn_id"] = "one"
        late = dict(type="event_msg", payload=dict(type="item_completed", thread_id=self.sid,
                                                    turn_id="one", output="x"*80000))
        def check(*events):
            path.write_text("\n".join(map(json.dumps, (meta,end,*events)))+"\n")
            return c.stopped_turn(path,self.sid,0)
        self.assertTrue(check(late))
        for kind in ["task_started","turn_aborted","task_complete","user_message"]:
            self.assertIsNone(check(late,dict(type="event_msg",payload=dict(type=kind))))
        late["payload"]["turn_id"] = "two"
        self.assertIsNone(check(late))

    def test_skip_parent_already_continued(self):
        self.handoff_job()
        self.e.db.execute("DELETE FROM jobs")
        child = self.m.data / "child.jsonl"
        child.write_text(json.dumps(dict(type="session_meta",payload=dict(forked_from_id=self.sid))))
        db = c.sqlite3.connect(self.m.data / "state_5.sqlite")
        db.execute("INSERT INTO threads VALUES(?,?,?,0,?,?,'cli')",
                   (str(uuid.uuid4()),str(self.m.data),str(child),time.time()+2,time.time()+2))
        db.commit()
        db.close()
        self.e.next_scan = 0
        with patch("continuity.owner",return_value="b"), patch("continuity.snapshot",return_value="clean"):
            self.e.discover(self.m.profiles(), self.m.profiles())
        self.assertFalse(self.e.jobs())

    def test_managed_exec_can_hit_another_limit(self):
        job = self.handoff_job()
        path = Path(job["rollout"])
        meta, end = map(json.loads, path.read_text().splitlines())
        meta["payload"].update(source="exec", forked_from_id=str(uuid.uuid4()))
        end["payload"]["turn_id"] = "later"
        late = dict(type="event_msg", payload=dict(type="item_completed", thread_id=self.sid,
                                                   turn_id="later"))
        path.write_text("\n".join(map(json.dumps, (meta, end, late))) + "\n")
        extended = "\\\\?\\" + str(path.resolve())
        db = c.sqlite3.connect(self.m.data / "state_5.sqlite")
        db.execute("UPDATE threads SET source='exec', rollout_path=?", (extended,))
        db.commit()
        db.close()
        previous = json.dumps(dict(rollout="previous"))
        self.e.db.execute("UPDATE jobs SET state='DONE',git=?", (previous,))
        current_git = json.dumps(dict(rollout="new"))
        with patch("continuity.owner", return_value="a"), patch("continuity.snapshot", return_value=current_git):
            for _ in range(2):
                self.e.next_scan = 0
                self.e.discover(self.m.profiles(), self.m.profiles())
        current = self.e.jobs()[0]
        self.assertEqual((current["checkpoint"], current["state"]), ("handoff:a", "WAIT"))
        self.assertEqual(current["rollout"], extended)
        self.assertEqual(self.e.db.execute("SELECT count(*) FROM events WHERE profile='a'").fetchone()[0], 1)

    def test_only_known_exec_forks_are_eligible(self):
        job = self.handoff_job()
        path = Path(job["rollout"])
        meta, end = map(json.loads, path.read_text().splitlines())
        meta["payload"].update(source="exec", forked_from_id=str(uuid.uuid4()))
        path.write_text("\n".join(map(json.dumps, (meta, end))))
        db = c.sqlite3.connect(self.m.data / "state_5.sqlite")
        db.execute("UPDATE threads SET source='exec'")
        db.commit()
        db.close()
        self.e.db.execute("DELETE FROM jobs")
        with patch("continuity.owner", return_value="a"), patch("continuity.snapshot", return_value="new"):
            self.e.next_scan = 0
            self.e.discover(self.m.profiles(), self.m.profiles())
            self.assertFalse(self.e.jobs())
            self.e.log("分岐先", "a", self.sid)
            self.e.next_scan = 0
            self.e.discover(self.m.profiles(), self.m.profiles())
            self.assertEqual(self.e.jobs()[0]["checkpoint"], "handoff:a")

    def test_shared_rollout_rejects_sibling(self):
        sessions = self.m.data / "sessions"
        sessions.mkdir()
        outside = self.m.data / "outside.jsonl"
        outside.touch()
        with self.assertRaises(ValueError):
            c.shared_rollout(sessions, outside)

    def test_capacity_selection(self):
        job = self.handoff_job()
        self.e.cfg.update(prefer_capacity=True,profiles={"a":[1,True],"x":[2,False]})
        self.e.save()
        self.m.profiles.return_value = ["b","a","c","x","d"]
        for left, expected in [([33,84,84],"c"),([85,85,85],"a"),([10,20,15],None)]:
            choices = [dict(self.account, workspace="other", left=n,
                            state="AVAILABLE" if n>20 else "LOW_QUOTA") for n in left]
            with patch("continuity.probe",side_effect=choices) as probe:
                choice = self.e.choose_target(job)
                self.assertEqual(choice and choice[0],expected)
                self.assertEqual([call.args[1] for call in probe.call_args_list],["a","c","d"])

    def test_manual_lock_explained(self):
        job = self.register()
        self.m.guard_resume.side_effect = c.ConversationLocked()
        with patch("continuity.probe", return_value=self.account):
            self.e.start(job)
        self.assertIn("使用中", self.e.jobs()[0]["error"])
        self.m.command.assert_not_called()

    def test_handoff_non_default_once(self):
        job = self.handoff_job()
        self.m.active.return_value = "a"
        with patch("continuity.probe",return_value=dict(self.account,workspace="other")), \
             patch("continuity.snapshot",return_value="clean"), patch("continuity.ProcessGroup"), \
             patch("continuity.threading.Thread"), patch("continuity.sp.Popen",return_value=Mock(pid=42)) as run:
            self.e.start(job)
            self.e.start(job)
            run.assert_called_once()
            run.call_args.kwargs["stderr"].close()
            self.m.subscription_environment.assert_called_once_with("a")
            args = self.m.command.call_args.args[0]
            self.assertIn("resume",args)
            self.assertIn(self.sid,args)
            self.assertEqual(args[-5:-1], ["resume", c.YOLO_FLAG, "--json", self.sid])
            self.assertNotIn("--sandbox",args)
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
            self.assertEqual(args[-5:-1], ["fork",c.YOLO_FLAG,"--json",self.sid])
            self.assertNotIn("--sandbox",args)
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

    def supervise(self, passes, commands=()):
        """Run the monitor loop with one scripted outcome per second, then ask it to exit."""
        inbox, notices, clock = queue.Queue(), queue.Queue(), [100.0]
        for command in commands:
            inbox.put(command)
        outcomes = iter(passes)
        def one_pass(engine):
            outcome = next(outcomes, None)
            if outcome is None:
                inbox.put(("exit", ()))
            elif outcome != "ok":
                raise outcome()
        def sleep(seconds):
            clock[0] += seconds
        with patch("continuity.tick", side_effect=one_pass), \
             patch("continuity.time", Mock(wraps=time, sleep=sleep, monotonic=lambda: clock[0])):
            c.supervise(self.e, inbox, notices)
        return [notices.get() for _ in range(notices.qsize())]

    def failures(self):
        return [row["summary"].split(" supervise:")[0]
                for row in self.e.db.execute("SELECT * FROM events WHERE event='監視エラー'")]

    def test_passing_monitor_failure_is_recorded_without_an_alert(self):
        self.e.notify = Mock()
        def error():
            return c.sqlite3.OperationalError("SECRET")
        self.assertEqual(self.supervise([error, "ok", error, error, "ok"]), [("exit", ())])
        self.assertEqual(self.failures(), ["OperationalError"] * 2)
        self.e.notify.assert_not_called()

    def test_lasting_monitor_failure_alerts_once_and_reports_recovery(self):
        notices = self.supervise([lambda: OSError(5, "SECRET")] * 6 + ["ok", "ok"])
        self.assertEqual([event for event, _ in notices], ["監視エラー", "監視を再開", "exit"])
        self.assertIn("OSError 5", notices[0][1])
        self.assertEqual(self.failures(), ["OSError 5"])
        self.assertNotIn("SECRET", str(notices) + str(list(self.e.db.iterdump())))

    def test_exit_works_while_monitoring_fails(self):
        with patch.object(self.e, "reload", side_effect=c.sqlite3.OperationalError()):
            self.assertEqual(self.supervise([], [("exit", ())]), [("exit", ())])

    def test_only_an_accepted_exit_reopens_the_updated_app(self):
        reopen = ("exit", ["pythonw", "app"])
        self.assertEqual(self.supervise([], [reopen]), [reopen])
        self.e.running["job"] = Mock()
        def finished():
            self.e.running.clear()
            return OSError()
        # A refused request is forgotten, so a later normal exit does not bring the app back.
        refused, accepted = self.supervise([finished], [reopen])
        self.assertEqual((refused[0], accepted), ("エラー", ("exit", ())))

    def test_failed_recovery_does_not_stop_the_monitor(self):
        with patch("continuity.recover", side_effect=[c.sqlite3.OperationalError(), None]) as recover:
            self.assertEqual(self.supervise(["ok"]), [("exit", ())])
        self.assertEqual(recover.call_count, 2)

    def test_registration_explains_the_cause(self):
        def message(account=self.account, snapshot="clean"):
            outcome = dict(side_effect=snapshot) if isinstance(snapshot, Exception) else dict(return_value=snapshot)
            with patch("continuity.inspect_account", return_value=account), patch("continuity.snapshot", **outcome):
                (event, text), _ = self.supervise(["ok"], [("register", ("local", self.sid))])
            self.assertEqual(event, "エラー")
            return text
        self.assertIn("ログイン", message(account=dict(state="AUTH_EXPIRED")))
        self.assertIn("Git", message(snapshot=c.Refused("Gitの操作中です")))
        unknown = message(snapshot=OSError(5, "SECRET"))
        self.assertIn("OSError 5", unknown)
        self.assertNotIn("SECRET", unknown)
        self.register()
        self.assertIn("登録済み", message())
        self.m.recent.return_value = []
        self.assertIn("見つかりません", message())

    def test_snapshot_names_the_failed_check(self):
        folder, rollout = self.m.data / "project", self.m.data / "history.jsonl"
        def check(text):
            with self.assertRaisesRegex(c.Refused, text):
                c.snapshot(folder, rollout, self.sid)
        check("見つかりません")
        folder.mkdir()
        rollout.write_text(json.dumps(dict(type="session_meta", payload=dict(id="other"))))
        check("履歴")
        rollout.write_text(json.dumps(dict(type="session_meta", payload=dict(id=self.sid))))
        check("コミット済みのGit")

    def test_failed_automatic_switch_is_reported(self):
        self.m.active.return_value = "local"
        self.m.select.side_effect = PermissionError(13, "SECRET")
        self.e.cfg.update(monitor=True, auto_switch=True)
        self.e.save()
        self.e.notify = Mock()
        with patch("continuity.probe", side_effect=[dict(state="LIMIT_REACHED"), dict(state="AVAILABLE")]):
            self.e.monitor_once(["local", "work"])
        self.e.notify.assert_called_with("自動切り替え失敗", "work")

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
