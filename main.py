import os
import time
import re
import threading
import http.server
import socketserver
import logging
import asyncio
import tempfile
import shutil
import subprocess
import gc
from dataclasses import dataclass
from typing import Optional, Tuple, List, Set

from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes
from selenium import webdriver
from selenium.common.exceptions import SessionNotCreatedException, WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


class HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def run_dummy_server():
    port = int(os.environ.get("PORT", 8080))
    with ReusableTCPServer(("", port), HealthHandler) as httpd:
        logger.info(f"Health Check active on Port {port}")
        httpd.serve_forever()


def _cleanup_path(path: Optional[str]):
    if not path:
        return
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception as e:
        logger.info("Temp Chrome profile cleanup skipped for %s: %s", path, e)


def _cleanup_orphan_browsers():
    """Best-effort cleanup for Chrome/ChromeDriver processes left by crashed sessions."""
    patterns = ["chromedriver", "chromium", "chrome --headless", "chrome_crashpad"]
    for pattern in patterns:
        try:
            subprocess.run(["pkill", "-f", pattern], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except FileNotFoundError:
            return
        except Exception as e:
            logger.info("Browser process cleanup skipped for pattern %s: %s", pattern, e)


def build_chrome_driver():
    profile_dir = tempfile.mkdtemp(prefix="chrome-profile-")
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-setuid-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-sync")
    options.add_argument("--disable-default-apps")
    options.add_argument("--disable-translate")
    options.add_argument("--metrics-recording-only")
    options.add_argument("--mute-audio")
    options.add_argument("--no-first-run")
    options.add_argument("--no-default-browser-check")
    options.add_argument("--disable-features=Translate,BackForwardCache,MediaRouter")
    options.add_argument("--window-size=1280,720")
    options.add_argument("--lang=en-US")
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    options.page_load_strategy = "eager"
    options.binary_location = os.environ.get("CHROME_BIN", "/usr/bin/chromium")
    service = Service(os.environ.get("CHROMEDRIVER_PATH", "/usr/bin/chromedriver"))
    try:
        driver = webdriver.Chrome(service=service, options=options)
        driver._bot_profile_dir = profile_dir
        return driver
    except Exception:
        _cleanup_path(profile_dir)
        raise


def build_chrome_driver_with_retry():
    retries = int(os.environ.get("CHROME_START_RETRIES", "1"))
    last_error = None
    for attempt in range(retries + 1):
        try:
            return build_chrome_driver()
        except (SessionNotCreatedException, WebDriverException) as e:
            last_error = e
            logger.exception("Chrome/WebDriver start failed on attempt %s/%s", attempt + 1, retries + 1)
            _cleanup_orphan_browsers()
            gc.collect()
            if attempt < retries:
                time.sleep(3)
    raise last_error


PRE_CONFIRM_WAIT_SECONDS = int(os.environ.get("PRE_CONFIRM_WAIT_SECONDS", "15"))
CONFIRM_STABLE_SECONDS = int(os.environ.get("CONFIRM_STABLE_SECONDS", "4"))
AFTER_CONFIRM_MAX_WAIT_SECONDS = int(os.environ.get("AFTER_CONFIRM_MAX_WAIT_SECONDS", "90"))
UPDATE_BUTTON_WAIT_SECONDS = int(os.environ.get("UPDATE_BUTTON_WAIT_SECONDS", "90"))
FINAL_VERIFY_WAIT_SECONDS = int(os.environ.get("FINAL_VERIFY_WAIT_SECONDS", "90"))
AFTER_UPDATE_CLICK_WAIT_SECONDS = int(os.environ.get("AFTER_UPDATE_CLICK_WAIT_SECONDS", "10"))
LINK_REPEAT_COUNT = int(os.environ.get("LINK_REPEAT_COUNT", "9"))
ALLOWED_TELEGRAM_USER_IDS_RAW = os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "").strip()
CLEAN_BROWSER_PROCESSES_AFTER_EACH_RUN = os.environ.get("CLEAN_BROWSER_PROCESSES_AFTER_EACH_RUN", "1").strip().lower() not in {"0", "false", "no"}


