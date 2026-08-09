from __future__ import annotations

import copy
import sys
import unittest

HERE = __import__("pathlib").Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import long_horizon_fixed_n_v3 as v3  # noqa: E402
import long_horizon_fixed_n_v4 as fixed  # noqa: E402
import test_long_horizon_fixed_n_v3 as fixtures  # noqa: E402


AMBIENT = "14957 /Applications/ChatGPT.app/Contents/Resources/codex app-server --listen stdio://"


def _provenance() -> dict:
    return {
        "adapter_result": {
            "all_model_traffic_route": "cash_burst",
            "model_traffic": True,
            "session_fingerprint": "fixture-session",
            "app_server_runtime_isolation": {
                "inherited_user_services": False,
                "plugins": {},
                "mcp_servers": {},
                "credential_handling": {"mutates_codex_home": False},
            },
        },
        "relay_proof": {
            "safe_for_outcomes": True,
            "unsafe_event_count": 0,
            "provider_event_alignment": True,
            "expected_provider_sessions": 1,
            "observed_provider_sessions": 1,
            "ledger": {"cash_burst_session_identity_preserved": True},
        },
    }


def _record(before: list[str], after: list[str], *, provenance: bool = True) -> dict:
    raw = fixed.long_horizon.campaign.reconcile_process_snapshots(before, after)
    # The v4 normalizer receives the broad pre-scope snapshot from an arm and
    # then applies the relay/session proof before handing ownership to the
    # campaign reconciler.  The campaign reconciler intentionally ignores
    # external desktop processes, so restore only that ambient drift here for
    # the normalizer contract tests; owned-process evidence stays untouched.
    ambient_before = [line for line in before if fixed._ambient_process(line)]
    ambient_after = [line for line in after if fixed._ambient_process(line)]
    if ambient_before != ambient_after and raw.get("complete") is True:
        new_ambient = [line for line in ambient_after if line not in ambient_before]
        missing_ambient = [line for line in ambient_before if line not in ambient_after]
        raw = {
            **raw,
            "baseline": list(before),
            "after": list(after),
            "new_processes": [*raw.get("new_processes", []), *new_ambient],
            "missing_processes": [
                *raw.get("missing_processes", []),
                *[{"before": line} for line in missing_ambient],
            ],
            "residual_processes": [*raw.get("residual_processes", []), *new_ambient],
            "complete": False,
            "blocker": "process snapshot drifted during trajectory",
        }
    record = {
        "process_isolation": raw,
        "cleanup": {
            "complete": False,
            "process_isolation": raw,
            "daemon": {"stopped": True},
            "relay": {"stopped": True},
            "uninstall": {"returncode": 0},
            "launchd_after": {"returncode": 1},
            "processes_after": [],
            "process_snapshot_after": after,
        },
    }
    if provenance:
        record.update(_provenance())
    return record


def _transport_failure_record(block: dict, *, payload_after_failure: bool = False, unsafe_before_failure: bool = False) -> dict:
    """Fixture matching the truncated safe-05 relay/heartbeat shape."""

    record = _record([AMBIENT], [])
    session = "fixture-session"
    events = [
        {
            "classification": "foreground_initial",
            "sequence": 1,
            "complete": True,
            "control_marker_applied": True,
            "upstream_status": 200,
            "session_tag": session,
        },
    ]
    if unsafe_before_failure:
        events.append({
            "classification": "unsafe_unclassifiable_request",
            "sequence": 2,
            "complete": True,
            "control_marker_applied": False,
            "upstream_status": None,
            "session_tag": None,
        })
    failure_sequence = len(events) + 1
    events.extend([
        {
            "classification": "unsafe_upstream_transport_failure",
            "sequence": failure_sequence,
            "complete": True,
            "control_marker_applied": False,
            "upstream_status": None,
            "session_tag": None,
        },
        {
            "classification": "unsafe_unclassifiable_request",
            "sequence": failure_sequence + 1,
            "complete": True,
            "control_marker_applied": False,
            "upstream_status": None,
            "session_tag": None,
        },
    ])
    if payload_after_failure:
        events[-1]["request_bytes"] = 12
    record.update({
        **block["attempts"][0]["plans"]["none"],
        "status": "pending_proof_gates",
        "official_success": None,
        "adapter_result": {
            "status": "incomplete_infrastructure",
            "blocker": "DriverError: upstream transport failed",
        },
        "heartbeat_proof": {"complete": False, "official_turn_completed_count": 9},
        "relay_proof": {
            "safe_for_outcomes": False,
            "unsafe_event_count": sum(event["classification"].startswith("unsafe_") for event in events),
            "expected_provider_sessions": 1,
            "observed_provider_sessions": 1,
            "provider_event_alignment": False,
            "ledger": {
                "relay_position": "cash_burst_upstream",
                "cash_burst_session_identity_preserved": True,
                "events": events,
            },
        },
    })
    return record


