"""resincast-01 · 争用失败测：两条浇注线无锁同抢 MOLD-C-03 上盖罩壳。

复现题面缺陷：两个浇注线（车道 A/B、两张工单、两条独立数据库连接）
在同一屏障下同时占 MOLD-C-03，旧实现只有「先查后插」而无事务锁/唯一约束，
结果两条线双双占成（mold_claims 出现两条 active=1，模具 last_job_id 互相覆盖）。

正确口径（甲口径下的占模闸）：
  占模检查与插入收进 BEGIN IMMEDIATE 事务，并以
  「每模具至多一条 active 占用」部分唯一索引兜底；
  并发 duel 必须恰好一条成功、另一条收到 RuleError，
  库里最终只有一条 active 占用且模具指向胜者。
"""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path

import pytest

from backend import actions_svc
from backend.casting import jobs as job_svc
from backend.db import bootstrap, connect
from backend.rules import RuleError

C03 = "MOLD-C-03"
ROUNDS = 5


@pytest.fixture()
def db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    p = Path(path)
    bootstrap(p).close()
    yield p
    p.unlink(missing_ok=True)


def _c03_id(conn) -> int:
    return int(conn.execute(
        "SELECT id FROM molds WHERE mold_code = ?", (C03,)
    ).fetchone()["id"])


def _make_two_lines(db_path: Path):
    admin = connect(db_path)
    try:
        mold_id = _c03_id(admin)
        ja = job_svc.create_draft_job(
            admin, job_code="RC-F01-RACE-A", mold_id=mold_id,
            recipe_id=3, pail_id=3, is_trial=False, operator="line-A",
        )
        jb = job_svc.create_draft_job(
            admin, job_code="RC-F01-RACE-B", mold_id=mold_id,
            recipe_id=3, pail_id=3, is_trial=False, operator="line-B",
        )
        return mold_id, int(ja["id"]), int(jb["id"])
    finally:
        admin.close()


def _reset_mold(db_path: Path, mold_id: int) -> None:
    c = connect(db_path)
    try:
        c.execute("DELETE FROM mold_claims WHERE mold_id = ?", (mold_id,))
        c.execute(
            "UPDATE molds SET status = '空闲', last_job_id = NULL WHERE id = ?",
            (mold_id,),
        )
        c.commit()
    finally:
        c.close()


def test_race_schema_has_partial_unique_active_claim_index(db_path):
    c = connect(db_path)
    try:
        row = c.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_claims_active_unique'"
        ).fetchone()
        assert row is not None, "缺少每模具唯一 active 占用的部分唯一索引"
        sql = c.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'idx_claims_active_unique'"
        ).fetchone()["sql"]
        assert "WHERE active = 1" in sql.replace("\n", " ")
    finally:
        c.close()


def test_race_two_lines_concurrent_claim_c03_exactly_one_winner(db_path):
    mold_id, job_a, job_b = _make_two_lines(db_path)

    for round_i in range(ROUNDS):
        _reset_mold(db_path, mold_id)
        outcomes: dict[str, tuple] = {}
        barrier = threading.Barrier(2)

        def duel(lane: str, job_id: int) -> None:
            # 每条线使用自己的连接，模拟两个请求/两个工位并发
            c = connect(db_path)
            try:
                barrier.wait(timeout=10)
                try:
                    r = actions_svc.claim_mold(
                        c, mold_id=mold_id, job_id=job_id,
                        lane=lane, operator=f"line-{lane}",
                    )
                    outcomes[lane] = ("ok", int(r["claim_id"]))
                except RuleError as e:
                    outcomes[lane] = ("reject", str(e))
                except Exception as e:  # noqa: BLE001  锁冲突不得漏成双击
                    outcomes[lane] = ("error", f"{type(e).__name__}: {e}")
            finally:
                c.close()

        t_a = threading.Thread(target=duel, args=("A", job_a), name="line-A")
        t_b = threading.Thread(target=duel, args=("B", job_b), name="line-B")
        t_a.start()
        t_b.start()
        t_a.join(timeout=30)
        t_b.join(timeout=30)
        assert not t_a.is_alive() and not t_b.is_alive(), "争用线程超时"

        wins = [lane for lane, out in outcomes.items() if out[0] == "ok"]
        assert len(outcomes) == 2, f"第 {round_i + 1} 轮缺少结果: {outcomes}"
        assert len(wins) == 1, (
            f"第 {round_i + 1} 轮并发抢占出现 {len(wins)} 个占成方（双双占成缺陷）: "
            f"{outcomes}"
        )
        assert all(out[0] in ("ok", "reject") for out in outcomes.values()), outcomes

        admin = connect(db_path)
        try:
            active = admin.execute(
                "SELECT id, job_id, lane FROM mold_claims "
                "WHERE mold_id = ? AND active = 1",
                (mold_id,),
            ).fetchall()
            assert len(active) == 1, f"第 {round_i + 1} 轮 active 占用行数={len(active)}"
            winner_job = int(active[0]["job_id"])
            assert winner_job in (job_a, job_b)
            assert active[0]["lane"] in ("A", "B")
            mold = admin.execute(
                "SELECT status, last_job_id FROM molds WHERE id = ?", (mold_id,)
            ).fetchone()
            assert mold["status"] == "占用"
            assert int(mold["last_job_id"]) == winner_job
        finally:
            admin.close()


def test_race_loser_has_no_active_claim_and_cannot_open_pour(db_path):
    """输掉争用的那条线：无 active 占模，即使真空达标也不能开浇。"""
    mold_id, job_a, job_b = _make_two_lines(db_path)
    _reset_mold(db_path, mold_id)
    outcomes: dict[str, tuple] = {}
    barrier = threading.Barrier(2)

    def duel(lane: str, job_id: int) -> None:
        c = connect(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                actions_svc.claim_mold(
                    c, mold_id=mold_id, job_id=job_id, lane=lane, operator=lane
                )
                outcomes[lane] = "ok"
            except RuleError:
                outcomes[lane] = "reject"
        finally:
            c.close()

    threads = [
        threading.Thread(target=duel, args=("A", job_a)),
        threading.Thread(target=duel, args=("B", job_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    winner_job = job_a if outcomes.get("A") == "ok" else job_b
    loser_job = job_b if winner_job == job_a else job_a
    admin = connect(db_path)
    try:
        loser_claim = admin.execute(
            "SELECT COUNT(*) AS c FROM mold_claims WHERE job_id = ? AND active = 1",
            (loser_job,),
        ).fetchone()["c"]
        assert loser_claim == 0
        # 真空线恢复后，败者工单仍因“须先占模具”被开浇闸拦下
        admin.execute(
            "UPDATE molds SET vacuum_line_ok = 1 WHERE id = ?", (mold_id,)
        )
        has_gauge = admin.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vacuum_gauges'"
        ).fetchone()
        if has_gauge:
            admin.execute(
                "UPDATE vacuum_gauges SET kpa = 90.0, line_ready = 1 "
                "WHERE mold_id = ?",
                (mold_id,),
            )
        admin.commit()
    finally:
        admin.close()

    loser_conn = connect(db_path)
    try:
        with pytest.raises(RuleError, match="占模具|真空"):
            actions_svc.start_pour(
                loser_conn, job_id=loser_job, vacuum_kpa=90.0,
                clamp_ok=True, operator="loser",
            )
        assert job_svc.get_job(loser_conn, loser_job)["status"] == "待开浇注"
    finally:
        loser_conn.close()
