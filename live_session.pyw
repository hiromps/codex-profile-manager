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
from tkinter import ttk

DB = Path(os.environ["LOCALAPPDATA"]) / "CodexProfileManager" / "continuity.sqlite"


def job(sid):
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("SELECT profile,folder,rollout,state,pid,error FROM jobs WHERE sid=?", (sid,)).fetchone()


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


def main(sid):
    info = job(sid)
    if not info:
        return
    path = Path(info["rollout"])
    win = tk.Tk()
    project = Path(info["folder"]).name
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
        nonlocal offset
        follow = offset == 0 or log.yview()[1] >= .995
        try:
            row = job(sid)
            state = {"RUNNING":"実行中","DONE":"完了","REVIEW":"要確認","WAIT":"待機中"}.get(row["state"],row["state"])
            pid = f"   PID {row['pid']}" if row["pid"] else ""
            status.configure(text=f"codex-{row['profile']}   ·   {state}{pid}   ·   {datetime.now():%H:%M:%S}")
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
            if follow:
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
    main(str(uuid.UUID(sys.argv[1])))
