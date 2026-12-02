"""請求書申請アプリ (GUI)

起動: start.bat をダブルクリック (または python app.py)
ブラウザで http://127.0.0.1:8765 が開きます。このPCからのみアクセスできます。
"""
import datetime as dt
import os
import threading
import traceback
import webbrowser
from pathlib import Path

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, url_for

import store
from azure_invoice import fetch as azure_fetch
from azure_invoice import previous_month

HOST, PORT = "127.0.0.1", 8765
DOWNLOAD_DIR = store.BASE_DIR / "downloads"

app = Flask(__name__)
app.secret_key = os.urandom(16)


# ---------------- 実行ジョブ (同時に1つだけ) ----------------
class Job:
    def __init__(self, month, service_ids):
        self.month = month
        self.running = True
        self.started_at = dt.datetime.now().strftime("%H:%M:%S")
        self.finished_at = None
        self.logs: list[str] = []
        names = {s["id"]: s["name"] for s in store.SERVICES}
        self.steps = [{"key": f"fetch:{sid}", "label": f"請求書取得：{names[sid]}",
                       "status": "待機", "detail": ""} for sid in service_ids]
        self.steps.append({"key": "btob", "label": "BtoBプラットフォーム申請",
                           "status": "待機", "detail": ""})

    def log(self, msg):
        self.logs.append(f"{dt.datetime.now():%H:%M:%S}  {msg}")

    def step(self, key, status, detail=""):
        for s in self.steps:
            if s["key"] == key:
                s["status"], s["detail"] = status, detail

    def to_dict(self):
        return {"month": self.month, "running": self.running, "started_at": self.started_at,
                "finished_at": self.finished_at, "steps": self.steps, "logs": self.logs[-300:]}


current_job: Job | None = None
job_lock = threading.Lock()


def run_job(job: Job, service_ids: list[str]):
    settings = store.load_settings()
    services = {s["id"]: s for s in store.SERVICES}
    try:
        for sid in service_ids:
            key = f"fetch:{sid}"
            conf = settings["services"][sid]
            if not services[sid]["supported"]:
                job.step(key, "スキップ", "このサービスの自動取得は未対応です")
                job.log(f"{services[sid]['name']}: 未対応のためスキップ")
                continue
            job.step(key, "実行中")
            job.log(f"{services[sid]['name']}: 取得開始")
            try:
                results = azure_fetch(job.month, conf.get("tenant") or None,
                                      out_dir=DOWNLOAD_DIR / sid, log=job.log)
            except Exception as e:  # noqa: BLE001
                job.log(traceback.format_exc(limit=1))
                store.add_history(job.month, sid, "失敗", message=str(e)[:500])
                job.step(key, "失敗", str(e)[:200])
                continue
            if not results:
                store.add_history(job.month, sid, "請求書なし")
                job.step(key, "請求書なし")
                continue
            ok = 0
            for r in results:
                status = "取得済み" if r["file"] else "失敗"
                ok += bool(r["file"])
                store.add_history(job.month, sid, status, r["invoice_id"], r["amount"],
                                  r["currency"], r["file"], r["error"])
            job.step(key, "完了" if ok == len(results) else "失敗",
                     f"{ok}/{len(results)} 件取得")

        job.step("btob", "スキップ", "自動申請は次のステップで実装予定です")
        job.log("BtoBプラットフォーム申請: 未実装のためスキップ")
    finally:
        job.running = False
        job.finished_at = dt.datetime.now().strftime("%H:%M:%S")
        job.log("処理が終了しました")


# ---------------- 画面 ----------------
def apply_title(settings, sid, month):
    y, m = month.split("-")
    return settings["btob"]["title_format"].format(
        name=settings["services"][sid]["title"], year=y, month=int(m))


@app.context_processor
def inject_common():
    return {"service_names": {s["id"]: s["name"] for s in store.SERVICES}}


