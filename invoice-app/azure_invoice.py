"""
Azure 請求書ダウンロードスクリプト (Windows / ローカル実行用)

使い方:
    python azure_invoice.py --list              # 請求アカウントと請求書の一覧だけ表示(ダウンロードしない)
    python azure_invoice.py                     # 先月発行分の請求書PDFをダウンロード
    python azure_invoice.py --month 2026-10     # 指定月に発行された請求書をダウンロード

認証:
    1. Azure CLI でログイン済みなら (az login) それを使用
    2. 無ければブラウザが開くので Azure アカウントでログイン(トークンはPCにキャッシュされ次回以降は不要)
"""
import argparse
import base64
import calendar
import json
import datetime as dt
import sys
import time
from pathlib import Path

import requests
from azure.identity import (
    AzureCliCredential,
    ChainedTokenCredential,
    InteractiveBrowserCredential,
    TokenCachePersistenceOptions,
)

ARM = "https://management.azure.com"
API = "2024-04-01"
OUT_DIR = Path(__file__).parent / "downloads" / "azure"


class Arm:
    def __init__(self, tenant=None):
        kw = {"tenant_id": tenant} if tenant else {}
        cred = ChainedTokenCredential(
            AzureCliCredential(**kw),
            InteractiveBrowserCredential(
                cache_persistence_options=TokenCachePersistenceOptions(name="invoice-app"),
                **kw,
            ),
        )
        self._cred = cred
        self._token = None

    def _headers(self):
        if self._token is None or self._token.expires_on - 60 < time.time():
            self._token = self._cred.get_token(f"{ARM}/.default")
        return {"Authorization": f"Bearer {self._token.token}"}

    def get(self, path, **params):
        url = path if path.startswith("http") else ARM + path
        params.setdefault("api-version", API)
        r = requests.get(url, headers=self._headers(), params=params, timeout=60)
        r.raise_for_status()
        return r.json()

    def get_all(self, path, **params):
        data = self.get(path, **params)
        items = list(data.get("value", []))
        while data.get("nextLink"):
            data = self.get(data["nextLink"])
            items += data.get("value", [])
        return items

    def post_async(self, path):
        """POST し、202 (非同期) の場合は Location をポーリングして結果を返す"""
        r = requests.post(ARM + path, headers=self._headers(),
                          params={"api-version": API}, timeout=60)
        if r.status_code == 200:
            return r.json()
        if r.status_code != 202:
            r.raise_for_status()
        loc = r.headers.get("Location") or r.headers.get("Azure-AsyncOperation")
        for _ in range(60):
            time.sleep(int(r.headers.get("Retry-After", 3)))
            r = requests.get(loc, headers=self._headers(), timeout=60)
            if r.status_code == 200 and r.content:
                return r.json()
            if r.status_code not in (200, 202):
                r.raise_for_status()
        raise TimeoutError("ダウンロードURLの生成がタイムアウトしました")


def show_identity(arm: Arm):
    """ログイン中のユーザー・テナント・見えるサブスクリプションを表示(診断用)"""
    arm._headers()
    payload = arm._token.token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    print(f"[ログイン] ユーザー={claims.get('upn') or claims.get('unique_name') or claims.get('email')}"
          f"  テナント={claims.get('tid')}")
    tenants = arm.get_all("/tenants", **{"api-version": "2022-12-01"})
    print(f"[参加テナント] {len(tenants)}件")
    for t in tenants:
        print(f"  - {t.get('displayName')}  id={t.get('tenantId')}")
    subs = arm.get_all("/subscriptions", **{"api-version": "2022-12-01"})
    print(f"[このテナントで見えるサブスクリプション] {len(subs)}件")
    for sub in subs:
        print(f"  - {sub.get('displayName')}  id={sub['subscriptionId']}  状態={sub.get('state')}")


def month_range(ym: str | None):
    if ym:
        y, m = map(int, ym.split("-"))
    else:
        first = dt.date.today().replace(day=1)
        prev = first - dt.timedelta(days=1)
        y, m = prev.year, prev.month
    last = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{last:02d}"


def save(url: str, name: str) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / name
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    path.write_bytes(r.content)
    return path


def collect_invoices(arm: Arm, start: str, end: str):
    """(ダウンロード用パス, 請求書情報) のリストを返す"""
    found = []
    accounts = arm.get_all("/providers/Microsoft.Billing/billingAccounts")
    if not accounts:
        print("請求アカウントが見つかりません。このユーザーに課金の閲覧権限(請求閲覧者など)があるか確認してください。")
    for acc in accounts:
        p = acc.get("properties", {})
        print(f"[請求アカウント] {p.get('displayName')}  種類={p.get('agreementType')}  id={acc['name']}")
        base = f"/providers/Microsoft.Billing/billingAccounts/{acc['name']}"
        try:
            invs = arm.get_all(f"{base}/invoices", periodStartDate=start, periodEndDate=end)
            found += [(f"{base}/invoices/{i['name']}/download", i) for i in invs]
        except requests.HTTPError as e:
            print(f"  請求アカウント単位の取得に失敗: {e.response.status_code} {e.response.text[:200]}")

    # 従量課金(MOSP)向け: サブスクリプション単位でも取得
    if not found:
        subs = arm.get_all("/subscriptions", **{"api-version": "2022-12-01"})
        for s in subs:
            sid = s["subscriptionId"]
            print(f"[サブスクリプション] {s.get('displayName')}  id={sid}")
            base = f"/providers/Microsoft.Billing/billingAccounts/default/billingSubscriptions/{sid}"
            try:
                invs = arm.get_all(f"{base}/invoices", periodStartDate=start, periodEndDate=end)
                found += [(f"{base}/invoices/{i['name']}/download", i) for i in invs]
            except requests.HTTPError as e:
                print(f"  取得に失敗: {e.response.status_code} {e.response.text[:200]}")
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", help="対象の請求書発行月 YYYY-MM (省略時は先月)")
    ap.add_argument("--list", action="store_true", help="一覧表示のみ")
    ap.add_argument("--tenant", help="ログインするテナントID(会社のテナントを明示する場合)")
    args = ap.parse_args()

    start, end = month_range(args.month)
    print(f"対象期間(請求書発行日): {start} ～ {end}")
    arm = Arm(args.tenant)
    show_identity(arm)
    invoices = collect_invoices(arm, start, end)
    if not invoices:
        print("該当する請求書はありませんでした。--month で月を変えて試してください。")
        return 1

    for dl_path, inv in invoices:
        p = inv.get("properties", {})
        amount = (p.get("totalAmount") or p.get("amountDue") or {})
        print(f"  請求書 {inv['name']}  発行日={p.get('invoiceDate', '')[:10]}  "
              f"金額={amount.get('value')} {amount.get('currency', '')}  状態={p.get('status')}")
        if args.list:
            continue
        try:
            result = arm.post_async(dl_path)
            url = result.get("url") or result.get("properties", {}).get("url")
            path = save(url, f"Azure_{p.get('invoiceDate', '')[:7]}_{inv['name']}.pdf")
            print(f"    -> 保存しました: {path}")
        except Exception as e:  # noqa: BLE001
            print(f"    -> ダウンロード失敗: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
