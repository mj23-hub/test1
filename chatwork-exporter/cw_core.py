# -*- coding: utf-8 -*-
"""Chatwork エクスポートのコア処理（GUI 非依存）"""
import json
import os
import re
import time
import urllib.parse
from datetime import datetime

class StopRequested(Exception):
    pass


# ----------------------------------------------------------------------------
# ブラウザ（Google Chrome / Microsoft Edge を Playwright で操作）
# API トークンは使わず、ログイン済みの画面が行う通信内容を読み取る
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

# 左側のチャット一覧から、ルームIDと名前を拾う（スクロールしながら）
ROOMLIST_JS = r"""
(step) => {
  const found = {};
  const add = (rid, name) => {
    if (!rid || !/^\d+$/.test(rid)) return;
    name = ((name || '').split('\n').map(x => x.trim()).filter(Boolean)[0] || '').replace(/\s+/g, ' ');
    if (!(rid in found) || (name && name.length < 200 && name.length > found[rid].length)) found[rid] = name;
  };
  // aria-label/title が無ければ、要素内の文字のうち数字だけ（未読数など）を除いた一番長いもの
  const nameOf = (el) => {
    const a = el.getAttribute('aria-label') || el.getAttribute('title');
    if (a) return a;
    let best = '';
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) {
      const t = w.currentNode.nodeValue.trim();
      if (t && !/^[\d+,.]+$/.test(t) && t.length > best.length) best = t;
    }
    return best;
  };
  document.querySelectorAll('[data-rid]').forEach(el => add(el.getAttribute('data-rid'), nameOf(el)));
  document.querySelectorAll('a[href*="#!rid"]').forEach(el => {
    const m = el.getAttribute('href').match(/#!rid(\d+)/); if (m) add(m[1], nameOf(el));
  });
  // 一覧の入れ物を探してスクロール（表示中のものしか描画されない場合に備える）
  let box = null, best = 0;
  for (const el of document.querySelectorAll('div,ul,section')) {
    const s = getComputedStyle(el);
    if (!/(auto|scroll)/.test(s.overflowY) || el.scrollHeight <= el.clientHeight + 10) continue;
    const n = el.querySelectorAll('[data-rid],a[href*="#!rid"]').length;
    if (n > best) { best = n; box = el; }
  }
  let more = false;
  if (box) {
    if (step === 0) box.scrollTop = 0;
    else { const before = box.scrollTop; box.scrollTop += box.clientHeight * 0.8; more = box.scrollTop > before; }
  }
  return {found, more};
}
"""


BROWSERS = {"chrome": "Google Chrome", "msedge": "Microsoft Edge"}


def default_profile_dir(channel="chrome"):
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    name = "edge-profile" if channel == "msedge" else "chrome-profile"
    return os.path.join(base, "ChatworkExporter", name)


def launch_browser(pw, profile_dir, channel="chrome", headless=False, log=None):
    """PC に入っている Chrome / Edge を起動する。指定のものが無ければもう一方を試す。"""
    errors = []
    order = [channel] + [c for c in BROWSERS if c != channel]
    for ch in order:
        try:
            ctx = pw.chromium.launch_persistent_context(
                profile_dir if ch == channel else default_profile_dir(ch),
                channel=ch, headless=headless, no_viewport=True)
            if ch != channel and log:
                log(f"{BROWSERS[channel]} を起動できなかったため、{BROWSERS[ch]} を使います。")
            return ctx
        except Exception as e:
            errors.append(f"{BROWSERS[ch]}: {str(e).splitlines()[0]}")
    raise RuntimeError(f"{BROWSERS[channel]} を起動できませんでした。\n"
                       "このツールが前に開いたブラウザ画面が残っている場合は閉じてから再実行してください。\n\n"
                       + "\n".join(errors))


def _first(d, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, ""):
            return v
    return None


