"""Auditable safe-balance ledger and issuance window.

The module is standard-library only.  ``key_shelf.py`` is the credential desk:
a station may only use a service revision whose public fingerprint is stocked
and whose confirmation has been acknowledged there.

The accounting model is event sourced.  Every mutation is appended to a
hash-chained event log; tickets and under-delivery certificates carry their own
SHA-256 hashes and can be checked independently by :func:`verify_ledger`.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import key_shelf  # noqa: E402

GENESIS_HASH = "0" * 64
CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,31}$")
DEFAULT_COST_KINDS = {
    "C1": {"code": "C1", "name": "单单位签发", "units": 1},
    "C3": {"code": "C3", "name": "三单位高成本签发", "units": 3},
}


class LedgerError(RuntimeError):
    """Base class for ledger, evidence and issuance setup errors."""


class ReconciliationConflict(LedgerError):
    """Received evidence cannot be made consistent."""


class NoFeasibleUsage(ReconciliationConflict):
    pass


def canonical(value: Any) -> str:
    """Deterministic JSON encoding used by all hashes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_object(value: dict[str, Any]) -> str:
    return sha256_text(canonical(value))


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def natural_key(value: str) -> tuple[int, Any]:
    return (0, int(value)) if str(value).isdigit() else (1, str(value))


# ---------------------------------------------------------------------------
# Credential desk adapter around the existing key_shelf inventory
# ---------------------------------------------------------------------------


