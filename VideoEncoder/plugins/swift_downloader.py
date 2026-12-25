"""
swift_downloader.py  v6
========================
Changes from v5:
  - SCAN-FIRST: Page open hone ke baad immediately download nahi hoga
  - 360p GATE: Har 1 second pe scan karo — jab tak 360p button visible na ho
  - 20s TIMEOUT: 20 seconds baad bhi 360p nahi mila to process cancel
  - MISSING QUALITY SKIP: Jo quality page pe nahi hai usse download + upload skip
  - AUTO RENAME: mega jaise build_auto_caption se proper filename milega
  - THUMBNAIL + COVER: /setpic se set ki gai custom thumbnail aur cover lagegi
  - SIZE ORDER: Chhoti file pehle upload hogi (360p → 720p → 1080p)
  - THREADED UPLOAD: asyncio.gather se parallel upload (fast)

Commands:
  /swift <url>        — download + upload
  /swiftencode <url>  — download + encode + upload
"""

import asyncio
import functools
import glob
import os
from urllib.parse import urljoin
import subprocess
import shutil
import re
import threading
import time
import uuid

from pyrogram import Client, filters
from pyrogram.types import Message
from bs4 import BeautifulSoup

from .. import LOGGER, download_dir, app, log, owner, sudo_users
from ..utils.helper import check_chat
from ..utils.uploads.telegram import upload_video, _make_uploader_client
from ..utils.encoding import (get_duration, get_thumbnail, get_width_height, _add_thumb_username_band,
                              probe_media_async, get_thumbnail_async)
from ..utils.auto_caption import build_auto_caption, get_caption_data
from ..utils import caption_style
from ..utils import job_ctl
from ..utils.community import get_community_tag
from ..utils.database.access_db import db
from ..utils.thumb_source import get_tmdb_thumbnail, prefetch_thumb, cached_cover_id
from ..plugins.custompic import get_custompic_for_file

try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC
    SELENIUM_OK = True
except ImportError:
    SELENIUM_OK = False


# ─────────────────────────────────────────────
#  Quality sort order (small → large)
# ─────────────────────────────────────────────
QUALITY_ORDER = {"360p": 0, "480p": 1, "720p": 2, "1080p": 3, "2160p": 4, "unknown": 99}


async def _new_status(message, text: str, quality: str = None):
    """
    Job (single-card) active ho to nayi message ke bajaye card ka ek 'slot' do,
    warna purane tareeke se alag message bhejo (/swift, /toono, auto-monitor).
    """
    job = job_ctl.CURRENT.get()
    if job is not None and quality:
        sl = job.slot(f"up_{quality}", order=20 + QUALITY_ORDER.get(quality, 9), label=quality)
        await sl.edit(text)
        return sl
    return await message.reply(text)


async def _drop_pre_task(pre_task):
    """Cancel par preconnected uploader clients band karo."""
    try:
        ucs = [u for u in await asyncio.wait_for(pre_task, timeout=15) if u]
        for u in ucs:
            try:
                await u.disconnect()
            except Exception:
                pass
    except BaseException:
        pass


def _sort_by_size(files: list) -> list:
    """Files ko size ke hisab se sort karo — chhoti pehle (360p → 1080p)"""
    return sorted(files, key=lambda f: os.path.getsize(f) if os.path.isfile(f) else 0)


# ─────────────────────────────────────────────
#  Driver — download folder set, same session
# ─────────────────────────────────────────────
def _make_driver(dl_dir: str, fast: bool = False):
    options = webdriver.ChromeOptions()

    # fast=True (sirf /toono se): page-load 'eager' — DOMContentLoaded pe hi
    # driver.get() return ho jaata hai, ads/iframes/trackers ke poore load hone
    # ka wait nahi karta. Ye "downlead page pe aake ruk gaya" wale pause ki
    # sabse badi wajah thi (360p gate to waise bhi khud poll karta hai).
    if fast:
        options.page_load_strategy = "eager"

    # Railway pe headless=new better JS rendering karta hai (old headless JS execute karta hai)
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-default-apps")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-translate")
    options.add_argument("--hide-scrollbars")
    options.add_argument("--metrics-recording-only")
    options.add_argument("--mute-audio")
    options.add_argument("--no-first-run")
    options.add_argument("--safebrowsing-disable-auto-update")
    options.add_argument("--ignore-certificate-errors")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--enable-javascript")
    options.add_argument("--allow-running-insecure-content")
    options.add_argument("--disable-crash-reporter")
    # Headless tab "background/occluded" maan ke JS timers throttle na ho (site ka countdown/button reveal slow na pade)
    options.add_argument("--disable-background-timer-throttling")
    options.add_argument("--disable-renderer-backgrounding")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-features=Translate,MediaRouter,OptimizationHints,InterestFeedContentSuggestions")
    options.add_argument("--disable-component-update")
    options.add_argument("--disable-client-side-phishing-detection")
    options.add_argument("--no-pings")
    # Shared memory limit increase — renderer timeout fix
    options.add_argument("--shm-size=2gb")
    options.add_argument(
        "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    # ── Disposable profile dir — dl_dir ke ANDAR ──
    # Chrome ko --user-data-dir diye bina chalane pe woh khud /tmp mein
    # random profile folder banata hai, jo normally quit() pe khud saaf
    # ho jaata hai — LEKIN agar Railway ke constrained container mein
    # renderer crash/hang ho jaaye (kaafi common jab ek session pe
    # baar-baar poll attempts chalte hain), woh /tmp mein hi reh jaata
    # hai. Auto-monitor 1 episode ke liye 30 poll attempts tak yeh
    # function baar-baar call karta hai — thodi si bhi leak rate ke
    # saath 6-7 episodes mein hi storage bhar jaata hai aur bot stuck
    # ho jaata hai jab tak redeploy na ho.
    # Fix: profile ko dl_dir ke andar hi rakho — dl_dir already har
    # attempt/episode ke baad shutil.rmtree ho raha hai, isliye Chrome
    # ke bharose rahe bina bhi guaranteed cleanup mil jaata hai.
    profile_dir = os.path.join(dl_dir, f"_chrome_profile_{uuid.uuid4().hex}")
    os.makedirs(profile_dir, exist_ok=True)
    options.add_argument(f"--user-data-dir={profile_dir}")

    prefs = {
        "download.default_directory": dl_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": False,
        "safebrowsing.disable_download_protection": True,
        "profile.default_content_setting_values.automatic_downloads": 1,
        "profile.content_settings.exceptions.automatic_downloads.*.setting": 1,
        # Images load mat karo — page faster load hoga
        "profile.managed_default_content_settings.images": 2,
    }
    options.add_experimental_option("prefs", prefs)

    for binary in [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
    ]:
        if os.path.exists(binary):
            options.binary_location = binary
            break

    # System chromedriver use karo — selenium-manager ko bypass karo
    # (Railway pe selenium-manager chromedriver download karta hai but Chrome nahi hota)
    from selenium.webdriver.chrome.service import Service as ChromeService
    chromedriver_paths = [
        "/usr/bin/chromedriver",
        "/usr/lib/chromium/chromedriver",
        "/usr/lib/chromium-browser/chromedriver",
    ]
    service = None
    for cd_path in chromedriver_paths:
        if os.path.exists(cd_path):
            service = ChromeService(executable_path=cd_path)
            break

    if service:
        driver = webdriver.Chrome(service=service, options=options)
    else:
        driver = webdriver.Chrome(options=options)
    # Page load timeout badha diya — slow Railway server ke liye
    driver.set_page_load_timeout(FAST_LOAD_TIMEOUT if fast else 90)
    driver.set_script_timeout(30)

    try:
        driver.execute_cdp_cmd(
            "Page.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": dl_dir},
        )
    except Exception:
        pass

    return driver


def _kill_driver_tree(driver):
    """
    driver.quit() fail/hang ho jaaye (renderer crash, hung tab, etc.)
    to bhi chromedriver + chrome + unke saare child processes ko
    forcefully kill karo. Warna zombie chrome processes RAM/fd jama
    karte rehte hain aur kuch episodes ke baad bot response dena band
    kar deta hai — sirf redeploy (fresh process) se hi theek hota hai.
    (Profile dir khud dl_dir ke andar hai isliye uski cleanup outer
    shutil.rmtree(dl_dir) se already ho jaati hai — yahan alag se
    dobara delete karne ki zaroorat nahi.)
    """
    if not driver:
        return

    pid = None
    try:
        pid = driver.service.process.pid
    except Exception:
        pid = None

    try:
        driver.quit()
    except Exception:
        pass

    if pid:
        try:
            import psutil
            if psutil.pid_exists(pid):
                proc = psutil.Process(pid)
                for child in proc.children(recursive=True):
                    try:
                        child.kill()
                    except Exception:
                        pass
                try:
                    proc.kill()
                except Exception:
                    pass
        except Exception:
            pass


# ─────────────────────────────────────────────
#  Popup tabs band karo
# ─────────────────────────────────────────────
def _close_popups(driver, main):
    try:
        for h in driver.window_handles:
            if h != main:
                driver.switch_to.window(h)
                driver.close()
        driver.switch_to.window(main)
    except Exception:
        pass


# ─────────────────────────────────────────────
#  Quality label from text
# ─────────────────────────────────────────────
def _quality_from(text: str) -> str:
    t = text.lower()
    for q in ["2160p", "1080p", "720p", "480p", "360p"]:
        if q in t:
            return q
    return "unknown"


# ─────────────────────────────────────────────
#  Page pe sirf "Original" button (360p/720p/1080p kuch nahi)
# ─────────────────────────────────────────────
def _original_only_link(html: str):
    """Sirf "Original" download ho to uska href, warna None."""
    soup = BeautifulSoup(html or "", "html.parser")
    btns = []
    for tag in soup.find_all(["a", "button"]):
        if "d-none" in (tag.get("class") or []):
            continue
        label = tag.get_text(separator=" ", strip=True).lower()
        if re.search(r"(?<!\d)(2160|1080|720|480|360)\s*p\b", label):
            return None                       # koi quality button hai => normal flow
        href = (tag.get("href") or "").strip()
        if len(href) < 10 or href.startswith(("#", "about:")) or "javascript" in href:
            continue
        btns.append((label, tag.get("class") or [], href))
    for label, _cls, href in btns:
        if "original" in label:
            return href
    dl = [b for b in btns if "dl-btn" in b[1]]          # text button ke bahar ho (sirf icon wala link)
    if len(dl) == 1 and "original" in soup.get_text(" ").lower():
        return dl[0][2]
    return None


def _label_original(path: str) -> str:
    """Original file ki asli quality (video height) naam mein jodo — upload/caption isi se quality padhte hain."""
    if _quality_from(os.path.basename(path)) != "unknown":
        return path
    h = 0
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=height",
                              "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60).stdout
        h = int(out.strip().split(",")[0])
    except Exception as e:  # noqa: BLE001
        LOGGER.warning(f"[Swift] original height nahi padh paya: {e!r}")
    q = "480p" if not h else "360p" if h <= 400 else "480p" if h <= 576 else "720p" if h <= 800 else \
        "1080p" if h <= 1200 else "2160p"
    base, ext = os.path.splitext(path)
    new = f"{base} {q}{ext or '.mp4'}"
    try:
        os.replace(path, new)
        return new
    except OSError:
        return path


