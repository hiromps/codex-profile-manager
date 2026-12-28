import contextlib
import json
import msvcrt
import os
import runpy
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import manager as m
from manager import (ConversationLocked, Manager, ModelOption, account_workspaces, atomic_write, failure_label, merge_index,
                     merge_jsonl, open_read, selected_workspace, usage_windows)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.manager = Manager(root / "home", root / "manager")
        self.manager.home.mkdir()

    def test_shared_writer_lock_is_preserved(self):
        self.manager.install()
        sid = "01a26ad7-129e-71e0-9ed7-ae3d197021b4"
        path = self.manager.shared / "thread-writer-locks" / (sid + ".lock")
        with path.open("a+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            for _ in range(2):
                with self.assertRaises(ConversationLocked):
                    self.manager.guard_resume(["resume", sid], include_shared=True)
        self.manager.guard_resume(["resume", sid], include_shared=True)

    def test_fresh_install_does_not_touch_existing_codex_homes(self):
        manager = self.manager
        for name in (".codex", ".codex-a", ".codex-b"):
            path = manager.home / name
            path.mkdir()
            (path / "config.toml").write_text("# existing")
        manager.install()
        account = manager.add("work")
        self.assertEqual(manager.profiles(), ["work"])
        self.assertEqual(account, manager.data / "accounts" / "work")
        self.assertEqual(manager.sessions, manager.data / "shared" / "sessions")
        for name in (".codex", ".codex-a", ".codex-b"):
            self.assertEqual((manager.home / name / "config.toml").read_text(), "# existing")

    def test_switch_respects_manual_selection(self):
        self.manager.add("personal")
        self.manager.add("work")
        self.manager.select("work")
        self.assertFalse(self.manager.select("personal", expected="personal"))
        self.assertEqual(self.manager.active(), "work")

    def test_profile_transfer_recreates_names_and_default_without_credentials(self):
        source = self.manager
        source.add("personal")
        source.add("work")
        source.select("work")
        source.profile_home("work").joinpath("auth.json").write_text('{"test_secret":"fixture-only"}')
        transfer = source.home / "transfer.json"
        source.export_profiles(transfer)
        self.assertEqual(json.loads(transfer.read_text(encoding="utf-8")),
                         {"format": "codex-profile-manager", "version": 1,
                          "profiles": ["personal", "work"], "default": "work"})

        target = Manager(source.home / "target", source.data / "target", source.data / "bin")
        target.data.mkdir()
        (target.data / "launcher.exe").write_bytes(b"test launcher")
        target.install()
        outcome = target.import_profiles(transfer)
        self.assertEqual(outcome.added, ("personal", "work"))
        self.assertEqual(target.active(), "work")
        self.assertEqual(target.resolve("profile"), "work")
        self.assertTrue((target.shims / "codex-work.exe").exists())
        self.assertFalse(target.profile_home("work").joinpath("auth.json").exists())

    def test_profile_import_preserves_existing_registration_and_rejects_invalid_file(self):
        manager = self.manager
        manager.add("work")
        auth = manager.profile_home("work") / "auth.json"
        auth.write_text("existing")
        transfer = manager.home / "transfer.json"
        record = {"format": "codex-profile-manager", "version": 1,
                  "profiles": ["work", "new"], "default": "new"}
        transfer.write_text(json.dumps(record), encoding="utf-8")
        outcome = manager.import_profiles(transfer)
        self.assertEqual(outcome.added, ("new",))
        self.assertEqual(outcome.skipped, ("work",))
        self.assertEqual(manager.active(), "work")
        self.assertEqual(auth.read_text(), "existing")
        for bad in (["okay", "../escape"], ["okay", "OKAY"], ["okay", 42]):
            transfer.write_text(json.dumps(dict(record, profiles=bad)), encoding="utf-8")
            with self.assertRaises(ValueError):
                manager.import_profiles(transfer)
            self.assertEqual(manager.profiles(), ["new", "work"])

    def test_legacy_install_keeps_existing_profile_and_shared_paths(self):
        manager = self.manager
        manager.data.mkdir()
        manager.registry.write_text('{"profiles":["b"],"active":"b"}')
        legacy = Manager(manager.home, manager.data)
        self.assertEqual(legacy.profile_home("b"), manager.home / ".codex-b")
        self.assertEqual(legacy.sessions, manager.home / ".codex" / "sessions")
        self.assertEqual(legacy.profiles(), ["b"])

    def test_new_account_shares_config_and_sessions_but_not_login(self):
        manager = self.manager
        created = manager.add("D")
        manager.shared.joinpath("config.toml").write_text('model = "new"')
        self.assertEqual(created.joinpath("config.toml").read_text(), 'model = "new"')
        created.joinpath("sessions", "thread.jsonl").write_text("session")
        self.assertTrue(manager.sessions.joinpath("thread.jsonl").exists())
        created.joinpath("auth.json").write_text("{}")
        self.assertFalse(manager.shared.joinpath("auth.json").exists())
        self.assertEqual(manager.profiles(), ["d"])

    def test_default_and_profile_name_validation(self):
        manager = self.manager
        manager.add("D")
        manager.add("E")
        manager.select("e")
        self.assertEqual(manager.active(), "e")
        manager.unregister("e")
        self.assertEqual(manager.active(), "d")
        self.assertTrue(manager.profile_home("e").exists())
        for name in ("../a", "profile", "con", "a b"):
            with self.assertRaises(ValueError):
                manager.add(name)

    def test_login_environment_is_scoped(self):
        manager = self.manager
        manager.add("d")
        original = {"OPENAI_API_KEY": "inherited", "CODEX_HOME": "elsewhere", "Path": "system"}
        env = manager.environment("d", original)
        self.assertEqual(env["CODEX_HOME"], str(manager.profile_home("d")))
        self.assertEqual(env["CODEX_SQLITE_HOME"], str(manager.shared))
        self.assertEqual(env["Path"], "system")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(original["CODEX_HOME"], "elsewhere")

    def test_existing_config_and_auth_are_preserved_on_import(self):
        manager = self.manager
        previous = manager.profile_home("a")
        previous.mkdir(parents=True)
        previous.joinpath("auth.json").write_text('{"old":true}')
        previous.joinpath("config.toml").write_text('model = "old"')
        manager.add("a")
        self.assertEqual(previous.joinpath("auth.json").read_text(), '{"old":true}')
        self.assertTrue(previous.joinpath("config.toml").samefile(manager.config))
        old_configs = list(manager.data.glob("backups/*/a/config.toml"))
        self.assertEqual([item.read_text() for item in old_configs], ['model = "old"'])

    def test_config_stays_shared_after_atomic_writes(self):
        manager = self.manager
        first, other = manager.add("a"), manager.add("c")
        local = first / "config.toml"
        target = manager.config
        self.assertFalse(local.is_symlink())
        self.assertTrue(local.samefile(target))
        replacement = first / "replacement"
        replacement.write_text('model = "profile-edit"')
        replacement.replace(local)
        manager.sync_named_profiles("a", manager.data / "profile-edit")
        manager.sync_named_profiles("c", manager.data / "other")
        self.assertEqual((other / "config.toml").read_text(), 'model = "profile-edit"')
        replacement.write_text('model = "shared-edit"')
        replacement.replace(target)
        manager.sync_named_profiles("a", manager.data / "shared-edit")
        self.assertTrue(local.samefile(target))
        self.assertEqual(local.read_text(), 'model = "shared-edit"')

    def test_session_names_rejoin_after_index_replacement(self):
        manager = self.manager
        profile = manager.add("work")
        local = profile / "session_index.jsonl"
        common = manager.shared / local.name
        common.write_text('{"id":"base","updated_at":"2026-01-01","thread_name":"base"}\n')
        replacement = profile / "replacement"
        replacement.write_text('{"id":"new","updated_at":"2026-01-02","thread_name":"new"}\n')
        replacement.replace(local)
        manager.sync_history_links("work", manager.data / "repair")
        self.assertTrue(local.samefile(common))
        self.assertIn('"base"', common.read_text())
        self.assertIn('"new"', common.read_text())

    def test_resume_index_import_normalizes_old_home_without_changing_creator(self):
        manager = self.manager
        manager.add("a")
        rollout = manager.sessions / "rollout.jsonl"
        rollout.write_text("{}")
        source = manager.profile_home("a") / "state_5.sqlite"
        target = manager.shared / "state_5.sqlite"
        for path in (source, target):
            with contextlib.closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("create table threads (id text primary key, rollout_path text, "
                             "creator_account_id text, updated_at integer)")
        with contextlib.closing(sqlite3.connect(source)) as conn, conn:
            conn.execute("insert into threads values (?, ?, ?, ?)",
                         ("session", str(manager.profile_home("a") / "sessions" / rollout.name), "original", 1))
        merge_index(target, [source], {manager.profile_home("a"): manager.session_root}, manager.data / "snapshot.db")
        with contextlib.closing(sqlite3.connect(target)) as conn:
            self.assertEqual(conn.execute("select rollout_path, creator_account_id from threads").fetchall(),
                             [(str(rollout), "original")])

    def test_history_merge_keeps_order_and_latest_thread_name(self):
        path = self.manager.data
        path.mkdir()
        a, b = path / "a", path / "b"
        a.write_text('{"id":"x","updated_at":"2025-01-01","thread_name":"old"}\n', encoding="utf-8")
        b.write_text('{"id":"x","updated_at":"2025-02-01","thread_name":"new"}\n', encoding="utf-8")
        merge_jsonl(a, [b], by_id=True)
        self.assertIn('"new"', a.read_text())
        self.assertNotIn('"old"', a.read_text())

    def test_favorites_persist_and_can_be_updated_and_deleted(self):
        manager = self.manager
        manager.add("a")
        project = manager.home / "案件 デモ"
        project.mkdir()
        saved = manager.save_favorite("制作案件", project, "a", "workspace-a", "個人用")
        reopened = Manager(manager.home, manager.data)
        self.assertEqual(reopened.favorites(), [saved])
        changed = reopened.save_favorite("変更後", project, None, favorite_id=saved.id)
        self.assertEqual(changed.id, saved.id)
        self.assertEqual(reopened.favorites()[0].name, "変更後")
        self.assertIsNone(reopened.favorites()[0].profile)
        reopened.delete_favorite(saved.id)
        self.assertEqual(reopened.favorites(), [])
        self.assertTrue(project.is_dir())

    def test_project_history_uses_exact_folder(self):
        manager = self.manager
        manager.base_layout()
        root = manager.home / "案件 A"
        other = manager.home / "案件 ABC"
        with contextlib.closing(sqlite3.connect(manager.shared / "state_5.sqlite")) as db, db:
            db.execute("create table threads(id, title, preview, cwd, updated_at, archived, rollout_path)")
            db.executemany("insert into threads values (?, '', '', ?, 0, 0, '')",
                           [("match", str(root).upper()), ("other", str(other)), ("child", str(root / "sub"))])
        self.assertEqual([entry[0] for entry in manager.recent(folder=root)], ["match"])


class WorkspaceTests(unittest.TestCase):
    @staticmethod
    def response(selected="personal", session="active"):
        return {"activeSessionId": session, "sessions": [{
            "sessionId": session, "selectedWorkspaceAccountId": selected, "workspaces": [
                {"accountId": "personal", "kind": "personal"},
                {"accountId": "business", "kind": "workspace", "name": "サンプル株式会社のワークスペース"},
            ],
        }]}

    def test_personal_kind_beats_membership_in_an_organization(self):
        result = {"activeSessionId": "active", "sessions": [{
            "sessionId": "active", "selectedWorkspaceAccountId": "personal",
            "workspaces": [{"accountId": "business", "kind": "workspace", "name": "サンプル株式会社のワークスペース"},
                           {"accountId": "personal", "kind": "personal", "name": None}],
        }]}
        self.assertEqual(selected_workspace(result).label, "個人用ワークスペース")

    def test_selected_organization_uses_the_official_name(self):
        official = "サンプル株式会社のワークスペース"
        result = {"activeSessionId": "active", "sessions": [
            {"sessionId": "other", "selectedWorkspaceAccountId": "personal", "workspaces": [
                {"accountId": "personal", "kind": "personal"}]},
            {"sessionId": "active", "selectedWorkspaceAccountId": "business", "workspaces": [
                {"accountId": "business", "kind": "workspace", "name": official}]},
        ]}
        workspace = selected_workspace(result)
        self.assertEqual(workspace.label, official)
        self.assertEqual(workspace.short_label, "サンプル")

    def test_missing_selected_workspace_is_never_inferred(self):
        result = {"activeSessionId": "active", "sessions": [{
            "sessionId": "active", "selectedWorkspaceAccountId": "unknown",
            "workspaces": [{"accountId": "personal", "kind": "personal"}],
        }]}
        self.assertIsNone(selected_workspace(result))

    def test_switch_checks_membership_and_confirms_on_a_fresh_process(self):
        manager = Manager()
        first = Mock()
        first.request.side_effect = [self.response(), self.response("business")]
        fresh = Mock()
        fresh.request.return_value = self.response("business")
        manager.account_server = Mock(side_effect=[contextlib.nullcontext(first), contextlib.nullcontext(fresh)])
        result = manager.switch_workspace("a", "active", "personal", "business")
        self.assertEqual(result.current.account_id, "business")
        first.request.assert_any_call("accountSession/switch", {
            "sessionId": "active", "accountId": "business", "allowBrowserLogin": True,
        }, timeout=30)

    def test_switch_refuses_changed_login_or_unlisted_workspace(self):
        for session, target in (("old", "business"), ("active", "unlisted")):
            with self.subTest(session=session, target=target):
                manager = Manager()
                rpc = Mock()
                rpc.request.return_value = self.response()
                manager.account_server = Mock(return_value=contextlib.nullcontext(rpc))
                with self.assertRaises(ValueError):
                    manager.switch_workspace("a", session, "personal", target)
                rpc.request.assert_called_once()

    def test_switch_awaits_browser_sso_before_confirmation(self):
        manager = Manager()
        first = Mock()
        first.request.side_effect = [self.response(), {"auth_url": "https://auth.openai.com/test",
                                                      "login_id": "browser-login"}]
        fresh = Mock()
        fresh.request.return_value = self.response("business")
        manager.account_server = Mock(side_effect=[contextlib.nullcontext(first), contextlib.nullcontext(fresh)])
        opener = Mock()
        result = manager.switch_workspace("a", "active", "personal", "business", open_login=opener)
        opener.assert_called_once_with("https://auth.openai.com/test")
        first.wait_for_login.assert_called_once_with("browser-login")
        self.assertEqual(result.current.account_id, "business")

    def test_active_workspace_and_options_are_separate(self):
        available = account_workspaces(self.response())
        self.assertEqual(available.current.account_id, "personal")
        self.assertEqual([item.account_id for item in available.options], ["personal", "business"])

    def test_usage_windows_keep_buckets_separate_and_preserve_unknown_values(self):
        first = {"usedPercent": 100, "resetsAt": 1800000000, "windowDurationMins": 300}
        second = {"usedPercent": 0, "resetsAt": None, "windowDurationMins": 10080}
        windows = usage_windows({"rateLimits": {"primary": first},
                                 "rateLimitsByLimitId": {"codex": {"primary": first, "secondary": second},
                                                         "spark": {"primary": {"usedPercent": 35}}}})
        self.assertEqual([(v.bucket, v.remaining, v.minutes, v.resets_at) for v in windows],
                         [("codex", 0, 300, 1800000000), ("codex", 100, 10080, None),
                          ("spark", 65, None, None)])
        self.assertEqual(usage_windows({}), ())

    def test_usage_rejects_a_snapshot_from_another_workspace(self):
        manager = Manager()
        rpc = Mock()
        rpc.request.side_effect = [self.response(), {"accountId": "business", "rateLimits": {
            "primary": {"usedPercent": 15}}}]
        manager.account_server = Mock(return_value=contextlib.nullcontext(rpc))
        self.assertIsNone(manager.account_usage("a", "personal"))

    def test_saved_model_comes_from_the_shared_index(self):
        with tempfile.TemporaryDirectory() as folder:
            manager = Manager(Path(folder), Path(folder))
            manager.shared.mkdir()
            with contextlib.closing(sqlite3.connect(manager.shared / "state_5.sqlite")) as db, db:
                db.execute("create table threads(id, model)")
                db.execute("insert into threads values('one', 'gpt-x')")
            self.assertEqual(manager.saved_model("one"), "gpt-x")
            self.assertIsNone(manager.saved_model("missing"))

    def test_models_keep_the_catalog_order_and_depths(self):
        manager, rpc = Manager(), Mock()
        rpc.request.return_value = {"data": [
            {"model": name, "displayName": name.upper(), "supportedReasoningEfforts": [
                {"reasoningEffort": depth, "description": ""} for depth in depths]}
            for name, depths in (("big", ("low", "ultra")), ("small", ("low",)))], "nextCursor": None}
        manager.account_server = Mock(return_value=contextlib.nullcontext(rpc))
        self.assertEqual(manager.models("a"), (ModelOption("big", "BIG", ("low", "ultra")),
                                               ModelOption("small", "SMALL", ("low",))))


class TransientFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            db.execute("create table threads(id)")
            db.execute("insert into threads values ('one')")

    @staticmethod
    def failing(code):
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = code
        return Mock(execute=Mock(side_effect=error))

    def test_read_retries_while_an_exiting_codex_releases_the_index(self):
        broken, connect = self.failing(sqlite3.SQLITE_IOERR_TRUNCATE), sqlite3.connect
        with patch("manager.sqlite3.connect", side_effect=[broken, connect(self.path)]), patch("manager.time.sleep"):
            with contextlib.closing(open_read(self.path)) as db:
                self.assertEqual(db.execute("select id from threads").fetchall(), [("one",)])
        broken.close.assert_called_once()

    def test_read_reports_lasting_and_unrelated_errors(self):
        for code, attempts in ((sqlite3.SQLITE_IOERR_TRUNCATE, 20), (sqlite3.SQLITE_NOTADB, 1)):
            with patch("manager.sqlite3.connect", return_value=self.failing(code)) as connect, \
                    patch("manager.time.sleep"), self.assertRaises(sqlite3.OperationalError):
                open_read(self.path)
            self.assertEqual(connect.call_count, attempts)

    def test_write_waits_for_a_reader_and_leaves_no_temporary_file(self):
        target = self.path.with_name("profiles.json")
        target.write_bytes(b"old")
        reader = target.open("rb")
        with patch("manager.time.sleep", side_effect=lambda _: reader.close()):
            atomic_write(target, b"new")
        self.assertEqual(target.read_bytes(), b"new")
        with target.open("rb"), patch("manager.time.sleep"), self.assertRaises(PermissionError):
            atomic_write(target, b"blocked")
        self.assertEqual({item.name for item in target.parent.iterdir()}, {"profiles.json", "state_5.sqlite"})


    def test_failure_label_names_the_place_without_the_message(self):
        try:
            open_read(self.path.with_name("SECRET.sqlite"))
        except sqlite3.OperationalError as error:
            label = failure_label(error)
        self.assertRegex(label, r"^OperationalError SQLITE_CANTOPEN .*open_read:\d+ > .*connect:\d+$")
        self.assertNotIn("SECRET", label)
        self.assertNotIn("SECRET", failure_label(ValueError("SECRET")))


class UsageDisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = runpy.run_path(str(Path(__file__).with_name("app.pyw")))

    def test_remaining_color_thresholds_and_labels(self):
        display = self.ui["remaining_display"]
        self.assertEqual(display(0), ("0% · 上限", "critical"))
        self.assertEqual(display(10), ("10% · わずか", "critical"))
        self.assertEqual(display(30), ("30% · 少なめ", "low"))
        self.assertEqual(display(31), ("31%", "healthy"))

    def test_gui_launch_arguments_support_permission_presets_and_resume(self):
        launch_args = self.ui["session_args"]
        default = self.ui["PERMISSION_PRESETS"][self.ui["DEFAULT_PERMISSION"]][0]
        self.assertEqual(launch_args(default, []), ["--dangerously-bypass-approvals-and-sandbox"])
        self.assertEqual(launch_args("config", []), [])
        self.assertEqual(launch_args("read-only", ["fork", "id"]),
                         ["fork", "--sandbox", "read-only", "--ask-for-approval", "never", "id"])
        self.assertEqual(launch_args("read-only", []),
                         ["--sandbox", "read-only", "--ask-for-approval", "never"])
        self.assertEqual(launch_args("workspace-write", ["resume", "thread-id"]),
                         ["resume", "--sandbox", "workspace-write", "--ask-for-approval", "on-request",
                          "-c", 'approvals_reviewer="user"', "thread-id"])
        self.assertEqual(launch_args("yolo", ["resume", "thread-id"]),
                         ["resume", "--dangerously-bypass-approvals-and-sandbox", "thread-id"])
        effort = ["-c", 'model_reasoning_effort="high"']
        self.assertEqual(launch_args("config", [], "gpt-x"), ["--model", "gpt-x"])
        self.assertEqual(launch_args("config", ["fork", "id"], effort="high"), ["fork", *effort, "id"])
        self.assertEqual(launch_args("yolo", ["resume", "id"], "gpt-x", "high"),
                         ["resume", "--dangerously-bypass-approvals-and-sandbox", "--model", "gpt-x", *effort, "id"])

    def test_reset_countdown_boundaries_and_unknown_value(self):
        display = self.ui["reset_display"]
        now = 1800000000
        self.assertEqual(display(None, now), ("未取得", "muted"))
        self.assertEqual(display(now - 1, now), ("時刻経過 · 要更新", "muted"))
        self.assertEqual(display(now + 15, now), ("あと1分", "soon"))
        self.assertEqual(display(now + 3600, now), ("あと1時間", "soon"))
        self.assertEqual(display(now + 86400, now), ("あと1日", "today"))
        self.assertEqual(display(now + 90000, now), ("あと1日1時間", "normal"))



class UpdateTests(unittest.TestCase):
    """Run PowerShell for real, but never from a checkout: the real script would reinstall this PC."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "local" / "CodexProfileManager"
        self.data.mkdir(parents=True)
        self.project = self.root / "導入 先"
        self.project.mkdir()
        for change in (patch.object(m, "PROJECT", self.project), patch.object(m, "INSTALL_DATA", self.data),
                       patch.dict(os.environ, LOCALAPPDATA=str(self.root / "local"), APPDATA=str(self.root / "roaming"))):
            change.start()
            self.addCleanup(change.stop)

    def script(self, text):
        (self.project / "Update.ps1").write_text(text, encoding="utf-8-sig")

    def test_the_updated_copy_is_opened_next(self):
        # The first update of a ZIP install moves the app, so the old folder must not be reopened.
        self.script("$file = Join-Path $env:LOCALAPPDATA 'CodexProfileManager\\runtime.txt'\n"
                    "[IO.File]::WriteAllLines($file, @('C:\\Py\\python.exe', 'C:\\新しい 場所\\manager.py'))\n"
                    "Write-Output 'done'")
        self.assertEqual(m.update_app(), [r"C:\Py\pythonw.exe", r"C:\新しい 場所\app.pyw"])

    def test_failure_is_explained(self):
        self.script("throw 'Switch to the main branch before updating.'")
        with self.assertRaisesRegex(RuntimeError, "main 以外のブランチ"):
            m.update_app()
        self.script("[Console]::Error.WriteLine('fatal: 接続できません'); throw 'Git update failed.'")
        with self.assertRaisesRegex(RuntimeError, "(?s)インターネット接続.*fatal: 接続できません"):
            m.update_app()

    def test_every_explanation_matches_the_script(self):
        script = Path(m.__file__).with_name("Update.ps1").read_text(encoding="ascii")
        for start in m.UPDATE_ERRORS:
            self.assertIn(f"throw '{start}", script)

    def test_open_profile_terminal_stops_the_update_before_any_change(self):
        shutil.copy2(Path(__file__).with_name("Update.ps1"), self.project)
        # Without the check, this folder stops the script before it can reach the network or the installer.
        (self.data / "source").mkdir()
        (self.data / "bin").mkdir()
        terminal = self.data / "bin" / "codex-demo.exe"
        shutil.copy2(os.environ["COMSPEC"], terminal)
        with subprocess.Popen([terminal], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW):
            with self.assertRaisesRegex(RuntimeError, "端末"):
                m.update_app()
        with self.assertRaisesRegex(RuntimeError, "Expected a Git checkout"):
            m.update_app()


if __name__ == "__main__":
    unittest.main()
