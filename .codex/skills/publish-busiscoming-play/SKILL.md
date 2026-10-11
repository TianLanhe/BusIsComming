---
name: publish-busiscoming-play
description: "用於在 BusIsComing 倉庫中要求「發佈 App」「发布到 Google Play」、重試既有發佈或查詢發佈審核狀態。不用於網站 APK 發佈、僅升版本號或製作本 Skill 時的真實發佈。"
---

# BusIsComing Google Play 發佈

預設發佈目前工作區至 production，審核通過後 100% 推出。確認目標版本已進入審核後，建立版本 tag 並結束；不等待數日審核、不自動 push。API 為主要方式，Play Console 為已授權的必要備用方式。

## 先讀與先查

遵循根 `AGENTS.md`，先保存 `git status --short` 的初始狀態，保留既有改動。讀取兄弟 Skill [bump-busiscoming-version](../bump-busiscoming-version/SKILL.md)，在同一對話沿用它的版本校驗、判級、確認與構建規則；發佈工作另負責 Git commit、AAB、Play 及 tag。

讀取 [operations.md](references/operations.md)，使用 `scripts/play_release.py doctor` 與 `inspect` 做本機簽名及遠端唯讀核對。實際設定位置由 `BUSISCOMING_PLAY_CONFIG` 或 Git local `busiscoming.playConfig` 解析。個人路徑、目錄配置、密碼、認證、初始歷史版本及候選產物只保存在忽略的本機檔案；不寫進 Skill、腳本、範例、Git commit、tag 訊息或日誌輸出。

- 「查狀態」只用 `inspect`，不升版、不建立 edit、不送審或建立 tag。
- 發現未完成候選時先核對版本與狀態；「重試」恢復同一候選，不再次升版。無法辨別是重試還是另發新版本時先釐清。
- 其他版本正在審核時停止，保留其審核。Console 中存在待提交／待發佈的其他變更時說明具體項目；不順帶送審。
- 初始設定聲明 Managed publishing 已關閉。這是本機確認紀錄，不是 API 即時驗證；如果已知設定變更，先恢復與「通過就自動上架」一致的設定。

## 版本與版本說明

一般「發佈」先走升版 Skill 的未指定版本分支，修改／構建前確認。使用者指定版本或升級級別時走指定分支，跳過功能歷史評級，不自行推薦其他版本；仍讀取實際改動生成版本說明。

版本評級的比較範圍遵循升版 Skill；版本說明的基準則是**最近一次確認已上架的來源**，兩者可能不同。先將 `inspect` 的 production `PUBLISHED` versionCode 與本機候選來源紀錄匹配，再使用其 Git commit／來源快照。缺少紀錄時，動態找出與線上版本相符的 Git tag 或實際升版提交，請使用者確認後記入本機設定。已有使用者確認的初始基準、且仍與線上版本相符時可重用。版本號相符只是候選證據，不能自行聲稱證明 AAB 的來源。

版本說明涵蓋基準到目前工作區的實際已接入 App 改動，包含未提交／相關未追蹤程式；文件、工具、測試本身和未實作提案不充當 App 新功能。提供香港繁體 `zh-HK`、獨立審校簡體 `zh-CN`、自然英文 `en-US`，每語最多 500 個 Unicode 字元。表述使用者可感知的改善，不加入宣傳、個人路徑或未證實能力。三語內容以 JSON locale → 文字字串保存至本機私密輸出。

## 一次確認與 Git 提交

同時展示比較基準、推薦／指定版本、當天 UTC+8 日期 code、三語說明、會打進 AAB 的未提交 App 改動及擬提交檔案。