class FixedNV4RegistrationTests(unittest.TestCase):
    def test_fresh_registration_pins_v3_without_reusing_outcomes(self) -> None:
        prereg, source_lock = fixed.load_registration()
        old, old_source = v3.load_registration()
        self.assertEqual(prereg["schema_version"], 4)
        self.assertEqual(prereg["protocol"], "adaptive_itt_fixed_n_v4")
        self.assertEqual(prereg["base_preregistration_sha256"], fixed.V3_PREREG_SHA256)
        self.assertEqual(prereg["supersedes"]["fixed_n_v3_sha256"], fixed.V3_PREREG_SHA256)
        self.assertFalse(prereg["supersedes"]["outcomes_reused"])
        self.assertEqual(prereg["blocks"], old["blocks"])
        self.assertEqual(source_lock, old_source)
        self.assertEqual(len(fixed.build_schedule(prereg, source_lock)), 24)

    def test_v4_keeps_v3_gates_and_retry_predicate(self) -> None:
        prereg, _ = fixed.load_registration()
        self.assertEqual(prereg["adaptive_itt"]["abstention_requires"], v3.ABSTENTION_REQUIRES)
        self.assertEqual(prereg["adaptive_itt"]["compaction_requires"], v3.COMPACTION_REQUIRES)
        self.assertEqual(prereg["adaptive_itt"]["sensitive_guard_requires"], v3.SENSITIVE_GUARD_REQUIRES)
        self.assertEqual(prereg["retry_rule"]["eligible_only_when"], v3.V3_RETRY_ELIGIBLE_ONLY_WHEN)
        self.assertEqual(prereg["retry_rule"]["retry_semantics"], v3.V3_RETRY_SEMANTICS)

    def test_dry_run_is_zero_call_exact_head_and_fresh(self) -> None:
        result = fixed.dry_run()
        self.assertEqual(result["provider_calls"], 0)
        self.assertEqual(result["runtime_head_matches"], fixed.read_runtime_head() == fixed.RUNTIME_HEAD)
        self.assertTrue(result["binary_freshness"]["fresh"])
        self.assertEqual(result["registered_block_count"], 24)
        self.assertEqual(len(result["schedule"]), 24)


class FixedNV4ProcessScopeTests(unittest.TestCase):
    def test_ambient_desktop_app_server_appearance_is_ignored_with_provenance(self) -> None:
        record = _record([], [AMBIENT])
        self.assertTrue(fixed._normalize_process_isolation(record))
        self.assertTrue(record["process_isolation"]["complete"])
        self.assertEqual(record["process_isolation"]["scope"], "benchmark_owned_matching_processes")
        self.assertIn(AMBIENT, record["process_isolation"]["ambient_codex_desktop_ignored"])
        self.assertTrue(record["cleanup"]["complete"])

    def test_ambient_desktop_app_server_disappearance_is_ignored_with_provenance(self) -> None:
        record = _record([AMBIENT], [])
        self.assertTrue(fixed._normalize_process_isolation(record))
        self.assertTrue(record["process_isolation"]["complete"])

    def test_benchmark_owned_residual_is_not_ignored(self) -> None:
        record = _record([], [AMBIENT, f"{fixed.BIN} daemon"])
        self.assertFalse(fixed._normalize_process_isolation(record))
        self.assertFalse(record["process_isolation"]["complete"])

    def test_ambiguous_snapshot_is_not_ignored(self) -> None:
        record = _record(["malformed process line"], [AMBIENT])
        self.assertFalse(fixed._normalize_process_isolation(record))
        self.assertFalse(record["process_isolation"]["complete"])

    def test_ambient_lifecycle_without_relay_proof_is_not_ignored(self) -> None:
        record = _record([], [AMBIENT], provenance=False)
        self.assertFalse(fixed._normalize_process_isolation(record))
        self.assertFalse(record["process_isolation"]["complete"])

    def test_changed_nonambient_process_is_not_ignored(self) -> None:
        before = [f"123 {fixed.BIN} daemon --v1"]
        after = [f"123 {fixed.BIN} daemon --v2", AMBIENT]
        record = _record(before, after)
        self.assertFalse(fixed._normalize_process_isolation(record))


