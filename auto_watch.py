import argparse
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page, sync_playwright

DEFAULT_START_URL = "https://learn.duotify.com/video/watch?slug=muse-bot&sectionId=420"
DEFAULT_STATE_FILE = Path(__file__).resolve().parent / "auth_state.json"

VIDEO_READY_MIN_STATE = 2
COMPLETION_TOLERANCE_SEC = 1.0
PROGRESS_LOG_INTERVAL_SEC = 15.0
CC_KEYWORD_PATTERN = re.compile(r"\bcc\b|caption|subtitle|字幕", re.IGNORECASE)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="自動載入登入狀態並連續播放多奇教育訓練課程影片。"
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
        help="以無頭模式執行瀏覽器（預設為有頭模式）",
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

    # 檢查常見自訂播放器（如 Video.js / Plyr / 自訂 aria-pressed 按鈕）且僅在明確為開啟狀態時點擊關閉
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

                    # 避免對預設未啟用的 Video.js/Plyr 按鈕盲目點擊（只關掉明確啟用的）
                    is_active = (
                        meta["ariaPressed"] == "true"
                        or "plyr__control--pressed" in meta["classes"]
                        or "vjs-menu-item" in meta["classes"] and "vjs-selected" in meta["classes"]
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

        # 確保持續關閉延遲載入的字幕軌
        disable_subtitles(page, video_frame)

        state = get_video_state(video_frame)
        if state is None:
            # 嘗試重新尋找 video frame（例如播放器重載）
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

    # 檢查 CC 按鈕候選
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

    # 檢查「下一節」按鈕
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

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=args.headless,
            args=["--autoplay-policy=no-user-gesture-required"],
        )
        try:
            context = browser.new_context(storage_state=str(state_path))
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
                # 稍微等 video/iframe 載入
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

                cc_res = disable_subtitles(page, video_frame)
                if cc_res["native_disabled"] or cc_res["ui_clicked"]:
                    print(
                        f"[字幕] 已關閉原生字幕軌={cc_res['native_disabled']}，"
                        f"已點擊 CC 按鈕={cc_res['ui_clicked']}"
                    )
                else:
                    print("[字幕] 已設定自動停用字幕軌（目前無需額外關閉）。")

                play_res = ensure_playing(video_frame, mute=args.mute)
                if play_res.get("started"):
                    suffix = "（因自動播放限制已自動靜音）" if play_res.get("muted_fallback") and not args.mute else ""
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
