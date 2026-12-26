import argparse
import os
import socket
import subprocess
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

# 目的：使用本機真實 Chrome / Edge 登入多奇教育訓練，透過 CDP 匯出登入狀態至 auth_state.json
DEFAULT_URL = "https://learn.duotify.com/"
PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_STATE_FILE = PROJECT_DIR / "auth_state.json"
DEFAULT_PROFILE_DIR = PROJECT_DIR / ".chrome-auth-profile"


def find_browser_executable() -> str | None:
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(local_app_data) / "Google" / "Chrome" / "Application" / "chrome.exe")
        if local_app_data
        else "",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="使用本機 Chrome/Edge 開啟多奇教育訓練並手動登入，保存登入狀態至 JSON 檔。"
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"登入起始網址（預設：{DEFAULT_URL}）",
    )
    parser.add_argument(
        "--state",
        default=str(DEFAULT_STATE_FILE),
        help=f"storage_state 輸出路徑（預設：{DEFAULT_STATE_FILE}）",
    )
    parser.add_argument(
        "--browser-path",
        default="",
        help="指定瀏覽器執行檔路徑（預設自動偵測 Chrome 或 Edge）",
    )
    parser.add_argument(
        "--profile-dir",
        default=str(DEFAULT_PROFILE_DIR),
        help=f"獨立瀏覽器設定檔目錄（預設：{DEFAULT_PROFILE_DIR}）",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    browser_exe = args.browser_path.strip() or find_browser_executable()
    if not browser_exe or not Path(browser_exe).is_file():
        print(
            "[錯誤] 找不到本機 Chrome 或 Edge 瀏覽器，請使用 --browser-path 指定執行檔路徑。",
            file=sys.stderr,
        )
        return 1

    state_path = Path(args.state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    profile_dir = Path(args.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    port = find_free_port()
    cmd = [
        browser_exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        args.url,
    ]

    print(f"正在啟動瀏覽器：{browser_exe}", flush=True)
    proc = subprocess.Popen(cmd)
    try:
        print("請在開啟的瀏覽器中完成登入（請勿關閉瀏覽器視窗）...", flush=True)
        print("登入完成後，回到這裡按 Enter 保存狀態並關閉瀏覽器。", flush=True)
        input()

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            try:
                if not browser.contexts:
                    print("[錯誤] 找不到瀏覽器 Context，請確認瀏覽器尚未被關閉。", file=sys.stderr)
                    return 1
                context = browser.contexts[0]
                context.storage_state(path=str(state_path))
                print(f"已成功保存登入狀態至 {state_path}", flush=True)
            finally:
                browser.close()
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
