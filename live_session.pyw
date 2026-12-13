"""Read-only progress window for a running Codex Profile Manager job."""
import json
import os
import re
import sqlite3
import sys
import tkinter as tk
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from manager import Manager, open_read

DB = Path(os.environ["LOCALAPPDATA"]) / "CodexProfileManager" / "continuity.sqlite"


def running_sid():
    if DB.is_file():
        with closing(open_read(DB)) as db:
            row = db.execute("SELECT sid FROM jobs WHERE state='RUNNING' ORDER BY created DESC LIMIT 1").fetchone()
            if row:
                return row[0]


def job(sid):
    if not DB.is_file():
        return None
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        db.row_factory = sqlite3.Row
        # The supervisor tracks a fork's process under its parent job.
        return db.execute("""SELECT sid,profile,folder,rollout,state,pid,error,reason FROM jobs
                          WHERE sid=? OR (checkpoint LIKE 'handoff:%' AND reason=?)
                          ORDER BY sid=? DESC LIMIT 1""", (sid, "分岐先 " + sid, sid)).fetchone()


def history(info, sid):
    if info and info["sid"] == sid and Path(info["rollout"]).is_file():
        return Path(info["rollout"]), info["folder"]
    with closing(open_read(Manager.installed().shared / "state_5.sqlite")) as db:
        row = db.execute("SELECT rollout_path,cwd FROM threads WHERE id=?", (sid,)).fetchone()
    if not row or not row[0] or not Path(row[0]).is_file():
        raise FileNotFoundError(sid)
    return Path(row[0]), row[1]


def target(sid, row, follow):
    if follow and row and row["sid"] == sid and (row["reason"] or "").startswith("分岐先 "):
        return str(uuid.UUID(row["reason"].split(" ", 1)[1]))
    return sid


def describe(record):
    p = record["payload"]
    kind = p.get("type")
    if record["type"] == "response_item" and kind == "message" and p.get("role") == "assistant":
        return "agent", "\n".join(v["text"] for v in p["content"] if v.get("type") == "output_text")
    if record["type"] != "event_msg":
        return
    if kind == "task_started":
        return "agent", "作業開始"
    if kind == "task_complete":
        return ("warn", "ターン終了 · エラーあり") if p.get("error") else ("agent", "ターン終了")
    if kind == "turn_aborted":
        return "warn", "中断"
    if kind != "item_completed":
        return
    item = p["item"]
    if item.get("type") != "CommandExecution":
        return
    # Avoid displaying credentials in arguments, environment variables or output.
    cmd = " ".join(item.get("command") or [])
    files = list(dict.fromkeys(re.findall(r"[\w.-]+\.(?:py|tsx?|jsx?|md|html|css|sql|ps1)\b", cmd, re.I)))
    label = "テスト" if "pytest" in cmd else "コマンド"
    if files:
        label += "   " + ", ".join(files[:4])
    code = item.get("exit_code")
    ok = code == 0 or (code is None and item.get("status") == "completed")
    return ("ok" if ok else "warn"), label + ("   ✓" if ok else f"   終了コード {code}")


