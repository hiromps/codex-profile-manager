import runpy
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest.mock import Mock, patch

from instance import Instance
from manager import AccountWorkspaces, ModelOption, ProfileImport, Workspace
from panel import Panel


class InstanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)

    def launch(self, data=None):
        instance = Instance(data or self.data)
        self.addCleanup(instance.close)
        return instance

    def test_later_launch_reaches_the_first_window(self):
        first, second = self.launch(), self.launch()
        self.assertEqual((first.running, second.running), (False, True))
        self.assertFalse(first.requested())
        def window():
            while not first.requested():
                time.sleep(.01)
            first.confirm()
        thread = threading.Thread(target=window)
        thread.start()
        self.assertTrue(second.ask(5))
        thread.join()
        self.assertFalse(first.requested())
        self.assertFalse(second.ask(.05))

    def test_one_answer_reaches_every_waiting_launch(self):
        first, answers = self.launch(), []
        waiting = [threading.Thread(target=lambda item=self.launch(): answers.append(item.ask(3))) for _ in range(2)]
        for thread in waiting:
            thread.start()
        time.sleep(.2)
        self.assertTrue(first.requested())
        first.confirm()
        for thread in waiting:
            thread.join()
        self.assertEqual(answers, [True, True])

    def test_folders_are_independent_and_exit_frees_the_name(self):
        other = self.data / "other"
        other.mkdir()
        first = Instance(self.data)
        self.assertFalse(self.launch(other).running)
        first.close()
        self.assertFalse(self.launch().running)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.ui = runpy.run_path(str(Path(__file__).with_name("app.pyw")))

    def launch(self, *flags, answered=True):
        instance = Mock(running=True)
        instance.ask.return_value = answered
        parts = dict(Instance=Mock(return_value=instance), Manager=Mock(), App=Mock(), tk=Mock(), messagebox=Mock())
        main = self.ui["main"]
        with patch.dict(main.__globals__, parts), patch("sys.argv", ["app.pyw", *flags]):
            main()
        parts["App"].assert_not_called()
        return instance, parts["messagebox"].showwarning

    def test_running_app_is_shown_instead_of_a_second_window(self):
        instance, warning = self.launch()
        instance.ask.assert_called_once_with()
        warning.assert_not_called()

    def test_windows_startup_leaves_a_running_app_alone(self):
        instance, _ = self.launch("--background")
        instance.ask.assert_not_called()

    def test_unresponsive_app_is_explained(self):
        _, warning = self.launch(answered=False)
        warning.assert_called_once()


class ReopenTests(unittest.TestCase):
    def close_window(self, restart):
        ui = runpy.run_path(str(Path(__file__).with_name("app.pyw")))
        steps = Mock()
        steps.Instance.return_value.running = False
        steps.App.return_value.restart = restart
        with patch.dict(ui["main"].__globals__, Instance=steps.Instance, App=steps.App, tk=steps.tk,
                        subprocess=steps.subprocess, Manager=Mock()), patch("sys.argv", ["app.pyw"]):
            ui["main"]()
        return [call[0] for call in steps.mock_calls], steps.subprocess.Popen

    def test_updated_app_opens_after_the_old_one_lets_go(self):
        # A copy started any earlier would only bring the closing window forward.
        steps, start = self.close_window(["pythonw", "new/app.pyw"])
        self.assertLess(steps.index("tk.Tk().mainloop"), steps.index("Instance().close"))
        self.assertLess(steps.index("Instance().close"), steps.index("subprocess.Popen"))
        self.assertEqual(start.call_args.args[0], ["pythonw", "new/app.pyw"])

    def test_normal_exit_stays_closed(self):
        self.close_window(())[1].assert_not_called()


