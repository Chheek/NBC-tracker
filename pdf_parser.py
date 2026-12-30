#!/usr/bin/env python3
"""
pdf_parser.py — Part 2: download and parse council meeting minutes PDFs.

Pipeline:
  1. Fetch the infocouncil.biz main page and collect Minutes PDF links.
  2. Download each PDF that has not already been processed.
  3. Extract text with PyMuPDF (fitz).
  4. Parse the text for:
       - RESOLUTION blocks  (number, mover, seconder, motion text, outcome)
       - Individual FOR / AGAINST / ABSENT councillor votes
       - Disclosures of interest
       - Tender award (RFT) details and contract amounts
       - Other dollar-amount spending mentions
  5. Write everything to the shared SQLite database.

Run directly:
    python pdf_parser.py

Real Northern Beaches Council minutes format (confirmed from PDFs):

  ITEM HEADER
    7.1
    MAYORAL MINUTE NO 3/2026 - VALE ROSLYN DE LUCA OAM

  RESOLUTION BLOCK
    065/26 RESOLVED                          ← NNN/YY RESOLVED
    Cr Williams / Cr Robins                  ← mover / seconder (Cr prefix)
    That the minutes of ...
    VOTING
    FOR:
    Cr Bingham, Cr Singh, Cr De Luca, Cr Giltinan, Cr Robins, Cr Dillon, Cr
    Beaugeard, Cr Harvey, Cr Hrnjak, Cr Williams, Cr Glanville, Cr Grattan and Cr Heins
    AGAINST:
    Nil
    ABSENT:
    Cr Hackman
    CARRIED

  EXCEPTION BLOCK (no individual votes)
    067/26 RESOLVED
    Cr Korzy / Cr Beaugeard
    That Council: ...
    RESOLVED BY EXCEPTION

  CONFLICT DECLARATION
    Councillor De Luca declared a not significant non-pecuniary interest in
    relation to Item 7.1 ...
"""

import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import fitz          # PyMuPDF
import requests
from bs4 import BeautifulSoup

import config
import db as database

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Compiled regex patterns — tuned to the actual Northern Beaches minutes format
# ─────────────────────────────────────────────────────────────────────────────

# Resolution start, two formats:
#   InfoCouncil (to June 2026):     "065/26 RESOLVED" or "021/26 RESOLVED - MOTION BE PUT"
#                                   (\s* handles PDFs with the space missing: "141/25RESOLVED")
#   Docs Published (from July 2026): "RESOLVED 26/141"
# Both are stored as NNN/YY (e.g. "141/26") so resolution numbers stay consistent.
_RES_START = re.compile(
    r"^(?:(?P<num>\d{3}/\d{2})\s*RESOLVED\b"
    r"|RESOLVED\s+(?P<yy>\d{2})/(?P<seq>\d{1,4})\b)",
    re.M,
)


def _res_num(m: "re.Match") -> str:
    """Return the resolution number as NNN/YY whichever format matched."""
    if m.group("num"):
        return m.group("num")
    return f"{int(m.group('seq')):03d}/{m.group('yy')}"


# The new minutes write "RESOLVED 26/159" where the old ones wrote
# "159/26 RESOLVED". The website reads the resolution number from the start of
# a tender's description in the old order, so tender descriptions are stored
# that way whichever format the minutes use.
_NEW_RES_PREFIX = re.compile(r"^RESOLVED\s+(?P<yy>\d{2})/(?P<seq>\d{1,4})\b")


def _old_style_res_prefix(text: str) -> str:
    """Turn a leading "RESOLVED 26/159" into "159/26 RESOLVED"."""
    return _NEW_RES_PREFIX.sub(
        lambda m: f"{int(m.group('seq')):03d}/{m.group('yy')} RESOLVED", text, count=1
    )


def _fix_tender_descriptions(conn) -> None:
    """Rewrite stored tender descriptions that start with the new format."""
    rows = conn.execute(
        "SELECT id, description FROM tender_awards WHERE description LIKE 'RESOLVED %'"
    ).fetchall()
    fixed = 0
    for row in rows:
        new = _old_style_res_prefix(row["description"])
        if new != row["description"]:
            conn.execute("UPDATE tender_awards SET description=? WHERE id=?", (new, row["id"]))
            fixed += 1
    if fixed:
        conn.commit()
        log.info("Fixed resolution numbers on %d tender row(s)", fixed)

# Mover / Seconder line immediately following the resolution header:
#   "Cr Williams / Cr Robins"   or   "Cr De Luca / Cr Heins"
# Names can be one or two words (De Luca, Van der Berg, etc.)
# \s*$ handles trailing spaces that PyMuPDF leaves before each newline.
_MOVER_LINE = re.compile(
    r"^Cr\s+(?P<mover>[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*)"
    r"\s*/\s*"
    r"Cr\s+(?P<seconder>[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*)\s*$",
    re.M,
)