def _parse_allowed_telegram_user_ids(raw_value: str) -> Set[int]:
    """Parse comma/space/newline separated Telegram user IDs from env."""
    allowed: Set[int] = set()
    for part in re.split(r"[,\s]+", raw_value or ""):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit():
            logger.warning("Ignoring invalid Telegram user ID in ALLOWED_TELEGRAM_USER_IDS: %r", part)
            continue
        allowed.add(int(part))
    return allowed


ALLOWED_TELEGRAM_USER_IDS = _parse_allowed_telegram_user_ids(ALLOWED_TELEGRAM_USER_IDS_RAW)

NEGATIVE_KEYWORDS = ["cancel", "back", "close", "remove", "delete", "previous"]
ERROR_KEYWORDS = [
    "expired", "session expired", "something went wrong", "unable", "authentication required",
    "payment method required", "try again", "captcha", "verification", "3d secure", "card was declined",
    "could not", "failed", "error", "problem", "requires payment method"
]
# IMPORTANT: do NOT include "return to lovable" here. That text exists inside Stripe preloaded config,
# so treating it as success causes false positives before the real update is done.
FINAL_SUCCESS_KEYWORDS = [
    "subscription has been updated",
    "your subscription has been updated",
    "successfully updated",
    "updated successfully",
    "subscription updated",
    "changes saved",
    "your changes have been saved",
    "plan has been updated",
]


@dataclass
class FoundButton:
    element: object
    text: str
    score: int


def _safe_text(v):
    return (v or "").strip().lower()


def _body_text(driver, limit=7000):
    try:
        return driver.execute_script(
            "return document.body ? document.body.innerText.slice(0, arguments[0]) : ''", limit
        ) or ""
    except Exception:
        return ""


def _save_debug(driver, prefix):
    try:
        png_path = f"/tmp/{prefix}.png"
        html_path = f"/tmp/{prefix}.html"
        driver.save_screenshot(png_path)
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        logger.info(f"Saved debug files: {png_path} and {html_path}")
    except Exception as e:
        logger.info(f"Debug save skipped: {e}")


def _button_text(el):
    parts = []
    for attr in [None, "innerText", "textContent", "value", "aria-label", "title", "data-testid", "name"]:
        try:
            if attr is None:
                parts.append(el.text)
            else:
                parts.append(el.get_attribute(attr))
        except Exception:
            pass
    return " ".join(_safe_text(x) for x in parts if x).strip()


def _dump_visible_buttons(driver, reason=""):
    try:
        data = driver.execute_script(
            """
            const els = [...document.querySelectorAll('button,a,[role="button"],input[type="submit"],input[type="button"],[data-testid]')];
            function vis(el){
              const r=el.getBoundingClientRect(); const s=getComputedStyle(el);
              return r.width>5 && r.height>5 && s.display!=='none' && s.visibility!=='hidden' && s.opacity!=='0';
            }
            function txt(el){
              return [el.innerText, el.textContent, el.value, el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-testid')]
                .filter(Boolean).join(' ').replace(/\s+/g,' ').trim();
            }
            return els.filter(vis).slice(0,80).map(el => ({
              text: txt(el).slice(0,180),
              disabled: !!(el.disabled || el.getAttribute('disabled') !== null || el.getAttribute('aria-disabled') === 'true' || el.closest('[aria-disabled="true"]') || el.closest('[disabled]')),
              tag: el.tagName,
              role: el.getAttribute('role'),
              testid: el.getAttribute('data-testid')
            }));
            """
        )
        logger.info(f"VISIBLE BUTTON DUMP {reason}: {data}")
    except Exception as e:
        logger.info(f"Button dump failed: {e}")


