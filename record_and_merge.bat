@echo off

where pwsh >nul 2>&1
if errorlevel 1 (
    echo 錯誤：未找到 PowerShell Core [pwsh]。請安裝 PowerShell Core 並確保其在系統 PATH 中。
    winget install --id Microsoft.PowerShell --source winget
    pause
    exit /b
)


set /p ask="是否要啟動 AudioSignalMonitor.exe 來監控音訊訊號？(Y/N(def)): "
if /i "%ask%"=="Y" (
    start cmd /c "E:\我做的程式\AudioSignalMonitor\bin\Release\net10.0-windows7.0\AudioSignalMonitor.exe"
)

REM ==============================================================
REM Step 1: 輸入錄製時間和檔名
set /p duration="請輸入錄製時間 (格式: HH:MM:SS): "
if "%duration%"=="" (
    echo 錯誤：未輸入錄製時間。
    pause
    exit /b
)

set /p filename="請輸入檔名 (不含副檔名): "
if "%filename%"=="" (
    echo 錯誤：未輸入檔名。
    pause
    exit /b
)

set output_dir=%~dp0%filename%
if not exist "%output_dir%" mkdir "%output_dir%"

echo 按任意鍵開始錄製...
pause
REM ==============================================================

REM ==============================================================
REM Step 2: 錄製桌面畫面和音訊，並分段儲存，然後合併為單一檔案
REM 1. 切換到輸出目錄
cd /d "%output_dir%"

REM 2. 使用 ffmpeg 錄製桌面畫面和音訊，並將輸出分段為每段 600 秒的 MKV 檔案
REM ----------------------------------------------------------------
REM 參數說明:
REM -y: 自動覆蓋輸出檔案而不提示
REM -f gdigrab: 指定輸入格式為 gdigrab，用於錄製桌面畫面
REM     可選用參數:
REM     -f dshow: 用於錄製來自 DirectShow 的視訊或音訊設備
REM     -f lavfi: 用於生成測試視訊或音訊
REM -framerate 30: 設定畫面錄製的幀率為 30 FPS
REM     可選用參數:
REM     -framerate 60: 設定幀率為 60 FPS，適合高幀率需求
REM -i desktop: 指定錄製的來源為桌面
REM     可選用參數:
REM     -i title="視窗標題": 錄製指定視窗的內容
REM     -i screen-capture-recorder: 使用第三方工具錄製桌面
REM -f dshow: 指定音訊輸入格式為 DirectShow
REM -i audio="立體聲混音 (Realtek(R) Audio)": 指定音訊來源為系統的立體聲混音
REM     可選用參數:
REM     -i audio="麥克風 (Realtek(R) Audio)": 錄製麥克風音訊
REM     -i audio="Stereo Mix (Realtek High Definition Audio)": 英文名稱的立體聲混音
REM -t %duration%: 設定錄製的持續時間，使用使用者輸入的時間
REM     可選用參數:
REM     -t 00:10:00: 錄製 10 分鐘
REM     -t 3600: 錄製 1 小時
REM -c:v libx264: 指定視訊編碼器為 libx264
REM     可選用參數:
REM     -c:v libx265: 使用壓縮率更高的 H.265 編碼器
REM     -c:v h264_nvenc: 使用 NVIDIA 硬體加速的 H.264 編碼器
REM -preset ultrafast: 設定編碼速度為最快 (犧牲壓縮效率)
REM     可選用參數:
REM     -preset medium: 平衡速度與壓縮效率
REM     -preset slow: 提高壓縮效率但速度較慢
REM -crf 0: 設定視訊品質為無損
REM     可選用參數:
REM     -crf 18: 高品質壓縮
REM     -crf 28: 中等品質壓縮
REM -c:a aac: 指定音訊編碼器為 AAC
REM     可選用參數:
REM     -c:a libmp3lame: 使用 MP3 編碼器
REM     -c:a pcm_s16le: 使用無壓縮 PCM 編碼
REM -b:a 64k: 設定音訊比特率為 64 kbps
REM     可選用參數:
REM     -b:a 128k: 設定音訊比特率為 128 kbps
REM     -b:a 320k: 設定音訊比特率為 320 kbps
REM -segment_time 600: 設定每段分段檔案的長度為 600 秒
REM     可選用參數:
REM     -segment_time 300: 每段 5 分鐘
REM     -segment_time 900: 每段 15 分鐘
REM -f segment: 指定輸出格式為分段模式
REM %output_dir%\%filename%_%%03d.mkv: 指定輸出檔案的命名格式，使用三位數編號
REM ※註: 錄製時使用無損壓縮(幾乎不壓)，且聲音不放大，後續合併再放大音量
REM ----------------------------------------------------------------
REM ※註: 查詢可用的音訊裝置名稱，請執行 ffmpeg -list_devices true -f dshow -i dummy
ffmpeg -y -f gdigrab -framerate 60 -offset_x 1920 -offset_y 0 -video_size 1920x1080 -i desktop -f dshow -i audio="Stereo Mix (Realtek(R) Audio)" -t %duration% -c:v h264_qsv -preset fast -crf 0 -c:a aac -b:a 128k -segment_time 600 -reset_timestamps 1 -f segment "%filename%_%%03d.mkv"