# Motion text: one or more "That …" paragraphs before VOTING or RESOLVED BY EXCEPTION.
_THAT = re.compile(
    r"\bThat[\s:](?P<text>.+?)(?=\nVOTING\b|\nRESOLVED\s+BY\s+EXCEPTION|\nCARRIED\b|\nLOST\b)",
    re.S | re.I,
)

# The three vote subsections — each stops at the next section keyword.
_FOR_SECTION = re.compile(
    r"\bFOR:\s+(?P<names>.+?)(?=\nAGAINST:|\nABSENT:|\nCARRIED|\nLOST|\Z)",
    re.S | re.I,
)
_AGAINST_SECTION = re.compile(
    r"\bAGAINST:\s+(?P<names>.+?)(?=\nFOR:|\nABSENT:|\nCARRIED|\nLOST|\Z)",
    re.S | re.I,
)
_ABSENT_SECTION = re.compile(
    r"\bABSENT:\s+(?P<names>.+?)(?=\nFOR:|\nAGAINST:|\nCARRIED|\nLOST|\Z)",
    re.S | re.I,
)

# Outcome keywords at the end of a block
_OUTCOME = re.compile(r"\b(?P<outcome>CARRIED|LOST)\b")
_BY_EXCEPTION = re.compile(r"\bRESOLVED\s+BY\s+EXCEPTION\b", re.I)

# Item headers, two formats:
#   InfoCouncil:     "7.1" alone on a line, title on the next non-empty line
#   Docs Published:  "ITEM 9.2  MONTHLY INVESTMENT AND FINANCE REPORT - MAY 2026"
#                    (or "3.1  MINUTES OF ..."), title on the same line
_ITEM_NUM_LINE = re.compile(
    r"^(?:ITEM\s+)?(?P<num>\d+\.\d+(?:\.\d+)?)[ \t]*(?P<title>[A-Z][^\n]*)?$",
    re.M,
)

# Conflict / disclosure of interest declarations
_CONFLICT = re.compile(
    r"Councillor\s+(?P<who>[A-Z][a-zA-Z\s]+?)\s+declared\s+.{10,400}?"
    r"(?=\nCouncillor|\n\n|\Z)",
    re.S | re.I,
)

# RFT tender reference — \s* handles occasional missing spaces like "RFT2025/048"
_RFT_REF = re.compile(r"\bRFT\s*(?P<ref>\d{4}/\d+)\b", re.I)

# Awarded-to company name — two patterns cover the two common phrasings.
#
# Pattern A: company name immediately follows the trigger phrase
#   "Accept the tender of <Company> for RFT..."
#   "awarded to <Company> for the sum of..."
#   "supplier: <Company>"  /  "contractor: <Company>"
_AWARDED_TO = re.compile(
    r"(?:Accept\s+the\s+tender\s+of"
    r"|award(?:ed)?\s+(?:the\s+)?(?:contract\s+)?to"
    r"|supplier\s*:|contractor\s*:)"
    r"\s*(?P<name>[A-Z][^.\n\r]{3,80}?)(?=\s+for\s+RFT|\s+for\s+the\s+sum|\s+for\s+a\s|\s+for\s+an?\s|\.|,|\n)",
    re.I,
)

# Pattern B: company name follows "from" after an RFT reference
#   "Accept the tender [submission] received for RFT 2025/001014 – ... from <Company> for a term..."
#   Used for lease/licence tenders where the venue name appears between RFT ref and company.
_AWARDED_FROM = re.compile(
    r"Accept\s+the\s+tender\s+(?:submission\s+)?(?:received\s+)?for\s+RFT"
    r"[\s\S]{5,400}?"                       # tender ref + venue description (may span lines)
    r"\bfrom\s+(?P<name>[A-Z][^,.\n\r]{3,80}?)"
    r"(?=\s+for\s+[a-z]|\s+for\s+\$|\s+to\s+[a-z]|\.|,|\n)",
    re.I,
)

# Pattern C: panel appointment
#   "Appoint Asplundh Tree Expert (Australia) Pty. Ltd., trading as … to the panel for RFT 2022/059"
#   Allow periods (Pty. Ltd.) and commas; only newlines are excluded.
_AWARDED_PANEL = re.compile(
    r"\bAppoint\s+(?P<name>[A-Z][^\n\r]{3,120}?)\s+to\s+the\s+panel\s+for\s+RFT",
    re.I,
)

