# 龍華國小 iPad 電量監控站（Jamf School 版）

每 30 分鐘從 Jamf School 讀取全校 iPad 電量，自動列出「充電線可能沒插好」的平板待檢查清單、充電車總覽與可列印巡車單。

- 部署：GitHub Pages ＋ GitHub Actions ＋ Google Apps Script 30 分鐘鬧鐘
- 設定步驟：見 [README-龍華設定步驟.md](README-龍華設定步驟.md)
- 分車與門檻設定：`config.json`

本專案改寫自桃園市龍潭區石門國民小學阿凱老師的開源專案 [cagoooo/ipad-battery-monitor](https://github.com/cagoooo/ipad-battery-monitor)（MIT 授權，見 `LICENSE`），由 Jamf Pro 版改為 Jamf School 版：認證改 Basic（NetworkID:APIKey）、端點改 `GET /api/devices`、依 locationId 過濾本校裝置、唯讀金鑰不送 refresh、時間欄位改用 `lastCheckin`。