# ─────────────────────────────────────────────
#  Download complete hone ka wait
# ─────────────────────────────────────────────
_NON_VIDEO_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".temp", ".dl", ".txt", ".json", ".srt", ".vtt", ".ass")
_THUMB_PREFIXES = ("tmdb_thumb_", "cthumb_", "thumb_", "warm_", "p_", "m_", "c_")


def _get_done_files(dl_dir: str) -> list:
    done = []
    for f in glob.glob(os.path.join(dl_dir, "*")):
        if not os.path.isfile(f):  # directories skip karo (thumbs/ folder etc)
            continue
        if f.endswith((".crdownload", ".part", ".tmp")):
            continue
        basename = os.path.basename(f)
        if basename.startswith("_tmp_"):  # temp rename files skip
            continue
        # Thumbnail/poster ki images VIDEO nahi hain — inhe upload list mein kabhi mat lo
        # (pehle tmdb_thumb_*.jpg (170 KB) video ki tarah upload ho jaati thi => error + baaki quality ka thumb white).
        if basename.lower().endswith(_NON_VIDEO_EXT) or basename.startswith(_THUMB_PREFIXES):
            continue
        try:
            if os.path.getsize(f) > 100 * 1024:  # > 100KB
                done.append(f)
        except OSError:
            pass
    return done


def _in_progress(dl_dir: str) -> list:
    return (
        glob.glob(os.path.join(dl_dir, "*.crdownload"))
        + glob.glob(os.path.join(dl_dir, "*.part"))
        + glob.glob(os.path.join(dl_dir, "*.tmp"))
    )


# ─────────────────────────────────────────────
#  Auto rename — mega jaise
# ─────────────────────────────────────────────
async def _auto_rename(filepath: str, dl_dir: str, user_id: int = None, brand_tracks: bool = False) -> str:
    """
    build_auto_caption se proper naam banao aur ffmpeg se metadata SET karo.
    - title tag = clean filename (external player mein dikhega)
    - Parallel uploads ke liye unique temp paths
    brand_tracks=True (ADH): audio/subtitle tracks ke "[ Hindi ] by sbanime" naam pehle se lage hain —
    unhe saaf NAHI karna (warna audio title khali ho jaata hai).
    Returns renamed filepath.
    """
    import random
    quality = _quality_from(os.path.basename(filepath))
    resolution = quality.replace("p", "") if quality != "unknown" else "OG"

    channel = await get_community_tag(all_names=True)
    caption = build_auto_caption(filepath, resolution=resolution if resolution != "OG" else None,
                                  channel=channel)
    # proper_filename: spaces rakho, sirf illegal chars hatao
    proper_filename = re.sub(r'[<>:"/\\|?*]', '', caption).strip()

    # title tag: extension hatao, [@channel] hatao — clean readable naam
    title_tag = re.sub(r'\[@[^\]]+\]', '', os.path.splitext(proper_filename)[0]).strip()

    # Unique temp path — parallel uploads mein conflict avoid karo
    unique_id = f"{int(time.time())}_{random.randint(1000, 9999)}"
    temp_out = os.path.join(dl_dir, f"_tmp_{unique_id}.mp4")
    final_out = os.path.join(dl_dir, proper_filename)

    # Agar filename already same hai toh ffmpeg skip karo — sirf metadata rewrite karo
    # toh check karo: agar source == final_out already same content hai
    # (same path → kuch nahi karna)
    if os.path.abspath(filepath) == os.path.abspath(final_out):
        return filepath

    # ffmpeg: title SET karo (external player mein naam dikhega), garbage clear karo
    cmd = [
        'ffmpeg', '-y', '-i', filepath,
        '-map', '0', '-c', 'copy',
        '-metadata', f'title={title_tag}',
        '-metadata', 'comment=',
        '-metadata', 'description=',
        '-metadata', 'encoder=',
        '-metadata:s:v:0', 'title=',
        '-metadata:s:v:0', 'handler_name=VideoHandler',
    ]
    if not brand_tracks:
        cmd += [
            '-metadata:s:a:0', 'title=',
            '-metadata:s:a:0', 'handler_name=SoundHandler',
        ]
    cmd += [temp_out]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        await asyncio.wait_for(proc.communicate(), timeout=600)

        if proc.returncode == 0 and os.path.exists(temp_out) and os.path.getsize(temp_out) > 0:
            try:
                os.remove(filepath)
            except Exception:
                pass
            try:
                os.rename(temp_out, final_out)
                return final_out
            except Exception:
                return temp_out
        else:
            if os.path.exists(temp_out):
                try: os.remove(temp_out)
                except Exception: pass
    except Exception as e:
        LOGGER.warning(f"[Swift] ffmpeg rename failed: {e}")
        if os.path.exists(temp_out):
            try: os.remove(temp_out)
            except Exception: pass

    # Fallback: sirf rename karo (metadata nahi badlega)
    try:
        os.rename(filepath, final_out)
        return final_out
    except Exception:
        pass

    return filepath


def _try_requests_scrape(swift_url: str) -> list:
    """
    Pehle requests se static HTML try karo — JS-heavy page nahi hai toh
    Selenium se tez aur reliable hoga.
    Returns list of download hrefs, ya empty list agar fail hua.
    """
    try:
        import requests as req_lib
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        r = req_lib.get(swift_url, headers=headers, timeout=20)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        links = []
        seen = set()
        for tag in soup.find_all("a", href=True):
            href = tag.get("href", "").strip()
            if not href or href in seen:
                continue
            if href.startswith("#") or "javascript" in href:
                continue
            if len(href) < 10:
                continue
            label = tag.get_text(separator=" ", strip=True)
            quality = _quality_from(label + " " + href)
            seen.add(href)
            links.append({"href": href, "quality": quality, "label": label})
            LOGGER.info(f"[Swift/requests] Found: {quality} | {href[:80]}")
        return links
    except Exception as e:
        LOGGER.warning(f"[Swift/requests] Failed: {e}")
        return []


# ─────────────────────────────────────────────
#  Main scrape + download (blocking, same session)
# ─────────────────────────────────────────────
def _scan_for_360p(driver) -> bool:
    """
    Current page pe 360p button/link visible hai ya nahi check karo.
    Returns True agar 360p mil gaya (visible, non-hidden element).
    """
    try:
        # Method 1: a.dl-btn elements mein 360p text dhundo
        dl_btns = driver.find_elements(By.CSS_SELECTOR, "a.dl-btn")
        for btn in dl_btns:
            try:
                label = btn.text.strip().lower()
                href = btn.get_attribute("href") or ""
                classes = btn.get_attribute("class") or ""
                if "d-none" in classes:
                    continue
                if "360p" in label or "360p" in href.lower():
                    LOGGER.info(f"[Swift] 360p found via dl-btn: {label or href[:60]}")
                    return True
            except Exception:
                pass

        # Method 2: XPATH se koi bhi element jo 360p text contain kare
        elems = driver.find_elements(By.XPATH,
            "//*[contains(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'360p')]"
        )
        for elem in elems:
            try:
                if elem.is_displayed():
                    LOGGER.info(f"[Swift] 360p found via XPATH: {elem.tag_name}")
                    return True
            except Exception:
                pass

        # Method 3: BeautifulSoup se page source parse karo
        html = driver.page_source
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup.find_all(["a", "button", "span", "div"]):
            classes = tag.get("class", [])
            if "d-none" in classes:
                continue
            text = tag.get_text(separator=" ", strip=True).lower()
            href = tag.get("href", "").lower()
            if "360p" in text or "360p" in href:
                LOGGER.info(f"[Swift] 360p found via BS4: {tag.name}")
                return True

    except Exception as e:
        LOGGER.warning(f"[Swift] 360p scan error: {e}")

    return False


_JS_HAS_360P = """
var body = document.body;
if (body && (body.innerText || '').toLowerCase().indexOf('360p') !== -1) { return true; }
var a = document.querySelectorAll('a[href]');
for (var i = 0; i < a.length; i++) {
  if (a[i].classList.contains('d-none')) continue;
  if ((a[i].getAttribute('href') || '').toLowerCase().indexOf('360p') !== -1) { return true; }
}
return false;
"""


def _scan_for_360p_fast(driver) -> bool:
    """
    Single JS call (~ms) — pehle wale _scan_for_360p mein har tick pe 3 tarike
    (find_elements + XPATH + poora page_source BS4 parse) chalte the, jo slow
    Railway CPU pe khud kaafi time khaate the. innerText sirf *rendered/visible*
    text deta hai, isliye d-none/hidden elements khud skip ho jaate hain.
    """
    try:
        return bool(driver.execute_script(_JS_HAS_360P))
    except Exception:
        return False


def _adopt_driver(driver, dl_dir: str) -> bool:
    """
    /toono ne link nikalne ke liye jo Chrome already chalaya tha use hi yahan
    reuse karo (naya Chrome launch = 3-8s bachao + cookies same session ki
    milti hain). Extra tabs band karo, download folder set karo.
    Returns False agar driver kharab nikla — caller naya driver bana lega.
    """
    try:
        handles = driver.window_handles
        if not handles:
            return False
        keep = handles[0]
        for h in handles[1:]:
            try:
                driver.switch_to.window(h)
                driver.close()
            except Exception:
                pass
        driver.switch_to.window(keep)
        for cmd, args in (
            ("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": dl_dir}),
            ("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": dl_dir}),
        ):
            try:
                driver.execute_cdp_cmd(cmd, args)
            except Exception:
                pass
        driver.set_page_load_timeout(30)
        return True
    except Exception as e:
        LOGGER.warning(f"[Swift] reuse driver adopt failed: {e}")
        return False


def _collect_visible_links(driver) -> list:
    """
    Page pe saare visible download links collect karo.
    Returns list of {"href", "quality", "label"} — sirf jo page pe actually present hain.
    """
    html = driver.page_source
    soup = BeautifulSoup(html, "html.parser")
    download_links = []
    seen = set()

    # Pass 1: BeautifulSoup se visible anchors
    for tag in soup.find_all("a", href=True):
        href = tag.get("href", "").strip()
        label = tag.get_text(separator=" ", strip=True)
        if not href or href in seen:
            continue
        if href.startswith("#") or "javascript" in href or href.startswith("about:"):
            continue
        if len(href) < 10:
            continue
        tag_classes = tag.get("class", [])
        if "d-none" in tag_classes:
            LOGGER.info(f"[Swift] Skipping d-none: {href[:60]}")
            continue
        quality = _quality_from(label + " " + href)
        seen.add(href)
        download_links.append({"href": href, "quality": quality, "label": label})
        LOGGER.info(f"[Swift] Collected: {quality} | {href[:80]}")

    # Pass 2: Selenium se visible dl-btn (JS rendered ones)
    if not download_links:
        try:
            dl_btns = driver.find_elements(By.CSS_SELECTOR, "a.dl-btn")
            for btn in dl_btns:
                try:
                    href = btn.get_attribute("href") or ""
                    label = btn.text.strip()
                    classes = btn.get_attribute("class") or ""
                    if not href or href.startswith("about:") or len(href) < 10:
                        continue
                    if "d-none" in classes:
                        continue
                    quality = _quality_from(label + " " + href)
                    if href not in seen:
                        seen.add(href)
                        download_links.append({"href": href, "quality": quality, "label": label})
                        LOGGER.info(f"[Swift] Selenium dl-btn: {quality} | {href[:80]}")
                except Exception:
                    pass
        except Exception as e:
            LOGGER.warning(f"[Swift] Selenium dl-btn collect failed: {e}")

    return download_links