# Guard: at least one of these keywords must appear in the MOTION TEXT for it to be
# a genuine tender decision.  RFT references found only in conflict declarations,
# closed-session item lists, or minutes-confirmation blocks are excluded.
_TENDER_DECISION = re.compile(
    r"\b(?:Accept\s+the\s+tender"
    r"|award(?:ed)?\s+(?:the\s+)?(?:contract\s+)?to"
    r"|decline\s+to\s+accept\s+(?:any\s+)?(?:of\s+)?the\s+tenders?"
    r"|enter\s+into\s+(?:a\s+)?contract\s+with"
    r"|Appoint\s+[A-Z][\s\S]{3,120}?\s+to\s+the\s+panel\s+for\s+RFT"
    r"|satisfactory\s+result\s+would\s+not\s+be\s+achieved\s+by\s+inviting\s+tenders)",
    re.I | re.S,
)

# Dollar amounts: $1,234,567 / $1.2m / $500k
_AMOUNT = re.compile(
    r"\$\s*(?P<value>[\d,]+(?:\.\d+)?)\s*(?P<scale>million|m|thousand|k)?",
    re.I,
)


# ─────────────────────────────────────────────────────────────────────────────
# Step 1: discover Minutes PDF links on infocouncil.biz
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_year_links(session: requests.Session, year: str) -> list[dict]:
    """
    POST to infocouncil.biz with the given business year and collect Minutes PDF links.

    The site is an ASP.NET WebForms page. We first GET to retrieve the current
    ViewState / EventValidation tokens, then POST with the year dropdown changed.
    """
    # Fresh GET → collect all form field values at their current defaults
    resp = session.get(
        f"{config.INFOCOUNCIL_BASE}/",
        timeout=config.REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Harvest every named <input> (includes hidden ASP.NET fields)
    payload: dict[str, str] = {}
    for inp in soup.find_all("input"):
        name = inp.get("name")
        if name:
            payload[name] = inp.get("value", "")
    # Harvest <select> current values
    for sel in soup.find_all("select"):
        name = sel.get("name")
        if not name:
            continue
        selected = sel.find("option", selected=True)
        payload[name] = selected["value"] if selected else ""

    # Override: set the desired year, all months, all committees, click View
    payload["ddlYear"]      = year
    payload["ddlMonth"]     = "0"   # 0 = All Months
    payload["ddlCommittee"] = "0"   # 0 = All Committees
    payload["btnView"]      = "View"

    resp2 = session.post(
        f"{config.INFOCOUNCIL_BASE}/",
        data=payload,
        timeout=config.REQUEST_TIMEOUT,
    )
    resp2.raise_for_status()
    soup2 = BeautifulSoup(resp2.text, "html.parser")

    results: list[dict] = []
    seen_dates: set[str] = set()

    for row in soup2.select("table tr"):
        cells = row.find_all("td")
        if not cells:
            continue
        date_text = cells[0].get_text(" ", strip=True)
        if not re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b",
                         date_text, re.I):
            continue
        if date_text in seen_dates:
            continue
        seen_dates.add(date_text)

        min_links: list[dict] = []
        for a in row.find_all("a", href=True):
            href = a["href"]
            if "RedirectToDoc" not in href:
                continue
            hu = href.upper()
            if "_MIN_" not in hu and "MIN" not in hu:
                continue
            if "_AGN_" in hu:
                continue
            full_url  = urljoin(config.INFOCOUNCIL_BASE + "/", href)
            link_text = a.get_text(strip=True).upper()
            min_links.append({"url": full_url, "text": link_text, "date": date_text})

        if not min_links:
            continue
        pdf_link = next((l for l in min_links if "PDF" in l["text"]), min_links[0])
        results.append({"url": pdf_link["url"], "date": pdf_link["date"]})

    return results


def get_minutes_pdf_links(months_back: int = 12) -> list[dict]:
    """
    Return Minutes PDF links for all meetings within the last *months_back* months.

    Fetches both the current and prior business year so a 12-month window that
    spans a year boundary is always fully covered.

    Returns [{"url": ..., "date": ...}, ...] sorted newest-first.
    """
    from datetime import date, timedelta

    cutoff = date.today() - timedelta(days=months_back * 31)   # approximate lower bound

    # Determine which calendar years to query (current year + prior year)
    current_year = date.today().year
    years_to_fetch = [str(current_year), str(current_year - 1)]

    session = requests.Session()
    session.headers.update(config.REQUEST_HEADERS)

    all_links: list[dict] = []
    for year in years_to_fetch:
        try:
            links = _fetch_year_links(session, year)
            log.info("Year %s: found %d meetings", year, len(links))
            all_links.extend(links)
        except Exception as exc:
            log.error("Failed to fetch year %s — %s", year, exc)

    # Filter to the requested date window
    filtered: list[dict] = []
    for link in all_links:
        iso = _parse_iso_date(link["date"])
        try:
            meeting_date = date.fromisoformat(iso)
            if meeting_date >= cutoff:
                filtered.append(link)
        except ValueError:
            # Unparseable date — include it anyway and let the parser handle it
            filtered.append(link)

    # Sort newest-first, deduplicate by URL
    seen_urls: set[str] = set()
    unique: list[dict] = []
    for link in sorted(filtered, key=lambda l: l["date"], reverse=True):
        if link["url"] not in seen_urls:
            seen_urls.add(link["url"])
            unique.append(link)

    log.info("Found %d Minutes PDFs within the past %d months", len(unique), months_back)
    return unique


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: download a PDF
# ─────────────────────────────────────────────────────────────────────────────

