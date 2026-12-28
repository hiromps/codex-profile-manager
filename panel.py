import queue
import sys
import threading
import time
import tkinter as tk
import winreg
from pathlib import Path
from tkinter import ttk, messagebox, simpledialog

from continuity import Engine, supervise


def stamp(value):
    return time.strftime("%m/%d %H:%M", time.localtime(value)) if value else "不明"


def startup(on):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
        if on:
            winreg.SetValueEx(key, "CodexProfileManager", 0, winreg.REG_SZ,
                              f'"{Path(sys.executable).with_name("pythonw.exe")}" "{Path(__file__).with_name("app.pyw")}" --background')
        else:
            try:
                winreg.DeleteValue(key, "CodexProfileManager")
            except FileNotFoundError:
                pass


class Panel:
    secondary = False
    closed = False
    tray = None
    window = None

    def __init__(self, app):
        self.app, self.root = app, app.root
        self.engine = Engine(app.manager)
        self.commands, self.notices = queue.Queue(), queue.Queue()
        self.accounts = {}
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.setup_tray()
        threading.Thread(target=self.run, daemon=True).start()
        self.poll()
        # Without a tray icon, closing would end the app right after Windows starts it.
        if "--background" in sys.argv and self.engine.cfg["background"] and self.tray:
            self.close()

    def run(self):
        worker = Engine(self.app.manager)
        worker.accounts = self.accounts
        worker.notify = lambda event, name: self.notices.put((event, name))
        supervise(worker, self.commands, self.notices)

    def register(self):
        selection, name = self.app.tree.selection(), self.app.selection()
        if selection and name and messagebox.askyesno("継続管理",
                f"{name} の現在のワークスペースにこの会話を送信する権限がありますか？\n自動再開が有効なら利用可能時に読み取り専用で実行します。"):
            self.commands.put(("register", (name, selection[0])))
            self.show()

    def close(self):
        if self.secondary:
            self.root.destroy()
        elif self.engine.cfg["background"] and self.tray:
            if self.window:
                self.window.withdraw()
            self.root.withdraw()
        else:
            self.quit()

    def quit(self, restart=()):
        self.app.banner.set("実行中の確認が終わりしだい終了します…")
        self.commands.put(("exit", restart))

    def setup_tray(self):
        try:
            import pystray as tray
            from PIL import Image
        except ImportError:
            return
        def item(title, action):
            # The default entry also answers a left click on the icon.
            return tray.MenuItem(title, lambda: self.notices.put((action, "")), default=action == "show")
        self.tray = tray.Icon("CodexProfileManager", Image.new("RGB", (32, 32), "#14887c"),
            "Codex Profile Manager", tray.Menu(item("表示", "show"), item("監視開始", "start"),
            item("一時停止", "pause"), item("監視停止", "stop"), item("終了", "quit")))
        self.tray.run_detached()

    def poll(self):
        try:
            while not self.closed and not self.notices.empty():
                self.handle(*self.notices.get())
        finally:
            # One failed notice must not stop later ones, such as the request to exit.
            if not self.closed:
                self.root.after(500, self.poll)

    def handle(self, event, name):
        if event == "exit":
            self.closed = True
            self.app.restart = name
            try:
                if self.tray:
                    self.tray.stop()
            finally:
                self.root.destroy()
        elif event == "secondary":
            self.secondary = True
        elif event == "default_changed":
            old, target = name
            self.app.refresh(target if self.app.selection() == old else None)
        elif event == "show":
            self.app.reveal()
            self.show()
        elif event == "quit":
            self.quit()
        elif event in ("start", "pause", "stop"):
            self.engine.cfg["monitor"] = event == "start"
            if event == "stop":
                self.engine.cfg["auto"] = False
            self.engine.save()
        elif event == "エラー":
            self.app.reveal()
            messagebox.showwarning("継続管理", name)
        else:
            if event.startswith("監視"):
                self.app.banner.set(name)
            if self.tray:
                self.tray.notify(name, event)

    def open_running(self):
        running = next((j for j in self.engine.jobs() if j["state"] == "RUNNING"), None)
        if running:
            self.app.open_progress(running["sid"], follow=True)
        else:
            self.show()
            self.tabs.select(self.jobs.master)
            self.window.update_idletasks()
            self.refresh(schedule=False)
            self.jobs.focus_set()

    def show(self):
        if self.window and self.window.winfo_exists():
            self.window.deiconify()
            self.window.lift()
            return
        w = self.window = tk.Toplevel(self.root)
        w.title("作業継続管理")
        w.geometry("1040x540")
        w.protocol("WM_DELETE_WINDOW", w.withdraw)
        self.summary = ttk.Label(w, padding=12)
        self.summary.pack()
        tabs = self.tabs = ttk.Notebook(w)
        tabs.pack(fill="both", expand=True)
        def table(title, columns, *, actions=False):
            frame = ttk.Frame(tabs)
            tabs.add(frame, text=title)
            if actions:
                bar = ttk.Frame(frame, padding=(6, 5))
                bar.pack(side="bottom", fill="x")
            tree = ttk.Treeview(frame, columns=columns.split(), show="headings", selectmode="browse")
            scroll = ttk.Scrollbar(frame, command=tree.yview)
            scroll.pack(side="right", fill="y")
            tree.configure(yscrollcommand=scroll.set)
            tree.pack(fill="both", expand=True)
            for col in tree["columns"]:
                tree.heading(col, text=col)
                tree.column(col, width=95, minwidth=35)
            return (tree, bar) if actions else tree
        self.names = table("アカウント", "名前 プラン 組織 認証 状態 優先 枠 残量/使用 リセット 更新")
        self.jobs, job_bar = table("セッション", "案件 ID 名前 状態 理由 予定 PID 回数 対処", actions=True)
        self.events, event_bar = table("履歴", "日時 種類 名前 ID 結果 詳細", actions=True)
        def copy_event_id():
            selected = self.events.selection()
            if selected:
                sid = self.events.set(selected[0], "ID")
                if sid:
                    self.root.clipboard_clear()
                    self.root.clipboard_append(sid)
        def view_selected(tree):
            selected = tree.selection()
            sid = tree.set(selected[0], "ID") if selected else None
            self.app.open_progress(sid, follow=tree is self.jobs)

        for tree, bar in ((self.jobs, job_bar), (self.events, event_bar)):
            ttk.Button(bar, text="ライブ進捗を開く", style="Primary.TButton",
                       command=lambda t=tree: view_selected(t)).pack(side="left", padx=(0, 10))
        ttk.Button(event_bar, text="選択した履歴のセッションIDをコピー",
                   command=copy_event_id).pack(side="left")
        ttk.Button(self.names.master, text="選択したプロファイルの優先順位・有効設定",
                   command=self.profile).pack()
        for title, state in [("手動再開", "MANUAL"), ("一時停止", "PAUSED"), ("キャンセル", "CANCELLED")]:
            ttk.Button(job_bar, text=title, command=lambda s=state:
                       self.jobs.selection() and self.commands.put(("action", (self.jobs.selection()[0], s)))).pack(side="left")
        ttk.Label(job_bar, text="実行中は終了まで待機します").pack(side="left", padx=8)
        frame = ttk.Frame(tabs, padding=12)
        tabs.add(frame, text="設定")
        cfg = self.engine.cfg
        fields = {}
        for i, (key, title) in enumerate(zip(("monitor","auto","background","startup"),
                ("監視","自動再開（監視中のみ）","閉じても常駐","Windowsログイン時に起動"))):
            fields[key] = tk.BooleanVar(value=cfg[key])
            ttk.Checkbutton(frame, text=title, variable=fields[key]).grid(row=i,column=0,sticky="w")
        fields["auto_switch"] = tk.BooleanVar(value=cfg["auto_switch"])
        ttk.Checkbutton(frame, text="利用枠が0なら既定を自動切り替え（監視中のみ）",
                        variable=fields["auto_switch"]).grid(row=4,column=0,columnspan=2,sticky="w")
        for i, (key, title) in enumerate(zip(("interval","days","retries"),
                ("監視間隔 秒（60以上）","ログ保存日数","最大再試行回数（0～10）")), 5):
            fields[key] = tk.StringVar(value=cfg[key])
            ttk.Label(frame,text=title).grid(row=i,column=0)
            ttk.Entry(frame,textvariable=fields[key]).grid(row=i,column=1)
        alerts = {}
        for i, event in enumerate("残り20% 残り10% LIMIT_REACHED WAITING_RESET 保存完了 利用枠回復 再開成功 要確認 AUTH_EXPIRED NETWORK_ERROR SERVICE_ERROR リセット待機 再開開始 UNKNOWN 切り替え".split()):
            alerts[event] = tk.BooleanVar(value=event not in cfg["muted"])
            ttk.Checkbutton(frame,text="通知 "+event,variable=alerts[event]).grid(row=i%8,column=2+i//8,sticky="w")
        def save():
            try:
                values = {k:v.get() if isinstance(v, tk.BooleanVar) else int(v.get()) for k,v in fields.items()}
                if not (60<=values["interval"]<=86400 and 1<=values["days"]<=3650 and 0<=values["retries"]<=10):
                    raise ValueError()
                if values["background"] and not self.tray:
                    return messagebox.showerror("常駐", "python -m pip install pystray pillow を実行後に再起動してください")
                if values["startup"] != cfg["startup"]:
                    startup(values["startup"])
                cfg.update(values, muted=[k for k,v in alerts.items() if not v.get()])
                self.engine.save()
                tabs.select(0)
            except (ValueError, OSError):
                messagebox.showerror("設定", "数値と自動起動の書き込み権限を確認してください")
        fields["handoff"] = tk.BooleanVar(value=cfg["handoff"])
        ttk.Checkbutton(frame, text="上限で停止したCLI会話を別アカウントで自動再開（履歴共有・YOLO固定・承認なし）",
                        variable=fields["handoff"]).grid(row=8,column=0,columnspan=4,sticky="w")
        fields["prefer_capacity"] = tk.BooleanVar(value=cfg["prefer_capacity"])
        ttk.Checkbutton(frame, text="引き継ぎ先は利用枠の残量が最大のプロファイルを選ぶ（全枠で残り20%超）",
                        variable=fields["prefer_capacity"]).grid(row=9,column=0,columnspan=4,sticky="w")
        ttk.Button(frame,text="設定を保存",command=save).grid(row=10,column=0)
        self.refresh()

    def profile(self):
        if self.names.selection():
            name = self.names.item(self.names.selection()[0], "values")[0]
            rank = simpledialog.askinteger("優先順位", "小さい順に確認。0で無効", minvalue=0)
            if rank is not None:
                self.engine.cfg["profiles"][name] = [rank, bool(rank)]
                self.engine.save()

    def refresh(self, schedule=True):
        if schedule:
            self.root.after(3000, self.refresh)
        if not self.window.winfo_viewable():
            return
        cfg, jobs = self.engine.cfg, self.engine.jobs()
        def update(tree, rows):
            selected = tree.selection()
            tree.delete(*tree.get_children())
            for key, values in rows:
                tree.insert("", "end", iid=key, values=values)
            if selected and tree.exists(selected[0]):
                tree.selection_set(selected[0])
        rows, resets, available = [], [], 0
        profiles = self.app.manager.profiles()
        running = [j["profile"] for j in jobs if j["state"]=="RUNNING"]
        for name in profiles:
            rank, enabled = cfg["profiles"].get(name,[100,True])
            a = self.accounts.get(name,{})
            state = a.get("state","UNKNOWN") if enabled else "DISABLED"
            if name in running:
                state = "RUNNING"
            available += state in ("AVAILABLE","LOW_QUOTA")
            for i,b in enumerate(a.get("windows") or [None]):
                reset = b and b.resets_at
                if reset and reset>time.time() and enabled:
                    resets.append(reset)
                rows.append((f"{name}:{i}", (name,a.get("plan") or "不明",a.get("label","不明"),
                    "接続" if a.get("key") else "要確認",state,rank,
                    f"{b.bucket} {b.minutes or '?'}分" if b else "不明",
                    f"{'▰'*(b.remaining//20)} {b.remaining}/{100-b.remaining}%" if b else "不明",
                    stamp(reset)+(f" 残{max(0,int((reset-time.time())/60))}分" if reset else ""),stamp(a.get("at")))))
        update(self.names,rows)
        update(self.jobs,[(j["sid"],(Path(j["folder"]).name,j["sid"],j["profile"],j["state"],j["reason"],
            stamp(j["due"]),j["pid"] or "-",j["tries"],j["error"] or "")) for j in jobs])
        update(self.events,[(str(e["rowid"]),(stamp(e["at"]),e["event"],e["profile"],e["sid"],e["result"],e["summary"]))
            for e in self.engine.db.execute("SELECT rowid,* FROM events ORDER BY at DESC LIMIT 200")])
        waiting = sum(j["state"]=="WAIT" for j in jobs)
        self.summary.configure(text=f"登録 {len(profiles)}   利用可能 {available}   実行 {len(running)}   待機 {waiting}   次回 {stamp(min(resets,default=None))}   監視 {cfg['monitor']}   自動再開 {cfg['auto']}")