def _fast_download_link(href: str, dl_dir: str, quality: str, referer: str, cookie_header: str):
    """
    Multi-connection direct download (pySmartDL, 8 threads) — bypasses
    Chrome's slow single-connection download manager entirely. Cookies from
    the live Selenium session are forwarded so token-gated CDN links still
    authenticate. Returns a non-blocking SmartDL object, or None if it
    couldn't even start (caller falls back to the old browser-download path).
    """
    try:
        from ..utils.turbo_download import TurboDL
        from urllib.parse import urlparse, unquote
        name = unquote(os.path.basename(urlparse(href).path))
        if not name or "." not in name:
            name = f"{quality}.mp4"
        dest = os.path.join(dl_dir, name)
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/120.0.0.0 Safari/537.36"),
            "Referer": referer,
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        # TurboDL = work-stealing chunks + direct pwrite (combine nahi) + global conn budget;
        # dikkat aaye to khud pySmartDL pe fallback — API bilkul SmartDL jaisi.
        dl = TurboDL(href, dest, progress_bar=False, threads=_prof.DOWNLOAD_THREADS,
                     request_args={"headers": headers}, timeout=30)
        dl.start(blocking=False)
        return dl
    except Exception as e:
        LOGGER.warning(f"[Swift] Fast-download setup failed for {quality}: {e}")
        return None


# fast mode mein page-load ka max wait. Pehle 30s tha aur timeout ko "fail" maanke page DOBARA load hota tha
# (3 attempts) => ad-heavy page pe 30-40s sirf driver.get() mein chale jaate the, jabki 360p/720p/1080p buttons
# page pe kab ke aa chuke hote the. Ab timeout = "page abhi load ho raha hai" — seedha button-scan pe jao.
FAST_LOAD_TIMEOUT = 8


def _is_timeout_exc(e: Exception) -> bool:
    return type(e).__name__ == "TimeoutException" or "timeout" in str(e).lower() and "renderer" not in str(e).lower()


def _open_page(driver, url: str, fast: bool) -> bool:
    """Page kholo. fast mode: load-timeout (FAST_LOAD_TIMEOUT s) = kaafi — page background mein load hota rahe,
    scan loop JS se buttons khud pakad lega. Return True = aage badho."""
    if fast:
        try:
            driver.set_page_load_timeout(FAST_LOAD_TIMEOUT)
        except Exception:
            pass
    for attempt in range(3):
        try:
            driver.get(url)
            LOGGER.info(f"[Swift] Page load OK (attempt {attempt + 1})")
            return True
        except Exception as e:
            if fast and _is_timeout_exc(e):
                LOGGER.info(f"[Swift] Page {FAST_LOAD_TIMEOUT}s mein poora load nahi hua — reload nahi, seedha button scan")
                return True
            LOGGER.warning(f"[Swift] Page load attempt {attempt + 1} failed: {e}")
            time.sleep(1 if fast else 5)
    return False


_SCAN_HARD_LIMIT = int(os.getenv("SWIFT_SCAN_LIMIT", "90"))     # chrome/page/link-scan max (sec)
_DL_START_LIMIT = 45        # browser download itni der mein shuru hi na ho => chhodo
_DL_STALL_LIMIT = 90        # browser download itni der tak na badhe => chhodo


def _dir_bytes(dl_dir: str) -> int:
    """dl_dir ki (chrome profile chhod ke) files ka total size."""
    total = 0
    for f in glob.glob(os.path.join(dl_dir, "*")):
        try:
            if os.path.isfile(f):
                total += os.path.getsize(f)
        except OSError:
            pass
    return total


