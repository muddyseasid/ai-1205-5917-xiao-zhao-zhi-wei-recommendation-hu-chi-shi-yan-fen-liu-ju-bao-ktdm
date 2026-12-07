"""Structured JSON CLI for campus_ab_breaker subcommands."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from typing import Any

from .core import CampusAbError, load_json_file
from .grad_bucket_assigner import GradSessionRequest
from .mutex_slot_arbiter import MutexSlotRule
from .quota_remainder_guard import SlotWeightSpec
from .report_rate_circuit import ReportSignalWindow
from .server import CampusAbRuntime, default_project_root


def run_demo(db_path: str | None = None, export_path: str | None = None) -> dict[str, Any]:
    """Run full end-to-end mutex routing, quota audit, Welford drift check, breaker trip, and chronicle export."""
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "campus_ab_demo.db")
        resolved_export = export_path or str(Path(tmpdir) / "chronicle_snapshot.json")
        runtime = CampusAbRuntime(db_path=resolved_db)

        sessions_data = load_json_file(runtime.sample_dir / "grad_session_requests.json")
        quota_plan = runtime.quota_guard.allocate_from_weights(
            layer_id="recall_layer",
            weights_by_experiment={
                "exp_recall_dual_tower_v3": "0.35",
                "exp_recall_major_kg_v2": "0.30",
                "exp_campus_control_baseline": "0.35",
            },
            total_buckets=1000,
        )
        route_out = runtime.route_sessions({"requests": sessions_data["requests"]})

        streams = sessions_data["exposure_streams"]
        drift_report = runtime.drift_monitor.compare_exposure_streams(
            experiment_id="exp_cold_boost_v2",
            control_id="exp_campus_control_baseline",
            treatment_values=streams["treatment_exp_cold_boost_v2"],
            control_values=streams["control_exp_campus_control_baseline"],
        )

        trip_out = runtime.trip_guardrail(sessions_data["report_window"])
        post_trip_route = runtime.route_sessions({"requests": sessions_data["requests"]})

        exported_file = runtime.chronicle.export_snapshot(
            output_path=resolved_export,
            limit=10,
            drift_reports=[drift_report],
            quota_plans=[quota_plan],
        )
        chronicle_bundle = runtime.recent_chronicle(limit=10)
        return {
            "mode": "demo",
            "quota_conservation_ok": quota_plan.conservation_ok,
            "quota_allocated_sum": quota_plan.allocated_sum,
            "initial_routing": route_out,
            "exposure_drift": drift_report.to_dict(),
            "breaker_trip": trip_out,
            "post_trip_routing": post_trip_route,
            "chronicle_summary": {
                "active_epoch_version": chronicle_bundle["active_epoch_version"],
                "active_config_hash": chronicle_bundle["active_config_hash"],
                "effective_view_count": len(chronicle_bundle["effective_views"]),
                "breaker_ticket_count": len(chronicle_bundle["breaker_tickets"]),
                "snapshot_exported": exported_file.exists(),
            },
        }


def run_degraded(db_path: str | None = None) -> dict[str, Any]:
    """Run degraded and boundary inputs: rule conflicts, NFKC dirty requests, large-offset Welford, empty buckets, ±480 logits, remainder quota."""
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "campus_ab_degraded.db")
        runtime = CampusAbRuntime(db_path=resolved_db)
        dirty_data = load_json_file(runtime.sample_dir / "dirty_campus_ab_cases.json")

        overlap_rules = [
            MutexSlotRule.from_dict(item)
            for item in dirty_data["overlapping_slot_rules"]
        ]
        ad_hoc_table = runtime.arbiter.load_ad_hoc_rules(
            layer_id="rerank_layer",
            rules=overlap_rules,
            total_buckets=1000,
            salt="degraded_salt",
            config_hash="degraded_hash_v1",
        )
        dirty_requests = [
            GradSessionRequest.from_dict(item)
            for item in dirty_data["dirty_requests"]
        ]
        dirty_decisions = runtime.arbiter.route_batch(dirty_requests)

        ext = dirty_data["extreme_exposure_streams"]
        zero_var_drift = runtime.drift_monitor.compare_exposure_streams(
            experiment_id="exp_large_offset_const",
            control_id="ctrl_large_offset_const",
            treatment_values=ext["large_offset_constant_treatment"],
            control_values=ext["large_offset_constant_treatment"],
        )
        large_offset_jitter_drift = runtime.drift_monitor.compare_exposure_streams(
            experiment_id="exp_large_offset_const",
            control_id="exp_large_offset_jitter",
            treatment_values=ext["large_offset_constant_treatment"],
            control_values=ext["large_offset_tiny_jitter_control"],
        )
        empty_bucket_drift = runtime.drift_monitor.compare_exposure_streams(
            experiment_id="exp_empty_bucket",
            control_id="exp_large_offset_jitter",
            treatment_values=ext["empty_bucket"],
            control_values=ext["large_offset_tiny_jitter_control"],
        )

        extreme_report = ReportSignalWindow.from_dict(dirty_data["extreme_report_logits"])
        extreme_eval = runtime.breaker.evaluate_window(extreme_report)

        rem_cfg = dirty_data["remainder_quota_weights"]
        rem_specs = [
            SlotWeightSpec(slot_id=f"slot_{k}", experiment_id=k, weight=Decimal(str(v)))
            for k, v in rem_cfg["weights"].items()
        ]
        rem_plan = runtime.quota_guard.allocate_slots(
            layer_id="recall_layer",
            specs=rem_specs,
            total_buckets=int(rem_cfg["total_buckets"]),
        )
        return {
            "mode": "degraded",
            "overlap_conflicts": [c.to_dict() for c in ad_hoc_table.conflicts],
            "dirty_routing_decisions": [d.to_dict() for d in dirty_decisions],
            "zero_variance_drift": zero_var_drift.to_dict(),
            "large_offset_drift": large_offset_jitter_drift.to_dict(),
            "empty_bucket_drift": empty_bucket_drift.to_dict(),
            "extreme_logits_breaker": extreme_eval.to_dict(),
            "remainder_quota_plan": rem_plan.to_dict(),
        }


def run_ledger_audit(ledger_path: str, db_path: str | None = None) -> dict[str, Any]:
    """Review actual ledger exposures against per-generation quotas and persist the verdict."""
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "campus_ab_ledger_audit.db")
        runtime = CampusAbRuntime(db_path=resolved_db)
        payload = load_json_file(Path(ledger_path))
        if "exposure_rows" not in payload and "epoch_quotas" in payload:
            payload = {"exposure_rows": payload.get("exposure_rows", []), "expected_quotas": payload["epoch_quotas"]}
        elif "epoch_quotas" in payload:
            payload = dict(payload)
            payload["expected_quotas"] = payload["epoch_quotas"]
        return runtime.audit_exposure_ledger(payload)


def run_route_mutex(requests_path: str, db_path: str | None = None) -> dict[str, Any]:
    """Execute mutex routing for a graduate requests JSON file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "campus_ab_cli.db")
        runtime = CampusAbRuntime(db_path=resolved_db)
        payload = load_json_file(Path(requests_path))
        if isinstance(payload, list):
            payload = {"requests": payload}
        return runtime.route_sessions(payload)


