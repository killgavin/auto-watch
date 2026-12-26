import argparse
import ctypes
import ctypes.wintypes
import math
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page, sync_playwright

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_START_URL = "https://learn.duotify.com/video/watch?slug=muse-bot&sectionId=420"
DEFAULT_STATE_FILE = PROJECT_DIR / "auth_state.json"
DEFAULT_AUDIO_DEVICE = "Stereo Mix (Realtek(R) Audio)"
DEFAULT_AUDIO_MONITOR_PATH = (
    r"E:\我做的程式\AudioSignalMonitor\bin\Release\net10.0-windows7.0\AudioSignalMonitor.exe"
)

VIDEO_READY_MIN_STATE = 2
COMPLETION_TOLERANCE_SEC = 1.0
PROGRESS_LOG_INTERVAL_SEC = 15.0
CC_KEYWORD_PATTERN = re.compile(r"\bcc\b|caption|subtitle|字幕", re.IGNORECASE)
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MONITOR_DEFAULTTONEAREST = 2


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", ctypes.wintypes.RECT),
        ("rcWork", ctypes.wintypes.RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
    ]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="自動載入登入狀態並連續播放多奇教育訓練課程影片（支援全螢幕與自動錄影合併）。"
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_START_URL,
        help=f"起始課程播放網址（預設：{DEFAULT_START_URL}）",
    )
    parser.add_argument(
        "--state",
        default=str(DEFAULT_STATE_FILE),
        help=f"storage_state 檔案路徑（預設：{DEFAULT_STATE_FILE}）",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="以無頭模式執行瀏覽器（預設為有頭模式，不可與 --record 並用）",
    )
    parser.add_argument(
        "--mute",
        action="store_true",
        help="強制靜音播放影片",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="輪詢播放狀態的間隔秒數（預設：2.0）",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="診斷模式：印出頁面 frames、<video>、textTracks、CC 按鈕與「下一節」按鈕資訊後結束",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="依每節影片長度自動呼叫 ffmpeg 錄製並合併為獨立 MP4",
    )
    parser.add_argument(
        "--output-dir",
        default="",
        help="錄影輸出目錄（預設：專案目錄/recordings/<課程slug>）",
    )
    parser.add_argument(
        "--fullscreen",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="啟用全螢幕與滿版影片覆蓋（預設在 --record 時自動開啟，可用 --no-fullscreen 停用）",
    )
    parser.add_argument(
        "--from-start",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="每節強制從 00:00 開始播放（預設在 --record 時自動開啟，可用 --no-from-start 停用）",
    )
    parser.add_argument(
        "--offset-x",
        type=int,
        default=1920,
        help="目標螢幕左上角 X 座標（預設：1920，對應右側第二螢幕）",
    )
    parser.add_argument(
        "--offset-y",
        type=int,
        default=0,
        help="目標螢幕左上角 Y 座標（預設：0）",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=1920,
        help="目標螢幕寬度（預設：1920）",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=1080,
        help="目標螢幕高度（預設：1080）",
    )
    parser.add_argument(
        "--audio-device",
        default=DEFAULT_AUDIO_DEVICE,
        help=f"ffmpeg dshow 音訊裝置名稱（預設：{DEFAULT_AUDIO_DEVICE}）",
    )
    parser.add_argument(
        "--audio-monitor",
        action="store_true",
        help="啟動前同時開啟 AudioSignalMonitor.exe",
    )
    parser.add_argument(
        "--audio-monitor-path",
        default=DEFAULT_AUDIO_MONITOR_PATH,
        help=f"AudioSignalMonitor.exe 路徑（預設：{DEFAULT_AUDIO_MONITOR_PATH}）",
    )
    parser.add_argument(
        "--duration-buffer",
        type=int,
        default=15,
        help="ffmpeg -t 安全上限額外緩衝秒數（預設：15）",
    )
    parser.add_argument(
        "--keep-segments",
        action="store_true",
        help="合併為 MP4 後保留中繼 .mkv 分段檔與 filelist.txt",
    )
    return parser.parse_args()