def _scrape_and_download(swift_url: str, dl_dir: str, status_cb=None, quality_filter: str = None,
                         fast: bool = False, reuse_driver=None, progress: dict = None,
                         on_file=None) -> dict:
    """
    Same Selenium session mein:
      1. Page visit karo — immediately download mat karo
      2. Har 1 second pe scan karo — 360p visible hone ka wait karo (max 20s)
      3. 20s baad bhi nahi mila → cancel
      4. 360p milte hi saari visible qualities collect karo
      5. Jo quality page pe nahi hai (missing) → click mat karo (skip)
      6. Click karo → Chrome file save kare
      7. Downloads complete hone ka wait karo

    quality_filter: "1080p" / "720p" / "480p" etc — sirf wahi click karo

    fast (sirf /toono): eager page-load, 0.25s 360p-scan (JS), aur reuse_driver
    (pehle se khula Chrome) — baaki sab callers (RTI, /swift, auto-monitor)
    ke liye behaviour bilkul purana hi rehta hai.
    progress: dict jisme {"phase": "scan"|"download", "dls": {quality: SmartDL}}
    live update hota hai taaki Telegram status mein asli speed/MB dikhe.

    Returns: {"files": [...paths], "qualities": [...], "error": str or None}
    """
    driver = None
    result = {"files": [], "qualities": [], "error": None}
    watchdog = None
    hung = threading.Event()

    # ── Scan constants ──
    SCAN_INTERVAL = 0.25 if fast else 1        # seconds between each scan
    SCAN_MAX_TRIES = 80 if fast else 20        # dono case mein max 20 seconds timeout

    if progress is None:
        progress = {}
    progress["phase"] = "scan"
    progress.setdefault("dls", {})

    _t0 = time.time()
    try:
        if reuse_driver is not None:
            if _adopt_driver(reuse_driver, dl_dir):
                driver = reuse_driver
                LOGGER.info("[Swift] Reusing already-open Chrome session (no cold start)")
            else:
                _kill_driver_tree(reuse_driver)
        if driver is None:
            driver = _make_driver(dl_dir, fast=fast)
        _jb = progress.get("job")
        if _jb is not None:
            _jb.drivers.append(driver)
        LOGGER.info(f"[Swift] Opening: {swift_url}")

        _t_drv = time.time()

        # Chrome kabhi kisi command par atak jaata hai (card ghanton "scan ho rahi" dikhata tha) — limit ke baad
        # driver maar do, agla check fresh Chrome se hoga.
        def _abort(d=driver):
            hung.set()
            LOGGER.warning(f"[Swift] scan {_SCAN_HARD_LIMIT}s se atka — Chrome band kar raha hoon")
            _kill_driver_tree(d)

        watchdog = threading.Timer(_SCAN_HARD_LIMIT if fast else max(_SCAN_HARD_LIMIT, 300), _abort)
        watchdog.daemon = True
        watchdog.start()
        progress["step"] = "Page khul raha hai..."
        # Page load with retry — renderer timeout se bachne ke liye (fast mode: timeout = reload nahi, scan pe jao)
        loaded = _open_page(driver, swift_url, fast)
        _t_get = time.time()

        if not loaded:
            result["error"] = "Page load 3 baar fail hua — Chrome renderer timeout"
            return result

        main = driver.current_window_handle
        _close_popups(driver, main)

        # ── STEP 1: 360p gate — har 1 second pe scan karo ──
        progress["step"] = "360p button dhundh raha hoon..."
        LOGGER.info("[Swift] Starting 360p scan loop (max 20s)...")
        found_360p = False
        _orig_seen = 0
        for scan_num in range(1, SCAN_MAX_TRIES + 1):
            if fast:
                # Popups har tick pe nahi — har 4th tick pe check karo (window_handles
                # ek round-trip hai). Har 8th tick pe purana poora scan bhi chalao
                # (safety net, agar JS scan kisi DOM shape pe miss kare).
                if scan_num % 4 == 1:
                    _close_popups(driver, main)
                hit = _scan_for_360p_fast(driver) or (scan_num % 8 == 0 and _scan_for_360p(driver))
            else:
                _close_popups(driver, main)
                hit = _scan_for_360p(driver)
            if hit:
                LOGGER.info(f"[Swift] ✅ 360p gate PASSED at scan #{scan_num} (~{scan_num * SCAN_INTERVAL:.1f}s)")
                found_360p = True
                break
            # Sirf "Original" button ~5s tak dikhe aur koi quality na aaye => usi ko lo, ruko mat
            try:
                _orig_seen = _orig_seen + 1 if _original_only_link(driver.page_source) else 0
            except Exception:
                _orig_seen = 0
            if _orig_seen * SCAN_INTERVAL >= 5:
                LOGGER.info("[Swift] Page pe sirf Original button — usi ko download karenge")
                found_360p = True
                break
            LOGGER.info(f"[Swift] Scan #{scan_num}/{SCAN_MAX_TRIES} — 360p not yet visible")
            # Sleep AFTER failed scan, not before first — saves ~1s on fast pages
            if scan_num < SCAN_MAX_TRIES:
                time.sleep(SCAN_INTERVAL)

        if not found_360p:
            result["error"] = (
                f"⏰ 360p button {SCAN_MAX_TRIES} seconds tak nahi mila — "
                f"page render fail ya content unavailable"
            )
            LOGGER.warning(f"[Swift] ❌ 360p gate FAILED after {SCAN_MAX_TRIES}s")
            return result

        # ── STEP 2: Visible links collect karo ──
        progress["step"] = "Download links nikaal raha hoon..."
        _t_gate = time.time()
        _close_popups(driver, main)
        download_links = _collect_visible_links(driver)
        LOGGER.info(f"[Swift] Total visible links collected: {len(download_links)}")
        _t_col = time.time()
        progress["timing_txt"] = (f"Scan {_t_col - _t0:.1f}s (chrome {_t_drv - _t0:.1f} • page {_t_get - _t_drv:.1f} "
                                  f"• buttons {_t_gate - _t_get:.1f} • links {_t_col - _t_gate:.1f})")
        LOGGER.info(f"[Swift] ⏱ {progress['timing_txt']}")

        _orig_href = _original_only_link(driver.page_source)
        if _orig_href:
            _orig_href_full = next((l["href"] for l in download_links if l["href"] == _orig_href), _orig_href)
            download_links = [{"href": urljoin(swift_url, _orig_href_full), "quality": "original", "label": "Original"}]
            quality_filter = None             # chuni hui quality page pe hai hi nahi — Original hi sab kuch hai
            progress["original_only"] = True
        else:
            progress.pop("original_only", None)

        if fast and not _orig_href:
            # Sirf quality-labelled links — nav/ad anchors ko top-4 slot lene se roko
            known = [l for l in download_links if l["quality"] != "unknown"]
            if known:
                download_links = sorted(known, key=lambda l: QUALITY_ORDER.get(l["quality"], 99))

        # ── STEP 3: Quality filter apply karo (agar diya gaya) ──
        # FIX: 360p button dikhte hi links kabhi kabhi JS se baad mein bharte hain. Pehle yahan list
        # khaali hote hi "360p missing / Page pe sirf: none" error aa jata tha (All mein khaali list
        # XPATH-click fallback pe jaati thi, filter mein nahi). Ab pehle thoda re-collect, phir bhi
        # khaali ho to filter skip -> neeche wala XPATH-click fallback (sirf chuni quality) chalega.
        if quality_filter and not download_links:
            for _rt in range(4):
                time.sleep(1)
                _close_popups(driver, main)
                download_links = _collect_visible_links(driver)
                if download_links:
                    LOGGER.info(f"[Swift] filter re-collect OK (try {_rt + 1}): {len(download_links)} link(s)")
                    break
            if fast and download_links:
                _known = [l for l in download_links if l["quality"] != "unknown"]
                if _known:
                    download_links = sorted(_known, key=lambda l: QUALITY_ORDER.get(l["quality"], 99))
        if quality_filter and download_links:
            filtered = [l for l in download_links if l["quality"] == quality_filter]
            if filtered:
                download_links = filtered
                LOGGER.info(f"[Swift] Quality filter `{quality_filter}` → {len(download_links)} link(s)")
            else:
                # Missing quality — page pe hai hi nahi
                available = list({l["quality"] for l in download_links})
                result["error"] = (
                    f"❌ `{quality_filter}` page pe missing hai!\n"
                    f"Page pe sirf yeh qualities hain: `{' | '.join(available) or 'none'}`"
                )
                result["quality_missing"] = True       # caller mirror-fallback try kar sake
                LOGGER.warning(f"[Swift] Quality `{quality_filter}` missing. Available: {available}")
                return result

        # ── Auto-monitor: jo qualities pehle hi upload ho chuki hain unhe DOBARA download mat karo ──
        # (pehle har poll pe 360p/720p poori download hoti thi aur phir delete — sirf 1080p ka
        #  intezaar karte hue bahut time/bandwidth barbaad hota tha)
        _skip_q = progress.get("skip_q")
        if _skip_q and download_links:
            _new_links = [l for l in download_links if l["quality"] not in _skip_q]
            if not _new_links:
                LOGGER.info(f"[Swift] Page pe naya kuch nahi (sirf already-uploaded: {sorted(_skip_q)}) — skip download")
                result["nothing_new"] = True
                return result
            download_links = _new_links
            LOGGER.info(f"[Swift] skip_q applied → {[l['quality'] for l in download_links]}")

        # ── STEP 4: Sirf page pe present qualities click karo ──
        fast_downloaded_files = []  # multi-connection downloads jo already confirm done hain

        if not download_links:
            # Fallback: XPATH button click try karo
            LOGGER.warning("[Swift] No hrefs found after 360p gate — trying XPATH button click...")
            qualities_to_try = [quality_filter] if quality_filter else ["360p", "480p", "720p", "1080p"]
            clicked = []
            for q in qualities_to_try:
                try:
                    elems = driver.find_elements(By.XPATH,
                        f"//*[contains(translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'{q}')]"
                    )
                    for elem in elems:
                        try:
                            if not elem.is_displayed():
                                continue
                            driver.execute_script("arguments[0].scrollIntoView();", elem)
                            driver.execute_script("arguments[0].click();", elem)
                            LOGGER.info(f"[Swift] XPATH button clicked: {q}")
                            clicked.append(q)
                            time.sleep(0.5)  # was 3s — popup close ke liye kafi
                            _close_popups(driver, main)
                            break
                        except Exception:
                            pass
                except Exception:
                    pass

            if not clicked:
                result["error"] = "Page pe 360p dikh gaya par download links nahi mile — DOM issue"
                return result

            result["qualities"] = clicked

        else:
            qualities_clicked = []
            fallback_links = []

            # Selenium session ke cookies le lo — token-gated CDN links direct
            # fetch karne pe bhi authenticate ho jaayenge browser ke bina.
            try:
                cookies = driver.get_cookies()
                cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            except Exception:
                cookie_header = ""

            # Sabhi qualities ke fast (multi-connection) downloads ek saath
            # start karo — max 4 qualities x 8 threads = up to 32 connections
            # parallel, Chrome ke single-connection download se kaafi tez.
            active_dls = {}
            # Pipeline upload ke liye: kaun-kaun si qualities aane wali hain (order-gate isse banta hai)
            progress["expected"] = [l["quality"] for l in download_links[:4]]
            for lnk in download_links[:4]:  # max 4 qualities
                q, href = lnk["quality"], lnk["href"]
                dl = _fast_download_link(href, dl_dir, q, swift_url, cookie_header)
                if dl:
                    active_dls[q] = (dl, href)
                    progress["dls"][q] = dl
                else:
                    fallback_links.append(lnk)
            progress["phase"] = "download"

            # Sab downloads ek saath chal rahe hain — jo bhi pehle khatam ho, usko TURANT
            # report karo (on_file) taaki upload shuru ho jaye, baaki ka wait kiye bina.
            pending = dict(active_dls)
            while pending:
                if (progress.get("cancel") is not None) and progress["cancel"].is_set():
                    raise RuntimeError("cancelled")
                for q, (dl, href) in list(pending.items()):
                    try:
                        if not dl.isFinished():
                            continue
                    except Exception:
                        continue
                    pending.pop(q, None)
                    ok = False
                    try:
                        if dl.isSuccessful():
                            fpath = dl.get_dest()
                            if fpath and os.path.isfile(fpath) and os.path.getsize(fpath) > 0:
                                if progress.get("original_only"):
                                    fpath = _label_original(fpath)
                                    q = _quality_from(os.path.basename(fpath))
                                fast_downloaded_files.append(fpath)
                                qualities_clicked.append(q)
                                LOGGER.info(f"[Swift] Fast-downloaded ({q}): {fpath}")
                                ok = True
                                if on_file:
                                    try:
                                        on_file(fpath, q)
                                    except Exception as _cbe:
                                        LOGGER.warning(f"[Swift] on_file cb error: {_cbe!r}")
                        if not ok:
                            LOGGER.warning(f"[Swift] Fast-download unsuccessful for {q}, falling back to browser")
                    except Exception as e:
                        LOGGER.warning(f"[Swift] Fast-download error for {q}: {e}, falling back to browser")
                    if not ok:
                        fallback_links.append({"quality": q, "href": href})
                if pending:
                    time.sleep(0.3)

            # Jo bhi fast-path mein fail hua, uske liye purana reliable
            # browser-download fallback (slower, but never breaks the feature).
            for lnk in fallback_links:
                q, href = lnk["quality"], lnk["href"]
                try:
                    driver.execute_script(f"window.open('{href}', '_blank');")
                    time.sleep(0.3)   # popup close ke liye kafi hai
                    _close_popups(driver, main)
                    qualities_clicked.append(q)
                    LOGGER.info(f"[Swift] JS opened (fallback): {q} | {href[:60]}")
                except Exception as e:
                    LOGGER.warning(f"[Swift] JS open failed for {q}: {e}")

            result["qualities"] = qualities_clicked

        # ── STEP 5: Downloads complete hone ka wait ──
        # (fast-downloaded files upar hi confirm ho chuke hain — sirf browser
        #  se trigger hui fallback downloads ke liye polling chahiye)
        watchdog.cancel()                  # scan poora — aage download ka apna stall-check hai
        LOGGER.info("[Swift] Waiting for downloads to complete...")
        start = time.time()
        expected = max(len(result["qualities"]) - len(fast_downloaded_files), 0)

        if expected == 0 and fast_downloaded_files:
            LOGGER.info("[Swift] All qualities finished via fast multi-connection path — skipping poll.")
            result["files"] = fast_downloaded_files
        else:
            _reported = set(fast_downloaded_files)
            _reported_q = {_quality_from(os.path.basename(_f)) for _f in fast_downloaded_files}
            _base = _last = _dir_bytes(dl_dir)
            _moved_at = time.time()
            _started = False
            while True:
                if (progress.get("cancel") is not None) and progress["cancel"].is_set():
                    raise RuntimeError("cancelled")
                done = _get_done_files(dl_dir)
                in_prog = _in_progress(dl_dir)
                elapsed = int(time.time() - start)

                if on_file:
                    for _f in done:
                        _fq = _quality_from(os.path.basename(_f))
                        # Upload shuru hote hi file RENAME ho jati hai => naye naam se
                        # wahi file dobara "done" dikhti thi (double upload bug). Quality se dedupe.
                        if _f not in _reported and _fq not in _reported_q:
                            _reported.add(_f)
                            _reported_q.add(_fq)
                            try:
                                on_file(_f, _fq)
                            except Exception as _cbe:
                                LOGGER.warning(f"[Swift] on_file cb error: {_cbe!r}")

                LOGGER.info(f"[Swift] Done={len(done)}, InProg={len(in_prog)}, Elapsed={elapsed}s")

                _now_b = _dir_bytes(dl_dir)
                if _now_b != _last:
                    _last, _moved_at = _now_b, time.time()
                    _started = _started or _now_b > _base
                progress["step"] = f"Browser se download ho raha hai: {max(_now_b - _base, 0) / 1048576:.0f} MB"
                _idle = time.time() - _moved_at
                if _idle > (_DL_STALL_LIMIT if (_started or in_prog) else _DL_START_LIMIT):
                    LOGGER.warning(f"[Swift] browser download {_idle:.0f}s se ruka — chhod raha hoon")
                    break

                if len(done) >= expected and not in_prog:
                    break
                if elapsed > 5 and len(done) >= 1 and not in_prog:
                    break
                if elapsed > 1200:
                    LOGGER.warning("[Swift] Download timeout (1200s)!")
                    break

                time.sleep(2)  # was 5s — faster polling, less idle wait

            result["files"] = list(dict.fromkeys(fast_downloaded_files + _get_done_files(dl_dir)))
            if progress.get("original_only"):          # browser se aayi file pe bhi asli quality likho
                result["files"] = [_label_original(f) for f in result["files"] if os.path.isfile(f)]

    except Exception as e:
        result["error"] = str(e)
        LOGGER.error(f"[Swift] Error: {e}")
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if hung.is_set() and not result["files"]:
            result["error"] = f"Page scan {_SCAN_HARD_LIMIT}s mein poora nahi hua — dobara check hoga"
        _kill_driver_tree(driver)
        # /toono se aaya (rti-style) driver ka disposable profile dir bhi saaf karo
        _pd = getattr(driver, "_suhani_profile_dir", None) if driver else None
        if _pd:
            shutil.rmtree(_pd, ignore_errors=True)

    return result


# ─────────────────────────────────────────────
#  Single file upload — returns sent Message object (for reorder)
# ─────────────────────────────────────────────
# ── Stagger trigger point ──────────────────────────────────────────────────
# Pehle yahan 90% try kiya gaya tha (soch ke ki 50% pe agli file start hone
# se bandwidth split hota hai) — lekin us case mein queue ki LAST file
# (sabse badi, kyunki chhoti-pehle order hai) khud hi 93%+ pe slow ho rahi
# thi, jahan koi "agli file" hai hi nahi jo bandwidth share kare. Matlab
# stagger overlap wahan bug nahi tha — asli wajah host/network ka apna
# burst→sustained bandwidth cap tha (software se fix nahi hota).
# User ke kehne par wapas 0.50 (original) pe rakha — thumbnail/message
# conflict ke liye yeh already proven-safe value hai. Real speed ke liye
# levers upar VideoEncoder/__init__.py (uvloop) aur telegram.py
# (max_concurrent_transmissions) mein lagaye hain.
_STAGGER_AT = 0.50

# ── FAST MODE: saari qualities EK SAATH upload (log channel pe), delivery ORDER mein ──
# PARALLEL_UPLOAD=0 env dene par purana staggered (50%) tareeka wapas aa jata hai.
_PARALLEL_UPLOAD = os.getenv("PARALLEL_UPLOAD", "1") != "0"
_GATE_WAIT_MAX = 40 * 60   # deadlock-safety: itne der se zyada kisi ka wait nahi


