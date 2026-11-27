"""页面路由与 JSON API。"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from . import core, sample_data, storage
from .core import AuditError, Shift, parse_nonneg_decimal


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _params_from_form(src: Any) -> dict[str, Decimal | str]:
    """从表单 / JSON 读取四个核查参数（兼容常见别名字段）。"""

    def get(key: str, default: str | None = None) -> str:
        if hasattr(src, "get"):
            value = src.get(key, default)
        else:
            value = None
        return "" if value is None else str(value)

    def get_any(*keys: str) -> str:
        for key in keys:
            value = get(key)
            if value.strip():
                return value
        return ""

    name = get_any("name", "case_name", "title").strip() or "未命名核查"
    initial = parse_nonneg_decimal(
        get_any("initial_stock", "start_stock", "begin_stock", "stock_initial", "initial"),
        "实测期初存量",
    )
    final = parse_nonneg_decimal(
        get_any("final_stock", "end_stock", "ending_stock", "stock_final", "final"),
        "实测期末存量",
    )
    capacity = parse_nonneg_decimal(
        get_any("capacity", "tank_capacity", "tank_volume", "tank"),
        "舱容量",
    )
    limit = parse_nonneg_decimal(
        get_any("fuel_limit", "consumption_limit", "oil_limit", "limit"),
        "耗油限额",
    )
    if capacity == 0:
        raise AuditError("舱容量必须大于 0")
    if initial > capacity:
        raise AuditError("实测期初存量不能超过舱容量")
    return {
        "name": name,
        "initial_stock": initial,
        "final_stock": final,
        "capacity": capacity,
        "fuel_limit": limit,
    }


def _read_csv_payload(req: Any) -> tuple[bytes | None, str | None, list[dict] | None]:
    """返回 (csv_bytes, filename, shifts_json)。"""
    # multipart 文件
    upload = req.files.get("csv_file") if getattr(req, "files", None) else None
    if upload is not None and upload.filename:
        return upload.read(), upload.filename, None

    if req.is_json:
        body = req.get_json(silent=True) or {}
        if body.get("shifts"):
            return None, None, body["shifts"]
        text = body.get("csv_text")
        if text:
            return str(text).encode("utf-8"), body.get("filename"), None
    else:
        text = req.form.get("csv_text")
        if text and text.strip():
            return text.encode("utf-8"), None, None
    return None, None, None


def _parse_shifts_from_payload(req: Any) -> tuple[list[Shift], str | None]:
    data, filename, shifts_json = _read_csv_payload(req)
    if shifts_json is not None:
        return core.shifts_from_dicts(shifts_json), filename
    if data is not None:
        return core.parse_csv_bytes(data), filename
    raise AuditError("请上传 CSV 班报，或粘贴 CSV 文本 / 提供 shifts 数据")


def _shifts_to_domain(rows: list[Any]) -> list[Shift]:
    return storage.shifts_to_domain(rows)


def _case_decimals(case: Any) -> dict[str, Decimal]:
    return storage.case_params_decimal(case)


def _restore_result(case_id: int, result: Any) -> Any:
    """读取历史结果 JSON 时还原被瘦身的逐班轨迹；解析失败返回 None。"""
    if not isinstance(result, dict):
        return None
    return storage.restore_result_for_case(case_id, result)


def _build_detail(case_id: int) -> dict[str, Any]:
    case = storage.get_case(case_id)
    if case is None:
        abort(404)
    rows = storage.list_shifts(case_id)
    shifts = _shifts_to_domain(rows)
    params = _case_decimals(case)
    verified = storage.verified_positions(case_id)

    baseline = core.evaluate_choices(
        shifts, params["initial_stock"], params["final_stock"], params["capacity"]
    )
    baseline_view = baseline.to_dict()
    baseline_code = core.conclusion_of(baseline.total_consume, params["fuel_limit"])
    baseline_view["conclusion"] = baseline_code
    baseline_view["conclusion_zh"] = core.conclusion_zh(baseline_code)
    baseline_view["total_consume_display"] = core.format_liters(baseline.total_consume)
    baseline_view["excess_liters"] = core.format_liters(
        max(Decimal(0), baseline.total_consume - params["fuel_limit"])
    )
    baseline_view["final_diff_display"] = core.format_liters(
        baseline.computed_final - baseline.expected_final
    )

    current_search = core.find_min_swap_plan(
        shifts,
        params["initial_stock"],
        params["final_stock"],
        params["capacity"],
        params["fuel_limit"],
        verified,
    )

    verif_rows = storage.list_verifications(case_id, active_only=True)
    verif_map = {int(r["shift_pos"]): r for r in verif_rows}

    # 每班行的视图模型（现用班末存量 + 越界标记 + 核实状态）
    shift_views = []
    violation_pos = {v.pos for v in baseline.violations}
    for idx, (row, shift) in enumerate(zip(rows, shifts)):
        stock = baseline.stocks[idx]
        shift_views.append(
            {
                "row": row,
                "shift": shift,
                "baseline_stock": stock,
                "baseline_stock_display": core.format_liters(stock),
                "violation": next((v for v in baseline.violations if v.pos == idx), None),
                "verified": idx in verified,
                "verification": verif_map.get(idx),
            }
        )

    # 历史方案 + 相对当前核实状态的可用性
    plan_views = []
    current_optimal_swaps: list[int] | None = (
        current_search["plan"]["swaps"] if current_search.get("found") else None
    )
    for plan_row in storage.list_plans(case_id):
        swaps = json.loads(plan_row["swaps_json"])
        usability = core.plan_usability(swaps, verified)
        try:
            full_result = _restore_result(case_id, json.loads(plan_row["result_json"]))
        except (TypeError, ValueError):
            full_result = None
        is_optimal = (
            usability["usable"]
            and current_optimal_swaps is not None
            and sorted(swaps) == sorted(current_optimal_swaps)
        )
        plan_views.append(
            {
                "row": plan_row,
                "swaps": swaps,
                "swap_nos": [p + 1 for p in swaps],
                "usability": usability,
                "is_current_optimal": is_optimal,
                "result": full_result,
                "conclusion_zh": core.conclusion_zh(plan_row["conclusion"]),
                "total_consume_display": core.format_liters(plan_row["total_consume"]),
            }
        )

    last_result = None
    if case["last_result_json"]:
        try:
            # 最近一次搜索当时的结果：仅还原被瘦身的轨迹，核实条件等字段原样
            last_result = _restore_result(case_id, json.loads(case["last_result_json"]))
        except (TypeError, ValueError):
            last_result = None

    return {
        "case": case,
        "params": params,
        "shifts": shifts,
        "shift_views": shift_views,
        "verified": verified,
        "baseline": baseline_view,
        "current_search": current_search,
        "plans": plan_views,
        "last_result": last_result,
        "unslimmed_plans": storage.count_unslimmed_plans(case_id),
        "last_result_slimmed": bool(case["last_result_json"])
        and core.SLIMMED_STOCKS_KEY in case["last_result_json"],
    }


# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------


def register_routes(app: Flask) -> None:
    # ---------------- 页面 ----------------

    @app.get("/healthz")
    def healthz() -> tuple[str, int]:
        return "ok", 200

    @app.get("/")
    def index() -> str:
        cases = storage.list_cases()
        sample_shifts = core.parse_csv_bytes(sample_data.sample_bytes("sample"))
        return render_template(
            "index.html",
            cases=cases,
            samples=sample_data.SAMPLES,
            sample_shifts=sample_shifts,
        )

    @app.get("/samples/<key>.csv")
    def download_sample(key: str):
        if key not in sample_data.SAMPLES:
            abort(404)
        path = sample_data.sample_path(key)
        return send_file(path, as_attachment=True, download_name=sample_data.SAMPLES[key]["filename"])

    @app.post("/cases/demo/<key>")
    def create_demo(key: str):
        if key not in sample_data.SAMPLES:
            abort(404)
        spec = sample_data.SAMPLES[key]
        shifts = core.parse_csv_bytes(sample_data.sample_bytes(key))
        case_id = storage.create_case(
            name=spec["params"]["name"],
            initial_stock=spec["params"]["initial_stock"],
            final_stock=spec["params"]["final_stock"],
            capacity=spec["params"]["capacity"],
            fuel_limit=spec["params"]["fuel_limit"],
            shifts=shifts,
            original_filename=spec["filename"],
        )
        flash("已载入内置示例班报，可直接试跑。", "success")
        return redirect(url_for("case_detail", case_id=case_id))

    @app.post("/cases")
    def create_case():
        try:
            params = _params_from_form(request.form)
            shifts, filename = _parse_shifts_from_payload(request)
        except AuditError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        case_id = storage.create_case(
            name=str(params["name"]),
            initial_stock=str(params["initial_stock"]),
            final_stock=str(params["final_stock"]),
            capacity=str(params["capacity"]),
            fuel_limit=str(params["fuel_limit"]),
            shifts=shifts,
            original_filename=filename or request.form.get("original_filename"),
        )
        flash(f"已创建核查 #{case_id}，解析到 {len(shifts)} 个班。", "success")
        return redirect(url_for("case_detail", case_id=case_id))

    @app.get("/cases/<int:case_id>")
    def case_detail(case_id: int) -> str:
        view = _build_detail(case_id)
        return render_template("case_detail.html", **view)

    @app.post("/cases/<int:case_id>/verify")
    def verify_shift(case_id: int):
        if storage.get_case(case_id) is None:
            abort(404)
        try:
            pos = int(request.form.get("pos", ""))
        except (TypeError, ValueError):
            flash("缺少班次参数。", "error")
            return redirect(url_for("case_detail", case_id=case_id))
        rows = storage.list_shifts(case_id)
        if pos < 0 or pos >= len(rows):
            abort(400)

        action = request.form.get("action", "verify")
        note = request.form.get("note", "").strip()
        storage.set_verification(case_id, pos, verified=(action != "unverify"), note=note)
        if action == "unverify":
            flash(f"已撤销第 {pos + 1} 班的核实标记。", "success")
        else:
            flash(f"第 {pos + 1} 班现用班报已核实，后续方案不得更换该班。", "success")
        return redirect(url_for("case_detail", case_id=case_id) + "#verifications")

    @app.post("/cases/<int:case_id>/search")
    def search_plans(case_id: int):
        view = _build_detail(case_id)
        case = view["case"]
        params = _case_decimals(case)
        verified = storage.verified_positions(case_id)
        result = core.find_min_swap_plan(
            view["shifts"],
            params["initial_stock"],
            params["final_stock"],
            params["capacity"],
            params["fuel_limit"],
            verified,
        )
        plan_id = None
        if result.get("found"):
            plan_id = storage.add_plan(case_id, result)
        storage.save_search_state(case_id, result, plan_id)

        if result.get("found"):
            nos = "、".join(f"第 {n} 班" for n in result["plan"]["swap_shift_nos"])
            flash(
                f"找到最少换班方案：换 {result['min_swap_count']} 张（{nos}），"
                f"总耗油 {result['plan']['total_consume_display']} L。",
                "success",
            )
        else:
            flash(result.get("reason", "找不到结论相反的闭合账。"), "warning")
        return redirect(url_for("case_detail", case_id=case_id) + "#search-result")

    @app.post("/cases/<int:case_id>/delete")
    def delete_case(case_id: int):
        storage.delete_case(case_id)
        flash(f"核查 #{case_id} 已删除。", "success")
        return redirect(url_for("index"))

    def _build_plan_view(case_id: int, plan_id: int) -> dict[str, Any]:
        """按原方案号打开当时保存的结果（轨迹必要时按班报+选单还原）。"""
        case = storage.get_case(case_id)
        if case is None:
            abort(404)
        plan_row = storage.get_plan(case_id, plan_id)
        if plan_row is None:
            abort(404)
        shifts = _shifts_to_domain(storage.list_shifts(case_id))
        params = _case_decimals(case)
        try:
            result = _restore_result(case_id, json.loads(plan_row["result_json"]))
        except (TypeError, ValueError):
            result = None
        swaps = json.loads(plan_row["swaps_json"])
        usability = core.plan_usability(swaps, storage.verified_positions(case_id))

        # 逐班轨迹视图：选用哪份日志 + 当时续算的班末存量
        trajectory = []
        plan = result.get("plan") if isinstance(result, dict) else None
        stocks = plan.get("stocks") if isinstance(plan, dict) else None
        if isinstance(stocks, list) and len(stocks) == len(shifts):
            for i, shift in enumerate(shifts):
                use_alt = i in swaps
                report = shift.alternative if use_alt else shift.current
                trajectory.append(
                    {
                        "label": shift.display_name,
                        "use_alt": use_alt,
                        "refuel": report.refuel,
                        "consume": report.consume,
                        "stock_display": core.format_liters(stocks[i]),
                    }
                )

        return {
            "case": case,
            "plan_row": plan_row,
            "swaps": swaps,
            "swap_nos": [p + 1 for p in swaps],
            "result": result,
            "trajectory": trajectory,
            "usability": usability,
            "conclusion_zh": core.conclusion_zh(plan_row["conclusion"]),
            "total_consume_display": core.format_liters(plan_row["total_consume"]),
            "verified_at_search": (
                sorted(int(p) for p in result.get("verified_positions", []))
                if isinstance(result, dict)
                else []
            ),
        }

    @app.get("/cases/<int:case_id>/plans/<int:plan_id>")
    def plan_detail(case_id: int, plan_id: int) -> str:
        view = _build_plan_view(case_id, plan_id)
        return render_template("plan_detail.html", **view)

    @app.post("/cases/<int:case_id>/slim")
    def slim_case(case_id: int):
        if storage.get_case(case_id) is None:
            abort(404)
        try:
            batch_size = int(request.form.get("batch_size", "20"))
        except (TypeError, ValueError):
            batch_size = 20
        summary = storage.slim_case_history(case_id, batch_size)
        failed = summary["failed_batch"]
        if failed is not None:
            flash(
                f"第 {failed['batch']} 批写入失败（{failed.get('error', '未知错误')}），"
                f"该批已整批回滚、保持原样可查，可稍后重试。"
                f"此前已瘦身 {summary['plans_slimmed']} 条、保留原值 {summary['plans_kept']} 条，"
                f"剩余 {summary['remaining_plans']} 条未处理。",
                "error",
            )
        elif summary["plans_processed"] == 0 and summary["last_result"] in ("skipped", "kept"):
            flash("没有需要瘦身的旧数据：方案与最近一次搜索均已是瘦身存储。", "success")
        else:
            last_zh = {"slimmed": "已瘦身", "kept": "保留原值", "skipped": "无需处理"}.get(
                summary["last_result"], summary["last_result"]
            )
            flash(
                f"分批瘦身完成：{len(summary['batches'])} 批共处理 {summary['plans_processed']} 条方案"
                f"（瘦身 {summary['plans_slimmed']} 条、对不上保留原值 {summary['plans_kept']} 条），"
                f"最近一次搜索：{last_zh}。按原方案号仍可打开当时的轨迹。",
                "success",
            )
        return redirect(url_for("case_detail", case_id=case_id) + "#plans")

    # ---------------- JSON API ----------------

    @app.get("/api/cases")
    def api_list_cases():
        rows = storage.list_cases()
        return jsonify(
            {
                "ok": True,
                "cases": [
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "shift_count": r["shift_count"],
                        "verified_count": r["verified_count"],
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ],
            }
        )

    @app.post("/api/cases")
    def api_create_case():
        try:
            if request.is_json:
                body = request.get_json(silent=True) or {}
                params = _params_from_form(body)
            else:
                params = _params_from_form(request.form)
            shifts, filename = _parse_shifts_from_payload(request)
        except AuditError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        case_id = storage.create_case(
            name=str(params["name"]),
            initial_stock=str(params["initial_stock"]),
            final_stock=str(params["final_stock"]),
            capacity=str(params["capacity"]),
            fuel_limit=str(params["fuel_limit"]),
            shifts=shifts,
            original_filename=filename,
        )
        return jsonify({"ok": True, "id": case_id, "url": url_for("case_detail", case_id=case_id)})

    @app.get("/api/cases/<int:case_id>")
    def api_case_detail(case_id: int):
        view = _build_detail(case_id)
        case = view["case"]
        case_dict = {k: case[k] for k in case.keys()}
        if view["last_result"] is not None:
            # last_result_json 对外仍是还原后的完整结果串，瘦身只是落库细节
            case_dict["last_result_json"] = json.dumps(view["last_result"], ensure_ascii=False)
        return jsonify(
            {
                "ok": True,
                "case": case_dict,
                "verified_positions_0based": sorted(view["verified"]),
                "verified_shift_nos": [p + 1 for p in sorted(view["verified"])],
                "baseline": view["baseline"],
                "current_search": view["current_search"],
                "plans": [
                    {
                        "id": p["row"]["id"],
                        "swaps_0based": p["swaps"],
                        "swapped_shift_nos": p["swap_nos"],
                        "swap_count": p["row"]["swap_count"],
                        "total_consume": p["row"]["total_consume"],
                        "conclusion": p["row"]["conclusion"],
                        "created_at": p["row"]["created_at"],
                        "usability": p["usability"],
                        "is_current_optimal": p["is_current_optimal"],
                    }
                    for p in view["plans"]
                ],
                "last_result": view["last_result"],
            }
        )

    @app.post("/api/cases/<int:case_id>/verify")
    def api_verify(case_id: int):
        if storage.get_case(case_id) is None:
            return jsonify({"ok": False, "error": "case not found"}), 404
        body = request.get_json(silent=True) if request.is_json else request.form
        body = body or {}
        try:
            shift_no = int(body.get("shift_no", body.get("pos", 0)))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "shift_no 必须是整数（班次号，从 1 开始）"}), 400

        rows = storage.list_shifts(case_id)
        # 兼容 shift_no（1-based）与 pos（0-based）
        if "pos" in body and "shift_no" not in body:
            pos = shift_no
        else:
            pos = shift_no - 1
        if pos < 0 or pos >= len(rows):
            return jsonify({"ok": False, "error": f"班次超出范围 1..{len(rows)}"}), 400

        verified_flag = body.get("verified", body.get("action", "verify") != "unverify")
        if isinstance(verified_flag, str):
            verified_flag = verified_flag.strip().lower() not in ("0", "false", "no", "unverify")
        storage.set_verification(case_id, pos, bool(verified_flag), str(body.get("note", "")))
        return jsonify(
            {
                "ok": True,
                "shift_no": pos + 1,
                "verified": bool(verified_flag),
                "verified_shift_nos": [p + 1 for p in storage.verified_positions(case_id)],
            }
        )

    @app.post("/api/cases/<int:case_id>/search")
    def api_search(case_id: int):
        view = _build_detail(case_id)
        case = view["case"]
        params = _case_decimals(case)
        verified = storage.verified_positions(case_id)
        result = core.find_min_swap_plan(
            view["shifts"],
            params["initial_stock"],
            params["final_stock"],
            params["capacity"],
            params["fuel_limit"],
            verified,
        )
        plan_id = None
        if result.get("found"):
            plan_id = storage.add_plan(case_id, result)
        storage.save_search_state(case_id, result, plan_id)
        return jsonify({"ok": True, "plan_id": plan_id, "result": result})

    @app.get("/api/cases/<int:case_id>/plans/<int:plan_id>")
    def api_plan_detail(case_id: int, plan_id: int):
        """按原方案号读回当时保存的完整结果（瘦身轨迹读取时还原）。"""
        if storage.get_case(case_id) is None:
            return jsonify({"ok": False, "error": "case not found"}), 404
        plan_row = storage.get_plan(case_id, plan_id)
        if plan_row is None:
            return jsonify({"ok": False, "error": "plan not found"}), 404
        try:
            result = _restore_result(case_id, json.loads(plan_row["result_json"]))
        except (TypeError, ValueError):
            result = None
        swaps = json.loads(plan_row["swaps_json"])
        return jsonify(
            {
                "ok": True,
                "plan": {
                    "id": plan_row["id"],
                    "swaps_0based": swaps,
                    "swapped_shift_nos": [p + 1 for p in swaps],
                    "swap_count": plan_row["swap_count"],
                    "total_consume": plan_row["total_consume"],
                    "conclusion": plan_row["conclusion"],
                    "created_at": plan_row["created_at"],
                    "slimmed": plan_row["slimmed_at"] is not None,
                },
                "result": result,
            }
        )

    @app.post("/api/cases/<int:case_id>/slim")
    def api_slim_case(case_id: int):
        """对单个航次分批瘦身旧方案与最近一次搜索结果（可重试）。"""
        if storage.get_case(case_id) is None:
            return jsonify({"ok": False, "error": "case not found"}), 404
        body = request.get_json(silent=True) if request.is_json else request.form
        body = body or {}
        try:
            batch_size = int(body.get("batch_size", 20))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "batch_size 必须是整数"}), 400
        summary = storage.slim_case_history(case_id, batch_size)
        return jsonify({"ok": summary["failed_batch"] is None, "summary": summary})

    @app.post("/api/analyze")
    def api_analyze():
        """无状态核算：参数 + CSV/shifts + 可选 verified 班次号。"""
        try:
            if request.is_json:
                body = request.get_json(silent=True) or {}
                params = _params_from_form(body)
            else:
                params = _params_from_form(request.form)
            shifts, _ = _parse_shifts_from_payload(request)

            raw_verified = (
                body.get("verified", body.get("verified_shifts", []))
                if request.is_json
                else request.form.get("verified", request.form.get("verified_shifts", ""))
            )
            verified_nos = _coerce_int_list(raw_verified)
            n = len(shifts)
            verified_pos = []
            for no in verified_nos:
                # 1-based 班次号；若调用方显式给 0 则按 0-based 处理
                pos = no - 1 if no >= 1 else no
                if pos < 0 or pos >= n:
                    raise AuditError(f"verified 中的班次 {no} 超出范围 1..{n}")
                verified_pos.append(pos)
        except AuditError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        result = core.find_min_swap_plan(
            shifts,
            params["initial_stock"],
            params["final_stock"],
            params["capacity"],
            params["fuel_limit"],
            verified_pos,
        )
        result["ok"] = True
        result["shift_count"] = n
        return jsonify(result)


def _coerce_int_list(raw: Any) -> list[int]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        out = []
        for x in raw:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                raise AuditError(f"verified 列表项不是整数：{x!r}")
        return out
    if isinstance(raw, str):
        return [int(x) for x in raw.replace(";", ",").split(",") if x.strip()]
    raise AuditError("verified 必须是班次号数组或逗号分隔字符串")