- 初始工作區有未提交／未追蹤改動：列出具體提交範圍，詢問是否連同升版一起 commit；不同意就停止正式發佈，保留工作區。不要把模糊的「發佈」視為對未列明檔案的 commit 同意。
- 初始工作區乾淨：版本及說明確認後，自動 commit 本次版本修改，不再詢問 commit。
- 新增的 App 改動必須在擬提交範圍內；不把其他任務的檔案自動納入。使用者明確排除、且與構建無關的改動可保留未提交。
- 保留已有 staged 狀態，不 reset。以具體檔案路徑 stage 已確認內容，核對 `git diff --cached --stat`／實際差異後，以簡潔英文 conventional commit 提交；不得把未確認的既有 staged 內容夾帶進 commit。若索引有範圍外內容，先解決提交範圍，不自行清空索引。

確認後沿用升版 Skill 修改兩個版本欄位並執行 `./gradlew build`；成功後完成上述 commit。日期、版本、說明依據或提交範圍有實質變動時重新確認受影響部分。拒絕提交、同日 code 衝突、構建失敗等停止規則不因發佈請求而略過。一般 Git 身份沿用倉庫既有設定，不替使用者改身份。

## 候選包、提交及完成

用 `prepare --notes ... --baseline ... --confirmed` 構建及保存唯一候選。它執行 `build` 與簽名 `bundleRelease`，檢查 AAB 包名、內嵌版本、非 debug、結構及每個內容項的 upload key 簽名，保存 AAB SHA-256、來源 commit／快照、版本說明及比較基準。App／構建改動未提交或構建期間來源變動時停止。不得直接使用手動發佈目錄中的舊 AAB。

候選完成後用 `submit --candidate ...`：先查 production lifecycle，再建立或恢復單一 edit，核對已上傳同 code 的 AAB SHA-256，配置 production `completed`（100%，不設 `userFraction`），validate，再 commit。固定使用 `changesInReviewBehavior=ERROR_IF_IN_REVIEW`，不取消其他審核；正常使用 `changesNotSentForReview=false`，不把保存草稿當作送審成功。API 發現 code 已用或更高版本時停止，不擅改日期 code。

只有已持久保存匹配 code／AAB SHA-256 的上傳驗證紀錄，且本候選 versionCode 的 lifecycle 明確為 `IN_REVIEW`（或已先進入 `PUBLISHED`），才完成送審；遠端同 code 本身不能證明屬於本候選。使用 `finalize --candidate ...` 重查後建立 annotated `v<versionName>`，指向候選的來源 commit；訊息記錄 versionCode 與 AAB 雜湊。同名 tag 的提交、annotated 類型或訊息不匹配時停止，不覆寫。`completed`／commit 2xx／上傳成功都不能單獨證明已送審或已上架；`PUBLISHED` 亦不能單獨證明目前仍是全部地區的 100% rollout。

回報版本、來源 commit、AAB 雜湊、production／目標比例、實際 lifecycle、commit／tag 及未 push 狀態。送審已成功但 tag 失敗時明確回報兩者狀態，恢復 tag 即可，不再提交 App。

## 恢復及 Console 備用

沿用已確認候選，不重複升版／重建包。每次恢復先 `inspect`，按紀錄及遠端狀態繼續。寫入請求逾時屬結果不明；先查 lifecycle、原 edit／bundles，核對同 code／雜湊；沒有明確證據時停止，不盲開新 edit 或反覆 commit。每次呼叫最多一次 upload／commit，不做無限重試。部分失敗保留本機 commit、版本、候選和操作紀錄，不回退已建立的成果或他人改動。

API 明確要求 Console 送審時，必要時用 `save-for-console --console-required` 將同一已確認 edit 保存為待送審，再使用 computer use 核對同一候選及待送審清單，完成提交；此命令本身不代表送審完成。未得到「必須改用 Console」的明確錯誤時，不為繞過權限／驗證錯誤而切換。遇到新的政策聲明、資料安全問卷、缺少事實或權限時停止詢問，不猜測；不提交其他待處理商店或政策變更。Console 提交後仍以 API lifecycle 查證，最後 finalize。

本 Skill 的製作、設定或離線測試不等於真實發佈授權；此時只能用測試替身及唯讀 API，禁止為測試上傳、開 edit、commit 或建立真實發佈 tag。
