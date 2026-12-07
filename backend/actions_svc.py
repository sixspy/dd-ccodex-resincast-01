"""动作向 API：开浇注、占模具、状态推进。"""
from __future__ import annotations

import sqlite3
from typing import Any

from backend.casting import jobs as job_svc
from backend.casting import vacuum as vacuum_svc
from backend.config import (
    JOB_STATUS_CURING,
    JOB_STATUS_DEMOLD,
    JOB_STATUS_DRAFT,
    JOB_STATUS_POURING,
    JOB_STATUS_SCRAP,
    JOB_STATUS_SHADOW,
)
from backend.cure import bays as bay_svc
from backend.db import immediate_transaction, utc_now
from backend.inventory import pails as pail_svc
from backend.rules import RuleError, require_non_empty, require_positive
from backend import validators as vld


def claim_mold(
    conn: sqlite3.Connection,
    *,
    mold_id: int,
    job_id: int,
    lane: str,
    operator: str,
) -> dict[str, Any]:
    lane_val = vld.lint_lane(require_non_empty(lane, "车道不能为空"))
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    job = job_svc.get_job(conn, job_id)
    if int(job["mold_id"]) != int(mold_id):
        raise RuleError("工单与模具不匹配")
    try:
        # 「先查后插」收进 BEGIN IMMEDIATE：同模并发占用在此串行化；
        # 部分唯一索引 idx_claims_active_unique 作为最终兜底锁。
        with immediate_transaction(conn):
            active = conn.execute(
                """
                SELECT * FROM mold_claims
                WHERE mold_id = ? AND active = 1 AND job_id <> ?
                """,
                (mold_id, job_id),
            ).fetchone()
            if active:
                raise RuleError("同模具双路抢占用：已有活动占用")
            own = conn.execute(
                """
                SELECT * FROM mold_claims
                WHERE mold_id = ? AND job_id = ? AND active = 1
                """,
                (mold_id, job_id),
            ).fetchone()
            if own:
                return {"ok": True, "claim_id": own["id"], "message": "已占用"}
            now = utc_now()
            cur = conn.execute(
                """
                INSERT INTO mold_claims (mold_id, job_id, lane, claimed_by, claimed_at, active)
                VALUES (?,?,?,?,?,1)
                """,
                (mold_id, job_id, lane_val, operator, now),
            )
            conn.execute(
                "UPDATE molds SET status = '占用', last_job_id = ? WHERE id = ?",
                (job_id, mold_id),
            )
            job_svc.append_timeline(conn, job_id, "占模", f"模具 {mold['mold_code']} 车道 {lane_val}")
            return {"ok": True, "claim_id": cur.lastrowid}
    except sqlite3.IntegrityError as e:
        # 并发双击撞部分唯一索引：按争抢失败处理，绝不双双占成。
        raise RuleError("同模具双路抢占用：已有活动占用") from e


def release_mold_claim(conn: sqlite3.Connection, job_id: int, operator: str) -> None:
    rows = conn.execute(
        "SELECT * FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
    ).fetchall()
    if not rows:
        return
    now = utc_now()
    for row in rows:
        conn.execute(
            """
            UPDATE mold_claims SET active = 0, released_at = ? WHERE id = ?
            """,
            (now, row["id"]),
        )
        conn.execute(
            "UPDATE molds SET status = '空闲' WHERE id = ?", (row["mold_id"],)
        )
    job_svc.append_timeline(conn, job_id, "释模", "模具占用已释放")
    conn.commit()


def start_pour(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    vacuum_kpa: float,
    clamp_ok: bool,
    operator: str,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_DRAFT, JOB_STATUS_POURING):
        raise RuleError("当前状态不允许开浇注")
    mold = conn.execute("SELECT * FROM molds WHERE id = ?", (job["mold_id"],)).fetchone()
    if not mold:
        raise RuleError("模具不存在")
    # 请求报数先做正数校验；红线核对与权威表计核对都在下方同一事务内完成。
    reported = require_positive(vacuum_kpa, "真空度读数无效")

    # 甲口径：开浇许可 + 真空表针过线核对 + 正式开浇落账收进同一事务。
    # 任一门禁失败 → 回滚，正式开浇记录（工单状态/开浇账行/阀态/时间线）零改。
    with immediate_transaction(conn):
        locked_mold = conn.execute(
            "SELECT * FROM molds WHERE id = ?", (mold["id"],)
        ).fetchone()
        # 第一道：请求上报读数本身须过 85 红线（字段级闸门）。
        vld.check_vacuum_reading(reported)
        # 终判：以权威表计 vacuum_gauges 为准（防手托表针/虚报），返回落账读数。
        vac = vacuum_svc.evaluate_gate(conn, locked_mold, reported)
        claim = conn.execute(
            "SELECT id FROM mold_claims WHERE job_id = ? AND active = 1", (job_id,)
        ).fetchone()
        if not claim:
            raise RuleError("须先占模具再开浇注")
        if not clamp_ok or not int(locked_mold["clamp_sensor_ok"]):
            raise RuleError("模具未合模到位禁开浇注")
        now = utc_now()
        conn.execute(
            """
            UPDATE casting_jobs
            SET status = ?, vacuum_kpa = ?, clamp_ok = 1, updated_at = ?, operator = ?
            WHERE id = ?
            """,
            (JOB_STATUS_POURING, vac, now, operator, job_id),
        )
        job_svc.append_timeline(conn, job_id, "开浇注", f"真空 {vac:g} kPa 过线核对，浇口阀开启")
        vacuum_svc.record_open(
            conn,
            mold_id=int(locked_mold["id"]),
            job_id=job_id,
            kpa=vac,
            operator=operator,
            now=now,
        )
    return job_svc.get_job(conn, job_id)