def _is_enabled_visible_label(driver, el, labels, exact_preferred=False):
    labels = [x.lower().strip() for x in labels]
    try:
        return bool(driver.execute_script(
            """
            const el = arguments[0];
            const labels = arguments[1].map(x => String(x).toLowerCase().trim());
            const exactPreferred = arguments[2];
            if (!el || !el.getBoundingClientRect) return false;
            const r = el.getBoundingClientRect();
            const s = window.getComputedStyle(el);
            const visible = r.width > 5 && r.height > 5 && s.display !== 'none' &&
                            s.visibility !== 'hidden' && s.opacity !== '0' && s.pointerEvents !== 'none';
            const disabled = el.disabled || el.getAttribute('disabled') !== null ||
                             el.getAttribute('aria-disabled') === 'true' ||
                             el.closest('[aria-disabled="true"]') || el.closest('[disabled]');
            const txt = [el.innerText, el.textContent, el.value, el.getAttribute('aria-label'),
                         el.getAttribute('title'), el.getAttribute('data-testid'), el.getAttribute('name')]
                         .filter(Boolean).join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
            if (!visible || disabled || !txt) return false;
            if (['cancel','back','close','remove','delete','previous'].some(n => txt.includes(n))) return false;
            if (exactPreferred) return labels.some(label => txt === label || txt.startsWith(label + ' '));
            return labels.some(label => txt === label || txt.includes(label));
            """, el, labels, exact_preferred
        ))
    except Exception:
        return False


def _find_button_by_labels(driver, labels, exact_preferred=False) -> Optional[FoundButton]:
    labels = [x.lower().strip() for x in labels]
    selector = "button, a, [role='button'], input[type='submit'], input[type='button'], [data-testid]"
    found = []
    try:
        candidates = driver.find_elements(By.CSS_SELECTOR, selector)
    except Exception:
        candidates = []
    for el in candidates:
        try:
            txt = " ".join(_button_text(el).split())
            if any(n in txt for n in NEGATIVE_KEYWORDS):
                continue
            if _is_enabled_visible_label(driver, el, labels, exact_preferred):
                score = 500 if any(txt == label for label in labels) else 250
                if "update subscription" in txt:
                    score += 100
                if txt == "confirm":
                    score += 100
                found.append(FoundButton(el, txt[:180], score))
        except Exception:
            continue
    found.sort(key=lambda x: x.score, reverse=True)
    return found[0] if found else None


def _deep_find_button_by_labels(driver, labels, exact_preferred=False):
    try:
        return driver.execute_script(
            """
            const labels = arguments[0].map(x => String(x).toLowerCase().trim());
            const exactPreferred = arguments[1];
            function visible(el) {
              if (!el || !el.getBoundingClientRect) return false;
              const r = el.getBoundingClientRect();
              const s = window.getComputedStyle(el);
              return r.width > 5 && r.height > 5 && s.display !== 'none' &&
                     s.visibility !== 'hidden' && s.opacity !== '0' && s.pointerEvents !== 'none';
            }
            function disabled(el) {
              return el.disabled || el.getAttribute('disabled') !== null ||
                     el.getAttribute('aria-disabled') === 'true' ||
                     el.closest('[aria-disabled="true"]') || el.closest('[disabled]');
            }
            function textOf(el) {
              return [el.innerText, el.textContent, el.value, el.getAttribute('aria-label'),
                      el.getAttribute('title'), el.getAttribute('data-testid'), el.getAttribute('name')]
                      .filter(Boolean).join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
            }
            function collect(root, out=[]) {
              const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
              let node = root.nodeType === Node.ELEMENT_NODE ? root : walker.nextNode();
              while (node) {
                out.push(node);
                if (node.shadowRoot) collect(node.shadowRoot, out);
                node = walker.nextNode();
              }
              return out;
            }
            const all = collect(document).filter(el => {
              const tag = el.tagName ? el.tagName.toLowerCase() : '';
              return tag === 'button' || tag === 'a' || tag === 'input' ||
                     el.getAttribute('role') === 'button' || el.getAttribute('data-testid');
            });
            const scored = [];
            for (const el of all) {
              if (!visible(el) || disabled(el)) continue;
              const txt = textOf(el);
              if (!txt || ['cancel','back','close','remove','delete','previous'].some(n => txt.includes(n))) continue;
              let score = 0;
              for (const label of labels) {
                if (txt === label) score = Math.max(score, 500);
                else if (!exactPreferred && txt.includes(label)) score = Math.max(score, 250);
                else if (exactPreferred && txt.startsWith(label + ' ')) score = Math.max(score, 300);
              }
              if (txt.includes('update subscription')) score += 100;
              if (txt === 'confirm') score += 100;
              if (score) scored.push({el, score, txt});
            }
            scored.sort((a,b) => b.score - a.score);
            return scored.length ? scored[0].el : null;
            """, labels, exact_preferred
        )
    except Exception:
        return None


