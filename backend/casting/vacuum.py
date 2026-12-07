"""真空闸口、权威表计与指标台真空灯对账（resincast-01）。

正确性口径（全仓只留这一种，不与「影子候浇升正」混用）：
  * 真空未达红线（85 kPa）或真空线未就绪 → 开浇注在同一数据库事务内
    失败回滚，正式开浇账（casting_jobs 状态 / pour_events '开浇' /
    pour_valves 阀态）零增；
  * 真空读数以 ``vacuum_gauges`` 表计为权威（表针），请求体里的
    ``vacuum_kpa`` 只做正数校验，不能顶替表计——学徒不得用手托表针；
  * ``影子隔离`` / 影子候浇记录永远不算已开浇、不亮绿灯，只在对账中
    单独计数并从已浇口径剔除。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend import validators as vld
from backend.db import utc_now
from backend.mold_catalog import suggest_vacuum
from backend.rules import RuleError

#: 上盖罩壳 MOLD-C-03 题面红线：85 kPa（全仓硬下限同源）。
REDLINE_KPA = float(vld.VACUUM_HARD_MIN_KPA)

LAMP_GREEN = "green"
LAMP_RED = "red"
VALVE_OPEN = "开启"
VALVE_CLOSED = "关闭"
OPEN_EVENT_TYPE = "开浇"

POURED_FAMILY_STATUSES = ("在浇注", "固化中", "待脱模", "合格待出")
SHADOW_STATUS = "影子隔离"
SCRAP_STATUS = "整模报废"


def get_gauge(conn: sqlite3.Connection, mold_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM vacuum_gauges WHERE mold_id = ?", (mold_id,)
    ).fetchone()


def ensure_telemetry(conn: sqlite3.Connection) -> None:
    """幂等补齐表计、阀态与历史正式开浇账（bootstrap 时调用）。"""
    molds = conn.execute(
        "SELECT id, mold_code, vacuum_line_ok FROM molds ORDER BY id"
    ).fetchall()

    # 1) 每模一条权威表计；种子已显式给出 MOLD-C-03=72/未就绪。
    for m in molds:
        if get_gauge(conn, int(m["id"])) is None:
            conn.execute(
                """
                INSERT INTO vacuum_gauges
                  (mold_id, kpa, line_ready, needle_held, source, updated_at)
                VALUES (?, ?, ?, 0, 'catalog-default', ?)
                """,
                (
                    int(m["id"]),
                    suggest_vacuum(m["mold_code"]),
                    int(m["vacuum_line_ok"]),
                    utc_now(),
                ),
            )

    # 2) 每模一个浇口阀执行态，默认关闭。
    for m in molds:
        conn.execute(
            "INSERT OR IGNORE INTO pour_valves (mold_id, state) VALUES (?, ?)",
            (int(m["id"]), VALVE_CLOSED),
        )

    # 3) 历史已过闸的浇注族工单补登正式「开浇」账行（幂等）。
    history = conn.execute(
        f"""
        SELECT id, vacuum_kpa, updated_at, operator
        FROM casting_jobs
        WHERE status IN ({",".join("?" * len(POURED_FAMILY_STATUSES))})
          AND vacuum_kpa >= ? AND clamp_ok = 1
        """,
        (*POURED_FAMILY_STATUSES, REDLINE_KPA),
    ).fetchall()
    for j in history:
        exists = conn.execute(
            "SELECT 1 FROM pour_events WHERE job_id = ? AND event_type = ?",
            (int(j["id"]), OPEN_EVENT_TYPE),
        ).fetchone()
        if not exists:
            conn.execute(
                """
                INSERT INTO pour_events
                  (job_id, event_type, detail, recorded_at, operator)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    int(j["id"]),
                    OPEN_EVENT_TYPE,
                    f"真空 {float(j['vacuum_kpa']):g} kPa 过线核对通过（历史台账补登）",
                    j["updated_at"],
                    j["operator"] or "system",
                ),
            )

    # 4) 当前正在浇注且过闸的模具，阀态同步为开启（与开浇账同数）。
    active = conn.execute(
        f"""
        SELECT m.id AS mold_id, j.vacuum_kpa AS kpa,
               j.updated_at AS at, j.operator AS op
        FROM casting_jobs j
        JOIN molds m ON m.id = j.mold_id
        WHERE j.status = '在浇注'
          AND j.vacuum_kpa >= ? AND j.clamp_ok = 1
        """,
        (REDLINE_KPA,),
    ).fetchall()
    for a in active:
        conn.execute(
            """
            INSERT INTO pour_valves (mold_id, state, last_kpa, opened_at, opened_by)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(mold_id) DO UPDATE SET
              state = excluded.state,
              last_kpa = excluded.last_kpa,
              opened_at = excluded.opened_at,
              opened_by = excluded.opened_by
            """,
            (
                int(a["mold_id"]),
                VALVE_OPEN,
                float(a["kpa"]),
                a["at"],
                a["op"] or "system",
            ),
        )
    conn.commit()


