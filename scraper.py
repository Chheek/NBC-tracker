#!/usr/bin/env python3
"""
scraper.py — Part 1: daily news / agenda scraper.

Visits the four Northern Beaches Council URLs, extracts article titles,
dates, and links, stores anything new in SQLite, then sends an email
digest if new items were found.

Run directly:
    python scraper.py

Or schedule via Windows Task Scheduler — see setup_task.ps1.
"""

import logging
import re
import smtplib
import sqlite3
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import NamedTuple

import requests
from bs4 import BeautifulSoup

import config
import db as database

log = logging.getLogger(__name__)

# Month abbreviation pattern used to identify meeting-date table rows on
# the infocouncil.biz ASP.NET GridView page.
_MONTH_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b", re.I
)

# Human-readable labels used in the email subject/body
SOURCE_LABELS = {
    "infocouncil":    "Council Meetings (infocouncil.biz)",
    "latest-news":    "Latest News",
    "media-releases": "Media Releases",
    "yoursay":        "Your Say Consultations",
}


# ─────────────────────────────────────────────────────────────────────────────
# Data type
# ─────────────────────────────────────────────────────────────────────────────

class Item(NamedTuple):
    """One scraped article / meeting / consultation record."""
    source: str
    title:  str
    date:   str   # raw string as found on the page
    url:    str


# ─────────────────────────────────────────────────────────────────────────────
# Site-specific scrapers
# ─────────────────────────────────────────────────────────────────────────────