class BrowserCollector:
    """Chrome / Edge でチャットワークを開き、通信内容からチャット一覧・メンバー名・過去ログを集める。"""

    def __init__(self, log=print, stop_event=None, profile_dir=None, base_url="https://www.chatwork.com/",
                 channel="chrome"):
        self.log = log
        self.stop_event = stop_event
        self.channel = channel
        self.profile_dir = profile_dir or default_profile_dir(channel)
        self.base_url = base_url
        self._pending = []
        self.contacts = {}   # aid -> 名前
        self.room_dat = {}   # rid -> 通信で得たルーム情報
        self.myid = None
        self.access_token = None
        self.current_room = None
        self.buffers = {}    # rid -> {chat_id: item}
        self.pw = self.ctx = self.page = None

    def _check_stop(self):
        if self.stop_event is not None and self.stop_event.is_set():
            raise StopRequested()

    # ---------- 起動・終了 ----------
    def start(self):
        from playwright.sync_api import sync_playwright
        os.makedirs(self.profile_dir, exist_ok=True)
        self.pw = sync_playwright().start()
        self.ctx = launch_browser(self.pw, self.profile_dir, self.channel, log=self.log)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.on("response", self._on_response)
        self.page.goto(self.base_url)

    def is_alive(self):
        try:
            return self.page is not None and not self.page.is_closed()
        except Exception:
            return False

    def close(self):
        for fn in (lambda: self.ctx.close(), lambda: self.pw.stop()):
            try:
                fn()
            except Exception:
                pass
        self.pw = self.ctx = self.page = None

    def wait_login(self, timeout=900):
        self.log("ブラウザでチャットワークにログインしてください（ログイン済みなら自動で進みます）")
        end = time.time() + timeout
        while time.time() < end:
            self._check_stop()
            if not self.is_alive():
                raise RuntimeError("ブラウザが閉じられました。")
            try:
                url = self.page.url
                if url.startswith(self.base_url) and "#!rid" in url:
                    self.page.wait_for_timeout(4000)
                    self._process_pending()
                    self.log("ログインを確認しました。")
                    return
            except StopRequested:
                raise
            except Exception:
                pass
            self.page.wait_for_timeout(1000)
        raise RuntimeError("ログインが確認できませんでした（タイムアウト）。")

    # ---------- 通信内容の収集 ----------
    def _on_response(self, response):
        # ハンドラ内では重い処理をせず、後でまとめて処理する
        try:
            url = response.url
            if url.startswith(self.base_url) and "gateway" in url:
                self._pending.append(response)
        except Exception:
            pass

    def _process_pending(self):
        pending, self._pending = self._pending, []
        added = 0
        for res in pending:
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(res.url).query)
                data = json.loads(res.text())
            except Exception:
                continue
            if not self.myid and qs.get("myid"):
                self.myid = qs["myid"][0]
            if qs.get("_t"):
                self.access_token = qs["_t"][0]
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
                        if isinstance(info, dict):
                            name = _first(info, "name", "nm", "n")
                            if name:
                                self.contacts[str(aid)] = str(name)
                elif k == "room_dat" and isinstance(v, dict):
                    for r, info in v.items():
                        if str(r).isdigit() and isinstance(info, dict):
                            self.room_dat.setdefault(str(r), {}).update(info)
                elif isinstance(v, (dict, list)):
                    added += self._walk(v, rid)
        elif isinstance(obj, list):
            for v in obj:
                added += self._walk(v, rid)
        return added

    # ---------- チャット一覧 ----------
    def list_rooms(self):
        self._process_pending()
        rooms = {}
        for rid, info in self.room_dat.items():
            name = _first(info, "n", "name", "room_name")
            members = info.get("m") if isinstance(info.get("m"), dict) else {}
            others = [a for a in members if str(a) != str(self.myid)]
            if name:
                kind = "グループ"
            elif members and not others:
                name, kind = "マイチャット", "マイチャット"
            elif len(others) == 1:
                name, kind = self.contacts.get(str(others[0]), f"ID:{others[0]}"), "個人"
            else:
                kind = ""
            rooms[rid] = {"room_id": rid, "name": str(name or ""), "type": kind}

        # 画面の一覧からも拾う（通信内容から取れなかった分の補完）
        dom = {}
        try:
            for step in range(300):
                self._check_stop()
                res = self.page.evaluate(ROOMLIST_JS, step)
                for rid, name in (res.get("found") or {}).items():
                    if name or rid not in dom:
                        dom[rid] = name
                if step > 0 and not res.get("more"):
                    break
                self.page.wait_for_timeout(250)
            self.page.evaluate(ROOMLIST_JS, 0)
        except StopRequested:
            raise
        except Exception as e:
            self.log(f"  （画面の一覧の読み取りに失敗: {e}）")
        for rid, name in dom.items():
            name = (name or "").split("\n")[0].strip()
            if rid not in rooms:
                rooms[rid] = {"room_id": rid, "name": name, "type": ""}
            elif not rooms[rid]["name"]:
                rooms[rid]["name"] = name
        for r in rooms.values():
            if not r["name"]:
                r["name"] = f"ルーム{r['room_id']}"
        self.log(f"チャット {len(rooms)} 件を見つけました"
                 f"（通信から {len(self.room_dat)} 件 / 画面から {len(dom)} 件）。")
        return sorted(rooms.values(), key=lambda r: (r["type"] != "マイチャット", r["name"]))

    # ---------- 添付ファイル ----------
    def download_file(self, file_id):
        """ログイン中のブラウザの Cookie を使って添付ファイルを取得する。(bytes, ファイル名) を返す"""
        urls = [f"{self.base_url}gateway/download_file.php?bin=1&file_id={file_id}"]
        if self.access_token:
            urls.append(urls[0] + "&" + urllib.parse.urlencode(
                {"myid": self.myid or "", "_t": self.access_token}))
        last = ""
        for url in urls:
            try:
                res = self.ctx.request.get(url, timeout=300000)
            except Exception as e:
                last = str(e).splitlines()[0]
                continue
            ctype = (res.headers.get("content-type") or "").lower()
            if not res.ok:
                last = f"HTTP {res.status}"
                continue
            if "text/html" in ctype or "application/json" in ctype:
                last = "ファイルではない応答（削除済み・権限なし・ログイン切れの可能性）"
                continue
            fname = None
            cd = res.headers.get("content-disposition") or ""
            m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.I)
            if m:
                fname = urllib.parse.unquote(m.group(1).strip('"'))
            else:
                m = re.search(r'filename="?([^";]+)"?', cd, re.I)
                if m:
                    fname = m.group(1)
            return res.body(), fname
        raise RuntimeError(last or "ダウンロードできませんでした")

    # ---------- 過去ログ ----------
    def collect_room(self, room_id, idle_rounds=5, max_rounds=5000, on_progress=None):
        rid = str(room_id)
        self.current_room = rid
        self.buffers.setdefault(rid, {})
        self.page.goto(f"{self.base_url}#!rid{rid}")
        self.page.wait_for_timeout(2500)
        self._process_pending()
        idle = 0
        last_height = None
        for i in range(max_rounds):
            self._check_stop()
            if not self.is_alive():
                raise RuntimeError("ブラウザが閉じられました。")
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
                "time": int(_first(c, "tm", "send_time") or 0),
                "aid": str(_first(c, "aid", "account_id") or ""),
                "name": "",
                "body": str(_first(c, "msg", "body") or ""),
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
        ws.append(["日時", "送信者", "本文", "メッセージID", "添付ファイル"])
        for c in ws[1]:
            c.font = bold
            c.fill = head_fill
        msgs = sorted(room["messages"], key=lambda m: (m["time"], int(m["id"]) if m["id"].isdigit() else 0))
        for m in msgs:
            dt = datetime.fromtimestamp(m["time"]) if m["time"] else None
            files = m.get("files") or []
            ftext = "\n".join(n + ("" if p else "（取得失敗）") for n, p in files)
            ws.append([dt, sanitize(m["name"]), sanitize(m["body"]), sanitize(m["id"]), sanitize(ftext) or None])
            link = next((p for n, p in files if p), None)
            if link:
                c = ws.cell(row=ws.max_row, column=5)
                c.hyperlink = link
                c.font = Font(color="0563C1", underline="single")
        ws.column_dimensions["A"].width = 18
        ws.column_dimensions["B"].width = 18
        ws.column_dimensions["C"].width = 90
        ws.column_dimensions["D"].width = 14
        ws.column_dimensions["E"].width = 30
        wrap = Alignment(wrap_text=True, vertical="top")
        top = Alignment(vertical="top")
        for row in ws.iter_rows(min_row=2):
            row[0].number_format = "yyyy/mm/dd hh:mm"
            row[0].alignment = top
            row[1].alignment = top
            row[2].alignment = wrap
            row[3].alignment = top
            row[4].alignment = wrap
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:E{max(1, ws.max_row)}"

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
# 添付ファイルの保存
# ----------------------------------------------------------------------------
FILE_TAG = re.compile(r"\[download:(\d+)\](.*?)\[/download\]", re.S)
SIZE_SUFFIX = re.compile(r"\s*\(\s*[\d.,]+\s*[KMGT]?i?B\s*\)\s*$", re.I)
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def safe_filename(name, maxlen=80):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip()).rstrip(". ") or "無題"
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = "_" + name
    if len(name) > maxlen:
        root, ext = os.path.splitext(name)
        ext = ext[:15]
        name = root[:maxlen - len(ext)] + ext
    return name