def run_trip_breaker(
    experiment_id: str,
    reports: int,
    impressions: int,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Evaluate report signal and trigger circuit-breaker stop-loss order."""
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "campus_ab_cli.db")
        runtime = CampusAbRuntime(db_path=resolved_db)
        return runtime.trip_guardrail(
            {
                "experiment_id": experiment_id,
                "reports_total": reports,
                "impressions": impressions,
                "category_logits": {
                    "fee_fraud": 3.8,
                    "ghost_posting": 2.4,
                    "salary_bait": 1.5,
                    "agency_masquerade": 2.9,
                },
            }
        )


def build_parser() -> argparse.ArgumentParser:
    root = default_project_root()
    parser = argparse.ArgumentParser(description="campus_ab_breaker CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run full normal pipeline demo")
    p_demo.add_argument("--db-path", default=None)
    p_demo.add_argument("--export-path", default=None)

    p_deg = sub.add_parser("degraded", help="Run degraded and dirty boundary cases")
    p_deg.add_argument("--db-path", default=None)

    p_route = sub.add_parser("route-mutex", help="Route graduate session requests")
    p_route.add_argument(
        "--requests",
        default=str(root / "sample_data" / "grad_session_requests.json"),
    )
    p_route.add_argument("--db-path", default=None)

    p_trip = sub.add_parser("trip-breaker", help="Evaluate report rate and trip circuit breaker")
    p_trip.add_argument("--experiment-id", required=True)
    p_trip.add_argument("--reports", type=int, required=True)
    p_trip.add_argument("--impressions", type=int, required=True)
    p_trip.add_argument("--db-path", default=None)

    p_audit = sub.add_parser(
        "audit-ledger",
        help="Review ledger exposure drift against per-epoch effective quotas",
    )
    p_audit.add_argument(
        "--ledger",
        default=str(root / "sample_data" / "campus_exposure_ledger_audit.json"),
    )
    p_audit.add_argument("--db-path", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            result = run_demo(db_path=args.db_path, export_path=args.export_path)
        elif args.command == "degraded":
            result = run_degraded(db_path=args.db_path)
        elif args.command == "route-mutex":
            result = run_route_mutex(requests_path=args.requests, db_path=args.db_path)
        elif args.command == "trip-breaker":
            result = run_trip_breaker(
                experiment_id=args.experiment_id,
                reports=args.reports,
                impressions=args.impressions,
                db_path=args.db_path,
            )
        elif args.command == "audit-ledger":
            result = run_ledger_audit(ledger_path=args.ledger, db_path=args.db_path)
        else:
            parser.error(f"unknown command: {args.command}")
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except CampusAbError as err:
        print(json.dumps(err.to_dict(), ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
