"""
db.py — database schema, connection helper, and seed data loader.

All three scripts (scraper.py, pdf_parser.py, api.py) call get_conn()
to get a database connection, and init_db() must be called once on first
run to create the tables.

Schema overview:
  news_items      — Part 1 scraper: news / agenda / consultation items
  councillors     — static reference: name, ward, role
  meetings        — one row per council meeting whose PDF was downloaded
  resolutions     — one row per resolution within a meeting
  votes           — individual councillor For/Against/Abstain/Absent votes
  tender_awards   — RFT contract awards extracted from motion text
  spending_mentions — dollar amounts mentioned in motions or reports
"""

import logging
import sqlite3
from pathlib import Path

import config

log = logging.getLogger(__name__)


def get_conn() -> sqlite3.Connection:
    """
    Return an open SQLite connection.

    row_factory=sqlite3.Row lets callers access columns by name
    (row['column']) instead of index, which is much easier to read.
    Foreign-key enforcement is enabled so INSERT/UPDATE respect FK constraints.
    """
    conn = sqlite3.connect(config.DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """
    Create all tables if they do not already exist, then seed councillors.

    This function is idempotent — safe to call every time the app starts.
    """
    conn = get_conn()
    cur  = conn.cursor()

    # ── Part 1: news items scraped from the four target URLs ─────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS news_items (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            source     TEXT NOT NULL,   -- 'infocouncil', 'latest-news', etc.
            title      TEXT NOT NULL,
            date       TEXT,            -- as found on the page (string)
            url        TEXT NOT NULL,
            first_seen TEXT NOT NULL,   -- ISO-8601 UTC timestamp
            UNIQUE (source, url)        -- prevents duplicate scrape entries
        )
    """)

    # ── reference: the 15 councillors ────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS councillors (
            id     INTEGER PRIMARY KEY AUTOINCREMENT,
            name   TEXT NOT NULL UNIQUE,
            ward   TEXT,                -- Curl Curl / Frenchs Forest / Manly /
                                        -- Narrabeen / Pittwater
            role   TEXT DEFAULT 'Councillor',  -- Mayor / Deputy Mayor / Councillor
            active INTEGER DEFAULT 1   -- 0 if the councillor left mid-term
        )
    """)

    # ── Part 2: one row per council meeting whose PDF was processed ───────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS meetings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_date TEXT NOT NULL,                      -- 'YYYY-MM-DD'
            meeting_type TEXT DEFAULT 'Ordinary Council Meeting',
            pdf_url      TEXT,                               -- source URL
            pdf_path     TEXT,                               -- local file path
            scraped_at   TEXT,                               -- ISO-8601 UTC
            UNIQUE (meeting_date, meeting_type)
        )
    """)

    # ── one row per resolution within a meeting ───────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS resolutions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id        INTEGER NOT NULL REFERENCES meetings(id),
            resolution_number TEXT,          -- e.g. '001', '042'
            item_number       TEXT,          -- e.g. '5.1', '8.3'
            item_title        TEXT,          -- agenda item heading
            motion_text       TEXT,          -- full "That …" text
            outcome           TEXT,          -- CARRIED / CARRIED UNANIMOUSLY / LOST
            mover_id          INTEGER REFERENCES councillors(id),
            seconder_id       INTEGER REFERENCES councillors(id),
            conflict_notes    TEXT,          -- declarations of interest for this item
            UNIQUE (meeting_id, resolution_number)
        )
    """)

    # ── individual councillor votes on a resolution ───────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS votes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            resolution_id INTEGER NOT NULL REFERENCES resolutions(id),
            councillor_id INTEGER NOT NULL REFERENCES councillors(id),
            vote          TEXT NOT NULL CHECK(vote IN ('For','Against','Abstain','Absent')),
            UNIQUE (resolution_id, councillor_id)
        )
    """)

    # ── RFT / tender awards parsed from motion text ───────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tender_awards (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id    INTEGER NOT NULL REFERENCES meetings(id),
            resolution_id INTEGER REFERENCES resolutions(id),
            tender_ref    TEXT,    -- e.g. 'RFT 2026/004'
            description   TEXT,
            awarded_to    TEXT,
            amount        REAL,    -- numeric value in AUD
            currency      TEXT DEFAULT 'AUD'
        )
    """)

    # ── dollar amounts mentioned in motions / reports ─────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS spending_mentions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            meeting_id    INTEGER NOT NULL REFERENCES meetings(id),
            resolution_id INTEGER REFERENCES resolutions(id),
            context       TEXT,   -- the sentence containing the amount
            amount        REAL,
            currency      TEXT DEFAULT 'AUD'
        )
    """)

    conn.commit()

    # ── seed councillors once ─────────────────────────────────────────────────
    # Only inserts if the table is empty, so re-running is safe.
    count = cur.execute("SELECT COUNT(*) FROM councillors").fetchone()[0]
    if count == 0:
        cur.executemany(
            "INSERT OR IGNORE INTO councillors (name, ward, role) VALUES (?,?,?)",
            [(c["name"], c["ward"], c["role"]) for c in config.COUNCILLORS],
        )
        conn.commit()
        log.info("Seeded %d councillors into database", len(config.COUNCILLORS))

    conn.close()


def build_name_lookup(conn: sqlite3.Connection) -> dict[str, int]:
    """
    Build a dict mapping every plausible name spelling → councillor row id.

    Meeting minutes can list councillors as:
      - Full name:           "Bonnie Harvey"
      - Last name only:      "Harvey"
      - Compound last name:  "De Luca"   (for Vincent De Luca)
      - Initial + last:      "V De Luca"
      - "the Mayor" / "Mayor"

    The lookup is lower-cased throughout so callers don't need to worry
    about capitalisation in the raw PDF text.
    """
    rows = conn.execute("SELECT id, name, role FROM councillors").fetchall()
    lookup: dict[str, int] = {}

    for row in rows:
        cid  = row["id"]
        full = row["name"]      # e.g. "Vincent De Luca"
        parts = full.split()    # ['Vincent', 'De', 'Luca']

        # full name
        lookup[full.lower()] = cid

        # last token (works for single-word last names)
        lookup[parts[-1].lower()] = cid

        # compound last name: everything after the first token
        if len(parts) > 2:
            compound = " ".join(parts[1:]).lower()   # "de luca"
            lookup[compound] = cid

        # initial + last name: "v de luca" or "v. de luca"
        if parts:
            initial_form = f"{parts[0][0].lower()} {' '.join(parts[1:]).lower()}"
            lookup[initial_form] = cid

        # role-based aliases
        role = row["role"].lower()
        if role == "mayor":
            lookup["mayor"] = cid
            lookup["the mayor"] = cid
            lookup["lord mayor"] = cid
        elif role == "deputy mayor":
            lookup["deputy mayor"] = cid

    return lookup


def councillor_id(name_raw: str, lookup: dict[str, int]) -> int | None:
    """
    Resolve a name string from PDF text to a councillor DB id.

    Strips common prefixes like "Councillor", "Cr.", "Clr" before lookup.
    Returns None if the name cannot be matched.
    """
    import re
    # strip titles / prefixes
    name = re.sub(r"(?i)^(councillors?|clr\.?|cr\.?)\s+", "", name_raw.strip())
    key  = name.lower().strip()

    if key in lookup:
        return lookup[key]

    # fuzzy: try last word only (catches "Councillor J Harvey" → "Harvey")
    last = key.split()[-1] if key else ""
    return lookup.get(last)
