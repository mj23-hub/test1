"""
Azure 請求書ダウンロード (Windows / ローカル実行用)

GUI (app.py) から呼ばれるほか、コマンドでも単体実行できます:
    python azure_invoice.py --month 2026-10 --list
    python azure_invoice.py --month 2026-10 --tenant <テナントID>

認証:
    1. Azure CLI でログイン済みなら (az login) それを使用
    2. 無ければブラウザが開くので Azure アカウントでログイン(トークンはPCにキャッシュされ次回以降は不要)
"""
import argparse
import base64
import calendar
import datetime as dt
import json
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
DEFAULT_OUT_DIR = Path(__file__).parent / "downloads" / "azure"


class Arm:
    def __init__(self, tenant=None):
        kw = {"tenant_id": tenant} if tenant else {}
        self._cred = ChainedTokenCredential(
            AzureCliCredential(**kw),
            InteractiveBrowserCredential(
                cache_persistence_options=TokenCachePersistenceOptions(name="invoice-app"),
                **kw,
            ),
        )
        self._token = None

    def token(self):
        if self._token is None or self._token.expires_on - 60 < time.time():
            self._token = self._cred.get_token(f"{ARM}/.default")
        return self._token.token

    def _headers(self):
        return {"Authorization": f"Bearer {self.token()}"}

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


def previous_month() -> str:
    prev = dt.date.today().replace(day=1) - dt.timedelta(days=1)
    return f"{prev.year:04d}-{prev.month:02d}"


def search_range(ym: str):
    """利用月の請求書は翌月に発行されるので、利用月初～翌々月末を検索範囲にする"""
    y, m = map(int, ym.split("-"))
    m2, y2 = m + 2, y
    if m2 > 12:
        m2, y2 = m2 - 12, y + 1
    last = calendar.monthrange(y2, m2)[1]
    return f"{ym}-01", f"{y2:04d}-{m2:02d}-{last:02d}"


def show_identity(arm: Arm, log):
    payload = arm.token().split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    log(f"ログイン: {claims.get('upn') or claims.get('unique_name') or claims.get('email')}"
        f" / テナント {claims.get('tid')}")
    for t in arm.get_all("/tenants", **{"api-version": "2022-12-01"}):
        log(f"  参加テナント: {t.get('displayName')} ({t.get('tenantId')})")


def collect_invoices(arm: Arm, start: str, end: str, log):
    """(ダウンロード用パス, 請求書情報) のリストを返す"""
    found = []
    accounts = arm.get_all("/providers/Microsoft.Billing/billingAccounts")
    if not accounts:
        log("請求アカウントが見つかりません(テナントID・課金の閲覧権限を確認してください)")
    for acc in accounts:
        p = acc.get("properties", {})
        log(f"請求アカウント: {p.get('displayName')} ({p.get('agreementType')})")
        base = f"/providers/Microsoft.Billing/billingAccounts/{acc['name']}"
        try:
            invs = arm.get_all(f"{base}/invoices", periodStartDate=start, periodEndDate=end)
            found += [(f"{base}/invoices/{i['name']}/download", i) for i in invs]
        except requests.HTTPError as e:
            log(f"  請求書一覧の取得に失敗: {e.response.status_code} {e.response.text[:200]}")

    # 従量課金(MOSP)向け: サブスクリプション単位でも取得
    if not found:
        for s in arm.get_all("/subscriptions", **{"api-version": "2022-12-01"}):
            sid = s["subscriptionId"]
            log(f"サブスクリプション: {s.get('displayName')}")
            base = f"/providers/Microsoft.Billing/billingAccounts/default/billingSubscriptions/{sid}"
            try:
                invs = arm.get_all(f"{base}/invoices", periodStartDate=start, periodEndDate=end)
                found += [(f"{base}/invoices/{i['name']}/download", i) for i in invs]
            except requests.HTTPError as e:
                log(f"  取得に失敗: {e.response.status_code} {e.response.text[:200]}")
    return found


def fetch(month: str, tenant: str | None = None, out_dir: Path = DEFAULT_OUT_DIR,
          list_only: bool = False, log=print) -> list[dict]:
    """指定した利用月(YYYY-MM)の請求書を取得し、結果のリストを返す"""
    start, end = search_range(month)
    arm = Arm(tenant or None)
    show_identity(arm, log)
    invoices = [
        (d, i) for d, i in collect_invoices(arm, start, end, log)
        if (i.get("properties", {}).get("invoicePeriodStartDate")
            or i.get("properties", {}).get("invoiceDate", ""))[:7] == month
    ]
    if not invoices:
        log(f"{month} 利用分の請求書は見つかりませんでした")
        return []

    results = []
    for dl_path, inv in invoices:
        p = inv.get("properties", {})
        amount = p.get("totalAmount") or p.get("amountDue") or {}
        info = {
            "invoice_id": inv["name"],
            "invoice_date": p.get("invoiceDate", "")[:10],
            "amount": amount.get("value"),
            "currency": amount.get("currency", ""),
            "file": None,
            "error": None,
        }
        log(f"請求書 {info['invoice_id']}  発行日 {info['invoice_date']}  "
            f"金額 {info['amount']} {info['currency']}")
        if not list_only:
            try:
                result = arm.post_async(dl_path)
                url = result.get("url") or result.get("properties", {}).get("url")
                out_dir.mkdir(parents=True, exist_ok=True)
                path = out_dir / f"Azure_{month}_{inv['name']}.pdf"
                r = requests.get(url, timeout=120)
                r.raise_for_status()
                path.write_bytes(r.content)
                info["file"] = str(path)
                log(f"  保存しました: {path}")
            except Exception as e:  # noqa: BLE001
                info["error"] = str(e)
                log(f"  ダウンロード失敗: {e}")
        results.append(info)
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", help="対象の利用月(請求期間) YYYY-MM 例: 2026-10 (省略時は先月)")
    ap.add_argument("--list", action="store_true", help="一覧表示のみ")
    ap.add_argument("--tenant", help="ログインするテナントID")
    args = ap.parse_args()
    month = args.month or previous_month()
    print(f"対象の利用月: {month}")
    return 0 if fetch(month, args.tenant, list_only=args.list) else 1


if __name__ == "__main__":
    sys.exit(main())
