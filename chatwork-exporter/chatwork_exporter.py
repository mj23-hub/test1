# -*- coding: utf-8 -*-
"""チャットワーク → Excel エクスポーター（GUI）"""
import os
import queue
import threading
import tkinter as tk
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

import cw_core

APP_NAME = "Chatwork → Excel エクスポーター"
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_NAME)
        self.geometry("880x720")
        self.minsize(720, 560)
        self.q = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None
        self.rooms = []
        self.checked = set()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll)

    # ---------------- 画面 ----------------
    def _build(self):
        pad = {"padx": 8, "pady": 4}

        f1 = ttk.LabelFrame(self, text="① ログイン")
        f1.pack(fill="x", **pad)
        bf = ttk.Frame(f1)
        bf.pack(fill="x", padx=6, pady=(4, 0))
        ttk.Label(bf, text="使うブラウザ:").pack(side="left")
        self.browser_var = tk.StringVar(value="chrome")
        for ch, label in cw_core.BROWSERS.items():
            ttk.Radiobutton(bf, text=label, variable=self.browser_var, value=ch).pack(side="left", padx=6)
        lf = ttk.Frame(f1)
        lf.pack(fill="x", padx=6, pady=4)
        self.btn_rooms = ttk.Button(lf, text="ブラウザを開いてログイン → チャット一覧を取得", command=self.load_rooms)
        self.btn_rooms.pack(side="left")
        ttk.Label(lf, text="開いたブラウザでチャットワークにログインしてください（2回目からは自動）。",
                  foreground="#555").pack(side="left", padx=8)

        f2 = ttk.LabelFrame(self, text="② 出力するチャットを選択（行をクリックで ☑/☐ 切替）")
        f2.pack(fill="both", expand=True, **pad)
        bar = ttk.Frame(f2)
        bar.pack(fill="x")
        ttk.Button(bar, text="すべて選択", command=lambda: self._check_all(True)).pack(side="left", padx=4, pady=4)
        ttk.Button(bar, text="すべて解除", command=lambda: self._check_all(False)).pack(side="left", padx=4)
        ttk.Label(bar, text="絞り込み:").pack(side="left", padx=(16, 2))
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *a: self._refresh_tree())
        ttk.Entry(bar, textvariable=self.filter_var, width=24).pack(side="left")
        ttk.Label(bar, text="ルームID/URLで追加:").pack(side="left", padx=(16, 2))
        self.add_var = tk.StringVar()
        ttk.Entry(bar, textvariable=self.add_var, width=16).pack(side="left")
        ttk.Button(bar, text="追加", command=self._add_room).pack(side="left", padx=2)
        self.count_label = ttk.Label(bar, text="")
        self.count_label.pack(side="right", padx=8)

        tf = ttk.Frame(f2)
        tf.pack(fill="both", expand=True, padx=4, pady=4)
        self.tree = ttk.Treeview(tf, columns=("chk", "name", "type", "id"), show="headings", height=10)
        for col, text, w, anchor in (("chk", "", 36, "center"), ("name", "チャット名", 460, "w"),
                                     ("type", "種類", 100, "center"), ("id", "ルームID", 120, "center")):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor=anchor, stretch=(col == "name"))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<space>", self._on_space)

        f3 = ttk.LabelFrame(self, text="③ 出力先")
        f3.pack(fill="x", **pad)
        ttk.Label(f3, text="ログインしたブラウザで、各チャットの過去ログを自動で最後まで遡って取得します（件数が多いと時間がかかります）。",
                  wraplength=820, foreground="#555").pack(anchor="w", padx=6, pady=(4, 0))
        self.attach_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(f3, text="添付ファイルもダウンロードする（Excel と同じ場所の「○○_添付ファイル」フォルダに、チャットごとに保存）",
                        variable=self.attach_var).pack(anchor="w", padx=6)
        self.clean_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(f3, text="[To:] [info] などのタグを読みやすく整形する", variable=self.clean_var).pack(anchor="w", padx=6)
        of = ttk.Frame(f3)
        of.pack(fill="x", padx=6, pady=4)
        ttk.Label(of, text="保存先:").pack(side="left")
        default_out = os.path.join(os.path.expanduser("~"), "Desktop",
                                   f"chatwork_{datetime.now():%Y%m%d}.xlsx")
        self.out_var = tk.StringVar(value=default_out)
        ttk.Entry(of, textvariable=self.out_var).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(of, text="参照…", command=self._choose_out).pack(side="left")

        f4 = ttk.Frame(self)
        f4.pack(fill="x", **pad)
        self.btn_start = ttk.Button(f4, text="▶ エクスポート開始", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(f4, text="■ 中止（ここまで保存）", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        self.pb = ttk.Progressbar(f4, mode="determinate")
        self.pb.pack(side="left", fill="x", expand=True, padx=6)

        f5 = ttk.LabelFrame(self, text="ログ")
        f5.pack(fill="both", expand=True, **pad)
        self.log_text = tk.Text(f5, height=10, state="disabled", wrap="word")
        lsb = ttk.Scrollbar(f5, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=lsb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")

    # ---------------- ツリー操作 ----------------
    def _refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        kw = self.filter_var.get().strip().lower()
        for r in self.rooms:
            if kw and kw not in r["name"].lower():
                continue
            rid = str(r["room_id"])
            mark = "☑" if rid in self.checked else "☐"
            self.tree.insert("", "end", iid=rid, values=(mark, r["name"], r.get("type", ""), rid))
        self.count_label.config(text=f"{len(self.checked)} / {len(self.rooms)} 件選択")

    def _toggle(self, iid):
        if iid in self.checked:
            self.checked.discard(iid)
        else:
            self.checked.add(iid)
        self.tree.set(iid, "chk", "☑" if iid in self.checked else "☐")
        self.count_label.config(text=f"{len(self.checked)} / {len(self.rooms)} 件選択")

    def _on_click(self, event):
        if self.tree.identify_region(event.x, event.y) == "cell":
            iid = self.tree.identify_row(event.y)
            if iid:
                self._toggle(iid)

    def _on_space(self, event):
        for iid in self.tree.selection():
            self._toggle(iid)

    def _check_all(self, on):
        visible = set(self.tree.get_children())
        if on:
            self.checked |= visible
        else:
            self.checked -= visible
        self._refresh_tree()

    def _add_room(self):
        import re
        m = re.search(r"(\d{3,})", self.add_var.get())
        if not m:
            messagebox.showwarning(APP_NAME, "ルームID（URL の rid の後ろの数字）を入力してください。")
            return
        rid = m.group(1)
        if all(str(r["room_id"]) != rid for r in self.rooms):
            self.rooms.append({"room_id": rid, "name": f"ルーム{rid}", "type": "手動追加"})
        self.checked.add(rid)
        self.add_var.set("")
        self._refresh_tree()

    def _choose_out(self):
        p = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel ファイル", "*.xlsx")],
                                         initialfile=os.path.basename(self.out_var.get()))
        if p:
            self.out_var.set(p)

    # ---------------- 処理 ----------------
    def log(self, msg):
        self.q.put(("log", msg))

    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", f"{datetime.now():%H:%M:%S}  {val}\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                elif kind == "rooms":
                    manual = [r for r in self.rooms if r.get("type") == "手動追加"
                              and all(str(r["room_id"]) != str(v["room_id"]) for v in val)]
                    self.rooms = val + manual
                    self.checked = {str(r["room_id"]) for r in self.rooms}
                    self._refresh_tree()
                elif kind == "progress":
                    i, total = val
                    self.pb.configure(maximum=total, value=i)
                elif kind == "done":
                    self._set_busy(False)
                    if val:
                        if messagebox.askyesno(APP_NAME, "完了しました。Excel ファイルを開きますか？"):
                            try:
                                os.startfile(val)
                            except Exception:
                                pass
                elif kind == "error":
                    self._set_busy(False)
                    messagebox.showerror(APP_NAME, val)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _set_busy(self, busy):
        self.btn_start.configure(state="disabled" if busy else "normal")
        self.btn_rooms.configure(state="disabled" if busy else "normal")
        self.btn_stop.configure(state="normal" if busy else "disabled")

    # Playwright は起動したスレッドからしか操作できないため、ブラウザ専用スレッドに仕事を渡す
    def _ensure_worker(self):
        if self.worker is None or not self.worker.is_alive():
            self.jobs = queue.Queue()
            self.worker = threading.Thread(target=self._browser_loop, daemon=True)
            self.worker.start()

    def _browser_loop(self):
        collector = None
        while True:
            job = self.jobs.get()
            if job is None:
                break
            job, channel = job
            try:
                if collector is not None and (not collector.is_alive() or collector.channel != channel):
                    collector.close()
                    collector = None
                if collector is None:
                    collector = cw_core.BrowserCollector(log=self.log, stop_event=self.stop_event, channel=channel)
                    self.log(f"{cw_core.BROWSERS[channel]} を起動しています…")
                    collector.start()
                if not getattr(collector, "logged_in", False):
                    collector.wait_login()
                    collector.logged_in = True
                job(collector)
            except cw_core.StopRequested:
                self.log("中止しました。")
                self.q.put(("done", None))
            except PermissionError:
                self.q.put(("error", "保存できませんでした。同名の Excel ファイルを開いていたら閉じてください。"))
            except Exception as e:
                self.log(f"エラー: {e}")
                self.q.put(("error", str(e)))
        if collector is not None:
            collector.close()

    def load_rooms(self):
        self.stop_event.clear()
        self._set_busy(True)
        self._ensure_worker()

        def job(collector):
            rooms = collector.list_rooms()
            self.q.put(("rooms", rooms))
            self.q.put(("done", None))
            if not rooms:
                self.q.put(("error", "チャット一覧が見つかりませんでした。\n"
                                     "チャットの URL（…#!rid数字）の数字を「ルームID/URLで追加」に入れれば個別に取得できます。"))

        self.jobs.put((job, self.browser_var.get()))

    def start(self):
        targets = [{"room_id": str(r["room_id"]), "name": r["name"]}
                   for r in self.rooms if str(r["room_id"]) in self.checked]
        if not targets:
            messagebox.showwarning(APP_NAME, "出力するチャットを選択してください。\n（先に ① でチャット一覧を取得してください）")
            return
        out = self.out_var.get().strip()
        if not out:
            messagebox.showwarning(APP_NAME, "保存先を指定してください。")
            return
        if not messagebox.askokcancel(APP_NAME,
                f"{len(targets)} 件のチャットを取得します。\n\n"
                "取得中はブラウザを操作したり閉じたりしないでください。"):
            return
        self.stop_event.clear()
        self._set_busy(True)
        self.pb.configure(maximum=len(targets), value=0)
        self._ensure_worker()
        clean = self.clean_var.get()
        attach = self.attach_var.get()

        def job(collector):
            res = cw_core.export(collector, targets, out, clean=clean, log=self.log, attachments=attach,
                                 stop_event=self.stop_event,
                                 progress=lambda i, t: self.q.put(("progress", (i, t))))
            self.q.put(("done", out if res else None))

        self.jobs.put((job, self.browser_var.get()))

    def stop(self):
        self.stop_event.set()
        self.log("中止を受け付けました…")

    def on_close(self):
        self.stop_event.set()
        if self.worker is not None and self.worker.is_alive():
            self.jobs.put(None)
            self.worker.join(timeout=5)
        self.destroy()


def selftest(out_dir):
    """配布用 exe の動作確認（Chrome / Edge 起動・Excel 出力）。結果を selftest.txt に書く。"""
    import traceback
    from playwright.sync_api import sync_playwright
    report = os.path.join(out_dir, "selftest.txt")
    try:
        with sync_playwright() as pw:
            for ch in cw_core.BROWSERS:
                prof = os.path.join(out_dir, f"selftest-{ch}")
                ctx = pw.chromium.launch_persistent_context(prof, channel=ch, headless=True)
                page = ctx.new_page()
                page.set_content("<p id=x>ok</p>")
                assert page.inner_text("#x") == "ok", ch
                ctx.close()
        cw_core.write_excel(os.path.join(out_dir, "selftest.xlsx"),
                            [{"room_id": "1", "name": "テスト", "messages": [
                                {"id": "1", "time": 1764660000, "aid": "1", "name": "太郎", "body": "こんにちは"}]}],
                            log=lambda m: None)
        with open(report, "w", encoding="utf-8") as f:
            f.write("OK")
        return 0
    except Exception:
        with open(report, "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        return 1


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(sys.argv[2]))
    App().mainloop()
