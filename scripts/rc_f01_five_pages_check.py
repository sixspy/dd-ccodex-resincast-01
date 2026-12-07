#!/usr/bin/env python3
"""resincast-01 · 五页核对脚本：指标台 / 工单 / 固化 / 料桶 / 硬度。

按题面要求逐页拉取真实 API 数据，核对「真空灯 ↔ 开浇账」是否同数，
并复现 MOLD-C-03（72 kPa 红灯）被拒开浇后各页不得出现假绿/提前占用/误扣料。

默认走进程内临时 ASGI 栈；也可核对已运行栈：
  python scripts/rc_f01_five_pages_check.py --base-url http://127.0.0.1:13711
"""
from __future__ import annotations

import argparse
import asyncio
import os
import tempfile
import time
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

C03 = "MOLD-C-03"
RED_LINE = 85.0


class Check:
    def __init__(self) -> None:
        self.fails: list[str] = []
        self.rows: list[tuple[str, str, str]] = []

    def expect(self, page: str, name: str, ok: bool, detail: str = "") -> None:
        self.rows.append((page, "PASS" if ok else "FAIL", f"{name} {detail}".strip()))
        if not ok:
            self.fails.append(f"[{page}] {name} {detail}")
        print(f"  [{'PASS' if ok else 'FAIL'}][{page}] {name}" + (f" — {detail}" if detail else ""))


async def _client(base_url: str | None):
    import httpx
    if base_url:
        return httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=15.0), None
    db = Path(tempfile.mkstemp(prefix="rc_f01_pages_", suffix=".db")[1])
    os.environ["RESINCAST_DB"] = str(db)
    os.environ["RESINCAST_STATIC"] = str(ROOT / "frontend")
    from backend.main import app
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://rc-f01-pages"), db