def main(requested, follow=False):
    info = job(requested)
    sid = target(requested, info, follow)
    path, folder = history(info, sid)
    win = tk.Tk()
    project = Path(folder).name
    win.title(f"Codex  ·  {project}  |  ライブ進捗  ·  {sid[:8]}")
    win.geometry(f"{min(930,win.winfo_screenwidth()-100)}x{min(660,win.winfo_screenheight()-120)}+48+42")
    win.configure(bg="#11202c")
    win.option_add("*Font", "{Yu Gothic UI} 10")
    header = tk.Frame(win, bg="#11202c")
    header.pack(fill="x", padx=20, pady=(14,6))
    tk.Label(header, text=project, font=("Segoe UI Semibold",16), fg="white", bg="#11202c").pack(side="left")
    status = tk.Label(header, bg="#11202c", fg="#8bf0c6")
    status.pack(side="right")
    area = tk.Frame(win)
    area.pack(fill="both", expand=True, padx=20, pady=6)
    log = tk.Text(area, wrap="word", bg="#09141e", fg="#dbe5ed", padx=15, pady=12, bd=0,
                  font=("Yu Gothic UI",11), spacing3=5, state="disabled", height=8, width=40)
    scroll = ttk.Scrollbar(area, command=log.yview)
    scroll.pack(side="right",fill="y")
    log.configure(yscrollcommand=scroll.set)
    log.pack(fill="both",expand=True)
    for tag,color in (("time","#8299ad"),("agent","#9ae9ff"),("ok","#c3ddcf"),("warn","#ffb287")):
        log.tag_configure(tag,foreground=color)
    footer = tk.Frame(win,bg="#11202c")
    footer.pack(fill="x",padx=20,pady=(4,14))
    tk.Label(footer,text="閲覧専用   ·   閉じても作業は続きます",bg="#11202c",fg="#aabccd").pack(side="left")
    ttk.Button(footer,text="最新へ",command=lambda:log.see("end")).pack(side="right")
    def copy():
        win.clipboard_clear()
        win.clipboard_append(sid)
    ttk.Button(footer,text="IDをコピー",command=copy).pack(side="right",padx=8)
    offset = 0
    def refresh():
        nonlocal offset, sid, path
        follow_scroll = offset == 0 or log.yview()[1] >= .995
        try:
            row = job(requested)
            current = target(requested, row, follow)
            if current != sid:
                path, _ = history(row, current)
                sid, offset, follow_scroll = current, 0, True
                log.configure(state="normal")
                log.delete("1.0", "end")
                log.configure(state="disabled")
                win.title(f"Codex  ·  {project}  |  ライブ進捗  ·  {sid[:8]}")
            label = "共有履歴"
            if row and (sid != row["sid"] or not (row["reason"] or "").startswith("分岐先 ")):
                state = {"RUNNING":"実行中","DONE":"完了","REVIEW":"要確認","WAIT":"待機中"}.get(row["state"],row["state"])
                pid = f"   PID {row['pid']}" if row["pid"] else ""
                label = f"codex-{row['profile']}   ·   {state}{pid}"
            status.configure(text=f"{label}   ·   {datetime.now():%H:%M:%S}")
            with path.open("rb") as stream:
                stream.seek(offset)
                while line := stream.readline():
                    if not line.endswith(b"\n"):
                        break
                    offset = stream.tell()
                    try:
                        record = json.loads(line)
                        event = describe(record)
                        if not event:
                            continue
                        stamp = datetime.fromisoformat(record["timestamp"]).astimezone()
                        log.configure(state="normal")
                        log.insert("end",f"{stamp:%H:%M:%S}   ","time")
                        log.insert("end",event[1]+"\n",event[0])
                    except (KeyError, ValueError, TypeError, AttributeError):
                        continue
            log.configure(state="disabled")
            if follow_scroll:
                log.see("end")
        except (sqlite3.Error,OSError):
            status.configure(text="履歴を再確認しています")
        win.after(1000,refresh)
    refresh()
    win.attributes("-topmost",True)
    win.lift()
    win.after(500,lambda:win.attributes("-topmost",False))
    win.mainloop()


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--running"]:
            if active := running_sid():
                main(active, follow=True)
            else:
                messagebox.showinfo("ライブ進捗", "現在実行中の管理ジョブはありません。過去の作業は管理画面の「共有履歴」から開けます。")
        else:
            main(str(uuid.UUID(sys.argv[1])), "--follow" in sys.argv[2:])
    except (IndexError, ValueError, OSError, sqlite3.Error):
        messagebox.showerror("ライブ進捗", "履歴を開けませんでした。セッションIDと履歴の保存先を確認してください。")
