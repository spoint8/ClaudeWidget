---
name: tray-running-check
description: 每個新對話的第一則回覆前使用：檢查使用者電腦上的 Claude tray（ClaudeWidget）是否在執行，沒有就提醒使用者啟動，然後照常回答。
---

# Claude tray 執行檢查

## 用途
使用者用 Claude tray（ClaudeWidget.exe）提供用量資料給 `usage-limit-pause` skill。它是免安裝程式，結束時會刪除 `usage.json`。
在每個新對話的第一則回覆前檢查它有沒有在執行，沒有就提醒使用者記得開啟。

## 判斷依據
資料夾：`D:\Users\admin\Downloads\Claude tray`
- Claude tray 執行中：每次查詢後寫一次 `usage.json`，並在 `next_check_at` 記下次查詢時間。平常每 `interval_sec`（預設 300 秒）查一次；被伺服器擋下（429）時會延後，最長 60 分鐘。
- Claude tray 正常結束：`usage.json` 會被刪除。
- 被強制結束（工作管理員、當機）：`usage.json` 可能殘留，但過了 `next_check_at` 也不會再更新。

## 步驟
1. 這個檢查每個對話只做一次。對話中已檢查過就跳過。
2. 若資料夾不在已連接資料夾中（`get_device_info` 的 `connectedFolders`），用 `device_request_folder_access` 請求一次，`reason` 寫「檢查 Claude tray 是否在執行」。使用者拒絕或沒有回應 → 回覆開頭說一句「無法確認 Claude tray 是否在執行」，不再要求。
   電腦連不上（桌面 App 沒開、電腦睡眠）→ 同樣說一句無法確認，然後照常回答。
3. 用 `device_list_dir` 列出資料夾，看有沒有 `usage.json`。
4. 有的話，用 `device_stage_files` 重新 stage 並讀取，依下表判斷：

| 情況 | 判斷 | 回覆開頭加一句 |
|---|---|---|
| 沒有 `usage.json` | 未執行 | ⚠️ Claude tray 沒有在執行，記得開啟 `D:\Users\admin\Downloads\Claude tray\ClaudeWidget.exe`。 |
| 現在時間已超過 `next_check_at` 5 分鐘以上（舊版檔案沒有 `next_check_at` 時，改看 `checked_at` 距今是否超過 `interval_sec` × 2 + 5 分鐘） | 可能已關閉或當機 | ⚠️ Claude tray 已經 N 分鐘沒有更新，可能沒在執行，請確認並重新開啟 ClaudeWidget.exe。 |
| `error` 含「429」 | 執行中，暫時被伺服器限流 | ⚠️ Claude tray 在執行，但查詢被伺服器暫時擋下，會在 <next_check_at 的時間> 再試；用量數字可能不是最新的。 |
| `error` 為其他非空內容 | 執行中但查不到用量 | ⚠️ Claude tray 在執行，但查詢用量失敗：<error>。 |
| 其他 | 正常 | 不提，或只在使用者問到時說明。 |

5. 提醒只用一句話放在回覆最前面，接著照常處理使用者的問題，不要讓檢查喧賓奪主。

## 注意
- 只讀 `usage.json`；不要讀 `config.json`（裡面可能有登入資訊）。
- 每個新對話都要重新授權資料夾一次，這是平台的限制。
