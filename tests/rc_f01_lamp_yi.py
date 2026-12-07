"""resincast-01 · 乙写法失败测（指标台假绿盯防）。

口径约定（与 rc_f01_vac_jia 互斥，全仓只留甲口径）：
  本测不实现、也不要求「影子真空候浇匣 → 过线升正」的写入通道；
  影子/候浇记录只允许作为隔离数据存在，指标台真空灯与开浇账必须把它
  明确标成「未开浇 / 红灯」，严禁误标成已开浇绿灯。

本文件盯三层中的读侧：指标台 /api/metrics/summary、报表服务
reports_svc.compose_shift_report、前端指标台与工单页真空灯契约。
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import backend.main as main
from backend import actions_svc, reports_svc
from backend.casting import jobs as job_svc
from backend.db import bootstrap, utc_now
from backend.portal import auth

ROOT = Path(__file__).resolve().parents[1]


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


@pytest.fixture()
def token(conn, monkeypatch):
    tok = auth.login(conn, "cast01", "cast01")["token"]
    monkeypatch.setattr(main, "conn", lambda: conn)
    return tok


def _insert_shadow_vacuum_waiting(conn, code: str = "RC-F01-YI-WAIT") -> int:
    """落一条「影子真空候浇」记录：72 kPa、未过线、无正式开浇账、阀关闭。

    它代表乙写法里停在候浇匣的开浇打算；在甲口径下系统根本不产生这种
    写入，但读侧必须能识别并拒绝把它算成已开浇。
    """
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO casting_jobs
          (job_code, mold_id, recipe_id, pail_id, status, is_trial,
           pour_weight_g, return_weight_g, vacuum_kpa, clamp_ok, archived,
           hardness_prefilled, demold_checked, created_at, updated_at,
           operator, note)
        VALUES (?, 3, 3, 3, '影子隔离', 0, 0, 0, 72.0, 0, 0, 0, 0, ?, ?,
                'cast01', '影子真空候浇:MOLD-C-03 读数72kPa 未过线，未升正')
        """,
        (code, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_yi_dashboard_lamp_marks_c03_red_and_shadow_not_green(conn, token):
    shadow_id = _insert_shadow_vacuum_waiting(conn)

    # 直接走指标台处理函数（与 HTTP 同一条数据链路）
    summary = main.api_metrics_summary(x_token=token)
    assert summary["ok"] is True
    vac = summary["vacuum"]
    assert "lamps" in vac

    c03 = next(l for l in vac["lamps"] if l["mold_code"] == "MOLD-C-03")
    assert c03["lamp"] == "red"
    assert c03["kpa"] == 72.0
    assert c03["redline_kpa"] == 85.0
    assert c03["line_ready"] is False
    assert c03["valve"] == "关闭"
    assert vac["red_lamps"] >= 1
    assert all(l["lamp"] != "green" or float(l["kpa"]) >= 85.0 for l in vac["lamps"])

    # 影子候浇不得进入「在浇注」瓦片 / 已开浇账
    pouring_ids = {j["id"] for j in job_svc.list_jobs(conn, status="在浇注")}
    assert shadow_id not in pouring_ids
    assert summary["tiles"]["在浇注"] == job_svc.metrics_buckets(conn)["pouring"]
    assert vac["shadow_jobs"] >= 1
    assert vac["formal_open_jobs"] == 4  # 种子中已过闸的 4 张历史工单（1/2/3/4）
    assert vac["under_line_open_jobs"] == 0


def test_yi_metrics_http_endpoint_payload_matches_service(conn, token):
    _insert_shadow_vacuum_waiting(conn, code="RC-F01-YI-HTTP")
    with TestClient(main.app) as client:
        r = client.get("/api/metrics/summary", headers={"X-Token": token})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        lamps = body["vacuum"]["lamps"]
        c03 = next(l for l in lamps if l["mold_code"] == "MOLD-C-03")
        assert c03["lamp"] == "red"
        # 指标台瓦片与工单页同数
        jobs = client.get("/api/jobs", headers={"X-Token": token}).json()["items"]
    assert body["tiles"]["在浇注"] == sum(1 for j in jobs if j["status"] == "在浇注")


def test_yi_report_service_excludes_under_line_and_shadow_from_poured(conn):
    shadow_id = _insert_shadow_vacuum_waiting(conn, code="RC-F01-YI-REPORT")
    rep = reports_svc.compose_shift_report(conn)
    vg = rep["vacuum_gate"]

    # 报表的真空闸口段必须存在，且未达线开浇数为 0
    assert vg["redline_kpa"] == 85.0
    assert vg["under_line_open_jobs"] == 0
    assert vg["shadow_jobs"] >= 1
    # 报表「已浇」只数过线且合模的浇注族工单：种子 4 张，影子候浇不计
    assert rep["summary"]["vacuum"]["poured_count"] == 4
    assert rep["summary"]["vacuum"]["shadow_count"] >= 1
    assert rep["summary"]["scrap_or_shadow"] >= 1

    # 报表里每一盏绿灯都必须真过线（无假绿）
    for lamp in vg["lamps"]:
        if lamp["lamp"] == "green":
            assert float(lamp["kpa"]) >= 85.0
            assert lamp["line_ready"] is True


def test_yi_wrong_pour_shadow_isolation_never_reaches_green_tile(conn, token):
    """真实错浇影子隔离流程（handle_wrong_pour mode=shadow）后，指标台不得假绿。"""
    mold = conn.execute(
        "SELECT * FROM molds WHERE mold_code = 'MOLD-A-01'"
    ).fetchone()
    job = job_svc.create_draft_job(
        conn,
        job_code="RC-F01-YI-WRONG",
        mold_id=int(mold["id"]),
        recipe_id=1,
        pail_id=1,
        is_trial=False,
        operator="cast01",
    )
    jid = int(job["id"])
    actions_svc.claim_mold(
        conn, mold_id=int(mold["id"]), job_id=jid, lane="A", operator="cast01"
    )
    actions_svc.start_pour(
        conn, job_id=jid, vacuum_kpa=92.0, clamp_ok=True, operator="cast01"
    )
    assert job_svc.get_job(conn, jid)["status"] == "在浇注"
    actions_svc.handle_wrong_pour(conn, job_id=jid, mode="shadow", operator="cast01")

    summary = main.api_metrics_summary(x_token=token)
    pouring_ids = {j["id"] for j in job_svc.list_jobs(conn, status="在浇注")}
    assert jid not in pouring_ids
    assert summary["tiles"]["在浇注"] == 1  # 仅剩种子 RC-251201-01
    vac = summary["vacuum"]
    assert vac["shadow_jobs"] >= 1
    a01 = next(l for l in vac["lamps"] if l["mold_code"] == "MOLD-A-01")
    assert a01["lamp"] == "green"  # 模具本身真空正常，灯仍绿；被隔离的是工单不是灯


def test_yi_frontend_dashboard_and_jobs_page_have_vacuum_lamp_contract():
    """对照指标台页与工单页：前端必须渲染真空灯，工单页必须带真空读数列。"""
    dash = (ROOT / "frontend/js/views/metric_dashboard.js").read_text(encoding="utf-8")
    assert "rc-lamp" in dash
    assert "lamp" in dash and ("green" in dash or "on-green" in dash)
    assert "red" in dash and ("on-red" in dash)
    assert "vacuum" in dash

    appjs = (ROOT / "frontend/js/app.js").read_text(encoding="utf-8")
    assert "vacuum" in appjs

    jobs_view = (ROOT / "frontend/js/views/jobs_desk.js").read_text(encoding="utf-8")
    assert "vacuum_kpa" in jobs_view

    css = (ROOT / "frontend/assets/resincast.css").read_text(encoding="utf-8")
    assert ".rc-lamp" in css
    assert "on-green" in css and "on-red" in css
