"""班组报表与汇总导出（只读）。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.casting import jobs as job_svc
from backend.casting import vacuum as vacuum_svc


def daily_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    buckets = job_svc.metrics_buckets(conn)
    trials = conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE is_trial = 1"
    ).fetchone()[0]
    scrap = conn.execute(
        "SELECT COUNT(*) FROM casting_jobs WHERE status IN ('整模报废','影子隔离')"
    ).fetchone()[0]
    recon = vacuum_svc.reconciliation(conn)
    return {
        "buckets": buckets,
        "trial_jobs": int(trials),
        "scrap_or_shadow": int(scrap),
        # 报表侧真空闸账：未达线/影子候浇一律不计入已浇，杜绝报表假绿。
        "vacuum": {
            "redline_kpa": recon["redline_kpa"],
            "poured_count": recon["poured_count"],
            "poured_family_jobs": recon["poured_family_jobs"],
            "shadow_count": recon["shadow_jobs"],
            "scrap_count": recon["scrap_jobs"],
            "under_line_open_jobs": recon["under_line_open_jobs"],
            "noncompliant_poured_jobs": recon["noncompliant_poured_jobs"],
            "green_lamps": recon["green_lamps"],
            "red_lamps": recon["red_lamps"],
            "consistent": recon["consistent"],
        },
    }


def mold_utilization(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.mold_code, m.status, COUNT(c.id) AS claim_count
        FROM molds m
        LEFT JOIN mold_claims c ON c.mold_id = m.id
        GROUP BY m.id
        ORDER BY claim_count DESC
        """
    ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def pail_turnover(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT pail_code, gross_kg, remain_kg,
               ROUND(100.0 * remain_kg / gross_kg, 1) AS remain_pct
        FROM resin_pails
        ORDER BY remain_pct ASC
        """
    ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def bay_heatmap(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT bay_code, zone, status, probe_ok, target_c
        FROM cure_bays ORDER BY zone, bay_code
        """
    ).fetchall()
    out = []
    for r in rows:
        row = {k: r[k] for k in r.keys()}
        row["heat"] = 1.0 if r["status"] == "固化中" else 0.2
        if not int(r["probe_ok"]):
            row["heat"] = 0.0
        out.append(row)
    return out


def compose_shift_report(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "summary": daily_summary(conn),
        "vacuum_gate": vacuum_svc.reconciliation(conn),
        "molds": mold_utilization(conn),
        "pails": pail_turnover(conn),
        "bays": bay_heatmap(conn),
    }