class _OrderedGate:
    """
    Traffic-signal: qualities hamesha 360p -> 480p -> 720p -> 1080p order mein
    destination (channel / bot chat) tak pahunchengi, chahe upload kisi bhi
    order mein khatam ho.
      * 720p pehle upload ho gaya  -> wo log channel pe ruka rahega
      * 360p aaya                  -> pehle 360p, phir turant 720p deliver
    """

    def __init__(self, qualities):
        self._order = sorted(set(qualities), key=lambda q: QUALITY_ORDER.get(q, 99))
        self._events = {q: asyncio.Event() for q in self._order}

    def ensure(self, quality):
        """Gate mein jo quality nahi thi (naam mismatch) use jod do."""
        if quality not in self._events:
            self._events[quality] = asyncio.Event()
            self._order = sorted(self._events, key=lambda q: QUALITY_ORDER.get(q, 99))

    async def wait_turn(self, quality):
        for lower in self._order:
            if lower == quality:
                break
            try:
                await asyncio.wait_for(self._events[lower].wait(), _GATE_WAIT_MAX)
            except asyncio.TimeoutError:
                LOGGER.warning(f"[Swift] Gate timeout waiting for {lower} before {quality}")

    def done(self, quality):
        ev = self._events.get(quality)
        if ev:
            ev.set()


# ── TURBO UPLOAD ────────────────────────────────────────────────────────
# Ab yeh engine utils/turbo_upload.py mein hai (saari uploads ke liye ek shared window,
# fair-share, session pool, host-aware). Neeche ke _UP_* / _FAST_* sirf compatibility ke liye.
# Koi bhi error aaye to automatic original pyrogram upload pe fallback.
from .. import profile as _prof
_UP_SESSIONS = max(1, _prof.UPLOAD_SESSIONS)
_UP_WORKERS = max(1, _prof.UPLOAD_WORKERS)
_FAST_UPLOAD = os.getenv("FAST_UPLOAD", "1") != "0"
_FAST_MIN = 10 * 1024 * 1024
_FAST_MAX = 1900 * 1024 * 1024


async def _fast_save_file(uc, path, progress=None, progress_args=()):
    """Purana per-file sessions x workers uploader hata diya — ab saari uploads ek hi shared
    engine (utils/turbo_upload.py) se jaati hain jo global window + fair-share se chalta hai.
    (Yeh shim sirf purane callers ke liye hai; Client.save_file already turbo-patched hai.)"""
    from ..utils.turbo_upload import turbo_save_file
    return await turbo_save_file(uc, path, progress, progress_args)


async def _prewarm_all_custompics(user_id: int):
    """Swift page load / download ke dauran saari custom pics background me cache kar lo
    (pehli file ka 4s thumbnail-intezaar khatam)."""
    try:
        ids = []
        for uid in set(list(owner) + list(sudo_users) + [user_id]):
            try:
                pics = await db.get_all_custompics(uid) or {}
                ids.extend(pics.values())
                th = await db.get_thumbnail(uid)
                if th:
                    ids.append(th)
            except Exception:
                continue
        seen = []
        for fid in ids:
            if fid in seen:
                continue
            seen.append(fid)
            if len(seen) > 8:
                break
            t0 = time.time()
            await _warm_custom_thumb(fid)
            LOGGER.info(f"[Swift] custompic prewarm {len(seen)} {time.time() - t0:.1f}s")
    except Exception as e:
        LOGGER.warning(f"[Swift] custompic prewarm skipped: {e!r}")


async def _preconnect_uploaders(user_id: int, n: int = 3):
    """
    EK shared uploader-client (user session) download chalte-chalte connect karo.
    Same session se 3 alag clients ek saath banane par Telegram connect reject
    kar deta tha (720p/1080p bot-fallback + serial wait me fas jate the).
    Ek client, n files ek saath: concurrency n*8 => har file ko poori speed.
    Returns [uc] ya [].
    """
    t0 = time.time()
    try:
        uc = await asyncio.wait_for(
            _make_uploader_client(user_id, max_transmissions=8), timeout=40)
    except Exception as e:
        LOGGER.warning(f"[Swift] shared uploader connect failed: {e!r}")
        return []
    LOGGER.info(f"[Swift] shared uploader: {'OK' if uc else 'NO SESSION'} {time.time() - t0:.1f}s")
    return [uc] if uc else []


async def _close_uploaders(ucs):
    for uc in ucs or []:
        if uc:
            try:
                await uc.disconnect()
            except Exception:
                pass


_THUMB_LOCK = asyncio.Lock()
_THUMB_CACHE: dict = {}   # file_id -> local path
_THUMB_CACHE_DIR = os.path.join(download_dir, "_thumbcache")   # episode khatam hone par bhi bacha rahe


def _delete_later(m, delay: float = 12.0):
    """Error/status message `delay` sec baad chupchap delete (fail hone par bhi upload nahi rukta)."""
    async def _go():
        try:
            await asyncio.sleep(delay)
            await m.delete()
        except Exception:
            pass
    try:
        asyncio.ensure_future(_go())
    except Exception:
        pass


async def _swift_dl_media(fid, path):
    return await app.download_media(fid, file_name=path)


async def _get_custom_thumb(file_id: str, dest_path: str):
    """
    Custom pic ko EK baar download karo (disk pe stable cache), baaki saari qualities uski
    local copy lein. Cache hit = koi lock/network nahi => 360p/720p/1080p ek saath bhi
    thumbnail error nahi aata (pehle: global lock + upload ke time download_media => AUTH_BYTES_INVALID).
    Returns apni alag copy ka path (dest_path ki directory mein) ya None.
    """
    from ..utils.thumb_source import fetch_custom_thumb
    dest_dir = os.path.dirname(dest_path) or "."
    return await fetch_custom_thumb(file_id, dest_dir, _swift_dl_media)


async def _warm_custom_thumb(file_id: str):
    from ..utils.thumb_source import warm_custom_thumb
    return await warm_custom_thumb(file_id, _swift_dl_media)


async def _send_cover_photo(path):
    """Auto-thumb ko log channel pe photo bhejke uska file_id (cover) lo."""
    sent = await app.send_photo(log, photo=path)
    return sent.photo.file_id


async def _prefetch_thumb_for(dest_path: str, user_id: int, dl_dir: str):
    """Download chal raha ho tab hi anime ka poster + band + cover file_id taiyar kar do
    (agar user ka custom thumb/custompic nahi hai). Upload ke time wait zero."""
    try:
        fname = os.path.basename(dest_path)
        if await get_custompic_for_file(user_id, fname) or await db.get_thumbnail(user_id):
            return
        band_text = await get_community_tag(user_id)
        prefetch_thumb(dest_path, dl_dir, band_text, cover_sender=_send_cover_photo)
    except Exception as e:
        LOGGER.debug(f"[Swift] thumb prefetch skipped: {e!r}")


def _nb_edit(msg, text):
    """Status edit ko upload ke raaste se hata do: network round-trip / FloodWait ka wait nahi,
    aur edit fail ho to bhi upload nahi rukta."""
    async def _go():
        try:
            await msg.edit(text)
        except Exception:
            pass
    try:
        asyncio.ensure_future(_go())
    except Exception:
        pass


async def _drop_uc_task(t):
    """Cancel/error par parallel bana uploader client leak na ho (refcount release)."""
    if t is None:
        return
    try:
        u = await asyncio.wait_for(t, timeout=45)
        if u:
            await u.disconnect()
    except BaseException:
        pass


