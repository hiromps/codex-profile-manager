# Codex Profile Manager

A Windows desktop app for signing in to multiple ChatGPT accounts, switching workspaces, and sharing local Codex CLI settings and sessions across profiles. This is an independent project.

## Install on Windows

1. Install [Python 3.12 or later](https://www.python.org/downloads/windows/) with Tkinter and make sure `python` is on PATH.
2. Install the [Codex CLI](https://developers.openai.com/codex/cli/) and check that `codex --version` works. This project was tested with Codex CLI 0.175.0.
3. In Windows Settings, enable **Developer Mode** if symbolic links are unavailable. The installer uses NTFS links for shared settings and checks permission before setup.
4. Download the source from [Releases](https://github.com/hiromps/codex-profile-manager/releases) or clone this repository. Extract or clone it into a permanent folder on a local NTFS drive.
5. In that folder, run the installer in PowerShell. Windows .NET Framework is used to build the small CLI launcher.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\Install.ps1
```

Open **Codex Profile Manager** from the Start menu or desktop, then add a profile and sign in. Open a new terminal to pick up the updated PATH. Keep the extracted folder in place because the shortcuts launch the app from it.

## Use

- **Accounts** — Add a profile such as `work`, sign in with your browser or a device code, and select a default. The GUI currently uses Japanese labels.
- **Workspace and usage** — See the active workspace, switch to another workspace available to the login, and view the remaining Codex usage and reset times reported by ChatGPT.
- **Shared history** — Search local sessions and resume them with the selected profile.
- **Launch permissions** — Use **起動時の権限** at the top of the GUI to follow the shared config, use read-only, allow workspace writes with approvals, or select YOLO (no sandbox and no approval prompts). The selection applies to new and resumed sessions launched from the GUI. Reopening the GUI returns to the shared-config option.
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

Windows向けのCodex CLIプロファイル管理ツールです。アカウントとワークスペースの切り替え、残り利用枠、MCPなどの共通設定、共有履歴、案件のお気に入りに対応します。

Python 3.12以上とCodex CLIを入れ、上のPowerShellコマンドでセットアップしてください。シンボリックリンクが作成できない場合は、Windowsの開発者モードを有効にしてください。スタートメニューの **Codex Profile Manager** を起動し、**アカウントを追加** と **ブラウザーでログイン** で設定できます。`codex-profile` はGUIで指定した既定プロファイルを起動します。

PCを移行する場合は、左側の **エクスポート** でJSONを保存し、移行先の **インポート** から読み込みます。移行先で同じChatGPTアカウントにログインしてください。

## Development

On Windows, run `python -m unittest -v` from the source directory. The tests for shared paths use a temporary directory and need symbolic-link permission.

[MIT License](LICENSE)