def record_pour_weight(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    pour_weight_g: float,
    return_weight_g: float | None,
    operator: str,
    same_pen: bool = True,
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("仅浇注中可记重量")
    if not int(job["clamp_ok"]):
        raise RuleError("模具未合模到位禁记浇注重量")
    pw = vld.check_pour_weight(require_positive(pour_weight_g, "浇注重量须为正"))
    rw = 0.0
    if return_weight_g is not None:
        rw = require_positive(return_weight_g, "回称重量须为正")
        if not same_pen:
            raise RuleError("浇注重量与余料回称须同笔对齐")
    if int(job["archived"]):
        raise RuleError("浇注归档后禁改配比点")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs
        SET pour_weight_g = ?, return_weight_g = ?, updated_at = ?, operator = ?
        WHERE id = ?
        """,
        (pw, rw, now, operator, job_id),
    )
    if job.get("pail_id"):
        used_kg = pw / 1000.0
        pail_svc.deduct_remain(conn, int(job["pail_id"]), used_kg, operator)
    job_svc.append_timeline(conn, job_id, "称重", f"浇注 {pw}g 回称 {rw}g")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def enter_curing(
    conn: sqlite3.Connection, job_id: int, bay_id: int, operator: str
) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_POURING:
        raise RuleError("须先完成浇注段")
    if float(job["pour_weight_g"]) <= 0:
        raise RuleError("缺少浇注重量")
    now = utc_now()
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_CURING, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "固化", "进入固化计时")
    conn.commit()
    bay_svc.assign_job_to_bay(conn, bay_id=bay_id, job_id=job_id, operator=operator)
    return job_svc.get_job(conn, job_id)


def enter_demold(conn: sqlite3.Connection, job_id: int, operator: str) -> dict[str, Any]:
    job = job_svc.get_job(conn, job_id)
    if job["status"] != JOB_STATUS_CURING:
        raise RuleError("须固化完成后方可待脱模")
    now = utc_now()
    if job.get("bay_id"):
        bay_svc.release_bay(conn, int(job["bay_id"]), operator)
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ? WHERE id = ?
        """,
        (JOB_STATUS_DEMOLD, now, operator, job_id),
    )
    job_svc.append_timeline(conn, job_id, "待脱模", "固化结束等待脱模")
    conn.commit()
    return job_svc.get_job(conn, job_id)


def handle_wrong_pour(
    conn: sqlite3.Connection,
    job_id: int,
    *,
    mode: str,
    operator: str,
) -> dict[str, Any]:
    """错浇处置：整模报废或影子隔离择一。"""
    job = job_svc.get_job(conn, job_id)
    if job["status"] not in (JOB_STATUS_POURING, JOB_STATUS_CURING):
        raise RuleError("错浇处置仅适用于浇注或固化段")
    if mode not in ("scrap", "shadow"):
        raise RuleError("须选择整模报废或影子隔离")
    now = utc_now()
    st = JOB_STATUS_SCRAP if mode == "scrap" else JOB_STATUS_SHADOW
    conn.execute(
        """
        UPDATE casting_jobs SET status = ?, updated_at = ?, operator = ?, note = ?
        WHERE id = ?
        """,
        (st, now, operator, f"错浇处置:{mode}", job_id),
    )
    release_mold_claim(conn, job_id, operator)
    job_svc.append_timeline(conn, job_id, "错浇", st)
    conn.commit()
    return job_svc.get_job(conn, job_id)


def pre_demold_gate_for_next(
    conn: sqlite3.Connection, mold_id: int, operator: str
) -> None:
    """脱模未点检禁开下一模：检查同模具上一工单。"""
    mold = conn.execute("SELECT last_job_id FROM molds WHERE id = ?", (mold_id,)).fetchone()
    if not mold or not mold["last_job_id"]:
        return
    prev = conn.execute(
        "SELECT demold_checked, status FROM casting_jobs WHERE id = ?",
        (mold["last_job_id"],),
    ).fetchone()
    if not prev:
        return
    if prev["status"] == JOB_STATUS_DEMOLD and not int(prev["demold_checked"]):
        raise RuleError("脱模未点检禁开下一模")