"""Win32 desktop interface for Codex Profile Manager."""

import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from math import ceil
from pathlib import Path
from tkinter import filedialog, font, messagebox, simpledialog, ttk

from instance import Instance
from manager import KEEP_OPEN, Manager, PROJECT, YOLO_FLAG, failure_label, update_app

BG = "#101722"
PANEL = "#172231"
FIELD = "#202e40"
TEXT = "#eef3f8"
MUTED = "#aebed0"
ACCENT = "#8cf0c5"
WARN = "#ffafad"
AMBER = "#ffd28a"
BLUE = "#acd4ff"
UI = ("Yu Gothic UI", 11)
MONO = ("Cascadia Mono", 11)

PERMISSION_PRESETS = (
    ("config", "共通設定に従う", "設定ファイルに従って起動"),
    ("read-only", "読み取り専用", "読み取りのみ · 承認要求なし"),
    ("workspace-write", "ワークスペース書き込み", "作業範囲外の操作は承認制"),
    ("yolo", "YOLO（フルアクセス）", "サンドボックスなし · 承認なし"),
)
DEFAULT_PERMISSION = next(i for i, preset in enumerate(PERMISSION_PRESETS) if preset[0] == "yolo")
PERMISSION_FLAGS = {
    "config": (),
    "read-only": ("--sandbox", "read-only", "--ask-for-approval", "never"),
    "workspace-write": ("--sandbox", "workspace-write", "--ask-for-approval", "on-request",
                        "-c", 'approvals_reviewer="user"'),
    "yolo": (YOLO_FLAG,),
}
UNSET = "指定しない"


def session_args(mode, args, model=None, effort=None):
    flags = [*PERMISSION_FLAGS[mode]]
    if model:
        flags += ["--model", model]
    if effort:
        flags += ["-c", f'model_reasoning_effort="{effort}"']
    if args and args[0] in ("resume", "fork"):
        return [args[0], *flags, *args[1:]]
    return [*flags, *args]


def remaining_display(remaining):
    if remaining <= 10:
        return f"{remaining}% · {'上限' if remaining == 0 else 'わずか'}", "critical"
    if remaining <= 30:
        return f"{remaining}% · 少なめ", "low"
    return f"{remaining}%", "healthy"


