# ClaudeWidget

Windows 桌面小工具：即時顯示 **CPU、GPU、記憶體** 使用率，以及 **Claude 5 小時／每週用量**。

```
CPU 7%  GPU 0%  RAM 48%  5h 32%  週 45%  ⟳
5h 重置 13:00｜週重置 12/08 09:00｜更新 09:05
```

## 功能

- **常駐桌面**：永遠在最上層的小橫條，可拖曳到任何位置（包括工作列時鐘旁），位置會自動記住
- **不佔工作列**：執行時只在系統列（右下角時鐘旁）留一個圖示
- **即時數據**：CPU／GPU／RAM 每 2 秒更新；Claude 用量每 5 分鐘更新，也可按 ⟳ 立即更新
- **自動避開限流**：查詢被擋（429）時自動延後下次查詢，最長 60 分鐘
- **圓角介面**：設定視窗的區塊、按鈕與滑桿都是圓角
- **顏色警示**：超過 75% 變黃色、超過 90% 變紅色（可自訂）
- **設定視窗**：顯示項目、文字大小、透明度、更新頻率、警示門檻、開機自動啟動，修改後立即生效
- **Claude Code 檢測**：沒安裝或沒登入時，會顯示安裝／登入步驟
- **免安裝 exe**：可打包成單一執行檔，不需要 Python
- **用量快照給 Claude 讀取**：每次查詢後寫出 `usage.json`，程式結束時自動刪除（見下方「搭配 Claude skill 使用」）

## 系統需求

- Windows 10 / 11
- Claude 用量功能需要安裝並登入 [Claude Code](https://docs.claude.com/en/docs/claude-code/setup)（CPU／GPU／RAM 不需要）

## 使用方式

### 方法一：打包成 exe（建議）

1. 安裝 [Python 3.9 以上](https://www.python.org/downloads/)，安裝時勾選「Add python.exe to PATH」
2. 下載本專案，雙擊 `build_exe.bat`
3. 完成後資料夾內會產生 `ClaudeWidget.exe`，複製到任何地方雙擊即可執行

### 方法二：直接用 Python 執行

雙擊 `install.bat`，會自動安裝套件、加入開機啟動並執行。

或手動執行：

```bat
python -m pip install -r requirements.txt
pythonw claude_widget.py
```

## Claude 用量設定

小工具透過 Claude Code 的登入資訊讀取用量：

1. 開啟 PowerShell，執行：
   ```powershell
   irm https://claude.ai/install.ps1 | iex
   ```
2. 開新的 PowerShell，輸入 `claude` 並依指示登入
3. 輸入 `/exit` 離開，在小工具上按 ⟳ 更新

登入資訊會定期過期，出現「登入過期」時執行一次 `claude` 即可自動更新。

## 操作

| 操作 | 功能 |
|---|---|
| 左鍵拖曳 | 移動小工具 |
| 右鍵 | 開啟選單（立即更新、設定、文字大小、結束…） |
| Ctrl + 滾輪 | 調整文字大小 |
| 點 ⟳ | 立即更新 Claude 用量 |
| 系統列圖示左鍵 | 顯示／隱藏小工具 |

詳細說明請見 [使用說明.txt](使用說明.txt)。

## 檔案說明

| 檔案 | 說明 |
|---|---|
| `claude_widget.py` | 主程式 |
| `claude_widget.ico` | 程式圖示 |
| `build_exe.bat` | 打包成免安裝 exe |
| `install.bat` | 用 Python 直接安裝執行 |
| `requirements.txt` | 需要的 Python 套件 |
| `使用說明.txt` | 完整中文使用說明 |
| `skills/` | 搭配使用的 Claude skill |

執行後會在同資料夾產生 `config.json`（設定）、`error.log`（錯誤紀錄）與 `usage.json`（用量快照，程式結束時自動刪除），這些檔案不會上傳到 GitHub。

## 搭配 Claude skill 使用

每次查詢 Claude 用量後，小工具會在同資料夾寫出 `usage.json`：

```json
{
  "five_hour": {"pct": 32.0, "resets_at": "2026-12-03T05:00:00+00:00"},
  "seven_day": {"pct": 45.0, "resets_at": "2026-12-08T01:00:00+00:00"},
  "updated_at": "2026-12-03T11:05:00+08:00",
  "checked_at": "2026-12-03T11:05:00+08:00",
  "error": "",
  "interval_sec": 300,
  "next_check_at": "2026-12-03T11:10:00+08:00"
}
```

`skills/` 裡有兩個讀取這個檔案的 Claude skill：

| Skill | 用途 |
|---|---|
| [`usage-limit-pause`](skills/usage-limit-pause/SKILL.md) | 執行長任務時每步檢查用量，5 小時或每週用量達 95% 就存進度、暫停，重置後自動接續 |
| [`tray-running-check`](skills/tray-running-check/SKILL.md) | 每個新對話開始時檢查 ClaudeWidget 是否在執行，沒有就提醒開啟 |

Skill 裡的資料夾路徑是作者電腦上的位置（`D:\Users\admin\Downloads\Claude tray`），使用前請改成你放 ClaudeWidget 的資料夾。

## 注意事項

- Claude 用量來自 Claude Code 使用的查詢介面，**並非官方公開 API**，Anthropic 改版時可能失效
- Anthropic 服務條款對自動化存取有限制；若有疑慮，可在設定中關閉兩個 Claude 項目，小工具就不會查詢 Claude 用量
- 登入資訊只用於查詢用量，不會儲存或傳送到其他地方
- 打包後的 exe 偶爾會被防毒軟體誤判，屬常見情況
- 本專案與 Anthropic 無關，非官方工具
