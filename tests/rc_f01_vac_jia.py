"""resincast-01 · 甲写法失败测。

主链路口径（唯一正确性口径，甲）：
  上盖罩壳 MOLD-C-03 的「开浇许可」与「真空表针过线核对」收进同一数据库事务；
  表针停在 72 kPa（红线 85 kPa）、真空线未就绪时，事务提交失败并回滚，
  浇注正式开浇记录（casting_jobs 正式状态 + pour_events 开浇账行 + 浇口阀态）零改。

本文件盯动作写口服务 backend.actions_svc.start_pour：
  负压不足时不得追加正式开浇行、不得打开浇口阀、不得提前占固化房位/扣料桶。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.main as main
from backend import actions_svc, reports_svc  # noqa: F401 (reports 供跨层对照)
from backend.casting import jobs as job_svc
from backend.db import bootstrap
from backend.portal import auth
from backend.rules import RuleError

RED_LINE_KPA = 85.0
C03_CODE = "MOLD-C-03"


@pytest.fixture()
def conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    c = bootstrap(Path(path))
    try:
        yield c
    finally:
        c.close()
        Path(path).unlink(missing_ok=True)


def _c03(conn) -> dict:
    row = conn.execute(
        "SELECT * FROM molds WHERE mold_code = ?", (C03_CODE,)
    ).fetchone()
    assert row is not None, "种子必须包含 MOLD-C-03 上盖罩壳"
    return dict(row)


def _open_c03_draft(conn, code: str, lane: str = "A") -> tuple[dict, dict]:
    """建一张 MOLD-C-03 罩壳工单并完成占模（开浇前的合法前置）。"""
    mold = _c03(conn)
    job = job_svc.create_draft_job(
        conn,
        job_code=code,
        mold_id=int(mold["id"]),
        recipe_id=3,  # CLR-09 透明浇材（罩壳）
        pail_id=3,    # PAIL-C03 脱气柜料桶
        is_trial=False,
        operator="cast01",
        note="resincast-01 夜班复现",
    )
    actions_svc.claim_mold(
        conn,
        mold_id=int(mold["id"]),
        job_id=int(job["id"]),
        lane=lane,
        operator="cast01",
    )
    return mold, job_svc.get_job(conn, int(job["id"]))


def _open_ledger_count(conn, job_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM pour_events WHERE job_id = ? AND event_type = '开浇'",
        (job_id,),
    ).fetchone()["c"]


def _timeline_count(conn, job_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS c FROM job_timeline WHERE job_id = ?", (job_id,)
    ).fetchone()["c"]


def _valve_state(conn, mold_id: int) -> str:
    row = conn.execute(
        "SELECT state FROM pour_valves WHERE mold_id = ?", (mold_id,)
    ).fetchone()
    return row["state"] if row else "<无阀态表>"


def test_reproduce_c03_line_not_ready_gauge_stuck_at_72(conn):
    """题面复现锚点：MOLD-C-03 真空线未就绪，表针读数停在 72 kPa < 85 红线。"""
    mold = _c03(conn)
    assert int(mold["vacuum_line_ok"]) == 0, "MOLD-C-03 种子应为真空线未就绪"
    gauge = conn.execute(
        "SELECT * FROM vacuum_gauges WHERE mold_id = ?", (mold["id"],)
    ).fetchone()
    assert gauge is not None, "必须有权威真空表计读数表 vacuum_gauges"
    assert float(gauge["kpa"]) == 72.0
    assert float(gauge["kpa"]) < RED_LINE_KPA
    assert int(gauge["line_ready"]) == 0
    assert int(gauge["needle_held"]) == 0, "表计不得存在被手托/人为压制标记"
    assert _valve_state(conn, int(mold["id"])) == "关闭"


def test_jia_insufficient_vacuum_raises_and_formal_open_record_zero_change(conn):
    """甲口径核心：72 kPa 开浇必须失败，正式开浇账零增。"""
    mold, job = _open_c03_draft(conn, "RC-F01-JIA-ZERO")
    jid = int(job["id"])
    mold_id = int(mold["id"])

    status_before = job["status"]
    vac_before = float(job["vacuum_kpa"])
    clamp_before = int(job["clamp_ok"])
    ledger_before = _open_ledger_count(conn, jid)
    tl_before = _timeline_count(conn, jid)
    pail_before = float(
        conn.execute("SELECT remain_kg FROM resin_pails WHERE id = 3").fetchone()["remain_kg"]
    )
    bays_before = [
        dict(r)
        for r in conn.execute(
            "SELECT id, status, current_job_id FROM cure_bays ORDER BY id"
        ).fetchall()
    ]

    with pytest.raises(RuleError) as exc:
        actions_svc.start_pour(
            conn,
            job_id=jid,
            vacuum_kpa=72.0,
            clamp_ok=True,
            operator="cast01",
        )
    assert "真空" in str(exc.value)

    # 正式工单行：仍是未开（待开浇注），真空/合模字段不得被写入
    after = job_svc.get_job(conn, jid)
    assert after["status"] == status_before == "待开浇注"
    assert float(after["vacuum_kpa"]) == vac_before == 0.0
    assert int(after["clamp_ok"]) == clamp_before == 0

    # 正式开浇账行：零追加；时间线不得出现“开浇注”
    assert _open_ledger_count(conn, jid) == ledger_before == 0
    assert _timeline_count(conn, jid) == tl_before
    assert not conn.execute(
        "SELECT 1 FROM job_timeline WHERE job_id = ? AND phase = '开浇注'", (jid,)
    ).fetchone()

    # 浇口阀保持关闭（表针不到线，阀不得动作）
    assert _valve_state(conn, mold_id) == "关闭"

    # 不得提前占固化房位、不得扣料桶
    bays_after = [
        dict(r)
        for r in conn.execute(
            "SELECT id, status, current_job_id FROM cure_bays ORDER BY id"
        ).fetchall()
    ]
    assert bays_after == bays_before
    pail_after = float(
        conn.execute("SELECT remain_kg FROM resin_pails WHERE id = 3").fetchone()["remain_kg"]
    )
    assert pail_after == pail_before == 3.6

    # 失败事务回滚后连接仍可用，且没有残留未提交写入
    assert conn.execute("SELECT COUNT(*) FROM casting_jobs").fetchone()[0] >= 5


def test_jia_hand_holding_needle_or_spoofed_report_cannot_open(conn):
    """学徒不得用手托表针：请求虚报 99 kPa，但权威表计仍是 72，照样禁开。"""
    mold, job = _open_c03_draft(conn, "RC-F01-JIA-SPOOF")
    jid = int(job["id"])
    with pytest.raises(RuleError):
        actions_svc.start_pour(
            conn,
            job_id=jid,
            vacuum_kpa=99.0,  # 表单虚报 / 手托表针
            clamp_ok=True,
            operator="cast01",
        )
    after = job_svc.get_job(conn, jid)
    assert after["status"] == "待开浇注"
    assert _open_ledger_count(conn, jid) == 0
    assert _valve_state(conn, int(mold["id"])) == "关闭"


def test_jia_http_endpoint_returns_400_and_leaves_zero_ledger(conn, monkeypatch):
    """动作写口 API：负压不足返回 400，且正式开浇账零增。"""
    _, job = _open_c03_draft(conn, "RC-F01-JIA-HTTP")
    jid = int(job["id"])
    token = auth.login(conn, "cast01", "cast01")["token"]
    monkeypatch.setattr(main, "conn", lambda: conn)

    with TestClient(main.app) as client:
        r = client.post(
            "/api/actions/pour",
            headers={"X-Token": token},
            json={"job_id": jid, "vacuum_kpa": 72.0, "clamp_ok": True},
        )
    assert r.status_code == 400, r.text
    assert "真空" in r.json()["error"]
    assert _open_ledger_count(conn, jid) == 0
    assert job_svc.get_job(conn, jid)["status"] == "待开浇注"


def test_jia_line_repaired_then_atomic_open_writes_one_formal_row_and_opens_valve(conn):
    """红线恢复（检修，非手托）后同一甲事务成功：恰好一笔正式开浇账、阀开启。"""
    mold, job = _open_c03_draft(conn, "RC-F01-JIA-RECOVER")
    jid = int(job["id"])
    mold_id = int(mold["id"])

    # 模拟白班检修真空线、表针回到 88 kPa（权威表计更新，而非 API 虚报）
    conn.execute("UPDATE molds SET vacuum_line_ok = 1 WHERE id = ?", (mold_id,))
    conn.execute(
        "UPDATE vacuum_gauges SET kpa = 88.0, line_ready = 1, needle_held = 0, "
        "updated_at = '2025-12-07T08:00:00+00:00' WHERE mold_id = ?",
        (mold_id,),
    )
    conn.commit()

    out = actions_svc.start_pour(
        conn,
        job_id=jid,
        vacuum_kpa=88.0,
        clamp_ok=True,
        operator="cast01",
    )
    assert out["status"] == "在浇注"
    assert float(out["vacuum_kpa"]) == 88.0
    assert _open_ledger_count(conn, jid) == 1
    assert _valve_state(conn, mold_id) == "开启"
    ev = conn.execute(
        "SELECT detail FROM pour_events WHERE job_id = ? AND event_type = '开浇'", (jid,)
    ).fetchone()
    assert "88" in ev["detail"]
    # 成功后才允许进入固化段（且固化房位由 enter-cure 显式分配，不会提前占）
    bays_free = conn.execute(
        "SELECT COUNT(*) c FROM cure_bays WHERE status = '空闲' AND probe_ok = 1"
    ).fetchone()["c"]
    assert bays_free >= 1