def reset_display(resets_at, now):
    if type(resets_at) is not int:
        return "未取得", "muted"
    seconds = resets_at - now
    if seconds <= 0:
        return "時刻経過 · 要更新", "muted"
    minutes = ceil(seconds / 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        label = f"{days}日" + (f"{hours}時間" if hours else "")
    elif hours:
        label = f"{hours}時間" + (f"{minutes}分" if minutes else "")
    else:
        label = f"{minutes}分"
    color = "soon" if seconds <= 3600 else "today" if seconds <= 86400 else "normal"
    return "あと" + label, color


class App:
    def __init__(self, root, manager):
        self.root = root
        self.manager = manager
        self.results = queue.Queue()
        self.pending = set()
        self.auth = {}
        self.auth_checked = {}
        self.auth_recheck = set()
        self.accounts = {}
        self.usage = {}
        self.usage_revision = {}
        self.models = ()
        self.restart = ()
        self.history_favorite = None
        self.auth_workers = ThreadPoolExecutor(max_workers=3, thread_name_prefix="chatgpt-workspace")
        self.cwd = Path.home()
        self.section = "accounts"
        self.profiles = []
        self.records = {}
        self.query = tk.StringVar()
        self.banner = tk.StringVar()
        self.working = tk.StringVar(value=str(self.cwd))
        root.title("Codex Profile Manager")
        root.geometry("1050x790")
        root.minsize(870, 710)
        root.configure(background=BG)
        root.report_callback_exception = self.callback_failed
        self.style()
        from panel import Panel
        try:
            self.panel = Panel(self) if "--smoke" not in sys.argv else None
        except (sqlite3.Error, ValueError, TypeError):
            self.panel = None
            messagebox.showwarning("継続管理停止", "continuity.sqlite をバックアップし、破損やアクセス権を確認してください。")
        self.layout()
        self.refresh(preferred=manager.active())
        root.after(120, self.poll)
        root.after(30000, self.refresh_usage_clock)
        root.bind("<FocusIn>", lambda event: self.check_visible_auth() if event.widget == root else None)
        root.bind("<Destroy>", lambda event: self.auth_workers.shutdown(wait=False, cancel_futures=True)
                  if event.widget == root else None)

    def style(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TButton", background=FIELD, foreground=TEXT, font=UI, padding=(11, 8),
                        bordercolor=FIELD, focusthickness=2, focuscolor=ACCENT)
        style.map("TButton", background=[("pressed", "#384d65"), ("active", "#304257")],
                  foreground=[("disabled", "#73869d")])
        style.configure("Primary.TButton", background=ACCENT, foreground="#10251d", bordercolor=ACCENT)
        style.map("Primary.TButton", background=[("active", "#b0f7da"), ("pressed", "#62c49c")])
        style.configure("Danger.TButton", foreground=WARN)
        style.configure("TEntry", fieldbackground=FIELD, foreground=TEXT, insertcolor=TEXT, padding=7)
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                        rowheight=33, font=UI, borderwidth=0)
        style.configure("Treeview.Heading", background=FIELD, foreground=TEXT, font=UI, padding=6)
        style.map("Treeview", background=[("selected", "#2e4a5d")], foreground=[("selected", TEXT)])

    def label(self, parent, text="", *, background=BG, color=TEXT, font=UI, variable=None):
        return tk.Label(parent, text=text, textvariable=variable, bg=background, fg=color, font=font,
                        anchor="w", justify="left")

    def button(self, parent, text, command, *, style="TButton"):
        return ttk.Button(parent, text=text, command=command, style=style, cursor="hand2")

    def layout(self):
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", padx=26, pady=(17, 12))
        self.label(top, "Codex Profile Manager", font=("Segoe UI Semibold", 24)).pack(side="left")
        permissions = tk.Frame(top, bg=BG)
        permissions.pack(side="right")
        self.label(permissions, "起動時の権限").grid(row=0, column=2, padx=(14, 9), sticky="w")
        self.permission_choice = ttk.Combobox(
            permissions, state="readonly", width=23, values=[preset[1] for preset in PERMISSION_PRESETS],
        )
        self.permission_choice.grid(row=0, column=3, sticky="ew")
        self.permission_choice.current(DEFAULT_PERMISSION)
        self.permission_detail = self.label(permissions, color=MUTED, font=("Yu Gothic UI", 9))
        self.permission_detail.grid(row=1, column=3, sticky="w")
        self.permission_choice.bind("<<ComboboxSelected>>", self.update_permission_detail)
        self.update_permission_detail()
        self.label(permissions, "モデル").grid(row=0, column=0, padx=(0, 9), sticky="w")
        self.model_choice = ttk.Combobox(permissions, state="readonly", width=15)
        self.model_choice.grid(row=0, column=1)
        self.model_choice.bind("<<ComboboxSelected>>", self.show_efforts)
        self.label(permissions, "思考の深さ").grid(row=1, column=0, padx=(0, 9), sticky="w")
        self.effort_choice = ttk.Combobox(permissions, state="readonly", width=15)
        self.effort_choice.grid(row=1, column=1, pady=(4, 0))
        self.show_models()
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=26)
        left = tk.Frame(body, bg=PANEL, width=245, padx=14, pady=15)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.label(left, "アカウント", background=PANEL, font=("Yu Gothic UI Semibold", 13)).pack(fill="x")
        self.listbox = tk.Listbox(left, bg=PANEL, fg=TEXT, selectbackground="#2e4a5d", selectforeground=TEXT,
                                  exportselection=False, activestyle="none", font=MONO, borderwidth=0,
                                  highlightthickness=1, highlightbackground=PANEL, highlightcolor=ACCENT)
        self.listbox.pack(fill="both", expand=True, pady=(12, 10))
        self.listbox.bind("<<ListboxSelect>>", lambda _: self.render_selection())
        self.listbox.bind("<Double-1>", lambda _: self.launch_selected())
        if self.panel:
            self.button(left, "ライブ進捗を開く", self.panel.open_running).pack(fill="x", pady=(0, 8))
        self.button(left, "＋ アカウントを追加", self.add).pack(fill="x")
        transfer = tk.Frame(left, bg=PANEL)
        transfer.pack(fill="x", pady=(8, 0))
        self.button(transfer, "インポート", self.import_profiles).pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.button(transfer, "エクスポート", self.export_profiles).pack(side="left", fill="x", expand=True)
        self.button(left, "最新版に更新", self.start_update).pack(fill="x", pady=(8, 0))

        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(19, 0))
        tabs = tk.Frame(right, bg=BG)
        tabs.pack(fill="x", pady=(0, 12))
        self.account_tab = self.button(tabs, "アカウント管理", lambda: self.show("accounts"))
        self.account_tab.pack(side="left", padx=(0, 7))
        if self.panel:
            self.button(tabs, "継続管理", self.panel.show).pack(side="right", padx=4)
        self.history_tab = self.button(tabs, "共有履歴", self.show_shared_history)
        self.history_tab.pack(side="left", padx=(0, 7))
        self.favorites_tab = self.button(tabs, "案件のお気に入り", lambda: self.show("favorites"))
        self.favorites_tab.pack(side="left")
        self.button(tabs, "共通設定を開く", lambda: os.startfile(self.manager.config)).pack(side="right")
        self.content = tk.Frame(right, bg=PANEL)
        self.content.pack(fill="both", expand=True)

        footer = tk.Frame(self.root, bg=BG)
        footer.pack(fill="x", padx=26, pady=(10, 15))
        self.label(footer, variable=self.banner, color=MUTED).pack(side="left", fill="x", expand=True)
        self.button(footer, "作業フォルダー…", self.choose_directory).pack(side="right")

    def update_permission_detail(self, _event=None):
        mode, _, description = PERMISSION_PRESETS[self.permission_choice.current()]
        self.permission_detail.configure(text=description, fg=WARN if mode == "yolo" else MUTED)

    def show_models(self):
        self.model_choice.configure(values=[UNSET, *(model.label for model in self.models)])
        self.model_choice.current(0)
        self.show_efforts()

    def show_efforts(self, _event=None):
        chosen = self.model_choice.current()
        # Without a model, the config or the resumed conversation decides. Offer what all models accept.
        models = self.models[chosen - 1:chosen] if chosen else self.models
        efforts = [effort for effort in models[0].efforts
                   if all(effort in model.efforts for model in models)] if models else []
        self.effort_choice.configure(values=[UNSET, *efforts])
        if self.effort_choice.get() not in efforts:
            self.effort_choice.current(0)

    def session_command(self, args):
        mode, _, _ = PERMISSION_PRESETS[self.permission_choice.current()]
        chosen = self.model_choice.current()
        model = self.models[chosen - 1].id if chosen else None
        effort = self.effort_choice.get() if self.effort_choice.current() else None
        if effort and not model and args[:1] == ["resume"]:
            # Codex resumes with the config's model when only the depth is given.
            model = self.manager.saved_model(args[1])
        return session_args(mode, args, model, effort)

    def selection(self):
        selected = self.listbox.curselection()
        return self.profiles[selected[0]] if selected and selected[0] < len(self.profiles) else None

    def refresh(self, preferred=None):
        selected = preferred or self.selection() or self.manager.active()
        self.profiles = self.manager.profiles()
        self.update_profile_list(selected)
        self.show(self.section)
        for name in self.profiles:
            self.check_auth(name)

    def update_profile_list(self, selected):
        active = self.manager.active()
        self.listbox.delete(0, tk.END)
        for item in self.profiles:
            details = self.auth.get(item)
            suffix = ""
            if details:
                status, _, workspace = details
                suffix = workspace.short_label if workspace else ("取得不可" if status == "接続済み" else status)
            indicator = "● " if item == active else "   "
            self.listbox.insert(tk.END, f"{indicator}codex-{item}" + (f"  ·  {suffix}" if suffix else ""))
        if self.profiles:
            position = self.profiles.index(selected) if selected in self.profiles else 0
            self.listbox.selection_set(position)
            self.listbox.activate(position)
            self.listbox.see(position)

    def show(self, section):
        self.section = section
        self.account_tab.configure(style="Primary.TButton" if section == "accounts" else "TButton")
        self.history_tab.configure(style="Primary.TButton" if section == "history" else "TButton")
        self.favorites_tab.configure(style="Primary.TButton" if section == "favorites" else "TButton")
        for child in self.content.winfo_children():
            child.destroy()
        if section == "accounts":
            self.account_page()
        elif section == "history":
            self.history_page()
        else:
            self.favorites_page()

    def render_selection(self):
        if self.section == "accounts":
            self.show("accounts")

    def account_page(self):
        panel = tk.Frame(self.content, bg=PANEL, padx=23, pady=14)
        panel.pack(fill="both", expand=True)
        name = self.selection()
        if name is None:
            self.label(panel, "アカウントを追加してください", background=PANEL).pack(anchor="w")
            return
        self.label(panel, f"codex-{name}", background=PANEL, font=("Cascadia Mono", 25)).pack(anchor="w")
        self.status_label = self.label(panel, background=PANEL)
        self.status_label.pack(fill="x", pady=(3, 9))
        workspace_card = tk.Frame(panel, bg=FIELD, padx=12, pady=7)
        workspace_card.pack(fill="x", pady=(0, 12))
        self.label(workspace_card, "ワークスペース", color=MUTED, background=FIELD).pack(fill="x")
        self.workspace_label = self.label(workspace_card, background=FIELD,
                                          font=("Yu Gothic UI Semibold", 14))
        self.workspace_label.pack(side="left", fill="x", expand=True)
        self.switch_button = self.button(workspace_card, "切り替える…", lambda: self.choose_workspace(name))
        self.switch_button.pack(side="right")
        self.usage_card(panel, name)
        commands = tk.Frame(panel, bg=PANEL)
        commands.pack(fill="x")
        self.button(commands, "ターミナルで起動", self.launch_selected,
                    style="Primary.TButton").pack(side="left", padx=(0, 8))
        active = self.manager.active() == name
        choose = self.button(commands, "既定の codex-profile に設定", lambda: self.set_default(name))
        choose.pack(side="left")
        if active:
            choose.configure(state="disabled")
        self.label(panel, variable=self.working, background=PANEL, color=MUTED, font=MONO).pack(fill="x", pady=(8, 0))
        ttk.Separator(panel).pack(fill="x", pady=9)
        auth_actions = tk.Frame(panel, bg=PANEL)
        auth_actions.pack(fill="x", pady=(0, 5))
        self.button(auth_actions, "ブラウザーでログイン",
                    lambda: self.login(name, device=False)).pack(side="left", padx=(0, 8))
        self.button(auth_actions, "デバイスコードでログイン",
                    lambda: self.login(name, device=True)).pack(side="left", padx=(0, 8))
        self.button(auth_actions, "状態を再確認",
                    lambda: self.recheck_account(name)).pack(side="left")
        actions = tk.Frame(panel, bg=PANEL)
        actions.pack(side="bottom", fill="x")
        self.button(actions, "保存先を開く",
                    lambda: os.startfile(self.manager.profile_home(name))).pack(side="left")
        self.button(actions, "アカウントを削除", lambda: self.remove(name),
                    style="Danger.TButton").pack(side="right")
        self.show_auth(name)
        self.check_auth(name)
        self.check_usage(name)

    def show_auth(self, name):
        status, identity, workspace = self.auth.get(name, ("認証を確認中…", "", None))
        self.status_label.configure(text=status + (f"   {identity}" if identity else ""),
                                    fg=ACCENT if status == "接続済み" else MUTED)
        switching = ("switch", name) in self.pending
        if switching:
            display = "切り替え先をChatGPTに確認中…"
        elif workspace:
            display = workspace.label
        elif name not in self.auth:
            display = "ChatGPTに確認中…"
        elif status == "未認証":
            display = "ログイン後に表示"
        else:
            display = "ChatGPTから取得できません"
        self.workspace_label.configure(text=display, fg=TEXT if workspace else MUTED)
        account = self.accounts.get(name)
        switchable = account and account.current and len(account.options) > 1 and not switching
        self.switch_button.configure(state="normal" if switchable else "disabled")
        self.show_usage(name)

    def choose_workspace(self, name):
        account = self.accounts.get(name)
        if not account or not account.current or ("switch", name) in self.pending:
            return
        choices = [item for item in account.options if item.account_id != account.current.account_id]
        if not choices:
            return
        dialog = WorkspaceDialog(self.root, account.current.label, choices)
        if dialog.result:
            self.start_switch(name, account, dialog.result)

    def start_switch(self, name, account, target):
        if self.busy(name, "login", "delete", "switch", "favorite"):
            self.banner.set("このアカウントで進行中の操作が完了してから切り替えてください")
            return
        self.invalidate_usage(name)
        self.banner.set(f"codex-{name} の切り替えを確認中です。認証が必要な場合はブラウザーが開きます。")
        self.work("switch", name, lambda: self.manager.switch_workspace(
            name, account.session_id, account.current.account_id, target.account_id))
        self.show_auth(name)

    def usage_card(self, panel, name):
        card = tk.Frame(panel, bg=FIELD, padx=12, pady=7)
        card.pack(fill="x", pady=(0, 12))
        self.usage_heading = self.label(card, "Codex 利用枠", background=FIELD)
        self.usage_heading.pack(fill="x")
        rows = tk.Frame(card, bg=FIELD)
        rows.pack(fill="x", pady=(5, 0))
        options = {"width": 1, "wrap": "none", "font": UI, "padx": 5, "highlightthickness": 0, "borderwidth": 0}
        data = tk.Frame(rows, bg=FIELD)
        self.usage_table = tk.Text(data, height=2, bg=PANEL, fg=TEXT, spacing1=4, spacing3=5, **options)
        scroll = ttk.Scrollbar(rows, command=self.usage_table.yview)
        scroll.pack(side="right", fill="y")
        data.pack(side="left", fill="x", expand=True)
        self.usage_columns = tk.Text(data, height=1, bg=FIELD, fg=MUTED, takefocus=False, **options)
        self.usage_columns.insert("1.0", "利用枠\t残り\tリセット")
        self.usage_columns.configure(state="disabled")
        self.usage_columns.pack(fill="x")
        self.usage_table.configure(yscrollcommand=scroll.set)
        self.usage_table.pack(fill="x")
        for tag, color in (("critical", WARN), ("low", AMBER), ("healthy", ACCENT), ("soon", ACCENT),
                           ("today", BLUE), ("normal", TEXT), ("muted", MUTED)):
            self.usage_table.tag_configure(tag, foreground=color)
        self.usage_font = font.Font(root=card, font=UI)
        self.usage_bucket_width = self.usage_font.measure("Codex · 5時間") + 12
        self.usage_table.bind("<Configure>", lambda event: self.resize_usage_columns(event, name))

    def resize_usage_columns(self, event, name):
        remaining_width = self.usage_font.measure("100% · 少なめ") + 14
        reset_width = max(self.usage_font.measure("12/31 23:59  ·  " + label) for label in (
            "あと23時間59分", "あと6日23時間", "時刻経過 · 要更新",
        )) + 17
        self.usage_bucket_width = max(62, event.width - remaining_width - reset_width)
        stops = (self.usage_bucket_width, self.usage_bucket_width + remaining_width)
        self.usage_columns.configure(tabs=stops)
        self.usage_table.configure(tabs=stops)
        self.show_usage(name)

    def show_usage(self, name):
        table = self.usage_table
        scroll_position = table.yview()[0]
        table.configure(state="normal")
        table.delete("1.0", "end")
        cached = self.usage.get(name)
        snapshot = cached[1] if cached else None
        if snapshot:
            fetched = snapshot.fetched_at.strftime("%H:%M")
            self.usage_heading.configure(text=f"Codex 利用枠  ·  {fetched} 取得", fg=TEXT)
            now = time.time()
            for index, window in enumerate(snapshot.windows):
                minutes = window.minutes
                if minutes and minutes % 1440 == 0:
                    duration = f"{minutes // 1440}日"
                elif minutes and minutes % 60 == 0:
                    duration = f"{minutes // 60}時間"
                else:
                    duration = f"{minutes}分" if minutes else f"枠 {window.slot}"
                countdown, reset_color = reset_display(window.resets_at, now)
                reset_at = ""
                if type(window.resets_at) is int:
                    try:
                        reset_at = datetime.fromtimestamp(window.resets_at).strftime("%m/%d %H:%M")
                    except (OverflowError, OSError, ValueError):
                        countdown, reset_color = "未取得", "muted"
                bucket = f"{' '.join(window.bucket.split())} · {duration}"
                if self.usage_font.measure(bucket) >= self.usage_bucket_width:
                    # Keep the window duration visible when the provider's name is long.
                    suffix = f"… · {duration}"
                    bucket = " ".join(window.bucket.split())
                    while bucket and self.usage_font.measure(bucket + suffix) >= self.usage_bucket_width:
                        bucket = bucket[:-1]
                    bucket = bucket + suffix if bucket else duration
                remaining, remaining_color = remaining_display(window.remaining)
                if index:
                    table.insert("end", "\n")
                table.insert("end", bucket + "\t", "normal", remaining, remaining_color, "\t", "normal")
                if reset_at:
                    table.insert("end", reset_at + "  ·  ", "normal")
                table.insert("end", countdown, reset_color)
            if snapshot.ordinary_allowed is False:
                self.usage_heading.configure(text=f"Codex 利用枠  ·  {fetched} 取得  ·  通常利用は制限中", fg=WARN)
        else:
            self.usage_heading.configure(text="Codex 利用枠", fg=TEXT)
            status = "ChatGPTに確認中…" if ("usage", name) in self.pending or ("switch", name) in self.pending else (
                "利用枠を取得できません" if name in self.auth else "認証を確認中…")
            table.insert("end", status, "muted")
        table.configure(state="disabled")
        table.yview_moveto(scroll_position)

    def refresh_usage_clock(self):
        if self.section == "accounts" and (name := self.selection()) in self.usage:
            self.show_usage(name)
        self.root.after(30000, self.refresh_usage_clock)

    def invalidate_usage(self, name):
        self.usage.pop(name, None)
        self.usage_revision[name] = self.usage_revision.get(name, 0) + 1

    def check_usage(self, name):
        if self.section != "accounts" or name != self.selection():
            return
        account = self.accounts.get(name)
        if not account or not account.current or self.busy(
                name, "status", "usage", "switch", "login", "delete"):
            return
        workspace_id = account.current.account_id
        cached = self.usage.get(name)
        if cached and cached[0] == workspace_id and time.monotonic() - cached[2] < 90:
            return
        revision = self.usage_revision.get(name, 0)

        def fetch():
            return revision, workspace_id, self.manager.account_usage(name, workspace_id)

        self.work("usage", name, fetch)
        self.show_usage(name)

    def recheck_account(self, name):
        self.invalidate_usage(name)
        self.check_auth(name, force=True)
        if self.section == "accounts" and self.selection() == name:
            self.show_usage(name)

    def history_page(self):
        panel = tk.Frame(self.content, bg=PANEL, padx=17, pady=14)
        panel.pack(fill="both", expand=True)
        if favorite := self.history_favorite:
            context = tk.Frame(panel, bg=PANEL)
            context.pack(fill="x", pady=(0, 7))
            self.label(context, favorite.name, background=PANEL,
                       font=("Yu Gothic UI Semibold", 14)).pack(side="left", fill="x", expand=True)
            self.button(context, "案件の設定…", lambda: self.edit_favorite(favorite)).pack(side="right")
        search = tk.Frame(panel, bg=PANEL)
        search.pack(fill="x", pady=(0, 9))
        self.label(search, "検索", background=PANEL).pack(side="left", padx=(0, 8))
        entry = ttk.Entry(search, textvariable=self.query)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        entry.bind("<Return>", lambda _: self.load_history())
        self.button(search, "検索・更新", self.load_history).pack(side="right")
        self.button(search, "ライブ進捗を開く", lambda: self.open_progress(
            next(iter(self.tree.selection()), None))).pack(side="right", padx=(0, 8))
        table = tk.Frame(panel, bg=PANEL)
        table.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(table, columns=("title", "time", "folder"), show="headings",
                                 selectmode="browse")
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scrollbar.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", expand=True, fill="both")
        for col, label, width, stretch in (("title", "セッション", 310, True),
                                            ("time", "更新日時", 132, False),
                                            ("folder", "フォルダー", 110, False)):
            self.tree.heading(col, text=label)
            self.tree.column(col, width=width, minwidth=70, stretch=stretch)
        self.tree.bind("<Double-1>", lambda _: self.resume())
        self.tree.bind("<Return>", lambda _: self.resume())
        actions = tk.Frame(panel, bg=PANEL)
        actions.pack(fill="x", pady=(11, 0))
        self.button(actions, "この案件で再開" if self.history_favorite else "選択中のアカウントで再開", self.resume,
                    style="Primary.TButton").pack(side="left", padx=(0, 8))
        self.button(actions, "分岐して続ける", lambda: self.resume("fork")).pack(side="left", padx=4)
        if self.panel and not self.history_favorite:
            self.button(actions, "継続登録", self.panel.register).pack(side="left", padx=4)
        self.button(actions, "セッションIDをコピー", self.copy_id).pack(side="left")
        self.load_history()

    def load_history(self):
        self.tree.delete(*self.tree.get_children())
        self.records.clear()
        try:
            folder = Path(self.history_favorite.folder) if self.history_favorite else None
            for uid, title, cwd, updated, archived, rollout in self.manager.recent(self.query.get(), folder=folder):
                if not rollout or not Path(rollout).is_file():
                    continue
                self.records[uid] = cwd
                date = datetime.fromtimestamp(updated).strftime("%Y/%m/%d %H:%M")
                caption = " ".join(title.split())
                if archived:
                    caption = "［保管済み］ " + caption
                self.tree.insert("", "end", iid=uid, values=(caption, date, Path(cwd).name))
        except (OSError, ValueError, sqlite3.Error) as err:
            self.error(err)
            return
        self.banner.set(f"{len(self.records):,} 件のローカルセッション")

    def open_progress(self, sid, *, follow=False):
        if not sid:
            messagebox.showinfo("ライブ進捗", "セッションIDのある行を選択してください。", parent=self.root)
            return
        try:
            command = [str(Path(sys.executable).with_name("pythonw.exe")),
                       str(PROJECT / "live_session.pyw"), str(uuid.UUID(sid))]
            if follow:
                command.append("--follow")
            subprocess.Popen(command, cwd=PROJECT, creationflags=subprocess.CREATE_NO_WINDOW)
        except (ValueError, OSError) as error:
            self.error(error)

    def copy_id(self):
        choices = self.tree.selection()
        if choices:
            self.root.clipboard_clear()
            self.root.clipboard_append(choices[0])
            self.banner.set("セッションIDをコピーしました")

    def resume(self, operation="resume"):
        choices = self.tree.selection()
        if self.history_favorite and choices:
            self.open_favorite(self.history_favorite, [operation, choices[0]])
            return
        name = self.selection()
        if not name or not choices:
            self.banner.set("左側のアカウントと再開するセッションを選択してください")
            return
        cwd = Path(self.records[choices[0]])
        args = self.session_command([operation, choices[0]])
        self.terminal(name, args, cwd=cwd if cwd.is_dir() else self.cwd, keep=True)

    def launch_selected(self):
        if name := self.selection():
            if ("switch", name) in self.pending:
                self.banner.set("ワークスペースの切り替えが完了してから起動してください")
                return
            self.terminal(name, self.session_command([]))

    def show_shared_history(self):
        if self.history_favorite:
            self.query.set("")
        self.history_favorite = None
        self.show("history")

    def favorites_page(self):
        panel = tk.Frame(self.content, bg=PANEL, padx=17, pady=14)
        panel.pack(fill="both", expand=True)
        heading = tk.Frame(panel, bg=PANEL)
        heading.pack(fill="x", pady=(0, 10))
        self.label(heading, "案件のお気に入り", background=PANEL,
                   font=("Yu Gothic UI Semibold", 15)).pack(side="left")
        self.button(heading, "＋ 案件を追加", self.edit_favorite).pack(side="right")
        rows = tk.Frame(panel, bg=PANEL)
        rows.pack(fill="both", expand=True)
        self.favorite_table = ttk.Treeview(rows, columns=("name", "profile", "folder"),
                                            show="headings", selectmode="browse")
        scroll = ttk.Scrollbar(rows, command=self.favorite_table.yview)
        scroll.pack(side="right", fill="y")
        self.favorite_table.configure(yscrollcommand=scroll.set)
        self.favorite_table.pack(side="left", expand=True, fill="both")
        for col, label, width in (("name", "案件", 165), ("profile", "プロファイル", 102), ("folder", "作業フォルダー", 190)):
            self.favorite_table.heading(col, text=label)
            self.favorite_table.column(col, width=width, stretch=col != "profile")
        self.favorite_meta = self.label(panel, "", background=PANEL, color=MUTED)
        self.favorite_meta.pack(fill="x", pady=(7, 0))
        self.favorite_table.bind("<<TreeviewSelect>>", self.show_favorite_details)
        self.favorite_table.bind("<Double-1>", lambda _: self.use_favorite("history"))
        self.favorite_table.bind("<Return>", lambda _: self.use_favorite("open"))
        actions = tk.Frame(panel, bg=PANEL)
        actions.pack(fill="x", pady=(11, 0))
        for label, action, style in (
            ("新規で開く", "open", "Primary.TButton"), ("最近の会話", "history", "TButton"),
            ("編集…", "edit", "TButton"), ("削除", "delete", "Danger.TButton"),
        ):
            self.button(actions, label, lambda selected=action: self.use_favorite(selected),
                        style=style).pack(side="left", padx=(0, 7))
        self.favorite_rows = {}
        try:
            for item in self.manager.favorites():
                self.favorite_rows[item.id] = item
                profile = f"codex-{item.profile}" if item.profile else "選択中"
                self.favorite_table.insert("", "end", iid=item.id, values=(item.name, profile, item.folder))
        except (ValueError, OSError, TypeError) as err:
            self.error(err)
        if not self.favorite_rows:
            self.favorite_meta.configure(text="作業フォルダーを案件に追加できます")

    def current_favorite(self):
        picked = self.favorite_table.selection()
        return self.favorite_rows[picked[0]] if picked else None

    def show_favorite_details(self, _event=None):
        item = self.current_favorite()
        if item:
            details = item.workspace_label or "ワークスペースの指定なし"
            self.favorite_meta.configure(text=details)

    def use_favorite(self, action):
        item = self.current_favorite()
        if not item:
            self.banner.set("案件を選んでください")
            return
        if action == "edit":
            self.edit_favorite(item)
        elif action == "delete":
            if messagebox.askyesno("案件を削除", f"「{item.name}」をお気に入りから削除しますか？", parent=self.root):
                try:
                    self.manager.delete_favorite(item.id)
                except (ValueError, OSError) as error:
                    self.error(error)
                    return
                self.show("favorites")
        elif action == "history":
            self.history_favorite = item
            self.query.set("")
            self.show("history")
        else:
            self.open_favorite(item, [])

    def edit_favorite(self, item=None):
        dialog = FavoriteDialog(self.root, self, item)
        if dialog.result:
            if self.section == "history":
                self.history_favorite = dialog.result
            self.show(self.section)
            self.banner.set(f"案件「{dialog.result.name}」を保存しました")

    def open_favorite(self, item, args):
        profile = item.profile or self.selection()
        if profile not in self.manager.profiles():
            self.error("この案件のプロファイルを編集して、登録済みのものを選んでください。")
            return
        if not Path(item.folder).is_dir():
            self.error("作業フォルダーが見つかりません。案件を編集して、移動先を選んでください。")
            return
        if self.busy(profile, "login", "delete", "switch", "favorite"):
            self.banner.set("このアカウントで進行中の操作が完了してから起動してください")
            return
        keep = bool(args)
        command_args = self.session_command(args)
        if not item.workspace_id:
            self.terminal(profile, command_args, cwd=Path(item.folder), keep=keep)
            return
        self.banner.set(f"案件「{item.name}」のワークスペースを確認しています…")

        def check():
            workspace = self.manager.workspace(profile)
            if not workspace or workspace.account_id != item.workspace_id:
                actual = workspace.label if workspace else "取得できません"
                raise ValueError(f"案件のワークスペースは「{item.workspace_label or '指定済み'}」です。\n"
                                 f"codex-{profile} の現在のワークスペースは「{actual}」です。\n"
                                 "アカウント管理で切り替えるか、案件の設定を見直してください。")
            return Path(item.folder), command_args, keep

        self.work("favorite", profile, check)

    def terminal(self, name, args, *, cwd=None, keep=False):
        if ("switch", name) in self.pending:
            self.banner.set("ワークスペースの切り替えが完了してから起動してください")
            return None
        executable = Path(sys.executable).with_name("python.exe")
        command = [str(executable), str(PROJECT / "manager.py")]
        if keep:
            command.append(KEEP_OPEN)
        command.extend([name, *args])
        try:
            process = subprocess.Popen(command, cwd=cwd or self.cwd,
                                       creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError as err:
            self.error(err)
            return None
        self.banner.set(f"codex-{name} をターミナルで起動しました")
        return process

    def login(self, name, *, device):
        if self.busy(name, "login", "delete", "switch", "favorite"):
            self.banner.set(f"codex-{name} の進行中の操作を確認してください")
            return
        args = ["login", "--device-auth"] if device else ["login"]
        process = self.terminal(name, args, keep=True)
        if process:
            self.invalidate_usage(name)
            self.work("login", name, process.wait)
            if self.section == "accounts" and self.selection() == name:
                self.show_usage(name)

    def set_default(self, name):
        try:
            self.manager.select(name)
        except (ValueError, OSError) as err:
            self.error(err)
            return
        self.refresh(name)
        self.banner.set(f"codex-profile で codex-{name} が起動します")

    def add(self):
        name = simpledialog.askstring("アカウントを追加", "codex- に続く名前を入力してください。",
                                      initialvalue=next((c for c in "defghijklmnopqrstuvwxyz"
                                                         if c not in self.profiles), ""),
                                      parent=self.root)
        if name and name.strip():
            self.banner.set("共有設定とCLIコマンドを準備しています…")
            self.work("add", name.strip().lower(), lambda: self.manager.add(name))

    def export_profiles(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, title="プロファイルをエクスポート", defaultextension=".json",
            initialfile="codex-profile-transfer.json", filetypes=[("JSON ファイル", "*.json")],
        )
        if not path:
            return
        try:
            self.manager.export_profiles(path)
        except (OSError, ValueError) as error:
            self.error(error)
            return
        self.banner.set("移行用ファイルを保存しました")

    def import_profiles(self):
        if ("import", "") in self.pending:
            return
        path = filedialog.askopenfilename(parent=self.root, title="プロファイルをインポート",
                                          filetypes=[("JSON ファイル", "*.json")])
        if path:
            self.banner.set("プロファイルをインポート中…")
            self.work("import", "", lambda: self.manager.import_profiles(path))

    def remove(self, name):
        if self.busy(name, "login", "delete", "switch", "favorite"):
            self.banner.set("進行中の操作が完了してから削除してください")
            return
        if messagebox.askyesno("アカウントを削除",
                               f"codex-{name} のログイン情報と登録を削除します。共有履歴は保持されます。",
                               parent=self.root):
            self.work("delete", name, lambda: self.logout_and_remove(name))

    def logout_and_remove(self, name):
        result = self.manager.run(name, ["logout"], capture_output=True, timeout=30,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError("Codexのログアウトに失敗しました。認証状態を確認してください。")
        self.manager.unregister(name)

    def start_update(self):
        self.banner.set("GitHub から最新版を取得しています…")
        self.work("update", "", update_app)

    def choose_directory(self):
        path = filedialog.askdirectory(initialdir=self.cwd, parent=self.root)
        if path:
            self.cwd = Path(path)
            self.working.set(path)

    def check_visible_auth(self):
        if name := self.selection():
            self.check_auth(name)

    def check_auth(self, name, *, force=False):
        if self.busy(name, "login", "delete", "switch"):
            return
        if ("status", name) in self.pending:
            if force:
                self.auth_recheck.add(name)
            return
        if not force and time.monotonic() - self.auth_checked.get(name, float("-inf")) < 90:
            return

        def fetch():
            status, identity = self.manager.status(name)
            options = self.manager.account_options(name) if status == "接続済み" else None
            return status, identity, options

        self.work("status", name, fetch)

    def work(self, action, name, operation):
        key = (action, name)
        if key in self.pending:
            return
        self.pending.add(key)

        def worker():
            try:
                self.results.put((key, operation(), None))
            except Exception as error:
                self.results.put((key, None, error))

        if action in ("status", "usage"):
            self.auth_workers.submit(worker)
        else:
            threading.Thread(target=worker, daemon=True).start()

    def busy(self, name, *actions):
        return any((action, name) in self.pending for action in actions)

    def poll(self):
        try:
            while not self.results.empty():
                self.finish(*self.results.get())
        finally:
            # One failed update must not stop later results from reaching the window.
            self.root.after(120, self.poll)

    def finish(self, key, value, error):
        action, name = key
        self.pending.discard(key)
        if action == "status":
            self.finish_status(name, value, error)
        elif action == "usage":
            self.finish_usage(name, value, error)
        elif action == "switch":
            self.finish_switch(name, value, error)
        elif action == "models":
            # A failed fetch leaves both choices unset. The next account check tries again.
            if value:
                self.models = value
                self.show_models()
        elif action == "import":
            self.refresh(preferred=value.added[0] if value and value.added else None)
            if error:
                self.banner.set("")
                self.error(error)
            else:
                summary = f"追加 {len(value.added)} 件 · 登録済み {len(value.skipped)} 件"
                if value.added:
                    summary += "。未認証のプロファイルはログインしてください。"
                self.banner.set(summary)
        elif error:
            self.banner.set("")
            self.error(error)
        elif action == "favorite":
            folder, args, keep = value
            self.terminal(name, args, cwd=folder, keep=keep)
        elif action == "add":
            self.refresh(name)
            self.banner.set(f"codex-{name} を追加しました。ブラウザーからログインできます。")
        elif action == "delete":
            self.auth.pop(name, None)
            self.auth_checked.pop(name, None)
            self.accounts.pop(name, None)
            self.invalidate_usage(name)
            self.refresh()
            self.banner.set(f"codex-{name} を削除しました")
        elif action == "login":
            self.check_auth(name, force=True)
        elif action == "update":
            self.banner.set("最新版を入れました。終了して開き直すと反映されます")
            if messagebox.askyesno("最新版に更新", "GitHub の最新版を入れました。\n管理画面を開き直して反映しますか？",
                                   parent=self.root):
                if self.panel:
                    self.panel.quit(value)
                else:
                    self.restart = value
                    self.root.after_idle(self.root.destroy)

    def finish_status(self, name, value, error):
        recheck = name in self.auth_recheck
        self.auth_recheck.discard(name)
        if name not in self.profiles or self.busy(name, "login", "delete", "switch"):
            return
        if recheck:
            self.check_auth(name, force=True)
            return
        self.auth_checked[name] = time.monotonic()
        self.apply_account(name, *(("認証状態を取得できません", "", None) if error else value))

    def finish_usage(self, name, value, error):
        if name not in self.profiles or self.busy(name, "switch"):
            return
        account = self.accounts.get(name)
        if error:
            if account and account.current:
                self.usage[name] = (account.current.account_id, None, time.monotonic())
        elif value:
            revision, workspace_id, snapshot = value
            if (revision == self.usage_revision.get(name, 0) and account and account.current
                    and account.current.account_id == workspace_id):
                self.usage[name] = (workspace_id, snapshot, time.monotonic())
        if self.section == "accounts" and self.selection() == name:
            self.show_usage(name)
            if not error and name not in self.usage:
                self.check_usage(name)

    def finish_switch(self, name, value, error):
        self.invalidate_usage(name)
        identity = self.auth.get(name, ("", "", None))[1]
        if error:
            self.apply_account(name, "接続状態を再確認中…", identity, None)
            self.check_auth(name, force=True)
            self.banner.set("現在のワークスペースを再確認しています")
            self.error(error)
            return
        if self.panel:
            self.panel.commands.put(("switch", (name,)))
        self.auth_checked[name] = time.monotonic()
        if ("status", name) in self.pending:
            self.auth_recheck.add(name)
        self.apply_account(name, "接続済み", identity, value)
        self.banner.set(f"codex-{name} を「{value.current.label}」に切り替えました")

    def apply_account(self, name, status, identity, account):
        old = self.auth.get(name, ("", "", None))[2]
        current = account.current if account else None
        if (old.account_id if old else None) != (current.account_id if current else None):
            self.invalidate_usage(name)
        if account:
            self.accounts[name] = account
        else:
            self.accounts.pop(name, None)
        if status == "接続済み" and not self.models:
            # shortcut: one list for every account, split it when accounts start offering different models.
            self.work("models", "", lambda: self.manager.models(name))
        self.auth[name] = (status, identity, current)
        selected = self.selection()
        self.update_profile_list(selected)
        if self.section == "accounts" and selected == name:
            self.show_auth(name)
            self.check_usage(name)

    def error(self, error):
        messagebox.showerror("Codex Profile Manager", str(error), parent=self.root)

    def callback_failed(self, _kind, error, _trace):
        # pythonw has no console, so Tkinter's default report would vanish.
        if sys.stderr:
            traceback.print_exception(error)
        self.banner.set(f"画面の処理に失敗しました。もう一度お試しください。（{failure_label(error)}）")

    def reveal(self):
        """Bring the window forward from the tray, the taskbar or behind other windows."""
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(500, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    def watch_launches(self, instance):
        self.root.after(200, self.watch_launches, instance)
        if instance.requested():
            self.reveal()
            instance.confirm()


class WorkspaceDialog(simpledialog.Dialog):
    def __init__(self, parent, current, options):
        self.current = current
        self.options = options
        super().__init__(parent, "ワークスペースを切り替える")

    def body(self, master):
        self.choice = tk.StringVar(master)
        ttk.Label(master, text=f"現在のワークスペース  {self.current}", padding=(5, 4)).pack(fill="x")
        ttk.Label(master, text="切り替え先", padding=(5, 4)).pack(fill="x")
        names = Counter(item.label for item in self.options)
        labels = [
            item.label if names[item.label] == 1 else f"{item.label}  ({index} · …{item.account_id[-8:]})"
            for index, item in enumerate(self.options, 1)
        ]
        chooser = ttk.Combobox(master, textvariable=self.choice, state="readonly", width=43,
                               values=labels)
        chooser.pack(fill="x", padx=5)
        if len(self.options) == 1:
            chooser.current(0)
        ttk.Label(master, text="切り替え後は、新しく開くCodexに反映されます。\n"
                               "開いているCLIは、以前の接続を使い続ける場合があります。",
                  padding=(5, 5), justify="left").pack(fill="x")
        self.chooser = chooser
        return chooser

    def buttonbox(self):
        box = ttk.Frame(self)
        ttk.Button(box, text="切り替える", command=self.ok).pack(side="left", padx=6, pady=5)
        ttk.Button(box, text="キャンセル", command=self.cancel).pack(side="left", padx=6, pady=5)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)
        box.pack()

    def validate(self):
        return self.chooser.current() >= 0

    def apply(self):
        self.result = self.options[self.chooser.current()]


class FavoriteDialog(simpledialog.Dialog):
    FOLLOW_SELECTION = "左側で選択中のアカウント"
    UNBOUND = "指定なし"
    KEEP = "保存済みのワークスペースを維持"
    CURRENT = "このプロファイルで現在選択中のワークスペース"

    def __init__(self, parent, app, item):
        self.app = app
        self.item = item
        super().__init__(parent, "案件を編集" if item else "案件を追加")

    def body(self, master):
        original = self.item
        selected = original.profile if original else self.app.selection()
        self.name_input = tk.StringVar(master, original.name if original else "")
        self.directory = tk.StringVar(master, original.folder if original else str(self.app.cwd))
        self.profile = tk.StringVar(master, f"codex-{selected}" if selected else self.FOLLOW_SELECTION)
        self.binding = tk.StringVar(master, self.KEEP if original and original.workspace_id else self.UNBOUND)
        ttk.Label(master, text="案件名").grid(row=0, column=0, sticky="w", padx=5, pady=5)
        entry = ttk.Entry(master, textvariable=self.name_input, width=44)
        entry.grid(row=0, column=1, columnspan=2, sticky="ew", padx=5)
        ttk.Label(master, text="フォルダー").grid(row=1, column=0, sticky="w", padx=5, pady=5)
        ttk.Entry(master, textvariable=self.directory).grid(row=1, column=1, sticky="ew", padx=5)
        ttk.Button(master, text="選択…", command=self.browse).grid(row=1, column=2, padx=5)
        ttk.Label(master, text="プロファイル").grid(row=2, column=0, sticky="w", padx=5, pady=5)
        ttk.Combobox(master, state="readonly", textvariable=self.profile, values=[
            self.FOLLOW_SELECTION, *(f"codex-{name}" for name in self.app.profiles),
        ]).grid(row=2, column=1, columnspan=2, sticky="ew", padx=5)
        ttk.Label(master, text="ワークスペース").grid(row=3, column=0, sticky="w", padx=5, pady=5)
        self.workspace_choices = ttk.Combobox(master, state="readonly", textvariable=self.binding, width=42)
        self.workspace_choices.grid(row=3, column=1, columnspan=2, sticky="ew", padx=5)
        self.profile.trace_add("write", self.update_choices)
        self.update_choices()
        return entry

    def profile_name(self):
        return self.profile.get().removeprefix("codex-") if self.profile.get().startswith("codex-") else None

    def update_choices(self, *_args):
        profile = self.profile_name()
        options = [self.UNBOUND]
        if self.item and self.item.workspace_id and profile == self.item.profile:
            options.append(self.KEEP)
        account = self.app.accounts.get(profile)
        if account and account.current:
            options.append(self.CURRENT)
        self.workspace_choices.configure(values=options)
        if self.binding.get() not in options:
            self.binding.set(self.UNBOUND)

    def browse(self):
        selected = filedialog.askdirectory(initialdir=self.directory.get(), parent=self)
        if selected:
            self.directory.set(selected)

    def buttonbox(self):
        box = ttk.Frame(self)
        ttk.Button(box, text="保存", command=self.ok).pack(side="left", padx=6, pady=5)
        ttk.Button(box, text="キャンセル", command=self.cancel).pack(side="left", padx=6, pady=5)
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)
        box.pack()

    def validate(self):
        profile = self.profile_name()
        workspace_id = workspace_label = None
        if self.binding.get() == self.KEEP and self.item:
            workspace_id, workspace_label = self.item.workspace_id, self.item.workspace_label
        elif self.binding.get() == self.CURRENT:
            account = self.app.accounts.get(profile)
            if not account or not account.current:
                messagebox.showerror("案件の設定", "ワークスペースを確認してから保存してください。", parent=self)
                return False
            workspace_id, workspace_label = account.current.account_id, account.current.label
        try:
            self.result = self.app.manager.save_favorite(
                self.name_input.get(), self.directory.get(), profile, workspace_id, workspace_label,
                favorite_id=self.item.id if self.item else None,
            )
        except (ValueError, OSError) as error:
            messagebox.showerror("案件の設定", str(error), parent=self)
            return False
        return True


def main():
    manager = Manager.installed()
    instance = None if "--smoke" in sys.argv else Instance(manager.data)
    if instance and instance.running:
        # Windows startup passes --background. It should not pull an open window forward.
        if "--background" not in sys.argv and not instance.ask():
            root = tk.Tk()
            root.withdraw()
            messagebox.showwarning("Codex Profile Manager", "すでに起動していますが、応答がありません。\n"
                                   "タスクトレイのアイコンから終了するか、少し待ってからもう一度開いてください。")
            root.destroy()
        return
    root = tk.Tk()
    if not manager.registry.is_file():
        root.withdraw()
        messagebox.showerror("Codex Profile Manager", "Install.ps1 を実行してセットアップしてください。")
        root.destroy()
        return
    app = App(root, manager)
    if instance:
        app.watch_launches(instance)
    else:
        root.after(1000, root.destroy)
    root.mainloop()
    if instance:
        # Account checks can keep the process alive for a while. Let a new launch start now.
        instance.close()
    if app.restart:
        subprocess.Popen(app.restart, cwd=Path(app.restart[1]).parent)


if __name__ == "__main__":
    main()