def download_pdf(url: str, dest_dir: Path) -> Path | None:
    """Download a PDF to dest_dir; skip if already present. Returns local Path or None."""
    dest_dir.mkdir(parents=True, exist_ok=True)

    raw_name = url.split("=")[-1].replace("/", "_").replace("\\", "_")
    if not raw_name.lower().endswith(".pdf"):
        raw_name += ".pdf"
    dest = dest_dir / raw_name

    if dest.exists():
        log.debug("Already downloaded: %s", dest.name)
        return dest

    try:
        resp = requests.get(url, headers=config.REQUEST_HEADERS, timeout=60)
        resp.raise_for_status()
    except requests.RequestException as exc:
        log.error("Failed to download %s — %s", url, exc)
        return None

    content_type = resp.headers.get("Content-Type", "")
    if "pdf" not in content_type.lower() and not resp.content[:4] == b"%PDF":
        log.warning(
            "URL %s did not return a PDF (Content-Type: %s) — skipping",
            url, content_type,
        )
        return None

    dest.write_bytes(resp.content)
    log.info("Downloaded %s (%d KB)", dest.name, len(resp.content) // 1024)
    return dest


# ─────────────────────────────────────────────────────────────────────────────
# Step 3: extract text from PDF
# ─────────────────────────────────────────────────────────────────────────────

def extract_text(pdf_path: Path) -> str:
    """Extract all text from a PDF using PyMuPDF. Pages joined with form-feed."""
    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        log.error("Cannot open PDF %s — %s", pdf_path.name, exc)
        return ""

    pages = [page.get_text("text") for page in doc]
    doc.close()
    full_text = "\x0c".join(pages)

    if not full_text.strip():
        log.warning("%s appears to be a scanned image (no text layer)", pdf_path.name)
    return full_text


# ─────────────────────────────────────────────────────────────────────────────
# Step 4a: text normalisation helpers
# ─────────────────────────────────────────────────────────────────────────────

# Running page headers inserted by PyMuPDF when text flows across page breaks.
# Example: "MINUTES OF NORTHERN BEACHES COUNCIL MEETING - 17 MARCH 2026 10 of 23"
# Docs Published (from July 2026) uses
# "MINUTES OF THE NORTHERN BEACHES COUNCIL MEETING - 21 JULY 2026" with the
# page number on its own line.
_PAGE_HEADER = re.compile(
    r"MINUTES OF (?:THE )?NORTHERN BEACHES COUNCIL MEETING\s*[-–]\s*"
    r"\d{1,2}\s+\w+\s+\d{4}(?:\s+\d+\s+of\s+\d+)?",
    re.I,
)


def _normalise(text: str) -> str:
    """Collapse horizontal whitespace and strip page-header artifacts; preserve newlines."""
    text = _PAGE_HEADER.sub(" ", text)
    return re.sub(r"[^\S\n\x0c]+", " ", text)


def _parse_cr_name_list(raw: str) -> list[tuple[str, str | None]]:
    """
    Parse a comma/and-separated list of "Cr Lastname" entries.

    Returns [(clean_name, vote_override_or_None), ...].
    vote_override is "Abstain" when "(Abstained)" follows the name in the PDF.

    Examples:
      "Cr Bingham, Cr Singh, Cr De Luca and Cr Heins"
      → [("Bingham",None), ("Singh",None), ("De Luca",None), ("Heins",None)]

      "Cr Robins (Abstained)"  → [("Robins", "Abstain")]
      "Unanimous"              → [("__unanimous__", None)]  ← caller detects
      "Nil"                    → []
    """
    text = re.sub(r"\s+", " ", raw).strip()

    if text.lower() in ("nil", "none", "-", ""):
        return []
    if "unanimous" in text.lower():
        return [("__unanimous__", None)]

    # Docs Published minutes add a head count: "... and Cr Heins (14)", "Nil (0)"
    text = re.sub(r"\s*\(\s*\d+\s*\)\s*$", "", text).strip()
    if text.lower() in ("nil", "none", "-", ""):
        return []

    # Remove "Cr " prefix before each name
    text = re.sub(r"\bCr\s+", "", text)

    parts = re.split(r",\s*|\s+and\s+", text)
    result: list[tuple[str, str | None]] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        # Detect "(Abstained)" or "(Abstain)" marker after the name
        vote_override: str | None = None
        m_abs = re.search(r"\(\s*Abstain(?:ed)?\s*\)", p, re.I)
        if m_abs:
            vote_override = "Abstain"
            p = p[: m_abs.start()].strip()
        result.append((p, vote_override))
    return result


def _parse_amount(text: str) -> float | None:
    """Parse the first dollar amount in text; handle M/k suffixes."""
    m = _AMOUNT.search(text)
    if not m:
        return None
    try:
        value = float(m.group("value").replace(",", ""))
    except ValueError:
        return None
    scale = (m.group("scale") or "").lower()
    if scale in ("m", "million"):
        value *= 1_000_000
    elif scale in ("k", "thousand"):
        value *= 1_000
    return value


# ─────────────────────────────────────────────────────────────────────────────
# Step 4b: split full text into resolution blocks
# ─────────────────────────────────────────────────────────────────────────────

def _split_resolution_blocks(text: str) -> tuple[str, list[tuple[str, str]]]:
    """
    Split minutes text into (preamble, [(res_num, block_text), ...]).

    Each block runs from its "NNN/YY RESOLVED" line to the next one.
    The preamble contains conflict declarations and agenda context.
    """
    matches = list(_RES_START.finditer(text))
    if not matches:
        return text, []

    preamble = text[: matches[0].start()]
    blocks: list[tuple[str, str]] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        blocks.append((_res_num(m), text[m.start(): end]))

    return preamble, blocks


# ─────────────────────────────────────────────────────────────────────────────
# Step 4c: build item-number → title map from the full text
# ─────────────────────────────────────────────────────────────────────────────

def _build_item_map(text: str) -> dict[str, str]:
    """
    Return {item_number: item_title} by scanning for the pattern:

      7.1\n
      MAYORAL MINUTE NO 3/2026 - VALE ROSLYN DE LUCA OAM\n

    The item number appears alone on its line; the title is the next
    non-empty line (all-caps in the minutes).
    """
    item_map: dict[str, str] = {}
    lines = text.split("\n")
    for i, line in enumerate(lines):
        m = _ITEM_NUM_LINE.match(line.strip())
        if not m:
            continue
        num = m.group("num")
        # Docs Published: title on the same line (strip contents-page dot leaders)
        same_line = (m.group("title") or "").strip()
        same_line = re.sub(r"\s*\.{3,}\s*\d*\s*$", "", same_line).strip()
        if same_line:
            item_map[num] = same_line
            continue
        # InfoCouncil: scan forward for the next non-empty line as the title
        for j in range(i + 1, min(i + 5, len(lines))):
            candidate = lines[j].strip()
            if candidate and not _RES_START.match(candidate):
                item_map[num] = candidate
                break
    return item_map


def _item_for_position(text: str, pos: int, item_map: dict[str, str]) -> tuple[str | None, str | None]:
    """
    Find the most recent item number whose position in the text precedes pos.
    Returns (item_number, item_title) or (None, None).
    """
    best_num: str | None   = None
    best_title: str | None = None
    for m in _ITEM_NUM_LINE.finditer(text):
        if m.start() > pos:
            break
        num = m.group("num")
        if num in item_map:
            best_num   = num
            best_title = item_map[num]
    return best_num, best_title


# ─────────────────────────────────────────────────────────────────────────────
# Step 4d: parse one resolution block
# ─────────────────────────────────────────────────────────────────────────────

def _parse_resolution_block(
    res_num:     str,
    block:       str,
    meeting_id:  int,
    item_num:    str | None,
    item_title:  str | None,
    name_lookup: dict[str, int],
    conn,
) -> int | None:
    """
    Parse one NNN/YY RESOLVED block and persist it to the DB.
    Returns the resolutions.id, or None on failure.
    """
    # ── mover / seconder ─────────────────────────────────────────────────────
    # The mover line is "Cr X / Cr Y" and appears right after the header line.
    mover_id    = None
    seconder_id = None
    m_mover = _MOVER_LINE.search(block)
    if m_mover:
        mover_id    = database.councillor_id(m_mover.group("mover"),    name_lookup)
        seconder_id = database.councillor_id(m_mover.group("seconder"), name_lookup)
        if not mover_id:
            log.warning("  res %s: could not match mover %r", res_num, m_mover.group("mover"))
        if not seconder_id:
            log.warning("  res %s: could not match seconder %r", res_num, m_mover.group("seconder"))

    # ── motion text ──────────────────────────────────────────────────────────
    motion_text = None
    m_that = _THAT.search(block)
    if m_that:
        motion_text = re.sub(r"\s+", " ", m_that.group("text")).strip()

    # ── outcome ──────────────────────────────────────────────────────────────
    if _BY_EXCEPTION.search(block):
        outcome = "CARRIED BY EXCEPTION"
    else:
        m_out = _OUTCOME.search(block)
        outcome = m_out.group("outcome").upper() if m_out else None

    # ── persist resolution ───────────────────────────────────────────────────
    cur = conn.cursor()
    try:
        cur.execute(
            """INSERT OR IGNORE INTO resolutions
               (meeting_id, resolution_number, item_number, item_title,
                motion_text, outcome, mover_id, seconder_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (meeting_id, res_num, item_num, item_title,
             motion_text, outcome, mover_id, seconder_id),
        )
        conn.commit()
    except Exception as exc:
        log.error("DB error inserting resolution %s — %s", res_num, exc)
        return None

    row = cur.execute(
        "SELECT id FROM resolutions WHERE meeting_id=? AND resolution_number=?",
        (meeting_id, res_num),
    ).fetchone()
    if not row:
        return None
    resolution_id = row["id"]

    # ── votes ─────────────────────────────────────────────────────────────────
    if "VOTING" in block:
        # Find FOR / AGAINST / ABSENT sections within the VOTING block
        voting_block = block[block.find("VOTING"):]

        m_for     = _FOR_SECTION.search(voting_block)
        m_against = _AGAINST_SECTION.search(voting_block)
        m_absent  = _ABSENT_SECTION.search(voting_block)

        for_raw     = m_for.group("names")     if m_for     else ""
        against_raw = m_against.group("names") if m_against else ""
        absent_raw  = m_absent.group("names")  if m_absent  else ""

        for_entries     = _parse_cr_name_list(for_raw)
        against_entries = _parse_cr_name_list(against_raw)
        absent_entries  = _parse_cr_name_list(absent_raw)

        is_unanimous = bool(for_entries and for_entries[0][0] == "__unanimous__")

        vote_rows: list[tuple] = []

        if is_unanimous:
            # All active councillors voted For
            all_ids = conn.execute(
                "SELECT id FROM councillors WHERE active=1"
            ).fetchall()
            vote_rows = [(resolution_id, r["id"], "For") for r in all_ids]

        else:
            for name, override in for_entries:
                cid = database.councillor_id(name, name_lookup)
                if cid:
                    vote_rows.append((resolution_id, cid, override or "For"))
                else:
                    log.warning("  res %s: unmatched FOR name %r", res_num, name)

            for name, override in against_entries:
                cid = database.councillor_id(name, name_lookup)
                if cid:
                    vote_rows.append((resolution_id, cid, override or "Against"))
                else:
                    log.warning("  res %s: unmatched AGAINST name %r", res_num, name)

        for name, override in absent_entries:
            cid = database.councillor_id(name, name_lookup)
            if cid:
                if not any(r[1] == cid for r in vote_rows):
                    vote_rows.append((resolution_id, cid, override or "Absent"))
            else:
                log.warning("  res %s: unmatched ABSENT name %r", res_num, name)

        if vote_rows:
            conn.executemany(
                "INSERT OR IGNORE INTO votes (resolution_id, councillor_id, vote) VALUES (?,?,?)",
                vote_rows,
            )
            conn.commit()

    return resolution_id


# ─────────────────────────────────────────────────────────────────────────────
# Step 4e: tender awards and spending mentions
# ─────────────────────────────────────────────────────────────────────────────

def _extract_tender_award(block: str, meeting_id: int, resolution_id: int | None, conn) -> None:
    """If the block references an RFT and contains a genuine tender decision, save it."""
    # Restrict RFT search to the motion text only (before VOTING / CARRIED / LOST /
    # RESOLVED BY EXCEPTION).  Agenda headers for the NEXT item often appear after
    # the CARRIED keyword in the same text block, causing spurious RFT matches.
    m_outcome = re.search(
        r"\b(?:VOTING\b|CARRIED\b|LOST\b|RESOLVED\s+BY\s+EXCEPTION)",
        block, re.I,
    )
    motion_zone = block[: m_outcome.start()] if m_outcome else block

    m_rft = _RFT_REF.search(motion_zone)
    if not m_rft:
        return

    # Skip blocks where the RFT is only mentioned incidentally (conflict disclosures,
    # order-of-business, minutes confirmation, etc.).
    if not _TENDER_DECISION.search(motion_zone):
        return

    tender_ref = m_rft.group("ref")

    # Deduplicate: one row per (meeting, tender_ref) — avoids double-counting the
    # same award across the open-session and closed-session resolution blocks.
    if conn.execute(
        "SELECT 1 FROM tender_awards WHERE meeting_id=? AND tender_ref=?",
        (meeting_id, tender_ref),
    ).fetchone():
        return

    awarded_to = None
    amount     = None

    # Pattern A: "Accept the tender of X" / "awarded to X" / "supplier: X"
    m_award = _AWARDED_TO.search(block)
    if m_award:
        awarded_to = m_award.group("name").strip()

    # Pattern B: "Accept the tender ... for RFT ... from X for a term..."
    if not awarded_to:
        m_from = _AWARDED_FROM.search(block)
        if m_from:
            awarded_to = m_from.group("name").strip()

    # Pattern C: "Appoint X to the panel for RFT..."
    if not awarded_to:
        m_panel = _AWARDED_PANEL.search(block)
        if m_panel:
            awarded_to = m_panel.group("name").strip()

    context = block[max(0, m_rft.start() - 100): m_rft.end() + 500]
    amount  = _parse_amount(context)

    # Description: capture from the paragraph start to ~3 lines past the RFT ref
    # so the contractor name (which may follow on a later line) is usually included.
    para_start = block.rfind("\n\n", 0, m_rft.start())
    s = (para_start + 2) if para_start >= 0 else 0
    e = block.find("\n\n", m_rft.end())
    raw_desc = block[s: e if e > 0 else m_rft.end() + 400]
    description = _old_style_res_prefix(re.sub(r"\s+", " ", raw_desc).strip())[:500]

    conn.execute(
        "INSERT INTO tender_awards "
        "(meeting_id, resolution_id, tender_ref, description, awarded_to, amount) "
        "VALUES (?,?,?,?,?,?)",
        (meeting_id, resolution_id, tender_ref, description, awarded_to, amount),
    )
    conn.commit()
    log.info("  Tender: %s → %s ($%.0f)", tender_ref, awarded_to or "?", amount or 0)


def _extract_spending_mentions(
    block: str, meeting_id: int, resolution_id: int | None, conn
) -> None:
    """Save all dollar amounts ≥ $1,000 found in the block."""
    for m in _AMOUNT.finditer(block):
        amount = _parse_amount(block[m.start(): m.end()])
        if not amount or amount < 1_000:
            continue
        ctx_start = max(0, m.start() - 80)
        ctx_end   = min(len(block), m.end() + 80)
        context   = re.sub(r"\s+", " ", block[ctx_start: ctx_end]).strip()
        conn.execute(
            "INSERT INTO spending_mentions (meeting_id, resolution_id, context, amount) "
            "VALUES (?,?,?,?)",
            (meeting_id, resolution_id, context, amount),
        )
    conn.commit()


# ─────────────────────────────────────────────────────────────────────────────
# Step 4f: parse conflict declarations from the preamble
# ─────────────────────────────────────────────────────────────────────────────

def _parse_conflicts(preamble: str) -> list[str]:
    """Return a list of declaration-of-interest strings found in the preamble."""
    return [
        re.sub(r"\s+", " ", m.group(0)).strip()
        for m in _CONFLICT.finditer(preamble)
    ]


# ─────────────────────────────────────────────────────────────────────────────
# Step 4 top-level: parse the full minutes text
# ─────────────────────────────────────────────────────────────────────────────

def parse_minutes(text: str, meeting_id: int, conn) -> None:
    """Orchestrate resolution, vote, conflict, tender and spending parsing."""
    text = _normalise(text)

    preamble, res_blocks = _split_resolution_blocks(text)
    conflict_texts = _parse_conflicts(preamble)
    item_map       = _build_item_map(text)
    name_lookup    = database.build_name_lookup(conn)

    if conflict_texts:
        log.info("  %d conflict declaration(s)", len(conflict_texts))
    log.info("  Parsing %d resolution block(s)", len(res_blocks))

    for res_num, block in res_blocks:
        block_pos  = text.find(block[:60])
        item_num, item_title = _item_for_position(text, block_pos, item_map)

        # Match a conflict note to this item if the item number is mentioned
        conflict_note = None
        if item_num:
            for ct in conflict_texts:
                if item_num in ct:
                    conflict_note = ct
                    break

        resolution_id = _parse_resolution_block(
            res_num, block, meeting_id, item_num, item_title, name_lookup, conn
        )

        if resolution_id and conflict_note:
            conn.execute(
                "UPDATE resolutions SET conflict_notes=? WHERE id=?",
                (conflict_note, resolution_id),
            )
            conn.commit()

        if resolution_id:
            _extract_tender_award(block, meeting_id, resolution_id, conn)
            _extract_spending_mentions(block, meeting_id, resolution_id, conn)


# ─────────────────────────────────────────────────────────────────────────────
# Step 5: meeting date helper
# ─────────────────────────────────────────────────────────────────────────────

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4,  "may": 5,  "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})")


def _parse_iso_date(date_str: str) -> str:
    """Convert "19 May 2026, 6:00pm" → "2026-05-19". Falls back to raw string."""
    m = _DATE_RE.search(date_str)
    if m:
        month = _MONTHS.get(m.group(2).lower()[:3])
        if month:
            return f"{int(m.group(3)):04d}-{month:02d}-{int(m.group(1)):02d}"
    return date_str


# ─────────────────────────────────────────────────────────────────────────────
# Main orchestrator
# ─────────────────────────────────────────────────────────────────────────────

def _store_meeting(conn, iso_date: str, meeting_type: str, url: str, local_path: Path) -> None:
    """Extract the PDF text; only if there is some, insert the meeting and parse it."""
    text = extract_text(local_path)
    if not text.strip():
        log.warning("No text extracted from %s — not storing this meeting yet", local_path.name)
        return

    conn.execute(
        "INSERT OR IGNORE INTO meetings (meeting_date, meeting_type, pdf_url, pdf_path, scraped_at) "
        "VALUES (?,?,?,?,?)",
        (iso_date, meeting_type, url, str(local_path),
         datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

    meeting_id = conn.execute(
        "SELECT id FROM meetings WHERE meeting_date=? AND meeting_type=?",
        (iso_date, meeting_type),
    ).fetchone()["id"]

    parse_minutes(text, meeting_id, conn)
    log.info("Finished meeting %s (%s)", iso_date, meeting_type)


def _remove_empty_meetings(conn, since: str) -> None:
    """Drop meetings from `since` on that have no resolutions (a failed earlier
    run), so they are fetched again instead of showing as empty."""
    rows = conn.execute(
        "SELECT m.id, m.meeting_date FROM meetings m "
        "LEFT JOIN resolutions r ON r.meeting_id = m.id "
        "WHERE m.meeting_date >= ? GROUP BY m.id HAVING COUNT(r.id) = 0",
        (since,),
    ).fetchall()
    for row in rows:
        for table in ("spending_mentions", "tender_awards"):
            conn.execute(f"DELETE FROM {table} WHERE meeting_id=?", (row["id"],))
        conn.execute("DELETE FROM meetings WHERE id=?", (row["id"],))
        log.info("Removed empty meeting %s so it is fetched again", row["meeting_date"])
    conn.commit()


def _known(conn, iso_date: str, meeting_type: str | None = None) -> bool:
    if meeting_type:
        row = conn.execute(
            "SELECT 1 FROM meetings WHERE meeting_date=? AND meeting_type=?",
            (iso_date, meeting_type),
        ).fetchone()
    else:
        row = conn.execute("SELECT 1 FROM meetings WHERE meeting_date=?", (iso_date,)).fetchone()
    return row is not None


def run(conn) -> None:
    """
    Full pipeline: discover → download → parse → store. Skips known meetings.

    Meetings before config.DOCSPUBLISHED_FROM come from InfoCouncil; later
    ones come from Docs Published, where the council moved its papers in
    July 2026.
    """
    pdf_dir = Path(config.PDF_DIR)
    cutover = config.DOCSPUBLISHED_FROM
    _remove_empty_meetings(conn, cutover)
    _fix_tender_descriptions(conn)

    # ── InfoCouncil (meetings up to June 2026) ────────────────────────────────
    links = []
    try:
        links = get_minutes_pdf_links()
    except Exception as exc:
        log.error("InfoCouncil lookup failed — %s", exc)

    for link_info in links:
        iso_date = _parse_iso_date(link_info["date"])
        if iso_date >= cutover or _known(conn, iso_date):
            continue
        log.info("Processing meeting: %s (InfoCouncil)", iso_date)
        local_path = download_pdf(link_info["url"], pdf_dir)
        if not local_path:
            log.warning("Could not download PDF for %s — skipping", iso_date)
            continue
        _store_meeting(conn, iso_date, "Ordinary Council Meeting", link_info["url"], local_path)

    # ── Docs Published (meetings from July 2026) ──────────────────────────────
    # Only look for meetings newer than the latest one already stored, so the
    # daily run is quick once the backfill is done.
    row = conn.execute(
        "SELECT MAX(meeting_date) AS d FROM meetings WHERE meeting_date >= ?", (cutover,)
    ).fetchone()
    latest = row["d"] if row and row["d"] else None
    # A meeting whose minutes aren't published yet isn't stored, so it is
    # picked up on a later run.
    from datetime import date, timedelta
    since = date.fromisoformat(latest) if latest else date.fromisoformat(cutover) - timedelta(days=1)

    try:
        import docspublished
        found = docspublished.fetch_minutes(since.isoformat(), pdf_dir)
    except ImportError as exc:
        log.error("Docs Published needs selenium (pip install --user selenium) — %s", exc)
        return
    except Exception as exc:
        log.error("Docs Published lookup failed — %s", exc, exc_info=True)
        return

    for item in found:
        if _known(conn, item["date"], item["meeting_type"]):
            continue
        log.info("Processing meeting: %s %s (Docs Published)", item["date"], item["meeting_type"])
        _store_meeting(conn, item["date"], item["meeting_type"], item["url"], item["path"])


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    database.init_db()
    conn = database.get_conn()
    try:
        run(conn)
    except Exception as exc:
        log.error("PDF parser failed — %s", exc, exc_info=True)
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