def _wait_for_stable_button(driver, labels, timeout_seconds, stable_seconds, log_name, exact_preferred=False):
    deadline = time.time() + timeout_seconds
    stable_started = None
    last_label = ""
    selected = None
    while time.time() < deadline:
        driver.switch_to.default_content()
        # Stripe sometimes renders buttons below the fold.
        try:
            height = driver.execute_script("return Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)") or 2000
        except Exception:
            height = 2000
        scroll_points = [0, 350, 700, 1100, 1600, max(0, int(height) - 900)]
        for y in scroll_points:
            try:
                driver.execute_script("window.scrollTo(0, arguments[0]);", y)
                time.sleep(0.25)
            except Exception:
                pass
            item = _find_button_by_labels(driver, labels, exact_preferred=exact_preferred)
            if not item:
                js_el = _deep_find_button_by_labels(driver, labels, exact_preferred=exact_preferred)
                if js_el and _is_enabled_visible_label(driver, js_el, labels, exact_preferred=exact_preferred):
                    item = FoundButton(js_el, f"{log_name}-deep-scan", 120)
            if item:
                label, el = item.text, item.element
                if stable_started is None or label != last_label:
                    stable_started = time.time()
                    last_label = label
                    selected = el
                    logger.info(f"{log_name} visible/enabled. Waiting stable: {label!r}")
                elif time.time() - stable_started >= stable_seconds:
                    logger.info(f"{log_name} stayed enabled for {stable_seconds}s: {label!r}")
                    return selected
        # Try iframes too, but Stripe customer portal usually stays in top frame.
        try:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
            for i, frame in enumerate(frames):
                try:
                    driver.switch_to.default_content()
                    driver.switch_to.frame(frame)
                    item = _find_button_by_labels(driver, labels, exact_preferred=exact_preferred)
                    if item:
                        label, el = item.text, item.element
                        if stable_started is None or label != last_label:
                            stable_started = time.time()
                            last_label = label
                            selected = el
                            logger.info(f"Iframe #{i} {log_name} visible/enabled. Waiting stable: {label!r}")
                        elif time.time() - stable_started >= stable_seconds:
                            return selected
                except Exception:
                    continue
        finally:
            driver.switch_to.default_content()
        time.sleep(1)
    _dump_visible_buttons(driver, f"{log_name} timeout")
    return None


def _real_click(driver, el):
    try:
        driver.execute_script("arguments[0].scrollIntoView({block: 'center', inline: 'center'});", el)
        time.sleep(1.0)
    except Exception:
        pass
    # Try a human-like mouse click first.
    try:
        ActionChains(driver).move_to_element(el).pause(1.0).click(el).perform()
        return True
    except Exception as e:
        logger.info(f"ActionChains click failed, trying CDP mouse click: {e}")
    # Try raw Chrome DevTools mouse event.
    try:
        rect = driver.execute_script("const r=arguments[0].getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2};", el)
        x, y = rect["x"], rect["y"]
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        time.sleep(0.2)
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.15)
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
        return True
    except Exception as e:
        logger.info(f"CDP click failed, trying JS fallback: {e}")
    # Last fallback. This can be ignored by React if the button is not truly ready.
    try:
        driver.execute_script("arguments[0].click();", el)
        return True
    except Exception:
        return False


def _page_has_loaded_app(driver):
    try:
        state = driver.execute_script("return document.readyState")
        text = _body_text(driver, 1600)
        loading_visible = driver.execute_script("""
            const el = document.querySelector('#app-loading');
            if (!el) return false;
            const s = getComputedStyle(el);
            return s.display !== 'none' && s.visibility !== 'hidden';
        """)
        return state in ["interactive", "complete"] and len(text.strip()) > 20 and not loading_visible
    except Exception:
        return False


