# -*- coding: utf-8 -*-
"""Chatwork エクスポートのコア処理（GUI 非依存）"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

API_BASE = "https://api.chatwork.com/v2"


class StopRequested(Exception):
    pass


# ----------------------------------------------------------------------------
# Chatwork API
# ----------------------------------------------------------------------------
class ChatworkAPI:
    def __init__(self, token, log=print, stop_event=None):
        self.token = token.strip()
        self.log = log
        self.stop_event = stop_event

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested()

    def get(self, path, params=None):
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(6):
            self._check_stop()
            req = urllib.request.Request(url, headers={"X-ChatWorkToken": self.token})
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    if res.status == 204:
                        return []
                    data = res.read().decode("utf-8")
                    return json.loads(data) if data.strip() else []
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    reset = e.headers.get("x-ratelimit-reset")
                    wait = 60
                    if reset and reset.isdigit():
                        wait = max(5, int(reset) - int(time.time()) + 2)
                    self.log(f"  API の回数制限に達しました。{wait} 秒待機します…")
                    self._sleep(wait)
                    continue
                if e.code == 401:
                    raise RuntimeError("API トークンが無効です（401）。トークンを確認してください。")
                if e.code in (403, 404):
                    return None
                if attempt < 5 and e.code >= 500:
                    self._sleep(3 * (attempt + 1))
                    continue
                raise RuntimeError(f"API エラー {e.code}: {path}")
            except urllib.error.URLError as e:
                if attempt < 5:
                    self._sleep(3 * (attempt + 1))
                    continue
                raise RuntimeError(f"通信エラー: {e.reason}")
        raise RuntimeError(f"API 呼び出しに失敗しました: {path}")

    def _sleep(self, sec):
        end = time.time() + sec
        while time.time() < end:
            self._check_stop()
            time.sleep(0.5)

    def me(self):
        return self.get("/me")

    def rooms(self):
        return self.get("/rooms") or []

    def members(self, room_id):
        res = self.get(f"/rooms/{room_id}/members") or []
        return {str(m["account_id"]): m.get("name", "") for m in res}

    def messages(self, room_id):
        """API で取得できるメッセージ（仕様上、最新 100 件まで）"""
        res = self.get(f"/rooms/{room_id}/messages", {"force": 1}) or []
        out = []
        for m in res:
            acc = m.get("account") or {}
            out.append({
                "id": str(m.get("message_id")),
                "time": int(m.get("send_time") or 0),
                "aid": str(acc.get("account_id", "")),
                "name": acc.get("name", ""),
                "body": m.get("body", ""),
            })
        return out


# ----------------------------------------------------------------------------
# ブラウザ経由での全履歴取得（Microsoft Edge を Playwright で操作）
# ----------------------------------------------------------------------------
SCROLL_JS = r"""
() => {
  let best = document.getElementById('_timeLine');
  if (!best || best.scrollHeight <= best.clientHeight + 10) {
    best = null; let bestScore = 0;
    for (const el of document.querySelectorAll('div,section,ul')) {
      const s = getComputedStyle(el);
      if (!/(auto|scroll)/.test(s.overflowY)) continue;
      if (el.scrollHeight <= el.clientHeight + 10) continue;
      const r = el.getBoundingClientRect();
      if (r.width < 300 || r.height < 200) continue;
      const score = r.width * r.height;
      if (score > bestScore) { best = el; bestScore = score; }
    }
  }
  if (!best) return -1;
  best.scrollTop = 0;
  best.dispatchEvent(new Event('scroll'));
  return best.scrollHeight;
}
"""


def default_profile_dir():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ChatworkExporter", "edge-profile")


class BrowserCollector:
    """Edge でチャットワークを開き、過去ログを遡りながら通信内容を収集する。"""

    def __init__(self, log=print, stop_event=None, profile_dir=None):
        self.log = log
        self.stop_event = stop_event
        self.profile_dir = profile_dir or default_profile_dir()
        self.headless = False  # テスト用
        self._pending = []
        self.contacts = {}  # aid -> name（通信内容から拾えた場合）
        self.current_room = None
        self.buffers = {}  # room_id -> {chat_id: item}

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested()

    def start(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise RuntimeError("playwright がインストールされていません。setup.bat を実行してください。")
        os.makedirs(self.profile_dir, exist_ok=True)
        self.pw = sync_playwright().start()
        try:
            self.ctx = self.pw.chromium.launch_persistent_context(
                self.profile_dir, channel="msedge", headless=False, no_viewport=True)
        except Exception:
            try:
                self.ctx = self.pw.chromium.launch_persistent_context(
                    self.profile_dir, channel="chrome", headless=False, no_viewport=True)
            except Exception:
                self.ctx = self.pw.chromium.launch_persistent_context(
                    self.profile_dir, headless=self.headless, no_viewport=True)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.on("response", self._on_response)
        self.page.goto("https://www.chatwork.com/")

    def close(self):
        try:
            self.ctx.close()
        except Exception:
            pass
        try:
            self.pw.stop()
        except Exception:
            pass

    def _on_response(self, response):
        # ハンドラ内では重い処理をせず、後でまとめて処理する
        try:
            url = response.url
            if "chatwork.com" in url and "gateway" in url:
                self._pending.append(response)
        except Exception:
            pass

    def wait_login(self, timeout=600):
        self.log("ブラウザでチャットワークにログインしてください（ログイン済みなら自動で進みます）")
        end = time.time() + timeout
        while time.time() < end:
            self._check_stop()
            try:
                url = self.page.url
                if url.startswith("https://www.chatwork.com/") and "#!rid" in url:
                    self.page.wait_for_timeout(3000)
                    self._process_pending()
                    self.log("ログインを確認しました。")
                    return
            except Exception:
                pass
            self.page.wait_for_timeout(1000)
        raise RuntimeError("ログインが確認できませんでした（タイムアウト）。")

    def _process_pending(self):
        pending, self._pending = self._pending, []
        added = 0
        for res in pending:
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(res.url).query)
                text = res.text()
                data = json.loads(text)
            except Exception:
                continue
            rid = (qs.get("room_id") or [None])[0]
            if rid is None and self.current_room is not None:
                rid = self.current_room
            added += self._walk(data, rid)
        return added

    def _walk(self, obj, rid):
        added = 0
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "chat_list" and isinstance(v, list) and rid is not None:
                    buf = self.buffers.setdefault(str(rid), {})
                    for c in v:
                        if isinstance(c, dict) and c.get("id") is not None:
                            cid = str(c["id"])
                            if cid not in buf:
                                added += 1
                            buf[cid] = c
                elif k == "contact_dat" and isinstance(v, dict):
                    for aid, info in v.items():
                        if isinstance(info, dict) and info.get("name"):
                            self.contacts[str(aid)] = info["name"]
                elif isinstance(v, (dict, list)):
                    added += self._walk(v, rid)
        elif isinstance(obj, list):
            for v in obj:
                added += self._walk(v, rid)
        return added

    def collect_room(self, room_id, idle_rounds=5, max_rounds=5000, on_progress=None):
        rid = str(room_id)
        self.current_room = rid
        self.buffers.setdefault(rid, {})
        self.page.goto(f"https://www.chatwork.com/#!rid{rid}")
        self.page.wait_for_timeout(2500)
        self._process_pending()
        idle = 0
        last_height = None
        for i in range(max_rounds):
            self._check_stop()
            try:
                height = self.page.evaluate(SCROLL_JS)
            except Exception:
                height = -1
            self.page.wait_for_timeout(1200)
            added = self._process_pending()
            if added == 0 and height == last_height:
                idle += 1
            else:
                idle = 0
            last_height = height
            if on_progress and i % 5 == 0:
                on_progress(len(self.buffers[rid]))
            if idle >= idle_rounds:
                break
        self.current_room = None
        out = []
        for c in self.buffers[rid].values():
            out.append({
                "id": str(c.get("id")),
                "time": int(c.get("tm") or c.get("send_time") or 0),
                "aid": str(c.get("aid", "")),
                "name": "",
                "body": c.get("msg", c.get("body", "")) or "",
            })
        return out


# ----------------------------------------------------------------------------
# 本文の整形
# ----------------------------------------------------------------------------
def clean_body(text, names=None):
    if not text:
        return ""
    names = names or {}
    t = text

    def _name(m):
        return names.get(m.group(1), "")

    t = re.sub(r"\[To:(\d+)\]", "@", t)
    t = re.sub(r"\[toall\]", "@全員 ", t, flags=re.I)
    t = re.sub(r"\[rp aid=(\d+)[^\]]*\]", lambda m: "[返信 " + (names.get(m.group(1), "") or "") + "] ", t)
    t = re.sub(r"\[piconname:(\d+)\]", _name, t)
    t = re.sub(r"\[picon:\d+\]", "", t)
    t = re.sub(r"\[qtmeta[^\]]*\]", "", t)
    t = t.replace("[qt]", "\n＞＞＞ 引用 ＞＞＞\n").replace("[/qt]", "\n＜＜＜ 引用ここまで ＜＜＜\n")
    t = re.sub(r"\[info\]\s*\[title\](.*?)\[/title\]", r"【\1】\n", t, flags=re.S)
    t = re.sub(r"\[/?info\]", "", t)
    t = re.sub(r"\[/?title\]", "", t)
    t = re.sub(r"\[/?code\]", "", t)
    t = t.replace("[hr]", "\n────────\n")
    t = re.sub(r"\[download:\d+\](.*?)\[/download\]", r"[ファイル] \1", t, flags=re.S)
    t = re.sub(r"\[preview[^\]]*\]", "", t)
    t = re.sub(r"\[deleted\]", "（削除されたメッセージ）", t)
    t = re.sub(r"\[dtext:([a-z_]+)\]", r"", t)
    t = re.sub(r"\[task[^\]]*\]", "[タスク] ", t)
    t = t.replace("[/task]", "")
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ----------------------------------------------------------------------------
# Excel 出力
# ----------------------------------------------------------------------------
_INVALID_SHEET = re.compile(r"[\[\]\:\*\?\/\\]")


def safe_sheet_name(name, used):
    base = _INVALID_SHEET.sub("_", name or "無題").strip("'") or "無題"
    base = base[:31]
    cand = base
    n = 2
    while cand.lower() in used:
        suffix = f"({n})"
        cand = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(cand.lower())
    return cand


def write_excel(path, rooms_data, log=print):
    """rooms_data: [{"room_id", "name", "messages": [{time,name,body,id}], "note"}]"""
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import quote_sheetname

    def sanitize(v):
        if isinstance(v, str):
            v = ILLEGAL_CHARACTERS_RE.sub("", v)
            if len(v) > 32000:
                v = v[:32000] + "…（長すぎるため省略）"
        return v

    wb = Workbook()
    idx = wb.active
    idx.title = "目次"
    used = {"目次"}
    head_fill = PatternFill("solid", fgColor="DDEBF7")
    bold = Font(bold=True)
    idx.append(["チャット名", "ルームID", "件数", "最初の投稿", "最後の投稿", "備考"])
    for c in idx[1]:
        c.font = bold
        c.fill = head_fill

    for room in rooms_data:
        sheet_name = safe_sheet_name(room["name"], used)
        ws = wb.create_sheet(sheet_name)
        ws.append(["日時", "送信者", "本文", "メッセージID"])
        for c in ws[1]:
            c.font = bold
            c.fill = head_fill
        msgs = sorted(room["messages"], key=lambda m: (m["time"], int(m["id"]) if m["id"].isdigit() else 0))
        for m in msgs:
            dt = datetime.fromtimestamp(m["time"]) if m["time"] else None
            ws.append([dt, sanitize(m["name"]), sanitize(m["body"]), sanitize(m["id"])])
        ws.column_dimensions["A"].width = 18
        ws.column_dimensions["B"].width = 18
        ws.column_dimensions["C"].width = 90
        ws.column_dimensions["D"].width = 14
        wrap = Alignment(wrap_text=True, vertical="top")
        top = Alignment(vertical="top")
        for row in ws.iter_rows(min_row=2):
            row[0].number_format = "yyyy/mm/dd hh:mm"
            row[0].alignment = top
            row[1].alignment = top
            row[2].alignment = wrap
            row[3].alignment = top
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:D{max(1, ws.max_row)}"

        first = datetime.fromtimestamp(msgs[0]["time"]) if msgs and msgs[0]["time"] else None
        last = datetime.fromtimestamp(msgs[-1]["time"]) if msgs and msgs[-1]["time"] else None
        idx.append([sanitize(room["name"]), room["room_id"], len(msgs), first, last, sanitize(room.get("note", ""))])
        cell = idx.cell(row=idx.max_row, column=1)
        cell.hyperlink = f"#{quote_sheetname(sheet_name)}!A1"
        cell.font = Font(color="0563C1", underline="single")
        idx.cell(row=idx.max_row, column=4).number_format = "yyyy/mm/dd hh:mm"
        idx.cell(row=idx.max_row, column=5).number_format = "yyyy/mm/dd hh:mm"

    for col, w in zip("ABCDEF", (40, 14, 8, 18, 18, 40)):
        idx.column_dimensions[col].width = w
    idx.freeze_panes = "A2"
    wb.save(path)
    log(f"保存しました: {path}")


# ----------------------------------------------------------------------------
# 全体の流れ
# ----------------------------------------------------------------------------
def export(token, rooms, out_path, mode="api", clean=True, log=print, progress=None, stop_event=None):
    """rooms: [{"room_id", "name"}], mode: "api" or "browser" """
    api = ChatworkAPI(token, log=log, stop_event=stop_event)
    browser = None
    results = []
    try:
        if mode == "browser":
            browser = BrowserCollector(log=log, stop_event=stop_event)
            browser.start()
            browser.wait_login()
        total = len(rooms)
        for i, room in enumerate(rooms, 1):
            if stop_event is not None and stop_event.is_set():
                raise StopRequested()
            rid = str(room["room_id"])
            log(f"[{i}/{total}] {room['name']}")
            names = api.members(rid) or {}
            msgs = {}
            note = ""
            for m in api.messages(rid):
                msgs[m["id"]] = m
                if m["aid"] and m["name"]:
                    names.setdefault(m["aid"], m["name"])
            if browser is not None:
                got = browser.collect_room(
                    rid, on_progress=lambda n: log(f"    …{n} 件読み込み中"))
                if got:
                    for m in got:
                        if m["id"] not in msgs:
                            msgs[m["id"]] = m
                    log(f"    ブラウザから {len(got)} 件取得")
                else:
                    note = "ブラウザから取得できず、API の最新100件のみ"
                    log("    ⚠ ブラウザから取得できませんでした。API の最新100件のみ出力します。")
                names = {**browser.contacts, **names}
            elif len(msgs) >= 100:
                note = "API の仕様上、最新100件のみ"
            out = []
            for m in msgs.values():
                name = m["name"] or names.get(m["aid"], "") or (f"ID:{m['aid']}" if m["aid"] else "")
                body = clean_body(m["body"], names) if clean else m["body"]
                out.append({**m, "name": name, "body": body})
            log(f"    → {len(out)} 件")
            results.append({"room_id": rid, "name": room["name"], "messages": out, "note": note})
            if progress:
                progress(i, total)
    except StopRequested:
        log("中止しました。ここまでの分を保存します。")
    finally:
        if browser is not None:
            browser.close()
    if results:
        write_excel(out_path, results, log=log)
    return results