class PollTests(unittest.TestCase):
    def panel(self, *notices):
        panel = Panel.__new__(Panel)
        panel.app, panel.root, panel.engine, panel.tray = Mock(), Mock(), Mock(), Mock()
        panel.commands, panel.notices = Mock(), Mock()
        panel.notices.empty.side_effect = [*(False for _ in notices), True, True]
        panel.notices.get.side_effect = notices
        return panel

    def test_monitor_alert_stays_in_the_tray(self):
        panel = self.panel(("監視エラー", "詳細"))
        with patch("panel.messagebox") as dialogs:
            panel.poll()
        dialogs.showwarning.assert_not_called()
        panel.app.reveal.assert_not_called()
        panel.tray.notify.assert_called_once_with("詳細", "監視エラー")

    def test_failed_notice_keeps_polling(self):
        panel = self.panel(("利用枠回復", "a"))
        panel.tray.notify.side_effect = OSError()
        with self.assertRaises(OSError):
            panel.poll()
        panel.root.after.assert_called_once_with(500, panel.poll)

    def test_exit_closes_even_if_the_tray_fails(self):
        panel = self.panel(("exit", ""))
        panel.tray.stop.side_effect = OSError()
        with self.assertRaises(OSError):
            panel.poll()
        panel.root.destroy.assert_called_once()
        panel.root.after.assert_not_called()

    def test_accepted_exit_carries_the_app_to_reopen(self):
        panel = self.panel(("exit", ["pythonw", "app"]))
        panel.poll()
        self.assertEqual(panel.app.restart, ["pythonw", "app"])
        panel.root.destroy.assert_called_once()

    def test_failed_result_keeps_the_main_window_polling(self):
        app_class = runpy.run_path(str(Path(__file__).with_name("app.pyw")))["App"]
        app = Mock()
        app.results.empty.side_effect = [False, True]
        app.results.get.return_value = (("add", "a"), None, None)
        app.finish.side_effect = OSError()
        with self.assertRaises(OSError):
            app_class.poll(app)
        app.root.after.assert_called_once_with(120, app.poll)


class ResultTests(unittest.TestCase):
    """Drive the real result handlers with only the widgets and workers replaced."""

    def setUp(self):
        app_class = runpy.run_path(str(Path(__file__).with_name("app.pyw")))["App"]
        app = self.app = app_class.__new__(app_class)
        app.manager = Mock(**{"profiles.return_value": ["a", "b"], "active.return_value": "a"})
        app.profiles, app.section = ["a", "b"], "accounts"
        app.pending, app.auth_recheck = set(), set()
        app.auth, app.auth_checked, app.accounts, app.usage, app.usage_revision = {}, {}, {}, {}, {}
        app.root, app.panel, app.banner, app.models = Mock(), Mock(), Mock(), ("loaded",)
        for name in ("work", "terminal", "error", "show", "show_auth", "show_usage", "update_profile_list"):
            setattr(app, name, Mock())
        app.selection = Mock(return_value="a")
        self.personal = AccountWorkspaces("s", Workspace("personal", None, "one"), ())
        self.team = AccountWorkspaces("s", Workspace("workspace", "Team", "two"), ())

    def finish(self, action, value=None, error=None, name="a"):
        self.app.pending.add((action, name))
        self.app.finish((action, name), value, error)
        self.assertNotIn((action, name), self.app.pending)

    def worked(self):
        calls = [call.args[:2] for call in self.app.work.call_args_list]
        self.app.work.reset_mock()
        return calls

    def test_status_then_usage(self):
        self.finish("status", ("接続済み", "me", self.personal))
        self.assertEqual(self.app.auth["a"], ("接続済み", "me", self.personal.current))
        self.assertEqual(self.worked(), [("usage", "a")])
        revision = self.app.usage_revision["a"]
        self.finish("usage", (revision, "one", "windows"))
        self.assertEqual(self.app.usage["a"][:2], ("one", "windows"))
        self.app.invalidate_usage("a")
        self.finish("usage", (revision, "one", "stale"))
        self.assertNotIn("a", self.app.usage)
        self.assertEqual(self.worked(), [("usage", "a")])
        self.finish("usage", error=OSError())
        self.assertEqual(self.app.usage["a"][:2], ("one", None))

    def test_status_failure_recheck_and_removed_profile(self):
        self.finish("status", error=OSError())
        self.assertEqual(self.app.auth["a"], ("認証状態を取得できません", "", None))
        self.app.auth_recheck.add("a")
        self.finish("status", ("接続済み", "", self.personal))
        self.assertEqual(self.worked(), [("status", "a")])
        self.assertNotIn("a", self.app.accounts)
        self.app.pending.add(("switch", "b"))
        for name in ("b", "gone"):
            self.finish("status", ("接続済み", "", self.personal), name=name)
            self.assertNotIn(name, self.app.auth)

    def test_switch(self):
        self.finish("switch", self.team)
        self.app.panel.commands.put.assert_called_once_with(("switch", ("a",)))
        self.assertIn("Team", self.app.banner.set.call_args.args[0])
        self.worked()
        self.finish("switch", error=ValueError("x"))
        self.assertNotIn("a", self.app.accounts)
        self.assertEqual(self.worked(), [("status", "a")])
        self.app.error.assert_called_once()

    def test_models_load_once_from_a_connected_account(self):
        self.app.models, self.app.show_models = (), Mock()
        self.finish("status", ("未認証", "", None))
        self.assertNotIn(("models", ""), self.worked())
        self.finish("status", ("接続済み", "", self.personal))
        self.assertIn(("models", ""), self.worked())
        self.finish("models", error=OSError(), name="")
        self.app.error.assert_not_called()
        self.assertEqual(self.app.models, ())
        self.finish("models", ("loaded",), name="")
        self.app.show_models.assert_called_once_with()
        self.finish("status", ("接続済み", "", self.personal))
        self.assertNotIn(("models", ""), self.worked())

    def test_update_reopens_only_when_wanted(self):
        reopen, dialogs = ["pythonw", "app"], Mock()
        with patch.dict(self.app.finish.__func__.__globals__, messagebox=dialogs):
            dialogs.askyesno.return_value = False
            self.finish("update", reopen, name="")
            self.app.panel.quit.assert_not_called()
            dialogs.askyesno.return_value = True
            self.finish("update", reopen, name="")
            self.app.panel.quit.assert_called_once_with(reopen)
            # Without the monitor there is no job to wait for.
            self.app.panel = None
            self.finish("update", reopen, name="")
            self.assertEqual(self.app.restart, reopen)
            self.app.root.after_idle.assert_called_once_with(self.app.root.destroy)
            self.app.error.assert_not_called()
            self.finish("update", error=RuntimeError("x"), name="")
            self.app.error.assert_called_once()

    def test_remaining_actions(self):
        self.finish("favorite", ("folder", ["resume"], True))
        self.app.terminal.assert_called_once_with("a", ["resume"], cwd="folder", keep=True)
        self.finish("add")
        self.finish("login", 0)
        self.finish("import", ProfileImport(("b",), ("a",)), name="")
        self.assertIn("追加 1 件", self.app.banner.set.call_args.args[0])
        self.app.auth["a"] = ("接続済み", "", None)
        self.finish("delete")
        self.assertNotIn("a", self.app.auth)
        self.app.error.assert_not_called()
        for action in ("favorite", "add", "delete", "import"):
            self.finish(action, error=OSError(action))
        self.assertEqual(self.app.error.call_count, 4)


