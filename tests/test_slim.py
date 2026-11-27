"""轨迹瘦身/还原、分批瘦身、历史读回与 API 格式不变的测试。"""

import json
import sqlite3
from decimal import Decimal

import pytest

from app import create_app, core, storage
from app.sample_data import sample_bytes


def D(x):
    return Decimal(str(x))


@pytest.fixture()
def app(tmp_path):
    app = create_app(str(tmp_path / "test_slim.db"))
    app.config.update(TESTING=True)
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


def _sample_shifts():
    return core.parse_csv_bytes(sample_bytes("sample"))


def _sample_result(verified=()):
    return core.find_min_swap_plan(_sample_shifts(), D(1000), D(720), D(2000), D(1650), verified)


def _create_demo(client, key="sample"):
    resp = client.post(f"/cases/demo/{key}", follow_redirects=False)
    assert resp.status_code == 302
    case_id = int(resp.headers["Location"].rstrip("/").split("/")[-1])
    return case_id


def _insert_legacy_plan(app, case_id, result, created_at="2026-01-01T00:00:00+00:00"):
    """模拟瘦身功能上线前的旧方案行：完整 result_json、slimmed_at 为 NULL。"""
    plan = result["plan"]
    with app.app_context():
        db = storage.get_db()
        cur = db.execute(
            """
            INSERT INTO plans (case_id, swaps_json, swap_count, total_consume,
                               conclusion, result_json, slimmed_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                case_id,
                json.dumps(sorted(plan["swaps"])),
                plan["swap_count"],
                str(plan["total_consume"]),
                plan["conclusion"],
                json.dumps(result, ensure_ascii=False),
                created_at,
            ),
        )
        db.commit()
        return int(cur.lastrowid)


def _stored_plan(app, plan_id):
    with app.app_context():
        return storage.get_db().execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()


# ---------------------------------------------------------------------------
# core：瘦身 / 还原纯逻辑
# ---------------------------------------------------------------------------


def test_slim_round_trip_restores_exact_result():
    shifts = _sample_shifts()
    result = _sample_result()
    slimmed, s, k = core.slim_result_trajectories(result, shifts, D(1000), D(720), D(2000))
    # baseline.stocks + plan.stocks + plan.closure.stocks 三份轨迹全部可还原
    assert (s, k) == (3, 0)
    marker = {core.SLIMMED_STOCKS_KEY: True}
    assert slimmed["baseline"]["stocks"] == marker
    assert slimmed["plan"]["stocks"] == marker
    assert slimmed["plan"]["closure"]["stocks"] == marker
    # 入参未被修改
    assert isinstance(result["baseline"]["stocks"], list)
    # 选单与核实条件等字段保留
    assert slimmed["plan"]["closure"]["choices"] == result["plan"]["closure"]["choices"]
    assert slimmed["verified_positions"] == result["verified_positions"]
    # 还原后与原始结果完全一致
    restored = core.restore_result_trajectories(slimmed, shifts, D(1000), D(720), D(2000))
    assert restored == result


def test_slim_round_trip_with_decimal_stocks():
    # 非整数期初 -> 轨迹含小数，落库为字符串，还原必须逐值一致
    shifts = [
        core.Shift(0, core.Report(100, 50), core.Report(75, 30)),
        core.Shift(1, core.Report(0, 30), core.Report(0, 25)),
    ]
    result = core.find_min_swap_plan(shifts, D("100.5"), D("120.5"), D(500), D(60))
    assert result["found"] is True
    js = json.loads(json.dumps(result, ensure_ascii=False))
    assert js["baseline"]["stocks"] == ["150.5", "120.5"]
    slimmed, s, k = core.slim_result_trajectories(js, shifts, D("100.5"), D("120.5"), D(500))
    assert (s, k) == (3, 0)
    restored = core.restore_result_trajectories(slimmed, shifts, D("100.5"), D("120.5"), D(500))
    assert restored == js


def test_slim_keeps_original_when_any_value_mismatches():
    shifts = _sample_shifts()
    tampered = json.loads(json.dumps(_sample_result()))
    tampered["plan"]["closure"]["stocks"][2] = 999999  # 旧轨迹有一点对不上
    slimmed, s, k = core.slim_result_trajectories(tampered, shifts, D(1000), D(720), D(2000))
    assert (s, k) == (2, 1)
    # 对不上的轨迹整份保留原值，其余轨迹照常瘦身
    assert slimmed["plan"]["closure"]["stocks"][2] == 999999
    assert slimmed["baseline"]["stocks"] == {core.SLIMMED_STOCKS_KEY: True}
    # 保留原值的轨迹在还原时也不被改写
    restored = core.restore_result_trajectories(slimmed, shifts, D(1000), D(720), D(2000))
    assert restored["plan"]["closure"]["stocks"][2] == 999999


def test_slim_restore_falls_back_to_swaps_when_choices_missing():
    shifts = _sample_shifts()
    js = json.loads(json.dumps(_sample_result()))
    del js["plan"]["closure"]["choices"]  # 老数据缺 choices 时按 swaps 还原选单
    slimmed, s, k = core.slim_result_trajectories(js, shifts, D(1000), D(720), D(2000))
    assert (s, k) == (3, 0)
    restored = core.restore_result_trajectories(slimmed, shifts, D(1000), D(720), D(2000))
    assert restored == js


def test_not_found_result_baseline_still_slimmed():
    shifts = _sample_shifts()
    # 核实第 1、3 班后找不到反向方案：plan 为 None，baseline 轨迹仍可瘦身
    result = core.find_min_swap_plan(shifts, D(1000), D(720), D(2000), D(1650), [0, 2])
    assert result["found"] is False
    slimmed, s, k = core.slim_result_trajectories(result, shifts, D(1000), D(720), D(2000))
    assert (s, k) == (1, 0)
    restored = core.restore_result_trajectories(slimmed, shifts, D(1000), D(720), D(2000))
    assert restored == result


# ---------------------------------------------------------------------------
# 保存路径：新搜索自动瘦身，API 返回格式不变
# ---------------------------------------------------------------------------


def test_new_search_slimmed_in_db_but_api_response_unchanged(client, app):
    case_id = _create_demo(client)
    resp = client.post(f"/api/cases/{case_id}/search")
    data = resp.get_json()
    assert data["ok"] is True
    # API 返回的仍是完整结果（含逐班轨迹数组）
    assert isinstance(data["result"]["baseline"]["stocks"], list)
    assert isinstance(data["result"]["plan"]["stocks"], list)
    assert isinstance(data["result"]["plan"]["closure"]["stocks"], list)

    marker = {core.SLIMMED_STOCKS_KEY: True}
    with app.app_context():
        db = storage.get_db()
        plan_row = db.execute("SELECT * FROM plans WHERE case_id = ?", (case_id,)).fetchone()
        assert plan_row["slimmed_at"] is not None
        stored_plan = json.loads(plan_row["result_json"])
        assert stored_plan["baseline"]["stocks"] == marker
        assert stored_plan["plan"]["stocks"] == marker
        assert stored_plan["plan"]["closure"]["stocks"] == marker
        # 核实条件等非轨迹字段原样保留
        assert stored_plan["verified_positions"] == []
        case_row = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
        stored_last = json.loads(case_row["last_result_json"])
        assert stored_last["baseline"]["stocks"] == marker
        assert stored_last["plan"]["stocks"] == marker

    # 详情 API 的 last_result 读取时还原，字段与数值和搜索响应一致
    detail = client.get(f"/api/cases/{case_id}").get_json()
    last = detail["last_result"]
    assert last["baseline"]["stocks"] == data["result"]["baseline"]["stocks"]
    assert last["plan"]["stocks"] == data["result"]["plan"]["stocks"]
    assert last["plan"]["closure"]["stocks"] == data["result"]["plan"]["closure"]["stocks"]
    assert last["plan"]["swap_shift_nos"] == [3]
    # case.last_result_json 对外也是还原后的完整结果串（瘦身只是落库细节）
    raw_last = json.loads(detail["case"]["last_result_json"])
    assert raw_last["plan"]["stocks"] == data["result"]["plan"]["stocks"]
    assert raw_last["baseline"]["stocks"] == data["result"]["baseline"]["stocks"]
    # case 对象字段集合不变（没有新增列泄漏进 API）
    assert set(detail["case"].keys()) == {
        "id", "name", "initial_stock", "final_stock", "capacity", "fuel_limit",
        "original_filename", "last_searched_at", "last_found", "last_plan_id",
        "last_result_json", "created_at",
    }


def test_detail_page_shows_trajectory_after_slim(client):
    case_id = _create_demo(client)
    client.post(f"/cases/{case_id}/search")
    page = client.get(f"/cases/{case_id}").get_data(as_text=True)
    # 上次搜索的逐班轨迹仍完整渲染（1,100 为第 1 班末存量）
    assert "查看该方案逐班续算存量（闭合轨迹）" in page
    assert "1,100" in page
    assert "已瘦身存储" in page


# ---------------------------------------------------------------------------
# 分批瘦身与历史读回
# ---------------------------------------------------------------------------


def test_batch_slim_legacy_plans_and_readback_by_plan_id(client, app):
    case_id = _create_demo(client)
    result = _sample_result()
    ids = [_insert_legacy_plan(app, case_id, result) for _ in range(3)]

    page = client.get(f"/cases/{case_id}").get_data(as_text=True)
    assert "待瘦身 3 条" in page

    # 每批 2 条 -> 2 批
    resp = client.post(f"/api/cases/{case_id}/slim", json={"batch_size": 2})
    data = resp.get_json()
    assert data["ok"] is True
    summary = data["summary"]
    assert summary["plans_processed"] == 3
    assert summary["plans_slimmed"] == 3
    assert summary["plans_kept"] == 0
    assert len(summary["batches"]) == 2
    assert summary["batches"][0]["plan_ids"] == ids[:2]
    assert summary["remaining_plans"] == 0

    # 数据库里不再逐班落库
    row = _stored_plan(app, ids[0])
    assert row["slimmed_at"] is not None
    stored = json.loads(row["result_json"])
    assert stored["plan"]["stocks"] == {core.SLIMMED_STOCKS_KEY: True}
    assert stored["baseline"]["stocks"] == {core.SLIMMED_STOCKS_KEY: True}

    # 按原方案号读回：API 还原完整轨迹，与当时保存的逐值一致
    back = client.get(f"/api/cases/{case_id}/plans/{ids[0]}").get_json()
    assert back["ok"] is True
    assert back["plan"]["slimmed"] is True
    assert back["result"]["plan"]["stocks"] == result["plan"]["stocks"]
    assert back["result"]["plan"]["closure"]["stocks"] == result["plan"]["closure"]["stocks"]
    assert back["result"]["baseline"]["stocks"] == result["baseline"]["stocks"]
    assert back["result"]["verified_positions"] == result["verified_positions"]

    # 页面读回：当时的轨迹表完整渲染
    page = client.get(f"/cases/{case_id}/plans/{ids[0]}").get_data(as_text=True)
    assert "当时的逐班闭合轨迹" in page
    assert "1,100" in page
    assert "轨迹已瘦身" in page

    # 再跑一次：没有待处理数据
    again = client.post(f"/api/cases/{case_id}/slim", json={"batch_size": 2}).get_json()
    assert again["summary"]["plans_processed"] == 0


def test_batch_slim_keeps_mismatched_legacy_trajectory(client, app):
    case_id = _create_demo(client)
    tampered = json.loads(json.dumps(_sample_result()))
    tampered["baseline"]["stocks"][1] = 123456  # 旧轨迹对不上
    plan_id = _insert_legacy_plan(app, case_id, tampered)

    data = client.post(f"/api/cases/{case_id}/slim", json={"batch_size": 5}).get_json()
    summary = data["summary"]
    # 逐轨迹粒度：对不上的 baseline 轨迹保留原值，对得上的另两条轨迹照常瘦身
    assert summary["plans_slimmed"] == 1
    assert summary["trajectories_slimmed"] == 2
    assert summary["trajectories_kept"] == 1

    # 原值保留，读回时仍是原值
    back = client.get(f"/api/cases/{case_id}/plans/{plan_id}").get_json()
    assert back["result"]["baseline"]["stocks"][1] == 123456
    # 其余对得上的轨迹已被瘦身并在读回时还原
    assert back["result"]["plan"]["stocks"] == tampered["plan"]["stocks"]


def test_batch_failure_rolls_back_whole_batch_and_retry(client, app, monkeypatch):
    case_id = _create_demo(client)
    result = _sample_result()
    ids = [_insert_legacy_plan(app, case_id, result) for _ in range(3)]

    real_write = storage._write_slimmed_plan

    def failing_write(db, plan_id, result_json, now):
        if plan_id == ids[1]:
            raise sqlite3.OperationalError("database is locked")
        return real_write(db, plan_id, result_json, now)

    monkeypatch.setattr(storage, "_write_slimmed_plan", failing_write)

    # 每批 1 条：第 1 批成功，第 2 批写失败 -> 整批回滚，第 3 批不再处理
    resp = client.post(f"/api/cases/{case_id}/slim", json={"batch_size": 1})
    data = resp.get_json()
    assert data["ok"] is False
    summary = data["summary"]
    assert summary["failed_batch"]["batch"] == 2
    assert "locked" in summary["failed_batch"]["error"]
    assert summary["plans_processed"] == 1
    assert summary["remaining_plans"] == 2

    # 失败批保持原样可查：ids[1]、ids[2] 仍是完整逐班数据
    for pid in ids[1:]:
        row = _stored_plan(app, pid)
        assert row["slimmed_at"] is None
        assert isinstance(json.loads(row["result_json"])["plan"]["stocks"], list)
    # 已提交的第 1 批保留瘦身结果
    assert _stored_plan(app, ids[0])["slimmed_at"] is not None

    # 解除故障后重试：只处理剩余两条，全部成功
    monkeypatch.undo()
    retry = client.post(f"/api/cases/{case_id}/slim", json={"batch_size": 1}).get_json()
    assert retry["ok"] is True
    assert retry["summary"]["plans_processed"] == 2
    assert retry["summary"]["remaining_plans"] == 0
    for pid in ids:
        assert _stored_plan(app, pid)["slimmed_at"] is not None


def test_other_cases_unaffected_while_slimming(client, app):
    case_a = _create_demo(client)
    case_b = _create_demo(client)
    _insert_legacy_plan(app, case_a, _sample_result())

    client.post(f"/api/cases/{case_a}/slim", json={"batch_size": 1})

    # 航次 B 照常搜索、保存方案
    resp = client.post(f"/api/cases/{case_b}/search")
    assert resp.get_json()["ok"] is True
    with app.app_context():
        count = storage.get_db().execute(
            "SELECT COUNT(*) AS c FROM plans WHERE case_id = ?", (case_b,)
        ).fetchone()["c"]
    assert count == 1


def test_reused_plan_number_keeps_each_search_own_conditions(client, app):
    case_id = _create_demo(client)
    # 核实第 3 班 -> 搜索得方案 [1,4]
    client.post(f"/api/cases/{case_id}/verify", json={"shift_no": 3, "verified": True})
    r1 = client.post(f"/api/cases/{case_id}/search").get_json()
    assert r1["result"]["plan"]["swap_shift_nos"] == [1, 4]
    plan_id = r1["plan_id"]

    # 再核实第 2 班 -> 换班集合相同，沿用同一方案号
    client.post(f"/api/cases/{case_id}/verify", json={"shift_no": 2, "verified": True})
    r2 = client.post(f"/api/cases/{case_id}/search").get_json()
    assert r2["plan_id"] == plan_id
    assert r2["result"]["plan"]["swap_shift_nos"] == [1, 4]

    # 最近一次搜索保留它自己的核实条件（第 2、3 班），不拿当前状态重算
    detail = client.get(f"/api/cases/{case_id}").get_json()
    assert detail["last_result"]["verified_positions"] == [1, 2]
    assert detail["last_result"]["plan"]["stocks"] == r2["result"]["plan"]["stocks"]

    # 方案号下的历史快照仍是第一次搜索时的核实条件（第 3 班）
    back = client.get(f"/api/cases/{case_id}/plans/{plan_id}").get_json()
    assert back["result"]["verified_positions"] == [2]
    assert back["result"]["plan"]["swap_shift_nos"] == [1, 4]


def test_plan_detail_404_for_unknown_plan_or_case(client):
    case_id = _create_demo(client)
    assert client.get(f"/cases/{case_id}/plans/999").status_code == 404
    assert client.get(f"/api/cases/{case_id}/plans/999").status_code == 404
    assert client.get("/cases/999/plans/1").status_code == 404
    assert client.post(f"/cases/{case_id}/slim").status_code == 302  # 无旧数据也可调用
    assert client.post("/api/cases/999/slim").status_code == 404


def test_migration_adds_slimmed_at_to_existing_db(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id INTEGER NOT NULL,
            swaps_json TEXT NOT NULL,
            swap_count INTEGER NOT NULL,
            total_consume TEXT NOT NULL,
            conclusion TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    app = create_app(str(db_path))  # init_db 应补列
    with app.app_context():
        cols = {r[1] for r in storage.get_db().execute("PRAGMA table_info(plans)")}
    assert "slimmed_at" in cols
