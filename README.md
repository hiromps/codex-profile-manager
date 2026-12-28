# Codex Profile Manager

[日本語ガイド](README.ja.md)

A Windows desktop app for signing in to multiple ChatGPT accounts, switching workspaces, and sharing local Codex CLI settings and sessions across profiles. This is an independent project.

> [!WARNING]
> **The GUI starts in YOLO mode.** This disables sandboxing and approval prompts. Choose a different preset under **起動時の権限** before launching an interactive session if needed. Automatic cross-account handoffs always run in YOLO mode and can send history and code to another workspace. If you enabled handoffs in an earlier build, that setting carries over. Review it before upgrading.

## Install on Windows

1. Install [Python 3.12 or later](https://www.python.org/downloads/windows/) with Tkinter and make sure `python` is on PATH.
2. Install the [Codex CLI](https://developers.openai.com/codex/cli/) and check that `codex --version` works. This project was tested with Codex CLI 0.175.0.
3. Download the source from [Releases](https://github.com/hiromps/codex-profile-manager/releases) or clone this repository. Extract or clone it into a permanent folder on a local NTFS drive.
4. Double-click **Setup.cmd** in the extracted folder. The app uses Windows .NET Framework to build its launcher. Standard Windows users can install it with Developer Mode turned off.

You can also run the installer from PowerShell in that folder.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install.ps1
```

Open **Codex Profile Manager** from the Start menu or desktop, then add a profile and sign in. Open a new terminal to pick up the updated PATH. Keep the extracted folder in place because the shortcuts launch the app from it.

## Update from GitHub

Install Git for Windows and close any terminals opened with a `codex-<name>` command. Press **最新版に更新** (Update to the latest version) at the bottom left of the manager, then choose **はい** (Yes) to reopen it on the new version. If a monitored job is still running, wait for it to finish, then exit from the tray and open the app again.

If your version has no such button, close the manager too (including the tray), run `cpm-update` from any new terminal and restart the app afterwards. Both methods install the latest commit on the official `main` branch, including changes that have not been tagged as releases.

For older installations, update a clean main checkout with `git pull --ff-only` and run `Setup.cmd` once. ZIP users can run `Setup.cmd` from a fresh [main ZIP](https://github.com/hiromps/codex-profile-manager/archive/refs/heads/main.zip). The first ZIP update creates a Git checkout in `%LOCALAPPDATA%\CodexProfileManager\source` and redirects the shortcuts there. The original ZIP folder stays intact. Local edits or diverging commits in a checkout stop the update.

## Use

- **Accounts** — Add a profile such as `work`, sign in with your browser or a device code, and select a default. The GUI currently uses Japanese labels.
- **Workspace and usage** — See the active workspace, switch to another workspace available to the login, and view the remaining Codex usage and reset times reported by ChatGPT.
- **Shared history** — Search local sessions and resume them with the selected profile.
- **Launch permissions** — Use **起動時の権限** at the top of the GUI to follow the shared config, use read-only, allow workspace writes with approvals, or select YOLO (no sandbox and no approval prompts). The selection applies to new and resumed sessions launched from the GUI. The GUI starts in YOLO mode. Automatic quota handoffs always use YOLO, even when another preset is selected for interactive launches.
- **Model and reasoning effort** — Pick **モデル** and **思考の深さ** next to the permissions before launching. The choices come from a signed-in account and apply to the same launches as the permissions, not to automatic handoffs. Leave them on **指定しない** to use the shared config, or the conversation's own settings when resuming. Choosing only an effort keeps a resumed conversation's model. Both reset when the app closes.
- **Project favorites** — Save a working folder with an optional profile and workspace, then start a new session or reopen a recent one.

```powershell
codex-work
codex-work login status
codex-work resume --all
codex-profile mcp list
```

### Local data

A new install stores data under `%LOCALAPPDATA%\CodexProfileManager`. Individual profiles use `accounts\<name>`; shared config, skills, rules, plugins, history, and session files use `shared`. A new install starts with its own settings and history. Existing installations of this manager retain their original paths. To edit shared MCP or model settings, use **共通設定を開く** in the app.

Codex stores each profile's credentials locally. Treat `auth.json` like a password and leave it outside the repository. ChatGPT cloud history, Desktop app sign-in, and workspace permissions are managed by their respective services. Local sessions within this manager are shared across its profiles, so use the workspace appropriate for the session you open.

### Move profiles to another PC

Click **エクスポート** to save a JSON file listing your profile names and default. On the other Windows PC, install this app, click **インポート**, and select the JSON. Existing profiles keep their authentication and current default. When importing into an empty installation, the app restores the exported default and generates the profile CLI commands. Sign in to the same ChatGPT account for each imported profile and choose its workspace. The transfer file contains only profile names and the default. Shared settings, credentials, and chat history are stored on the original PC.

## 日本語

Windowsへの導入手順と操作方法は、[日本語ガイド](README.ja.md)をご覧ください。

## Development

On Windows, run `python -m unittest -v` from the source directory. The shared-path tests use an NTFS temporary directory.

[MIT License](LICENSE)

## 2.0 preview — managed continuation

Keep the full source folder together. Close the previous GUI after jobs finish, back up the manager data directory securely and run Setup.cmd from the new folder for installation or upgrade. The existing profile registry stays unchanged. Optional tray and Windows notifications require running `python -m pip install pystray pillow` with the installer interpreter before launch.

Use 共有履歴 → 継続登録 only for a conversation you may send to the selected account and workspace. 継続管理 → 設定 enables monitoring (300 seconds by default), automatic resume, background mode and sign-in startup separately. All four default off. The account tab sets polling order (0 disables supervision). Manual resume sends a new read-only continuation request immediately, even with monitoring off. Pause and cancel affect queued work only. Closing in background mode hides the window. Use the tray menu to reopen or quit.

Only one manager runs per user. Opening the shortcut again, or left-clicking the tray icon, brings the running window forward. Brief monitoring failures are retried and recorded under 継続管理 → 履歴. The tray reports a problem after three failures in a row.

Manually registered jobs request read-only proposals. Managed runs use ChatGPT authentication, ignore user config and consume Codex usage. Only register trusted Git projects with a commit and no project Codex config. Protect `continuity.sqlite`, which contains paths, Git status, IDs and events. WAIT survives restart. For REVIEW, check the PID, account, Git state and original history before manual recovery.

### Resume after a quota error

In **継続管理 → 設定**, enable **監視**, **自動再開** and **上限で停止したCLI会話を別アカウントで自動再開**. Cross-account handoff is off on a fresh install. Set the priority of any excluded profile to 0 before enabling it. A locked conversation continues under a new ID shown in **履歴 → 分岐先**. Only enable this for projects you can share with all eligible workspaces.

With **引き継ぎ先は利用枠の残量が最大のプロファイルを選ぶ** enabled, the manager compares each candidate's lowest remaining percentage across usage windows. It selects the highest value above 20%, using priority to break ties. If none qualify, it waits and checks again at the monitoring interval.

The monitor can detect a new quota error in a fork created by an automatic handoff. Unrelated `exec` sessions remain excluded.

### View live progress

Click **ライブ進捗を開く** on the left of the main window or open **Codex Live Progress** from the Windows Start menu to see the running job. The viewer follows an automatic fork. When idle, the main window button opens the session list.

To inspect a specific conversation, select a row in **共有履歴**, **継続管理 → セッション** or **継続管理 → 履歴**, then click **ライブ進捗を開く**. The read-only window shows messages and command status. Closing it leaves the job running. From the source directory, run `pythonw .\live_session.pyw --running` or replace `--running` with a session ID.

### Automatic default profile switching

In 継続管理 → 設定, enable 監視 and 利用枠が0なら既定を自動切り替え（監視中のみ） and save. Both default to off. When a monitored default profile has an exhausted quota window, the manager checks enabled profiles in ascending priority order (default 100, 0 excludes a profile). The first confirmed usable profile becomes the default for future `codex-profile` launches. If none qualify, the default stays unchanged. Running sessions, named launchers and registered jobs keep their original profiles.