@app.route("/")
def index():
    settings = store.load_settings()
    return render_template("index.html", services=store.SERVICES, settings=settings,
                           default_month=previous_month())


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    settings = store.load_settings()
    if request.method == "POST":
        f = request.form
        try:
            for s in store.SERVICES:
                sid = s["id"]
                conf = settings["services"][sid]
                conf["enabled"] = f.get(f"{sid}_enabled") == "on"
                conf["url"] = f.get(f"{sid}_url", "").strip()
                conf["login_id"] = f.get(f"{sid}_login_id", "").strip()
                conf["title"] = f.get(f"{sid}_title", "").strip()
                conf["tenant"] = f.get(f"{sid}_tenant", "").strip()
                if f.get(f"{sid}_password"):
                    store.set_password(sid, f[f"{sid}_password"])
                if f.get(f"{sid}_clear_password"):
                    store.delete_password(sid)
            b = settings["btob"]
            b["url"] = f.get("btob_url", "").strip()
            b["login_id"] = f.get("btob_login_id", "").strip()
            b["title_format"] = f.get("btob_title_format", "").strip() or b["title_format"]
            if f.get("btob_password"):
                store.set_password("btob", f["btob_password"])
            if f.get("btob_clear_password"):
                store.delete_password("btob")
            store.save_settings(settings)
            flash("設定を保存しました", "ok")
        except Exception as e:  # noqa: BLE001
            flash(f"保存に失敗しました: {e}", "error")
        return redirect(url_for("settings_page"))
    has_pw = {k: bool(store.get_password(k)) for k in store.SERVICE_IDS + ["btob"]}
    sample = apply_title(settings, "azure", previous_month())
    return render_template("settings.html", services=store.SERVICES, settings=settings,
                           has_pw=has_pw, sample=sample)


@app.route("/history")
def history_page():
    month = request.args.get("month") or None
    settings = store.load_settings()
    rows = store.list_history(month)
    for r in rows:
        r["title"] = apply_title(settings, r["service"], r["month"]) \
            if r["service"] in settings["services"] else ""
        r["has_file"] = bool(r["file"] and Path(r["file"]).exists())
    return render_template("history.html", rows=rows, month=month or "")


# ---------------- API ----------------
@app.post("/api/run")
def api_run():
    global current_job
    data = request.get_json(force=True)
    month = data.get("month") or previous_month()
    service_ids = [s for s in data.get("services", []) if s in store.SERVICE_IDS]
    if not service_ids:
        return jsonify(error="サービスを1つ以上選択してください"), 400
    with job_lock:
        if current_job and current_job.running:
            return jsonify(error="実行中の処理があります"), 409
        current_job = Job(month, service_ids)
        threading.Thread(target=run_job, args=(current_job, service_ids), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/job")
def api_job():
    return jsonify(current_job.to_dict() if current_job else None)


@app.post("/api/history/<int:row_id>/btob")
def api_btob_status(row_id):
    status = request.get_json(force=True).get("status")
    if status not in ("未申請", "申請済み", "差戻し", "承認済み"):
        abort(400)
    store.update_history(row_id, btob_status=status)
    return jsonify(ok=True)


@app.post("/api/history/<int:row_id>/delete")
def api_delete(row_id):
    store.delete_history(row_id)
    return jsonify(ok=True)


@app.get("/file/<int:row_id>")
def open_file(row_id):
    row = store.get_history(row_id)
    if not row or not row["file"]:
        abort(404)
    path = Path(row["file"]).resolve()
    if DOWNLOAD_DIR.resolve() not in path.parents or not path.exists():
        abort(404)
    return send_file(path)


@app.post("/api/open-folder")
def api_open_folder():
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(DOWNLOAD_DIR)  # Windows のエクスプローラーで開く
    return jsonify(ok=True)


if __name__ == "__main__":
    threading.Timer(1.0, lambda: webbrowser.open(f"http://{HOST}:{PORT}/")).start()
    print(f"請求書申請アプリを起動しました: http://{HOST}:{PORT}/")
    print("終了するときはこのウィンドウを閉じてください。")
    app.run(host=HOST, port=PORT, debug=False)