REM 3. 使用 pwsh 將所有分段的 MKV 檔案名稱寫入 filelist.txt，格式為 "file '檔案名稱'"
pwsh -c "(Get-ChildItem -Path '%output_dir%' -Filter '%filename%_???.mkv' | ForEach-Object { 'file ''{0}''' -f $_.FullName }) | Set-Content -Path filelist.txt -Encoding UTF8"

REM 4. 使用 ffmpeg 將所有分段的 MKV 檔案合併為一個 MP4 檔案，並保留原始的視訊與音訊編碼
REM ----------------------------------------------------------------
REM 參數說明:
REM -f concat: 指定輸入格式為串接模式
REM -safe 0: 允許使用相對路徑的檔案清單
REM -i filelist.txt: 指定包含檔案清單的輸入檔案
REM -c:v copy: 保留原始視訊編碼，不重新編碼
REM -c:a copy: 保留原始音訊編碼，不重新編碼
REM -y: 自動覆蓋輸出檔案而不提示
REM "%output_dir%\%filename%.mp4": 指定輸出的合併檔案名稱
REM ※註: 若需放大音量，請改用 -af "volume=1.5" 並重新編碼音訊
REM 2026/05/04 查 GPT 發現可以用 "loudnorm=I=-14:TP=-1.0:LRA=11" 來偷懶調整音量
REM ----------------------------------------------------------------
REM ffmpeg -f concat -safe 0 -i filelist.txt -c:v h264_qsv -preset medium -c:a aac -af "volume=1.5" -y "%filename%.mp4"
ffmpeg -f concat -safe 0 -i filelist.txt -c:v h264_qsv -preset medium -c:a copy -y "TMP_%filename%.mp4"
REM ==============================================================

rem 建立 cut.bat ，內容須帶入 %filename% ，並產生訊問訊息
echo @echo off > cut.bat
echo ECHO 需手動刪除前後空白處... >> cut.bat
echo SET /P SS="請輸入開始時間 (格式: HH:MM:SS): " >> cut.bat
echo SET /P TO="請輸入結束時間 (格式: HH:MM:SS): " >> cut.bat
echo if "%%SS%%"=="" ( >> cut.bat
echo     echo 錯誤：未輸入開始時間。 >> cut.bat
echo     pause >> cut.bat
echo     exit /b >> cut.bat
echo ) >> cut.bat
echo if "%%TO%%"=="" ( >> cut.bat
echo     echo 錯誤：未輸入結束時間。 >> cut.bat
echo     pause >> cut.bat
echo     exit /b >> cut.bat
echo ) >> cut.bat
echo ECHO 請問是否要放大音量？(Y/N(def)): >> cut.bat
echo SET /P VOLUME= >> cut.bat
echo if /I "%%VOLUME%%"=="Y" ( >> cut.bat
echo     ffmpeg -i "TMP_%filename%.mp4" -ss %%SS%% -to %%TO%% -c:v copy -af "loudnorm=I=-14:TP=-1.0:LRA=11" "%filename%.mp4" >> cut.bat
echo ) else ( >> cut.bat
echo     ffmpeg -i "TMP_%filename%.mp4" -ss %%SS%% -to %%TO%% -c:v copy -c:a copy "%filename%.mp4" >> cut.bat
echo ) >> cut.bat

cd ..

echo 錄製完成，已合併為 TMP_%filename%.mp4
pause

rem ffmpeg -i "TMP_%filename%.mp4" -ss 00:06.833 -to 02:11:47.133 -filter:a "volume=1.5" -c:v copy -c:a copy "擷取後_全面掌握 GitHub Copilot 代理人模式：打造專屬 AI 開發助手.mp4"
REM ffmpeg -i "AI 語音筆記革命：解鎖 PLAUD NotePin 無限潛能.mp4" -ss 00:00:05.566 -to 02:33:33.300 -c:v copy -c:a copy "擷取後_AI 語音筆記革命：解鎖 PLAUD NotePin 無限潛能.mp4"
rem ffmpeg -i "TMP_OpenAI Codex CLI 代理人開發全攻略：從入門到實戰.mp4" -ss 00:00:07.966 -to 03:15:24.966 -c:v copy -c:a copy "OpenAI Codex CLI 代理人開發全攻略：從入門到實戰.mp4"