class ModelChoiceTests(unittest.TestCase):
    def setUp(self):
        ui = runpy.run_path(str(Path(__file__).with_name("app.pyw")))
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = self.app = ui["App"].__new__(ui["App"])
        app.permission_choice = Mock(**{"current.return_value": 0})
        app.model_choice, app.effort_choice = (ttk.Combobox(root, state="readonly") for _ in range(2))
        app.models = ()
        app.show_models()

    def choose(self, box, index):
        box.current(index)
        self.app.show_efforts()

    def test_only_supported_depths_can_be_launched(self):
        app = self.app
        self.assertEqual(app.session_command(["resume", "id"]), ["resume", "id"])
        app.models = (ModelOption("big", "Big", ("low", "high", "ultra")), ModelOption("small", "Small", ("low", "high")))
        app.show_models()
        self.assertEqual(app.session_command([]), [])
        # The model of a resumed conversation is unknown, so offer what every model accepts.
        self.assertEqual(app.effort_choice["values"][1:], ("low", "high"))
        self.choose(app.model_choice, 1)
        self.choose(app.effort_choice, 3)
        self.assertEqual(app.session_command([]), ["--model", "big", "-c", 'model_reasoning_effort="ultra"'])
        self.choose(app.model_choice, 2)
        self.assertEqual(app.session_command([]), ["--model", "small"])
        self.choose(app.effort_choice, 2)
        self.choose(app.model_choice, 0)
        effort = ["-c", 'model_reasoning_effort="high"']
        self.assertEqual(app.session_command([]), effort)
        self.assertEqual(app.session_command(["fork", "id"]), ["fork", *effort, "id"])
        app.manager = Mock(**{"saved_model.return_value": "saved"})
        self.assertEqual(app.session_command(["resume", "id"]), ["resume", "--model", "saved", *effort, "id"])
        app.manager.saved_model.assert_called_once_with("id")


if __name__ == "__main__":
    unittest.main()