async def _upload_one_file(client, message, msg, filepath: str, dl_dir: str, encode: bool,
                           on_half: asyncio.Event = None, skip_forward: bool = False,
                           uploader_client=None, label_prefix: str = "",
                           gate: "_OrderedGate" = None, brand_tracks: bool = False):
    """
    Ek file upload karo.
    Returns: (success: bool, sent_message: Message | None, quality: str)
    sent_message = Telegram pe jo actual video message gaya (reorder ke liye chahiye)
    on_half: asyncio.Event — jab upload _STAGGER_AT (default 50%) ho tab fire karo
             (next file ko signal karne ke liye — naam 'on_half' legacy hai, ab
             asal mein "on threshold" hai, poore bandwidth-sharing window ko
             chhota karne ke liye)
    label_prefix: status messages ke upar dikhne wala prefix (e.g. "Ep 5" RTI flow ke liye) — optional
    """
    fname_orig = os.path.basename(filepath)
    quality = _quality_from(fname_orig)
    gate_q = quality   # gate isi (rename se pehle wali) quality se bana hai
    size_mb = os.path.getsize(filepath) / (1024 * 1024)
    prefix = f"🎬 **{label_prefix}**\n" if label_prefix else ""

    filepath = await _auto_rename(filepath, dl_dir, user_id=message.from_user.id, brand_tracks=brand_tracks)
    fname = os.path.basename(filepath)
    quality = _quality_from(fname)

    _nb_edit(msg,
        f"{prefix}📤 **Uploading `{quality}`...**\n"
        f"📁 `{fname}`\n"
        f"💾 `{size_mb:.1f} MB`"
    )

    try:
        if encode:
            from ..utils.helper import handle_encode
            await msg.edit(f"{prefix}⚙️ **Encoding `{quality}`...**")
            await handle_encode(filepath, message, msg)
            return True, None, quality

        c_time = time.time()
        user_id = message.from_user.id
        _t_prep = time.time()

        # ── SPEED: sab prep EK SAATH (pehle ek ke baad ek: ffprobe x2, thumb, cover upload,
        #    genre lookup, phir client connect). Ab: probe | thumb+cover | caption | connect ──
        probe_task = asyncio.ensure_future(probe_media_async(filepath))
        uc_task = None if uploader_client is not None else asyncio.ensure_future(
            _make_uploader_client(user_id))

        async def _thumb_and_cover():
            fname_for_thumb = os.path.basename(filepath)
            # Pehle keyword-based custompic dhundo, phir default thumbnail fallback
            custompic_id = await get_custompic_for_file(user_id, fname_for_thumb)
            custom_thumb_id = custompic_id if custompic_id else await db.get_thumbnail(user_id)
            if custompic_id:
                LOGGER.info(f"[Swift] Using custompic for '{fname_for_thumb}'")

            thumb = None
            custom_thumb_used = False

            if custom_thumb_id:
                try:
                    import random
                    unique_id = f"{int(time.time())}_{random.randint(1000,9999)}"
                    thumb_dir = os.path.join(dl_dir, "thumbs")
                    os.makedirs(thumb_dir, exist_ok=True)
                    thumb_path = os.path.join(thumb_dir, f"thumb_{unique_id}.jpg")

                    downloaded = await _get_custom_thumb(custom_thumb_id, thumb_path)
                    actual_path = downloaded if downloaded else thumb_path

                    if actual_path and actual_path.endswith(".temp"):
                        renamed = actual_path.replace(".temp", ".jpg")
                        try:
                            os.rename(actual_path, renamed)
                            actual_path = renamed
                        except Exception:
                            pass

                    if actual_path and os.path.isfile(actual_path) and os.path.getsize(actual_path) > 0:
                        thumb = actual_path
                        custom_thumb_used = True
                        LOGGER.info(f"[Swift] Custom thumb ready: {actual_path}")
                    else:
                        LOGGER.warning(f"[Swift] Custom thumb not found, using auto-thumb")
                except Exception as e:
                    LOGGER.warning(f"[Swift] Thumb download error: {e}, using auto-thumb")

            if not thumb:
                band_text = await get_community_tag(user_id)
                thumb = await get_tmdb_thumbnail(filepath, dl_dir, band_text=band_text)
                if not thumb:
                    _pr = await probe_task
                    _dur = _pr.get("duration") or 0
                    thumb = await get_thumbnail_async(filepath, dl_dir, _dur / 4 if _dur else 0,
                                                      band_text=band_text)
                custom_thumb_used = False

            # Custom thumb (custompic keyword ya default /setpic) pe koi band NAHI
            # lagta — user ne khud jo pic set ki hai wahi as-is use hoti hai.
            #
            # Cover (high-quality video-player background) DONO cases mein lagna
            # chahiye — Telegram ka `thumb=` ~320px tak compress ho jaata hai, isliye
            # `cover` alag se full-resolution photo ke roop mein bhejte hain.
            cover = None
            if custom_thumb_id and custom_thumb_used:
                cover = custom_thumb_id
            elif thumb and os.path.isfile(thumb):
                # Same poster (hash) pe Telegram pe dobara send_photo nahi — cached file_id
                cover = await cached_cover_id(thumb, _send_cover_photo)
                if cover is None:
                    LOGGER.warning("[Swift] Auto-thumb cover upload failed")
            return thumb, custom_thumb_used, cover

        async def _build_caption():
            # ── GLOBAL caption style (/caption_style) ──
            # Yahi asli channel-post caption hai (/Rtic, RTI auto-monitor, /bot_upload).
            style_id = caption_style.get_current_style_id()
            if style_id == caption_style.DEFAULT_STYLE_ID:
                return f"<b>{fname}</b>"
            try:
                _channel = await get_community_tag(user_id, all_names=True)
                cap_data = get_caption_data(None, filepath, channel=_channel)
                cap_data["quality"] = quality  # is file ki exact quality (already known)
                cap_data["genres"] = await caption_style.lookup_genres(cap_data["anime_name"])
                return caption_style.render_caption_html(style_id, cap_data)
            except Exception as e:
                LOGGER.warning(f"[CaptionStyle] Swift styled caption failed, fallback to default: {e}")
                return f"<b>{fname}</b>"

        try:
            (thumb, custom_thumb_used, cover), probe, caption = await asyncio.gather(
                _thumb_and_cover(), probe_task, _build_caption())
        except Exception:
            await _drop_uc_task(uc_task)
            raise

        duration = int(probe.get("duration") or 0)
        width = probe.get("width") or 1280
        height = probe.get("height") or 720

        disk_fname = os.path.basename(filepath)

        # uploader_client=None hoga staggered flow mein — har file ka fresh uc
        # (ab shared client: connect parallel ho chuka, yahan sirf result lena hai)
        _t_conn = time.time()
        uc = uploader_client if uploader_client is not None else await uc_task
        LOGGER.info(f"[Swift] {quality}: prep {_t_conn - _t_prep:.1f}s "
                    f"(probe+thumb+cover+caption parallel), uploader wait {time.time() - _t_conn:.1f}s")
        sent_msg = None

        # ── ORDERED RELEASE (parallel upload, ordered post) ──
        # File ke bytes sab qualities ke EK SAATH upload hote hain. Lekin message
        # "send" hone se theek pehle (jab file 100% upload ho chuki) apni baari ka
        # wait hota hai: 360p -> 480p -> 720p -> 1080p. Send normal tareeke se
        # seedha target chat mein hota hai => cover/thumb bilkul pehle jaisa lagta hai.
        _reg_key = None
        if uc is not None:
            _reg = getattr(uc, "_gate_reg", None)
            if _reg is None:
                _reg = {}
                uc._gate_reg = _reg
                _orig_save = uc.save_file

                async def _save_then_wait(path, *a, **kw):
                    ent = _reg.get(path) if isinstance(path, str) else None
                    res = None   # turbo + fallback Client.save_file ke andar hi hai (utils/turbo_upload.py)
                    if res is None:
                        res = await _orig_save(path, *a, **kw)
                    if ent and ent[0] is not None:
                        _g, _q, _m, _pf, _ql = ent
                        try:   # FIX: late "80%" progress-edit is text ko overwrite na kare
                            from ..utils.display_progress import finish_progress_msg as _fpm
                            await _fpm(_m, delete=False, text=f"{_pf}⏳ **`{_ql}` upload ho gaya — order ka wait...**")
                        except Exception:
                            pass
                        await _g.wait_turn(_q)
                    return res

                uc.save_file = _save_then_wait
            _reg_key = str(filepath)
            _reg[_reg_key] = (gate, gate_q, msg, prefix, quality)
        if gate is not None and uc is None:
            if True:
                # user-session nahi (bot fallback) => parallel possible nahi, order bachao
                await gate.wait_turn(gate_q)

        # ── Staggered upload ke liye custom progress wrapper ──
        # on_half event tab fire hoga jab yeh file _STAGGER_AT (50%) upload ho
        # jaaye — isse next file ka upload shuru hoga (thumbnail conflict fix)
        _half_fired = False

        async def _progress_with_half(current, total, ud_type, prog_msg, start):
            nonlocal _half_fired
            from ..utils.display_progress import progress_for_pyrogram
            # Normal progress update
            async def _safe_prog():
                try:
                    await progress_for_pyrogram(current, total, ud_type, prog_msg, start)
                except Exception:
                    pass
            asyncio.ensure_future(_safe_prog())   # await nahi — edit/FloodWait upload ko block na kare
            # threshold check — sirf ek baar fire karo
            if not _half_fired and on_half and total > 0 and current >= total * _STAGGER_AT:
                _half_fired = True
                on_half.set()

        try:
            sent_msg = await upload_video(
                message, msg, filepath, caption,
                c_time, thumb, duration, width, height,
                file_name=disk_fname,
                cover=cover,
                uploader_client=uc,
                progress=_progress_with_half,
                progress_args=("📤 Uploading...", msg, c_time),
                skip_forward=skip_forward,
            )
        finally:
            if _reg_key is not None:
                try:
                    uc._gate_reg.pop(_reg_key, None)
                except Exception:
                    pass
            if gate is not None:
                gate.done(gate_q)   # message send ho chuka (ya fail) — agli quality chale
            # Upload complete hone pe bhi event fire karo
            # (agar file bahut chhoti ho aur 50% progress callback nahi aaya)
            if on_half and not _half_fired:
                on_half.set()
            # Per-file fresh uc — yahan disconnect karo
            if uc and uploader_client is None:
                try:
                    await uc.disconnect()
                except Exception:
                    pass

        # Auto-thumb ya custom thumb ki apni per-file copy (cthumb_*) — upload ke baad hata do (master safe rehta hai)
        if thumb and os.path.isfile(thumb) and (
                not custom_thumb_used or os.path.basename(thumb).startswith("cthumb_")):
            try:
                os.remove(thumb)
            except Exception:
                pass

        return True, sent_msg, quality

    except Exception as e:
        LOGGER.error(f"[Swift] Upload error ({quality}): {e}")
        if gate:
            gate.done(gate_q)   # fail hone par bhi baaki qualities atke nahi
        # Error message thodi der dikhao, phir khud delete (chat mein error ka kachra nahi bachta)
        if job_ctl.CURRENT.get() is not None:
            try:
                await msg.edit(f"⚠️ Upload failed `{quality}`: `{str(e)[:120]}`")
            except Exception:
                pass
            _delete_later(msg)
        else:
            try:
                _em = await message.reply(f"⚠️ Upload failed `{fname}`: `{e}`")
                _delete_later(_em)
            except Exception:
                pass
        return False, None, quality


# ─────────────────────────────────────────────
#  Reorder helper — galat order ko sahi karo
# ─────────────────────────────────────────────
async def _reorder_if_needed(client, message, uploaded_results: list):
    """
    uploaded_results = [(quality, sent_message), ...]  — jis order mein upload hua

    1. Check karo — kya order already sahi hai? (360p → 480p → 720p → 1080p)
    2. Agar sahi → kuch nahi karo
    3. Agar galat → sahi order mein forward karo → purane messages delete karo
    """
    # Sirf woh entries lo jahan sent_message actually mila
    valid = [(q, m) for q, m in uploaded_results if m is not None]
    if len(valid) <= 1:
        return  # 1 ya 0 files — reorder ka koi matlab nahi

    # Current order
    current_qualities = [q for q, _ in valid]

    # Expected order — QUALITY_ORDER ke hisab se sort
    expected_qualities = sorted(current_qualities, key=lambda q: QUALITY_ORDER.get(q, 99))

    if current_qualities == expected_qualities:
        LOGGER.info(f"[Swift] Order already correct: {' → '.join(current_qualities)}")
        return  # Sab theek hai, kuch karna nahi

    LOGGER.info(f"[Swift] Reorder needed! Got: {current_qualities} → Want: {expected_qualities}")

    # Quality → message mapping
    q_to_msg = {q: m for q, m in valid}

    # Sahi order mein forward karo
    chat_id = message.chat.id
    forwarded = []
    for q in expected_qualities:
        old_msg = q_to_msg.get(q)
        if not old_msg:
            continue
        try:
            # copy_message = same chat mein bhejo (forward without "Forwarded from" tag)
            new_msg = await client.copy_message(
                chat_id=chat_id,
                from_chat_id=chat_id,
                message_id=old_msg.id,
            )
            forwarded.append(new_msg)
            LOGGER.info(f"[Swift] Reordered: {q} → new msg_id={new_msg.id}")
            await asyncio.sleep(0.3)  # was 1s — flood control enough at 0.3s
        except Exception as e:
            LOGGER.warning(f"[Swift] Forward failed for {q}: {e}")

    if not forwarded:
        LOGGER.warning("[Swift] Reorder: no messages forwarded, skipping delete")
        return

    # Purane messages delete karo
    for q, old_msg in valid:
        try:
            await client.delete_messages(chat_id=chat_id, message_ids=old_msg.id)
            LOGGER.info(f"[Swift] Deleted old msg: {q} id={old_msg.id}")
            await asyncio.sleep(0.5)
        except Exception as e:
            LOGGER.warning(f"[Swift] Delete failed for {q} id={old_msg.id}: {e}")

    reordered_str = " → ".join(expected_qualities)
    try:
        await message.reply(
            f"🔀 **Reordered!**\n\n"
            f"✅ Sahi order: `{reordered_str}`\n"
            f"🗑️ Purane {len(valid)} messages delete kar diye"
        )
    except Exception:
        pass


