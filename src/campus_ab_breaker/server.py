"""Standard-library ThreadingHTTPServer and runtime orchestrator for campus_ab_breaker."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from .campus_ab_chronicle import CampusAbChronicleService
from .campus_exp_epoch_db import (
    CampusExpEpochDbService,
    EpochPublishRequest,
    EpochSnapshot,
)
from .core import CampusAbError, InvalidTrafficSpecError, load_json_file
from .exposure_drift_monitor import ExposureDriftMonitorService
from .exposure_ledger_audit import (
    EpochExpectedQuota,
    ExposureLedgerAuditService,
    LedgerExposureRow,
)
from .grad_bucket_assigner import GradSessionRequest
from .mutex_slot_arbiter import MutexSlotArbiterService
from .quota_remainder_guard import QuotaRemainderGuardService
from .report_rate_circuit import (
    BreakerPolicyConfig,
    ReportRateCircuitService,
    ReportSignalWindow,
)


def default_project_root() -> Path:
    """Resolve repository root relative to src/campus_ab_breaker/server.py."""
    return Path(__file__).resolve().parents[2]


class CampusAbRuntime:
    """Wires all 7 independent subpackages and broadcasts epoch config_hash updates."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("CAMPUS_AB_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or (root / "sample_data"))
        self.defaults = load_json_file(self.config_dir / "campus_ab_defaults.json")
        self.policies = load_json_file(self.config_dir / "campus_ab_policies.json")

        self.epoch_db = CampusExpEpochDbService(db_path=db_path)
        fallback_exp = str(
            self.policies.get("mutex_domain_rules", {}).get(
                "fallback_experiment_id",
                "exp_campus_control_baseline",
            )
        )
        self.arbiter = MutexSlotArbiterService(fallback_experiment_id=fallback_exp)
        breaker_policy = BreakerPolicyConfig.from_dict(self.defaults.get("default_breaker_policy", {}))
        self.breaker = ReportRateCircuitService(policy=breaker_policy)
        self.chronicle = CampusAbChronicleService(db_path=db_path)
        self.drift_monitor = ExposureDriftMonitorService(
            z_threshold=float(self.defaults.get("z_score_alert_threshold", 2.576)),
            min_samples=int(self.defaults.get("min_exposure_samples", 30)),
            variance_epsilon=float(self.defaults.get("variance_epsilon", 1e-12)),
            srm_chi2_threshold=float(self.defaults.get("srm_chi2_alert_threshold", 6.635)),
        )
        self.quota_guard = QuotaRemainderGuardService(
            default_total_buckets=int(self.defaults.get("total_buckets", 1000))
        )
        self.ledger_audit = ExposureLedgerAuditService(
            min_samples_per_side=int(self.defaults.get("min_exposure_samples", 30)),
            srm_chi2_threshold=float(self.defaults.get("srm_chi2_alert_threshold", 6.635)),
            critical_chi2_threshold=float(
                self.defaults.get("srm_critical_chi2_threshold", 15.0)
            ),
            z_threshold=float(self.defaults.get("z_score_alert_threshold", 2.576)),
            metric_min_samples=int(self.defaults.get("min_exposure_samples", 30)),
            variance_epsilon=float(self.defaults.get("variance_epsilon", 1e-12)),
        )
        self._lock = threading.RLock()

        self.epoch_db.register_listener(self.arbiter.sync_from_epoch)
        self.epoch_db.register_listener(self.breaker.sync_from_epoch)
        self.epoch_db.register_listener(self.chronicle.sync_from_epoch)

        self._bootstrap_if_empty()

    def _bootstrap_if_empty(self) -> None:
        with self._lock:
            existing = self.epoch_db.current_epoch()
            if existing is not None:
                self._sync_all_listeners(existing)
                return
            slots_path = self.sample_dir / "campus_mutex_slots.json"
            if slots_path.exists():
                slots_cfg = load_json_file(slots_path)
            else:
                slots_cfg = {
                    "epoch_label": "bootstrap_default_epoch",
                    "epoch_salt": self.defaults.get("default_epoch_salt", "campus_2026_spring_v1"),
                    "total_buckets": self.defaults.get("total_buckets", 1000),
                    "layers": {},
                }
            req = EpochPublishRequest(
                expected_version=0,
                epoch_label=str(slots_cfg.get("epoch_label", "bootstrap_default_epoch")),
                epoch_salt=str(slots_cfg.get("epoch_salt", "campus_2026_spring_v1")),
                total_buckets=int(slots_cfg.get("total_buckets", 1000)),
                layers=dict(slots_cfg.get("layers", {})),
                breaker_policy=dict(self.defaults.get("default_breaker_policy", {})),
                halted_experiments={},
                actor="runtime_bootstrap",
                reason="initial_epoch_seed",
            )
            self.epoch_db.publish_epoch(req)

    def _sync_all_listeners(self, snapshot: EpochSnapshot) -> None:
        self.arbiter.sync_from_epoch(snapshot)
        self.breaker.sync_from_epoch(snapshot)
        self.chronicle.sync_from_epoch(snapshot)

    def route_sessions(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            raw_requests = payload.get("requests")
            if raw_requests is None and "grad_uid" in payload:
                raw_requests = [payload]
            if not isinstance(raw_requests, list) or not raw_requests:
                raise InvalidTrafficSpecError("requests must be a non-empty list of graduate sessions")
            expected_hash = payload.get("expected_config_hash")
            requests = [GradSessionRequest.from_dict(item) for item in raw_requests]
            decisions = self.arbiter.route_batch(requests, expected_config_hash=expected_hash)
            view = self.chronicle.record_routing_view(decisions)
            return {
                "epoch_version": self.arbiter.active_epoch_version,
                "config_hash": self.arbiter.active_config_hash,
                "view_id": view.view_id,
                "routed_count": view.routed_count,
                "preempted_count": view.preempted_count,
                "rejected_count": view.rejected_count,
                "experiment_counts": view.experiment_counts,
                "decisions": [d.to_dict() for d in decisions],
            }

    def trip_guardrail(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            window = ReportSignalWindow.from_dict(payload)
            expected_hash = payload.get("expected_config_hash")
            eval_res = self.breaker.evaluate_window(window, expected_config_hash=expected_hash)
            epoch_transition = None
            persisted_ticket = None
            if eval_res.ticket is not None:
                persisted_ticket = self.chronicle.record_breaker_ticket(eval_res.ticket)
                epoch_transition = self.epoch_db.apply_breaker_halt(
                    experiment_id=window.experiment_id,
                    state=eval_res.new_state,
                    action=eval_res.stop_loss_action,
                    ticket_id=eval_res.ticket.ticket_id,
                )
            return {
                "evaluation": eval_res.to_dict(),
                "persisted_ticket": persisted_ticket.to_dict() if persisted_ticket else None,
                "epoch_transition": epoch_transition.to_dict() if epoch_transition else None,
                "active_epoch_version": self.arbiter.active_epoch_version,
                "active_config_hash": self.arbiter.active_config_hash,
            }

    def publish_epoch(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            current = self.epoch_db.current_epoch()
            if "rollback_to_version" in payload:
                expected_v = int(payload.get("expected_version", current.epoch_version if current else 0))
                transition = self.epoch_db.rollback_to_version(
                    target_version=int(payload["rollback_to_version"]),
                    expected_version=expected_v,
                    actor=str(payload.get("actor", "api_operator")),
                    reason=str(payload.get("reason", "manual_rollback")),
                )
                return transition.to_dict()

            if "expected_version" not in payload:
                raise InvalidTrafficSpecError("expected_version is required for optimistic epoch publish")
            req = EpochPublishRequest(
                expected_version=int(payload["expected_version"]),
                epoch_label=str(payload.get("epoch_label", "api_epoch_publish")),
                epoch_salt=str(payload.get("epoch_salt", current.epoch_salt if current else "campus_2026_spring_v1")),
                total_buckets=int(payload.get("total_buckets", current.total_buckets if current else 1000)),
                layers=dict(payload.get("layers", current.layers if current else {})),
                breaker_policy=dict(
                    payload.get("breaker_policy", current.breaker_policy if current else {})
                ),
                halted_experiments=dict(
                    payload.get("halted_experiments", current.halted_experiments if current else {})
                ),
                actor=str(payload.get("actor", "api_operator")),
                reason=str(payload.get("reason", "api_epoch_publish")),
            )
            transition = self.epoch_db.publish_epoch(req)
            return transition.to_dict()

    def recent_chronicle(self, limit: int = 20) -> dict[str, Any]:
        with self._lock:
            bundle = self.chronicle.recent_bundle(limit=limit)
            return bundle.to_dict()

    def audit_exposure_ledger(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Review actual ledger exposures against per-epoch quotas and trigger breakers on critical SRM drift.

        Expected shares always come from the effective quota of the exposure's own
        generation. ``FALLBACK_DIVERTED`` rows are attributed separately and excluded
        from the original control group. Critical, sufficiently-powered drift reuses
        the existing epoch-DB breaker halt so the stop-loss remains traceable.
        """
        with self._lock:
            raw_rows = payload.get("exposure_rows")
            if not isinstance(raw_rows, list) or not raw_rows:
                raise InvalidTrafficSpecError("exposure_rows must be a non-empty list")
            rows = [LedgerExposureRow.from_dict(item) for item in raw_rows]

            explicit_quotas = [
                EpochExpectedQuota.from_dict(item)
                for item in payload.get("expected_quotas", [])
            ]
            if not explicit_quotas:
                history = self.epoch_db.list_epoch_history(limit=100)
                explicit_quotas = self.ledger_audit.resolve_quotas_from_history(history, rows)

            review = self.ledger_audit.review(rows=rows, quotas=explicit_quotas)
            persisted_reviews = self.chronicle.record_drift_review_bundle(review)

            halt_transitions = []
            for finding in review.findings:
                if not finding.breaker_trigger_recommended:
                    continue
                if self.breaker.get_experiment_state(finding.experiment_id) != "CLOSED":
                    continue
                transition = self.epoch_db.apply_breaker_halt(
                    experiment_id=finding.experiment_id,
                    state="OPEN",
                    action=finding.stop_loss_action or "ROUTE_TO_SHIELD_FALLBACK",
                    ticket_id=f"drift_{review.review_id}",
                    actor="exposure_ledger_audit",
                )
                self.breaker.sync_from_epoch(transition.snapshot)
                self.chronicle.sync_from_epoch(transition.snapshot)
                halt_transitions.append(transition.to_dict())

            return {
                "review": review.to_dict(),
                "persisted_review_ids": [record.review_id for record in persisted_reviews],
                "breaker_halts": halt_transitions,
                "active_epoch_version": self.arbiter.active_epoch_version,
                "active_config_hash": self.arbiter.active_config_hash,
            }

    def trace_drift_reviews(
        self,
        experiment_id: str | None = None,
        epoch_version: int | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Retrieve persisted drift review evidence by experiment and/or generation."""
        with self._lock:
            records = self.chronicle.find_drift_reviews(
                experiment_id=experiment_id,
                epoch_version=epoch_version,
                limit=limit,
            )
            return {
                "query": {
                    "experiment_id": experiment_id,
                    "epoch_version": epoch_version,
                    "limit": limit,
                },
                "drift_reviews": [record.to_dict() for record in records],
            }


ROUTES_MANIFEST = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active epoch config_hash check"},
    {"method": "GET", "path": "/routes", "summary": "List available HTTP endpoints"},
    {"method": "POST", "path": "/api/v1/campus-ab/route", "summary": "Route graduate sessions across mutex slots"},
    {"method": "POST", "path": "/api/v1/campus-ab/guardrail/trip", "summary": "Evaluate fake-job report signal and trip circuit breaker"},
    {"method": "POST", "path": "/api/v1/campus-ab/epoch/publish", "summary": "Publish or rollback experiment epoch under optimistic lock"},
    {"method": "GET", "path": "/api/v1/campus-ab/chronicle/recent", "summary": "Query recent effective mutex views and breaker tickets"},
    {"method": "POST", "path": "/api/v1/campus-ab/drift/audit-ledger", "summary": "Review actual ledger exposures against per-epoch quotas and trigger critical-drift halt"},
    {"method": "GET", "path": "/api/v1/campus-ab/drift/reviews", "summary": "Trace persisted drift review evidence by experiment and epoch"},
]


def make_handler(runtime: CampusAbRuntime) -> type[BaseHTTPRequestHandler]:
    """Build HTTP request handler class bound to a CampusAbRuntime instance."""

    class CampusAbHandler(BaseHTTPRequestHandler):
        server_version = "CampusAbBreaker/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length", "0").strip()
            try:
                content_length = int(length_hdr)
            except ValueError as exc:
                raise InvalidTrafficSpecError("invalid Content-Length header") from exc
            if content_length <= 0:
                return {}
            raw = self.rfile.read(content_length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise InvalidTrafficSpecError("malformed JSON request body", {"detail": str(exc)}) from exc
            if not isinstance(parsed, dict):
                raise InvalidTrafficSpecError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                current = runtime.epoch_db.current_epoch()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "campus-ab-breaker",
                        "epoch_version": current.epoch_version if current else 0,
                        "config_hash": current.config_hash if current else "",
                    },
                )
                return
            if parsed.path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTES_MANIFEST})
                return
            if parsed.path == "/api/v1/campus-ab/chronicle/recent":
                qs = parse_qs(parsed.query)
                limit = int(qs.get("limit", ["20"])[0])
                self._send_json(HTTPStatus.OK, runtime.recent_chronicle(limit=limit))
                return
            if parsed.path == "/api/v1/campus-ab/drift/reviews":
                qs = parse_qs(parsed.query)
                experiment_id = qs.get("experiment_id", [None])[0]
                epoch_raw = qs.get("epoch_version", [None])[0]
                epoch_version = None if epoch_raw is None else int(epoch_raw)
                limit = int(qs.get("limit", ["50"])[0])
                self._send_json(
                    HTTPStatus.OK,
                    runtime.trace_drift_reviews(
                        experiment_id=experiment_id,
                        epoch_version=epoch_version,
                        limit=limit,
                    ),
                )
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "ROUTE_NOT_FOUND", "path": parsed.path},
            )

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                body = self._read_json_body()
                if parsed.path == "/api/v1/campus-ab/route":
                    self._send_json(HTTPStatus.OK, runtime.route_sessions(body))
                    return
                if parsed.path == "/api/v1/campus-ab/guardrail/trip":
                    self._send_json(HTTPStatus.OK, runtime.trip_guardrail(body))
                    return
                if parsed.path == "/api/v1/campus-ab/epoch/publish":
                    self._send_json(HTTPStatus.OK, runtime.publish_epoch(body))
                    return
                if parsed.path == "/api/v1/campus-ab/drift/audit-ledger":
                    self._send_json(HTTPStatus.OK, runtime.audit_exposure_ledger(body))
                    return
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error_code": "ROUTE_NOT_FOUND", "path": parsed.path},
                )
            except CampusAbError as err:
                status = (
                    HTTPStatus.CONFLICT
                    if err.code in {"EPOCH_VERSION_CONFLICT", "STALE_CONFIG_HASH"}
                    else HTTPStatus.BAD_REQUEST
                )
                self._send_json(status, err.to_dict())

    return CampusAbHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, CampusAbRuntime]:
    """Instantiate ThreadingHTTPServer bound to a CampusAbRuntime."""
    runtime = CampusAbRuntime(db_path=db_path)
    handler_cls = make_handler(runtime)
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, runtime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Campus AB Mutex & Guardrail HTTP Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default=None)
    args = parser.parse_args(argv)
    server, _runtime = create_http_server(host=args.host, port=args.port, db_path=args.db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
