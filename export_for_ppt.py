#!/usr/bin/env python3
"""Export council voting data to CSVs for PowerPoint presentation."""

import csv
import db as database

database.init_db()
conn = database.get_conn()

# ── 1. Councillor summary ─────────────────────────────────────────────────────
rows = conn.execute("""
    SELECT
        c.name,
        c.ward,
        c.role,
        COUNT(v.id)                                         AS total_votes,
        SUM(v.vote = 'For')                                 AS for_votes,
        SUM(v.vote = 'Against')                             AS against_votes,
        SUM(v.vote = 'Absent')                              AS absent_votes,
        SUM(v.vote = 'Abstain')                             AS abstain_votes,
        ROUND(100.0 * SUM(v.vote != 'Absent')
              / NULLIF(COUNT(v.id), 0), 1)                  AS attendance_pct,
        ROUND(100.0 * SUM(v.vote = 'For')
              / NULLIF(SUM(v.vote IN ('For','Against')), 0), 1) AS yes_rate_pct
    FROM councillors c
    LEFT JOIN votes v ON v.councillor_id = c.id
    WHERE c.active = 1
    GROUP BY c.id
    ORDER BY c.ward, c.name
""").fetchall()

with open("export_councillors.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["Name", "Ward", "Role", "Total Votes", "For", "Against",
                "Absent", "Abstain", "Attendance %", "Yes Rate %"])
    for r in rows:
        w.writerow(list(r))
print(f"export_councillors.csv  — {len(rows)} councillors")

# ── 2. Resolution outcomes summary ───────────────────────────────────────────
rows = conn.execute("""
    SELECT
        m.meeting_date,
        r.resolution_number,
        r.item_number,
        r.item_title,
        r.outcome,
        mover.name   AS mover,
        mover.ward        AS mover_ward,
        sec.name     AS seconder,
        SUM(v.vote = 'For')      AS for_count,
        SUM(v.vote = 'Against')  AS against_count,
        SUM(v.vote = 'Absent')   AS absent_count
    FROM resolutions r
    JOIN meetings m ON m.id = r.meeting_id
    LEFT JOIN councillors mover ON mover.id = r.mover_id
    LEFT JOIN councillors sec   ON sec.id   = r.seconder_id
    LEFT JOIN votes v ON v.resolution_id = r.id
    GROUP BY r.id
    ORDER BY m.meeting_date, r.resolution_number
""").fetchall()

with open("export_resolutions.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["Meeting Date", "Resolution No.", "Item No.", "Item Title",
                "Outcome", "Mover", "Mover Ward", "Seconder",
                "For", "Against", "Absent"])
    for r in rows:
        w.writerow(list(r))
print(f"export_resolutions.csv  — {len(rows)} resolutions")

# ── 3. Full vote matrix (councillor × resolution) ────────────────────────────
# One row per vote — useful for pivot tables / heat maps in the PPT
rows = conn.execute("""
    SELECT
        m.meeting_date,
        r.resolution_number,
        r.item_title,
        r.outcome,
        c.name     AS councillor,
        c.ward,
        v.vote
    FROM votes v
    JOIN resolutions r  ON r.id = v.resolution_id
    JOIN meetings m     ON m.id = r.meeting_id
    JOIN councillors c  ON c.id = v.councillor_id
    ORDER BY m.meeting_date, r.resolution_number, c.ward, c.name
""").fetchall()

with open("export_votes_detail.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["Meeting Date", "Resolution No.", "Item Title", "Outcome",
                "Councillor", "Ward", "Vote"])
    for r in rows:
        w.writerow(list(r))
print(f"export_votes_detail.csv — {len(rows)} individual votes")

# ── 4. Councillor agreement / dissent (how often each councillor voted Against
#       on resolutions that were ultimately CARRIED) ──────────────────────────
rows = conn.execute("""
    SELECT
        c.name,
        c.ward,
        c.role,
        COUNT(v.id)                                              AS carried_votes,
        SUM(v.vote = 'For')                                      AS voted_for,
        SUM(v.vote = 'Against')                                  AS dissented,
        ROUND(100.0 * SUM(v.vote = 'Against')
              / NULLIF(COUNT(v.id), 0), 1)                       AS dissent_rate_pct
    FROM votes v
    JOIN resolutions r ON r.id = v.resolution_id
    JOIN councillors c ON c.id = v.councillor_id
    WHERE r.outcome IN ('CARRIED', 'CARRIED BY EXCEPTION')
      AND v.vote IN ('For', 'Against')
    GROUP BY c.id
    ORDER BY dissent_rate_pct DESC
""").fetchall()

with open("export_dissent.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["Name", "Ward", "Role", "Carried Resolutions Voted On",
                "Voted For", "Dissented (Against)", "Dissent Rate %"])
    for r in rows:
        w.writerow(list(r))
print(f"export_dissent.csv      — {len(rows)} councillors ranked by dissent rate")

# ── 5. Tender awards ──────────────────────────────────────────────────────────
rows = conn.execute("""
    SELECT
        m.meeting_date,
        t.tender_ref,
        t.awarded_to,
        t.amount,
        t.description
    FROM tender_awards t
    JOIN meetings m ON m.id = t.meeting_id
    ORDER BY t.amount DESC NULLS LAST
""").fetchall()

with open("export_tenders.csv", "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["Meeting Date", "RFT Reference", "Awarded To", "Amount ($)", "Description"])
    for r in rows:
        w.writerow(list(r))
print(f"export_tenders.csv      — {len(rows)} tender awards")

conn.close()
print("\nAll CSVs written to the project folder.")
