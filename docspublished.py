#!/usr/bin/env python3
"""
docspublished.py — fetch council Minutes PDFs from Docs Published.

From July 2026 Northern Beaches Council publishes its meeting papers on
https://docspublished.com.au/northernbeaches instead of InfoCouncil.
That site is a JavaScript app: the meeting list only appears once the page
has run, and the minutes open in an embedded PDF viewer, so plain `requests`
can't see either.  This module drives headless Chrome (Selenium), which
PythonAnywhere provides, to:

  1. load the meeting list,
  2. for each meeting newer than `since`, expand its row and press "Minutes",
  3. capture the PDF the viewer downloads (from Chrome's network log).

If a run can't find the PDFs, it writes docspublished_debug.log with every
network response it saw, so the fix can be targeted.

Run on its own to test:
    python docspublished.py              # list meetings + fetch new minutes
    python docspublished.py --list       # only list meetings, no downloads
"""

import base64
import json
import logging
import re
import sys
import time
from datetime import date
from pathlib import Path

import requests

import config

log = logging.getLogger(__name__)

_TITLE_RE = re.compile(r"Council Meeting\s*-\s*\w+day\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

DEBUG_LOG = Path("docspublished_debug.log")

# Real minutes are hundreds of KB. The PDF viewer fetches files in small
# ranges, so anything this small is only the first chunk, not the document.
MIN_PDF_BYTES = 20_000


def _valid_pdf(data: bytes | None) -> bool:
    if not data or len(data) < MIN_PDF_BYTES or data[:4] != b"%PDF":
        return False
    try:
        import fitz
        with fitz.open(stream=data, filetype="pdf") as doc:
            return doc.page_count > 0
    except Exception:
        return False


def _iso(date_text: str) -> str | None:
    """'21 July 2026' → '2026-07-21'."""
    m = re.match(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", date_text.strip())
    if not m:
        return None
    month = _MONTHS.get(m.group(2).lower()[:3])
    if not month:
        return None
    return f"{int(m.group(3)):04d}-{month:02d}-{int(m.group(1)):02d}"


def _make_driver():
    from selenium import webdriver

    opts = webdriver.ChromeOptions()
    for arg in (
        "--no-sandbox",
        "--headless",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--window-size=1440,1000",
        # Keep the PDF viewer's iframe in the same process so its network
        # requests show up in the performance log.
        "--disable-site-isolation-trials",
        "--disable-features=IsolateOrigins,site-per-process",
    ):
        opts.add_argument(arg)
    opts.add_argument(f"--user-agent={config.REQUEST_HEADERS['User-Agent']}")
    opts.set_capability("goog:loggingPrefs", {"performance": "ALL"})
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(90)
    try:
        driver.execute_cdp_cmd("Network.enable", {"maxTotalBufferSize": 200_000_000,
                                                  "maxResourceBufferSize": 100_000_000})
    except Exception:
        pass
    return driver


def _perf_events(driver) -> list[dict]:
    """Drain Chrome's performance log and return the decoded messages."""
    out = []
    try:
        for entry in driver.get_log("performance"):
            try:
                out.append(json.loads(entry["message"])["message"])
            except (KeyError, ValueError):
                continue
    except Exception as exc:
        log.debug("performance log unavailable — %s", exc)
    return out


def _wait_for_rows(driver, timeout: int = 60) -> list[str]:
    """Wait until the meeting table has rendered; return the meeting titles."""
    from selenium.webdriver.common.by import By

    deadline = time.time() + timeout
    while time.time() < deadline:
        cells = driver.find_elements(By.XPATH, "//tbody/tr/td[1]")
        titles = [c.text.strip() for c in cells if "Council Meeting" in c.text]
        if titles:
            return titles
        time.sleep(1)
    return []


def _click(driver, element) -> None:
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
    driver.execute_script("arguments[0].click();", element)


def _find_minutes_button(driver, title: str, timeout: int = 15):
    """After a row is expanded, find its 'Minutes' button (None if not published)."""
    from selenium.webdriver.common.by import By

    xpaths = [
        f'//*[self::button or self::a][normalize-space(@aria-label)="Open Minutes for {title}"]',
        f'//tbody/tr[td[normalize-space(.)="{title}"]]/following-sibling::tr[1]'
        f'//*[self::button or self::a][normalize-space(.)="Minutes"]',
    ]
    deadline = time.time() + timeout
    while time.time() < deadline:
        for xp in xpaths:
            found = driver.find_elements(By.XPATH, xp)
            if found:
                return found[0]
        time.sleep(0.5)
    return None


def _close_viewer(driver) -> None:
    """Close the PDF viewer overlay so the table is clickable again."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys

    try:
        driver.switch_to.default_content()
        for xp in ('//*[@aria-label="Close" or @title="Close"]',
                   '//button[contains(@class,"close")]'):
            for el in driver.find_elements(By.XPATH, xp):
                if el.is_displayed():
                    _click(driver, el)
                    time.sleep(1)
                    return
        driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        time.sleep(1)
    except Exception:
        pass


def _looks_like_pdf(resp: dict) -> bool:
    mime = (resp.get("mimeType") or "").lower()
    url = resp.get("url") or ""
    headers = {k.lower(): str(v).lower() for k, v in (resp.get("headers") or {}).items()}
    return ("pdf" in mime
            or "pdf" in headers.get("content-type", "")
            or bool(re.search(r"\.pdf(\?|$)", url, re.I))
            or ".pdf" in headers.get("content-disposition", ""))


def _capture_pdf(driver, timeout: int = 90) -> tuple[bytes | None, str | None, list[dict]]:
    """
    Watch the network log after pressing 'Minutes' until a PDF response has
    finished loading.  Returns (pdf_bytes, url, all_responses_seen).
    """
    seen: list[dict] = []
    candidates: dict[str, str] = {}      # requestId → url
    finished: set[str] = set()
    deadline = time.time() + timeout

    while time.time() < deadline:
        for ev in _perf_events(driver):
            method, params = ev.get("method"), ev.get("params", {})
            if method == "Network.responseReceived":
                resp = params.get("response", {})
                seen.append({"url": resp.get("url"), "mime": resp.get("mimeType"),
                             "status": resp.get("status")})
                if _looks_like_pdf(resp):
                    candidates[params["requestId"]] = resp.get("url")
            elif method == "Network.loadingFinished":
                finished.add(params.get("requestId"))

        for rid, url in list(candidates.items()):
            if rid not in finished and not (url and url.startswith("http")):
                continue
            # 1) Download the whole file ourselves, with the browser's cookies.
            #    (The viewer only asks for pieces of it at a time.)
            if url and url.startswith("http"):
                try:
                    s = requests.Session()
                    s.headers.update(config.REQUEST_HEADERS)
                    for c in driver.get_cookies():
                        s.cookies.set(c["name"], c["value"], domain=c.get("domain"))
                    r = s.get(url, timeout=120, headers={"Referer": config.DOCSPUBLISHED_URL})
                    seen.append({"url": url, "mime": r.headers.get("Content-Type"),
                                 "status": f"download {r.status_code}, {len(r.content)} bytes"})
                    if r.ok and _valid_pdf(r.content):
                        return r.content, url, seen
                except requests.RequestException as exc:
                    seen.append({"url": url, "mime": None, "status": f"download failed: {exc}"})
            # 2) Otherwise take the body straight from Chrome, if it's complete.
            if rid in finished:
                try:
                    body = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": rid})
                    data = (base64.b64decode(body["body"]) if body.get("base64Encoded")
                            else body["body"].encode("latin-1"))
                    if _valid_pdf(data):
                        return data, url, seen
                except Exception as exc:
                    log.debug("getResponseBody failed for %s — %s", url, exc)
            candidates.pop(rid, None)
        time.sleep(1)

    return None, None, seen


def _write_debug(lines: list[str]) -> None:
    try:
        DEBUG_LOG.write_text("\n".join(lines), encoding="utf-8")
        log.warning("Wrote %s — share it if minutes still aren't coming through", DEBUG_LOG)
    except OSError:
        pass


def fetch_minutes(since: str, dest_dir: Path, list_only: bool = False) -> list[dict]:
    """
    Return [{"date": 'YYYY-MM-DD', "meeting_type": str, "url": str, "path": Path}, ...]
    for every meeting on Docs Published dated after `since` ('YYYY-MM-DD') whose
    minutes are published.  PDFs are saved into dest_dir.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    debug: list[str] = []

    driver = _make_driver()
    try:
        driver.get(config.DOCSPUBLISHED_URL)
        titles = _wait_for_rows(driver)
        log.info("Docs Published: %d meetings listed", len(titles))
        if not titles:
            debug.append("No meeting rows found. Page text:\n" +
                         driver.find_element("tag name", "body").text[:3000])
            _write_debug(debug)
            return results

        wanted = []
        for title in titles:
            m = _TITLE_RE.search(title)
            iso = _iso(m.group(1)) if m else None
            if iso and iso > since:
                kind = ("Extraordinary Council Meeting" if title.lower().startswith("extraordinary")
                        else "Ordinary Council Meeting")
                wanted.append((iso, kind, title))
        wanted.sort()
        log.info("Docs Published: %d meeting(s) newer than %s", len(wanted), since)
        if list_only:
            for iso, kind, title in wanted:
                print(iso, kind, "|", title)
            return results

        from selenium.webdriver.common.by import By

        for iso, kind, title in wanted:
            local = dest_dir / f"OC_{iso}_{'EXT' if kind.startswith('Extra') else 'ORD'}_MIN.pdf"
            if local.exists() and _valid_pdf(local.read_bytes()):
                results.append({"date": iso, "meeting_type": kind,
                                "url": config.DOCSPUBLISHED_URL, "path": local})
                continue

            rows = driver.find_elements(By.XPATH, f'//tbody/tr[td[normalize-space(.)="{title}"]]')
            if not rows:
                log.warning("%s: row not found", title)
                continue
            _click(driver, rows[0])
            button = _find_minutes_button(driver, title)
            if not button:
                log.info("%s: no minutes published yet", title)
                _click(driver, rows[0])          # collapse again
                continue

            _perf_events(driver)                 # clear the log before the click
            _click(driver, button)
            data, url, seen = _capture_pdf(driver)
            if data:
                local.write_bytes(data)
                log.info("%s: saved minutes (%d KB) from %s", iso, len(data) // 1024, url)
                results.append({"date": iso, "meeting_type": kind,
                                "url": url or config.DOCSPUBLISHED_URL, "path": local})
            else:
                if local.exists():
                    local.unlink()
                log.warning("%s: couldn't capture the minutes PDF", title)
                debug.append(f"== {title}: no PDF captured. Responses seen:")
                debug.extend(f"  {s.get('status')} {s.get('mime')} {s.get('url')}" for s in seen)
            _close_viewer(driver)
            time.sleep(1)
    finally:
        driver.quit()

    if debug:
        _write_debug(debug)
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s  %(levelname)-8s  %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    # Everything from the switch-over date onward.
    since = (date.fromisoformat(config.DOCSPUBLISHED_FROM).toordinal() - 1)
    found = fetch_minutes(date.fromordinal(since).isoformat(), Path(config.PDF_DIR),
                          list_only="--list" in sys.argv)
    for f in found:
        print(f["date"], f["meeting_type"], f["path"])
