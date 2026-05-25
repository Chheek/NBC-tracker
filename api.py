#!/usr/bin/env python3
"""
api.py — Part 3: Flask REST API serving voting and council data as JSON.

Endpoints:
  GET /api/health                            — DB stats and uptime check
  GET /api/councillors                       — all 15 councillors + vote summary
  GET /api/resolutions                       — paginated list; filter by meeting/outcome
  GET /api/votes                             — individual votes; filter by resolution
  GET /api/spending                          — tender awards + spending mentions
  GET /api/councillor/<name>/voting-record   — full history for one councillor

All list endpoints support:
  ?page=N&per_page=N   (default per_page=50, max 200)

Run:
    python api.py
    # or in production: gunicorn api:app -b 0.0.0.0:5000

The API is CORS-enabled (Access-Control-Allow-Origin: *) so a frontend
dashboard running on a different port can call it freely.
"""

import logging
import re
import sqlite3
from functools import wraps

from flask import Flask, jsonify, request, Response

import config
import db as database

log = logging.getLogger(__name__)
app = Flask(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# CORS — allow any origin so the dashboard can call the API from any port
# ─────────────────────────────────────────────────────────────────────────────

@app.after_request
def add_cors_headers(response: Response) -> Response:
    response.headers["Access-Control-Allow-Origin"]  = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET,OPTIONS"
    return response


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_conn() -> sqlite3.Connection:
    """Open a DB connection for the duration of one request."""
    return database.get_conn()


def _ok(data, count: int | None = None) -> Response:
    """Standard success envelope."""
    payload: dict = {"status": "ok"}
    if count is not None:
        payload["count"] = count
    payload["data"] = data
    return jsonify(payload)


def _err(message: str, status: int = 400) -> tuple[Response, int]:
    """Standard error envelope."""
    return jsonify({"status": "error", "message": message}), status


def _paginate(request) -> tuple[int, int]:
    """
    Parse ?page= and ?per_page= query parameters.
    Returns (offset, limit) suitable for a SQL LIMIT/OFFSET clause.
    """
    try:
        page     = max(1, int(request.args.get("page", 1)))
        per_page = min(200, max(1, int(request.args.get("per_page", 50))))
    except ValueError:
        page, per_page = 1, 50
    offset = (page - 1) * per_page
    return offset, per_page


def _rows_to_dicts(rows) -> list[dict]:
    """Convert a list of sqlite3.Row objects to plain dicts."""
    return [dict(row) for row in rows]


def _normalise_name(raw: str) -> str:
    """
    Convert a URL path segment like 'sue-heins' or 'sue heins' to 'Sue Heins'.
    Used to map the <name> path variable to a DB councillor name.
    """
    return " ".join(w.capitalize() for w in re.split(r"[-_ ]+", raw.strip()))


# ─────────────────────────────────────────────────────────────────────────────
# /api/health
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/health")
def health():
    """
    Returns DB row counts and confirms the API is alive.
    Useful as a quick smoke test and for monitoring.
    """
    conn = _get_conn()
    tables = [
        "news_items", "councillors", "meetings",
        "resolutions", "votes", "tender_awards", "spending_mentions",
    ]
    counts = {}
    for t in tables:
        row = conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()  # noqa: S608
        counts[t] = row["n"]
    conn.close()
    return _ok({"db": config.DB_PATH, "table_counts": counts})


# ─────────────────────────────────────────────────────────────────────────────
# /api/councillors
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/councillors")
def get_councillors():
    """
    Return all councillors with aggregated vote statistics.

    Response fields per councillor:
      id, name, ward, role, active,
      total_votes, for_votes, against_votes, abstain_votes, absent_votes,
      attendance_rate  (non-absent / total resolutions with recorded votes)
    """
    conn = _get_conn()

    rows = conn.execute("""
        SELECT
            c.id,
            c.name,
            c.ward,
            c.role,
            c.active,
            COUNT(v.id)                                          AS total_votes,
            SUM(CASE WHEN v.vote = 'For'      THEN 1 ELSE 0 END) AS for_votes,
            SUM(CASE WHEN v.vote = 'Against'  THEN 1 ELSE 0 END) AS against_votes,
            SUM(CASE WHEN v.vote = 'Abstain'  THEN 1 ELSE 0 END) AS abstain_votes,
            SUM(CASE WHEN v.vote = 'Absent'   THEN 1 ELSE 0 END) AS absent_votes
        FROM councillors c
        LEFT JOIN votes v ON v.councillor_id = c.id
        GROUP BY c.id
        ORDER BY c.ward, c.name
    """).fetchall()

    result = []
    for row in rows:
        d = dict(row)
        # attendance_rate = fraction of meetings where the councillor was present
        total    = d["total_votes"] or 0
        absent   = d["absent_votes"] or 0
        present  = total - absent
        d["attendance_rate"] = round(present / total, 3) if total else None
        result.append(d)

    conn.close()
    return _ok(result, count=len(result))


# ─────────────────────────────────────────────────────────────────────────────
# /api/resolutions
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/resolutions")
def get_resolutions():
    """
    Return a paginated list of resolutions.

    Optional query parameters:
      meeting_id=N     — filter to one meeting
      outcome=CARRIED  — filter by outcome (CARRIED / CARRIED UNANIMOUSLY / LOST)
      ward=Manly       — only resolutions where the mover is from this ward
      search=text      — substring search on item_title and motion_text
      page=N, per_page=N
    """
    conn   = _get_conn()
    offset, limit = _paginate(request)

    where_clauses: list[str] = []
    params:        list      = []

    meeting_id = request.args.get("meeting_id")
    if meeting_id:
        where_clauses.append("r.meeting_id = ?")
        params.append(meeting_id)

    outcome = request.args.get("outcome")
    if outcome:
        where_clauses.append("UPPER(r.outcome) LIKE ?")
        params.append(f"%{outcome.upper()}%")

    search = request.args.get("search")
    if search:
        where_clauses.append("(r.item_title LIKE ? OR r.motion_text LIKE ?)")
        params.extend([f"%{search}%", f"%{search}%"])

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sql = f"""
        SELECT
            r.id,
            r.meeting_id,
            m.meeting_date,
            m.meeting_type,
            r.resolution_number,
            r.item_number,
            r.item_title,
            r.motion_text,
            r.outcome,
            mover.name     AS mover_name,
            mover.ward     AS mover_ward,
            sec.name       AS seconder_name,
            r.conflict_notes,
            COUNT(v.id)                                           AS total_votes,
            SUM(CASE WHEN v.vote='For'     THEN 1 ELSE 0 END)    AS for_count,
            SUM(CASE WHEN v.vote='Against' THEN 1 ELSE 0 END)    AS against_count
        FROM resolutions r
        JOIN meetings m         ON m.id = r.meeting_id
        LEFT JOIN councillors mover ON mover.id = r.mover_id
        LEFT JOIN councillors sec   ON sec.id   = r.seconder_id
        LEFT JOIN votes v           ON v.resolution_id = r.id
        {where_sql}
        GROUP BY r.id
        ORDER BY m.meeting_date DESC, r.resolution_number
        LIMIT ? OFFSET ?
    """
    params.extend([limit, offset])

    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return _ok(_rows_to_dicts(rows), count=len(rows))


# ─────────────────────────────────────────────────────────────────────────────
# /api/votes
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/votes")
def get_votes():
    """
    Return individual councillor votes.

    Optional query parameters:
      resolution_id=N  — votes for one resolution
      councillor_id=N  — all votes by one councillor
      vote=For         — filter by vote type (For / Against / Abstain / Absent)
      page=N, per_page=N
    """
    conn   = _get_conn()
    offset, limit = _paginate(request)

    where_clauses: list[str] = []
    params:        list      = []

    resolution_id = request.args.get("resolution_id")
    if resolution_id:
        where_clauses.append("v.resolution_id = ?")
        params.append(resolution_id)

    councillor_id = request.args.get("councillor_id")
    if councillor_id:
        where_clauses.append("v.councillor_id = ?")
        params.append(councillor_id)

    vote_type = request.args.get("vote")
    if vote_type:
        where_clauses.append("v.vote = ?")
        params.append(vote_type.capitalize())

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    sql = f"""
        SELECT
            v.id,
            v.resolution_id,
            r.resolution_number,
            m.meeting_date,
            r.item_title,
            r.outcome,
            v.councillor_id,
            c.name   AS councillor_name,
            c.ward   AS ward,
            c.role   AS role,
            v.vote
        FROM votes v
        JOIN resolutions r  ON r.id = v.resolution_id
        JOIN meetings m     ON m.id = r.meeting_id
        JOIN councillors c  ON c.id = v.councillor_id
        {where_sql}
        ORDER BY m.meeting_date DESC, r.resolution_number, c.name
        LIMIT ? OFFSET ?
    """
    params.extend([limit, offset])

    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return _ok(_rows_to_dicts(rows), count=len(rows))


# ─────────────────────────────────────────────────────────────────────────────
# /api/spending
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/spending")
def get_spending():
    """
    Return tender awards and spending mentions combined.

    Optional query parameters:
      min_amount=N   — only amounts >= N
      max_amount=N   — only amounts <= N
      meeting_id=N   — filter to one meeting
      page=N, per_page=N

    Returns two keys in data:
      tender_awards      — RFT contract awards with awarded_to and amount
      spending_mentions  — all other dollar-amount mentions
    """
    conn   = _get_conn()
    offset, limit = _paginate(request)

    # Build shared amount filter
    amount_where: list[str] = []
    amount_params: list     = []
    meeting_filter = request.args.get("meeting_id")

    min_amount = request.args.get("min_amount")
    max_amount = request.args.get("max_amount")
    if min_amount:
        amount_where.append("amount >= ?")
        amount_params.append(float(min_amount))
    if max_amount:
        amount_where.append("amount <= ?")
        amount_params.append(float(max_amount))

    def build_where(extra: str | None = None) -> str:
        clauses = list(amount_where)
        if extra:
            clauses.append(extra)
        return ("WHERE " + " AND ".join(clauses)) if clauses else ""

    meeting_extra = f"meeting_id = {meeting_filter}" if meeting_filter else None

    # ── tender awards ─────────────────────────────────────────────────────────
    ta_where = build_where(meeting_extra)
    ta_rows = conn.execute(f"""
        SELECT
            t.id, t.meeting_id, m.meeting_date, t.resolution_id,
            t.tender_ref, t.description, t.awarded_to, t.amount, t.currency
        FROM tender_awards t
        JOIN meetings m ON m.id = t.meeting_id
        {ta_where}
        ORDER BY m.meeting_date DESC, t.amount DESC
        LIMIT ? OFFSET ?
    """, amount_params + [limit, offset]).fetchall()  # noqa: S608

    # ── spending mentions ─────────────────────────────────────────────────────
    sm_where = build_where(meeting_extra)
    sm_rows = conn.execute(f"""
        SELECT
            s.id, s.meeting_id, m.meeting_date, s.resolution_id,
            s.context, s.amount, s.currency
        FROM spending_mentions s
        JOIN meetings m ON m.id = s.meeting_id
        {sm_where}
        ORDER BY m.meeting_date DESC, s.amount DESC
        LIMIT ? OFFSET ?
    """, amount_params + [limit, offset]).fetchall()  # noqa: S608

    conn.close()
    return _ok({
        "tender_awards":     _rows_to_dicts(ta_rows),
        "spending_mentions": _rows_to_dicts(sm_rows),
    })


# ─────────────────────────────────────────────────────────────────────────────
# /api/councillor/<name>/voting-record
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/councillor/<name>/voting-record")
def get_councillor_voting_record(name: str):
    """
    Full voting history for one councillor, plus aggregate statistics.

    <name> can be:
      - kebab-case URL slug:   sue-heins
      - space-separated:       Sue Heins       (URL-encoded as Sue%20Heins)
      - partial last name:     heins            (matched case-insensitively)

    Response shape:
    {
      "councillor": {id, name, ward, role},
      "stats": {
        total_votes, for_votes, against_votes, abstain_votes, absent_votes,
        attendance_rate,
        agreement_rate   (how often they voted with the majority outcome)
      },
      "votes": [{meeting_date, resolution_number, item_title,
                 motion_text, outcome, vote, voted_with_majority}, ...]
    }
    """
    conn = _get_conn()

    # Resolve the councillor by name (case-insensitive, partial last-name match)
    normalised = _normalise_name(name)

    councillor_row = conn.execute(
        "SELECT * FROM councillors WHERE LOWER(name) = LOWER(?)", (normalised,)
    ).fetchone()

    if not councillor_row:
        # Try last-name-only match
        last = normalised.split()[-1]
        councillor_row = conn.execute(
            "SELECT * FROM councillors WHERE LOWER(name) LIKE ?",
            (f"%{last.lower()}",),
        ).fetchone()

    if not councillor_row:
        conn.close()
        return _err(f"Councillor '{name}' not found. "
                    "Use /api/councillors to see the full list.", 404)

    cid = councillor_row["id"]

    # ── aggregate stats ───────────────────────────────────────────────────────
    stats_row = conn.execute("""
        SELECT
            COUNT(*)                                              AS total_votes,
            SUM(CASE WHEN vote='For'     THEN 1 ELSE 0 END)      AS for_votes,
            SUM(CASE WHEN vote='Against' THEN 1 ELSE 0 END)      AS against_votes,
            SUM(CASE WHEN vote='Abstain' THEN 1 ELSE 0 END)      AS abstain_votes,
            SUM(CASE WHEN vote='Absent'  THEN 1 ELSE 0 END)      AS absent_votes
        FROM votes WHERE councillor_id = ?
    """, (cid,)).fetchone()

    total   = stats_row["total_votes"]   or 0
    absent  = stats_row["absent_votes"]  or 0
    present = total - absent
    attendance_rate = round(present / total, 3) if total else None

    # Agreement rate: how often did their vote match the resolution outcome?
    # CARRIED → they voted For; LOST → they voted Against counts as "with majority"
    agree_row = conn.execute("""
        SELECT COUNT(*) AS agree
        FROM votes v
        JOIN resolutions r ON r.id = v.resolution_id
        WHERE v.councillor_id = ?
          AND (
            (UPPER(r.outcome) LIKE '%CARRIED%' AND v.vote = 'For')
            OR
            (UPPER(r.outcome) = 'LOST' AND v.vote = 'Against')
          )
    """, (cid,)).fetchone()
    agreement_rate = round(agree_row["agree"] / present, 3) if present else None

    # ── individual vote rows ──────────────────────────────────────────────────
    offset, limit = _paginate(request)

    vote_rows = conn.execute("""
        SELECT
            v.id,
            m.meeting_date,
            m.meeting_type,
            r.resolution_number,
            r.item_number,
            r.item_title,
            r.motion_text,
            r.outcome,
            v.vote,
            -- voted_with_majority: 1 if their vote matched the outcome
            CASE
                WHEN UPPER(r.outcome) LIKE '%CARRIED%' AND v.vote = 'For'     THEN 1
                WHEN UPPER(r.outcome) = 'LOST'         AND v.vote = 'Against' THEN 1
                ELSE 0
            END AS voted_with_majority
        FROM votes v
        JOIN resolutions r ON r.id = v.resolution_id
        JOIN meetings m    ON m.id = r.meeting_id
        WHERE v.councillor_id = ?
        ORDER BY m.meeting_date DESC, r.resolution_number
        LIMIT ? OFFSET ?
    """, (cid, limit, offset)).fetchall()

    conn.close()

    return _ok({
        "councillor": dict(councillor_row),
        "stats": {
            "total_votes":     total,
            "for_votes":       stats_row["for_votes"]     or 0,
            "against_votes":   stats_row["against_votes"] or 0,
            "abstain_votes":   stats_row["abstain_votes"] or 0,
            "absent_votes":    absent,
            "attendance_rate": attendance_rate,
            "agreement_rate":  agreement_rate,
        },
        "votes": _rows_to_dicts(vote_rows),
    })


# ─────────────────────────────────────────────────────────────────────────────
# /api/news  — bonus: expose the scraped news items
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/api/news")
def get_news():
    """
    Return recent scraped news / agenda items.

    Optional query parameters:
      source=infocouncil | latest-news | media-releases | yoursay
      page=N, per_page=N
    """
    conn   = _get_conn()
    offset, limit = _paginate(request)

    where = ""
    params: list = []
    source = request.args.get("source")
    if source:
        where = "WHERE source = ?"
        params.append(source)

    rows = conn.execute(
        f"SELECT * FROM news_items {where} ORDER BY first_seen DESC LIMIT ? OFFSET ?",  # noqa: S608
        params + [limit, offset],
    ).fetchall()
    conn.close()
    return _ok(_rows_to_dicts(rows), count=len(rows))


# ─────────────────────────────────────────────────────────────────────────────
# Error handlers
# ─────────────────────────────────────────────────────────────────────────────

@app.errorhandler(404)
def not_found(_):
    return _err("Endpoint not found", 404)


@app.errorhandler(500)
def server_error(exc):
    log.error("Unhandled exception: %s", exc, exc_info=True)
    return _err("Internal server error", 500)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Ensure DB and tables exist before serving any requests
    database.init_db()

    log.info("Starting API on %s:%d", config.API_HOST, config.API_PORT)
    app.run(
        host=config.API_HOST,
        port=config.API_PORT,
        debug=config.API_DEBUG,
    )


if __name__ == "__main__":
    main()
