"""
config.py — central settings for the Northern Beaches Council watchdog.

Every tunable value lives here.  The three scripts (scraper.py,
pdf_parser.py, api.py) import what they need from this module.

A .env file in the project root is loaded automatically; see .env.example.
"""

import os
from dotenv import load_dotenv

load_dotenv()   # reads .env if present; real env vars always take precedence

# ── file paths ────────────────────────────────────────────────────────────────

# SQLite database shared by all three parts of the project
DB_PATH = os.getenv("DB_PATH", "watchdog.db")

# Folder for downloaded minutes PDFs (created on first run if absent)
PDF_DIR = os.getenv("PDF_DIR", "pdfs")

# ── email ─────────────────────────────────────────────────────────────────────
# Use a Gmail App Password — not your normal Google password.
# Steps: myaccount.google.com → Security → 2-Step Verification → App Passwords
# Generate one for "Mail" and paste the 16-char code into EMAIL_PASSWORD.

EMAIL_FROM     = os.getenv("EMAIL_FROM", "")          # sender gmail address
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "")      # 16-char App Password
EMAIL_TO       = os.getenv("EMAIL_TO", "henrik.ekstrom@gmail.com")
SMTP_HOST      = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT      = int(os.getenv("SMTP_PORT", "587"))   # 587 = STARTTLS

# ── Flask API ─────────────────────────────────────────────────────────────────

API_HOST  = os.getenv("API_HOST", "127.0.0.1")        # change to 0.0.0.0 to expose
API_PORT  = int(os.getenv("API_PORT", "5000"))
API_DEBUG = os.getenv("API_DEBUG", "false").lower() == "true"

# ── HTTP client ───────────────────────────────────────────────────────────────
# Some council sites reject requests with the default Python user-agent string.

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}
REQUEST_TIMEOUT = 30  # seconds per HTTP request

# ── site roots ────────────────────────────────────────────────────────────────

INFOCOUNCIL_BASE = "https://northernbeaches.infocouncil.biz"
NB_BASE          = "https://www.northernbeaches.nsw.gov.au"
YOURSAY_BASE     = "https://yoursay.northernbeaches.nsw.gov.au"

# From July 2026 the council publishes agendas and minutes on Docs Published
# (a JavaScript app by Harbour Software) instead of InfoCouncil.
DOCSPUBLISHED_URL = os.getenv("DOCSPUBLISHED_URL", "https://docspublished.com.au/northernbeaches")
# Meetings on or after this date are fetched from Docs Published.
DOCSPUBLISHED_FROM = os.getenv("DOCSPUBLISHED_FROM", "2026-07-01")

# ── Part 1: news sources to scrape daily ─────────────────────────────────────

SCRAPE_SOURCES = [
    {"source": "infocouncil",    "url": f"{INFOCOUNCIL_BASE}/"},
    {"source": "latest-news",    "url": f"{NB_BASE}/council/news/latest-news"},
    {"source": "media-releases", "url": f"{NB_BASE}/council/news/media-releases"},
    {"source": "yoursay",        "url": f"{YOURSAY_BASE}/"},
]

# ── Part 2: councillors for the 2021–2025 term ───────────────────────────────
# Northern Beaches has 5 wards × 3 councillors = 15 total.
# These are used to seed the DB and to match names found in meeting minutes.
# Ward affiliations here are the known 2021-2025 term assignments.

COUNCILLORS = [
    # ── Manly Ward ──────────────────────────────────────────────────────────
    {"name": "Sue Heins",          "ward": "Manly",          "role": "Mayor"},
    {"name": "Ruth Robins",        "ward": "Manly",          "role": "Deputy Mayor"},
    {"name": "Sarah Grattan",      "ward": "Manly",          "role": "Councillor"},
    # ── Curl Curl Ward ──────────────────────────────────────────────────────
    {"name": "Joeline Hackman",    "ward": "Curl Curl",      "role": "Councillor"},
    {"name": "Jody Williams",      "ward": "Curl Curl",      "role": "Councillor"},
    {"name": "Ethan Hrnjak",       "ward": "Curl Curl",      "role": "Councillor"},
    # ── Frenchs Forest Ward ─────────────────────────────────────────────────
    {"name": "Kristyn Glanville",  "ward": "Frenchs Forest", "role": "Councillor"},
    {"name": "Nicholas Beaugeard", "ward": "Frenchs Forest", "role": "Councillor"},
    {"name": "Bonnie Harvey",      "ward": "Frenchs Forest", "role": "Councillor"},
    # ── Narrabeen Ward ──────────────────────────────────────────────────────
    {"name": "Candy Bingham",      "ward": "Narrabeen",      "role": "Councillor"},
    {"name": "Bob Giltinan",       "ward": "Narrabeen",      "role": "Councillor"},
    {"name": "Vincent De Luca",    "ward": "Narrabeen",      "role": "Councillor"},
    # ── Pittwater Ward ──────────────────────────────────────────────────────
    {"name": "Mandeep Singh",      "ward": "Pittwater",      "role": "Councillor"},
    {"name": "Rowie Dillon",       "ward": "Pittwater",      "role": "Councillor"},
    {"name": "Miranda Korzy",      "ward": "Pittwater",      "role": "Councillor"},
]
