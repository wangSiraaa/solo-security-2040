import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import safe_ledger as sl
from safe_issuance import FINGERPRINT, build_credentials, run_demo, seed_metering, seed_station

ROOT = Path(__file__).resolve().parent


class AcceptanceDemoTests(unittest.TestCase):
    def test_full_narrative_demo_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            result = run_demo(directory)
        self.assertTrue(result["summary"]["all_checks_passed"])
        self.assertEqual(result["summary"]["cap_example"]["actual_occupied"], 5)
        self.assertEqual(result["summary"]["late_id4"]["safe_remaining"], 1)
        self.assertEqual(result["summary"]["maintenance"]["decision"], "station_maintenance")


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_overlapping_segments_and_duplicate_transport(self):
        ledger = sl.Ledger.create(self.dir / "ledger.json", capacity=9)
        seed_metering(ledger)
        report = sl.balance_report(ledger)

        self.assertEqual(
            [1, 3, 1],
            [ledger.state["usage"][f"R-{i}"]["units"] for i in range(1, 4)],
        )
        self.assertEqual(5, report["occupied_min"])
        self.assertEqual(5, report["occupied_max"])
        self.assertEqual(4, report["safe_remaining"])
        self.assertEqual(8, report["overlap"]["segment_report_sum"])
        self.assertEqual(5, report["overlap"]["segment_union_occupied"])
        self.assertEqual(3, report["overlap"]["duplicate_units"])
        self.assertEqual("2", report["overlap"]["subjects"][0]["subject_id"])
        self.assertEqual(["MB-1", "MB-2"], report["overlap"]["subjects"][0]["batch_ids"])
        self.assertTrue(report["approvals"]["C3"]["general"])

        # Replaying the same receipt/batch is recorded but changes nothing.
        again = ledger.record_segment("MB-1", 1, 2, 4, delivery_id="RED")
        usage_again = ledger.record_usage("R-2", "2", 3, delivery_id="RED")
        self.assertTrue(again["duplicate"])
        self.assertTrue(usage_again["duplicate"])
        self.assertEqual(5, sl.balance_report(ledger)["occupied_max"])
        # seed_metering already replayed one segment and one receipt; the two
        # explicit replays add two more audited duplicate-delivery events.
        self.assertEqual(4, len(ledger.state["duplicate_events"]))

    def test_late_legal_reissue_for_new_subject_reduces_permit_to_one(self):
        ledger = sl.Ledger.create(self.dir / "late.json", capacity=9)
        seed_station(ledger)
        seed_metering(ledger)
        ledger.record_usage("R-4-LATE", "4", 3, flags=["late", "legal_reissue"])
        # Same numeric subject arriving through another transport mapping is
        # the same occupied ID, not another three-unit deduction.
        ledger.record_usage("R-4-RED", "4", 3, flags=["duplicate_transport"])

        report = sl.balance_report(ledger)
        self.assertEqual(8, report["occupied_max"])
        self.assertEqual(1, report["safe_remaining"])
        self.assertFalse(report["approvals"]["C3"]["general"])
        self.assertIn("4", report["duplicate_subjects"])

        window = sl.IssuanceWindow(ledger)
        outcome = window.issue_order("ORD-B", "C3")
        self.assertFalse(outcome.approved)
        self.assertEqual("insufficient_safe_balance", outcome.certificate["reason"])
        self.assertEqual(2, outcome.certificate["deficit_units"])

    def test_segment_only_evidence_has_safe_worst_case_boundary(self):
        ledger = sl.Ledger.create(self.dir / "segments-only.json", capacity=9)
        ledger.record_segment("B1", 1, 2, 4)
        ledger.record_segment("B2", 2, 3, 4)

        report = sl.balance_report(ledger)
        # Cost domains are {1,3}: assignments are (1,3,1) total 5 or
        # (3,1,3) total 7.  Safe approval must use the worst case.
        self.assertEqual(5, report["occupied_min"])
        self.assertEqual(7, report["occupied_max"])
        self.assertEqual(2, report["safe_remaining"])
        self.assertFalse(report["approvals"]["C3"]["general"])

    def test_unresolved_high_cost_receipt_is_included_in_worst_case(self):
        ledger = sl.Ledger.create(self.dir / "pending.json", capacity=9)
        seed_metering(ledger)
        ledger.record_pending_receipt("P-9", "9", 3)

        report = sl.balance_report(ledger)
        self.assertEqual(8, report["occupied_max"])
        self.assertEqual(1, report["safe_remaining"])
        self.assertEqual(
            ["P-9"], report["pending"]["included_in_worst_case"][0]["receipt_ids"]
        )

    def test_conflicting_exact_facts_are_fail_closed(self):
        ledger = sl.Ledger.create(self.dir / "conflict.json", capacity=9)
        ledger.record_usage("R-A", "7", 1)
        ledger.record_usage("R-B", "7", 3)
        with self.assertRaises(sl.ReconciliationConflict):
            sl.balance_report(ledger)


class WindowAndCredentialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cred_path = self.dir / "creds.json"
        self.desk = build_credentials(self.cred_path)

    def tearDown(self):
        self.tmp.cleanup()

    def make_ledger(self, name="shift.json", policy="free"):
        ledger = sl.Ledger.create(self.dir / name, capacity=9, policy=policy)
        seed_station(ledger)
        seed_metering(ledger)
        return ledger

    def test_ticket_is_hash_chain_verifiable_and_deducts_units(self):
        ledger = self.make_ledger()
        window = sl.IssuanceWindow(ledger, self.desk)
        outcome = window.issue_order("ORD-1", "C3", customer="cust")
        self.assertTrue(outcome.approved)
        ticket = outcome.ticket
        self.assertEqual("TKT-ORD-1", ticket["ticket_id"])
        self.assertEqual(3, ticket["units"])
        self.assertEqual("reader1", ticket["credential"]["checked_by"][0])

        reopened = sl.Ledger.open(ledger.path)
        verification = sl.verify_ledger(reopened, self.desk)
        self.assertTrue(verification["ok"], verification)
        self.assertEqual(1, sl.balance_report(reopened)["safe_remaining"])
        # The ticket already occupies the C3 commitment; reopening and adding
        # the same callback mapping must not deduct it a second time.
        reopened.record_usage("CALLBACK-ORD-1", "ORD-1", 3)
        self.assertEqual(1, sl.balance_report(reopened)["safe_remaining"])

    def test_maintenance_lock_blocks_original_station_even_with_quota(self):
        ledger = self.make_ledger("maintenance.json")
        window = sl.IssuanceWindow(ledger, self.desk)
        ledger.set_station_status("S1", "maintenance", inspector="inspector-x", reason="维修")
        outcome = window.issue_order("ORD-LOCK", "C3", station_id="S1")
        self.assertFalse(outcome.approved)
        self.assertEqual("station_maintenance", outcome.certificate["reason"])
        self.assertEqual("maintenance", outcome.certificate["station_status"])
        self.assertEqual([], list(ledger.state["tickets"].values()))
        self.assertTrue(sl.verify_ledger(ledger, self.desk)["ok"])

    def test_unacknowledged_credential_blocks_issuance(self):
        cred_path = self.dir / "unack.json"
        desk = sl.CredentialDesk(cred_path)
        desk.register("lab", "v3", FINGERPRINT)
        ledger = self.make_ledger("uncred.json")
        window = sl.IssuanceWindow(ledger, desk)
        outcome = window.issue_order("ORD-CRED", "C3")
        self.assertFalse(outcome.approved)
        self.assertEqual("credential_not_confirmed", outcome.certificate["reason"])

    def test_tampered_event_is_detected(self):
        ledger = self.make_ledger("tamper.json")
        path = ledger.path
        data = json.loads(path.read_text(encoding="utf-8"))
        data["events"][0]["payload"]["capacity"] = 100
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(sl.LedgerError):
            sl.Ledger.open(path)

    def test_order_replay_returns_same_ticket(self):
        ledger = self.make_ledger("replay-order.json")
        window = sl.IssuanceWindow(ledger, self.desk)
        first = window.issue_order("ORD-DUP", "C1")
        second = window.issue_order("ORD-DUP", "C1")
        self.assertTrue(first.approved)
        self.assertTrue(second.duplicate)
        self.assertEqual(first.ticket["ticket_id"], second.ticket["ticket_id"])
        self.assertEqual(1, len(ledger.state["tickets"]))

    def test_acceptor_can_add_cost_and_extend_existing_station(self):
        ledger = self.make_ledger("new-cost-existing-station.json")
        ledger.add_cost_kind("C2", 2, name="新增二单位")
        window = sl.IssuanceWindow(ledger, self.desk)

        before_support = window.issue_order("ORD-NEW-BLOCKED", "C2", station_id="S1")
        self.assertFalse(before_support.approved)
        self.assertEqual("station_unsupported_cost", before_support.certificate["reason"])

        ledger.add_station_support("S1", "C2")
        outcome = window.issue_order("ORD-NEW-C2", "C2", customer="验收人")
        self.assertTrue(outcome.approved, outcome.to_dict())
        self.assertEqual(2, outcome.ticket["units"])
        self.assertIn("C2", ledger.state["stations"]["S1"]["supports"])
        self.assertTrue(sl.verify_ledger(ledger, self.desk)["ok"])
        # Baseline 5 + new C2 commitment 2 = 7 occupied; permit is 2.
        self.assertEqual(2, sl.balance_report(ledger)["safe_remaining"])


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.desk = build_credentials(self.dir / "creds.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_reserved_policy_protects_urgent_from_ordinary(self):
        ledger = sl.Ledger.create(self.dir / "reserved.json", policy="reserved")
        seed_station(ledger)
        seed_metering(ledger)
        ledger.lock_peak_reserve("PEAK", 3)
        window = sl.IssuanceWindow(ledger, self.desk)

        ordinary = window.issue_order("O1", "C3", channel="general")
        self.assertFalse(ordinary.approved)
        self.assertEqual(1, ordinary.certificate["available_units"])

        urgent = window.issue_order("U1", "C3", channel="urgent", due_at="deadline")
        self.assertTrue(urgent.approved)
        self.assertEqual("urgent_reserve", urgent.ticket["pool"])
        report = sl.balance_report(ledger)
        self.assertEqual(1, report["safe_remaining"])
        self.assertEqual(0, report["pools"]["urgent_reserve_remaining"])

    def test_free_policy_gives_urgent_only_shortfall_evidence(self):
        ledger = sl.Ledger.create(self.dir / "free.json", policy="free")
        seed_station(ledger)
        seed_metering(ledger)
        window = sl.IssuanceWindow(ledger, self.desk)

        ordinary = window.issue_order("O1", "C3", channel="general")
        self.assertTrue(ordinary.approved)
        urgent = window.issue_order("U1", "C3", channel="urgent", due_at="deadline")
        self.assertFalse(urgent.approved)
        self.assertEqual("insufficient_safe_balance", urgent.certificate["reason"])
        self.assertEqual(2, urgent.certificate["deficit_units"])
        self.assertTrue(sl.verify_ledger(ledger, self.desk)["ok"])


class CliTests(unittest.TestCase):
    def test_demo_cli_command(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "safe_issuance.py"), "demo", "--workdir", directory],
                cwd=ROOT, text=True, capture_output=True, timeout=120,
            )
        self.assertEqual(0, proc.returncode, proc.stderr)
        output = json.loads(proc.stdout)
        self.assertTrue(output["summary"]["all_checks_passed"])

    def test_help(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "safe_issuance.py"), "--help"],
            cwd=ROOT, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("demo", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