def _detect_error(driver) -> Optional[str]:
    body = _body_text(driver, 9000)
    lower = body.lower()
    for k in ERROR_KEYWORDS:
        if k in lower:
            return k
    return None


def _detect_final_success(driver) -> Optional[str]:
    body = _body_text(driver, 9000)
    lower = body.lower()
    for k in FINAL_SUCCESS_KEYWORDS:
        if k in lower:
            return k
    # Return to Lovable billing after Update Subscription is a reasonable final success signal.
    if "lovable.dev/settings/billing" in driver.current_url.lower():
        return "returned to lovable billing url"
    return None


def _wait_for_confirming_to_finish_or_update_page(driver) -> Tuple[str, str]:
    """After Confirm, Stripe can show Confirming..., then a second Update Subscription page.
    This function does NOT treat preloaded text like return_to_url as success.
    """
    deadline = time.time() + AFTER_CONFIRM_MAX_WAIT_SECONDS
    saw_confirming = False
    while time.time() < deadline:
        time.sleep(2)
        body = _body_text(driver, 4000)
        lower = body.lower()
        logger.info(f"Post-Confirm URL: {driver.current_url}")
        logger.info(f"Post-Confirm body preview: {body[:1200]!r}")
        if "confirming" in lower:
            saw_confirming = True
            logger.info("Detected Confirming state. Continue waiting...")
            continue
        err = _detect_error(driver)
        if err:
            _save_debug(driver, "stripe_after_confirm_error")
            return "error", f"Stripe error text detected after Confirm: {err}"
        # Look for exact second-step button BEFORE any success check.
        update_btn = _wait_for_stable_button(driver, ["update subscription"], 3, 1, "Update Subscription", exact_preferred=True)
        if update_btn:
            _save_debug(driver, "stripe_update_subscription_page_found")
            return "update_needed", "Update Subscription page/button detected"
        # Only accept true final success phrases, not generic return_url config.
        success = _detect_final_success(driver)
        if success:
            _save_debug(driver, "stripe_after_confirm_true_success")
            return "success", f"Final success detected after Confirm: {success}"
    _save_debug(driver, "stripe_after_confirm_timeout")
    return "timeout", f"Confirm clicked, saw_confirming={saw_confirming}, but Update Subscription/final success was not confirmed."


def _click_update_subscription_and_report(driver) -> Tuple[bool, str]:
    """Click Update Subscription and report success immediately.

    The current web flow does not need final success-page verification after this click.
    """
    update_btn = _wait_for_stable_button(
        driver,
        ["update subscription"],
        UPDATE_BUTTON_WAIT_SECONDS,
        CONFIRM_STABLE_SECONDS,
        "Update Subscription",
        exact_preferred=True,
    )
    if not update_btn:
        _save_debug(driver, "stripe_update_subscription_not_found")
        return False, "Update Subscription button එක හම්බුණේ නැහැ."

    _save_debug(driver, "stripe_before_update_subscription_click")
    if not _real_click(driver, update_btn):
        _save_debug(driver, "stripe_update_subscription_click_failed")
        return False, "Update Subscription button එක හම්බුණා. ඒත් click කරන්න බැරි වුණා."

    logger.info("Update Subscription clicked. Skipping final success-page verification by requirement.")
    time.sleep(AFTER_UPDATE_CLICK_WAIT_SECONDS)
    return True, "හරිගියා"