async def run(base_url: str) -> int:
    chk = Check()
    client, db_path = await _client(base_url or None)
    try:
        async with client:
            r = await client.post("/api/login", json={"username": "cast01", "password": "cast01"})
            r.raise_for_status()
            h = {"X-Token": r.json()["token"]}

            print("\n== 五页快照（拒浇前） ==")
            m = (await client.get("/api/metrics/summary", headers=h)).json()
            jobs = (await client.get("/api/jobs", headers=h)).json()["items"]
            bays = (await client.get("/api/cure/bays", headers=h)).json()["items"]
            pails = (await client.get("/api/inventory/pails", headers=h)).json()["items"]
            samples = (await client.get("/api/qa/samples", headers=h)).json()["items"]
            report = (await client.get("/api/reports/shift", headers=h)).json()["report"]
            vac = m["vacuum"]
            c03 = next(l for l in vac["lamps"] if l["mold_code"] == C03)

            print(f"指标台 tiles={m['tiles']}")
            print(f"真空灯: " + " | ".join(
                f"{l['mold_code']}:{l['lamp']}/{l['kpa']}kPa/阀{l['valve']}" for l in vac["lamps"]))
            print(f"工单 {len(jobs)} 行 · 固化房 {len(bays)} 间 · 料桶 {len(pails)} 只 · 硬度样 {len(samples)} 条")

            chk.expect("指标台", "C-03 红灯且读数 72",
                       c03["lamp"] == "red" and float(c03["kpa"]) == 72.0 and c03["valve"] == "关闭",
                       str({k: c03[k] for k in ("lamp", "kpa", "valve", "line_ready")}))
            chk.expect("指标台", "对账一致且无未达线开浇",
                       vac["consistent"] is True and vac["under_line_open_jobs"] == 0,
                       f"consistent={vac['consistent']} under_line={vac['under_line_open_jobs']}")
            chk.expect("指标台", "瓦片在浇注数=工单页在浇注数",
                       m["tiles"]["在浇注"] == sum(1 for j in jobs if j["status"] == "在浇注"),
                       f"tile={m['tiles']['在浇注']} jobs={sum(1 for j in jobs if j['status'] == '在浇注')}")
            chk.expect("工单", "所有在浇注工单真空均过线(>=85)",
                       all(float(j["vacuum_kpa"]) >= RED_LINE for j in jobs if j["status"] == "在浇注"),
                       "")
            chk.expect("固化", "忙碌房位数=指标台 busy_bays",
                       m["busy_bays"] == sum(1 for b in bays if b["status"] != "空闲"),
                       f"metrics={m['busy_bays']} bays={sum(1 for b in bays if b['status'] != '空闲')}")
            chk.expect("料桶", "低余量桶数=指标台 low_pails",
                       m["low_pails"] == sum(1 for p in pails if float(p["remain_kg"]) < 5),
                       f"metrics={m['low_pails']} pails={sum(1 for p in pails if float(p['remain_kg']) < 5)}")
            pail_c03 = next(p for p in pails if p["pail_code"] == "PAIL-C03")
            chk.expect("料桶", "PAIL-C03 余量种子值 3.6kg（未被失败浇注扣减）",
                       float(pail_c03["remain_kg"]) == 3.6, str(pail_c03["remain_kg"]))
            chk.expect("硬度", "硬度样种子 2 条且无 C-03 新工单样",
                       len(samples) == 2, f"samples={len(samples)}")
            chk.expect("报表", "报表真空闸账与指标台同数",
                       report["vacuum_gate"]["formal_open_jobs"] == vac["formal_open_jobs"]
                       and report["vacuum_gate"]["under_line_open_jobs"] == vac["under_line_open_jobs"]
                       and report["summary"]["buckets"] == m["buckets"],
                       f"report_formal={report['vacuum_gate']['formal_open_jobs']} "
                       f"metrics_formal={vac['formal_open_jobs']}")

            # ── 复现夜班事故：建 C-03 工单 → 占模 → 72kPa 开浇被拒 ──
            stamp = int(time.time())
            code = f"RC-F01-PAGE-{stamp}"
            d = await client.post("/api/jobs/draft", headers=h, json={
                "job_code": code, "mold_id": 3, "recipe_id": 3, "pail_id": 3,
                "is_trial": False, "note": "五页核对事故复现"})
            d.raise_for_status()
            jid = d.json()["job"]["id"]
            cr = await client.post("/api/actions/claim-mold", headers=h,
                                   json={"mold_id": 3, "job_id": jid, "lane": "A"})
            chk.expect("工单", "事故工单占模成功（开浇前置）", cr.status_code == 200, cr.text[:120])

            pr = await client.post("/api/actions/pour", headers=h,
                                   json={"job_id": jid, "vacuum_kpa": 72.0, "clamp_ok": True})
            chk.expect("指标台", "72kPa 开浇被 400 拒绝",
                       pr.status_code == 400 and "真空" in pr.json().get("error", ""), pr.text[:140])

            # ── 拒浇后五页复核：数字必须与拒前同数/自洽 ──
            print("\n== 五页复核（拒浇后） ==")
            m2 = (await client.get("/api/metrics/summary", headers=h)).json()
            jobs2 = (await client.get("/api/jobs", headers=h)).json()["items"]
            bays2 = (await client.get("/api/cure/bays", headers=h)).json()["items"]
            pails2 = (await client.get("/api/inventory/pails", headers=h)).json()["items"]
            samples2 = (await client.get("/api/qa/samples", headers=h)).json()["items"]
            detail = (await client.get(f"/api/jobs/{jid}", headers=h)).json()["job"]
            c03b = next(l for l in m2["vacuum"]["lamps"] if l["mold_code"] == C03)

            chk.expect("工单", "事故工单仍为待开浇注、vacuum_kpa=0",
                       detail["status"] == "待开浇注" and float(detail["vacuum_kpa"]) == 0.0,
                       f"status={detail['status']} vac={detail['vacuum_kpa']}")
            chk.expect("指标台", "拒浇后 C-03 仍红灯/阀关闭，开浇账不增",
                       c03b["lamp"] == "red" and c03b["valve"] == "关闭"
                       and m2["vacuum"]["formal_open_jobs"] == vac["formal_open_jobs"]
                       and m2["tiles"]["在浇注"] == m["tiles"]["在浇注"],
                       f"formal {vac['formal_open_jobs']}->{m2['vacuum']['formal_open_jobs']}")
            chk.expect("固化", "固化房位未被提前占用（各房 current_job 不变）",
                       [(b["id"], b["status"], b["current_job_id"]) for b in bays2]
                       == [(b["id"], b["status"], b["current_job_id"]) for b in bays],
                       "")
            chk.expect("料桶", "PAIL-C03 余量仍为 3.6kg（失败浇注不扣料）",
                       float(next(p for p in pails2 if p["pail_code"] == "PAIL-C03")["remain_kg"]) == 3.6,
                       "")
            chk.expect("硬度", "硬度样条数不变（失败浇注不产生质检样）",
                       len(samples2) == len(samples), f"{len(samples)}->{len(samples2)}")
            chk.expect("工单", "工单页真空灯列对事故单显示无读数灰灯/0",
                       next(j for j in jobs2 if j["id"] == jid)["vacuum_kpa"] == 0, "")

            print("\n== 五页核对汇总 ==")
            pages = {}
            for page, status, name in chk.rows:
                pages.setdefault(page, []).append(status)
            for page, statuses in pages.items():
                print(f"  {page}: {sum(s == 'PASS' for s in statuses)}/{len(statuses)} PASS")
    finally:
        if db_path is not None:
            print(f"[cleanup] 进程内临时库: {db_path}")

    print("\nFIVE_PAGES_RESULT:", "PASS" if not chk.fails else "FAIL",
          f"({len(chk.rows)} checks, {len(chk.fails)} failures)")
    return 0 if not chk.fails else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="")
    args = ap.parse_args()
    return asyncio.run(run(args.base_url))


if __name__ == "__main__":
    raise SystemExit(main())
