"""End-to-end tests for exposure ledger drift review wired into CampusAbRuntime and HTTP API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from campus_ab_breaker.core import load_json_file
from campus_ab_breaker.server import CampusAbRuntime, create_http_server


class TestLedgerAuditRuntime(unittest.TestCase):
    """Runtime orchestration: review persistence, breaker halt linkage, and traceability."""

    def setUp(self) -> None:
        self.sample_path = (
            Path(__file__).resolve().parents[1] / "sample_data" / "campus_exposure_ledger_audit.json"
        )
        self.data = load_json_file(self.sample_path)

    def test_critical_drift_triggers_existing_breaker_halt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "halt.db")
            out = runtime.audit_exposure_ledger(
                {
                    "exposure_rows": self.data["exposure_rows"],
                    "expected_quotas": self.data["epoch_quotas"],
                }
            )
            findings = {f["experiment_id"]: f for f in out["review"]["findings"]}
            cold = findings["exp_cold_boost_v2"]
            self.assertEqual(cold["severity"], "CRITICAL")
            self.assertTrue(cold["breaker_trigger_recommended"])

            # Reuses the existing epoch-DB breaker halt mechanism.
            self.assertEqual(len(out["breaker_halts"]), 1)
            halt = out["breaker_halts"][0]
            self.assertEqual(halt["action"], "BREAKER_HALT")
            self.assertEqual(halt["snapshot"]["halted_experiments"]["exp_cold_boost_v2"]["state"], "OPEN")
            self.assertEqual(runtime.breaker.get_experiment_state("exp_cold_boost_v2"), "OPEN")
            self.assertIn("exp_cold_boost_v2", runtime.arbiter._halted_experiments)

            # The same critical ledger re-audited must not double-trip the breaker.
            second = runtime.audit_exposure_ledger(
                {
                    "exposure_rows": self.data["exposure_rows"],
                    "expected_quotas": self.data["epoch_quotas"],
                }
            )
            self.assertEqual(second["breaker_halts"], [])

    def test_late_samples_are_held_without_any_halt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "late.db")
            late = self.data["late_arriving_scenario"]
            out = runtime.audit_exposure_ledger(
                {"exposure_rows": late["rows"], "expected_quotas": [late["quota"]]}
            )
            finding = out["review"]["findings"][0]
            self.assertEqual(finding["severity"], "INSUFFICIENT_SAMPLE")
            self.assertEqual(out["breaker_halts"], [])
            self.assertEqual(runtime.breaker.get_experiment_state("exp_explore_campus_a"), "CLOSED")

    def test_traceability_lookup_by_experiment_and_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "trace.db")
            runtime.audit_exposure_ledger(
                {
                    "exposure_rows": self.data["exposure_rows"],
                    "expected_quotas": self.data["epoch_quotas"],
                }
            )
            by_exp = runtime.trace_drift_reviews(experiment_id="exp_cold_boost_v2")
            self.assertEqual(len(by_exp["drift_reviews"]), 1)
            record = by_exp["drift_reviews"][0]
            self.assertEqual(record["severity"], "CRITICAL")

            by_epoch = runtime.trace_drift_reviews(epoch_version=2)
            # Epoch 2 touches both reviewed experiment pairs.
            self.assertEqual(len(by_epoch["drift_reviews"]), 2)
            traced_exps = {r["experiment_id"] for r in by_epoch["drift_reviews"]}
            self.assertEqual(
                traced_exps, {"exp_cold_boost_v2", "exp_salary_debias_v1"}
            )
            self.assertIn(2, record["epoch_versions"])

            # Evidence chain retains per-generation quota and source ledger row ids.
            epoch2_evidence = next(e for e in record["evidence"] if e["epoch_version"] == 2)
            self.assertAlmostEqual(epoch2_evidence["expected_treatment_share"], 1.0 / 3.0, places=6)
            self.assertEqual(epoch2_evidence["fallback_diverted"], 5)
            self.assertTrue(epoch2_evidence["fallback_row_ids"])

            self.assertEqual(runtime.trace_drift_reviews(epoch_version=99)["drift_reviews"], [])

    def test_quotas_resolve_from_epoch_history_when_not_explicit(self) -> None:
        """Without explicit quotas the service derives the in-domain share from epoch topology."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "history.db")
            # Build rows matching the bootstrap epoch's rerank_layer 0.30 vs 0.30 (50/50 in-domain).
            rows = []
            for i in range(35):
                rows.append(
                    {
                        "ledger_row_id": f"ht_{i}",
                        "experiment_id": "exp_cold_boost_v2",
                        "control_id": "exp_campus_control_baseline",
                        "epoch_version": 1,
                        "assigned_arm": "TREATMENT",
                        "attribution": "ROUTED",
                    }
                )
            for i in range(35):
                rows.append(
                    {
                        "ledger_row_id": f"hc_{i}",
                        "experiment_id": "exp_cold_boost_v2",
                        "control_id": "exp_campus_control_baseline",
                        "epoch_version": 1,
                        "assigned_arm": "CONTROL",
                        "attribution": "ROUTED",
                    }
                )
            out = runtime.audit_exposure_ledger({"exposure_rows": rows})
            finding = out["review"]["findings"][0]
            self.assertEqual(finding["severity"], "HEALTHY")
            self.assertAlmostEqual(finding["pooled_expected_treatment_share"], 0.5, places=6)
            self.assertEqual(out["review"]["rows_without_quota"], 0)

    def test_invalid_payload_raises_contract_error(self) -> None:
        from campus_ab_breaker.core import InvalidTrafficSpecError

        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "bad.db")
            with self.assertRaises(InvalidTrafficSpecError):
                runtime.audit_exposure_ledger({"exposure_rows": []})


class TestLedgerAuditHttpEndpoints(unittest.TestCase):
    """Live HTTP server exposes the ledger audit and traceability endpoints."""

    def setUp(self) -> None:
        self.data = load_json_file(
            Path(__file__).resolve().parents[1] / "sample_data" / "campus_exposure_ledger_audit.json"
        )

    def test_http_audit_and_trace_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            server, _runtime = create_http_server(
                host="127.0.0.1", port=0, db_path=Path(tmpdir) / "http_audit.db"
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                audit_req = urllib.request.Request(
                    f"{base_url}/api/v1/campus-ab/drift/audit-ledger",
                    data=json.dumps(
                        {
                            "exposure_rows": self.data["exposure_rows"],
                            "expected_quotas": self.data["epoch_quotas"],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(audit_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    audit = json.loads(resp.read().decode("utf-8"))
                findings = {f["experiment_id"]: f for f in audit["review"]["findings"]}
                self.assertEqual(findings["exp_cold_boost_v2"]["severity"], "CRITICAL")
                self.assertEqual(len(audit["breaker_halts"]), 1)

                with urllib.request.urlopen(
                    f"{base_url}/api/v1/campus-ab/drift/reviews"
                    "?experiment_id=exp_cold_boost_v2&epoch_version=2",
                    timeout=5,
                ) as resp:
                    traced = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(traced["drift_reviews"]), 1)
                self.assertEqual(traced["drift_reviews"][0]["severity"], "CRITICAL")

                # Routes manifest advertises the new endpoints.
                with urllib.request.urlopen(f"{base_url}/routes", timeout=5) as resp:
                    manifest = json.loads(resp.read().decode("utf-8"))
                paths = {r["path"] for r in manifest["routes"]}
                self.assertIn("/api/v1/campus-ab/drift/audit-ledger", paths)
                self.assertIn("/api/v1/campus-ab/drift/reviews", paths)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