def save_attachments(collector, room, messages, base_dir, used_dirs, log, stop_event=None):
    """メッセージ内の [download:ID] を取得し、base_dir/チャット名/ に保存する。
    各メッセージに "files": [(表示名, 相対パス or None)] を付ける。"""
    ordered = sorted(messages, key=lambda m: (m["time"], int(m["id"]) if m["id"].isdigit() else 0))
    refs = [(m, fid, SIZE_SUFFIX.sub("", fname).strip())
            for m in ordered for fid, fname in FILE_TAG.findall(m["body"])]
    if not refs:
        return 0, 0
    dname = safe_filename(room["name"], 50)
    cand, n = dname, 2
    while cand.lower() in used_dirs:
        cand = f"{dname}({n})"
        n += 1
    used_dirs.add(cand.lower())
    room_dir = os.path.join(base_dir, cand)
    os.makedirs(room_dir, exist_ok=True)

    # 再実行時に取得済みのファイルを飛ばすための記録
    manifest_path = os.path.join(room_dir, ".downloaded.json")
    try:
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception:
        manifest = {}
    taken = {v.lower() for v in manifest.values()}

    ok = ng = 0
    log(f"    添付ファイル {len(refs)} 件をダウンロードします")
    for k, (m, fid, fname) in enumerate(refs, 1):
        if stop_event is not None and stop_event.is_set():
            raise StopRequested()
        rel_dir = os.path.basename(base_dir) + "/" + cand
        saved = manifest.get(fid)
        if saved and os.path.exists(os.path.join(room_dir, saved)):
            m.setdefault("files", []).append((fname, f"{rel_dir}/{saved}"))
            ok += 1
            continue
        try:
            data, server_name = collector.download_file(fid)
            prefix = datetime.fromtimestamp(m["time"]).strftime("%Y%m%d_") if m["time"] else ""
            base = safe_filename(prefix + (fname or server_name or f"file_{fid}"))
            root, ext = os.path.splitext(base)
            final, n = base, 2
            while final.lower() in taken or os.path.exists(os.path.join(room_dir, final)):
                final = f"{root} ({n}){ext}"
                n += 1
            with open(os.path.join(room_dir, final), "wb") as f:
                f.write(data)
            taken.add(final.lower())
            manifest[fid] = final
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False)
            m.setdefault("files", []).append((fname, f"{rel_dir}/{final}"))
            ok += 1
        except StopRequested:
            raise
        except Exception as e:
            m.setdefault("files", []).append((fname, None))
            log(f"    ⚠ {fname}: {e}")
            ng += 1
        if k % 10 == 0:
            log(f"    …添付ファイル {k}/{len(refs)}")
    log(f"    添付ファイル: 保存 {ok} 件" + (f" / 失敗 {ng} 件" if ng else ""))
    return ok, ng


