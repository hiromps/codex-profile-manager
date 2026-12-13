import runpy
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from continuity import Engine
from panel import Panel


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.ui = runpy.run_path(str(Path(__file__).with_name("app.pyw")))
        self.viewer = runpy.run_path(str(Path(__file__).with_name("live_session.pyw")))
        self.parent, self.child = str(uuid.uuid4()), str(uuid.uuid4())

    def test_running_job_opens_viewer_only(self):
        panel = Panel.__new__(Panel)
        panel.app = Mock()
        panel.engine = Mock()
        panel.engine.jobs.return_value = [dict(sid=self.parent, state="RUNNING")]
        panel.open_running()
        panel.app.open_progress.assert_called_once_with(self.parent, follow=True)
        with patch("subprocess.Popen") as launch:
            self.ui["App"].open_progress(panel.app, self.parent, follow=True)
            args = launch.call_args.args[0]
            self.assertEqual(Path(args[1]).name, "live_session.pyw")
            self.assertEqual(args[2:], [self.parent, "--follow"])
            panel.app.terminal.assert_not_called()

    def test_idle_opens_session_table(self):
        panel = Panel.__new__(Panel)
        panel.app = Mock()
        panel.engine = Mock()
        panel.engine.jobs.return_value = [dict(sid=self.parent, state="DONE")]
        panel.show, panel.refresh = Mock(), Mock()
        panel.window, panel.tabs, panel.jobs = Mock(), Mock(), Mock()
        panel.open_running()
        panel.tabs.select.assert_called_once_with(panel.jobs.master)
        panel.app.open_progress.assert_not_called()

    def test_fork_selection_and_shared_history(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            engine = Engine(Mock(data=root))
            try:
                engine.db.execute("INSERT INTO jobs(sid,checkpoint,reason,state) VALUES(?,?,?,?)",
                                  (self.parent, "handoff:a", "分岐先 " + self.child, "RUNNING"))
            finally:
                engine.db.close()
            log = root / "child.jsonl"
            log.touch()
            db = sqlite3.connect(root / "state_5.sqlite")
            try:
                db.execute("CREATE TABLE threads(id,rollout_path,cwd)")
                db.execute("INSERT INTO threads VALUES(?,?,?)", (self.child, str(log), str(root)))
                db.commit()
            finally:
                db.close()
            job = self.viewer["job"]
            with patch.dict(job.__globals__, DB=root / "continuity.sqlite"), \
                 patch("manager.Manager.installed", return_value=Mock(shared=root)):
                row = job(self.parent)
                self.assertEqual(self.viewer["running_sid"](), self.parent)
                target = self.viewer["target"]
                self.assertEqual(target(self.parent, row, True), self.child)
                self.assertEqual(target(self.parent, row, False), self.parent)
                self.assertEqual(job(self.child)["sid"], self.parent)
                for info in (row, None):
                    self.assertEqual(self.viewer["history"](info, self.child), (log, str(root)))


if __name__ == "__main__":
    unittest.main()