def evaluate_gate(
    conn: sqlite3.Connection,
    mold: sqlite3.Row | dict[str, Any],
    reported_kpa: float,
) -> float:
    """真空闸口核对，返回应落账的权威读数；不达标抛 RuleError。

    表计存在时以表针读数为准（请求报数仅通过正数校验，不能替代）；
    无表计记录的母仓/外部库退化为使用请求读数，但模具线状态仍硬性拦截。
    """
    mold_id = int(mold["id"])
    line_ready = int(mold["vacuum_line_ok"]) == 1
    gauge = get_gauge(conn, mold_id)
    if gauge is not None:
        kpa = float(gauge["kpa"])
        line_ready = line_ready and int(gauge["line_ready"]) == 1
    else:
        kpa = float(reported_kpa)

    if not line_ready:
        raise RuleError(f"真空线未就绪，禁止开浇注（{mold['mold_code']}）")
    return vld.check_vacuum_reading(kpa)


def record_open(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    kpa: float,
    operator: str,
    now: str | None = None,
) -> None:
    """在开浇事务内追加正式开浇账行并把浇口阀置为开启（不自行提交）。"""
    ts = now or utc_now()
    conn.execute(
        """
        INSERT INTO pour_events
          (job_id, event_type, detail, recorded_at, operator)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            job_id,
            OPEN_EVENT_TYPE,
            f"真空 {kpa:g} kPa 过线核对通过；浇口阀开启",
            ts,
            operator,
        ),
    )
    conn.execute(
        """
        INSERT INTO pour_valves (mold_id, state, last_kpa, opened_at, opened_by)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(mold_id) DO UPDATE SET
          state = excluded.state,
          last_kpa = excluded.last_kpa,
          opened_at = excluded.opened_at,
          opened_by = excluded.opened_by
        """,
        (mold_id, VALVE_OPEN, float(kpa), ts, operator),
    )


def list_lamps(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.id AS mold_id, m.mold_code, m.cavity_name,
               m.vacuum_line_ok,
               g.kpa AS gauge_kpa, g.line_ready AS gauge_line_ready,
               g.needle_held, g.source AS gauge_source, g.updated_at AS gauge_at,
               v.state AS valve_state
        FROM molds m
        LEFT JOIN vacuum_gauges g ON g.mold_id = m.id
        LEFT JOIN pour_valves v ON v.mold_id = m.id
        ORDER BY m.mold_code
        """
    ).fetchall()
    lamps: list[dict[str, Any]] = []
    for r in rows:
        line_ready = int(r["vacuum_line_ok"]) == 1
        kpa = float(r["gauge_kpa"]) if r["gauge_kpa"] is not None else 0.0
        if r["gauge_line_ready"] is not None:
            line_ready = line_ready and int(r["gauge_line_ready"]) == 1
        is_green = line_ready and kpa >= REDLINE_KPA
        lamps.append(
            {
                "mold_id": int(r["mold_id"]),
                "mold_code": r["mold_code"],
                "cavity_name": r["cavity_name"],
                "kpa": round(kpa, 1),
                "redline_kpa": REDLINE_KPA,
                "line_ready": bool(line_ready),
                "needle_held": bool(int(r["needle_held"] or 0)),
                "lamp": LAMP_GREEN if is_green else LAMP_RED,
                "valve": r["valve_state"] or VALVE_CLOSED,
                "gauge_source": r["gauge_source"],
                "gauge_at": r["gauge_at"],
            }
        )
    return lamps