# ----------------------------------------------------------------------------
# 全体の流れ（ログイン済みの BrowserCollector を使う）
# ----------------------------------------------------------------------------
def attachments_dir_for(out_path):
    return os.path.splitext(out_path)[0] + "_添付ファイル"


def export(collector, rooms, out_path, clean=True, log=print, progress=None, stop_event=None,
           attachments=False):
    """rooms: [{"room_id", "name"}]"""
    results = []
    base_dir = attachments_dir_for(out_path)
    used_dirs = set()
    try:
        total = len(rooms)
        for i, room in enumerate(rooms, 1):
            if stop_event is not None and stop_event.is_set():
                raise StopRequested()
            rid = str(room["room_id"])
            log(f"[{i}/{total}] {room['name']}")
            got = collector.collect_room(rid, on_progress=lambda n: log(f"    …{n} 件読み込み中"))
            names = collector.contacts
            note = "" if got else "取得できませんでした（0件）"
            log(f"    → {len(got)} 件" + ("" if got else "  ⚠ 取得できませんでした"))
            if attachments and got:
                try:
                    ok, ng = save_attachments(collector, room, got, base_dir, used_dirs, log, stop_event)
                    if ng:
                        note = (note + " " if note else "") + f"添付ファイル {ng} 件取得失敗"
                except StopRequested:
                    raise
                except Exception as e:
                    log(f"    ⚠ 添付ファイルの保存に失敗: {e}")
                    note = (note + " " if note else "") + "添付ファイル保存エラー"
            out = []
            for m in got:
                name = names.get(m["aid"], "") or (f"ID:{m['aid']}" if m["aid"] else "")
                body = clean_body(m["body"], names) if clean else m["body"]
                out.append({**m, "name": name, "body": body})
            results.append({"room_id": rid, "name": room["name"], "messages": out, "note": note})
            if progress:
                progress(i, total)
    except StopRequested:
        log("中止しました。ここまでの分を保存します。")
    except Exception as e:
        if not results:
            raise
        log(f"エラーのため中断しました（{e}）。ここまでの分を保存します。")
    if results:
        write_excel(out_path, results, log=log)
    return results
