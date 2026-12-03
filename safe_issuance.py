#!/usr/bin/env python3
"""Command line interface and worked acceptance scenarios for safe_issuance.

Examples:

    python3 safe_issuance.py demo --workdir /tmp/safe-issuance-demo
    python3 key_shelf.py stock lab v3 abab... --inventory creds.json
    python3 key_shelf.py acknowledge lab v3 reader1 --inventory creds.json
    python3 safe_issuance.py init --ledger shift.json --policy reserved
    python3 safe_issuance.py add-cost --ledger shift.json --code C2 --units 2
    python3 safe_issuance.py register-station --ledger shift.json --id S1 ...
    python3 safe_issuance.py balance --ledger shift.json
    python3 safe_issuance.py issue --ledger shift.json --order ORD-1 --cost C3
    python3 safe_issuance.py verify --ledger shift.json --credentials creds.json
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import safe_ledger as sl

FINGERPRINT = "abababababababababababababababababababababababababababababababab"
T0 = "2026-12-03T08:00:00+00:00"
T1 = "2026-12-03T08:05:00+00:00"
T2 = "2026-12-03T08:06:00+00:00"
T3 = "2026-12-03T08:07:00+00:00"
T4 = "2026-12-03T09:00:00+00:00"
T5 = "2026-12-03T09:59:00+00:00"
URGENT_DUE = "2026-12-03T10:00:00+00:00"


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def check(checks: list[dict[str, Any]], name: str, condition: bool, detail: Any = None) -> None:
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    checks.append({"name": name, "ok": True, "detail": detail})


def seed_metering(ledger: sl.Ledger) -> None:
    """Seed IDs 1..3 and the two overlapping closed meter segments."""
    ledger.record_usage("R-1", "1", 1, at=T0)
    ledger.record_usage("R-2", "2", 3, at=T0)
    ledger.record_usage("R-3", "3", 1, at=T0)
    ledger.record_segment("MB-1", 1, 2, 4, at=T1)
    ledger.record_segment("MB-2", 2, 3, 4, at=T2)
    # Replayed transport must be audited but must not create another constraint.
    ledger.record_segment("MB-1", 1, 2, 4, delivery_id="RED-SEG-1", at=T3)
    ledger.record_usage("R-2", "2", 3, delivery_id="RED-R2", at=T3)


def seed_station(ledger: sl.Ledger, supports: list[str] | None = None) -> None:
    ledger.register_station(
        "S1", "lab", "v3",
        supports=supports or ["C1", "C3"],
        name="一号模拟签发台",
        credential_fingerprint=FINGERPRINT,
    )


def build_credentials(path: Path) -> sl.CredentialDesk:
    desk = sl.CredentialDesk(path)
    if desk.get("lab", "v3") is None:
        desk.register("lab", "v3", FINGERPRINT)
    desk.acknowledge("lab", "v3", "reader1")
    return desk


def run_demo(workdir: str | Path | None = None) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    if workdir is None:
        root = Path(tempfile.mkdtemp(prefix="safe-issuance-demo-"))
    else:
        root = Path(workdir)
        if root.exists() and any(root.iterdir()):
            root = root / f"run-{uuid.uuid4().hex[:8]}"
        root.mkdir(parents=True, exist_ok=True)

    credential_path = root / "credential_inventory.json"
    desk = build_credentials(credential_path)
    result: dict[str, Any] = {"ok": True, "workdir": str(root),
                              "credential_inventory": str(credential_path), "checks": checks}

    # ---- Scenario A: overlapping segments reconcile to five actual units --
    path_a = root / "A_overlap_balance4.json"
    ledger_a = sl.Ledger.create(path_a, capacity=9, policy="free")
    seed_station(ledger_a)
    seed_metering(ledger_a)
    report_a = sl.balance_report(ledger_a)
    check(checks, "A: IDs+segments occupy exactly 5",
          report_a["occupied_min"] == 5 and report_a["occupied_max"] == 5,
          report_a["occupied_boundary"])
    check(checks, "A: segment double coverage of ID2 is 3 units",
          report_a["overlap"]["duplicate_units"] == 3, report_a["overlap"])
    check(checks, "A: safe permit is 4", report_a["safe_remaining"] == 4,
          report_a["safe_remaining"])
    check(checks, "A: one C3 order is approvable", report_a["approvals"]["C3"]["general"] is True)

    # Restore this exact event log before the normal successful issuance.
    maintenance_path = root / "C_maintenance_lock.json"
    shutil.copy2(path_a, maintenance_path)
    ledger_m = sl.Ledger.open(maintenance_path)

    window_a = sl.IssuanceWindow(ledger_a, desk)
    outcome_a = window_a.issue_order(
        "ORD-A-HEAVY", "C3", customer="紧急客户-基线三单位",
        channel="general", station_id="S1", at=T4,
    )
    check(checks, "A: C3 ticket issued", outcome_a.approved and outcome_a.ticket is not None,
          outcome_a.to_dict())
    verify_a = sl.verify_ledger(ledger_a, desk)
    check(checks, "A: ticket and chain independently verify", verify_a["ok"], verify_a)
    report_a_after = sl.balance_report(ledger_a)
    check(checks, "A: issued C3 deducts committable usage",
          report_a_after["safe_remaining"] == 1, report_a_after["safe_remaining"])

    # ---- Scenario C: restored ledger + inspector maintenance lock ---------
    ledger_m.set_station_status(
        "S1", "maintenance", inspector="巡检员-林",
        reason="巡检锁定设备入维修，禁止原台签发", at=T4,
    )
    window_m = sl.IssuanceWindow(ledger_m, desk)
    outcome_m = window_m.issue_order(
        "ORD-M-HEAVY", "C3", customer="维修锁测试客户",
        channel="general", station_id="S1", at=T5,
    )
    check(checks, "C: locked original station cannot issue",
          (not outcome_m.approved and outcome_m.certificate is not None
           and outcome_m.certificate["reason"] == "station_maintenance"),
          outcome_m.to_dict())
    verify_m = sl.verify_ledger(ledger_m, desk)
    check(checks, "C: maintenance denial certificate verifies", verify_m["ok"], verify_m)
    check(checks, "C: no ticket exists on locked ledger",
          len(ledger_m.state["tickets"]) == 0)

    # ---- Scenario B: late legal reissue for ID4 drops permit to one ------
    path_b = root / "B_late_id4_balance1.json"
    ledger_b = sl.Ledger.create(path_b, capacity=9, policy="free")
    seed_station(ledger_b)
    seed_metering(ledger_b)
    ledger_b.record_usage(
        "R-4-LATE", "4", 3, kind="late_legal_reissue",
        flags=["late", "legal_reissue"], at=T4,
    )
    # A later transport of the same numeric subject is a duplicate mapping.
    ledger_b.record_usage(
        "R-4-RED", "4", 3, kind="duplicate_transport",
        flags=["replayed_callback"], at=T5,
    )
    report_b = sl.balance_report(ledger_b)
    check(checks, "B: late ID4 confirms 3 more units",
          report_b["occupied_max"] == 8 and report_b["safe_remaining"] == 1,
          report_b["occupied_boundary"])
    check(checks, "B: duplicate ID4 callback does not deduct again",
          report_b["occupied_max"] == 8 and "4" in report_b["duplicate_subjects"],
          report_b["duplicate_subjects"])
    check(checks, "B: C3 is no longer safe", report_b["approvals"]["C3"]["general"] is False)
    window_b = sl.IssuanceWindow(ledger_b, desk)
    outcome_b = window_b.issue_order(
        "ORD-B-HEAVY", "C3", customer="迟到回条后的三单位客户",
        channel="general", station_id="S1", at=T5,
    )
    check(checks, "B: C3 order receives under-capacity decision",
          (not outcome_b.approved and outcome_b.certificate is not None
           and outcome_b.certificate["reason"] == "insufficient_safe_balance"
           and outcome_b.certificate["deficit_units"] == 2),
          outcome_b.to_dict())
    verify_b = sl.verify_ledger(ledger_b, desk)
    check(checks, "B: denial certificate verifies", verify_b["ok"], verify_b)

    # ---- Policy R: guaranteed peak reserve serves urgent on time ----------
    path_r = root / "P_reserved_urgent.json"
    ledger_r = sl.Ledger.create(path_r, capacity=9, policy="reserved")
    seed_station(ledger_r)
    seed_metering(ledger_r)
    ledger_r.lock_peak_reserve(
        "PEAK-1", 3, contract="保底高峰时段：锁定三单位急件余额", max_tickets=1, at=T3,
    )
    try:
        ledger_r.lock_peak_reserve("PEAK-2", 3, at=T3)
        raise AssertionError("second peak slot was accepted")
    except sl.LedgerError as exc:
        check(checks, "R: only one peak contract slot is allowed",
              "only one peak" in str(exc), str(exc))
    report_r0 = sl.balance_report(ledger_r)
    check(checks, "R: reserve 3 leaves only 1 for ordinary customers",
          report_r0["safe_remaining"] == 4
          and report_r0["pools"]["urgent_reserve_remaining"] == 3
          and report_r0["pools"]["general_available"] == 1,
          report_r0["pools"])

    window_r = sl.IssuanceWindow(ledger_r, desk)
    ordinary_r = window_r.issue_order(
        "ORD-R-ORD", "C3", customer="普通客户-先到",
        channel="general", station_id="S1", at=T4,
    )
    check(checks, "R: ordinary C3 cannot consume urgent reserve",
          (not ordinary_r.approved and ordinary_r.certificate["reason"]
           == "insufficient_safe_balance"
           and ordinary_r.certificate["available_units"] == 1),
          ordinary_r.to_dict())

    urgent_r = window_r.issue_order(
        "ORD-R-URG", "C3", customer="保底急件-当场到期",
        channel="urgent", station_id="S1", due_at=URGENT_DUE, at=T5,
    )
    check(checks, "R: urgent C3 is issued on time from locked reserve",
          urgent_r.approved and urgent_r.ticket is not None
          and urgent_r.ticket["pool"] == "urgent_reserve"
          and urgent_r.ticket["units"] == 3,
          urgent_r.to_dict())
    verify_r = sl.verify_ledger(ledger_r, desk)
    check(checks, "R: urgent ticket verifies against credential desk", verify_r["ok"], verify_r)
    report_r1 = sl.balance_report(ledger_r)
    check(checks, "R: after urgent issue global permit is 1 and reserve is spent",
          report_r1["safe_remaining"] == 1
          and report_r1["pools"]["urgent_reserve_remaining"] == 0
          and report_r1["pools"]["general_available"] == 1,
          report_r1["pools"])
    order_seq_ordinary = ledger_r.state["orders"]["ORD-R-ORD"]["event_seq"]
    order_seq_urgent = ledger_r.state["orders"]["ORD-R-URG"]["event_seq"]
    check(checks, "R: ordinary arrival is evaluated before urgent issuance",
          order_seq_ordinary < order_seq_urgent,
          [order_seq_ordinary, order_seq_urgent])

    # ---- Policy F: free pool serves ordinary first; urgent gets proof -----
    path_f = root / "F_free_pool.json"
    ledger_f = sl.Ledger.create(path_f, capacity=9, policy="free")
    seed_station(ledger_f)
    seed_metering(ledger_f)
    window_f = sl.IssuanceWindow(ledger_f, desk)
    ordinary_f = window_f.issue_order(
        "ORD-F-ORD", "C3", customer="普通客户-先到",
        channel="general", station_id="S1", at=T4,
    )
    check(checks, "F: ordinary C3 consumes current confident balance",
          ordinary_f.approved and ordinary_f.ticket is not None, ordinary_f.to_dict())
    report_f_after_ordinary = sl.balance_report(ledger_f)
    check(checks, "F: ordinary issue leaves one safe unit",
          report_f_after_ordinary["safe_remaining"] == 1,
          report_f_after_ordinary["safe_remaining"])

    urgent_f = window_f.issue_order(
        "ORD-F-URG", "C3", customer="自由余量急件-当场到期",
        channel="urgent", station_id="S1", due_at=URGENT_DUE, at=T5,
    )
    check(checks, "F: later urgent receives verifiable under-delivery evidence",
          (not urgent_f.approved and urgent_f.certificate is not None
           and urgent_f.certificate["reason"] == "insufficient_safe_balance"
           and urgent_f.certificate["units_requested"] == 3
           and urgent_f.certificate["available_units"] == 1
           and urgent_f.certificate["deficit_units"] == 2),
          urgent_f.to_dict())
    verify_f = sl.verify_ledger(ledger_f, desk)
    check(checks, "F: ordinary ticket and shortfall certificate verify", verify_f["ok"], verify_f)

    # ---- Extensibility: acceptor adds a cost kind and one issuance --------
    path_e = root / "E_new_cost.json"
    ledger_e = sl.Ledger.create(path_e, capacity=9, policy="free")
    ledger_e.add_cost_kind("C2", 2, name="验收新增二单位成本")
    ledger_e.register_station(
        "S1", "lab", "v3", supports=["C1", "C2", "C3"],
        name="一号模拟签发台", credential_fingerprint=FINGERPRINT,
    )
    seed_metering(ledger_e)
    window_e = sl.IssuanceWindow(ledger_e, desk)
    new_cost_order = window_e.issue_order(
        "ORD-NEW-C2", "C2", customer="验收人新增成本签发",
        channel="general", station_id="S1", at=T5,
    )
    check(checks, "E: acceptor can add C2 and issue one C2 ticket",
          new_cost_order.approved and new_cost_order.ticket["units"] == 2,
          new_cost_order.to_dict())
    verify_e = sl.verify_ledger(ledger_e, desk)
    check(checks, "E: new-cost ticket verifies", verify_e["ok"], verify_e)

    result["scenarios"] = {
        "A_overlap": {
            "ledger": str(path_a),
            "balance_before": report_a,
            "issuance": outcome_a.to_dict(),
            "verification": verify_a,
            "balance_after": report_a_after,
        },
        "C_maintenance": {
            "ledger": str(maintenance_path),
            "maintenance_decision": outcome_m.to_dict(),
            "verification": verify_m,
        },
        "B_late_id4": {
            "ledger": str(path_b),
            "balance_before_new_order": report_b,
            "decision": outcome_b.to_dict(),
            "verification": verify_b,
        },
        "R_reserved_guaranteed": {
            "ledger": str(path_r),
            "balance_after_lock": report_r0,
            "ordinary_decision": ordinary_r.to_dict(),
            "urgent_issuance": urgent_r.to_dict(),
            "balance_after": report_r1,
            "verification": verify_r,
        },
        "F_free_pool": {
            "ledger": str(path_f),
            "ordinary_issuance": ordinary_f.to_dict(),
            "urgent_shortfall": urgent_f.to_dict(),
            "verification": verify_f,
        },
        "E_new_cost": {
            "ledger": str(path_e),
            "new_cost_issuance": new_cost_order.to_dict(),
            "verification": verify_e,
        },
    }
    result["summary"] = {
        "cap_example": {"evidence": {"1": 1, "2": 3, "3": 1},
                        "segments": [[1, 2, 4], [2, 3, 4]],
                        "actual_occupied": 5, "safe_remaining": 4,
                        "can_accept_c3": True},
        "late_id4": {"additional_confirmed": 3, "occupied": 8,
                     "safe_remaining": 1, "can_accept_c3": False},
        "maintenance": {"station": "S1", "decision": "station_maintenance"},
        "reserved_policy": {"ordinary_c3": "denied_deferred",
                            "urgent_c3": "issued_on_time_from_3_unit_reserve"},
        "free_policy": {"ordinary_c3": "issued",
                        "urgent_c3": "shortfall_certificate_deficit_2"},
        "new_cost": {"code": "C2", "units": 2, "ticket": new_cost_order.ticket["ticket_id"]},
        "all_checks_passed": all(item["ok"] for item in checks),
    }
    return result


# ---------------------------------------------------------------------------
# CLI dispatch
# ---------------------------------------------------------------------------


def common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--ledger", default="ledger.json", help="event-sourced ledger path")
    parser.add_argument("--credentials", default="inventory.json", help="key_shelf inventory path")
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="可核查安全余额账与签发窗口")
    sub = parser.add_subparsers(dest="action", required=True)
    common = common_parser()

    demo = sub.add_parser("demo", help="运行全部验收场景")
    demo.add_argument("--workdir", default=None)

    init = sub.add_parser("init", parents=[common], help="创建新账本")
    init.add_argument("--capacity", type=int, default=9)
    init.add_argument("--policy", choices=["free", "reserved"], default="free")

    add_cost = sub.add_parser("add-cost", parents=[common], help="新增一种可签发成本")
    add_cost.add_argument("--code", required=True)
    add_cost.add_argument("--units", type=int, required=True)
    add_cost.add_argument("--name", default=None)

    station = sub.add_parser("register-station", parents=[common], help="注册模拟签发台")
    station.add_argument("--id", required=True)
    station.add_argument("--service", required=True)
    station.add_argument("--revision", required=True)
    station.add_argument("--name", default=None)
    station.add_argument("--supports", default="", help="comma-separated cost codes")
    station.add_argument("--fingerprint", default=None)

    maintain = sub.add_parser("maintain", parents=[common], help="把签发台锁入维修或恢复")
    maintain.add_argument("--station", required=True)
    maintain.add_argument("--inspector", default="")
    maintain.add_argument("--reason", default="")
    maintain.add_argument("--activate", action="store_true")

    capability = sub.add_parser("station-support", parents=[common],
                                help="为模拟签发台增加一种可承做成本")
    capability.add_argument("--station", required=True)
    capability.add_argument("--cost", required=True)

    usage = sub.add_parser("usage", parents=[common], help="录入精确用量回条")
    usage.add_argument("--evidence", required=True)
    usage.add_argument("--subject", required=True)
    usage.add_argument("--units", type=int, required=True)
    usage.add_argument("--kind", default="metered_usage")
    usage.add_argument("--flags", default="")
    usage.add_argument("--delivery-id", default=None)
    usage.add_argument("--at", default=None)

    segment = sub.add_parser("segment", parents=[common], help="录入闭区段批量计量")
    segment.add_argument("--batch", required=True)
    segment.add_argument("--start", type=int, required=True)
    segment.add_argument("--end", type=int, required=True)
    segment.add_argument("--total", type=int, required=True)
    segment.add_argument("--delivery-id", default=None)
    segment.add_argument("--at", default=None)

    pending = sub.add_parser("pending", parents=[common], help="登记尚无结局的旧回条")
    pending.add_argument("--receipt", required=True)
    pending.add_argument("--subject", required=True)
    pending.add_argument("--possible", type=int, required=True)
    pending.add_argument("--at", default=None)

    reserve = sub.add_parser("lock-reserve", parents=[common], help="锁定一个高峰急件余额")
    reserve.add_argument("--slot", required=True)
    reserve.add_argument("--units", type=int, required=True)
    reserve.add_argument("--contract", default="guaranteed-peak")
    reserve.add_argument("--max-tickets", type=int, default=1)
    reserve.add_argument("--at", default=None)

    issue = sub.add_parser("issue", parents=[common], help="通过唯一签发窗口签发工单")
    issue.add_argument("--order", required=True)
    issue.add_argument("--cost", required=True)
    issue.add_argument("--customer", default="")
    issue.add_argument("--channel", choices=["general", "urgent"], default="general")
    issue.add_argument("--station", default=None)
    issue.add_argument("--due", default=None)
    issue.add_argument("--at", default=None)

    balance = sub.add_parser("balance", parents=[common], help="输出消耗边界与许可数量")
    verify = sub.add_parser("verify", parents=[common], help="校验哈希链、作品票与欠交凭据")
    ticket = sub.add_parser("ticket", parents=[common], help="查询一张作品票")
    ticket.add_argument("--ticket-id", default=None)
    ticket.add_argument("--order", default=None)
    tickets = sub.add_parser("tickets", parents=[common], help="列出全部不可撤销作品票")
    return parser


def dispatch(args: argparse.Namespace) -> Any:
    if args.action == "demo":
        return run_demo(args.workdir)

    ledger = sl.Ledger.open(args.ledger) if args.action != "init" else None
    credentials = sl.CredentialDesk(args.credentials)

    if args.action == "init":
        ledger = sl.Ledger.create(args.ledger, capacity=args.capacity, policy=args.policy)
        return {"ok": True, "ledger": str(ledger.path), "capacity": args.capacity,
                "policy": args.policy, "cost_kinds": ledger.state["cost_kinds"]}

    if args.action == "add-cost":
        return {"ok": True, "cost": ledger.add_cost_kind(args.code, args.units, args.name)}

    if args.action == "register-station":
        supports = [x.strip() for x in args.supports.split(",") if x.strip()] or None
        return {"ok": True, "station": ledger.register_station(
            args.id, args.service, args.revision, supports=supports,
            name=args.name, credential_fingerprint=args.fingerprint)}

    if args.action == "maintain":
        status = "active" if args.activate else "maintenance"
        return {"ok": True, "station": ledger.set_station_status(
            args.station, status, inspector=args.inspector, reason=args.reason)}

    if args.action == "station-support":
        return {"ok": True, "station": ledger.add_station_support(args.station, args.cost)}

    if args.action == "usage":
        flags = [x.strip() for x in args.flags.split(",") if x.strip()]
        return {"ok": True, "result": ledger.record_usage(
            args.evidence, args.subject, args.units, kind=args.kind, flags=flags,
            delivery_id=args.delivery_id, at=args.at)}

    if args.action == "segment":
        return {"ok": True, "result": ledger.record_segment(
            args.batch, args.start, args.end, args.total,
            delivery_id=args.delivery_id, at=args.at)}

    if args.action == "pending":
        return {"ok": True, "result": ledger.record_pending_receipt(
            args.receipt, args.subject, args.possible, at=args.at)}

    if args.action == "lock-reserve":
        return {"ok": True, "peak": ledger.lock_peak_reserve(
            args.slot, args.units, contract=args.contract,
            max_tickets=args.max_tickets, at=args.at)}

    if args.action == "issue":
        window = sl.IssuanceWindow(ledger, credentials)
        outcome = window.issue_order(
            args.order, args.cost, customer=args.customer, channel=args.channel,
            station_id=args.station, due_at=args.due, at=args.at)
        return outcome.to_dict()

    if args.action == "balance":
        return sl.balance_report(ledger)

    if args.action == "verify":
        return sl.verify_ledger(ledger, credentials)

    if args.action == "ticket":
        ticket_obj = sl.find_ticket(ledger, ticket_id=args.ticket_id, order_id=args.order)
        if ticket_obj is None:
            raise sl.LedgerError("ticket not found")
        return ticket_obj

    if args.action == "tickets":
        return {"ok": True, "tickets": list(ledger.state["tickets"].values()),
                "certificates": list(ledger.state["certificates"].values())}

    raise sl.LedgerError(f"unsupported action: {args.action}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = dispatch(args)
        print_json(result)
        return 0
    except (sl.LedgerError, AssertionError, ValueError, KeyError) as exc:
        print_json({"ok": False, "error": str(exc)})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