def _count_status(conn: sqlite3.Connection, *statuses: str) -> int:
    placeholders = ",".join("?" * len(statuses))
    return int(
        conn.execute(
            f"SELECT COUNT(*) AS c FROM casting_jobs WHERE status IN ({placeholders})",
            statuses,
        ).fetchone()["c"]
    )


def reconciliation(conn: sqlite3.Connection) -> dict[str, Any]:
    """指标台/报表共用的真空灯 ↔ 开浇账对账口径。"""
    lamps = list_lamps(conn)
    formal_open_lines = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM pour_events WHERE event_type = ?",
            (OPEN_EVENT_TYPE,),
        ).fetchone()["c"]
    )
    formal_open_jobs = int(
        conn.execute(
            "SELECT COUNT(DISTINCT job_id) AS c FROM pour_events WHERE event_type = ?",
            (OPEN_EVENT_TYPE,),
        ).fetchone()["c"]
    )
    pouring_jobs = _count_status(conn, "在浇注")
    family_jobs = _count_status(conn, *POURED_FAMILY_STATUSES)
    shadow_jobs = _count_status(conn, SHADOW_STATUS)
    scrap_jobs = _count_status(conn, SCRAP_STATUS)

    under_line_open_jobs = int(
        conn.execute(
            """
            SELECT COUNT(DISTINCT e.job_id) AS c
            FROM pour_events e
            JOIN casting_jobs j ON j.id = e.job_id
            WHERE e.event_type = ? AND j.vacuum_kpa < ?
            """,
            (OPEN_EVENT_TYPE, REDLINE_KPA),
        ).fetchone()["c"]
    )
    noncompliant_poured = int(
        conn.execute(
            f"""
            SELECT COUNT(*) AS c FROM casting_jobs
            WHERE status IN ({",".join("?" * len(POURED_FAMILY_STATUSES))})
              AND (vacuum_kpa < ? OR clamp_ok = 0)
            """,
            (*POURED_FAMILY_STATUSES, REDLINE_KPA),
        ).fetchone()["c"]
    )
    green_lamps = sum(1 for l in lamps if l["lamp"] == LAMP_GREEN)
    red_lamps = len(lamps) - green_lamps
    valves_open = sum(1 for l in lamps if l["valve"] == VALVE_OPEN)
    consistent = under_line_open_jobs == 0 and noncompliant_poured == 0
    return {
        "redline_kpa": REDLINE_KPA,
        "lamps": lamps,
        "green_lamps": green_lamps,
        "red_lamps": red_lamps,
        "valves_open": valves_open,
        "formal_open_lines": formal_open_lines,
        "formal_open_jobs": formal_open_jobs,
        "pouring_jobs": pouring_jobs,
        "poured_family_jobs": family_jobs,
        # 报表「已浇」口径：浇注族且真空过线、合模到位（未达线/影子一律剔除）。
        "poured_count": family_jobs - noncompliant_poured,
        "shadow_jobs": shadow_jobs,
        "scrap_jobs": scrap_jobs,
        "under_line_open_jobs": under_line_open_jobs,
        "noncompliant_poured_jobs": noncompliant_poured,
        "consistent": bool(consistent),
    }
