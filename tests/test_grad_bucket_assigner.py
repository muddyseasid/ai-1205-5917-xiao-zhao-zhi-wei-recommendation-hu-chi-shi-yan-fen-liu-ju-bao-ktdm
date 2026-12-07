"""Unit tests for grad_bucket_assigner (independent of HTTP server)."""

from __future__ import annotations

import unittest

from campus_ab_breaker.core import InvalidTrafficSpecError
from campus_ab_breaker.grad_bucket_assigner import (
    GradBucketAssignerService,
    GradSessionRequest,
)


class TestGradBucketAssigner(unittest.TestCase):
    """Contract and batch-invariance tests for deterministic graduate bucketing."""

    def test_single_vs_batch_invariance(self) -> None:
        """Single-request routing must match batch routing regardless of dirty neighbors or batch order."""
        service = GradBucketAssignerService(
            total_buckets=1000,
            epoch_salt="spring_2026_v4",
            allowed_layers={"recall_layer", "rerank_layer"},
        )
        clean_reqs = [
            GradSessionRequest(
                request_id=f"r_{idx}",
                grad_uid=f"grad_2026_thu_{1000 + idx}",
                layer_id="recall_layer" if idx % 2 == 0 else "rerank_layer",
                degree_level="master",
            )
            for idx in range(12)
        ]
        single_results = {req.request_id: service.assign_single(req) for req in clean_reqs}

        mixed_batch = [
            GradSessionRequest(request_id="dirty_empty", grad_uid="   ", layer_id="recall_layer"),
            *clean_reqs[:5],
            GradSessionRequest(request_id="dirty_layer", grad_uid="grad_x", layer_id="bad_layer"),
            *reversed(clean_reqs[5:]),
        ]
        batch_report = service.assign_batch(mixed_batch)
        self.assertEqual(batch_report.valid_count, 12)
        self.assertEqual(batch_report.rejected_count, 2)
        for res in batch_report.assignments:
            if res.request_id in single_results:
                expected = single_results[res.request_id]
                self.assertEqual(res.bucket_id, expected.bucket_id)
                self.assertEqual(res.hash_digest_prefix, expected.hash_digest_prefix)
                self.assertEqual(res.status, expected.status)

    def test_nfkc_and_whitespace_canonicalization(self) -> None:
        """Full-width NFKC characters and outer whitespace map to the exact same bucket."""
        service = GradBucketAssignerService(total_buckets=1000, epoch_salt="salt_a")
        ascii_req = GradSessionRequest(
            request_id="a",
            grad_uid="grad_2026_bju_001",
            layer_id="rerank_layer",
        )
        fullwidth_req = GradSessionRequest(
            request_id="b",
            grad_uid="  ｇｒａｄ＿２０２６＿ｂｊｕ＿００１  ",
            layer_id="rerank_layer",
        )
        res_a = service.assign_single(ascii_req)
        res_b = service.assign_single(fullwidth_req)
        self.assertEqual(res_a.normalized_grad_uid, "grad_2026_bju_001")
        self.assertEqual(res_a.bucket_id, res_b.bucket_id)
        self.assertEqual(res_a.hash_digest_prefix, res_b.hash_digest_prefix)

    def test_layer_salt_orthogonal_isolation(self) -> None:
        """Different experiment layers produce independent hash prefixes for the same student."""
        service = GradBucketAssignerService(total_buckets=1000, epoch_salt="salt_a")
        req_recall = GradSessionRequest(request_id="1", grad_uid="grad_007", layer_id="recall_layer")
        req_rerank = GradSessionRequest(request_id="2", grad_uid="grad_007", layer_id="rerank_layer")
        res_1 = service.assign_single(req_recall)
        res_2 = service.assign_single(req_rerank)
        self.assertNotEqual(res_1.hash_digest_prefix, res_2.hash_digest_prefix)

    def test_empty_grad_uid_rejected_explicitly(self) -> None:
        """Blank graduate UID returns REJECTED with EMPTY_GRAD_UID reason code."""
        service = GradBucketAssignerService(total_buckets=1000, epoch_salt="salt_a")
        res = service.assign_single(
            GradSessionRequest(request_id="bad_1", grad_uid="   \t ", layer_id="recall_layer")
        )
        self.assertEqual(res.status, "REJECTED")
        self.assertEqual(res.reason_code, "EMPTY_GRAD_UID")
        self.assertIsNone(res.bucket_id)

    def test_unknown_layer_rejected_explicitly(self) -> None:
        """Layer outside allowed_layers returns REJECTED with UNKNOWN_EXPERIMENT_LAYER."""
        service = GradBucketAssignerService(
            total_buckets=1000,
            epoch_salt="salt_a",
            allowed_layers={"recall_layer"},
        )
        res = service.assign_single(
            GradSessionRequest(request_id="bad_2", grad_uid="grad_1", layer_id="shadow_layer")
        )
        self.assertEqual(res.status, "REJECTED")
        self.assertEqual(res.reason_code, "UNKNOWN_EXPERIMENT_LAYER")
        self.assertIsNone(res.bucket_id)

    def test_uniformity_chi_square_and_entropy(self) -> None:
        """Large synthetic graduate cohort distributes uniformly across 50 buckets."""
        service = GradBucketAssignerService(total_buckets=50, epoch_salt="uniform_test")
        reqs = [
            GradSessionRequest(request_id=str(i), grad_uid=f"grad_2026_{i}", layer_id="recall_layer")
            for i in range(2500)
        ]
        report = service.assign_batch(reqs, include_uniformity=True)
        self.assertIsNotNone(report.uniformity)
        assert report.uniformity is not None
        self.assertEqual(report.uniformity.active_buckets, 50)
        self.assertGreater(report.uniformity.normalized_entropy, 0.99)
        self.assertLess(report.uniformity.chi_square_stat, 90.0)

    def test_invalid_total_buckets_raises(self) -> None:
        """Non-positive total_buckets raises InvalidTrafficSpecError."""
        service = GradBucketAssignerService(total_buckets=0, epoch_salt="salt_a")
        with self.assertRaises(InvalidTrafficSpecError):
            service.assign_single(
                GradSessionRequest(request_id="x", grad_uid="grad_1", layer_id="recall_layer")
            )


if __name__ == "__main__":
    unittest.main()