class FixedNV4ProofAndRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        prereg, source_lock = fixed.load_registration()
        self.schedule = fixed.build_schedule(prereg, source_lock)
        self.block = self.schedule[0]
        self.plans = self.block["attempts"][0]["plans"]

    def test_all_v3_quality_and_economics_gates_remain(self) -> None:
        pairs = [fixtures._pair(block) for block in self.schedule]
        result = fixed.analyze(pairs)
        self.assertEqual(result["protocol"], "adaptive_itt_fixed_n_v4")
        self.assertEqual(result["complete_paired_blocks"], 24)
        self.assertTrue(result["economics_gate"])
        self.assertTrue(result["all_pairs_quality_non_regressing"])
        self.assertTrue(result["all_sensitive_pairs_abstained"])
        self.assertTrue(result["all_browsergym_pairs_quality_non_regressing"])

    def test_transport_retry_semantics_are_unchanged(self) -> None:
        valid = fixtures._bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        infra = {
            **self.plans["none"],
            "status": "incomplete_infrastructure",
            "official_success": None,
            "adapter_result": {"status": "incomplete_infrastructure"},
            "cleanup": {"complete": True},
            "process_isolation": {"complete": True},
        }
        pair = {"plans": self.block["attempts"][0]["plans"], "arms": {"none": infra, "adaptive": valid}}
        self.assertTrue(fixed.pair_retry_eligibility(pair)["eligible"])
        complete = fixtures._pair(self.block)
        self.assertFalse(fixed.pair_retry_eligibility(complete)["eligible"])

    def test_safe05_explicit_transport_failure_is_retryable_after_ambient_cleanup_drift(self) -> None:
        failed = _transport_failure_record(self.block)
        valid = fixtures._bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        pair = {"plans": self.plans, "arms": {"none": failed, "adaptive": valid}}
        self.assertTrue(fixed._relay_transport_failure(failed)[0])
        self.assertTrue(fixed._normalize_process_isolation(failed))
        self.assertTrue(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_transport_retry_rejects_early_exit_without_explicit_transport_evidence(self) -> None:
        failed = _transport_failure_record(self.block)
        failed["relay_proof"]["ledger"]["events"] = failed["relay_proof"]["ledger"]["events"][:1]
        failed["relay_proof"]["unsafe_event_count"] = 0
        valid = fixtures._bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        pair = {"plans": self.plans, "arms": {"none": failed, "adaptive": valid}}
        self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_transport_retry_rejects_unsafe_or_payload_bearing_traffic(self) -> None:
        valid = fixtures._bfcl_arm(self.block, "adaptive", cost=900, tokens=800, mode="compaction")
        for failed in (
            _transport_failure_record(self.block, unsafe_before_failure=True),
            _transport_failure_record(self.block, payload_after_failure=True),
        ):
            pair = {"plans": self.plans, "arms": {"none": failed, "adaptive": valid}}
            self.assertFalse(fixed.pair_retry_eligibility(pair)["eligible"])

    def test_v3_invalid_traffic_and_quality_still_fail(self) -> None:
        pair = fixtures._pair(self.block, safe_mode="abstention")
        pair["arms"]["adaptive"]["relay_proof"]["ledger"]["events"].append({
            "classification": "background_checkpoint",
            "upstream_path": "/responses/compact",
            "upstream_status": 200,
            "complete": True,
        })
        detail, _ = fixed.pair_detail(pair, self.block)
        self.assertIsNone(detail)
        broken = copy.deepcopy(fixtures._pair(self.block))
        broken["arms"]["adaptive"]["official_success"] = False
        self.assertIsNone(fixed.pair_detail(broken, self.block)[0])


if __name__ == "__main__":
    unittest.main()