# ─────────────────────────────────────────────
#  Core command logic
# ─────────────────────────────────────────────
async def _pipeline_run(client, message, msg, prefix, swift_url, dl_dir, episode_label,
                        fast, driver, progress, prog_task, pre_task,
                        fb_page=None, fb_ep=None):
    """
    PIPELINE MODE: har quality download hote hi turant upload shuru.
      * 360p pehle download hua  -> uska upload start (720p/1080p ka wait nahi)
      * 720p/1080p ka download khatam hote hi unka upload bhi start
      * Delivery order phir bhi 360p -> 720p -> 1080p (OrderedGate)
    """
    loop = asyncio.get_event_loop()
    file_q: asyncio.Queue = asyncio.Queue()

    def _on_file(path, quality):           # download thread se aata hai
        loop.call_soon_threadsafe(file_q.put_nowait, (path, quality))

    scrape_fut = loop.run_in_executor(
        None,
        functools.partial(
            _scrape_and_download, swift_url, dl_dir, None, None,
            fast=fast, reuse_driver=driver, progress=progress, on_file=_on_file,
        ),
    )

    tasks: dict = {}                       # path -> asyncio.Task
    state = {"gate": None, "ucs": None}

    async def _prepare():
        if state["ucs"] is None:
            ucs = []
            if pre_task is not None:
                try:
                    ucs = [u for u in await asyncio.wait_for(pre_task, timeout=45) if u]
                except Exception as e:
                    LOGGER.warning(f"[Swift] preconnect wait failed: {e!r}")
            state["ucs"] = ucs
            _jb2 = job_ctl.CURRENT.get()
            if _jb2 is not None and ucs:
                _jb2.cleanups.append(functools.partial(_close_uploaders, ucs))
        if state["gate"] is None:
            expected = list(progress.get("expected") or [])
            if len(expected) > 1:
                state["gate"] = _OrderedGate(expected)
                LOGGER.info(f"[Swift] Pipeline upload ON, expected={expected}")

    async def _one_upload(path):
        q = _quality_from(os.path.basename(path))
        gate = state["gate"]
        if gate is not None:
            gate.ensure(q)
        try:
            dm = await _new_status(message, f"{prefix}📤 **Uploading `{q}`...**", q)
        except Exception:
            dm = msg
        try:
            success, sent_msg, quality = await _upload_one_file(
                client, message, dm, path, dl_dir, False,
                on_half=asyncio.Event(),
                uploader_client=(state["ucs"][0] if (gate is not None and state["ucs"]) else None),
                label_prefix=episode_label,
                gate=gate,
            )
        finally:
            if gate is not None:
                gate.done(q)
        try:
            from ..utils.display_progress import finish_progress_msg as _fpm
            if success and sent_msg:
                await _fpm(dm)
            else:
                await _fpm(dm, delete=False, text=f"❌ Upload failed: `{quality}`")
        except Exception:
            pass
        return success, sent_msg, quality

    started_q = set()

    async def _start(path):
        if progress.get("original_only"):
            if started_q:
                return                  # ek hi file hai — dobara nahi
            path = _label_original(path)
        _sq = _quality_from(os.path.basename(path))
        if path in tasks or _sq in started_q:
            return          # same quality dobara upload nahi (rename ke baad naya naam aata hai)
        started_q.add(_sq)
        await _prepare()
        LOGGER.info(f"[Swift] ▶ upload start (download baaki ho sakta hai): {os.path.basename(path)}")
        tasks[path] = job_ctl.track_task(asyncio.ensure_future(_one_upload(path)))

    # ── MIRROR FALLBACK: Swift pe 1080p nahi (360p/720p aa gaye) to RTI page ke Mega/HubCloud/
    #    WatchNow/DLBeta mein se sabse tez se 1080p (fail pe agla) — rti_fallback.py ──
    _fb_on, _fb_qs, _rtifb = False, (), None
    if fb_page and fb_ep:
        try:
            from . import rti_fallback as _rtifb
            if _rtifb.enabled():
                _fb_qs, _fb_on = tuple(_rtifb.fallback_qualities()), True
        except Exception as _fe:
            LOGGER.warning(f"[Swift] rti_fallback load fail: {_fe!r}")
    fb_tasks: dict = {}

    def _fb_missing_on_swift() -> list:
        if not _fb_on or progress.get("original_only"):
            return []
        want = [q for q in _fb_qs if q not in started_q and q not in fb_tasks]
        if not want:
            return []
        exp = progress.get("expected")
        if exp:
            return [q for q in want if q not in exp]
        if scrape_fut.done():
            try:
                _r = scrape_fut.result() or {}
            except BaseException:
                return []
            if _r.get("files") or _r.get("qualities"):
                return [q for q in want if q not in (_r.get("qualities") or [])]
        return []

    async def _fb_run(_q):
        try:
            _fp = await _rtifb.fetch_missing(
                fb_page, fb_ep, _q, dl_dir, prog=progress,
                note=lambda t: LOGGER.info(f"[Swift] Ep {fb_ep} {t}"))
        except asyncio.CancelledError:
            raise
        except Exception as _fe2:
            LOGGER.error(f"[Swift] mirror fallback {_q} error: {_fe2!r}")
            return None
        if _fp:
            await _start(_fp)
        return _fp

    def _fb_kick():
        for _q in _fb_missing_on_swift():
            LOGGER.info(f"[Swift] Ep {fb_ep}: {_q} Swift pe nahi — mirror fallback shuru")
            fb_tasks[_q] = job_ctl.track_task(asyncio.ensure_future(_fb_run(_q)))

    def _fb_pending() -> bool:
        return any(not t.done() for t in fb_tasks.values())

    # ── pump: jaise-jaise files ready hon, upload start karo ──
    while True:
        _fb_kick()
        if scrape_fut.done() and file_q.empty() and not _fb_pending():
            break
        try:
            path, _q = await asyncio.wait_for(file_q.get(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
        await _start(path)

    result = await scrape_fut
    prog_task.cancel()
    try:
        await prog_task
    except asyncio.CancelledError:
        pass

    # Jo file callback se miss ho gayi (safety) — ab start karo
    for f in _sort_by_size(result.get("files", [])):
        await _start(f)

    gate = state["gate"]
    if gate is not None:
        # Jo quality kabhi aayi hi nahi (download fail) — uske peeche wale na atkein
        for q in list(gate._order):
            if q not in started_q:
                gate.done(q)

    if not tasks:
        await _close_uploaders(state["ucs"])
        if pre_task is not None and state["ucs"] is None:
            try:
                await _close_uploaders([u for u in await asyncio.wait_for(pre_task, timeout=45) if u])
            except Exception:
                pass
        if result["error"]:
            await msg.edit(
                f"{prefix}❌ **Failed!**\n\n"
                f"Error: `{result['error']}`\n\n"
                f"Railway logs mein `[Swift]` lines check karo."
            )
        else:
            await msg.edit(f"{prefix}❌ **Koi file download nahi hui!**")
        shutil.rmtree(dl_dir, ignore_errors=True)
        return

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    await _close_uploaders(state["ucs"])

    uploaded_results = []
    for r in results:
        if isinstance(r, Exception):
            LOGGER.error(f"[Swift] Upload task exception: {r}")
            continue
        success, sent_msg, quality = r
        if success:
            uploaded_results.append((quality, sent_msg))

    await _reorder_if_needed(client, message, uploaded_results)

    expected_order = sorted([q for q, _ in uploaded_results], key=lambda q: QUALITY_ORDER.get(q, 99))
    await msg.edit(
        f"{prefix}🎉 **Complete!**\n\n"
        f"✅ Uploaded : `{len(uploaded_results)}/{len(tasks)}`\n"
        f"📊 `{' → '.join(expected_order) or 'N/A'}`"
    )
    shutil.rmtree(dl_dir, ignore_errors=True)
    return uploaded_results


async def _run_swift(client, message, swift_url: str, encode: bool, quality_filter: str = None,
                      episode_label: str = None, show_url: bool = True,
                      fast: bool = False, driver=None,
                      fb_page: str = None, fb_ep: int = None):
    """
    episode_label: status messages ke upar dikhne wala label (e.g. "Ep 5") — optional,
                   RTI flow (/rti, /rtic) se pass hota hai taaki pata chale kaunsa
                   episode download/upload ho raha hai.
    show_url: False hone pe swift_url kahin bhi user-facing message mein nahi dikhega
              (sirf status — downloading/uploading/quality/episode). /rti, /rtic isse
              False rakhte hain; /swift, /swiftencode mein normal True rehta hai.
    fast / driver: sirf /toono use karta hai — fast scan + already-khula Chrome reuse +
              live speed dikhane wala progress. Default (False/None) = purana behaviour.
    """
    session_id = str(int(time.time()))
    dl_dir = os.path.join(download_dir, f"swift_{session_id}")
    os.makedirs(dl_dir, exist_ok=True)

    prefix = f"🎬 **{episode_label}**\n\n" if episode_label else ""
    filter_text = f" | Filter: `{quality_filter}`" if quality_filter else ""

    _job = job_ctl.CURRENT.get()
    if _job is not None:
        _job.dirs.add(dl_dir)
        msg = _job.slot("dl", order=10, label="download")
        await msg.edit(f"{prefix}🔍 **Fetching...**\nPage open ho raha hai (360p ka wait, max 20s)")
    elif show_url:
        msg = await message.reply(
            f"{prefix}🔗 **Swift Downloader v7**\n\n"
            f"🌐 `{swift_url}`{filter_text}\n\n"
            f"🔍 Page open ho raha hai... 360p button ka wait karega (max 20s scan)"
        )
    else:
        msg = await message.reply(
            f"{prefix}🔍 **Fetching...**{filter_text}\n\n"
            f"Page open ho raha hai... 360p button ka wait karega (max 20s scan)"
        )

    loop = asyncio.get_event_loop()

    progress = {"phase": "scan", "dls": {}}
    if _job is not None:
        progress["cancel"] = _job.cancel_ev
        progress["job"] = _job
        _job.progresses.append(progress)

    async def _progress_updater():
        start = time.time()
        last_bytes, last_t = 0, start
        _prefetched = False
        while True:
            if not _prefetched:
                for _d in list(progress.get("dls", {}).values()):
                    try:
                        _dest = _d.get_dest()
                    except Exception:
                        _dest = None
                    if _dest:
                        _prefetched = True
                        asyncio.ensure_future(
                            _prefetch_thumb_for(_dest, message.from_user.id, dl_dir))
                        break
            done = _get_done_files(dl_dir)
            in_prog = _in_progress(dl_dir)
            elapsed = int(time.time() - start)
            disk_bytes = sum(
                os.path.getsize(f) for f in glob.glob(os.path.join(dl_dir, "*"))
                if os.path.isfile(f)
            )
            if not fast:
                total_mb = disk_bytes / (1024 * 1024)
                text = (
                    f"{prefix}⬇️ **Downloading...**\n\n"
                    f"✅ Complete : `{len(done)}`\n"
                    f"📥 In Progress : `{len(in_prog)}`\n"
                    f"💾 Downloaded : `{total_mb:.1f} MB`\n"
                    f"⏱️ Elapsed : `{elapsed}s`"
                )
            elif progress.get("phase") == "scan":
                text = (
                    f"{prefix}🔍 **Link scan ho raha hai...**\n\n"
                    f"Download links ka wait (max 20s)\n"
                    f"⏱️ Elapsed : `{elapsed}s`"
                )
            else:
                dls = list(progress.get("dls", {}).values())
                live_bytes, fin = 0, 0
                for d in dls:
                    try:
                        live_bytes += int(d.get_dl_size())
                        if d.isFinished():
                            fin += 1
                    except Exception:
                        pass
                total_bytes = max(disk_bytes, live_bytes)
                now = time.time()
                dt = max(now - last_t, 0.001)
                speed = max(total_bytes - last_bytes, 0) / dt / (1024 * 1024)
                last_bytes, last_t = total_bytes, now
                n_total = len(dls) or (len(done) + len(in_prog))
                n_done = fin if dls else len(done)
                text = (
                    f"{prefix}⬇️ **Downloading...**\n\n"
                    f"✅ Complete : `{n_done}`\n"
                    f"📥 In Progress : `{max(n_total - n_done, 0)}`\n"
                    f"💾 Downloaded : `{total_bytes / (1024 * 1024):.1f} MB`\n"
                    f"🚀 Speed : `{speed:.1f} MB/s`\n"
                    f"⏱️ Elapsed : `{elapsed}s`"
                )
            try:
                await msg.edit(text)
            except Exception:
                pass
            await asyncio.sleep(4 if fast else 5)

    prog_task = asyncio.create_task(_progress_updater())
    if _job is not None:
        _job.tasks.add(prog_task)
    _pre_task = None
    asyncio.ensure_future(_prewarm_all_custompics(message.from_user.id))
    if _PARALLEL_UPLOAD and not encode:
        try:
            _pre_task = asyncio.ensure_future(_preconnect_uploaders(message.from_user.id, 3))
            if _job is not None:
                _job.cleanups.append(functools.partial(_drop_pre_task, _pre_task))
        except Exception:
            _pre_task = None
    if _PARALLEL_UPLOAD and not encode and not quality_filter:
        return await _pipeline_run(
            client, message, msg, prefix, swift_url, dl_dir, episode_label,
            fast, driver, progress, prog_task, _pre_task,
            fb_page=fb_page, fb_ep=fb_ep,
        )

    async def _drop_pre():
        """Early-return par preconnected clients band karo (leak nahi)."""
        if _pre_task is not None:
            try:
                await _close_uploaders([u for u in await asyncio.wait_for(_pre_task, timeout=45) if u])
            except Exception:
                pass

    result = await loop.run_in_executor(
        None,
        functools.partial(
            _scrape_and_download, swift_url, dl_dir, None, quality_filter,
            fast=fast, reuse_driver=driver, progress=progress,
        ),
    )
    prog_task.cancel()
    try:
        await prog_task
    except asyncio.CancelledError:
        pass

    # Quality filter (jaise 1080p) Swift page pe nahi mili -> RTI mirrors (Mega/HubCloud/WatchNow/DLBeta)
    if (fb_page and fb_ep and quality_filter and result.get("quality_missing") and not result["files"]):
        try:
            from . import rti_fallback as _rtifb
            if _rtifb.enabled() and quality_filter.lower() in _rtifb.fallback_qualities():
                await msg.edit(f"{prefix}🔁 **{quality_filter} Swift pe nahi** — mirror servers se try ho raha hai...")
                _fp = await _rtifb.fetch_missing(fb_page, fb_ep, quality_filter.lower(), dl_dir, prog=progress)
                if _fp:
                    result = {"files": [_fp], "qualities": [quality_filter.lower()], "error": None}
        except Exception as _fe:
            LOGGER.error(f"[Swift] mirror fallback ({quality_filter}) error: {_fe!r}")

    if result["error"] and not result["files"]:
        await _drop_pre()
        await msg.edit(
            f"{prefix}❌ **Failed!**\n\n"
            f"Error: `{result['error']}`\n\n"
            f"Railway logs mein `[Swift]` lines check karo."
        )
        return

    files = result["files"]
    if not files:
        await _drop_pre()
        await msg.edit(f"{prefix}❌ **Koi file download nahi hui!**")
        return

    # Size ke hisab se sort — chhoti pehle
    files = _sort_by_size(files)

    if quality_filter:
        filtered = [f for f in files if _quality_from(os.path.basename(f)) == quality_filter.lower()]
        if not filtered:
            await _drop_pre()
            available = [_quality_from(os.path.basename(f)) for f in files]
            await msg.edit(
                f"{prefix}❌ **`{quality_filter}` nahi mili!**\n\n"
                f"📦 Available: `{' | '.join(available)}`\n\n"
                f"Sahi quality likhke dobara try karo."
            )
            try:
                import shutil
                shutil.rmtree(dl_dir, ignore_errors=True)
            except Exception:
                pass
            return
        files = filtered

    qualities_list = ' → '.join(_quality_from(os.path.basename(f)) for f in files)
    await msg.edit(
        f"{prefix}✅ **{len(files)} file(s) mili!**\n\n"
        f"📊 `{qualities_list}`\n\n"
        f"📤 Upload ho raha hai..."
    )

    # ── Staggered Upload: File N+1 tab start ho jab File N _STAGGER_AT (50%) reach kare ──
    # Isse thumbnail conflict solve hota hai (parallel uploads mein ek pe thumb nahi lagta)
    # Chain: file[0] → 90% → file[1] start → 90% → file[2] start → ...
    # (pehle yeh 50% tha — poori doosri half bandwidth-shared, slow rehta tha;
    # ab sirf aakhri ~10% mein overlap hota hai)

    # ── PREWARM: custom pic(s) EK baar, sequentially, upload shuru hone se PEHLE ──
    # (3 files ek saath download karein to AUTH_BYTES_INVALID + lamba intezaar hota tha)
    if _PARALLEL_UPLOAD and not encode and len(files) > 1:
        try:
            await msg.edit(f"{prefix}🖼 **Thumbnail ready ho raha hai...**")
            _uid = message.from_user.id
            _seen = set()
            for fp in files:
                _cp = await get_custompic_for_file(_uid, os.path.basename(fp))
                _cp = _cp if _cp else await db.get_thumbnail(_uid)
                if _cp and _cp not in _seen:
                    _seen.add(_cp)
                    _tp = os.path.join(dl_dir, "thumbs", f"warm_{len(_seen)}.jpg")
                    os.makedirs(os.path.dirname(_tp), exist_ok=True)
                    _t0 = time.time()
                    await _warm_custom_thumb(_cp)
                    LOGGER.info(f"[Swift] thumb prewarm {time.time() - _t0:.1f}s")
        except Exception as _e:
            LOGGER.warning(f"[Swift] thumb prewarm skipped: {_e}")

    # Download ke dauran jo connections bane the wo lo
    _ucs = []
    if _pre_task is not None:
        try:
            _ucs = [u for u in await asyncio.wait_for(_pre_task, timeout=45) if u]
        except Exception as _e:
            LOGGER.warning(f"[Swift] preconnect wait failed: {_e!r}")
            _ucs = []

    # Har file ke liye ek status message banao
    _dummy_msgs = {}
    for fp in files:
        q = _quality_from(os.path.basename(fp))
        try:
            dm = await _new_status(message, f"{prefix}📤 **Uploading `{q}`...**", q)
            _dummy_msgs[fp] = dm
        except Exception:
            _dummy_msgs[fp] = msg  # fallback

    # Events chain — file[i] ka event fire hoga jab uska upload 50% ho
    # file[i+1] is event ka wait karega shuru hone se pehle
    _half_events = [asyncio.Event() for _ in files]

    # FAST MODE: sab ek saath upload (log channel), delivery quality-order mein
    _gate = None
    if _PARALLEL_UPLOAD and not encode and len(files) > 1:
        _gate = _OrderedGate([_quality_from(os.path.basename(f)) for f in files])
        LOGGER.info(f"[Swift] Parallel upload ON: {len(files)} files")

    async def _upload_task_staggered(filepath, idx):
        """
        idx = 0  → immediately start
        idx = 1  → wait for files[0] to reach _STAGGER_AT (50%)
        idx = 2  → wait for files[1] to reach _STAGGER_AT (50%)
        etc.

        Har file ka APNA fresh uc — OLD (fast) approach.
        Staggered chain ensure karti hai ki ek time pe sirf ek file actively
        upload ho rahi hai, isliye socket conflict nahi hoga.
        Alag uc = full bandwidth per file (shared uc bottleneck tha).
        """
        # Apni turn ka wait karo (pichli file _STAGGER_AT / 50% tak pahunche)
        if idx > 0 and _gate is None:
            await _half_events[idx - 1].wait()
        elif _gate is not None and idx > 0:
            # Sab EK SAATH chalte hain; bas har ek 1.5s peeche shuru hota hai taaki
            # Telegram ke auth-export calls aapas mein na takrayein (AUTH_BYTES_INVALID)
            await asyncio.sleep(0.3 * idx)

        um = _dummy_msgs.get(filepath, msg)
        _gq = _quality_from(os.path.basename(filepath))
        # uploader_client=None → _upload_one_file ke andar fresh uc banega
        try:
            success, sent_msg, quality = await _upload_one_file(
                client, message, um, filepath, dl_dir, encode,
                on_half=_half_events[idx],
                uploader_client=(_ucs[0] if (_gate is not None and _ucs) else None),
                label_prefix=episode_label,
                gate=_gate,
            )
        finally:
            if _gate:
                _gate.done(_gq)
        # sent_msg milne ke baad delete — user ko stuck na lage
        try:
            from ..utils.display_progress import finish_progress_msg as _fpm
            if success and sent_msg:
                await _fpm(um)
            else:
                await _fpm(um, delete=False, text=f"❌ Upload failed: `{quality}`")
        except Exception:
            pass
        return success, sent_msg, quality

    results = await asyncio.gather(
        *[job_ctl.track_task(asyncio.ensure_future(_upload_task_staggered(fp, i)))
          for i, fp in enumerate(files)],
        return_exceptions=True
    )

    await _close_uploaders(_ucs)   # preconnected clients band

    # Results parse karo
    uploaded_results = []  # [(quality, sent_message), ...]
    uploaded_count = 0
    for r in results:
        if isinstance(r, Exception):
            LOGGER.error(f"[Swift] Upload task exception: {r}")
            continue
        success, sent_msg, quality = r
        if success:
            uploaded_count += 1
            uploaded_results.append((quality, sent_msg))

    # ── Reorder check — agar order galat tha toh fix karo ──
    await _reorder_if_needed(client, message, uploaded_results)

    # Final summary — sirf ek clean message
    expected_order = sorted(
        [q for q, _ in uploaded_results],
        key=lambda q: QUALITY_ORDER.get(q, 99)
    )
    await msg.edit(
        f"{prefix}🎉 **Complete!**\n\n"
        f"✅ Uploaded : `{uploaded_count}/{len(files)}`\n"
        f"📊 `{' → '.join(expected_order) or 'N/A'}`"
    )

    try:
        import shutil
        shutil.rmtree(dl_dir, ignore_errors=True)
    except Exception:
        pass

    # Caller (RTI channel-upload forward jaisa) ko pata chale kya-kya
    # upload hua — [(quality, sent_message), ...]
    return uploaded_results


# ─────────────────────────────────────────────
#  Commands
# ─────────────────────────────────────────────
@Client.on_message(filters.command(["swift", "swiftdl"]))
async def swift_command(client: Client, message: Message):
    c = await check_chat(message, chat="Sudo")
    if not c:
        return
    if not SELENIUM_OK:
        await message.reply("❌ Selenium install nahi hai!\n`pip install selenium`\n`apt-get install -y chromium chromium-driver`")
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].strip():
        await message.reply(
            "⚠️ **Usage:**\n"
            "`/swift <url>` — sabhi qualities\n"
            "`/swift <url> 1080p` — sirf 1080p\n"
            "`/swift <url> 720p` — sirf 720p\n"
            "`/swift <url> 480p` — sirf 480p"
        )
        return

    swift_url = parts[1].strip()

    # Optional quality filter: 360p / 480p / 720p / 1080p / 2160p
    quality_filter = None
    if len(parts) >= 3:
        candidate = parts[2].strip().lower()
        if re.match(r"^\d{3,4}p$", candidate):
            quality_filter = candidate

    # Ek hi card message + ❌ Cancel button
    await job_ctl.run_with_card(
        message, "Swift",
        lambda: _run_swift(client, message, swift_url, encode=False, quality_filter=quality_filter),
        quota_count=1,
    )


@Client.on_message(filters.command("swiftencode"))
async def swift_encode_command(client: Client, message: Message):
    c = await check_chat(message, chat="Sudo")
    if not c:
        return
    if not SELENIUM_OK:
        await message.reply("❌ Selenium install nahi hai!")
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].strip():
        await message.reply("⚠️ Usage:\n`/swiftencode https://argon.razorshell.space/downlead/XXXXXXXX/`\n`/swiftencode <url> 1080p` — sirf 1080p encode")
        return

    swift_url = parts[1].strip()
    quality_filter = None
    if len(parts) >= 3:
        candidate = parts[2].strip().lower()
        if re.match(r"^\d{3,4}p$", candidate):
            quality_filter = candidate

    await _run_swift(client, message, swift_url, encode=True, quality_filter=quality_filter)