def format_seconds(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_ffmpeg_duration(seconds: float) -> str:
    total = max(1, int(math.ceil(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def sanitize_filename(name: str) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    if len(cleaned) > 80:
        cleaned = cleaned[:80].rstrip(" .")
    return cleaned or "section"


def extract_section_meta(page: Page, section_index: int) -> tuple[str, str]:
    """從目前頁面網址與標題萃取出 (course_slug, section_basename)。"""
    parsed = urlparse(page.url)
    qs = parse_qs(parsed.query)
    raw_slug = (qs.get("slug") or ["course"])[0]
    course_slug = sanitize_filename(raw_slug)
    section_id = (qs.get("sectionId") or [""])[0]

    section_title = ""
    try:
        title_text = page.evaluate(
            """() => {
                const container = document.querySelector('.course-title-container');
                if (container) {
                    const lines = (container.innerText || '')
                        .split(/\\r?\\n/)
                        .map(s => s.trim())
                        .filter(Boolean);
                    if (lines.length >= 2) return lines[lines.length - 1];
                    if (lines.length === 1) return lines[0];
                }
                const heading = document.querySelector('h1, h2');
                if (heading && heading.innerText) return heading.innerText.trim();
                return document.title || '';
            }"""
        )
        section_title = sanitize_filename(str(title_text or ""))
    except PlaywrightError:
        section_title = ""

    parts = [f"{section_index:02d}"]
    if section_title:
        parts.append(section_title)
    if section_id:
        parts.append(f"section{sanitize_filename(section_id)}")
    return course_slug, "_".join(parts)


def find_video_frame(page: Page, timeout: float = 20.0) -> Frame | None:
    """在主頁面與所有 iframe 中尋找含有 <video> 的 frame。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in list(page.frames):
            try:
                if frame.is_detached():
                    continue
                if frame.locator("video").count() > 0:
                    return frame
            except PlaywrightError:
                continue
        time.sleep(0.5)
    return None


def get_video_state(video_frame: Frame) -> dict[str, Any] | None:
    """讀取 <video> 播放進度與狀態。"""
    try:
        if video_frame.is_detached():
            return None
        return video_frame.evaluate(
            """() => {
                const video = document.querySelector('video');
                if (!video) return null;
                return {
                    currentTime: Number.isFinite(video.currentTime) ? video.currentTime : 0,
                    duration: Number.isFinite(video.duration) ? video.duration : 0,
                    ended: Boolean(video.ended),
                    paused: Boolean(video.paused),
                    readyState: Number(video.readyState || 0),
                    muted: Boolean(video.muted)
                };
            }"""
        )
    except PlaywrightError:
        return None


def wait_for_video_metadata(video_frame: Frame, timeout: float = 20.0) -> dict[str, Any] | None:
    """等待 <video> 載入 metadata 並取得有效片長 duration > 0。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = get_video_state(video_frame)
        if state and state["readyState"] >= 1 and state["duration"] > 0:
            return state
        time.sleep(0.4)
    return get_video_state(video_frame)


def prepare_video_from_start(video_frame: Frame) -> None:
    """暫停影片並強制將播放進度歸零至 00:00。"""
    try:
        video_frame.evaluate(
            """() => {
                const video = document.querySelector('video');
                if (!video) return;
                video.pause();
                try {
                    video.currentTime = 0;
                } catch (e) {}
            }"""
        )
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = get_video_state(video_frame)
            if state is not None and state["currentTime"] < 1.0:
                break
            time.sleep(0.2)
    except PlaywrightError:
        pass


def set_video_fullscreen_overlay(video_frame: Frame, enabled: bool) -> None:
    """套用或移除滿版全螢幕 <video> 樣式，並暫時隱藏原生控制列。"""
    try:
        video_frame.evaluate(
            """(enable) => {
                const styleId = 'duotify-auto-fullscreen-style';
                const video = document.querySelector('video');
                if (enable) {
                    if (!document.getElementById(styleId)) {
                        const style = document.createElement('style');
                        style.id = styleId;
                        style.textContent = `
                            html, body {
                                overflow: hidden !important;
                                background: #000 !important;
                                cursor: none !important;
                            }
                            video {
                                position: fixed !important;
                                inset: 0 !important;
                                width: 100vw !important;
                                height: 100vh !important;
                                max-width: none !important;
                                max-height: none !important;
                                object-fit: contain !important;
                                background: #000 !important;
                                z-index: 2147483647 !important;
                                cursor: none !important;
                            }
                        `;
                        (document.head || document.documentElement).appendChild(style);
                    }
                    if (video) {
                        if (video.dataset.duotifyPrevControls === undefined) {
                            video.dataset.duotifyPrevControls = video.controls ? '1' : '0';
                        }
                        video.controls = false;
                        video.removeAttribute('controls');
                    }
                } else {
                    const existing = document.getElementById(styleId);
                    if (existing) existing.remove();
                    if (video && video.dataset.duotifyPrevControls !== undefined) {
                        const hadControls = video.dataset.duotifyPrevControls === '1';
                        video.controls = hadControls;
                        if (hadControls) video.setAttribute('controls', '');
                        delete video.dataset.duotifyPrevControls;
                    }
                }
            }""",
            enabled,
        )
    except PlaywrightError:
        pass


def detect_browser_monitor(
    page: Page, fallback: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    """偵測瀏覽器視窗當下所在的螢幕位置與解析度 (offset_x, offset_y, width, height)。"""
    if sys.platform != "win32":
        return fallback

    try:
        rect = page.evaluate(
            """() => ({
                x: Number(window.screenX || 0),
                y: Number(window.screenY || 0),
                w: Math.max(1, Number(window.outerWidth || window.innerWidth || 1)),
                h: Math.max(1, Number(window.outerHeight || window.innerHeight || 1))
            })"""
        )
        cx = int(rect["x"] + rect["w"] / 2)
        cy = int(rect["y"] + rect["h"] / 2)

        user32 = ctypes.windll.user32
        point = ctypes.wintypes.POINT(cx, cy)
        hmon = user32.MonitorFromPoint(point, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return fallback

        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return fallback

        mon = info.rcMonitor
        width = mon.right - mon.left
        height = mon.bottom - mon.top
        if width <= 0 or height <= 0:
            return fallback
        return int(mon.left), int(mon.top), int(width), int(height)
    except Exception:
        return fallback


def disable_subtitles(page: Page, video_frame: Frame) -> dict[str, Any]:
    """關閉原生 <video> textTracks 字幕，並關閉已啟用的自訂播放器 CC 按鈕。"""
    native_disabled = 0
    ui_clicked: list[str] = []

    try:
        native_disabled = video_frame.evaluate(
            """() => {
                const video = document.querySelector('video');
                if (!video) return 0;

                const disableAllTracks = () => {
                    let count = 0;
                    const tracks = video.textTracks;
                    if (!tracks) return 0;
                    for (let i = 0; i < tracks.length; i++) {
                        if (tracks[i].mode !== 'disabled') {
                            tracks[i].mode = 'disabled';
                            count++;
                        }
                    }
                    return count;
                };

                const changed = disableAllTracks();
                if (!video.__duotifyCcHooked && video.textTracks && video.textTracks.addEventListener) {
                    video.__duotifyCcHooked = true;
                    video.textTracks.addEventListener('addtrack', () => {
                        disableAllTracks();
                    });
                }
                return changed;
            }"""
        )
    except PlaywrightError:
        native_disabled = 0

    cc_selectors = [
        "button[aria-pressed='true']",
        "[role='button'][aria-pressed='true']",
        ".vjs-captions-button",
        ".vjs-subtitles-button",
        ".plyr__control[data-plyr='captions']",
    ]

    for target_frame in (video_frame, page.main_frame):
        for selector in cc_selectors:
            try:
                loc = target_frame.locator(selector)
                count = loc.count()
            except PlaywrightError:
                continue

            for idx in range(count):
                btn = loc.nth(idx)
                try:
                    if not btn.is_visible():
                        continue
                    meta = btn.evaluate(
                        """el => ({
                            text: (el.innerText || '').trim().toLowerCase(),
                            label: (el.getAttribute('aria-label') || '').trim().toLowerCase(),
                            title: (el.getAttribute('title') || '').trim().toLowerCase(),
                            ariaPressed: el.getAttribute('aria-pressed'),
                            classes: (el.className || '').toString().toLowerCase()
                        })"""
                    )
                    combined = f"{meta['text']} {meta['label']} {meta['title']} {meta['classes']}"
                    if not CC_KEYWORD_PATTERN.search(combined):
                        continue

                    is_active = (
                        meta["ariaPressed"] == "true"
                        or "plyr__control--pressed" in meta["classes"]
                        or (
                            "vjs-menu-item" in meta["classes"]
                            and "vjs-selected" in meta["classes"]
                        )
                    )
                    if not is_active:
                        continue

                    btn.click(timeout=2000)
                    ui_clicked.append(meta["label"] or meta["title"] or meta["text"] or selector)
                except PlaywrightError:
                    continue

    return {"native_disabled": native_disabled, "ui_clicked": ui_clicked}


def ensure_playing(video_frame: Frame, mute: bool = False) -> dict[str, Any]:
    """嘗試啟動或恢復 <video> 播放；若遇瀏覽器自動播放限制則自動靜音重試。"""
    try:
        return video_frame.evaluate(
            """async (forceMute) => {
                const video = document.querySelector('video');
                if (!video) {
                    return { started: false, muted_fallback: false, error: 'video element not found' };
                }
                if (forceMute) {
                    video.muted = true;
                }
                if (!video.paused && !video.ended) {
                    return { started: true, muted_fallback: Boolean(video.muted), error: null };
                }
                if (video.ended) {
                    return { started: false, muted_fallback: Boolean(video.muted), error: 'already ended' };
                }
                try {
                    await video.play();
                    return { started: true, muted_fallback: Boolean(video.muted), error: null };
                } catch (err) {
                    if (err && err.name === 'NotAllowedError' && !video.muted) {
                        try {
                            video.muted = true;
                            await video.play();
                            return { started: true, muted_fallback: true, error: null };
                        } catch (retryErr) {
                            return {
                                started: false,
                                muted_fallback: true,
                                error: retryErr ? String(retryErr) : 'play retry failed'
                            };
                        }
                    }
                    return {
                        started: false,
                        muted_fallback: Boolean(video.muted),
                        error: err ? String(err) : 'play failed'
                    };
                }
            }""",
            mute,
        )
    except PlaywrightError as exc:
        return {"started": False, "muted_fallback": False, "error": str(exc)}


def wait_for_video_end(
    page: Page,
    video_frame: Frame,
    section_url: str,
    poll_interval: float = 2.0,
    mute: bool = False,
) -> str:
    """持續輪詢直到影片播放完畢或網頁自動跳轉至下一節。"""
    last_log_time = 0.0

    while True:
        current_url = page.url
        if current_url != section_url and "/video/watch" in current_url:
            print(f"[跳轉] 偵測到頁面已自動切換至：{current_url}")
            return "auto_advanced"

        disable_subtitles(page, video_frame)

        state = get_video_state(video_frame)
        if state is None:
            refreshed = find_video_frame(page, timeout=5.0)
            if refreshed is None:
                if page.url != section_url and "/video/watch" in page.url:
                    return "auto_advanced"
                time.sleep(poll_interval)
                continue
            video_frame = refreshed
            state = get_video_state(video_frame)
            if state is None:
                time.sleep(poll_interval)
                continue

        duration = state["duration"]
        current_time = state["currentTime"]
        ended = state["ended"]
        paused = state["paused"]
        ready_state = state["readyState"]

        is_near_end = (
            duration > 0
            and current_time >= max(0.0, duration - COMPLETION_TOLERANCE_SEC)
        )
        if ended or is_near_end:
            print(
                f"[播畢] [{format_seconds(current_time)} / {format_seconds(duration)}] 影片播放完成。"
            )
            return "ended"

        if paused and not ended and ready_state >= VIDEO_READY_MIN_STATE:
            play_res = ensure_playing(video_frame, mute=mute)
            if play_res.get("started"):
                suffix = "（已自動靜音）" if play_res.get("muted_fallback") and not mute else ""
                print(f"[恢復播放] 偵測到影片暫停，已自動恢復播放{suffix}。")

        now = time.monotonic()
        if now - last_log_time >= PROGRESS_LOG_INTERVAL_SEC:
            pct = (current_time / duration * 100.0) if duration > 0 else 0.0
            print(
                f"[進度] [{format_seconds(current_time)} / {format_seconds(duration)}] {pct:5.1f}%"
            )
            last_log_time = now

        time.sleep(poll_interval)


def _inspect_next_candidate(page: Page, locator: Locator) -> tuple[bool, str | None]:
    """判斷「下一節」按鈕是否可點擊，並回傳解析後的 href（若有）。"""
    try:
        if locator.is_disabled():
            return False, None
    except PlaywrightError:
        return False, None

    try:
        info = locator.evaluate(
            """el => ({
                tag: el.tagName.toLowerCase(),
                ariaDisabled: el.getAttribute('aria-disabled'),
                classes: (el.className || '').toString(),
                href: el.getAttribute('href'),
                disabledAttr: el.hasAttribute('disabled')
            })"""
        )
    except PlaywrightError:
        return False, None

    classes_lower = info["classes"].lower()
    if (
        info["disabledAttr"]
        or info["ariaDisabled"] == "true"
        or "disabled" in classes_lower
        or "pointer-events-none" in classes_lower
    ):
        return False, None

    raw_href = info["href"]
    if info["tag"] == "a":
        if not raw_href:
            return False, None
        stripped = raw_href.strip()
        if not stripped or stripped == "#" or stripped.lower().startswith("javascript:"):
            return False, None
        resolved = urljoin(page.url, stripped)
        if resolved == page.url:
            return False, None
        return True, resolved

    return True, None


def find_next_button(page: Page) -> tuple[Locator, bool, str | None] | None:
    """尋找頁面上可見的「下一節」按鈕或連結，回傳 (locator, is_enabled, href)。"""
    for base_selector in ("a.next-button, button.next-button", "a, button"):
        candidates = page.locator(base_selector).filter(has_text="下一節")
        try:
            count = candidates.count()
        except PlaywrightError:
            continue

        for idx in range(count):
            item = candidates.nth(idx)
            try:
                if not item.is_visible():
                    continue
            except PlaywrightError:
                continue

            is_enabled, href = _inspect_next_candidate(page, item)
            return item, is_enabled, href

    return None


def go_to_next_section(page: Page) -> bool:
    """點擊「下一節」前往下一堂課程；若無下一節或已停用則回傳 False。"""
    found = find_next_button(page)
    if found is None:
        print("[結束] 找不到「下一節」按鈕，判定已達最後一節。")
        return False

    btn, is_enabled, href = found
    if not is_enabled:
        print("[結束] 「下一節」按鈕已停用或無有效連結，判定已達最後一節。")
        return False

    old_url = page.url
    try:
        btn.scroll_into_view_if_needed(timeout=5000)
        btn.click(timeout=5000)
    except PlaywrightError as exc:
        print(f"[警告] 點擊「下一節」失敗：{exc}")
        if href:
            print(f"[備援] 改以直接導向：{href}")
            page.goto(href, wait_until="domcontentloaded")
            return page.url != old_url
        return False

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if page.url != old_url:
            return True
        time.sleep(0.3)

    if href and page.url == old_url:
        print(f"[備援] 點擊後網址未變更，改以直接導向：{href}")
        page.goto(href, wait_until="domcontentloaded")
        return page.url != old_url

    return page.url != old_url


def start_ffmpeg_recording(
    section_dir: Path,
    prefix: str,
    monitor: tuple[int, int, int, int],
    audio_device: str,
    duration_sec: float,
) -> subprocess.Popen[bytes]:
    """啟動 ffmpeg 依 record_and_merge.bat 相同參數進行分段錄影。"""
    section_dir.mkdir(parents=True, exist_ok=True)
    x, y, w, h = monitor
    duration_str = format_ffmpeg_duration(duration_sec)
    segment_pattern = str(section_dir / f"{prefix}_%03d.mkv")

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "gdigrab",
        "-framerate",
        "60",
        "-offset_x",
        str(x),
        "-offset_y",
        str(y),
        "-video_size",
        f"{w}x{h}",
        "-i",
        "desktop",
        "-f",
        "dshow",
        "-i",
        f"audio={audio_device}",
        "-t",
        duration_str,
        "-c:v",
        "h264_qsv",
        "-preset",
        "fast",
        "-crf",
        "0",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-segment_time",
        "600",
        "-reset_timestamps",
        "1",
        "-f",
        "segment",
        segment_pattern,
    ]
    print(f"[錄影] 區域=({x}, {y}) {w}x{h} | 音訊={audio_device} | 上限={duration_str}")
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def stop_ffmpeg_recording(proc: subprocess.Popen[bytes]) -> None:
    """優雅結束 ffmpeg 錄影程序，確保 MKV 寫入收尾索引。"""
    if proc.poll() is not None:
        return

    try:
        if proc.stdin:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
    except OSError:
        pass

    try:
        proc.wait(timeout=30)
        return
    except subprocess.TimeoutExpired:
        pass

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def merge_recorded_segments(
    section_dir: Path,
    prefix: str,
    final_mp4: Path,
    keep_segments: bool = False,
) -> bool:
    """將分段 MKV 合併為單一 MP4，成功後依設定清理暫存分段檔。"""
    segments = sorted(section_dir.glob(f"{prefix}_*.mkv"))
    if not segments:
        print(f"[警告] 找不到錄影分段檔：{section_dir / f'{prefix}_*.mkv'}")
        return False

    filelist_path = section_dir / "filelist.txt"
    lines = []
    for seg in segments:
        escaped = str(seg.resolve()).replace("'", r"'\''")
        lines.append(f"file '{escaped}'")
    filelist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    final_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(filelist_path),
        "-c:v",
        "h264_qsv",
        "-preset",
        "medium",
        "-c:a",
        "copy",
        "-y",
        str(final_mp4),
    ]
    print(f"[合併] 正在合併 {len(segments)} 個分段 -> {final_mp4}")
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0 or not final_mp4.is_file() or final_mp4.stat().st_size == 0:
        print(f"[錯誤] 合併失敗（exit={result.returncode}）：\n{result.stderr[-800:]}")
        return False

    print(f"[完成] 已輸出：{final_mp4}（{final_mp4.stat().st_size / (1024 * 1024):.1f} MB）")
    if not keep_segments:
        for seg in segments:
            seg.unlink(missing_ok=True)
        filelist_path.unlink(missing_ok=True)
        try:
            if not any(section_dir.iterdir()):
                section_dir.rmdir()
        except OSError:
            pass
    return True


def launch_audio_monitor(exe_path: str) -> None:
    """若有指定則啟動 AudioSignalMonitor.exe。"""
    target = Path(exe_path)
    if not target.is_file():
        print(f"[警告] 找不到 AudioSignalMonitor.exe：{target}，將略過啟動。")
        return
    try:
        subprocess.Popen([str(target)], cwd=str(target.parent))
        print(f"[工具] 已啟動 AudioSignalMonitor：{target}")
    except OSError as exc:
        print(f"[警告] 啟動 AudioSignalMonitor 失敗：{exc}")


def inspect_page(page: Page) -> None:
    """診斷模式：輸出頁面 frames、<video>、textTracks、CC 按鈕與「下一節」資訊。"""
    print("=" * 60)
    print(f"目前網址：{page.url}")
    print(f"頁面標題：{page.title()}")
    print(f"Frames 數量：{len(page.frames)}")

    for i, frame in enumerate(page.frames):
        try:
            v_count = frame.locator("video").count()
            print(f"  [Frame {i}] url={frame.url} | videos={v_count}")
            if v_count > 0:
                v_info = frame.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        if (!v) return null;
                        const tracks = [];
                        for (let i = 0; i < (v.textTracks ? v.textTracks.length : 0); i++) {
                            const t = v.textTracks[i];
                            tracks.push({ kind: t.kind, label: t.label, language: t.language, mode: t.mode });
                        }
                        return {
                            src: v.currentSrc || v.src,
                            paused: v.paused,
                            ended: v.ended,
                            muted: v.muted,
                            duration: v.duration,
                            currentTime: v.currentTime,
                            readyState: v.readyState,
                            textTracks: tracks
                        };
                    }"""
                )
                print(f"    <video> 資訊：{v_info}")
        except PlaywrightError as exc:
            print(f"  [Frame {i}] 讀取失敗：{exc}")

    cc_candidates = []
    for frame in page.frames:
        try:
            items = frame.evaluate(
                """() => {
                    const ccRegex = /\\bcc\\b|caption|subtitle|字幕/i;
                    const out = [];
                    document.querySelectorAll('button, [role="button"]').forEach(el => {
                        const txt = (el.innerText || '').trim();
                        const label = el.getAttribute('aria-label') || '';
                        const title = el.getAttribute('title') || '';
                        const cls = (el.className || '').toString();
                        const combined = `${txt} ${label} ${title} ${cls}`;
                        if (ccRegex.test(combined)) {
                            out.push({
                                frameUrl: location.href,
                                ariaPressed: el.getAttribute('aria-pressed'),
                                html: el.outerHTML.slice(0, 220)
                            });
                        }
                    });
                    return out;
                }"""
            )
            cc_candidates.extend(items)
        except PlaywrightError:
            continue
    print(f"CC 候選按鈕（{len(cc_candidates)}）：")
    for c in cc_candidates:
        print(f"  {c}")

    next_loc = page.locator("a, button").filter(has_text="下一節")
    next_count = next_loc.count()
    print(f"「下一節」候選元素（{next_count}）：")
    for idx in range(next_count):
        el = next_loc.nth(idx)
        try:
            vis = el.is_visible()
            enabled, href = _inspect_next_candidate(page, el)
            html = el.evaluate("e => e.outerHTML.slice(0, 240)")
            print(f"  [{idx}] visible={vis}, enabled={enabled}, href={href}, html={html}")
        except PlaywrightError as exc:
            print(f"  [{idx}] 讀取失敗：{exc}")
    print("=" * 60)


def run(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    if not state_path.exists():
        print(
            f"[錯誤] 找不到登入狀態檔案：{state_path}\n"
            "請先執行 `uv run python save_auth.py` 手動登入並產生 auth_state.json。",
            file=sys.stderr,
        )
        return 1

    if args.record and args.headless:
        print("[錯誤] --record 不可與 --headless 並用（無頭模式沒有桌面畫面可供錄影）。", file=sys.stderr)
        return 1

    if args.record and args.mute:
        print("[警告] 已同時指定 --record 與 --mute，錄製出的影片將沒有課程聲音。")

    if args.record and not shutil.which("ffmpeg"):
        print("[錯誤] 找不到 ffmpeg，請確認 ffmpeg 已安裝並加入 PATH。", file=sys.stderr)
        return 1

    if args.audio_monitor:
        launch_audio_monitor(args.audio_monitor_path)

    use_fullscreen = args.fullscreen if args.fullscreen is not None else args.record
    use_from_start = args.from_start if args.from_start is not None else args.record
    fallback_monitor = (args.offset_x, args.offset_y, args.width, args.height)

    launch_args = ["--autoplay-policy=no-user-gesture-required"]
    if use_fullscreen:
        launch_args.extend(
            [
                f"--window-position={args.offset_x},{args.offset_y}",
                f"--window-size={args.width},{args.height}",
                "--start-fullscreen",
            ]
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=args.headless,
            args=launch_args,
        )
        try:
            context_kwargs: dict[str, Any] = {"storage_state": str(state_path)}
            if use_fullscreen:
                context_kwargs["no_viewport"] = True
            context = browser.new_context(**context_kwargs)
            page = context.new_page()

            print(f"[啟動] 前往起始頁：{args.url}")
            page.goto(args.url, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)

            if "/video/watch" not in page.url:
                print(
                    f"[錯誤] 頁面已重導向至 {page.url}，登入狀態可能已失效或尚未登入。\n"
                    "請重新執行 `uv run python save_auth.py` 更新 auth_state.json。",
                    file=sys.stderr,
                )
                return 1

            if args.inspect:
                find_video_frame(page, timeout=10.0)
                inspect_page(page)
                return 0

            visited_urls: set[str] = set()
            section_index = 1

            while True:
                current_url = page.url
                if current_url in visited_urls:
                    print(f"[警告] 偵測到重複造訪網址（{current_url}），為避免無窮迴圈已停止。")
                    break
                visited_urls.add(current_url)

                print(f"\n=== 第 {section_index} 節：{current_url} ===")
                video_frame = find_video_frame(page, timeout=20.0)
                if video_frame is None:
                    print("[警告] 等待 20 秒仍找不到 <video> 元素。")
                    if not go_to_next_section(page):
                        break
                    page.wait_for_timeout(2000)
                    section_index += 1
                    continue

                meta_state = wait_for_video_metadata(video_frame, timeout=20.0)
                if use_from_start or args.record:
                    prepare_video_from_start(video_frame)

                cc_res = disable_subtitles(page, video_frame)
                if cc_res["native_disabled"] or cc_res["ui_clicked"]:
                    print(
                        f"[字幕] 已關閉原生字幕軌={cc_res['native_disabled']}，"
                        f"已點擊 CC 按鈕={cc_res['ui_clicked']}"
                    )
                else:
                    print("[字幕] 已設定自動停用字幕軌（目前無需額外關閉）。")

                if use_fullscreen:
                    set_video_fullscreen_overlay(video_frame, True)

                ffmpeg_proc: subprocess.Popen[bytes] | None = None
                section_dir: Path | None = None
                section_basename = f"{section_index:02d}"
                course_slug = "course"
                result = "ended"

                try:
                    if args.record:
                        course_slug, section_basename = extract_section_meta(page, section_index)
                        base_out = (
                            Path(args.output_dir)
                            if args.output_dir
                            else PROJECT_DIR / "recordings" / course_slug
                        )
                        section_dir = base_out / f"_segments_{section_basename}"
                        monitor = detect_browser_monitor(page, fallback_monitor)
                        current_state = get_video_state(video_frame) or meta_state or {}
                        duration_val = float(current_state.get("duration") or 0.0)
                        current_pos = 0.0 if use_from_start else float(current_state.get("currentTime") or 0.0)
                        remaining = max(10.0, duration_val - current_pos)
                        if duration_val <= 0:
                            remaining = 14400.0
                        record_limit = remaining + max(0, args.duration_buffer)

                        ffmpeg_proc = start_ffmpeg_recording(
                            section_dir=section_dir,
                            prefix=section_basename,
                            monitor=monitor,
                            audio_device=args.audio_device,
                            duration_sec=record_limit,
                        )
                        time.sleep(0.8)
                        if ffmpeg_proc.poll() is not None:
                            err_out = ""
                            if ffmpeg_proc.stderr:
                                err_out = ffmpeg_proc.stderr.read().decode("utf-8", errors="replace")
                            print(
                                f"[錯誤] ffmpeg 啟動後立即退出（code={ffmpeg_proc.returncode}）：\n{err_out[-800:]}",
                                file=sys.stderr,
                            )
                            return 1

                    play_res = ensure_playing(video_frame, mute=args.mute)
                    if play_res.get("started"):
                        suffix = (
                            "（因自動播放限制已自動靜音）"
                            if play_res.get("muted_fallback") and not args.mute
                            else ""
                        )
                        print(f"[播放] 已啟動影片播放{suffix}。")
                    else:
                        print(f"[警告] 初次啟動播放失敗：{play_res.get('error')}，將在輪詢期間持續重試。")

                    result = wait_for_video_end(
                        page=page,
                        video_frame=video_frame,
                        section_url=current_url,
                        poll_interval=args.poll_interval,
                        mute=args.mute,
                    )
                finally:
                    if ffmpeg_proc is not None and section_dir is not None:
                        stop_ffmpeg_recording(ffmpeg_proc)
                        final_mp4 = section_dir.parent / f"{section_basename}.mp4"
                        merge_recorded_segments(
                            section_dir=section_dir,
                            prefix=section_basename,
                            final_mp4=final_mp4,
                            keep_segments=args.keep_segments,
                        )
                    if use_fullscreen:
                        set_video_fullscreen_overlay(video_frame, False)

                if result == "auto_advanced":
                    page.wait_for_timeout(1500)
                    section_index += 1
                    continue

                if not go_to_next_section(page):
                    break

                page.wait_for_timeout(2000)
                section_index += 1

            print("\n[完成] 所有課程節次處理完畢。")
            return 0
        except KeyboardInterrupt:
            print("\n[中斷] 使用者手動停止執行。")
            return 0
        finally:
            browser.close()


def main() -> None:
    args = parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
