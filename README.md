# app-sales-trends

App Store Connect「販売およびトレンド」日次レポートの自動取得。
毎日 11:30 JST に前日分を取得し、`reports/sales/` にコミットする。
レポートはベンダー単位のため、全アプリ分がまとめて取れる。

必要な設定（Settings → Secrets and variables → Actions）:
- Secrets: `APP_STORE_CONNECT_API_KEY_ID` / `APP_STORE_CONNECT_API_ISSUER_ID` / `APP_STORE_CONNECT_API_KEY_CONTENT`
- Variables: `ASC_VENDOR_NUMBER`