def run_stripe_clicker(target_url):
    driver = None
    try:
        if CLEAN_BROWSER_PROCESSES_AFTER_EACH_RUN:
            _cleanup_orphan_browsers()
        gc.collect()
        logger.info(f"Starting browser for URL: {target_url}")
        driver = build_chrome_driver_with_retry()
        wait = WebDriverWait(driver, 60)
        driver.get(target_url)
        wait.until(lambda d: d.execute_script("return document.readyState") in ["interactive", "complete"])

        for i in range(1, 21):
            logger.info(f"Waiting for Stripe app render {i}/20")
            if _page_has_loaded_app(driver):
                break
            time.sleep(2)

        logger.info(f"Loaded page title: {driver.title}")
        logger.info(f"Current URL: {driver.current_url}")
        logger.info(f"Body preview: {_body_text(driver, 1600)!r}")
        _dump_visible_buttons(driver, "initial")

        logger.info(f"Waiting {PRE_CONFIRM_WAIT_SECONDS}s before searching Confirm")
        time.sleep(PRE_CONFIRM_WAIT_SECONDS)

        confirm = _wait_for_stable_button(driver, ["confirm"], 90, CONFIRM_STABLE_SECONDS, "Confirm", exact_preferred=True)
        if not confirm:
            _save_debug(driver, "stripe_confirm_not_found")
            return "❌ Enabled Confirm button එක හම්බුණේ නැහැ. Logs/screenshot බලන්න."

        _save_debug(driver, "stripe_before_confirm_click")
        if not _real_click(driver, confirm):
            _save_debug(driver, "stripe_confirm_click_failed")
            return "❌ Confirm button එක හම්බුණා. ඒත් real click එක send කරන්න බැරි වුණා."

        logger.info("Confirm clicked. Waiting for Confirming -> Update Subscription step. No early success allowed.")
        state, detail = _wait_for_confirming_to_finish_or_update_page(driver)
        logger.info(f"After Confirm tracking result: {state} / {detail}")

        if state == "error":
            return f"⚠️ Confirm click පස්සේ Stripe error/auth/payment issue එකක් detect වුණා. {detail}"
        if state == "success":
            # Some flows may finish after Confirm only, but this is now a strict final-success phrase/return URL only.
            return "හරිගියා"
        if state != "update_needed":
            return f"⚠️ Confirm click වුණා. ඒත් Update Subscription page/button හෝ final success confirm වුණේ නැහැ. {detail}"

        ok, msg = _click_update_subscription_and_report(driver)
        return msg if ok else f"❌ {msg}"

    except SessionNotCreatedException:
        logger.exception("Chrome could not start")
        return "❌ Chrome browser එක start වෙන්න බැරි වුණා. Memory/resource cleanup කරලා නැවත try කරන්න."
    except WebDriverException as e:
        logger.exception("Selenium/WebDriver Error")
        msg = str(e).lower()
        if "invalid session id" in msg or "session deleted" in msg or "chrome not reachable" in msg:
            return "❌ Browser session එක close/crash වෙලා. Cleanup කරලා නැවත run කරන්න."
        return "❌ Selenium/browser error එකක් ආවා. Logs බලන්න."
    except Exception:
        logger.exception("Automation Error")
        return "❌ අනපේක්ෂිත දෝෂයක් ආවා. Logs බලන්න."
    finally:
        profile_dir = getattr(driver, "_bot_profile_dir", None) if driver else None
        if driver:
            try:
                driver.quit()
            except Exception as e:
                logger.info("driver.quit skipped/failed: %s", e)
        _cleanup_path(profile_dir)
        if CLEAN_BROWSER_PROCESSES_AFTER_EACH_RUN:
            _cleanup_orphan_browsers()
        gc.collect()


def _extract_stripe_links(text: str) -> List[str]:
    links = re.findall(r"(https?://(?:billing|checkout)\.stripe\.com/\S+)", text or "")
    cleaned = []
    for url in links:
        url = url.rstrip(")].,>")
        if url not in cleaned:
            cleaned.append(url)
    return cleaned


def _extract_round_count(text: str) -> Optional[int]:
    """Accept simple round count messages like 9, rounds 9, 9 rounds."""
    if not text:
        return None
    m = re.search(r"\b(\d{1,3})\b", text.strip())
    if not m:
        return None
    value = int(m.group(1))
    if value < 1 or value > 100:
        return None
    return value


