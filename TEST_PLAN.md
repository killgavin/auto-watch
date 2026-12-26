# 測試紀錄與待測清單

## 一、已完成驗證項目

1. **登入狀態保存（`save_auth.py`）**
   - 已改用本機正式版 Google Chrome + CDP 匯出登入狀態至 `auth_state.json`，避開 Google OAuth 阻擋測試版 Chromium 的問題。
2. **真實課程頁面 DOM 檢視（`uv run python auto_watch.py --inspect --headless`）**
   - 確認登入狀態有效（可停留於 `/video/watch?slug=muse-bot&sectionId=420`）。
   - `<video>` 位於主頁面（無 `<iframe>` 包裹），串流為 `blob:` 格式，片長 `4568.68` 秒。
   - 字幕為原生 HTML5 `textTracks`（`label: '中文'`, `language: 'zh'`）。
   - 「下一節」元素為 `a.nav-button.next-button`。
3. **播放、關字幕、歸零、滿版覆蓋與換節輔助函式實測**
   - `wait_for_video_metadata` 成功讀取片長 `duration`。
   - `extract_section_meta` 成功解析課程 `slug` 與章節檔名（例：`01_實戰應用篇_section420`）。
   - `prepare_video_from_start` 成功將進度歸零（`currentTime = 0`）。
   - `disable_subtitles` 成功將 `textTracks` 由 `showing` 切為 `disabled` 並維持關閉。
   - `set_video_fullscreen_overlay` 成功注入與移除滿版黑底樣式及隱藏原生控制列。
   - `go_to_next_section` 成功點擊「下一節」並切換至 `sectionId=424`。
   - 語法編譯（`py_compile`）與 `--help` 參數檢查均通過。

---

## 二、準備要做的測試清單

- [ ] **1. 有頭全螢幕視窗定位與多螢幕自動偵測**
  - 驗證預設 `--offset-x 1920` 是否正確將瀏覽器開在右側第二螢幕並進入全螢幕。
  - 驗證啟動後拖曳視窗到不同螢幕時，`detect_browser_monitor` 是否能自動取得該螢幕正確的 `(offset_x, offset_y, width, height)` 供 `ffmpeg gdigrab` 錄製。
  - 確認 `no_viewport=True` + 滿版覆蓋樣式下畫面無白邊、無捲軸、無滑鼠游標與控制列殘留。

- [ ] **2. `ffmpeg` 短時間錄影與合併驗證**
  - 實測 `gdigrab`（60fps）+ `dshow`（`Stereo Mix (Realtek(R) Audio)`）+ `h264_qsv` 在有頭模式下能否順利開錄。
  - 確認停止錄影時送出 `q\n` 能優雅結束 `ffmpeg`、寫入 MKV 索引並成功合併為可播放且有聲的 `.mp4`。
  - 確認合併成功後是否正確刪除中繼 `.mkv` 分段檔與 `filelist.txt`（以及 `--keep-segments` 保留行為）。
  - 若 `Stereo Mix` 名稱不同或無訊號，使用 `ffmpeg -list_devices true -f dshow -i dummy` 確認裝置名稱並以 `--audio-device` 指定。

- [ ] **3. 單節播畢自動收尾、合併、換節並從 `00:00` 續錄下一節**
  - 驗證第一節播畢後是否確實停止錄影、輸出獨立 MP4（如 `01_..._section420.mp4`），接著解除滿版樣式、點擊「下一節」、再次從 `00:00` 開始並啟動第二節錄影（`02_...mp4`）。

- [ ] **4. 最後一節終止條件驗證**
  - 在課程最後一節實測播畢並完成最後一段 MP4 合併後，腳本是否能正確判定「找不到下一節」或「按鈕停用」並正常退出。

- [ ] **5. 選配工具 `AudioSignalMonitor.exe` 啟動驗證**
  - 確認 `AudioSignalMonitor.exe` 實際所在路徑，並驗證 `--audio-monitor --audio-monitor-path "<實際路徑>"` 可正常連動開啟。

---

## 三、常用測試指令參考

```powershell
# 1. 檢視目前裝置的 DirectShow 音訊名稱（確認 Stereo Mix 名稱）
ffmpeg -list_devices true -f dshow -i dummy

# 2. 以預設參數（右側第二螢幕 1920x1080、全螢幕、無字幕、從 00:00 開始）啟動錄影
uv run python auto_watch.py --record

# 3. 若要錄製目前主螢幕（0, 0）並保留分段檔以便檢查
uv run python auto_watch.py --record --offset-x 0 --keep-segments

# 4. 僅全螢幕自動播放（不錄影）
uv run python auto_watch.py --fullscreen --from-start
```