class CredentialDesk:
    """Read/write the same inventory.json format as ``key_shelf.py``."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.inventory = key_shelf.read_inventory(self.path)

    def reload(self) -> None:
        self.inventory = key_shelf.read_inventory(self.path)

    def save(self) -> None:
        key_shelf.save_inventory(self.path, self.inventory)

    def get(self, service: str, revision: str) -> dict[str, Any] | None:
        return key_shelf.find_version(self.inventory, service, revision)

    def register(self, service: str, revision: str, fingerprint: str) -> dict[str, Any]:
        if self.get(service, revision) is not None:
            raise LedgerError(f"credential already registered: {service}/{revision}")
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint or ""):
            raise LedgerError("fingerprint must be a lowercase SHA-256 hex value")
        item = {
            "service": service,
            "revision": revision,
            "fingerprint": fingerprint,
            "checked_by": [],
        }
        self.inventory["entries"].append(item)
        self.save()
        return copy.deepcopy(item)

    def acknowledge(self, service: str, revision: str, reader: str) -> dict[str, Any]:
        item = self.get(service, revision)
        if item is None:
            raise LedgerError(f"unknown credential version: {service}/{revision}")
        if reader not in item["checked_by"]:
            item["checked_by"].append(reader)
            self.save()
        return copy.deepcopy(item)

    def snapshot(self, station: dict[str, Any]) -> dict[str, Any] | None:
        item = self.get(station["service"], station["revision"])
        if item is None:
            return None
        return {
            "service": item["service"],
            "revision": item["revision"],
            "fingerprint": item["fingerprint"],
            "checked_by": list(item["checked_by"]),
            "inventory_sha256": sha256_text(canonical(self.inventory)),
        }


# ---------------------------------------------------------------------------
# Event-sourced ledger
# ---------------------------------------------------------------------------


def initial_state(policy: str = "free", capacity: int = 9) -> dict[str, Any]:
    return {
        "version": 1,
        "capacity": int(capacity),
        "policy": policy,
        "cost_kinds": copy.deepcopy(DEFAULT_COST_KINDS),
        "stations": {},
        "usage": {},
        "segments": {},
        "pending": {},
        "orders": {},
        "tickets": {},
        "certificates": {},
        "peak": None,
        "duplicate_events": [],
    }


def make_event(seq: int, event_type: str, payload: dict[str, Any],
               prev_hash: str, at: str | None) -> dict[str, Any]:
    event = {
        "seq": seq,
        "type": event_type,
        "payload": payload,
        "prev_hash": prev_hash,
        "at": at or now_iso(),
    }
    event["hash"] = sha256_text(
        f"{seq}|{event_type}|{canonical(payload)}|{prev_hash}|{event['at']}"
    )
    return event


def verify_chain(events: list[dict[str, Any]]) -> str:
    previous = GENESIS_HASH
    for event in events:
        expected = sha256_text(
            f"{event['seq']}|{event['type']}|{canonical(event['payload'])}|"
            f"{event['prev_hash']}|{event['at']}"
        )
        if event.get("prev_hash") != previous:
            raise LedgerError(f"event {event.get('seq')}: broken previous hash")
        if event.get("hash") != expected:
            raise LedgerError(f"event {event.get('seq')}: hash mismatch; ledger tampered")
        previous = event["hash"]
    return previous


def apply_event(state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    kind = event["type"]
    p = event["payload"]

    if kind == "ledger_initialized":
        state["capacity"] = int(p["capacity"])
        state["policy"] = p.get("policy", state["policy"])
        if p.get("cost_kinds"):
            state["cost_kinds"] = copy.deepcopy(p["cost_kinds"])
    elif kind == "cost_kind_added":
        state["cost_kinds"][p["code"]] = {
            "code": p["code"],
            "name": p.get("name", p["code"]),
            "units": int(p["units"]),
        }
    elif kind == "station_registered":
        state["stations"][p["station_id"]] = {
            "station_id": p["station_id"],
            "name": p.get("name", p["station_id"]),
            "service": p["service"],
            "revision": p["revision"],
            "credential_fingerprint": p.get("credential_fingerprint"),
            "supports": list(p.get("supports", [])),
            "status": "active",
            "history": [{"status": "active", "at": event["at"], "reason": "registered"}],
        }
    elif kind == "station_status_changed":
        station = state["stations"].get(p["station_id"])
        if station is None:
            raise LedgerError(f"unknown station: {p['station_id']}")
        station["status"] = p["status"]
        station["history"].append(
            {
                "status": p["status"],
                "at": event["at"],
                "inspector": p.get("inspector"),
                "reason": p.get("reason", ""),
            }
        )
    elif kind == "station_capability_added":
        station = state["stations"].get(p["station_id"])
        if station is None:
            raise LedgerError(f"unknown station: {p['station_id']}")
        if p["cost_code"] not in station["supports"]:
            station["supports"].append(p["cost_code"])
    elif kind == "usage_recorded":
        state["usage"][p["evidence_id"]] = copy.deepcopy(p)
    elif kind == "segment_recorded":
        state["segments"][p["batch_id"]] = copy.deepcopy(p)
    elif kind == "pending_receipt_recorded":
        state["pending"][p["receipt_id"]] = copy.deepcopy(p)
    elif kind == "peak_locked":
        state["peak"] = copy.deepcopy(p)
    elif kind == "ticket_issued":
        ticket = p["ticket"]
        state["tickets"][ticket["ticket_id"]] = ticket
        state["orders"][ticket["order_id"]] = {
            "order_id": ticket["order_id"],
            "status": "issued",
            "ticket_id": ticket["ticket_id"],
            "event_seq": event["seq"],
        }
    elif kind == "decision_recorded":
        cert = p["certificate"]
        state["certificates"][cert["certificate_id"]] = cert
        state["orders"][cert["order_id"]] = {
            "order_id": cert["order_id"],
            "status": p.get("order_status", "denied"),
            "certificate_id": cert["certificate_id"],
            "event_seq": event["seq"],
        }
    elif kind == "duplicate_delivery":
        state["duplicate_events"].append(copy.deepcopy(p))
    else:
        raise LedgerError(f"unknown event type: {kind}")
    return state


def replay_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    state = initial_state()
    for event in events:
        apply_event(state, event)
    return state


class Ledger:
    def __init__(self, path: str | Path, events: list[dict[str, Any]] | None = None,
                 state: dict[str, Any] | None = None):
        self.path = Path(path)
        self.events = events or []
        self.state = state or initial_state()

    @classmethod
    def create(cls, path: str | Path, capacity: int = 9, policy: str = "free") -> "Ledger":
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise LedgerError(f"ledger already exists: {path}")
        ledger = cls(path)
        ledger.append(
            "ledger_initialized",
            {
                "capacity": capacity,
                "policy": policy,
                "cost_kinds": copy.deepcopy(DEFAULT_COST_KINDS),
            },
        )
        ledger.save()
        return ledger

    @classmethod
    def open(cls, path: str | Path) -> "Ledger":
        path = Path(path)
        if not path.exists():
            raise LedgerError(f"ledger not found: {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        events = data["events"]
        verify_chain(events)
        return cls(path, events, replay_events(events))

    def save(self) -> None:
        payload = {"version": 1, "events": self.events}
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def append(self, event_type: str, payload: dict[str, Any], at: str | None = None) -> dict[str, Any]:
        event = make_event(len(self.events) + 1, event_type, payload, self.head_hash(), at)
        apply_event(self.state, event)
        self.events.append(event)
        self.save()
        return event

    def head_hash(self) -> str:
        return self.events[-1]["hash"] if self.events else GENESIS_HASH

    # -- configuration -----------------------------------------------------

    def add_cost_kind(self, code: str, units: int, name: str | None = None) -> dict[str, Any]:
        if not CODE_RE.fullmatch(code or ""):
            raise LedgerError(f"invalid cost code: {code!r}")
        if not isinstance(units, int) or units <= 0:
            raise LedgerError("cost units must be a positive integer")
        if code in self.state["cost_kinds"]:
            raise LedgerError(f"cost kind already exists: {code}")
        kind = {"code": code, "name": name or code, "units": units}
        self.append("cost_kind_added", kind)
        return kind

    def register_station(self, station_id: str, service: str, revision: str,
                         supports: list[str] | None = None, name: str | None = None,
                         credential_fingerprint: str | None = None) -> dict[str, Any]:
        if not station_id:
            raise LedgerError("station id is required")
        if station_id in self.state["stations"]:
            raise LedgerError(f"station already registered: {station_id}")
        support_codes = list(supports or self.state["cost_kinds"].keys())
        unknown = [c for c in support_codes if c not in self.state["cost_kinds"]]
        if unknown:
            raise LedgerError(f"station supports unknown cost codes: {unknown}")
        payload = {
            "station_id": station_id,
            "name": name or station_id,
            "service": service,
            "revision": revision,
            "credential_fingerprint": credential_fingerprint,
            "supports": support_codes,
        }
        self.append("station_registered", payload)
        return copy.deepcopy(self.state["stations"][station_id])

    def set_station_status(self, station_id: str, status: str, inspector: str = "",
                           reason: str = "", at: str | None = None) -> dict[str, Any]:
        if station_id not in self.state["stations"]:
            raise LedgerError(f"unknown station: {station_id}")
        if status not in {"active", "maintenance", "retired"}:
            raise LedgerError("station status must be active, maintenance or retired")
        payload = {
            "station_id": station_id,
            "status": status,
            "inspector": inspector,
            "reason": reason,
        }
        self.append("station_status_changed", payload, at=at)
        return copy.deepcopy(self.state["stations"][station_id])

    def add_station_support(self, station_id: str, cost_code: str,
                            at: str | None = None) -> dict[str, Any]:
        station = self.state["stations"].get(station_id)
        if station is None:
            raise LedgerError(f"unknown station: {station_id}")
        if cost_code not in self.state["cost_kinds"]:
            raise LedgerError(f"unknown cost kind: {cost_code}")
        payload = {"station_id": station_id, "cost_code": cost_code}
        self.append("station_capability_added", payload, at=at)
        return copy.deepcopy(self.state["stations"][station_id])

    # -- metering evidence -------------------------------------------------

    def record_usage(self, evidence_id: str, subject_id: str | int, units: int,
                     kind: str = "metered_usage", flags: list[str] | None = None,
                     receipt_hash: str | None = None, delivery_id: str | None = None,
                     at: str | None = None) -> dict[str, Any]:
        if not evidence_id:
            raise LedgerError("evidence id is required")
        units = int(units)
        if units <= 0:
            raise LedgerError("usage units must be positive")
        existing = self.state["usage"].get(evidence_id)
        if existing is not None:
            self.append(
                "duplicate_delivery",
                {
                    "kind": "usage",
                    "key": evidence_id,
                    "delivery_id": delivery_id,
                    "original_event": existing.get("evidence_id"),
                    "note": "same receipt/evidence replayed; not deducted again",
                },
                at=at,
            )
            return {"duplicate": True, "record": copy.deepcopy(existing)}
        record = {
            "evidence_id": evidence_id,
            "subject_id": str(subject_id),
            "units": units,
            "kind": kind,
            "flags": list(flags or []),
            "receipt_hash": receipt_hash,
            "delivery_id": delivery_id,
            "received_at": at or now_iso(),
        }
        self.append("usage_recorded", record, at=at)
        return {"duplicate": False, "record": record}

    def record_segment(self, batch_id: str, start: int, end: int, total_units: int,
                       delivery_id: str | None = None, order_ids: list[Any] | None = None,
                       at: str | None = None) -> dict[str, Any]:
        start, end, total_units = int(start), int(end), int(total_units)
        if start > end or total_units < 0:
            raise LedgerError("invalid closed segment or total")
        fingerprint = hash_object(
            {"start": start, "end": end, "total_units": total_units,
             "order_ids": [str(x) for x in (order_ids or [])]}
        )
        existing = self.state["segments"].get(batch_id)
        if existing is not None:
            self.append(
                "duplicate_delivery",
                {"kind": "segment", "key": batch_id, "delivery_id": delivery_id,
                 "original_batch": batch_id, "fingerprint": fingerprint},
                at=at,
            )
            return {"duplicate": True, "original_batch_id": batch_id,
                    "record": copy.deepcopy(existing)}
        for old in self.state["segments"].values():
            if old.get("fingerprint") == fingerprint:
                self.append(
                    "duplicate_delivery",
                    {"kind": "segment_content", "key": batch_id,
                     "delivery_id": delivery_id, "original_batch": old["batch_id"],
                     "fingerprint": fingerprint},
                    at=at,
                )
                return {"duplicate": True, "original_batch_id": old["batch_id"]}
        record = {
            "batch_id": batch_id,
            "start": start,
            "end": end,
            "total_units": total_units,
            "order_ids": [str(x) for x in order_ids] if order_ids is not None
            else [str(i) for i in range(start, end + 1)],
            "delivery_id": delivery_id,
            "fingerprint": fingerprint,
            "received_at": at or now_iso(),
        }
        self.append("segment_recorded", record, at=at)
        return {"duplicate": False, "record": record}

    def record_pending_receipt(self, receipt_id: str, subject_id: str | int,
                               possible_units: int, at: str | None = None) -> dict[str, Any]:
        if receipt_id in self.state["pending"]:
            return {"duplicate": True, "record": copy.deepcopy(self.state["pending"][receipt_id])}
        record = {
            "receipt_id": receipt_id,
            "subject_id": str(subject_id),
            "possible_units": int(possible_units),
            "status": "in_flight",
            "received_at": at or now_iso(),
        }
        self.append("pending_receipt_recorded", record, at=at)
        return {"duplicate": False, "record": record}

    def lock_peak_reserve(self, slot_id: str, reserve_units: int,
                          contract: str = "guaranteed-peak", max_tickets: int = 1,
                          at: str | None = None) -> dict[str, Any]:
        if self.state["policy"] != "reserved":
            raise LedgerError("peak reserve is only valid for policy=reserved")
        if self.state["peak"] is not None:
            raise LedgerError("only one peak contract time slot may be locked per shift")
        reserve_units = int(reserve_units)
        if reserve_units <= 0:
            raise LedgerError("reserve units must be positive")
        peak = {
            "slot_id": slot_id,
            "contract": contract,
            "reserve_units": reserve_units,
            "max_tickets": int(max_tickets),
            "locked_at": at or now_iso(),
        }
        self.append("peak_locked", peak, at=at)
        return copy.deepcopy(peak)


# ---------------------------------------------------------------------------
# Constraint reconciliation and safe balance
# ---------------------------------------------------------------------------


def _possible_sums(domains: dict[str, set[int]], variables: list[str]) -> set[int]:
    sums = {0}
    for variable in variables:
        values = domains[variable]
        sums = {total + value for total in sums for value in values}
    return sums


def propagate(domains: dict[str, set[int]], constraints: list[dict[str, Any]]) -> dict[str, set[int]] | None:
    domains = {name: set(values) for name, values in domains.items()}
    changed = True
    while changed:
        changed = False
        for constraint in constraints:
            ids = constraint["ids"]
            total = int(constraint["total"])
            for variable in ids:
                others = [name for name in ids if name != variable]
                possible = _possible_sums(domains, others)
                allowed = {value for value in domains[variable] if total - value in possible}
                if not allowed:
                    return None
                if allowed != domains[variable]:
                    domains[variable] = allowed
                    changed = True
    return domains


def solve_bounds(subjects: list[str], domains: dict[str, set[int]],
                 constraints: list[dict[str, Any]]) -> dict[str, Any]:
    """Enumerate the small integer model and return total min/max assignments."""
    domains = propagate(domains, constraints)
    if domains is None:
        raise NoFeasibleUsage("segment constraints have no compatible assignment")

    degree = {name: 0 for name in subjects}
    for constraint in constraints:
        for name in constraint["ids"]:
            degree[name] = degree.get(name, 0) + 1

    def search(goal: str) -> tuple[int, dict[str, int]]:
        best: int | None = None
        best_assignment: dict[str, int] | None = None

        def dfs(current: dict[str, set[int]]) -> None:
            nonlocal best, best_assignment
            unresolved = [name for name in subjects if len(current[name]) > 1]
            lower_bound = sum(min(current[name]) for name in subjects)
            upper_bound = sum(max(current[name]) for name in subjects)
            if goal == "min" and best is not None and lower_bound >= best:
                return
            if goal == "max" and best is not None and upper_bound <= best:
                return

            if not unresolved:
                assignment = {name: next(iter(current[name])) for name in subjects}
                for constraint in constraints:
                    if sum(assignment[name] for name in constraint["ids"]) != constraint["total"]:
                        return
                total = sum(assignment.values())
                if best is None or (total < best if goal == "min" else total > best):
                    best = total
                    best_assignment = dict(assignment)
                return

            variable = min(unresolved,
                           key=lambda name: (len(current[name]), -degree.get(name, 0), natural_key(name)))
            values = sorted(current[variable], reverse=(goal == "max"))
            for value in values:
                branched = {name: set(values_) for name, values_ in current.items()}
                branched[variable] = {value}
                propagated = propagate(branched, constraints)
                if propagated is not None:
                    dfs(propagated)

        dfs(domains)
        if best is None or best_assignment is None:
            raise NoFeasibleUsage("usage constraints have no feasible assignment")
        return best, best_assignment

    best_min, min_assignment = search("min")
    best_max, max_assignment = search("max")
    return {
        "min": best_min,
        "max": best_max,
        "min_assignment": min_assignment,
        "max_assignment": max_assignment,
    }


def reconcile_state(state: dict[str, Any]) -> dict[str, Any]:
    fixed: dict[str, int] = {}
    sources: dict[str, list[str]] = {}

    def add_fixed(subject: str | int, units: int, source: str) -> None:
        name = str(subject)
        units = int(units)
        if name in fixed and fixed[name] != units:
            raise ReconciliationConflict(
                f"subject {name} has incompatible usage {fixed[name]} and {units}; "
                "a late receipt cannot silently overwrite an exact confirmation"
            )
        fixed[name] = units
        sources.setdefault(name, []).append(source)

    for evidence in state["usage"].values():
        add_fixed(evidence["subject_id"], evidence["units"], f"usage:{evidence['evidence_id']}")
    for ticket in state["tickets"].values():
        add_fixed(ticket.get("subject_id", ticket["order_id"]), ticket["units"],
                  f"ticket:{ticket['ticket_id']}")

    constraints: list[dict[str, Any]] = []
    for segment in state["segments"].values():
        ids = [str(i) for i in range(int(segment["start"]), int(segment["end"]) + 1)]
        constraints.append({"ids": ids, "total": int(segment["total_units"]),
                            "batch_id": segment["batch_id"]})

    allowed_units = sorted({int(kind["units"]) for kind in state["cost_kinds"].values()
                            if int(kind["units"]) > 0}) or [1, 3]
    hard_subjects = sorted(set(fixed) | {name for c in constraints for name in c["ids"]},
                           key=natural_key)
    hard_domains = {
        name: ({fixed[name]} if name in fixed else set(allowed_units))
        for name in hard_subjects
    }
    hard = solve_bounds(hard_subjects, hard_domains, constraints)

    # Unresolved old receipts are worst-case liabilities.  A subject already
    # fixed by an exact receipt or an issued ticket is not counted twice.
    worst_fixed = dict(fixed)
    pending_candidates: dict[str, list[dict[str, Any]]] = {}
    for receipt in state["pending"].values():
        if receipt.get("status", "in_flight") == "in_flight":
            pending_candidates.setdefault(str(receipt["subject_id"]), []).append(receipt)

    pending_included: list[dict[str, Any]] = []
    pending_ignored: list[dict[str, Any]] = []
    for name, receipts in pending_candidates.items():
        if name in fixed:
            pending_ignored.append({
                "subject_id": name,
                "receipt_ids": [r["receipt_id"] for r in receipts],
                "reason": "subject already occupies a reconciled boundary",
            })
            continue
        units = max(int(r.get("possible_units", max(allowed_units))) for r in receipts)
        worst_fixed[name] = units
        pending_included.append({
            "subject_id": name,
            "receipt_ids": [r["receipt_id"] for r in receipts],
            "possible_units": units,
        })

    worst_subjects = sorted(set(hard_subjects) | set(worst_fixed), key=natural_key)
    worst_domains = {
        name: ({worst_fixed[name]} if name in worst_fixed else set(allowed_units))
        for name in worst_subjects
    }
    warnings: list[str] = []
    try:
        worst = solve_bounds(worst_subjects, worst_domains, constraints)
        occupied_min = hard["min"]
        occupied_max = worst["max"]
        reconciled_assignment = hard["max_assignment"]
    except NoFeasibleUsage as exc:
        warnings.append(f"pending worst-case model infeasible: {exc}; using confirmed boundary")
        occupied_min = hard["min"]
        occupied_max = hard["max"]
        reconciled_assignment = hard["max_assignment"]

    coverage: dict[str, list[str]] = {}
    for segment in state["segments"].values():
        for i in range(int(segment["start"]), int(segment["end"]) + 1):
            coverage.setdefault(str(i), []).append(segment["batch_id"])

    overlap_subjects = []
    segment_union_total = 0
    for name, batch_ids in sorted(coverage.items(), key=lambda item: natural_key(item[0])):
        units = int(reconciled_assignment.get(name, fixed.get(name, 0)))
        segment_union_total += units
        if len(batch_ids) > 1:
            overlap_subjects.append({
                "subject_id": name,
                "batch_ids": batch_ids,
                "coverage_count": len(batch_ids),
                "units": units,
                "duplicate_units": units * (len(batch_ids) - 1),
            })

    segment_report_sum = sum(int(s["total_units"]) for s in state["segments"].values())
    duplicate_subjects = sorted({
        evidence["subject_id"] for evidence in state["usage"].values()
        if sum(1 for e in state["usage"].values() if e["subject_id"] == evidence["subject_id"]) > 1
    }, key=natural_key)

    return {
        "capacity": int(state["capacity"]),
        "occupied_min": occupied_min,
        "occupied_max": occupied_max,
        "hard_min": hard["min"],
        "hard_max": hard["max"],
        "reconciled_assignment": hard["max_assignment"],
        "worst_assignment": worst.get("max_assignment") if 'worst' in locals() else None,
        "fixed_sources": sources,
        "segment_report_sum": segment_report_sum,
        "segment_union_occupied": segment_union_total,
        "overlap_duplicate_units": segment_report_sum - segment_union_total,
        "overlap_subjects": overlap_subjects,
        "duplicate_subjects": duplicate_subjects,
        "pending_included": pending_included,
        "pending_ignored": pending_ignored,
        "warnings": warnings,
        "conflicts": [],
    }


def balance_report(ledger: Ledger) -> dict[str, Any]:
    state = ledger.state
    model = reconcile_state(state)
    capacity = model["capacity"]
    safe_remaining = max(0, capacity - model["occupied_max"])
    optimistic_remaining = max(0, capacity - model["occupied_min"])

    peak = state.get("peak")
    reserved_total = int(peak["reserve_units"]) if peak else 0
    reserved_committed = sum(
        int(ticket["units"]) for ticket in state["tickets"].values()
        if ticket.get("pool") == "urgent_reserve"
        and (peak is None or ticket.get("peak_slot") == peak.get("slot_id"))
    )
    reserved_remaining = max(0, reserved_total - reserved_committed)
    reserve_shortfall = max(0, reserved_remaining - safe_remaining)

    if state["policy"] == "reserved" and peak is not None:
        # The contractual earmark cannot create capacity that the reconciled
        # worst case no longer supports.  Ordinary customers may use only the
        # remainder outside the unconsumed reserve.
        general_available = max(0, safe_remaining - reserved_remaining)
        urgent_available = min(reserved_remaining, safe_remaining)
    else:
        general_available = safe_remaining
        urgent_available = safe_remaining if state["policy"] == "free" else 0

    approvals: dict[str, dict[str, bool]] = {}
    for code, kind in state["cost_kinds"].items():
        units = int(kind["units"])
        approvals[code] = {
            "general": units <= general_available,
            "urgent": units <= (urgent_available if state["policy"] == "reserved" and peak else safe_remaining),
        }

    return {
        "ok": True,
        "ledger_path": str(ledger.path),
        "policy": state["policy"],
        "capacity": capacity,
        "occupied_boundary": [model["occupied_min"], model["occupied_max"]],
        "occupied_min": model["occupied_min"],
        "occupied_max": model["occupied_max"],
        "safe_remaining": safe_remaining,
        "optimistic_remaining": optimistic_remaining,
        "permit_units_next_shift": safe_remaining,
        "pools": {
            "general_available": general_available,
            "urgent_reserve_total": reserved_total,
            "urgent_reserve_committed": reserved_committed,
            "urgent_reserve_remaining": reserved_remaining,
            "urgent_available": urgent_available,
            "reserve_collateral_shortfall": reserve_shortfall,
        },
        "approvals": approvals,
        "segments": [copy.deepcopy(s) for s in state["segments"].values()],
        "overlap": {
            "segment_report_sum": model["segment_report_sum"],
            "segment_union_occupied": model["segment_union_occupied"],
            "duplicate_units": model["overlap_duplicate_units"],
            "subjects": model["overlap_subjects"],
        },
        "pending": {
            "included_in_worst_case": model["pending_included"],
            "ignored_as_already_counted": model["pending_ignored"],
        },
        "duplicate_subjects": model["duplicate_subjects"],
        "warnings": model["warnings"],
        "event_count": len(ledger.events),
        "chain_head": ledger.head_hash(),
    }


# ---------------------------------------------------------------------------
# Issuance window: the only component allowed to create work tickets
# ---------------------------------------------------------------------------


@dataclass
class IssueOutcome:
    approved: bool
    order_id: str
    ticket: dict[str, Any] | None = None
    certificate: dict[str, Any] | None = None
    event: dict[str, Any] | None = None
    duplicate: bool = False
    balance_before: dict[str, Any] | None = None
    balance_after: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "duplicate": self.duplicate,
            "order_id": self.order_id,
            "ticket": self.ticket,
            "certificate": self.certificate,
            "event_seq": self.event["seq"] if self.event else None,
            "event_hash": self.event["hash"] if self.event else None,
            "balance_before": self.balance_before,
            "balance_after": self.balance_after,
        }


class IssuanceWindow:
    def __init__(self, ledger: Ledger, credentials: CredentialDesk | None = None,
                 require_credential: bool = True):
        self.ledger = ledger
        self.credentials = credentials
        self.require_credential = require_credential and credentials is not None

    def choose_station(self, station_id: str | None, cost_code: str
                       ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        stations = self.ledger.state["stations"]
        if station_id:
            station = stations.get(station_id)
            if station is None:
                return None, "station_not_found", f"unknown station {station_id}"
            if station.get("status") != "active":
                return station, "station_maintenance", (
                    f"station {station_id} is {station.get('status')}: "
                    f"{station['history'][-1].get('reason', '')}"
                ).strip()
            if cost_code not in station.get("supports", []):
                return station, "station_unsupported_cost", (
                    f"station {station_id} cannot perform cost {cost_code}"
                )
            return station, None, None

        candidates = [
            station for station in stations.values()
            if station.get("status") == "active" and cost_code in station.get("supports", [])
        ]
        if not candidates:
            return None, "no_eligible_station", "no active station supports this cost kind"
        return sorted(candidates, key=lambda s: natural_key(s["station_id"]))[0], None, None

    def check_credential(self, station: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
        if self.credentials is None:
            return None, None, None
        item = self.credentials.get(station["service"], station["revision"])
        if item is None:
            return None, "credential_unknown", (
                f"credential desk has no {station['service']}/{station['revision']}"
            )
        if not item.get("checked_by"):
            return None, "credential_not_confirmed", (
                f"{station['service']}/{station['revision']} is stocked but not acknowledged"
            )
        expected_fp = station.get("credential_fingerprint")
        if expected_fp and expected_fp != item["fingerprint"]:
            return None, "credential_fingerprint_mismatch", "station fingerprint differs from credential desk"
        return self.credentials.snapshot(station), None, None

    def _channel_available(self, report: dict[str, Any], channel: str) -> tuple[int, str]:
        if channel == "urgent" and report["policy"] == "reserved" and self.ledger.state.get("peak"):
            return int(report["pools"]["urgent_available"]), "urgent_reserve"
        return int(report["pools"]["general_available"]), "general_pool"

    def issue_order(self, order_id: str, cost_code: str, customer: str = "",
                    channel: str = "general", station_id: str | None = None,
                    due_at: str | None = None, at: str | None = None) -> IssueOutcome:
        if not order_id:
            raise LedgerError("order id is required")
        if channel not in {"general", "urgent"}:
            raise LedgerError("channel must be general or urgent")

        state = self.ledger.state
        existing_order = state["orders"].get(order_id)
        if existing_order is not None:
            if existing_order.get("ticket_id"):
                ticket = state["tickets"][existing_order["ticket_id"]]
                return IssueOutcome(True, order_id, ticket=ticket, duplicate=True)
            cert = state["certificates"][existing_order["certificate_id"]]
            return IssueOutcome(False, order_id, certificate=cert, duplicate=True)

        balance_before = balance_report(self.ledger)
        kind = state["cost_kinds"].get(cost_code)
        if kind is None:
            return self._deny(order_id, cost_code, None, customer, channel, due_at,
                              "unknown_cost_type", f"cost kind {cost_code!r} has not been approved",
                              balance_before, None, at)
        units = int(kind["units"])

        station, station_reason, station_detail = self.choose_station(station_id, cost_code)
        if station_reason is not None:
            return self._deny(order_id, cost_code, units, customer, channel, due_at,
                              station_reason, station_detail or "", balance_before, station, at)

        credential_snapshot, cred_reason, cred_detail = self.check_credential(station)  # type: ignore[arg-type]
        if cred_reason is not None:
            return self._deny(order_id, cost_code, units, customer, channel, due_at,
                              cred_reason, cred_detail or "", balance_before, station, at)

        available, pool_name = self._channel_available(balance_before, channel)
        if units > available:
            reason = "urgent_reserve_exhausted" if channel == "urgent" and pool_name == "urgent_reserve" else "insufficient_safe_balance"
            detail = f"requested {units} units; {pool_name} has {available} safe units"
            return self._deny(order_id, cost_code, units, customer, channel, due_at,
                              reason, detail, balance_before, station, at)

        seq = len(self.ledger.events) + 1
        peak = state.get("peak")
        uses_urgent_reserve = channel == "urgent" and state["policy"] == "reserved" and peak is not None
        ticket = {
            "ticket_id": f"TKT-{order_id}",
            "order_id": order_id,
            "customer": customer,
            "channel": channel,
            "due_at": due_at,
            "cost_code": cost_code,
            "cost_name": kind["name"],
            "units": units,
            "station_id": station["station_id"],  # type: ignore[index]
            "station_name": station.get("name"),  # type: ignore[union-attr]
            "service": station["service"],  # type: ignore[index]
            "revision": station["revision"],  # type: ignore[index]
            "credential": credential_snapshot,
            "policy": state["policy"],
            "pool": "urgent_reserve" if uses_urgent_reserve else "general",
            "peak_slot": peak["slot_id"] if uses_urgent_reserve else None,
            "ledger_seq": seq,
            "prev_ledger_hash": self.ledger.head_hash(),
            "accounting_before": {
                "capacity": balance_before["capacity"],
                "occupied_boundary": balance_before["occupied_boundary"],
                "safe_remaining": balance_before["safe_remaining"],
                "pool": pool_name,
                "pool_available": available,
            },
            "issued_at": at or now_iso(),
        }
        ticket["ticket_hash"] = hash_object({k: v for k, v in ticket.items() if k != "ticket_hash"})
        event = self.ledger.append("ticket_issued", {"ticket": ticket, "decision": "approved"}, at=at)
        balance_after = balance_report(self.ledger)
        return IssueOutcome(True, order_id, ticket=ticket, event=event,
                            balance_before=balance_before, balance_after=balance_after)

    def _deny(self, order_id: str, cost_code: str, units: int | None, customer: str,
              channel: str, due_at: str | None, reason: str, detail: str,
              report: dict[str, Any], station: dict[str, Any] | None,
              at: str | None) -> IssueOutcome:
        if channel == "urgent" and report["policy"] == "reserved" and self.ledger.state.get("peak"):
            available = int(report["pools"]["urgent_available"])
            pool = "urgent_reserve"
        else:
            available = int(report["pools"]["general_available"])
            pool = "general"
        certificate = {
            "certificate_id": f"CERT-{order_id}",
            "order_id": order_id,
            "customer": customer,
            "channel": channel,
            "due_at": due_at,
            "cost_code": cost_code,
            "units_requested": units,
            "pool": pool,
            "available_units": available,
            "deficit_units": max(0, (units or 0) - available) if units is not None else None,
            "reason": reason,
            "detail": detail,
            "station_id": station["station_id"] if station else None,
            "station_status": station.get("status") if station else None,
            "accounting_before": {
                "capacity": report["capacity"],
                "occupied_boundary": report["occupied_boundary"],
                "safe_remaining": report["safe_remaining"],
                "pools": report["pools"],
            },
            "issued_at": at or now_iso(),
        }
        certificate["certificate_hash"] = hash_object(
            {k: v for k, v in certificate.items() if k != "certificate_hash"}
        )
        event = self.ledger.append(
            "decision_recorded",
            {"certificate": certificate, "order": {"order_id": order_id, "status": "denied"}},
            at=at,
        )
        balance_after = balance_report(self.ledger)
        return IssueOutcome(False, order_id, certificate=certificate, event=event,
                            balance_before=report, balance_after=balance_after)


# ---------------------------------------------------------------------------
# Independent verification / query
# ---------------------------------------------------------------------------


def verify_ledger(ledger: Ledger, credentials: CredentialDesk | None = None) -> dict[str, Any]:
    chain_head = verify_chain(ledger.events)
    ticket_checks = []
    for ticket in ledger.state["tickets"].values():
        stored_hash = ticket.get("ticket_hash")
        recomputed = hash_object({k: v for k, v in ticket.items() if k != "ticket_hash"})
        event = ledger.events[ticket["ledger_seq"] - 1]
        ok = stored_hash == recomputed and event["type"] == "ticket_issued"
        credential_ok = True
        credential_detail = None
        if credentials is not None and ticket.get("credential"):
            item = credentials.get(ticket["service"], ticket["revision"])
            credential_ok = bool(
                item and item.get("checked_by")
                and item["fingerprint"] == ticket["credential"]["fingerprint"]
            )
            credential_detail = item
        ticket_checks.append({
            "ticket_id": ticket["ticket_id"],
            "order_id": ticket["order_id"],
            "hash_ok": stored_hash == recomputed,
            "event_ok": event["type"] == "ticket_issued",
            "credential_ok": credential_ok,
            "ok": ok and credential_ok,
        })

    certificate_checks = []
    for cert in ledger.state["certificates"].values():
        stored_hash = cert.get("certificate_hash")
        recomputed = hash_object({k: v for k, v in cert.items() if k != "certificate_hash"})
        order_state = ledger.state["orders"][cert["order_id"]]
        event = ledger.events[order_state["event_seq"] - 1]
        certificate_checks.append({
            "certificate_id": cert["certificate_id"],
            "order_id": cert["order_id"],
            "hash_ok": stored_hash == recomputed,
            "event_ok": event["type"] == "decision_recorded",
            "reason": cert["reason"],
            "ok": stored_hash == recomputed and event["type"] == "decision_recorded",
        })

    all_ok = all(item["ok"] for item in ticket_checks + certificate_checks)
    return {
        "ok": all_ok,
        "chain_head": chain_head,
        "event_count": len(ledger.events),
        "tickets": ticket_checks,
        "certificates": certificate_checks,
        "credential_inventory": str(credentials.path) if credentials else None,
    }


def find_ticket(ledger: Ledger, ticket_id: str | None = None, order_id: str | None = None) -> dict[str, Any] | None:
    if ticket_id:
        return ledger.state["tickets"].get(ticket_id)
    if order_id:
        order = ledger.state["orders"].get(order_id)
        if order and order.get("ticket_id"):
            return ledger.state["tickets"][order["ticket_id"]]
    return None