def fetch_infocouncil() -> list[Item]:
    """
    Scrape https://northernbeaches.infocouncil.biz/

    The page is an ASP.NET WebForms app with a GridView table.
    Each <tr> whose first <td> contains a month name is a new meeting row.
    We de-duplicate on meeting date so one meeting → one Item regardless
    of how many document links appear in the row.
    """
    resp = requests.get(
        f"{config.INFOCOUNCIL_BASE}/",
        headers=config.REQUEST_HEADERS,
        timeout=config.REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items: list[Item] = []
    seen_dates: set[str] = set()

    for row in soup.select("table tr"):
        cells = row.find_all("td")
        if len(cells) < 2:
            continue

        # First cell typically holds the meeting date string
        date_text = cells[0].get_text(" ", strip=True)
        if not _MONTH_RE.search(date_text):
            continue   # not a meeting row (e.g. header row)
        if date_text in seen_dates:
            continue   # already emitted this meeting
        seen_dates.add(date_text)

        # Use the first link in the row as the representative URL.
        # If there is no link, construct a synthetic anchor so the DB
        # UNIQUE(source, url) constraint still works correctly.
        link_tag = row.find("a", href=True)
        if link_tag:
            href = link_tag["href"]
            if not href.startswith("http"):
                href = config.INFOCOUNCIL_BASE + "/" + href.lstrip("/")
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", date_text.lower()).strip("-")
            href = f"{config.INFOCOUNCIL_BASE}/#meeting-{slug}"

        items.append(Item(
            source="infocouncil",
            title=f"Council meeting — {date_text}",
            date=date_text,
            url=href,
        ))

    return items


def fetch_nb_page(path: str, source: str) -> list[Item]:
    """
    Generic scraper for news pages on northernbeaches.nsw.gov.au.

    Handles two layout variants found on the site:

    1. Card/article layout (/council/news/latest-news):
       Articles sit in <article> or .views-row containers with an <h2>/<h3>
       heading link and a <time> date element.

    2. Table layout (/council/news/media-releases):
       A <table class="cols-2"> where each <tr> has:
         - td.views-field-title > <a>   (title + link)
         - td.views-field-field-date-only > <time>   (date)

    Falls back to bare heading links if neither pattern matches.
    """
    url  = config.NB_BASE + path
    resp = requests.get(url, headers=config.REQUEST_HEADERS, timeout=config.REQUEST_TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items: list[Item]    = []
    seen_urls: set[str]  = set()

    def _add(a_tag, time_el) -> None:
        """Append one Item from a link tag and optional time tag."""
        title = a_tag.get_text(strip=True)
        if not title:
            return
        href = a_tag.get("href", "")
        if not href or href.startswith("#"):
            return
        if not href.startswith("http"):
            href = config.NB_BASE + href
        if href in seen_urls:
            return
        seen_urls.add(href)
        date_text = ""
        if time_el:
            date_text = time_el.get("datetime", "") or time_el.get_text(strip=True)
        items.append(Item(source=source, title=title, date=date_text, url=href))

    # ── Strategy 1: table layout (media-releases uses cols-2 table) ───────────
    table_rows = soup.select("table.cols-2 tbody tr, #media-release-list table tbody tr")
    if table_rows:
        for row in table_rows:
            a       = row.select_one("td.views-field-title a")
            time_el = row.select_one("td.views-field-field-date-only time")
            if a:
                _add(a, time_el)
        return items

    # ── Strategy 2: card/article layout (latest-news) ─────────────────────────
    containers = soup.select("article, .views-row, .node--type-news, .news-listing__item")
    if containers:
        for el in containers:
            heading = el.find(["h2", "h3", "h4"])
            a       = heading.find("a", href=True) if heading else el.find("a", href=True)
            _add(a, el.find("time")) if a else None
        return items

    # ── Strategy 3: bare heading links (layout-change safety net) ─────────────
    log.warning("%s: no known layout matched, falling back to heading links", source)
    for a in soup.select("h2 a[href], h3 a[href]"):
        _add(a, None)

    return items


def fetch_yoursay() -> list[Item]:
    """
    Scrape https://yoursay.northernbeaches.nsw.gov.au/

    The page lists consultation projects as card-style <a> elements that
    wrap an <h4> title.  A closing date or status phrase often appears in
    a child <span> or <p>.
    """
    resp = requests.get(
        f"{config.YOURSAY_BASE}/",
        headers=config.REQUEST_HEADERS,
        timeout=config.REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items: list[Item]    = []
    seen_urls: set[str]  = set()

    for card in soup.find_all("a", href=True):
        h = card.find("h4")
        if not h:
            continue   # only process cards that have an h4 title

        title = h.get_text(strip=True)
        if not title:
            continue

        href = card["href"]
        if not href.startswith("http"):
            href = config.YOURSAY_BASE + "/" + href.lstrip("/")

        if href in seen_urls:
            continue
        seen_urls.add(href)

        # Try to find a closing date or status text inside the card
        date_text = ""
        for child in card.find_all(["span", "p", "div"]):
            text = child.get_text(strip=True)
            if re.search(r"closes|updated|\d{1,2}\s+\w+\s+\d{4}", text, re.I):
                date_text = text[:120]
                break

        items.append(Item(source="yoursay", title=title, date=date_text, url=href))

    return items


# ─────────────────────────────────────────────────────────────────────────────
# Database helpers
# ─────────────────────────────────────────────────────────────────────────────

def _init_news_table(conn: sqlite3.Connection) -> None:
    """Ensure the news_items table exists (safe to call when db.init_db ran first)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS news_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            source     TEXT NOT NULL,
            title      TEXT NOT NULL,
            date       TEXT,
            url        TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            UNIQUE (source, url)
        )
    """)
    conn.commit()


def find_new(conn: sqlite3.Connection, items: list[Item]) -> list[Item]:
    """Return only items whose (source, url) pair is not yet in the database."""
    new = []
    for item in items:
        exists = conn.execute(
            "SELECT 1 FROM news_items WHERE source = ? AND url = ?",
            (item.source, item.url),
        ).fetchone()
        if not exists:
            new.append(item)
    return new


def save_items(conn: sqlite3.Connection, items: list[Item]) -> None:
    """Insert items into the DB; silently skip ones already present."""
    now = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        "INSERT OR IGNORE INTO news_items (source, title, date, url, first_seen) "
        "VALUES (?,?,?,?,?)",
        [(i.source, i.title, i.date, i.url, now) for i in items],
    )
    conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Email digest
# ─────────────────────────────────────────────────────────────────────────────

def send_alert(new_items: list[Item]) -> None:
    """
    Send a plain-text + HTML email listing all new items, grouped by source.

    Does nothing (with a warning) if EMAIL_FROM / EMAIL_PASSWORD are not set.
    Uses Gmail SMTP with STARTTLS on port 587.
    """
    if not config.EMAIL_FROM or not config.EMAIL_PASSWORD:
        log.warning(
            "Email credentials not configured — set EMAIL_FROM and "
            "EMAIL_PASSWORD in .env to enable alerts"
        )
        return

    # Group items by source so the email is easy to scan
    groups: dict[str, list[Item]] = {}
    for item in new_items:
        groups.setdefault(item.source, []).append(item)

    # ── plain-text body ───────────────────────────────────────────────────────
    plain_lines = [
        f"NB Watchdog found {len(new_items)} new item(s) "
        f"across {len(groups)} source(s).\n"
    ]
    html_sections: list[str] = []

    for source, group_items in groups.items():
        label = SOURCE_LABELS.get(source, source)
        plain_lines.append(f"── {label} ({len(group_items)}) ──")
        html_rows: list[str] = []

        for item in group_items:
            date_suffix = f" ({item.date})" if item.date else ""
            plain_lines.append(f"  • {item.title}{date_suffix}")
            plain_lines.append(f"    {item.url}")
            date_html = (
                f'<br><small style="color:#888">{item.date}</small>'
                if item.date else ""
            )
            html_rows.append(
                f'<li style="margin-bottom:8px">'
                f'<a href="{item.url}" style="color:#0066cc">{item.title}</a>'
                f"{date_html}</li>"
            )

        plain_lines.append("")
        html_sections.append(
            f'<h3 style="margin:18px 0 6px;color:#2c3e50">{label}</h3>'
            f'<ul style="margin:0;padding-left:20px">{"".join(html_rows)}</ul>'
        )

    # ── HTML body ─────────────────────────────────────────────────────────────
    html_body = (
        '<!DOCTYPE html><html><body style="font-family:sans-serif;'
        'font-size:14px;color:#333;max-width:660px;margin:0 auto">'
        f'<h2 style="color:#1a5276;border-bottom:2px solid #eee;padding-bottom:8px">'
        f'NB Watchdog — {len(new_items)} new item(s)</h2>'
        + "".join(html_sections)
        + '<p style="margin-top:28px;font-size:11px;color:#bbb">Generated by scraper.py</p>'
        "</body></html>"
    )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"NB Watchdog: {len(new_items)} new item(s)"
    msg["From"]    = config.EMAIL_FROM
    msg["To"]      = config.EMAIL_TO
    msg.attach(MIMEText("\n".join(plain_lines), "plain"))
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.login(config.EMAIL_FROM, config.EMAIL_PASSWORD)
        smtp.send_message(msg)

    log.info("Alert email sent to %s (%d item(s))", config.EMAIL_TO, len(new_items))


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

# Ordered list of (name, scraper_function) pairs
_SCRAPERS = [
    ("infocouncil",    fetch_infocouncil),
    ("latest-news",    lambda: fetch_nb_page("/council/news/latest-news", "latest-news")),
    ("media-releases", lambda: fetch_nb_page("/council/news/media-releases", "media-releases")),
    ("yoursay",        fetch_yoursay),
]


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Initialise the full schema (all tables) then open a connection
    database.init_db()
    conn = database.get_conn()

    all_items: list[Item] = []

    for name, scraper in _SCRAPERS:
        try:
            items = scraper()
            log.info("%-18s  %d item(s) scraped", name, len(items))
            all_items.extend(items)
        except requests.RequestException as exc:
            log.error("%-18s  HTTP error — %s", name, exc)
        except Exception as exc:
            log.error("%-18s  unexpected error — %s", name, exc, exc_info=True)

    new_items = find_new(conn, all_items)
    save_items(conn, all_items)
    conn.close()

    log.info("%d new item(s) found across all sources", len(new_items))

    if new_items:
        try:
            send_alert(new_items)
        except Exception as exc:
            log.error("Email send failed — %s", exc, exc_info=True)
    else:
        log.info("No new items — nothing to send")


if __name__ == "__main__":
    main()
