"""End-to-end integration tests covering full pipeline, cross-module config_hash propagation, CLI, and live HTTP server."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from campus_ab_breaker.cli import run_degraded, run_demo
from campus_ab_breaker.core import EpochConflictError, StaleConfigHashError, load_json_file
from campus_ab_breaker.grad_bucket_assigner import GradSessionRequest
from campus_ab_breaker.server import CampusAbRuntime, create_http_server


class TestCampusAbEndToEnd(unittest.TestCase):
    """End-to-end workflow, CLI, and ThreadingHTTPServer API verification."""

    def test_full_runtime_workflow_and_breaker_preemption(self) -> None:
        """Full runtime routes requests, trips breaker on fake-job spike, and preempts future routing."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "e2e.db")
            sessions = load_json_file(runtime.sample_dir / "grad_session_requests.json")

            pre_route = runtime.route_sessions({"requests": sessions["requests"]})
            self.assertEqual(pre_route["routed_count"], 6)
            self.assertGreaterEqual(pre_route["experiment_counts"].get("exp_cold_boost_v2", 0), 1)

            trip_res = runtime.trip_guardrail(sessions["report_window"])
            self.assertTrue(trip_res["evaluation"]["tripped"])
            self.assertEqual(trip_res["evaluation"]["new_state"], "OPEN")
            self.assertIsNotNone(trip_res["persisted_ticket"])

            post_route = runtime.route_sessions({"requests": sessions["requests"]})
            self.assertEqual(post_route["experiment_counts"].get("exp_cold_boost_v2", 0), 0)
            self.assertGreaterEqual(post_route["preempted_count"], 1)

    def test_cross_module_config_hash_propagation_on_publish_and_rollback(self) -> None:
        """Publishing and rolling back epochs propagate identical config_hash to arbiter, breaker, and chronicle."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "prop.db")
            init_hash = runtime.arbiter.active_config_hash
            self.assertEqual(init_hash, runtime.breaker.active_config_hash)
            self.assertEqual(init_hash, runtime.chronicle.active_config_hash)

            pub_res = runtime.publish_epoch(
                {
                    "expected_version": 1,
                    "epoch_label": "wave_05",
                    "epoch_salt": "campus_2026_wave_05",
                    "breaker_policy": {
                        "open_report_rate_threshold": 0.02,
                        "posterior_risk_threshold": 0.80,
                        "min_impressions_for_trip": 100,
                    },
                }
            )
            new_hash = pub_res["new_config_hash"]
            self.assertNotEqual(new_hash, init_hash)
            self.assertEqual(runtime.arbiter.active_config_hash, new_hash)
            self.assertEqual(runtime.breaker.active_config_hash, new_hash)
            self.assertEqual(runtime.chronicle.active_config_hash, new_hash)

            with self.assertRaises(StaleConfigHashError):
                runtime.arbiter.route_request(
                    GradSessionRequest("r1", "grad_1", "recall_layer"),
                    expected_config_hash=init_hash,
                )

            rb_res = runtime.publish_epoch({"expected_version": 2, "rollback_to_version": 1})
            self.assertEqual(rb_res["new_config_hash"], init_hash)
            self.assertEqual(runtime.arbiter.active_config_hash, init_hash)
            self.assertEqual(runtime.breaker.active_config_hash, init_hash)
            self.assertEqual(runtime.chronicle.active_config_hash, init_hash)

    def test_cli_demo_and_degraded_functions(self) -> None:
        """CLI demo and degraded workflows produce structured summaries and valid boundary protections."""
        demo_out = run_demo()
        self.assertEqual(demo_out["mode"], "demo")
        self.assertTrue(demo_out["quota_conservation_ok"])
        self.assertTrue(demo_out["chronicle_summary"]["snapshot_exported"])
        self.assertEqual(demo_out["chronicle_summary"]["breaker_ticket_count"], 1)

        deg_out = run_degraded()
        self.assertEqual(deg_out["mode"], "degraded")
        self.assertGreaterEqual(len(deg_out["overlap_conflicts"]), 1)
        self.assertEqual(deg_out["empty_bucket_drift"]["status"], "EMPTY_BUCKET")
        self.assertEqual(deg_out["zero_variance_drift"]["status"], "ZERO_VARIANCE")
        self.assertEqual(deg_out["large_offset_drift"]["status"], "DRIFT_ALERT")
        self.assertTrue(deg_out["remainder_quota_plan"]["conservation_ok"])

    def test_cli_subprocess_demo_and_degraded(self) -> None:
        """Invoking python3 -m campus_ab_breaker.cli demo and degraded outputs parseable JSON."""
        project_root = Path(__file__).resolve().parents[1]
        env_src = str(project_root / "src")
        for subcmd in ("demo", "degraded"):
            proc = subprocess.run(
                [sys.executable, "-m", "campus_ab_breaker.cli", subcmd],
                cwd=str(project_root),
                env={"PYTHONPATH": env_src, "PATH": ""},
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["mode"], subcmd)

    def test_cli_subprocess_audit_ledger(self) -> None:
        """The audit-ledger CLI returns a persisted review and a breaker halt for the critical pair."""
        project_root = Path(__file__).resolve().parents[1]
        env_src = str(project_root / "src")
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "campus_ab_breaker.cli",
                "audit-ledger",
                "--ledger",
                str(project_root / "sample_data" / "campus_exposure_ledger_audit.json"),
            ],
            cwd=str(project_root),
            env={"PYTHONPATH": env_src, "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(proc.stdout)
        severities = {f["experiment_id"]: f["severity"] for f in parsed["review"]["findings"]}
        self.assertEqual(severities["exp_cold_boost_v2"], "CRITICAL")
        self.assertEqual(severities["exp_salary_debias_v1"], "INSUFFICIENT_SAMPLE")
        self.assertEqual(len(parsed["breaker_halts"]), 1)
        self.assertEqual(len(parsed["persisted_review_ids"]), 2)

    def test_live_http_server_routes_and_workflow(self) -> None:
        """Live ThreadingHTTPServer serves /healthz, /routes, /route, /guardrail/trip, and /chronicle/recent."""
        with tempfile.TemporaryDirectory() as tmpdir:
            server, _runtime = create_http_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmpdir) / "http.db",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")
                    self.assertEqual(health["epoch_version"], 1)

                with urllib.request.urlopen(f"{base_url}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                    paths = {r["path"] for r in routes["routes"]}
                    self.assertIn("/api/v1/campus-ab/route", paths)
                    self.assertIn("/api/v1/campus-ab/guardrail/trip", paths)

                req_route = urllib.request.Request(
                    f"{base_url}/api/v1/campus-ab/route",
                    data=json.dumps(
                        {
                            "requests": [
                                {
                                    "request_id": "http_1",
                                    "grad_uid": "grad_2026_zju_19304",
                                    "degree_level": "bachelor",
                                    "layer_id": "rerank_layer",
                                }
                            ]
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_route, timeout=3) as resp:
                    routed = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(routed["routed_count"], 1)

                req_trip = urllib.request.Request(
                    f"{base_url}/api/v1/campus-ab/guardrail/trip",
                    data=json.dumps(
                        {
                            "experiment_id": "exp_cold_boost_v2",
                            "impressions": 400,
                            "reports_total": 30,
                            "category_logits": {"fee_fraud": 4.1, "ghost_posting": 2.0},
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_trip, timeout=3) as resp:
                    tripped = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(tripped["evaluation"]["tripped"])
                    self.assertEqual(tripped["active_epoch_version"], 2)

                with urllib.request.urlopen(f"{base_url}/api/v1/campus-ab/chronicle/recent?limit=5", timeout=3) as resp:
                    chronicle = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(chronicle["effective_views"]), 1)
                    self.assertEqual(len(chronicle["breaker_tickets"]), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_live_http_optimistic_lock_and_stale_hash_conflicts(self) -> None:
        """HTTP server returns 409 Conflict on stale expected_version and stale expected_config_hash."""
        with tempfile.TemporaryDirectory() as tmpdir:
            server, _runtime = create_http_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmpdir) / "http_conflict.db",
            )
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{port}"
            try:
                stale_pub = urllib.request.Request(
                    f"{base_url}/api/v1/campus-ab/epoch/publish",
                    data=json.dumps({"expected_version": 0, "epoch_label": "stale"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx1:
                    urllib.request.urlopen(stale_pub, timeout=3)
                self.assertEqual(ctx1.exception.code, 409)

                stale_route = urllib.request.Request(
                    f"{base_url}/api/v1/campus-ab/route",
                    data=json.dumps(
                        {
                            "expected_config_hash": "deadbeef_old_hash",
                            "requests": [
                                {"request_id": "x1", "grad_uid": "grad_1", "layer_id": "recall_layer"}
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(stale_route, timeout=3)
                self.assertEqual(ctx2.exception.code, 409)
            finally:
                server.shutdown()
                server.server_close()

    def test_optimistic_lock_conflict_preserves_state_integrity(self) -> None:
        """Failed optimistic epoch publish leaves arbiter, breaker, and chronicle untouched."""
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = CampusAbRuntime(db_path=Path(tmpdir) / "integrity.db")
            before_hash = runtime.arbiter.active_config_hash
            with self.assertRaises(EpochConflictError):
                runtime.publish_epoch({"expected_version": 99, "epoch_label": "bad"})
            self.assertEqual(runtime.arbiter.active_config_hash, before_hash)
            self.assertEqual(runtime.breaker.active_config_hash, before_hash)
            self.assertEqual(runtime.chronicle.active_config_hash, before_hash)


if __name__ == "__main__":
    unittest.main()
