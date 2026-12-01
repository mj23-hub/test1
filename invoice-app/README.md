# 請求書申請アプリ（Step1: Azure 請求書ダウンロード）

## セットアップ（Windows・初回のみ）
1. Python 3.10 以上をインストール（https://www.python.org/ 、「Add python.exe to PATH」にチェック）
2. PowerShell でこのフォルダに移動し実行:
   ```
   pip install -r requirements.txt
   ```

## 実行
```
python azure_invoice.py --list          # まず一覧だけ確認
python azure_invoice.py --month 2026-10 # 2026年10月利用分(11月発行)をダウンロード
```
- 初回はブラウザが開くので Azure にログイン（以降はキャッシュされます）
- PDF は `downloads\azure\` に保存されます
