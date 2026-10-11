# 本機設定與腳本操作

從倉庫根目錄執行 `python3 .codex/skills/publish-busiscoming-play/scripts/play_release.py <command>`。腳本以環境變數 `BUSISCOMING_PLAY_CONFIG` 優先、其次 Git local `busiscoming.playConfig` 尋找設定；實際位置不寫入可提交檔案。使用 `--config` 可指定本次設定。設定／認證／密碼檔案權限為 `600`，私密目錄為 `700`，倉庫內位置必須被 Git 忽略且未追蹤。

## 首次設定或換機

參照 [local-config.example.json](local-config.example.json) 在本機建立設定：

- `credentials`：服務帳戶 JSON 的實際位置。
- `signing_properties`：Java Properties 簽名設定的實際位置，UTF-8。
- `state_dir`：發佈紀錄、候選包、來源快照與構建日誌的私密輸出位置。
- `runtime_dir`：本機 Python venv 與 bundletool 工具的位置。
- `managed_publishing_disabled`：人工確認 Console 已關閉控管型發布後才設為 `true`。
- `upload_certificate_sha256`：首次驗證所得 upload 憑證雜湊，用來防止後續換錯 key；不是 Play app signing key。
- 可選 `initial_baseline`：人工確認的首次基準，含 `versionCode`、`versionName`、`sourceCommit`、`tag`、`confirmedAt`；只有它仍與線上版本匹配時可使用。此內容只在本機，不把歷史版本寫入 Skill。

設定中的相對位置以設定檔所在目錄解析。簽名 Properties 含 `storeFile`、`keyAlias`、`storePassword`、`keyPassword`；JKS 相對位置亦以簽名檔所在目錄解析。密碼只在本機填寫，不透過對話、argv 或 Git 傳遞；反斜線依 Java Properties 轉義。Gradle 只透過 `BUSISCOMING_SIGNING_PROPERTIES` 讀取此檔；未提供時保持一般開發構建行為。

`setup` 在私密 runtime 安裝 `requirements.txt` 依賴並記錄實際版本，下載 Google bundletool 及驗證固定 SHA-256。其他命令自動使用已建立的 venv，不修改全域 Python 或 gcloud 登入。環境／權限變更後用 `doctor` 核對；不要輸出原始設定／認證／密碼。

## 命令與副作用

| 命令 | 行為 |
| --- | --- |
| `setup` | 安裝本機工具，不寫入 Play |
| `doctor` | 驗證 upload key、目前版本與唯讀 production；Managed publishing 值來自人工設定 |
| `inspect` | 唯讀 production，更新本機紀錄；不開 edit、送審或建立 tag |
| `build-check` | 以目前版本執行 build 與簽名 bundleRelease，核對 AAB；不要求 commit、不建立發佈候選、不上傳 |
| `prepare --notes <json> --baseline <git-ref> --confirmed` | 使用已確認版本／三語說明，要求 App／構建改動已提交，保存候選包與 commit 快照；不改版本、不寫入 Play |
| `submit --candidate <id>` | 恢復或建立 edit、上傳候選、設定 100%、驗證並提交審核；先查遠端避免重複 |
| `save-for-console --candidate <id> --console-required` | 僅用於 API 明確要求 Console 送審；核對原 edit 內容並保存待送審，後續必須用 Console 完成 |
| `finalize --candidate <id>` | 唯讀確認本候選已審核中／已上架後，建立對應來源 commit 的 annotated tag；不 push |

notes JSON 必須恰好具有 `zh-HK`、`zh-CN`、`en-US` 三個鍵，每個值為非空字串、最多 500 個 Unicode 字元。候選 ID 及摘要由 `prepare` 輸出。候選目錄保存 `app.aab`、`source.tar`、`release.json`；不要修改已有候選來替代再次確認。

## 狀態及停止點

- `prepared`：已構建／核驗，尚未上傳。
- `edit_unknown`／`upload_unknown`／`commit_unknown`：相應寫入可能生效；先查，不當作失敗或成功。
- `uploaded`／`configured`：只表示 edit 內準備狀態。
- `committed_pending_status`：commit 已返回成功，但尚未讀到目標 lifecycle；只查原 edit／lifecycle，不盲重開 edit。
- `console_submission_required`：已保存待送審，Console 操作尚未完成。
- `submitted`：本候選已確認審核中或已上架；可建立 tag。
- `finalized`：tag 已指向候選來源 commit；不表示審核已通過。

同 code 的已上傳 AAB 只有 SHA-256 一致才可重用。API 如需更高 versionCode，交回升版規則及使用者決定，不自行追加流水號。原 edit 失效且 commit 結果不明時停止查證；不能把 404 當成失敗而直接開新 edit。API 輸出會保留 HTTP 狀態／錯誤原因及去除身份／個人路徑的訊息，不輸出認證 traceback。

`NOT_SENT_FOR_REVIEW`、`APPROVED_NOT_PUBLISHED`、`NOT_APPROVED` 都需報告具體狀態，不能叫作本次成功送審。因狀態傳播延遲尚未查到時，可有限次重查 `inspect`，不進行無限等候或重複寫入。發現其他人修改 Console 的內容，保留對方變更並定位衝突。

## 維護與驗證

離線：`python3 -m unittest discover -s .codex/skills/publish-busiscoming-play/scripts -p 'test_*.py'`。真實唯讀：`doctor`／`inspect`。本機構建：`build-check`。正式寫入只能在使用者實際要求發佈並完成版本／說明／提交範圍確認後進行；不能用 production 寫入測試腳本。

官方依據：

- [Publisher API 認證與權限](https://developers.google.com/android-publisher/getting_started)
- [Edit 交易及 Console 衝突](https://developers.google.com/android-publisher/edits)
- [commit 審核保護參數](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/commit)
- [release lifecycle 唯讀查詢](https://developers.google.com/android-publisher/api-ref/rest/v3/applications.tracks.releases/list)
- [production release／completed 狀態](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.tracks)
- [AAB 上傳與 SHA-256](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.bundles)
- [版本說明限制](https://support.google.com/googleplay/android-developer/answer/9859348)
- [Play locale 代碼](https://support.google.com/googleplay/android-developer/answer/9844778)
- [Managed publishing](https://support.google.com/googleplay/android-developer/answer/9859654)
- [Google bundletool](https://github.com/google/bundletool)
