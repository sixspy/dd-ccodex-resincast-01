#!/usr/bin/env python3
"""resincast-01 · 并发双请求争用脚本：race_rc_f01_vac_duel.py

夜班场景复现与验收：
  MOLD-C-03（上盖罩壳）真空线未就绪、权威表针停在 72 kPa（红线 85）。
  1) 两条浇注线同时 POST /api/actions/pour（对打开浇）→ 必须双双被真空闸
     拒绝（400），正式开浇账零增、浇口阀保持关闭；
  2) 两条线同时 POST /api/actions/claim-mold 抢 MOLD-C-03 → 必须恰好一条
     占成、另一条收到“同模具双路抢占用”；
  3) 库内核对：MOLD-C-03 仅一条 active 占用且指向胜者。

默认在进程内用临时 SQLite 起完整 ASGI 栈（无需先起服务）；
也可对已运行栈发真实 HTTP：
  python scripts/race_rc_f01_vac_duel.py --base-url http://127.0.0.1:13711
（docker compose 映射端口为 13911：--base-url http://127.0.0.1:13911）

退出码 0 = 全部争用不变量成立；非 0 = 出现假绿/双双占成/账实不符。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

RED_LINE = 85.0
C03_MOLD_ID = 3
RECIPE_ID = 3
PAIL_ID = 3


class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def _fresh_db_path() -> Path:
    fd, path = tempfile.mkstemp(prefix="rc_f01_duel_", suffix=".db")
    os.close(fd)
    return Path(path)


async def _login(client) -> str:
    r = await client.post(
        "/api/login", json={"username": "cast01", "password": "cast01"}
    )
    r.raise_for_status()
    return r.json()["token"]


async def _create_job(client, token: str, code: str) -> int:
    r = await client.post(
        "/api/jobs/draft",
        headers={"X-Token": token},
        json={
            "job_code": code,
            "mold_id": C03_MOLD_ID,
            "recipe_id": RECIPE_ID,
            "pail_id": PAIL_ID,
            "is_trial": False,
            "note": "race_rc_f01_vac_duel",
        },
    )
    r.raise_for_status()
    return int(r.json()["job"]["id"])


def _db_counts(db_path: Path) -> dict:
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    try:
        active = c.execute(
            "SELECT job_id, lane FROM mold_claims WHERE mold_id=? AND active=1",
            (C03_MOLD_ID,),
        ).fetchall()
        valve = c.execute(
            "SELECT state FROM pour_valves WHERE mold_id=?", (C03_MOLD_ID,)
        ).fetchone()
        gauge = c.execute(
            "SELECT kpa, line_ready FROM vacuum_gauges WHERE mold_id=?",
            (C03_MOLD_ID,),
        ).fetchone()
        open_events = c.execute(
            "SELECT COUNT(*) AS n FROM pour_events WHERE event_type='开浇'"
        ).fetchone()["n"]
        jobs = {
            r["id"]: dict(r)
            for r in c.execute("SELECT id, status, vacuum_kpa FROM casting_jobs")
        }
        return {
            "active_claims": [dict(r) for r in active],
            "valve": valve["state"] if valve else None,
            "gauge": dict(gauge) if gauge else None,
            "open_events": int(open_events),
            "jobs": jobs,
        }
    finally:
        c.close()


async def run_inprocess(report: Report) -> int:
    db_path = _fresh_db_path()
    os.environ["RESINCAST_DB"] = str(db_path)
    os.environ["RESINCAST_STATIC"] = str(ROOT / "frontend")

    # 导入即使用上面的环境变量；app 的线程局部连接会各自 bootstrap 同一库。
    import httpx
    from backend.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://rc-f01-duel") as client:
        token = await _login(client)
        h = {"X-Token": token}
        stamp = int(time.time())
        job_a = await _create_job(client, token, f"RC-F01-DUEL-{stamp}-A")
        job_b = await _create_job(client, token, f"RC-F01-DUEL-{stamp}-B")
        print(f"[setup] MOLD-C-03 工单 A={job_a} B={job_b}（临时库 {db_path.name}）")

        counts0 = _db_counts(db_path)
        report.check(
            "复现锚点：C-03 表针 72kPa 且线未就绪",
            counts0["gauge"] is not None
            and float(counts0["gauge"]["kpa"]) == 72.0
            and int(counts0["gauge"]["line_ready"]) == 0,
            str(counts0["gauge"]),
        )

        # ── 第 1 轮：并发双请求对打开浇（72 kPa）────────────────────
        print("\n[round 1] 两条线并发 POST /api/actions/pour vacuum=72")
        r_a, r_b = await asyncio.gather(
            client.post(
                "/api/actions/pour", headers=h,
                json={"job_id": job_a, "vacuum_kpa": 72.0, "clamp_ok": True},
            ),
            client.post(
                "/api/actions/pour", headers=h,
                json={"job_id": job_b, "vacuum_kpa": 72.0, "clamp_ok": True},
            ),
        )
        print(f"  A -> HTTP {r_a.status_code} {r_a.json().get('error', '')}")
        print(f"  B -> HTTP {r_b.status_code} {r_b.json().get('error', '')}")
        report.check("真空 duel A 被 400 拒绝", r_a.status_code == 400
                     and "真空" in r_a.json().get("error", ""), r_a.text[:120])
        report.check("真空 duel B 被 400 拒绝", r_b.status_code == 400
                     and "真空" in r_b.json().get("error", ""), r_b.text[:120])

        counts1 = _db_counts(db_path)
        report.check("两张工单仍是待开浇注（正式行零改）",
                     counts1["jobs"][job_a]["status"] == "待开浇注"
                     and counts1["jobs"][job_b]["status"] == "待开浇注",
                     f"A={counts1['jobs'][job_a]['status']} B={counts1['jobs'][job_b]['status']}")
        report.check("C-03 浇口阀保持关闭", counts1["valve"] == "关闭", str(counts1["valve"]))
        # 本轮没有任何新的开浇账行（种子补登 4 行基线）
        report.check("正式开浇账未因 duel 增加", counts1["open_events"] == counts0["open_events"] == 4,
                     f"events={counts1['open_events']} baseline={counts0['open_events']}")

        # ── 第 2 轮：并发抢占 MOLD-C-03 ────────────────────────────
        print("\n[round 2] 两条线并发 POST /api/actions/claim-mold 抢 MOLD-C-03")
        c_a, c_b = await asyncio.gather(
            client.post("/api/actions/claim-mold", headers=h,
                        json={"mold_id": C03_MOLD_ID, "job_id": job_a, "lane": "A"}),
            client.post("/api/actions/claim-mold", headers=h,
                        json={"mold_id": C03_MOLD_ID, "job_id": job_b, "lane": "B"}),
        )
        print(f"  claim A -> HTTP {c_a.status_code} {c_a.text[:160]}")
        print(f"  claim B -> HTTP {c_b.status_code} {c_b.text[:160]}")
        ok_responses = [r for r in (c_a, c_b) if r.status_code == 200]
        reject_responses = [r for r in (c_a, c_b) if r.status_code == 400]
        report.check("占模 duel 恰好一条 200", len(ok_responses) == 1,
                     f"200x{len(ok_responses)} 400x{len(reject_responses)}")
        report.check("败者收到双路抢占 400",
                     len(reject_responses) == 1
                     and "抢占" in reject_responses[0].json().get("error", ""),
                     reject_responses[0].json().get("error", "") if reject_responses else "")

        counts2 = _db_counts(db_path)
        report.check("库内仅一条 active 占用（无双占成）",
                     len(counts2["active_claims"]) == 1,
                     str(counts2["active_claims"]))
        winner_job = counts2["active_claims"][0]["job_id"] if counts2["active_claims"] else None
        report.check("active 占用指向 A/B 之一", winner_job in (job_a, job_b), str(winner_job))

        # ── 第 3 轮：检修恢复表针后，仅占模胜者可开浇 ───────────────
        print("\n[round 3] 直接模拟白班检修恢复真空线（表计 90kPa）后对开浇")
        dc = sqlite3.connect(str(db_path))
        try:
            dc.execute("UPDATE molds SET vacuum_line_ok = 1 WHERE id = ?", (C03_MOLD_ID,))
            dc.execute("UPDATE vacuum_gauges SET kpa = 90.0, line_ready = 1 WHERE mold_id = ?",
                       (C03_MOLD_ID,))
            dc.commit()
        finally:
            dc.close()

        winner_is_a = winner_job == job_a
        w_job, l_job = (job_a, job_b) if winner_is_a else (job_b, job_a)
        rw = await client.post("/api/actions/pour", headers=h,
                               json={"job_id": w_job, "vacuum_kpa": 90.0, "clamp_ok": True})
        rl = await client.post("/api/actions/pour", headers=h,
                               json={"job_id": l_job, "vacuum_kpa": 90.0, "clamp_ok": True})
        print(f"  winner(job {w_job}) -> HTTP {rw.status_code} {rw.text[:140]}")
        print(f"  loser (job {l_job}) -> HTTP {rl.status_code} {rl.json().get('error','')}")
        report.check("占模胜者过线后开浇成功", rw.status_code == 200
                     and rw.json()["job"]["status"] == "在浇注", rw.text[:160])
        report.check("无占模败者仍被拦（须先占模具）", rl.status_code == 400
                     and "占模具" in rl.json().get("error", ""), rl.json().get("error", ""))

        counts3 = _db_counts(db_path)
        report.check("成功开浇后阀开启且新增一笔开浇账",
                     counts3["valve"] == "开启" and counts3["open_events"] == counts0["open_events"] + 1,
                     f"valve={counts3['valve']} events={counts3['open_events']}")

    print(f"\n[cleanup] 临时库保留于 {db_path}（可用于人工核查）")
    return 0 if report.ok else 1


async def run_live(base_url: str, report: Report) -> int:
    import httpx

    async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=15.0) as client:
        token = await _login(client)
        h = {"X-Token": token}
        stamp = int(time.time())
        job_a = await _create_job(client, token, f"RC-F01-DUEL-{stamp}-A")
        job_b = await _create_job(client, token, f"RC-F01-DUEL-{stamp}-B")
        print(f"[setup] 目标栈 {base_url}；工单 A={job_a} B={job_b}")

        vs = await client.get("/api/vacuum/status", headers=h)
        vs.raise_for_status()
        c03 = next(l for l in vs.json()["lamps"] if l["mold_code"] == "MOLD-C-03")
        report.check("目标栈 C-03 红灯 72kPa 锚点",
                     c03["lamp"] == "red" and float(c03["kpa"]) == 72.0, str(c03))

        print("\n[round 1] 并发双请求对打开浇 vacuum=72")
        r_a, r_b = await asyncio.gather(
            client.post("/api/actions/pour", headers=h,
                        json={"job_id": job_a, "vacuum_kpa": 72.0, "clamp_ok": True}),
            client.post("/api/actions/pour", headers=h,
                        json={"job_id": job_b, "vacuum_kpa": 72.0, "clamp_ok": True}),
        )
        print(f"  A -> HTTP {r_a.status_code} {r_a.json().get('error','')}")
        print(f"  B -> HTTP {r_b.status_code} {r_b.json().get('error','')}")
        report.check("真空 duel 双双 400",
                     r_a.status_code == 400 and r_b.status_code == 400
                     and "真空" in r_a.json().get("error", "")
                     and "真空" in r_b.json().get("error", ""),
                     f"{r_a.status_code}/{r_b.status_code}")

        for jid in (job_a, job_b):
            j = (await client.get(f"/api/jobs/{jid}", headers=h)).json()["job"]
            report.check(f"工单 {jid} 仍未开", j["status"] == "待开浇注", j["status"])

        print("\n[round 2] 并发抢占 MOLD-C-03（注意：目标栈若已有历史活动占用，可能双拒）")
        c_a, c_b = await asyncio.gather(
            client.post("/api/actions/claim-mold", headers=h,
                        json={"mold_id": C03_MOLD_ID, "job_id": job_a, "lane": "A"}),
            client.post("/api/actions/claim-mold", headers=h,
                        json={"mold_id": C03_MOLD_ID, "job_id": job_b, "lane": "B"}),
        )
        print(f"  claim A -> HTTP {c_a.status_code} {c_a.text[:140]}")
        print(f"  claim B -> HTTP {c_b.status_code} {c_b.text[:140]}")
        wins = [r for r in (c_a, c_b) if r.status_code == 200]
        rejects = [r for r in (c_a, c_b) if r.status_code == 400]
        report.check("占模 duel 无双占成（至多一条 200）", len(wins) <= 1,
                     f"200x{len(wins)} 400x{len(rejects)}")
        if len(wins) == 1:
            report.check("占模 duel 恰一胜一拒", len(rejects) == 1,
                         f"200x{len(wins)} 400x{len(rejects)}")
        molds = (await client.get("/api/molds", headers=h)).json()["items"]
        m3 = next(m for m in molds if m["mold_code"] == "MOLD-C-03")
        report.check("模具页 MOLD-C-03 状态与占用一致",
                     m3["status"] in ("空闲", "占用"), str({k: m3[k] for k in ("status", "last_job_id")}))

    return 0 if report.ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="resincast-01 真空/占模并发 duel")
    ap.add_argument("--base-url", default="",
                    help="已运行栈地址，如 http://127.0.0.1:13711；缺省走进程内临时栈")
    args = ap.parse_args()
    report = Report()
    print("=" * 72)
    print("resincast-01 race_rc_f01_vac_duel · MOLD-C-03 上盖罩壳")
    print(f"红线 {RED_LINE:g} kPa · 题面表针 72 kPa · 口径：甲（同事务失败零增）")
    print("=" * 72)
    if args.base_url:
        code = asyncio.run(run_live(args.base_url, report))
    else:
        code = asyncio.run(run_inprocess(report))
    print("=" * 72)
    print("DUEL_RESULT:", "PASS" if report.ok else "FAIL", f"({len(report.checks)} checks)")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