async def _run_alternating_flow(update: Update, link1: str, link2: str, repeat_count: int):
    total = repeat_count * 2
    await update.message.reply_text(
        f"ලින්ක් 2ම ලැබුණා. දැන් 1/2 මාරුවෙන් මාරුවට {repeat_count} round process කරනවා. Total: {total}."
    )

    completed = 0
    for round_no in range(1, repeat_count + 1):
        for link_no, url in ((1, link1), (2, link2)):
            step_no = completed + 1
            await update.message.reply_text(f"{step_no}/{total} - Link {link_no}, Round {round_no} start")
            result = await asyncio.to_thread(run_stripe_clicker, url)
            completed += 1

            if result.strip() == "හරිගියා":
                await update.message.reply_text(f"{step_no}/{total} - Link {link_no}: හරිගියා")
                continue

            await update.message.reply_text(
                f"{step_no}/{total} - Link {link_no}: {result}\n\nමේ step එකේ දෝෂයක් නිසා ඉතිරි ටික නවත්තුවා."
            )
            return

    await update.message.reply_text(
        f"✅ Completed. Link 1 = {repeat_count} පාරයි, Link 2 = {repeat_count} පාරයි. හරිගියා"
    )


def _is_authorized_telegram_user(update: Update) -> bool:
    """Allow only configured Telegram user IDs when ALLOWED_TELEGRAM_USER_IDS is set."""
    if not ALLOWED_TELEGRAM_USER_IDS:
        return True
    user = update.effective_user
    return bool(user and user.id in ALLOWED_TELEGRAM_USER_IDS)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized_telegram_user(update):
        user = update.effective_user
        user_id = user.id if user else "unknown"
        logger.warning("Blocked unauthorized Telegram user_id=%s", user_id)
        if update.message:
            await update.message.reply_text("❌ මේ bot එක use කරන්න ඔබට permission නැහැ.")
        return

    text = update.message.text or ""
    links = _extract_stripe_links(text)

    if context.user_data.get("batch_running"):
        await update.message.reply_text("දැනට batch එකක් run වෙනවා. ඒක ඉවර උනාට පස්සේ අලුත් link දෙක එවන්න.")
        return

    pending_pair = context.user_data.get("pending_link_pair")
    if pending_pair:
        if links:
            await update.message.reply_text("ලින්ක් 2ම දැනට ලැබිලා තියෙන්නේ. දැන් repeat round ගණන විතරක් එවන්න. උදා: 9")
            return

        repeat_count = _extract_round_count(text)
        if repeat_count is None:
            await update.message.reply_text("repeat round ගණන number එකක් විදියට එවන්න. උදා: 9")
            return

        link1, link2 = pending_pair
        context.user_data.pop("pending_link_pair", None)
        context.user_data["batch_running"] = True
        try:
            await _run_alternating_flow(update, link1, link2, repeat_count)
        finally:
            context.user_data["batch_running"] = False
        return

    pending_link = context.user_data.get("pending_link_1")

    if len(links) >= 2:
        link1, link2 = links[0], links[1]
        context.user_data.pop("pending_link_1", None)
    elif len(links) == 1 and pending_link:
        link1, link2 = pending_link, links[0]
        context.user_data.pop("pending_link_1", None)
    elif len(links) == 1:
        context.user_data["pending_link_1"] = links[0]
        await update.message.reply_text("1 වෙනි link එක ලැබුණා. දැන් 2 වෙනි Stripe billing/checkout link එක එවන්න.")
        return
    else:
        await update.message.reply_text("Stripe billing/checkout link 2ක් එවන්න. එකක් එවුවොත් මම දෙවනි එක ඉල්ලනවා.")
        return

    context.user_data["pending_link_pair"] = (link1, link2)
    await update.message.reply_text(
        "ලින්ක් 2ම ලැබුණා. දැන් repeat round කියක් ඕනද කියලා number එකක් එවන්න. උදා: 9\n\n"
        "Round 1 = Link 1 එක පාරක් + Link 2 එක පාරක්."
    )


if __name__ == "__main__":
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is missing")
    threading.Thread(target=run_dummy_server, daemon=True).start()
    app = ApplicationBuilder().token(token).build()
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), handle_message))
    if ALLOWED_TELEGRAM_USER_IDS:
        logger.info("Telegram access control enabled for user IDs: %s", sorted(ALLOWED_TELEGRAM_USER_IDS))
    else:
        logger.warning("ALLOWED_TELEGRAM_USER_IDS is empty. Telegram access control is NOT restricted.")
    logger.info("Bot is running on Railway...")
    app.run_polling()
