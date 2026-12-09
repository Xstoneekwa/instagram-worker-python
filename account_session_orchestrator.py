"""
V4.7 — Account session: optional Welcome DM block → Followers list engine (Follow/Likes).

Run type: account_session (wired from runner.py).
dm_welcome_session_send remains a standalone diagnostic run type.
"""

from __future__ import annotations

import time
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable

import uiautomator2 as u2

import account_protection_lists
import config
import supabase_client
from account_session_reliability_schema import (
    build_admin_reliability_snapshot,
    build_escalation_event,
)
from account_session_resume_engine import build_account_session_resume_plan
from device import app_start, press_home
from dm_follow_handoff import HandoffResult, prepare_dm_to_follow_handoff
from dm_sender_engine import resolve_welcome_dm_real_send_enabled
from follow_outcome_contract import (
    FOLLOW_TERMINATION_DECISION_SCHEMA,
    build_follow_time_handoff_termination_decision,
    merge_follow_outcome,
    validate_follow_termination_decision,
)
from follow60_business_session_binding_v1 import validate_business_session_binding
from instagram_navigation import verify_app_foreground
from logs import log
from own_profile_navigation import open_own_profile_from_bottom_nav, verify_own_profile
from runtime_caps import resolve_unfollow_runtime_cap
from session_transition_buffer import (
    SESSION_TRANSITION_BUFFER_ACTIVE_REASON,
    business_actions_allowed_now,
    resolve_business_action_deadline,
)
from unfollow_session_orchestrator import (
    get_last_unfollow_session_probe_summary,
    run_unfollow_session,
)
from unfollow_eligibility_engine import plan_unfollow_targets
from unfollow_settings import UNFOLLOW_MODE_ANY, UNFOLLOW_MODES_DB_STRICT, load_unfollow_settings
from unfollow_ui_coverage_policy import (
    BUSINESS_DEADLINE_NAVIGATION_RECOVERY_SECONDS,
    BUSINESS_DEADLINE_RARE_PATH_UNCERTAINTY_SECONDS,
    BUSINESS_DEADLINE_UNFOLLOW_ACTION_SECONDS,
    HISTORICAL_ACTION_P90_SECONDS,
)
from cooperative_business_stop import (
    StopContext,
    action_start_allowed,
    acknowledge_stop,
    clear_intent_and_ack,
    follow_handoff_deadline,
    read_stop,
)
from welcome_list_sender import get_last_welcome_list_sender_summary
from welcome_scan_producer import get_last_welcome_scan_summary
from welcome_session_orchestrator import dispatch_welcome_session_send
from worker_runtime_identity import WorkerRuntimeIdentity
from account_commercial_policy import (
    commercial_policy_boundary_blocks_phase,
    load_account_commercial_policy_revision,
)

FollowEngineRunner = Callable[..., int]
FastRotationRunner = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class AccountSessionCPlusSnapshot:
    """Immutable inputs reused by every CT phase in one account attempt."""

    schema_version: str
    created_at: str
    account_id: str
    request_id: str
    run_id: str
    attempt_id: str
    business_session_id: str
    worker_runtime_root: str
    worker_full_sha: str
    instagram_package: str
    commercial_policy_revision: str
    settings_revision: str
    resolved_follow_cap: int
    business_action_deadline: str
    deadline_revision: str
    p0c_intent_generation: str
    finite_package_ends_at: str = ""

    def to_payload(self) -> dict[str, Any]:
        return asdict(self)

H3_SUPPORTED_UNFOLLOW_MODES = frozenset({*UNFOLLOW_MODES_DB_STRICT, UNFOLLOW_MODE_ANY})
FOLLOW_TARGET_MAX_TARGETS_PER_RUN_ENV = "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN"
FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_ENV = "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN"
FOLLOW_SOURCE_ROTATION_CONTRACT_MAX_FOLLOWS_PER_TARGET_PER_RUN = 30
FOLLOW_SOURCE_ROTATION_CONTRACT_MAX_TARGETS_PER_RUN = 4
FOLLOW_TARGET_MAX_SAFE_PARTIAL_FAILURES_PER_RUN = 2
FOLLOW_TARGET_LOCAL_FAILURE_OUTCOMES = frozenset(
    {
        "target_unavailable_retryable",
        "target_open_failed_retryable",
        "target_open_failed_terminal",
        "target_recovery_failed",
        "target_skipped_current_attempt",
    }
)


def _ack_scheduled_stop_at_phase_boundary(*, phase: str, boundary: str) -> bool:
    context = StopContext.from_env()
    intent = read_stop(context)
    if context is None or intent is None:
        return False
    reason = str(intent.get("reason") or "")
    if reason != "scheduled_business_deadline":
        return False
    acknowledge_stop(
        context,
        phase=phase,
        safe_boundary=boundary,
        session_termination_class="scheduled_safe_stop",
    )
    log(
        "info",
        "account_session_cooperative_safe_stop_boundary",
        phase=phase,
        safe_boundary=boundary,
        originating_stop_reason=reason,
        first_causal_reason=reason,
        session_termination_class="scheduled_safe_stop",
        no_new_business_action_started=True,
    )
    return True


def _target_availability_capture_requested(account_id: str) -> bool:
    enabled = str(os.getenv("TARGET_AVAILABILITY_OBSERVATION_CAPTURE_ENABLED") or "").strip().lower() == "true"
    if not enabled:
        control_file = str(
            os.getenv("TARGET_AVAILABILITY_CONTROL_FILE")
            or "/Users/admin/phonefarm-runtime/control/target-availability-control.json"
        ).strip()
        try:
            import json

            with open(control_file, "r", encoding="utf-8") as handle:
                control = json.load(handle)
            enabled = isinstance(control, dict) and control.get("TARGET_AVAILABILITY_OBSERVATION_CAPTURE_ENABLED") is True
        except (FileNotFoundError, OSError, TypeError, ValueError):
            return False
    if not enabled:
        return False
    try:
        from target_availability_writer import TargetAvailabilityFeatureFlags

        return TargetAvailabilityFeatureFlags.from_mapping().capture_allowed(account_id)
    except Exception:
        return False


def _observe_target_availability(hook_name: str, **kwargs: Any) -> bool:
    if not _target_availability_capture_requested(str(kwargs.get("account_id") or "")):
        return True
    try:
        from target_availability_runtime import observe_rotation_target_loaded, observe_rotation_target_summary

        hook = observe_rotation_target_loaded if hook_name == "loaded" else observe_rotation_target_summary
        return bool(hook(**kwargs))
    except Exception:
        return True


def _resolve_target_availability_tenant_once(
    account_id: str,
    *,
    run_id: str | None,
    commercial_policy_revision: dict[str, Any],
) -> tuple[str | None, str | None]:
    """Resolve canonical ownership once per run; Availability alone fails closed."""
    if not _target_availability_capture_requested(account_id):
        return None, None
    try:
        from target_availability_ownership import resolve_target_availability_tenant

        resolution = resolve_target_availability_tenant(
            account_id,
            commercial_policy_revision=commercial_policy_revision,
        )
    except Exception:
        log(
            "warning",
            "target_availability_tenant_resolution_failed_closed",
            account_id=account_id,
            run_id=run_id,
            reason="target_availability_tenant_ownership_lookup_failed",
        )
        return None, "target_availability_tenant_ownership_lookup_failed"
    if not resolution.available:
        log(
            "warning",
            "target_availability_tenant_resolution_failed_closed",
            account_id=account_id,
            run_id=run_id,
            reason=resolution.reason_code,
            ownership_source="client_instagram_accounts",
            ownership_lookup_count=resolution.lookup_count,
        )
        return None, resolution.reason_code
    log(
        "info",
        "target_availability_tenant_resolved",
        account_id=account_id,
        run_id=run_id,
        ownership_source=resolution.ownership.source,
        ownership_lookup_count=resolution.lookup_count,
        ownership_active=resolution.ownership.is_active,
    )
    return resolution.tenant_id, None
FOLLOW_TARGET_SAFE_PARTIAL_ROTATION_REASONS = frozenset(
    {
        "see_more_click_exhausted_after_bounded_recovery",
    }
)
FOLLOW_TARGET_NO_ROTATION_PARTIAL_REASONS = frozenset(
    {
        "visible_window_exhausted_scroll_failed",
        "pre_scroll_continuation_ambiguous",
    }
)
SEE_MORE_ROTATION_BLOCKING_STATUSES = frozenset(
    {
        "see_more_available",
        "see_more_clicking",
        "see_more_expansion_wait",
        "see_more_failed_recoverable",
    }
)
RECOVERABLE_UNFOLLOW_DUPLICATE_STOP_REASON = (
    "logs.log() got multiple values for keyword argument 'stop_reason'"
)
RECOVERABLE_UNFOLLOW_FAILURE_SIGNATURE = "python:unfollow:duplicate_stop_reason"
RECOVERABLE_PYTHON_FAILURE_CATEGORY = "recoverable_python_runtime_failure"
FOLLOW_TARGET_EXHAUSTION_EXIT_CODES = frozenset({66})
FOLLOW_TARGET_EXHAUSTION_TOKENS = frozenset(
    {
        "followers_engine_sparse_exhausted",
        "no_candidates_after_sparse_scrolls",
        "list_progressive_exploration_exhausted",
        "no_followable_candidates_bounded_exploration",
        "no_followable_candidates_after_bounded_exploration",
        "bounded_exploration_exhausted",
        "followers_suggestions_boundary",
        "suggestions_boundary_confirmed",
    }
)
FOLLOW_TARGET_NON_EXHAUSTION_TOKENS = frozenset(
    {
        "checkpoint",
        "credential",
        "password",
        "login",
        "identity",
        "device",
        "rate_limit",
        "wrong_surface",
        "review_popup",
        "crash",
        "exception",
        "support_required",
    }
)


def _startup_timing_log(
    event: str,
    started_at: float,
    *,
    phase: str,
    substep: str,
    source: str,
    **fields: Any,
) -> None:
    try:
        log(
            "info",
            event,
            duration_ms=round((time.perf_counter() - started_at) * 1000.0, 2),
            phase=str(phase or ""),
            substep=str(substep or ""),
            source=str(source or ""),
            **fields,
        )
    except Exception:
        pass


def _transition_buffer_blocks_business_actions() -> bool:
    deadline = resolve_business_action_deadline(
        {},
        {
            "business_action_deadline": os.environ.get("BUSINESS_ACTION_DEADLINE"),
            "ends_at": os.environ.get("SCHEDULED_SESSION_END"),
            "starts_at": os.environ.get("SCHEDULED_SESSION_START"),
        },
    )
    return not business_actions_allowed_now(business_action_deadline=deadline)


def _operator_stop_cancel_requested() -> bool:
    request_id = str(os.environ.get("ACCOUNT_RUN_REQUEST_ID") or "").strip()
    if not request_id:
        return False
    try:
        from account_run_control import is_account_run_request_cancel_requested

        return bool(is_account_run_request_cancel_requested(request_id))
    except Exception as exc:
        log("warning", "operator_stop_cancel_check_failed", run_request_id=request_id, error=str(exc)[:200])
        return False


def _abort_if_operator_stop_requested(
    *,
    account_id: str | None,
    run_id: str | None,
    phase: str,
) -> int | None:
    if not _operator_stop_cancel_requested():
        return None
    log(
        "info",
        "operator_stop_detected",
        account_id=account_id,
        run_id=run_id,
        phase=phase,
        run_request_id=os.environ.get("ACCOUNT_RUN_REQUEST_ID"),
    )
    return 143


def _is_unfollow_any_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() == UNFOLLOW_MODE_ANY


def _h3_supports_unfollow_mode(mode: str) -> bool:
    return str(mode or "").strip().lower() in H3_SUPPORTED_UNFOLLOW_MODES


def _welcome_session_status_label(
    scan_code: int,
    sender_code: int,
    *,
    sender_blocked: bool,
    sender_status: str,
) -> str:
    if sender_blocked:
        return "failed"
    ss = str(sender_status or "").strip()
    if ss == "partial_success":
        return "partial_success"
    if ss in ("failed", "blocked_disabled"):
        return "failed"
    if ss == "success" and scan_code == 0:
        return "success"
    if scan_code != 0 and sender_code != 0:
        return "failed"
    if scan_code != 0 or sender_code != 0:
        return "partial_success"
    return "success"


def _should_run_follow_after_welcome(
    *,
    welcome_enabled: bool,
    real_send_enabled: bool,
    welcome_phase_executed: bool,
    welcome_exit_code: int,
    scan_summary: dict[str, Any],
    sender_summary: dict[str, Any],
    welcome_session_status: str,
) -> tuple[bool, str]:
    if not welcome_enabled:
        return True, "welcome_disabled_bypass"

    if not real_send_enabled:
        return False, "welcome_real_send_disabled"

    if not welcome_phase_executed:
        return False, "welcome_sender_failed"

    scan_status = str(scan_summary.get("status") or "")
    if scan_status == "failed":
        return False, str(
            scan_summary.get("failure_reason")
            or scan_summary.get("stop_reason")
            or "welcome_scan_failed"
        )

    failure_reason = str(sender_summary.get("failure_reason") or "")
    if failure_reason:
        return False, failure_reason

    jobs_failed = int(sender_summary.get("jobs_failed_count") or 0)
    if jobs_failed > 0:
        return False, "welcome_sender_failed_jobs"

    sender_status = str(sender_summary.get("sender_status") or "")
    if sender_status == "failed":
        return False, "welcome_sender_failed"

    if welcome_session_status == "success":
        return True, "welcome_closed_success"

    if welcome_session_status == "partial_success" and jobs_failed == 0:
        return True, "welcome_closed_with_expected_skips"

    if welcome_session_status == "failed":
        return False, "welcome_sender_failed"

    return False, "welcome_sender_failed"


def _account_session_status(
    *,
    transition_reason: str,
    follow_phase_executed: bool,
    follow_exit_code: int | None,
    welcome_blocked_follow: bool,
    unfollow_only_resume: bool = False,
) -> str:
    if transition_reason == "welcome_real_send_disabled":
        return "failed"
    if welcome_blocked_follow:
        return "failed"
    if unfollow_only_resume:
        return "success"
    if not follow_phase_executed:
        return "failed"
    if follow_exit_code is None:
        return "failed"
    if follow_exit_code in (0, 97, 98):
        return "success"
    return "failed"


def _as_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _setting_source_from_env() -> str:
    if (
        str(os.getenv(FOLLOW_TARGET_MAX_TARGETS_PER_RUN_ENV) or "").strip()
        or str(os.getenv(FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_ENV) or "").strip()
    ):
        return "env"
    return "default"


def _validate_rotation_setting(value: Any, *, field: str, lower: int, upper: int) -> int:
    parsed = _as_optional_int(value)
    if parsed is None or parsed < lower or parsed > upper:
        raise ValueError(f"{field}_out_of_bounds_{lower}_{upper}")
    return parsed


def _resolve_rotation_setting_with_fallback(
    value: Any,
    *,
    field: str,
    lower: int,
    upper: int,
    fallback: int,
    account_id: str,
) -> tuple[int, bool]:
    try:
        return _validate_rotation_setting(value, field=field, lower=lower, upper=upper), False
    except ValueError as exc:
        log(
            "warning",
            "follow_source_rotation_setting_fallback_used",
            account_id=account_id,
            field=field,
            reason=str(exc),
            fallback_value=fallback,
            lower_bound=lower,
            upper_bound=upper,
        )
        return fallback, True


def _resolve_follow_source_rotation_settings(account_id: str, *, strict: bool = False) -> dict[str, Any]:
    max_targets_upper = int(getattr(config, "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN_UPPER_BOUND", 10) or 10)
    max_follows_upper = int(getattr(config, "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN_UPPER_BOUND", 50) or 50)
    fallback = {
        "max_targets_per_run": int(getattr(config, "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN", 3) or 3),
        "max_follows_per_target_per_run": int(getattr(config, "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN", 2) or 2),
        "settings_source": _setting_source_from_env(),
        "bounds": {
            "max_targets_per_run": {"min": 1, "max": max_targets_upper},
            "max_follows_per_target_per_run": {"min": 1, "max": max_follows_upper},
        },
    }
    try:
        row = supabase_client.load_account_follow_source_settings(account_id)
    except Exception as exc:
        log(
            "warning",
            "follow_source_rotation_settings_load_failed",
            account_id=account_id,
            reason=str(exc),
            fallback_source=fallback["settings_source"],
        )
        if strict:
            raise RuntimeError("package_settings_incomplete") from exc
        return fallback
    if not row:
        if strict:
            raise RuntimeError("package_settings_incomplete")
        return fallback
    if strict:
        try:
            return {
                "max_targets_per_run": _validate_rotation_setting(
                    row.get("max_targets_per_run"), field="max_targets_per_run", lower=1, upper=max_targets_upper,
                ),
                "max_follows_per_target_per_run": _validate_rotation_setting(
                    row.get("max_follows_per_target_per_run"),
                    field="max_follows_per_target_per_run",
                    lower=1,
                    upper=max_follows_upper,
                ),
                "settings_source": "account",
                "bounds": fallback["bounds"],
            }
        except ValueError as exc:
            log(
                "error",
                "follow_source_rotation_settings_strict_blocked",
                account_id=account_id,
                reason="package_settings_incomplete",
                validation_error=str(exc),
            )
            raise RuntimeError("package_settings_incomplete") from exc
    max_targets_per_run, max_targets_fallback_used = _resolve_rotation_setting_with_fallback(
        row.get("max_targets_per_run"),
        field="max_targets_per_run",
        lower=1,
        upper=max_targets_upper,
        fallback=int(fallback["max_targets_per_run"]),
        account_id=account_id,
    )
    max_follows_per_target_per_run, max_follows_fallback_used = _resolve_rotation_setting_with_fallback(
        row.get("max_follows_per_target_per_run"),
        field="max_follows_per_target_per_run",
        lower=1,
        upper=max_follows_upper,
        fallback=int(fallback["max_follows_per_target_per_run"]),
        account_id=account_id,
    )
    return {
        "max_targets_per_run": max_targets_per_run,
        "max_follows_per_target_per_run": max_follows_per_target_per_run,
        "settings_source": (
            "account_with_fallback"
            if max_targets_fallback_used or max_follows_fallback_used
            else "account"
        ),
        "bounds": fallback["bounds"],
    }


def _log_follow_source_rotation_contract_if_needed(
    *,
    account_id: str,
    account_username: str,
    run_id: str,
    rotation_settings: dict[str, Any],
    supabase_mode: bool,
) -> bool:
    if not bool(supabase_mode):
        return False
    settings_source = str(rotation_settings.get("settings_source") or "").strip()
    try:
        actual_max_follows = int(rotation_settings.get("max_follows_per_target_per_run") or 0)
    except (TypeError, ValueError):
        actual_max_follows = 0
    try:
        actual_max_targets = int(rotation_settings.get("max_targets_per_run") or 0)
    except (TypeError, ValueError):
        actual_max_targets = 0
    expected_max_follows = int(FOLLOW_SOURCE_ROTATION_CONTRACT_MAX_FOLLOWS_PER_TARGET_PER_RUN)
    expected_max_targets = int(FOLLOW_SOURCE_ROTATION_CONTRACT_MAX_TARGETS_PER_RUN)
    contract_ok = (
        settings_source == "account"
        and actual_max_follows == expected_max_follows
        and actual_max_targets == expected_max_targets
    )
    if contract_ok:
        return False
    log(
        "warning",
        "follow_source_rotation_contract_missing_account_settings",
        account_id=str(account_id or ""),
        account_username=str(account_username or ""),
        run_id=str(run_id or ""),
        expected_max_follows_per_target_per_run=expected_max_follows,
        expected_max_targets_per_run=expected_max_targets,
        actual_settings_source=settings_source,
        actual_max_follows_per_target_per_run=actual_max_follows,
        actual_max_targets_per_run=actual_max_targets,
        repair_table="account_follow_source_settings",
        repair_required=True,
        db_mutation_performed=False,
    )
    return True


def _last_follow_engine_summary(run_followers_list_engine_session: FollowEngineRunner) -> dict[str, Any]:
    raw = getattr(run_followers_list_engine_session, "last_session_summary", None)
    return dict(raw) if isinstance(raw, dict) else {}


def _as_target_id(value: Any) -> str:
    return str(value or "").strip()


def _as_source_profile(value: Any) -> str:
    return str(value or "").strip().lstrip("@").lower()


def _record_follow_target_metric(event: str, **kwargs: Any) -> dict[str, Any]:
    fn = getattr(supabase_client, f"record_follow_source_{event}", None)
    if fn is None:
        return {"ok": False, "error": "metrics_helper_missing"}
    try:
        out = fn(**kwargs)
        return dict(out) if isinstance(out, dict) else {"ok": bool(out)}
    except Exception as exc:
        log(
            "warning",
            "follow_target_metric_persist_failed",
            metrics_event=event,
            account_id=str(kwargs.get("account_id") or ""),
            target_id=str(kwargs.get("target_id") or ""),
            error=str(exc)[:300],
        )
        return {"ok": False, "error": str(exc)}


def _follow_target_key(target: dict[str, Any]) -> str:
    return _as_target_id(target.get("target_id") or target.get("id")) or _as_source_profile(
        target.get("source_profile") or target.get("source_profile_username") or target.get("target_username")
    )


def _rotation_target_from_row(row: dict[str, Any], index: int) -> dict[str, Any] | None:
    source_profile = _as_source_profile(
        row.get("source_profile") or row.get("source_profile_username") or row.get("target_username") or row.get("username")
    )
    if not source_profile:
        return None
    raw = row.get("raw") if isinstance(row.get("raw"), dict) else row
    metadata_safe = raw.get("metadata_safe") if isinstance(raw.get("metadata_safe"), dict) else {}
    return {
        "target_id": _as_target_id(row.get("target_id") or row.get("id")) or None,
        "source_profile": source_profile,
        "target_index": index,
        "selection_source": str(row.get("selection_source") or "ig_targets").strip() or "ig_targets",
        "stable_platform_user_id": str(
            raw.get("stable_platform_user_id")
            or metadata_safe.get("instagram_user_id")
            or metadata_safe.get("external_profile_id")
            or ""
        ).strip() or None,
    }


def _build_follow_rotation_targets(
    *,
    follow_targets: list[dict[str, Any]] | None,
    fallback_source_profile: str,
    fallback_target_id: str | None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    rows = list(follow_targets or [])
    if not rows and _as_source_profile(fallback_source_profile):
        rows = [{
            "id": fallback_target_id,
            "source_profile_username": fallback_source_profile,
            "selection_source": "single_target",
        }]
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        target = _rotation_target_from_row(row, index)
        if not target:
            continue
        key = _follow_target_key(target)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(target)
    return out


def _resolve_max_follow_targets_per_run(total_targets: int, configured: int | None = None) -> int:
    raw = configured
    if raw is None:
        raw = int(getattr(config, "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN", 3) or 3)
    upper = int(getattr(config, "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN_UPPER_BOUND", 10) or 10)
    return max(1, min(int(raw), max(1, int(total_targets or 1)), upper))


def _resolve_max_follows_per_target_per_run(configured: int | None = None) -> int:
    raw = configured
    if raw is None:
        raw = int(getattr(config, "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN", 2) or 2)
    upper = int(getattr(config, "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN_UPPER_BOUND", 50) or 50)
    return max(1, min(int(raw), upper))


def is_follow_target_exhaustion_outcome(
    *,
    exit_code: int | None = None,
    outcome: str | None = None,
    reason: str | None = None,
    summary: dict[str, Any] | None = None,
) -> bool:
    data = dict(summary or {})
    code = exit_code if exit_code is not None else _as_optional_int(data.get("exit_code"))
    if code in FOLLOW_TARGET_EXHAUSTION_EXIT_CODES:
        return True
    text = " ".join(
        str(part or "").strip().lower()
        for part in (
            outcome,
            reason,
            data.get("follow_session_outcome"),
            data.get("follow_stop_reason"),
        )
        if str(part or "").strip()
    )
    # Terminal target exhaustion has priority over successful work already
    # preserved in the same attempt.  Eight valid follows followed by a proved
    # boundary still means this target is exhausted for the current run.
    if any(token in text for token in FOLLOW_TARGET_EXHAUSTION_TOKENS):
        return True
    if any(token in text for token in FOLLOW_TARGET_NON_EXHAUSTION_TOKENS):
        return False
    follows_completed = _as_optional_int(data.get("follows_completed_count"))
    if follows_completed is not None and follows_completed > 0:
        return False
    return False


def is_follow_target_budget_reached(summary: dict[str, Any], target_budget: int) -> bool:
    follows_completed = _as_optional_int(summary.get("follows_completed_count")) or 0
    return follows_completed >= max(1, int(target_budget))


def is_follow_target_safe_partial_rotation(
    *,
    exit_code: int,
    summary: dict[str, Any],
) -> bool:
    """Return whether the current surface already proves a safe CT boundary."""
    reason = str(
        summary.get("follow_stop_reason")
        or summary.get("follow_session_outcome")
        or ""
    ).strip()
    if reason == "see_more_click_exhausted_after_bounded_recovery":
        return bool(
            int(exit_code) == 0
            and summary.get("see_more_status") == "see_more_failed_terminal"
        )
    return bool(
        int(exit_code) == 0
        and reason in FOLLOW_TARGET_SAFE_PARTIAL_ROTATION_REASONS
        and summary.get("target_rotation_safe_after_scroll_failure") is True
        and summary.get("scroll_failure_surface_ambiguous") is not True
    )


def _follow_target_local_failure_contract(
    *,
    exit_code: int,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Separate target-local failure from target/global completion."""

    outcome = str(
        summary.get("target_outcome")
        or summary.get("follow_session_outcome")
        or ""
    ).strip()
    first_reason = str(
        summary.get("first_causal_reason")
        or summary.get("follow_stop_reason")
        or summary.get("target_reason")
        or (f"exit_code_{int(exit_code)}" if int(exit_code) != 0 else "")
    ).strip()
    is_local = bool(
        summary.get("target_local_failure") is True
        or outcome in FOLLOW_TARGET_LOCAL_FAILURE_OUTCOMES
    )
    safe_to_skip = bool(
        is_local
        and summary.get("target_safe_to_skip") is True
        and summary.get("target_completed") is not True
        and int(summary.get("follows_completed_count") or 0) == 0
    )
    return {
        "is_target_local_failure": is_local,
        "target_outcome": outcome or ("target_recovery_failed" if exit_code else ""),
        "target_reason": first_reason or "target_local_outcome_unknown",
        "target_retryable": bool(is_local and summary.get("target_retryable") is True),
        "target_safe_to_skip": safe_to_skip,
        "target_completed": False if is_local else bool(summary.get("target_completed")),
        "first_causal_reason": first_reason or "target_local_outcome_unknown",
        "last_recovery_reason": str(
            summary.get("last_recovery_reason") or first_reason or ""
        ),
    }


def _authoritative_follow_termination_decision(
    *,
    exit_code: int,
    summary: dict[str, Any],
    account_id: str = "",
    request_id: str = "",
    run_id: str = "",
    business_session_id: str = "",
    attempt_id: str = "",
    generation: str = "",
) -> dict[str, Any]:
    """Build the single terminal decision for a durable post-Follow partial.

    Exit 53 is emitted only after the runner has frozen the durable stage
    receipts.  Once that exact contract is accepted, target rotation and the
    legacy zero-mutation classifier are no longer allowed to reinterpret it.
    """

    decision = dict(summary.get("follow_termination_decision") or {})
    # Exit 53 is always runner-authoritative.  Exit 97 is authoritative only
    # when it carries a termination envelope; other existing exit-97 classes
    # (notably scheduled_business_deadline) retain their legacy projection.
    is_authoritative_exit = int(exit_code) == 53 or (
        int(exit_code) == 97 and bool(decision)
    )
    accepted, validation_reason = validate_follow_termination_decision(
        decision,
        expected_exit_code=int(exit_code),
        expected_account_id=account_id,
        expected_request_id=request_id,
        expected_run_id=run_id,
        expected_business_session_id=business_session_id,
        expected_attempt_id=attempt_id,
        expected_generation=generation,
    ) if is_authoritative_exit else (False, "not_applicable")
    return {
        "schema": FOLLOW_TERMINATION_DECISION_SCHEMA,
        "authoritative": bool(is_authoritative_exit),
        "accepted": bool(is_authoritative_exit and accepted),
        "reason": (
            validation_reason
            if is_authoritative_exit and accepted
            else "follow_termination_decision_invalid"
            if is_authoritative_exit
            else "not_applicable"
        ),
        "validation_detail": validation_reason,
        "exit_code": int(exit_code),
        "follow_outcome": decision,
        "rotation_allowed": False if is_authoritative_exit else None,
        "follow_retap_allowed": False if is_authoritative_exit else None,
    }


def _finalize_follow_time_handoff_termination_decision(
    *,
    exit_code: int,
    summary: dict[str, Any],
    final_causal_reason: str,
    follows_completed_count: int,
    target_follow_budget_effective: int | None,
    target_attribution: dict[str, Any],
    account_id: str,
    request_id: str,
    run_id: str,
    business_session_id: str,
    attempt_id: str,
    generation: str,
) -> dict[str, Any]:
    """Finalize the exit-97 envelope after the causal state is known.

    A valid runner-owned envelope is immutable. A missing envelope may be
    constructed only for the exact cooperative Follow-to-Unfollow handoff and
    only when no structured global blocker is present. Invalid non-empty
    envelopes are preserved so the existing validator still fails closed.
    """

    existing = dict(summary.get("follow_termination_decision") or {})
    if existing:
        valid, validation_reason = validate_follow_termination_decision(
            existing,
            expected_exit_code=int(exit_code),
            expected_account_id=account_id,
            expected_request_id=request_id,
            expected_run_id=run_id,
            expected_business_session_id=business_session_id,
            expected_attempt_id=attempt_id,
            expected_generation=generation,
        )
        return {
            "decision": existing,
            "created": False,
            "preserved": bool(valid),
            "validation_reason": validation_reason,
        }

    reason = str(final_causal_reason or "").strip()
    if int(exit_code) != 97 or reason != "follow_to_unfollow_time_handoff":
        return {
            "decision": {},
            "created": False,
            "preserved": False,
            "validation_reason": "not_applicable",
        }

    blockers = _canonical_global_unfollow_handoff_blockers(summary)
    if blockers:
        return {
            "decision": {},
            "created": False,
            "preserved": False,
            "validation_reason": f"global_blocker:{blockers[0]}",
        }

    decision = build_follow_time_handoff_termination_decision(
        follows_completed_count=follows_completed_count,
        target_follow_budget_effective=target_follow_budget_effective,
        target_attribution=target_attribution,
        account_id=account_id,
        request_id=request_id,
        run_id=run_id,
        business_session_id=business_session_id,
        attempt_id=attempt_id,
        generation=generation,
    )
    return {
        "decision": decision,
        "created": True,
        "preserved": False,
        "validation_reason": "follow_time_handoff_decision_created",
    }


def _finalize_late_cooperative_follow_handoff_summary(
    *,
    exit_code: int,
    summary: dict[str, Any],
    cooperative_reason: str,
    account_id: str,
    request_id: str,
    run_id: str,
    business_session_id: str,
    attempt_id: str,
    generation: str,
) -> dict[str, Any]:
    """Apply a late cooperative reason before the authoritative validation."""

    reason = str(cooperative_reason or "").strip()
    if reason != "follow_to_unfollow_time_handoff":
        return {
            "created": False,
            "preserved": False,
            "accepted": False,
            "validation_reason": "not_applicable",
        }

    summary["follow_session_outcome"] = "partial_resumable"
    summary["follow_stop_reason"] = reason
    finalized = _finalize_follow_time_handoff_termination_decision(
        exit_code=exit_code,
        summary=summary,
        final_causal_reason=reason,
        follows_completed_count=int(
            summary.get("global_follows_completed")
            or summary.get("follows_completed_count")
            or 0
        ),
        target_follow_budget_effective=_as_optional_int(
            summary.get("global_follows_goal_effective")
        ),
        target_attribution={
            "target_id": str(summary.get("target_id") or ""),
            "source_profile_username": str(
                summary.get("source_profile_username") or ""
            ),
        },
        account_id=account_id,
        request_id=request_id,
        run_id=run_id,
        business_session_id=business_session_id,
        attempt_id=attempt_id,
        generation=generation,
    )
    if finalized["decision"]:
        summary["follow_termination_decision"] = dict(finalized["decision"])
    authoritative = _authoritative_follow_termination_decision(
        exit_code=exit_code,
        summary=summary,
        account_id=account_id,
        request_id=request_id,
        run_id=run_id,
        business_session_id=business_session_id,
        attempt_id=attempt_id,
        generation=generation,
    )
    if authoritative["accepted"]:
        summary["follow_outcome"] = dict(authoritative["follow_outcome"])
    return {
        "created": bool(finalized["created"]),
        "preserved": bool(finalized["preserved"]),
        "accepted": bool(authoritative["accepted"]),
        "validation_reason": str(authoritative["validation_detail"]),
    }


def _follow_target_rotation_contract(
    summary: dict[str, Any],
    *,
    reason: str,
) -> dict[str, Any]:
    """Fail closed while the current CT still owns an unfinished See More."""
    see_more_status = str(summary.get("see_more_status") or "not_seen")
    allowed = see_more_status not in SEE_MORE_ROTATION_BLOCKING_STATUSES
    return {
        "allowed": bool(allowed),
        "reason": (
            str(reason or "")
            if allowed
            else "see_more_pending_rotation_forbidden"
        ),
        "see_more_status": see_more_status,
    }


def _follow_target_ids(targets: list[dict[str, Any]]) -> list[str]:
    return [
        target_id
        for target in targets
        if (target_id := (_as_target_id(target.get("target_id")) or _as_source_profile(target.get("source_profile"))))
    ]


def _authorized_resume_follow_quota(
    policy: dict[str, Any] | None,
) -> int | None:
    """Return the immutable Follow allowance carried by a validated resume."""
    if not isinstance(policy, dict):
        return None
    phases = policy.get("phases_to_run")
    if not isinstance(phases, dict) or phases.get("follow") is not True:
        return None
    quota = policy.get("quota_remaining")
    if not isinstance(quota, dict):
        return None
    try:
        value = int(quota.get("follow"))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _follow60_ordering_v2_runtime_control_carrier(
    follow60_canary_control: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Carry only the optional V2 runtime control through mainline wiring.

    Ordering V2 is not a legacy Follow60 canary session.  Its runtime binding
    is nested in the historical control carrier, so mainline must preserve
    that single nested field without enabling or leaking any other canary
    state into the V1 engine.
    """

    if not isinstance(follow60_canary_control, dict):
        return None
    raw = follow60_canary_control.get("ordering_v2_behavioral_canary_v1")
    if not isinstance(raw, dict) or not raw:
        return None
    return {"ordering_v2_behavioral_canary_v1": dict(raw)}


def _run_follow_target_rotation(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    tenant_id: str | None = None,
    target_availability_scope_rejection_reason: str | None = None,
    follow_targets: list[dict[str, Any]],
    run_followers_list_engine_session: FollowEngineRunner,
    supabase_mode: bool,
    warm_session_used: bool,
    force_stop_used: bool,
    max_targets_per_run: int | None = None,
    max_follows_per_target_per_run: int | None = None,
    authorized_follow_quota: int | None = None,
    fast_rotate_to_next_target_from_followers: FastRotationRunner | None = None,
    run_request_id: str | None = None,
    follow60_canary_active: bool = False,
    follow60_canary_control: dict[str, Any] | None = None,
    follow60_attempt_id: int = 1,
    business_session_id: str | None = None,
    follow60_mainline_active: bool = False,
    follow60_business_session_binding: dict[str, Any] | None = None,
    target_followers_resume_source_request_id: str | None = None,
    auto_restart_resume_policy: dict[str, Any] | None = None,
    worker_runtime_identity: WorkerRuntimeIdentity | None = None,
    account_session_snapshot: AccountSessionCPlusSnapshot | None = None,
    verified_current_account_username: str | None = None,
) -> dict[str, Any]:
    total_targets = len(follow_targets)
    max_targets = _resolve_max_follow_targets_per_run(total_targets, max_targets_per_run)
    max_follows_per_target = _resolve_max_follows_per_target_per_run(max_follows_per_target_per_run)
    bounded_targets = follow_targets[:max_targets]
    exhausted_keys: set[str] = set()
    budget_reached_keys: set[str] = set()
    attempt_excluded_keys: set[str] = set()
    exhausted_targets: list[dict[str, Any]] = []
    partial_resumable_targets: list[dict[str, Any]] = []
    target_local_failures: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    global_follows_completed = 0
    global_follow_goal = (
        max(1, int(authorized_follow_quota))
        if authorized_follow_quota is not None and int(authorized_follow_quota) > 0
        else None
    )
    final_exit_code = 1
    final_summary: dict[str, Any] = {}
    final_reason = "no_follow_targets"
    final_target: dict[str, Any] | None = None
    prevalidated_followers_target_key: str | None = None
    prevalidated_followers_meta: dict[str, Any] = {}
    authoritative_termination_consumed = False
    authoritative_termination_invalid = False
    t0 = time.perf_counter()

    mainline_session_binding: dict[str, Any] = {}
    if follow60_mainline_active:
        mainline_session_binding, binding_reason = validate_business_session_binding(
            follow60_business_session_binding,
            account_id=account_id,
            request_id=str(run_request_id or ""),
            run_id=str(run_id or ""),
            attempt_id=int(follow60_attempt_id or 0),
            worker_sha=str(os.environ.get("WORKER_GIT_SHA") or ""),
            business_session_id=str(business_session_id or ""),
        )
        if mainline_session_binding is None:
            log(
                "error",
                "follow60_business_session_binding_rejected",
                account_id=account_id,
                run_id=run_id,
                request_id=run_request_id,
                reason=binding_reason,
                boundary="account_session_to_target_rotation",
                device_actions_blocked=True,
            )
            return {
                "exit_code": 96,
                "reason": binding_reason,
                "summary": {
                    "exit_code": 96,
                    "follow_session_outcome": "business_session_binding_rejected",
                    "follow_stop_reason": binding_reason,
                    "follows_completed_count": 0,
                    "follow_processed_count": 0,
                },
                "attempts": [],
                "exhausted_targets": [],
            }

    log(
        "info",
        "follow_target_rotation_started",
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        total_targets=total_targets,
        max_targets_per_run=max_targets,
        max_follows_per_target_per_run=max_follows_per_target,
        authorized_follow_quota=global_follow_goal,
    )
    if global_follow_goal is not None:
        log(
            "info",
            "auto_restart_follow_quota_hard_bound_applied",
            account_id=account_id,
            run_id=run_id,
            authorized_follow_quota=global_follow_goal,
            source="validated_resume_policy_quota_remaining",
        )

    for attempt_index, target in enumerate(bounded_targets):
        target_key = _follow_target_key(target)
        if (
            not target_key
            or target_key in exhausted_keys
            or target_key in budget_reached_keys
            or target_key in attempt_excluded_keys
        ):
            continue
        global_remaining = (
            max(0, global_follow_goal - global_follows_completed)
            if global_follow_goal is not None
            else max_follows_per_target
        )
        if global_remaining <= 0:
            target_id = _as_target_id(target.get("target_id")) or None
            source_profile = _as_source_profile(target.get("source_profile"))
            target_index = int(target.get("target_index") or attempt_index)
            log(
                "info",
                "target_rotation_stopped_global_cap",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                current_count=global_follows_completed,
                cap=global_follow_goal,
                follows_done=global_follows_completed,
                stop_reason="global_follow_cap_reached",
                candidates_not_scanned_due_to_cap=True,
            )
            log(
                "info",
                "target_rotation_decision",
                from_target=source_profile,
                to_target="",
                reason="global_follow_cap_reached",
                allowed=False,
                see_more_status="not_applicable_phase_complete",
                global_follows_done=global_follows_completed,
                global_follow_cap=global_follow_goal,
            )
            log(
                "info",
                "run_follow_phase_completed_due_to_cap",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                follows_done=global_follows_completed,
                cap=global_follow_goal,
                stop_reason="global_follow_cap_reached",
                candidates_not_scanned_due_to_cap=True,
            )
            final_exit_code = 0
            final_reason = "global_follow_cap_reached"
            final_summary.update(
                {
                    "exit_code": 0,
                    "follow_session_outcome": "global_follow_cap_reached",
                    "follow_stop_reason": "global_follow_cap_reached",
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "current_target": source_profile,
                    "candidates_not_scanned_due_to_cap": True,
                    "rotation_attempts": attempts,
                }
            )
            final_target = target
            break
        target_budget = min(max_follows_per_target, global_remaining)
        target_id = _as_target_id(target.get("target_id")) or None
        source_profile = _as_source_profile(target.get("source_profile"))
        target_index = int(target.get("target_index") or attempt_index)
        stable_platform_user_id = str(target.get("stable_platform_user_id") or "").strip() or None
        t_target_selected = time.perf_counter()
        log(
            "info",
            "follow_target_selected",
            account_id=account_id,
            account_username=account_username,
            run_id=run_id,
            target_id=target_id,
            source_profile=source_profile,
            target_index=target_index,
            total_targets=total_targets,
            max_targets_per_run=max_targets,
            target_budget=target_budget,
            global_follow_remaining=global_remaining,
            selection_source=str(target.get("selection_source") or ""),
        )
        _startup_timing_log(
            "startup_timing_target_selection_completed",
            t_target_selected,
            phase="target_settings",
            substep="rotation_target_selected",
            source="follow_target_rotation",
            cache_hit=False,
            reused_signal=True,
            duplicate_detected=True,
            account_id=account_id,
            run_id=run_id,
            target_index=target_index,
            total_targets=total_targets,
            selection_source=str(target.get("selection_source") or ""),
        )
        log(
            "info",
            "target_scan_started",
            target_username=source_profile,
            target_index=target_index,
            max_targets_per_run=max_targets,
            account_id=account_id,
            run_id=run_id,
            target_id=target_id,
        )
        if supabase_mode:
            _record_follow_target_metric(
                "target_selected",
                account_id=account_id,
                target_id=target_id,
                source_profile=source_profile,
                run_id=run_id,
            )
        start_from_current_followers_list = (
            bool(prevalidated_followers_target_key)
            and target_key == prevalidated_followers_target_key
        )
        call_kwargs: dict[str, Any] = {
            "source_profile_username": source_profile,
            "target_id": target_id,
            "account_id": account_id,
            "run_id": str(run_id or ""),
            "supabase_mode": supabase_mode,
            "warm_session_used": warm_session_used,
            "force_stop_used": force_stop_used,
            "target_follow_budget": target_budget,
            "session_global_follow_cap": global_follow_goal,
            # Checkpoint provenance and Follow persistence have independent
            # safety contracts; never populate the engine's run_request_id
            # implicitly from this CT Resume channel.
            "target_followers_resume_source_request_id": str(
                target_followers_resume_source_request_id or ""
            )
            or None,
            "auto_restart_resume_policy": (
                dict(auto_restart_resume_policy)
                if isinstance(auto_restart_resume_policy, dict)
                else None
            ),
            "worker_runtime_identity": worker_runtime_identity,
            "account_session_snapshot": account_session_snapshot,
        }
        if verified_current_account_username is not None:
            call_kwargs["verified_current_account_username"] = verified_current_account_username
        if follow60_canary_active:
            call_kwargs.update(
                {
                    "run_request_id": str(run_request_id or "") or None,
                    "follow60_canary_active": True,
                    "follow60_canary_control": dict(follow60_canary_control or {}),
                    "follow60_attempt_id": int(follow60_attempt_id or 1),
                    "business_session_id": str(business_session_id or "") or None,
                }
            )
        elif follow60_mainline_active:
            call_kwargs.update(
                {
                    "run_request_id": str(run_request_id or "") or None,
                    "follow60_mainline_active": True,
                    "follow60_business_session_binding": dict(
                        mainline_session_binding
                    ),
                    "follow60_attempt_id": int(follow60_attempt_id or 1),
                    "business_session_id": str(
                        mainline_session_binding.get("business_session_id") or ""
                    )
                    or None,
                }
            )
            ordering_v2_control_carrier = (
                _follow60_ordering_v2_runtime_control_carrier(
                    follow60_canary_control
                )
            )
            if ordering_v2_control_carrier is not None:
                call_kwargs["follow60_canary_control"] = (
                    ordering_v2_control_carrier
                )
        if start_from_current_followers_list:
            call_kwargs["start_from_current_followers_list"] = True
            call_kwargs["prevalidated_followers_list_meta"] = dict(prevalidated_followers_meta)
            prevalidated_followers_target_key = None
            prevalidated_followers_meta = {}
        _observe_target_availability(
            "loaded",
            tenant_id=str(tenant_id or ""),
            account_id=account_id,
            target_id=str(target_id or ""),
            username=source_profile,
            run_id=run_id,
            target_index=target_index,
            stable_platform_user_id=stable_platform_user_id,
            scope_rejection_reason=target_availability_scope_rejection_reason,
        )
        follow_t0 = time.perf_counter()
        try:
            exit_code = int(run_followers_list_engine_session(d, **call_kwargs))
        except Exception as exc:
            # Preserve this exception/traceback; only attach its terminal scope.
            try:
                from terminal_summary_projection import project_terminal_summary
                terminal = getattr(exc, "summary", None)
                terminal = dict(terminal) if isinstance(terminal, dict) else {"root_failure_code": "worker_exit_nonzero"}
                exc.summary = project_terminal_summary({
                    **terminal, "account_id": account_id, "run_id": run_id,
                    "follow_quota_target": (global_follow_goal if global_follow_goal is not None
                                            else terminal.get("follow_quota_target")),
                })
            except Exception as projection_exc:
                log("error", "rotation_exception_projection_failed",
                    run_id=run_id, error_type=type(projection_exc).__name__)
            raise
        follow_total_ms = round((time.perf_counter() - follow_t0) * 1000.0, 2)
        summary = _last_follow_engine_summary(run_followers_list_engine_session)
        summary.update(
            {
                "target_id": target_id or "",
                "source_profile_username": source_profile,
                "target_index": target_index,
                "total_targets": total_targets,
                "max_targets_per_run": max_targets,
                "target_budget": target_budget,
                "exit_code": exit_code,
            }
        )
        predecision_reason = str(
            summary.get("follow_stop_reason")
            or summary.get("follow_session_outcome")
            or ""
        )
        prospective_completed = global_follows_completed + (
            _as_optional_int(summary.get("follows_completed_count")) or 0
        )
        finalized_handoff = _finalize_follow_time_handoff_termination_decision(
            exit_code=exit_code,
            summary=summary,
            final_causal_reason=predecision_reason,
            follows_completed_count=prospective_completed,
            target_follow_budget_effective=global_follow_goal,
            target_attribution={
                "target_id": target_id or "",
                "source_profile_username": source_profile,
            },
            account_id=account_id,
            request_id=str(run_request_id or ""),
            run_id=str(run_id or ""),
            business_session_id=str(business_session_id or ""),
            attempt_id=str(follow60_attempt_id or 1),
            generation=str(follow60_attempt_id or 1),
        )
        if finalized_handoff["decision"]:
            summary["follow_termination_decision"] = dict(
                finalized_handoff["decision"]
            )
        termination_decision = _authoritative_follow_termination_decision(
            exit_code=exit_code,
            summary=summary,
            account_id=account_id,
            request_id=str(run_request_id or ""),
            run_id=str(run_id or ""),
            business_session_id=str(business_session_id or ""),
            attempt_id=str(follow60_attempt_id or 1),
            generation=str(follow60_attempt_id or 1),
        )
        if termination_decision["accepted"]:
            target_local_contract = {
                "is_target_local_failure": False,
                "target_outcome": "target_local_follow_durable_post_follow_pending",
                "target_reason": str(termination_decision["reason"]),
                "target_retryable": True,
                "target_safe_to_skip": False,
                "target_completed": False,
                "first_causal_reason": str(
                    summary.get("first_causal_reason")
                    or summary.get("follow_stop_reason")
                    or "follow60_candidate_local_post_follow_recovery_required"
                ),
                "last_recovery_reason": str(
                    summary.get("last_recovery_reason")
                    or summary.get("first_causal_reason")
                    or summary.get("follow_stop_reason")
                    or ""
                ),
            }
        elif not termination_decision["authoritative"]:
            target_local_contract = _follow_target_local_failure_contract(
                exit_code=exit_code,
                summary=summary,
            )
            if target_local_contract["is_target_local_failure"]:
                summary.update(target_local_contract)
        else:
            target_local_contract = {
                "is_target_local_failure": False,
                "target_outcome": "follow_termination_decision_invalid",
                "target_reason": "follow_termination_decision_invalid",
                "target_retryable": False,
                "target_safe_to_skip": False,
                "target_completed": False,
                "first_causal_reason": "follow_termination_decision_invalid",
                "last_recovery_reason": str(
                    termination_decision.get("validation_detail") or ""
                ),
            }
        _observe_target_availability(
            "summary",
            tenant_id=str(tenant_id or ""),
            account_id=account_id,
            target_id=str(target_id or ""),
            username=source_profile,
            run_id=run_id,
            target_index=target_index,
            stable_platform_user_id=stable_platform_user_id,
            summary=summary,
            scope_rejection_reason=target_availability_scope_rejection_reason,
        )
        target_follows_completed = _as_optional_int(summary.get("follows_completed_count")) or 0
        global_follows_completed += target_follows_completed
        summary_reason = str(summary.get("follow_stop_reason") or summary.get("follow_session_outcome") or "")
        if summary_reason == "global_follow_cap_reached":
            summary_global_completed = (
                _as_optional_int(summary.get("global_follows_completed"))
                or _as_optional_int(summary.get("follows_done"))
                or _as_optional_int(summary.get("current_count"))
            )
            if summary_global_completed is not None:
                global_follows_completed = max(global_follows_completed, summary_global_completed)
        summary_global_goal = _as_optional_int(summary.get("global_follows_goal_effective"))
        if summary_global_goal is not None:
            global_follow_goal = (
                min(global_follow_goal, summary_global_goal)
                if global_follow_goal is not None
                else summary_global_goal
            )
        attempts.append(
            {
                "target_id": target_id,
                "source_profile": source_profile,
                "target_index": target_index,
                "exit_code": exit_code,
                "follow_session_outcome": summary.get("follow_session_outcome"),
                "follow_stop_reason": summary.get("follow_stop_reason"),
                "follows_completed_count": target_follows_completed,
                "target_budget": target_budget,
                "global_follows_completed": global_follows_completed,
                "target_outcome": target_local_contract["target_outcome"],
                "target_retryable": target_local_contract["target_retryable"],
                "target_safe_to_skip": target_local_contract["target_safe_to_skip"],
                "first_causal_reason": target_local_contract["first_causal_reason"],
            }
        )
        final_exit_code = exit_code
        final_summary = summary
        final_target = target
        log(
            "info",
            "account_session_follow_phase_completed",
            account_id=account_id,
            run_id=run_id,
            follow_engine_exit_code=exit_code,
            target_id=target_id,
            source_profile=source_profile,
            target_index=target_index,
            total_targets=total_targets,
            follows_completed_count=target_follows_completed,
            follow_processed_count=summary.get("follow_processed_count"),
            follow_session_outcome=summary.get("follow_session_outcome"),
            follow_stop_reason=summary.get("follow_stop_reason"),
            target_budget=target_budget,
            global_follows_completed=global_follows_completed,
            global_follow_goal=global_follow_goal,
            follow_total_ms=follow_total_ms,
        )
        log(
            "info",
            "target_scan_completed",
            target_username=source_profile,
            duration_ms=follow_total_ms,
            candidates_seen=summary.get("candidates_seen_count"),
            candidates_opened=summary.get("candidates_opened_count"),
            candidates_rejected=summary.get("candidates_rejected_count"),
            follows_sent=target_follows_completed,
            stop_reason=summary_reason,
            target_index=target_index,
            max_targets_per_run=max_targets,
        )
        if termination_decision["accepted"]:
            authoritative_termination_consumed = True
            accepted_exit_code = int(termination_decision.get("exit_code") or exit_code)
            accepted_outcome = dict(termination_decision["follow_outcome"])
            final_reason = str(
                accepted_outcome.get("first_causal_reason")
                or summary.get("first_causal_reason")
                or summary.get("follow_stop_reason")
                or (
                    "follow_to_unfollow_time_handoff"
                    if accepted_exit_code == 97
                    else "follow60_candidate_local_post_follow_recovery_required"
                )
            )
            final_exit_code = accepted_exit_code
            final_summary.update(
                {
                    "exit_code": accepted_exit_code,
                    "follow_session_outcome": "partial_resumable",
                    "follow_stop_reason": final_reason,
                    "first_causal_reason": final_reason,
                    "phase_status": str(
                        termination_decision["follow_outcome"].get(
                            "phase_status"
                        )
                        or "partial_resumable"
                    ),
                    "scope": str(
                        termination_decision["follow_outcome"].get("scope")
                        or "follow_phase"
                    ),
                    "safe_boundary": bool(
                        termination_decision["follow_outcome"].get(
                            "safe_boundary"
                        )
                    ),
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "target_rotation_allowed": False,
                    "no_next_candidate": True,
                    "safe_next_step": "handoff_to_unfollow",
                    "follow_retap_allowed": False,
                    "follow_termination_decision": dict(accepted_outcome),
                    "follow_outcome": dict(accepted_outcome),
                    "authoritative_follow_termination_decision": dict(
                        termination_decision
                    ),
                }
            )
            attempts[-1]["follow_outcome"] = dict(
                termination_decision["follow_outcome"]
            )
            attempts[-1]["authoritative_follow_termination_decision"] = dict(
                termination_decision
            )
            log(
                "info",
                "follow_termination_decision_consumed",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                exit_code=accepted_exit_code,
                follows_completed_count=global_follows_completed,
                decision_schema=termination_decision["schema"],
                decision_reason=termination_decision["reason"],
                target_rotation_allowed=False,
                follow_retap_allowed=False,
                safe_next_step="handoff_to_unfollow",
            )
            break
        if termination_decision["authoritative"]:
            authoritative_termination_invalid = True
            final_reason = "follow_termination_decision_invalid"
            final_exit_code = 96
            final_summary.update(
                {
                    "exit_code": 96,
                    "follow_session_outcome": "blocked_critical",
                    "follow_stop_reason": final_reason,
                    "first_causal_reason": final_reason,
                    "phase_status": "blocked_critical",
                    "scope": "account_session",
                    "safe_boundary": False,
                    "safe_next_step": "manual_review",
                    "target_rotation_allowed": False,
                    "no_next_candidate": True,
                    "follow_retap_allowed": False,
                    "no_new_follow_until_recovered": True,
                    "authoritative_follow_termination_decision": dict(
                        termination_decision
                    ),
                    "follow_outcome": {
                        "phase_status": "blocked_critical",
                        "scope": "account_session",
                        "stable_reason": final_reason,
                        "safe_boundary": False,
                        "safe_next_step": "manual_review",
                    },
                }
            )
            log(
                "error",
                "follow_termination_decision_invalid",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                runner_exit_code=exit_code,
                validation_detail=termination_decision.get(
                    "validation_detail"
                ),
                target_rotation_allowed=False,
                follow_retap_allowed=False,
            )
            break
        exhausted = is_follow_target_exhaustion_outcome(
            exit_code=exit_code,
            outcome=str(summary.get("follow_session_outcome") or ""),
            reason=str(summary.get("follow_stop_reason") or ""),
            summary=summary,
        )
        global_cap_reached = (
            global_follow_goal is not None
            and global_follows_completed >= global_follow_goal
        )
        budget_reached = is_follow_target_budget_reached(summary, target_budget)
        remaining_after_current = [
            candidate
            for candidate in follow_targets[attempt_index + 1 :]
            if _follow_target_key(candidate) not in exhausted_keys
            and _follow_target_key(candidate) not in budget_reached_keys
        ]
        merge_follow_outcome(
            summary,
            stable_reason=summary_reason or str(summary.get("follow_session_outcome") or ""),
            verified_actions=global_follows_completed,
            target_actions=global_follow_goal,
            current_target_id=target_id or source_profile,
            remaining_target_ids=_follow_target_ids(remaining_after_current),
            current_ct_exhausted=exhausted,
            target_budget_reached=budget_reached,
            safe_boundary=is_follow_target_safe_partial_rotation(
                exit_code=exit_code,
                summary=summary,
            ),
            extra_diagnostics=summary,
        )
        attempts[-1]["follow_outcome"] = dict(summary.get("follow_outcome") or {})
        if summary_reason in {
            "evaluation_barrier_reached",
            "follow60_evaluation_barrier_reached",
        }:
            final_reason = "follow60_evaluation_barrier_reached"
            final_exit_code = 0
            final_summary.update(
                {
                    "exit_code": 0,
                    "follow_session_outcome": "evaluation_barrier_reached",
                    "follow_stop_reason": final_reason,
                    "follow60_evaluation_terminal_status": (
                        "completed_waiting_operator_evaluation"
                    ),
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "current_target": source_profile,
                    "rotation_attempts": attempts,
                    "target_rotation_allowed": False,
                    "no_next_candidate": True,
                }
            )
            log(
                "info",
                "follow60_evaluation_barrier_rotation_blocked",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                completed_new_cycles=summary.get("follows_completed_count"),
                terminal_status="completed_waiting_operator_evaluation",
                no_next_candidate=True,
                no_next_target=True,
            )
            break
        if summary_reason == "global_follow_cap_reached":
            final_reason = "global_follow_cap_reached"
            final_exit_code = 0
            final_summary.update(
                {
                    "exit_code": 0,
                    "follow_session_outcome": "global_follow_cap_reached",
                    "follow_stop_reason": "global_follow_cap_reached",
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "current_target": source_profile,
                    "candidates_not_scanned_due_to_cap": True,
                    "rotation_attempts": attempts,
                }
            )
            log(
                "info",
                "target_rotation_stopped_global_cap",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                current_count=global_follows_completed,
                cap=global_follow_goal,
                follows_done=global_follows_completed,
                stop_reason="global_follow_cap_reached",
                candidates_not_scanned_due_to_cap=True,
            )
            log(
                "info",
                "target_rotation_decision",
                from_target=source_profile,
                to_target="",
                reason="global_follow_cap_reached",
                allowed=False,
                see_more_status=str(summary.get("see_more_status") or "not_seen"),
                global_follows_done=global_follows_completed,
                global_follow_cap=global_follow_goal,
            )
            log(
                "info",
                "run_follow_phase_completed_due_to_cap",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                follows_done=global_follows_completed,
                cap=global_follow_goal,
                stop_reason="global_follow_cap_reached",
                candidates_not_scanned_due_to_cap=True,
            )
            break
        if summary_reason in {
            "follow_to_unfollow_time_handoff",
            "scheduled_business_deadline",
        }:
            final_reason = summary_reason
            final_exit_code = 97
            final_summary.update(
                {
                    "exit_code": 97,
                    "follow_session_outcome": "partial_resumable",
                    "follow_stop_reason": summary_reason,
                    "first_causal_reason": summary_reason,
                    "session_termination_class": (
                        "phase_handoff_safe_pause"
                        if summary_reason == "follow_to_unfollow_time_handoff"
                        else "scheduled_safe_stop"
                    ),
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "follow_remaining_preserved": True,
                    "target_rotation_allowed": False,
                    "safe_next_step": (
                        "handoff_to_unfollow"
                        if summary_reason == "follow_to_unfollow_time_handoff"
                        else "end_business_session"
                    ),
                }
            )
            merge_follow_outcome(
                final_summary,
                stable_reason=summary_reason,
                verified_actions=global_follows_completed,
                target_actions=global_follow_goal,
                current_target_id=target_id or source_profile,
                remaining_target_ids=_follow_target_ids(remaining_after_current),
                safe_boundary=True,
            )
            break
        if budget_reached and not exhausted:
            budget_reached_keys.add(target_key)
            log(
                "info",
                "follow_target_budget_reached",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                target_index=target_index,
                total_targets=total_targets,
                target_follows_completed=target_follows_completed,
                target_budget=target_budget,
                global_follow_remaining=max(0, (global_follow_goal or global_follows_completed) - global_follows_completed),
                reason="target_budget_reached",
            )
            if supabase_mode:
                _record_follow_target_metric(
                    "target_budget_reached",
                    account_id=account_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    run_id=run_id,
                    target_follows_completed=target_follows_completed,
                    target_budget=target_budget,
                )
            if global_cap_reached:
                final_reason = "global_follow_cap_reached"
                final_exit_code = 0
                final_summary.update(
                    {
                        "exit_code": 0,
                        "follow_session_outcome": "global_follow_cap_reached",
                        "follow_stop_reason": "global_follow_cap_reached",
                        "global_follows_completed": global_follows_completed,
                        "global_follows_goal_effective": global_follow_goal,
                        "current_target": source_profile,
                        "candidates_not_scanned_due_to_cap": True,
                        "rotation_attempts": attempts,
                    }
                )
                log(
                    "info",
                    "target_rotation_stopped_global_cap",
                    account_id=account_id,
                    run_id=run_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    target_index=target_index,
                    current_count=global_follows_completed,
                    cap=global_follow_goal,
                    follows_done=global_follows_completed,
                    stop_reason="global_follow_cap_reached",
                    candidates_not_scanned_due_to_cap=True,
                )
                log(
                    "info",
                    "target_rotation_decision",
                    from_target=source_profile,
                    to_target="",
                    reason="global_follow_cap_reached",
                    allowed=False,
                    see_more_status=str(summary.get("see_more_status") or "not_seen"),
                    global_follows_done=global_follows_completed,
                    global_follow_cap=global_follow_goal,
                )
                log(
                    "info",
                    "run_follow_phase_completed_due_to_cap",
                    account_id=account_id,
                    run_id=run_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    target_index=target_index,
                    follows_done=global_follows_completed,
                    cap=global_follow_goal,
                    stop_reason="global_follow_cap_reached",
                    candidates_not_scanned_due_to_cap=True,
                )
                break
            remaining_budget_targets = [
                candidate
                for candidate in bounded_targets[attempt_index + 1 :]
                if _follow_target_key(candidate) not in exhausted_keys
                and _follow_target_key(candidate) not in budget_reached_keys
            ]
            if remaining_budget_targets:
                next_target = remaining_budget_targets[0]
                next_target_id = _as_target_id(next_target.get("target_id")) or None
                next_source_profile = _as_source_profile(next_target.get("source_profile"))
                next_target_index = int(next_target.get("target_index") or 0)
                rotation_payload = {
                    "account_id": account_id,
                    "run_id": run_id,
                    "from_source_target": source_profile,
                    "to_source_target": next_source_profile,
                    "target_id": target_id,
                    "next_target_id": next_target_id,
                    "target_index": target_index,
                    "next_target_index": next_target_index,
                    "total_targets": total_targets,
                    "reason": "target_budget_reached",
                    "target_follows_sent_this_run": target_follows_completed,
                    "max_follows_per_target_per_run": target_budget,
                    "total_follows_this_run": global_follows_completed,
                    "effective_follow_cap": global_follow_goal,
                }
                rotation_decision = _follow_target_rotation_contract(
                    summary,
                    reason="target_budget_reached",
                )
                log(
                    "info",
                    "target_rotation_decision",
                    from_target=source_profile,
                    to_target=next_source_profile,
                    **rotation_decision,
                    global_follows_done=global_follows_completed,
                    global_follow_cap=global_follow_goal,
                )
                if not rotation_decision["allowed"]:
                    final_reason = str(rotation_decision["reason"])
                    final_summary.update(
                        {
                            "follow_session_outcome": "partial_resumable",
                            "follow_stop_reason": final_reason,
                            "see_more_status": rotation_decision["see_more_status"],
                            "target_rotation_allowed": False,
                        }
                    )
                    merge_follow_outcome(
                        final_summary,
                        stable_reason=final_reason,
                        verified_actions=global_follows_completed,
                        target_actions=global_follow_goal,
                        current_target_id=target_id or source_profile,
                        remaining_target_ids=_follow_target_ids(remaining_budget_targets),
                        safe_boundary=False,
                    )
                    break
                log("info", "follow_target_rotation_requested", **rotation_payload)
                fast_rotation_result: dict[str, Any] | None = None
                if fast_rotate_to_next_target_from_followers is not None:
                    fast_rotation_result = fast_rotate_to_next_target_from_followers(
                        d,
                        account_id=account_id,
                        run_id=run_id,
                        from_source_target=source_profile,
                        to_source_target=next_source_profile,
                    )
                    if bool((fast_rotation_result or {}).get("ok")):
                        prevalidated_followers_target_key = _follow_target_key(next_target)
                        prevalidated_followers_meta = {
                            "fast_target_rotation": fast_rotation_result,
                            "fast_target_rotation_prevalidated": True,
                        }
                    else:
                        fallback_payload = {
                            **rotation_payload,
                            "reason": str((fast_rotation_result or {}).get("reason") or "fast_target_rotation_failed"),
                            "step": str(
                                ((fast_rotation_result or {}).get("steps_completed") or [""])[-1]
                                if (fast_rotation_result or {}).get("steps_completed")
                                else "fast_rotation"
                            ),
                            "elapsed_ms": int((fast_rotation_result or {}).get("elapsed_ms") or 0),
                        }
                        log(
                            "warning",
                            "follow_target_fast_rotation_fallback_standard",
                            **fallback_payload,
                        )
                log(
                    "info",
                    "follow_target_switched",
                    account_id=account_id,
                    run_id=run_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    next_target_id=next_target_id,
                    next_source_profile=next_source_profile,
                    target_index=target_index,
                    next_target_index=next_target_index,
                    total_targets=total_targets,
                    reason="target_budget_reached",
                )
                log(
                    "info",
                    "follow_target_rotation_completed",
                    **rotation_payload,
                    fast_rotation_ok=bool((fast_rotation_result or {}).get("ok")) if fast_rotation_result is not None else None,
                    fast_rotation_reason=str((fast_rotation_result or {}).get("reason") or "") if fast_rotation_result is not None else "",
                )
                continue
            final_reason = "target_budget_reached"
            final_exit_code = 0
            final_summary.update(
                {
                    "exit_code": 0,
                    "follow_session_outcome": "target_budget_reached",
                    "follow_stop_reason": "target_budget_reached",
                    "global_follows_completed": global_follows_completed,
                    "global_follows_goal_effective": global_follow_goal,
                    "rotation_attempts": attempts,
                }
            )
            break
        if not exhausted:
            if target_local_contract["is_target_local_failure"]:
                first_causal_reason = str(
                    target_local_contract["first_causal_reason"]
                    or "target_local_outcome_unknown"
                )
                target_outcome = str(
                    target_local_contract["target_outcome"]
                    or "target_recovery_failed"
                )
                safe_to_skip = bool(target_local_contract["target_safe_to_skip"])
                retryable = bool(target_local_contract["target_retryable"])
                attempt_excluded_keys.add(target_key)
                local_failure = {
                    "target_id": target_id,
                    "source_profile": source_profile,
                    "target_index": target_index,
                    "target_outcome": target_outcome,
                    "target_reason": first_causal_reason,
                    "target_retryable": retryable,
                    "target_safe_to_skip": safe_to_skip,
                    "target_completed": False,
                    "first_causal_reason": first_causal_reason,
                    "last_recovery_reason": target_local_contract[
                        "last_recovery_reason"
                    ],
                    "follows_completed_count": target_follows_completed,
                }
                target_local_failures.append(local_failure)
                remaining_local_targets = [
                    candidate
                    for candidate in bounded_targets[attempt_index + 1 :]
                    if _follow_target_key(candidate) not in exhausted_keys
                    and _follow_target_key(candidate) not in budget_reached_keys
                    and _follow_target_key(candidate) not in attempt_excluded_keys
                ]
                if supabase_mode and exit_code not in (0, 97, 98):
                    _record_follow_target_metric(
                        "runtime_error_non_exhaustion",
                        account_id=account_id,
                        target_id=target_id,
                        source_profile=source_profile,
                        run_id=run_id,
                        reason=first_causal_reason,
                        outcome=target_outcome,
                    )
                if safe_to_skip and remaining_local_targets:
                    next_target = remaining_local_targets[0]
                    log(
                        "warning",
                        "follow_target_local_failure_skipped_current_attempt",
                        account_id=account_id,
                        run_id=run_id,
                        target_id=target_id,
                        source_profile=source_profile,
                        next_target_id=_as_target_id(next_target.get("target_id")) or None,
                        next_source_profile=_as_source_profile(
                            next_target.get("source_profile")
                        ),
                        target_index=target_index,
                        target_outcome=target_outcome,
                        first_causal_reason=first_causal_reason,
                        last_recovery_reason=target_local_contract[
                            "last_recovery_reason"
                        ],
                        global_follow_remaining=(
                            max(0, global_follow_goal - global_follows_completed)
                            if global_follow_goal is not None
                            else None
                        ),
                        remaining_target_count=len(remaining_local_targets),
                        safe_next_step="rotate_next_ct",
                    )
                    continue

                final_reason = (
                    "all_targets_temporarily_unavailable"
                    if safe_to_skip and not remaining_local_targets
                    else first_causal_reason
                )
                final_summary.update(
                    {
                        "follow_session_outcome": (
                            "partial_resumable"
                            if retryable
                            else "partial_not_resumable"
                        ),
                        "follow_stop_reason": final_reason,
                        "original_follow_stop_reason": first_causal_reason,
                        "first_causal_reason": first_causal_reason,
                        "target_outcome": target_outcome,
                        "target_reason": first_causal_reason,
                        "target_retryable": retryable,
                        "target_safe_to_skip": safe_to_skip,
                        "target_completed": False,
                        "target_local_failures": list(target_local_failures),
                        "attempt_excluded_target_ids": sorted(attempt_excluded_keys),
                        "safe_next_step": (
                            "schedule_resume" if retryable else "manual_review"
                        ),
                    }
                )
                merge_follow_outcome(
                    final_summary,
                    stable_reason=final_reason,
                    verified_actions=global_follows_completed,
                    target_actions=global_follow_goal,
                    current_target_id=target_id or source_profile,
                    remaining_target_ids=_follow_target_ids(remaining_local_targets),
                    safe_boundary=bool(retryable),
                    extra_diagnostics=local_failure,
                )
                break
            if summary_reason in FOLLOW_TARGET_NO_ROTATION_PARTIAL_REASONS:
                final_reason = summary_reason
                final_summary.update(
                    {
                        "follow_session_outcome": "partial_resumable",
                        "follow_stop_reason": summary_reason,
                        "original_follow_stop_reason": summary_reason,
                        "target_rotation_allowed": False,
                        "secondary_stop_reason_suppressed": True,
                    }
                )
                merge_follow_outcome(
                    final_summary,
                    stable_reason=summary_reason,
                    verified_actions=global_follows_completed,
                    target_actions=global_follow_goal,
                    current_target_id=target_id or source_profile,
                    remaining_target_ids=[],
                    safe_boundary=False,
                )
                log(
                    "info",
                    "follow_target_secondary_stop_suppressed",
                    account_id=account_id,
                    run_id=run_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    reason=summary_reason,
                    target_rotation_allowed=False,
                    preserved_outcome="partial_resumable",
                    safe_next_step="schedule_resume",
                )
                break
            local_partial_rotation = summary_reason in FOLLOW_TARGET_SAFE_PARTIAL_ROTATION_REASONS
            if local_partial_rotation:
                partial_resumable_targets.append(
                    {
                        "target_id": target_id,
                        "source_profile": source_profile,
                        "target_index": target_index,
                        "reason": summary_reason,
                        "follows_completed_count": target_follows_completed,
                    }
                )
                remaining_safe_targets = [
                    candidate
                    for candidate in bounded_targets[attempt_index + 1 :]
                    if _follow_target_key(candidate) not in exhausted_keys
                    and _follow_target_key(candidate) not in budget_reached_keys
                ]
                within_failure_limit = (
                    len(partial_resumable_targets)
                    < FOLLOW_TARGET_MAX_SAFE_PARTIAL_FAILURES_PER_RUN
                )
                if remaining_safe_targets and within_failure_limit:
                    next_target = remaining_safe_targets[0]
                    next_source_profile = _as_source_profile(
                        next_target.get("source_profile")
                    )
                    boundary_already_safe = is_follow_target_safe_partial_rotation(
                        exit_code=exit_code,
                        summary=summary,
                    )
                    rotation_decision = _follow_target_rotation_contract(
                        summary,
                        reason=summary_reason,
                    )
                    log(
                        "info",
                        "target_rotation_decision",
                        from_target=source_profile,
                        to_target=next_source_profile,
                        **rotation_decision,
                        global_follows_done=global_follows_completed,
                        global_follow_cap=global_follow_goal,
                    )
                    if not rotation_decision["allowed"]:
                        final_reason = str(rotation_decision["reason"])
                        final_summary.update(
                            {
                                "follow_session_outcome": "partial_resumable",
                                "follow_stop_reason": final_reason,
                                "original_follow_stop_reason": summary_reason,
                                "see_more_status": rotation_decision["see_more_status"],
                                "target_rotation_allowed": False,
                                "partial_resumable_targets": list(partial_resumable_targets),
                            }
                        )
                        merge_follow_outcome(
                            final_summary,
                            stable_reason=final_reason,
                            verified_actions=global_follows_completed,
                            target_actions=global_follow_goal,
                            current_target_id=target_id or source_profile,
                            remaining_target_ids=_follow_target_ids(remaining_safe_targets),
                            safe_boundary=False,
                        )
                        break
                    fast_rotation_result: dict[str, Any] | None = None
                    if fast_rotate_to_next_target_from_followers is not None:
                        fast_rotation_result = fast_rotate_to_next_target_from_followers(
                            d,
                            account_id=account_id,
                            run_id=run_id,
                            from_source_target=source_profile,
                            to_source_target=next_source_profile,
                        )
                    fast_rotation_ok = bool((fast_rotation_result or {}).get("ok"))
                    if fast_rotation_ok:
                        prevalidated_followers_target_key = _follow_target_key(next_target)
                        prevalidated_followers_meta = {
                            "fast_target_rotation": fast_rotation_result,
                            "fast_target_rotation_prevalidated": True,
                            "partial_ct_boundary_revalidated": True,
                        }
                    if not boundary_already_safe and not fast_rotation_ok:
                        final_reason = "partial_ct_rotation_revalidation_failed"
                        final_summary.update(
                            {
                                "follow_session_outcome": "partial_not_resumable",
                                "follow_stop_reason": final_reason,
                                "original_follow_stop_reason": summary_reason,
                                "partial_resumable_targets": list(partial_resumable_targets),
                                "target_rotation_safe_after_scroll_failure": False,
                                "fast_target_rotation": fast_rotation_result,
                            }
                        )
                        merge_follow_outcome(
                            final_summary,
                            stable_reason=final_reason,
                            verified_actions=global_follows_completed,
                            target_actions=global_follow_goal,
                            current_target_id=target_id or source_profile,
                            remaining_target_ids=_follow_target_ids(remaining_safe_targets),
                            safe_boundary=False,
                            extra_diagnostics=fast_rotation_result,
                        )
                        log(
                            "warning",
                            "follow_target_partial_rotation_stopped_unproved_boundary",
                            account_id=account_id,
                            run_id=run_id,
                            target_id=target_id,
                            source_profile=source_profile,
                            next_target_id=_as_target_id(next_target.get("target_id")) or None,
                            next_source_profile=next_source_profile,
                            reason=final_reason,
                            original_reason=summary_reason,
                            fast_rotation_reason=str((fast_rotation_result or {}).get("reason") or "not_available"),
                        )
                        break
                    log(
                        "info",
                        "follow_target_partial_resumable_rotated",
                        account_id=account_id,
                        run_id=run_id,
                        target_id=target_id,
                        source_profile=source_profile,
                        next_target_id=_as_target_id(next_target.get("target_id")) or None,
                        next_source_profile=next_source_profile,
                        target_index=target_index,
                        next_target_index=int(next_target.get("target_index") or 0),
                        reason=summary_reason,
                        partial_failure_count=len(partial_resumable_targets),
                        max_partial_failures=FOLLOW_TARGET_MAX_SAFE_PARTIAL_FAILURES_PER_RUN,
                        global_follows_completed=global_follows_completed,
                        global_follow_goal=global_follow_goal,
                        boundary_already_safe=boundary_already_safe,
                        fast_rotation_ok=fast_rotation_ok,
                    )
                    continue
                final_reason = (
                    "safe_partial_ct_failure_limit_reached"
                    if not within_failure_limit
                    else summary_reason
                )
                final_summary.update(
                    {
                        "follow_session_outcome": "partial_resumable",
                        "follow_stop_reason": final_reason,
                        "partial_resumable_targets": list(partial_resumable_targets),
                        "target_rotation_safe_after_scroll_failure": True,
                    }
                )
                merge_follow_outcome(
                    final_summary,
                    stable_reason=final_reason,
                    verified_actions=global_follows_completed,
                    target_actions=global_follow_goal,
                    current_target_id=target_id or source_profile,
                    remaining_target_ids=_follow_target_ids(remaining_safe_targets),
                    safe_boundary=True,
                )
                break
            if supabase_mode and exit_code not in (0, 97, 98):
                _record_follow_target_metric(
                    "runtime_error_non_exhaustion",
                    account_id=account_id,
                    target_id=target_id,
                    source_profile=source_profile,
                    run_id=run_id,
                    reason=str(summary.get("follow_stop_reason") or summary.get("follow_session_outcome") or f"exit_code_{exit_code}"),
                    outcome=str(summary.get("follow_session_outcome") or ""),
                )
            first_causal_reason = str(
                summary.get("first_causal_reason")
                or summary.get("follow_stop_reason")
                or summary.get("follow_session_outcome")
                or f"exit_code_{exit_code}"
            )
            final_reason = first_causal_reason or "target_local_outcome_unknown"
            final_summary.update(
                {
                    "follow_session_outcome": "partial_not_resumable",
                    "follow_stop_reason": final_reason,
                    "first_causal_reason": final_reason,
                    "target_outcome": "target_local_outcome_unknown",
                    "target_reason": final_reason,
                    "target_retryable": False,
                    "target_safe_to_skip": False,
                    "target_completed": False,
                    "safe_next_step": "manual_review",
                }
            )
            break
        exhausted_keys.add(target_key)
        exhausted_targets.append(
            {
                "target_id": target_id,
                "source_profile": source_profile,
                "target_index": target_index,
                "exit_code": exit_code,
                "reason": str(summary.get("follow_stop_reason") or summary.get("follow_session_outcome") or "target_exhausted"),
            }
        )
        log(
            "info",
            "follow_target_exhausted",
            account_id=account_id,
            run_id=run_id,
            target_id=target_id,
            source_profile=source_profile,
            target_index=target_index,
            total_targets=total_targets,
            reason=str(summary.get("follow_stop_reason") or ""),
            outcome=str(summary.get("follow_session_outcome") or ""),
            exit_code=exit_code,
        )
        if supabase_mode:
            _record_follow_target_metric(
                "target_exhausted",
                account_id=account_id,
                target_id=target_id,
                source_profile=source_profile,
                run_id=run_id,
                reason=str(summary.get("follow_stop_reason") or summary.get("follow_session_outcome") or "target_exhausted"),
                outcome=str(summary.get("follow_session_outcome") or ""),
            )
        remaining = [
            candidate
            for candidate in bounded_targets[attempt_index + 1 :]
            if _follow_target_key(candidate) not in exhausted_keys
        ]
        if remaining:
            next_target = remaining[0]
            next_source_profile = _as_source_profile(next_target.get("source_profile"))
            rotation_decision = _follow_target_rotation_contract(
                summary,
                reason="target_exhausted",
            )
            log(
                "info",
                "target_rotation_decision",
                from_target=source_profile,
                to_target=next_source_profile,
                **rotation_decision,
                global_follows_done=global_follows_completed,
                global_follow_cap=global_follow_goal,
            )
            if not rotation_decision["allowed"]:
                final_reason = str(rotation_decision["reason"])
                final_summary.update(
                    {
                        "follow_session_outcome": "partial_resumable",
                        "follow_stop_reason": final_reason,
                        "see_more_status": rotation_decision["see_more_status"],
                        "target_rotation_allowed": False,
                    }
                )
                merge_follow_outcome(
                    final_summary,
                    stable_reason=final_reason,
                    verified_actions=global_follows_completed,
                    target_actions=global_follow_goal,
                    current_target_id=target_id or source_profile,
                    remaining_target_ids=_follow_target_ids(remaining),
                    safe_boundary=False,
                )
                break
            log(
                "info",
                "follow_target_switched",
                account_id=account_id,
                run_id=run_id,
                target_id=target_id,
                source_profile=source_profile,
                next_target_id=_as_target_id(next_target.get("target_id")) or None,
                next_source_profile=next_source_profile,
                target_index=target_index,
                next_target_index=int(next_target.get("target_index") or 0),
                total_targets=total_targets,
                reason="target_exhausted",
            )
            continue
        if total_targets > len(bounded_targets):
            final_reason = "max_targets_per_run_reached"
            final_exit_code = 0
            final_summary.update(
                {
                    "exit_code": 0,
                    "follow_session_outcome": "target_rotation_max_targets_reached",
                    "follow_stop_reason": "max_targets_per_run_reached",
                    "all_targets_exhausted": False,
                    "exhausted_targets_count": len(exhausted_targets),
                    "rotation_attempts": attempts,
                }
            )
            break
        final_reason = "all_targets_exhausted"
        final_exit_code = 0
        final_summary.update(
            {
                "exit_code": 0,
                "follow_session_outcome": "no_followable_candidates_all_targets",
                "follow_stop_reason": "all_targets_exhausted",
                "all_targets_exhausted": True,
                "exhausted_targets_count": len(exhausted_targets),
                "rotation_attempts": attempts,
            }
        )
        log(
            "info",
            "follow_targets_all_exhausted",
            account_id=account_id,
            run_id=run_id,
            target_id=target_id,
            source_profile=source_profile,
            target_index=target_index,
            total_targets=total_targets,
            reason="all_targets_exhausted",
            outcome="no_followable_candidates_all_targets",
        )
        break

    if not attempts:
        final_summary = {
            "exit_code": 0,
            "follow_processed_count": 0,
            "follows_completed_count": 0,
            "follows_goal_effective": 0,
            "follow_session_outcome": "no_followable_candidates_all_targets",
            "follow_stop_reason": "all_targets_exhausted",
            "all_targets_exhausted": True,
            "rotation_attempts": [],
        }
        final_exit_code = 0
        final_reason = "all_targets_exhausted"
        log(
            "info",
            "follow_targets_all_exhausted",
            account_id=account_id,
            run_id=run_id,
            target_id=None,
            source_profile=None,
            target_index=None,
            total_targets=total_targets,
            reason="all_targets_exhausted",
            outcome="no_followable_candidates_all_targets",
        )

    terminal_local_failure = target_local_failures[-1] if target_local_failures else None
    rotation_causal_reason = None
    if terminal_local_failure is not None:
        rotation_causal_reason = str(target_local_failures[0].get("first_causal_reason") or "")
        final_target_id = _as_target_id((final_target or {}).get("target_id"))
        if (
            final_exit_code not in (0, 97)
            and final_reason
            and final_reason != "all_targets_temporarily_unavailable"
            and final_target_id
            and final_target_id != _as_target_id(terminal_local_failure.get("target_id"))
        ):
            # The skipped targets remain in the attempt history. The incident
            # must identify the distinct failure that ended the current target.
            rotation_causal_reason = final_reason

    if attempts:
        final_summary["last_target_follows_completed_count"] = attempts[-1].get("follows_completed_count")
        final_summary["follows_completed_count"] = global_follows_completed
        final_summary["global_follows_completed"] = global_follows_completed
        if global_follow_goal is not None:
            final_summary["follows_goal_effective"] = global_follow_goal
            final_summary["global_follows_goal_effective"] = global_follow_goal
        if target_local_failures:
            final_summary["target_local_failures"] = list(target_local_failures)
            final_summary["attempt_excluded_target_ids"] = sorted(
                attempt_excluded_keys
            )
            final_summary["first_causal_reason"] = rotation_causal_reason

    remaining_target_ids = _follow_target_ids(
        [
            candidate
            for candidate in follow_targets
            if _follow_target_key(candidate) not in exhausted_keys
            and all(
                _follow_target_key(candidate) != _follow_target_key(attempt_target)
                for attempt_target in bounded_targets[: len(attempts)]
            )
        ]
    )
    final_contract = dict(final_summary.get("follow_outcome") or {})
    globally_completed = bool(
        final_reason in {"global_follow_cap_reached", "all_targets_exhausted"}
        or final_summary.get("all_targets_exhausted") is True
    )
    if authoritative_termination_consumed or authoritative_termination_invalid:
        # The runner's durable receipt contract is already the authoritative
        # outcome, or its envelope was invalid and explicitly failed closed.
        # A generic merge here would recreate the legacy double decision and
        # can never be allowed to rewrite either exit-53 terminal.
        final_summary["follow_outcome"] = dict(final_contract)
    elif not globally_completed:
        contract_remaining_target_ids = (
            []
            if final_reason in FOLLOW_TARGET_NO_ROTATION_PARTIAL_REASONS
            else remaining_target_ids
        )
        merge_follow_outcome(
            final_summary,
            stable_reason=final_reason,
            verified_actions=global_follows_completed,
            target_actions=global_follow_goal,
            current_target_id=(
                _as_target_id((final_target or {}).get("target_id"))
                or _as_source_profile((final_target or {}).get("source_profile"))
            ),
            remaining_target_ids=contract_remaining_target_ids,
            deadline_insufficient=final_reason in {"deadline_insufficient", "insufficient_time"},
            safe_boundary=bool(final_contract.get("safe_boundary")),
            extra_diagnostics=final_summary,
        )
    else:
        merge_follow_outcome(
            final_summary,
            stable_reason=final_reason,
            verified_actions=global_follows_completed,
            target_actions=global_follow_goal,
            current_target_id=(
                _as_target_id((final_target or {}).get("target_id"))
                or _as_source_profile((final_target or {}).get("source_profile"))
            ),
            remaining_target_ids=[],
            all_targets_exhausted=bool(final_summary.get("all_targets_exhausted")),
            safe_boundary=True,
        )

    if terminal_local_failure is not None:
        final_summary["first_causal_reason"] = rotation_causal_reason
        terminal_local_reason = str(
            terminal_local_failure.get("first_causal_reason") or ""
        )
        if final_reason in {
            terminal_local_reason,
            "all_targets_temporarily_unavailable",
        }:
            final_summary["safe_next_step"] = (
                "schedule_resume"
                if terminal_local_failure.get("target_retryable") is True
                else "manual_review"
            )

    log(
        "info",
        "follow_target_rotation_completed",
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        target_id=_as_target_id((final_target or {}).get("target_id")) or None,
        source_profile=_as_source_profile((final_target or {}).get("source_profile")),
        target_index=(final_target or {}).get("target_index"),
        total_targets=total_targets,
        max_targets_per_run=max_targets,
        max_follows_per_target_per_run=max_follows_per_target,
        attempts_count=len(attempts),
        exhausted_targets_count=len(exhausted_targets),
        global_follows_completed=global_follows_completed,
        global_follows_goal_effective=global_follow_goal,
        exit_code=final_exit_code,
        reason=final_reason,
        outcome=str(final_summary.get("follow_session_outcome") or ""),
        phase_status=final_summary.get("phase_status"),
        scope=final_summary.get("scope"),
        safe_next_step=final_summary.get("safe_next_step"),
        remaining_actions=final_summary.get("remaining_actions"),
        remaining_target_count=final_summary.get("remaining_target_count"),
        total_ms=round((time.perf_counter() - t0) * 1000.0, 2),
    )
    return {
        "exit_code": final_exit_code,
        "summary": final_summary,
        "attempts": attempts,
        "exhausted_targets": exhausted_targets,
        "partial_resumable_targets": partial_resumable_targets,
        "all_targets_exhausted": bool(final_summary.get("all_targets_exhausted")),
            "global_follows_completed": global_follows_completed,
            "global_follows_goal_effective": global_follow_goal,
        "reason": final_reason,
    }


def _diagnostic_text(*parts: Any) -> str:
    chunks: list[str] = []
    for part in parts:
        if isinstance(part, dict):
            chunks.extend(str(v) for v in part.values())
        elif isinstance(part, (list, tuple, set)):
            chunks.extend(str(v) for v in part)
        elif part is not None:
            chunks.append(str(part))
    return " ".join(chunks).lower()


def _blocked_class_from_markers(*parts: Any) -> str | None:
    text = _diagnostic_text(*parts)
    if "active_instagram_account_mismatch" in text or "account_mismatch" in text:
        return "blocked_account_mismatch"
    if "challenge" in text:
        return "blocked_challenge"
    if "restriction" in text or "restricted" in text or "blocked" in text:
        return "blocked_restriction"
    return None


_TERMINAL_PHASE_STATUSES = {
    "completed",
    "completed_waiting_operator_evaluation",
    "candidates_exhausted",
    "quota_reached",
    "partial_resumable",
    "skipped_cleanly",
    "not_planned",
}
_LAST_ACCOUNT_SESSION_SUMMARY: dict[str, Any] = {}


def get_last_account_session_summary() -> dict[str, Any]:
    return dict(_LAST_ACCOUNT_SESSION_SUMMARY)


def _auto_restart_performance_projection(
    resume_plan: dict[str, Any] | None,
    *,
    error: str | None = None,
) -> dict[str, Any]:
    """Expose the canonical resume plan under the persisted Backend contract."""
    plan = dict(resume_plan) if isinstance(resume_plan, dict) else None
    phases = plan.get("phases_to_run") if plan else None
    quota = plan.get("quota_remaining") if plan else None
    return {
        "auto_restart_resume_plan": plan,
        "auto_restart_resume_plan_error": error,
        "auto_restart_restart_allowed": bool(plan and plan.get("restart_allowed")),
        "auto_restart_restart_block_reason": str(
            (plan or {}).get("restart_block_reason") or ""
        ),
        "auto_restart_phases_to_run": dict(phases) if isinstance(phases, dict) else {},
        "auto_restart_quota_remaining": dict(quota) if isinstance(quota, dict) else {},
        "auto_restart_reason": str((plan or {}).get("reason") or ""),
    }


def _resolve_auto_restart_follow_phase_gate(
    *,
    default_run_follow: bool,
    policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """Resolve an authoritative resume phase without treating zero as absent."""

    if not policy:
        return {
            "run_follow": bool(default_run_follow),
            "follow_phase_skipped_reason": None,
            "follow_quota_authoritative_zero": False,
            "unfollow_only_resume": False,
        }
    from auto_restart_runtime import phase_enabled

    phases = dict(policy.get("phases_to_run") or {})
    quota = dict(policy.get("quota_remaining") or {})
    follow_planned = phase_enabled(
        "follow",
        default=default_run_follow,
        policy=policy,
    )
    follow_remaining = (
        _as_optional_int(quota.get("follow")) if "follow" in quota else None
    )
    follow_quota_authoritative_zero = bool(
        follow_planned
        and follow_remaining is not None
        and follow_remaining <= 0
    )
    run_follow = bool(
        default_run_follow
        and follow_planned
        and not follow_quota_authoritative_zero
    )
    skipped_reason = (
        "global_follow_cap_reached"
        if follow_quota_authoritative_zero
        else "auto_restart_resume_skip_follow"
        if not follow_planned
        else None
    )
    unfollow_remaining = (
        _as_optional_int(quota.get("unfollow")) if "unfollow" in quota else None
    )
    unfollow_planned = phase_enabled(
        "unfollow",
        default=False,
        policy=policy,
    )
    unfollow_only_resume = bool(
        not run_follow
        and unfollow_planned
        and (unfollow_remaining is None or unfollow_remaining > 0)
    )
    return {
        "run_follow": run_follow,
        "follow_phase_skipped_reason": skipped_reason,
        "follow_quota_authoritative_zero": follow_quota_authoritative_zero,
        "follow_remaining": follow_remaining,
        "unfollow_only_resume": unfollow_only_resume,
        "requested_phases": phases,
    }


def _phase_statuses(
    *,
    welcome_enabled: bool,
    welcome_phase_executed: bool,
    welcome_session_status: str,
    follow_phase_executed: bool,
    follow_phase_skipped_reason: str | None,
    follow_exit_code: int | None,
    follow_to_unfollow_real: dict[str, Any],
    account_session_outreach_addon: dict[str, Any],
    follow_outcome: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    if not welcome_enabled:
        welcome_phase_status = "not_planned"
    elif not welcome_phase_executed:
        welcome_phase_status = "unknown"
    elif str(welcome_session_status or "") == "success":
        welcome_phase_status = "completed"
    elif str(welcome_session_status or "") == "partial_success":
        welcome_phase_status = "skipped_cleanly"
    elif str(welcome_session_status or "") == "failed":
        welcome_phase_status = "failed"
    else:
        welcome_phase_status = "unknown"

    if not follow_phase_executed:
        follow_phase_status = (
            "skipped_cleanly" if str(follow_phase_skipped_reason or "").strip() else "unknown"
        )
    elif str((follow_outcome or {}).get("phase_status") or ""):
        follow_phase_status = str((follow_outcome or {}).get("phase_status"))
    elif follow_exit_code == 0:
        follow_phase_status = "completed"
    elif follow_exit_code == 97:
        follow_phase_status = "partial_safe_stopped"
    elif follow_exit_code == 98:
        follow_phase_status = "partial_safe_stopped"
    elif follow_exit_code in (3, 4, 40, 44, 53, 54):
        follow_phase_status = "partial_resumable"
    elif follow_exit_code is None:
        follow_phase_status = "unknown"
    else:
        follow_phase_status = "failed"

    real_status = str(follow_to_unfollow_real.get("status") or "")
    unfollow_outcome = (
        dict(follow_to_unfollow_real.get("unfollow_outcome") or {})
        if isinstance(follow_to_unfollow_real.get("unfollow_outcome"), dict)
        else {}
    )
    if not bool(follow_to_unfollow_real.get("enabled")):
        unfollow_phase_status = "not_planned"
    elif not bool(follow_to_unfollow_real.get("executed")):
        skip_reason = str(follow_to_unfollow_real.get("skip_reason") or "")
        unfollow_phase_status = "skipped_cleanly" if skip_reason else "unknown"
    elif str(unfollow_outcome.get("phase_status") or ""):
        unfollow_phase_status = str(unfollow_outcome.get("phase_status"))
    elif (
        _as_optional_int(follow_to_unfollow_real.get("exit_code")) == 0
        and int(follow_to_unfollow_real.get("unfollow_actions_verified") or 0)
        == int(follow_to_unfollow_real.get("unfollow_results_persisted_count") or 0)
        and real_status.startswith("success_real_unfollow")
    ):
        unfollow_phase_status = "completed"
    elif real_status in {
        "no_quota",
        "no_more_following_rows",
        "no_visible_eligible_unfollow_target",
        "success_unfollow_skipped_insufficient_time",
    }:
        unfollow_phase_status = "skipped_cleanly"
    elif real_status.startswith("failed"):
        unfollow_phase_status = "failed"
    elif real_status:
        unfollow_phase_status = real_status
    else:
        unfollow_phase_status = "unknown"

    outreach_enabled = bool(account_session_outreach_addon.get("enabled"))
    outreach_executed = bool(account_session_outreach_addon.get("executed"))
    outreach_status = str(account_session_outreach_addon.get("status") or "")
    outreach_exit_code = _as_optional_int(account_session_outreach_addon.get("exit_code"))
    if not outreach_enabled:
        outreach_phase_status = "not_planned"
    elif not outreach_executed:
        outreach_phase_status = (
            "skipped_cleanly"
            if outreach_status == "skipped" and str(account_session_outreach_addon.get("skip_reason") or "")
            else "failed" if outreach_status == "blocked" else "unknown"
        )
    elif outreach_exit_code == 0 and int(account_session_outreach_addon.get("jobs_failed") or 0) == 0:
        outreach_phase_status = "completed"
    elif outreach_exit_code is None:
        outreach_phase_status = "unknown"
    else:
        outreach_phase_status = "failed"

    return welcome_phase_status, follow_phase_status, unfollow_phase_status, outreach_phase_status


def _phase_terminal_contract(**phase_statuses: str) -> dict[str, Any]:
    non_terminal = {
        phase: status
        for phase, status in phase_statuses.items()
        if status not in _TERMINAL_PHASE_STATUSES
    }
    return {
        "ok": not non_terminal,
        "terminal_statuses": sorted(_TERMINAL_PHASE_STATUSES),
        "phases": dict(phase_statuses),
        "non_terminal_phases": non_terminal,
        "reason": "all_planned_phases_terminal" if not non_terminal else "account_session_phase_not_terminal",
    }


def _session_termination_class(
    *,
    session_status: str,
    follow_phase_executed: bool,
    follow_exit_code: int | None,
    follow_quota_remaining: int | None,
    follow_to_unfollow_diagnostic: dict[str, Any],
    follow_to_unfollow_real: dict[str, Any],
    follow_phase_skipped_reason: str | None,
    transition_reason: str,
    follow_session_outcome: str | None = None,
) -> str:
    blocked = _blocked_class_from_markers(
        follow_to_unfollow_diagnostic,
        follow_to_unfollow_real,
        follow_phase_skipped_reason,
        transition_reason,
    )
    if blocked:
        return blocked
    unfollow_outcome = (
        dict(follow_to_unfollow_real.get("unfollow_outcome") or {})
        if isinstance(follow_to_unfollow_real.get("unfollow_outcome"), dict)
        else {}
    )
    unfollow_phase_status = str(unfollow_outcome.get("phase_status") or "")
    if unfollow_phase_status == "partial_resumable":
        return "partial_resumable"
    if unfollow_phase_status in {"blocked_critical", "failed_internal"}:
        return "non_recoverable_failure"
    if (
        bool(follow_to_unfollow_diagnostic.get("unfollow_only_resume_authorized"))
        and session_status == "success"
    ):
        return "completed"
    real_status = str(follow_to_unfollow_real.get("status") or "").strip()
    real_failure_reason = str(
        follow_to_unfollow_real.get("failure_reason") or ""
    ).strip()
    unfollow_remaining = int(
        follow_to_unfollow_real.get("last_run_remaining_eligible") or 0
    )
    unfollow_failed_before_action = bool(
        session_status == "failed"
        and follow_to_unfollow_real.get("executed")
        and real_status in {"failed_open_following", "failed_surface"}
        and unfollow_remaining > 0
        and int(follow_to_unfollow_real.get("unfollow_actions_sent") or 0) == 0
        and int(follow_to_unfollow_real.get("unfollow_actions_verified") or 0) == 0
        and int(follow_to_unfollow_real.get("unfollow_results_persisted_count") or 0) == 0
    )
    if unfollow_failed_before_action:
        return "partial_resumable"
    if (
        session_status == "failed"
        and bool(follow_to_unfollow_real.get("executed"))
        and real_status == "failed_exception"
        and real_failure_reason == RECOVERABLE_UNFOLLOW_DUPLICATE_STOP_REASON
    ):
        return "partial_resumable"
    if (
        session_status == "failed"
        and bool(follow_to_unfollow_real.get("executed"))
        and real_status == "failed_exception"
    ):
        return "non_recoverable_failure"
    if not follow_phase_executed:
        return "unknown" if session_status != "failed" else "recoverable_failure"
    if str(follow_session_outcome or "").strip() == "no_followable_candidates_all_targets":
        return "completed"
    if str(follow_session_outcome or "").strip() in {
        "evaluation_barrier_reached",
        "follow60_evaluation_barrier_reached",
    }:
        return "completed_waiting_operator_evaluation"
    if str(follow_session_outcome or "").strip() == "partial_resumable":
        return "partial_resumable"
    if follow_exit_code == 0:
        if follow_quota_remaining is not None and follow_quota_remaining > 0:
            return "partial_resumable"
        return "completed"
    if follow_exit_code == 97:
        if bool(follow_to_unfollow_real.get("executed")):
            return "partial_safe_but_continued"
        return "partial_safe_stopped"
    if follow_exit_code == 98:
        return "partial_safe_stopped"
    if follow_exit_code in (3, 4, 40, 44, 53, 54):
        return "recoverable_failure" if follow_exit_code in (3, 4, 40, 44) else "partial_resumable"
    if follow_exit_code in (42, 71, 72, 74, 75, 96, 99):
        return "non_recoverable_failure"
    if follow_exit_code is None:
        return "unknown"
    return "unknown"


def _restart_eligibility(
    *,
    session_termination_class: str,
    follow_quota_remaining: int | None,
    follow_to_unfollow_diagnostic: dict[str, Any],
    follow_to_unfollow_real: dict[str, Any],
    follow_outcome: dict[str, Any] | None = None,
) -> tuple[str, str]:
    canonical_follow_outcome = dict(follow_outcome or {})
    if (
        canonical_follow_outcome.get("post_follow_recovery_required") is True
        and canonical_follow_outcome.get("no_new_follow_until_recovered") is True
    ):
        valid_partial, _valid_reason = validate_follow_termination_decision(
            canonical_follow_outcome,
            expected_exit_code=53,
        )
        if valid_partial:
            return "eligible", "post_follow_recovery_first"
        return "blocked", "candidate_local_post_follow_recovery_required"
    blocked = _blocked_class_from_markers(
        follow_to_unfollow_diagnostic,
        follow_to_unfollow_real,
    )
    if blocked:
        return "blocked", blocked
    real_status = str(follow_to_unfollow_real.get("status") or "").strip()
    unfollow_remaining = int(
        follow_to_unfollow_real.get("last_run_remaining_eligible") or 0
    )
    if (
        session_termination_class == "partial_resumable"
        and real_status in {"failed_open_following", "failed_surface"}
        and unfollow_remaining > 0
        and int(follow_to_unfollow_real.get("unfollow_actions_sent") or 0) == 0
        and int(follow_to_unfollow_real.get("unfollow_actions_verified") or 0) == 0
        and int(follow_to_unfollow_real.get("unfollow_results_persisted_count") or 0) == 0
    ):
        return "eligible", "unfollow_surface_transient_backlog_remaining"
    unfollow_outcome = (
        dict(follow_to_unfollow_real.get("unfollow_outcome") or {})
        if isinstance(follow_to_unfollow_real.get("unfollow_outcome"), dict)
        else {}
    )
    if (
        unfollow_outcome.get("phase_status") == "partial_resumable"
        and unfollow_outcome.get("resume_recommended") is True
        and int(unfollow_outcome.get("remaining_count") or 0) > 0
        and str(unfollow_outcome.get("last_safe_checkpoint") or "").strip()
    ):
        return "eligible", "unfollow_partial_resumable"
    if session_termination_class in {
        "completed",
        "completed_waiting_operator_evaluation",
    }:
        if session_termination_class == "completed_waiting_operator_evaluation":
            return "not_needed", "waiting_operator_evaluation"
        return "not_needed", "session_completed"
    if session_termination_class == "partial_safe_but_continued":
        if follow_quota_remaining is not None and follow_quota_remaining > 0:
            return "eligible", "quota_remaining_after_safe_continued"
        return "not_needed", "safe_continued_no_known_quota_remaining"
    if session_termination_class in ("partial_safe_stopped", "partial_resumable"):
        if (
            str(follow_to_unfollow_real.get("status") or "").strip()
            == "failed_exception"
            and str(follow_to_unfollow_real.get("failure_reason") or "").strip()
            == RECOVERABLE_UNFOLLOW_DUPLICATE_STOP_REASON
        ):
            return "eligible", "recoverable_python_runtime_failure"
        if follow_quota_remaining is not None and follow_quota_remaining <= 0:
            return "not_needed", "no_quota_remaining"
        if follow_quota_remaining is None:
            return "unknown", "quota_remaining_unknown"
        return "eligible", "quota_remaining"
    if session_termination_class == "recoverable_failure":
        return "eligible", "recoverable_failure"
    if session_termination_class.startswith("blocked_"):
        return "blocked", session_termination_class
    if session_termination_class == "non_recoverable_failure":
        return "blocked", "non_recoverable_failure"
    return "unknown", "termination_class_unknown"


def _follow_exit_handoff_gate(
    follow_exit_code: int | None,
    follow_outcome: dict[str, Any] | None = None,
    *,
    account_id: str = "",
    request_id: str = "",
    run_id: str = "",
    business_session_id: str = "",
    attempt_id: str = "",
    generation: str = "",
) -> tuple[bool, str]:
    outcome = dict(follow_outcome or {})
    if follow_exit_code in (53, 97):
        valid, reason = validate_follow_termination_decision(
            outcome,
            expected_exit_code=int(follow_exit_code),
            expected_account_id=account_id,
            expected_request_id=request_id,
            expected_run_id=run_id,
            expected_business_session_id=business_session_id,
            expected_attempt_id=attempt_id,
            expected_generation=generation,
        )
        return (
            (True, reason)
            if valid
            else (False, "follow_termination_decision_invalid")
        )
    if outcome:
        if (
            outcome.get("phase_status") != "completed"
            or outcome.get("scope") != "follow_phase"
            or outcome.get("safe_next_step") != "end_follow_phase"
        ):
            return False, "follow_phase_not_globally_completed"
    if follow_exit_code == 0:
        return True, "follow_completed"
    if follow_exit_code == 98:
        return False, "follow_exit_code_not_allowed"
    if follow_exit_code is None:
        return False, "follow_not_executed"
    return False, "follow_exit_code_not_allowed"


def _run_follow_to_unfollow_handoff_diagnostic(
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    followers_source_username: str,
    follow_phase_executed: bool,
    follow_exit_code: int | None,
    follow_total_ms: float,
    session_started_at: float,
    follow_outcome: dict[str, Any] | None = None,
    unfollow_only_resume_authorized: bool = False,
    request_id: str | None = None,
    business_session_id: str | None = None,
    session_attempt: int = 1,
    generation: str | None = None,
) -> dict[str, Any]:
    """H1 only: DB/settings diagnostic, no Unfollow dispatch and no UI navigation."""
    diag_t0 = time.perf_counter()
    aid = str(account_id or "").strip()
    uname = str(account_username or "").strip()
    src = str(followers_source_username or "").strip()
    session_elapsed_ms = (time.perf_counter() - float(session_started_at)) * 1000.0

    log(
        "info",
        "follow_to_unfollow_handoff_diagnostic_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        followers_source_username=src or None,
        previous_phase="follow",
        follow_phase_executed=bool(follow_phase_executed),
        follow_exit_code=follow_exit_code,
        follow_engine_exit_code=follow_exit_code,
        follow_total_ms=round(float(follow_total_ms), 2),
    )

    summary: dict[str, Any] = {
        "status": "completed",
        "account_id": aid,
        "account_username": uname,
        "run_id": run_id,
        "request_id": str(request_id or "") or None,
        "business_session_id": str(business_session_id or "") or None,
        "session_attempt": int(session_attempt or 1),
        "generation": str(generation or session_attempt or 1),
        "followers_source_username": src or None,
        "follow_phase_executed": bool(follow_phase_executed),
        "follow_exit_code": follow_exit_code,
        "follow_engine_exit_code": follow_exit_code,
        "follow_total_ms": round(float(follow_total_ms), 2),
        "previous_phase": "follow",
        "diagnostic_only": True,
        "handoff_would_run": False,
        "would_launch_unfollow": False,
        "handoff_decision": "would_skip_unfollow",
        "handoff_skip_reason": "",
        "pending_unfollow_count": 0,
        "pending_unfollow_count_scope": "not_evaluated",
        "has_pending_unfollow": False,
        "unfollow_enabled": False,
        "unfollow_mode": "",
        "unfollow_sort_mode": "",
        "unfollow_session_limit": 0,
        "unfollow_plan_reason": "",
        "plan_reason": "",
        "unfollow_plan_skipped_counts": {},
        "skipped_counts": {},
        "session_elapsed_ms": round(session_elapsed_ms, 2),
        "session_time_remaining_ms": None,
        "diagnostic_ms": 0.0,
        "follow_outcome": dict(follow_outcome or {}),
        "unfollow_only_resume_authorized": bool(unfollow_only_resume_authorized),
    }

    skip_reasons: list[str] = []
    if not aid or not uname:
        skip_reasons.append("missing_account_context")
    follow_gate_ok, follow_gate_reason = _follow_exit_handoff_gate(
        follow_exit_code,
        follow_outcome,
        account_id=aid,
        request_id=str(request_id or ""),
        run_id=str(run_id or ""),
        business_session_id=str(business_session_id or ""),
        attempt_id=str(session_attempt or 1),
        generation=str(generation or session_attempt or 1),
    )
    if not follow_phase_executed and not unfollow_only_resume_authorized:
        skip_reasons.append("follow_phase_not_executed")
    if not follow_gate_ok and not unfollow_only_resume_authorized:
        skip_reasons.append(follow_gate_reason)

    try:
        settings = load_unfollow_settings(aid, ensure_row=False)
        protected_usernames = account_protection_lists.unfollow_whitelist_for_run(aid)
        plan = plan_unfollow_targets(
            aid,
            settings=settings,
            limit=1,
            protected_usernames=protected_usernames,
        )

        pending_unfollow_count = int(
            plan.get("eligible_total")
            if plan.get("eligible_total") is not None
            else plan.get("candidates_count")
            or 0
        )
        plan_reason = str(plan.get("plan_reason") or "")
        mode = str(settings.mode or "")
        is_unfollow_any = _is_unfollow_any_mode(mode)
        has_pending_unfollow = (
            pending_unfollow_count > 0
            if not is_unfollow_any
            else bool(settings.enabled)
        )
        pending_scope = (
            "following_ui_safe_candidate_required"
            if is_unfollow_any
            else "global_exhaustive_candidate_scan"
        )

        summary.update(
            {
                "pending_unfollow_count": pending_unfollow_count,
                "pending_unfollow_count_scope": pending_scope,
                "has_pending_unfollow": has_pending_unfollow,
                "unfollow_enabled": bool(settings.enabled),
                "unfollow_mode": mode,
                "unfollow_sort_mode": str(settings.sort_mode or ""),
                "unfollow_session_limit": int(settings.session_limit),
                "unfollow_plan_reason": plan_reason,
                "plan_reason": plan_reason,
                "unfollow_plan_skipped_counts": dict(plan.get("skipped_counts") or {}),
                "skipped_counts": dict(plan.get("skipped_counts") or {}),
            }
        )

        if not bool(settings.enabled):
            skip_reasons.append("unfollow_disabled")
        if not _h3_supports_unfollow_mode(mode):
            skip_reasons.append(
                "unfollow_mode_ui_dependent"
                if mode.startswith("unfollow-any")
                else "unfollow_mode_not_supported_offline"
            )
        if not is_unfollow_any and pending_unfollow_count <= 0:
            skip_reasons.append("no_pending_unfollow")

        unique_skip_reasons: list[str] = []
        for reason in skip_reasons:
            reason_s = str(reason or "").strip()
            if reason_s and reason_s not in unique_skip_reasons:
                unique_skip_reasons.append(reason_s)

        would_launch = not unique_skip_reasons
        summary.update(
            {
                "handoff_would_run": bool(would_launch),
                "would_launch_unfollow": bool(would_launch),
                "handoff_decision": (
                    "would_launch_unfollow" if would_launch else "would_skip_unfollow"
                ),
                "handoff_skip_reason": (
                    "" if would_launch else (unique_skip_reasons[0] if unique_skip_reasons else "unknown")
                ),
                "handoff_skip_reasons": unique_skip_reasons,
            }
        )
    except Exception as e:
        summary.update(
            {
                "status": "failed",
                "handoff_decision": "would_skip_unfollow",
                "handoff_skip_reason": "pending_count_failed",
                "handoff_skip_reasons": ["pending_count_failed"],
                "diagnostic_error": str(e),
            }
        )

    summary["diagnostic_ms"] = round((time.perf_counter() - diag_t0) * 1000.0, 2)
    log("info", "follow_to_unfollow_handoff_diagnostic_completed", **summary)
    return summary


def _follow_to_unfollow_probe_enabled() -> bool:
    return bool(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_PROBE_ENABLED", False))


def _follow_to_unfollow_real_enabled(account_id: str | None = None) -> bool:
    if not account_id:
        return bool(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_REAL_ENABLED", False))
    try:
        settings = load_unfollow_settings(str(account_id), ensure_row=False)
    except Exception:
        return bool(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_REAL_ENABLED", False))

    if str(getattr(settings, "runtime_cap_mode", "prod_normal") or "prod_normal") == "prod_normal":
        return bool(
            getattr(settings, "enabled", False)
            and str(getattr(settings, "mode", "") or "") in H3_SUPPORTED_UNFOLLOW_MODES
            and int(getattr(settings, "session_limit", 0) or 0) > 0
            and int(getattr(settings, "day_limit", 0) or 0) > 0
        )
    return bool(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_REAL_ENABLED", False))


def _follow_to_unfollow_real_max_actions_requested() -> int:
    try:
        return int(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_REAL_MAX_ACTIONS", 1))
    except (TypeError, ValueError):
        return 1


def _follow_to_unfollow_real_hard_max() -> int:
    try:
        raw = int(getattr(config, "ACCOUNT_SESSION_FOLLOW_TO_UNFOLLOW_REAL_HARD_MAX", 3))
    except (TypeError, ValueError):
        raw = 3
    return max(0, min(raw, 10))


def _h3_nonnegative_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default))


def _global_unfollow_session_real_max() -> int:
    return _h3_nonnegative_int(
        getattr(config, "UNFOLLOW_SESSION_REAL_ACTION_MAX_PER_RUN", 1),
        1,
    )


def _resolve_follow_to_unfollow_runtime_cap(account_id: str | None = None) -> dict[str, Any]:
    requested = _follow_to_unfollow_real_max_actions_requested()
    hard_max = _follow_to_unfollow_real_hard_max()
    h3_env_effective = max(0, min(int(requested), hard_max))
    global_unfollow_env_cap = _global_unfollow_session_real_max()
    env_effective = min(h3_env_effective, global_unfollow_env_cap)
    if not account_id:
        return {
            "runtime_cap": env_effective,
            "runtime_hard_cap": hard_max,
            "runtime_cap_mode": "env_fallback",
            "runtime_cap_source": "env_fallback_unfollow_runtime_cap",
            "env_fallback_used": True,
            "h3_requested_cap": requested,
            "h3_hard_cap": hard_max,
            "h3_env_cap": h3_env_effective,
            "global_unfollow_env_cap": global_unfollow_env_cap,
            "source": "min(h3_requested,h3_hard,global_unfollow_env)",
        }

    settings = load_unfollow_settings(str(account_id), ensure_row=False)
    runtime = resolve_unfollow_runtime_cap(
        db_unfollow_per_session_limit=getattr(settings, "session_limit", 0),
        runtime_cap_mode=getattr(settings, "runtime_cap_mode", "prod_normal"),
        runtime_safety_cap=getattr(settings, "runtime_safety_cap", None),
        env_real_action_max_per_run=env_effective,
    )
    db_day_limit = _h3_nonnegative_int(getattr(settings, "day_limit", 0), 0)
    try:
        unfollows_done_today = supabase_client.count_successful_unfollows_today(str(account_id))
    except Exception:
        unfollows_done_today = db_day_limit
    day_remaining = max(0, db_day_limit - int(unfollows_done_today or 0))
    domain_cap = _h3_nonnegative_int(runtime.get("runtime_cap"), 0)
    prod_normal = str(runtime.get("runtime_cap_mode") or "") == "prod_normal"
    effective = min(domain_cap, day_remaining) if prod_normal else min(domain_cap, env_effective, day_remaining)
    out = dict(runtime)
    out.update(
        {
            "runtime_cap": effective,
            "runtime_hard_cap": (
                _h3_nonnegative_int(runtime.get("runtime_hard_cap"), domain_cap)
                if prod_normal
                else min(
                    _h3_nonnegative_int(runtime.get("runtime_hard_cap"), domain_cap),
                    hard_max,
                    global_unfollow_env_cap,
                )
            ),
            "h3_requested_cap": requested,
            "h3_hard_cap": hard_max,
            "h3_env_cap": h3_env_effective,
            "global_unfollow_env_cap": global_unfollow_env_cap,
            "db_unfollow_per_day_limit": db_day_limit,
            "unfollows_done_today": int(unfollows_done_today or 0),
            "unfollow_day_remaining_today": day_remaining,
            "source": (
                "min(domain_runtime,db_day_remaining)"
                if prod_normal
                else "min(domain_runtime,h3_requested,h3_hard,global_unfollow_env,db_day_remaining)"
            ),
        }
    )
    return out


def _follow_to_unfollow_real_max_actions_effective(account_id: str | None = None) -> int:
    return int(_resolve_follow_to_unfollow_runtime_cap(account_id).get("runtime_cap") or 0)


def _account_session_outreach_addon_enabled() -> bool:
    return bool(getattr(config, "ACCOUNT_SESSION_OUTREACH_ADDON_ENABLED", False))


def _account_session_outreach_addon_max_jobs() -> int:
    try:
        return max(0, int(getattr(config, "ACCOUNT_SESSION_OUTREACH_ADDON_MAX_JOBS", 1)))
    except (TypeError, ValueError):
        return 1


def _outreach_time_budget(
    business_action_deadline: str | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Re-evaluate the immutable session deadline immediately before Outreach."""
    raw = str(business_action_deadline or "").strip()
    minimum_seconds = max(
        0,
        int(getattr(config, "ACCOUNT_SESSION_OUTREACH_MINIMUM_SECONDS", 5 * 60)),
    )
    if not raw:
        return {
            "deadline_source": "fallback_unavailable_at_outreach_boundary",
            "business_action_deadline": None,
            "remaining_seconds": None,
            "minimum_seconds": minimum_seconds,
            "allowed": True,
        }
    try:
        deadline = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return {
            "deadline_source": "invalid_scheduler_business_action_deadline",
            "business_action_deadline": raw,
            "remaining_seconds": 0.0,
            "minimum_seconds": minimum_seconds,
            "allowed": False,
        }
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    remaining = max(0.0, (deadline.astimezone(timezone.utc) - current).total_seconds())
    return {
        "deadline_source": "scheduler_business_action_deadline",
        "business_action_deadline": deadline.astimezone(timezone.utc).isoformat().replace(
            "+00:00", "Z"
        ),
        "remaining_seconds": round(remaining, 3),
        "minimum_seconds": minimum_seconds,
        "allowed": remaining >= minimum_seconds,
    }


def _resolve_follow_time_handoff(
    account_id: str,
    *,
    business_action_deadline: str | None,
) -> dict[str, Any]:
    """Freeze the smallest adaptive reserve needed by mandatory Unfollow.

    This is evaluated once per business session, never per Follow candidate.
    It reuses the canonical Unfollow settings/plan and historical P90 action
    duration already used by the Unfollow runtime budget.
    """
    out: dict[str, Any] = {
        "follow_new_work_deadline": None,
        "eligible_unfollows": 0,
        "unfollow_quota_remaining": 0,
        "estimated_seconds_per_unfollow": BUSINESS_DEADLINE_UNFOLLOW_ACTION_SECONDS,
        "source": "canonical_unfollow_plan",
    }
    if not business_action_deadline or not _follow_to_unfollow_real_enabled(account_id):
        out["source"] = "no_deadline_or_unfollow_disabled"
        return out
    try:
        settings = load_unfollow_settings(account_id, ensure_row=False)
        quota = _follow_to_unfollow_real_max_actions_effective(account_id)
        protected = account_protection_lists.unfollow_whitelist_for_run(account_id)
        plan = plan_unfollow_targets(
            account_id,
            settings=settings,
            limit=max(1, quota),
            protected_usernames=protected,
        )
        eligible = int(
            plan.get("eligible_total")
            if plan.get("eligible_total") is not None
            else plan.get("candidates_count") or 0
        )
        if _is_unfollow_any_mode(str(getattr(settings, "mode", "") or "")):
            # Any-mode eligibility is proven on the Following UI, so reserve
            # only the authoritative bounded quota rather than guessing rows.
            eligible = quota
        out.update(
            {
                "eligible_unfollows": max(0, eligible),
                "unfollow_quota_remaining": max(0, quota),
                "follow_new_work_deadline": follow_handoff_deadline(
                    business_deadline=business_action_deadline,
                    eligible_unfollows=eligible,
                    unfollow_quota_remaining=quota,
                    estimated_seconds_per_unfollow=BUSINESS_DEADLINE_UNFOLLOW_ACTION_SECONDS,
                    navigation_reserve_seconds=BUSINESS_DEADLINE_NAVIGATION_RECOVERY_SECONDS,
                    recovery_reserve_seconds=0,
                    rare_path_uncertainty_seconds=BUSINESS_DEADLINE_RARE_PATH_UNCERTAINTY_SECONDS,
                ),
            }
        )
    except Exception as exc:
        # Fail closed for fairness without blocking the session: reserve one
        # bounded action when canonical Unfollow is enabled but planning is
        # temporarily unavailable.
        out.update(
            {
                "eligible_unfollows": 1,
                "unfollow_quota_remaining": 1,
                "source": "canonical_plan_unavailable_bounded_fallback",
                "error_type": type(exc).__name__,
                "follow_new_work_deadline": follow_handoff_deadline(
                    business_deadline=business_action_deadline,
                    eligible_unfollows=1,
                    unfollow_quota_remaining=1,
                    estimated_seconds_per_unfollow=BUSINESS_DEADLINE_UNFOLLOW_ACTION_SECONDS,
                    navigation_reserve_seconds=BUSINESS_DEADLINE_NAVIGATION_RECOVERY_SECONDS,
                    recovery_reserve_seconds=0,
                    rare_path_uncertainty_seconds=BUSINESS_DEADLINE_RARE_PATH_UNCERTAINTY_SECONDS,
                ),
            }
        )
    return out


def _skip_account_session_outreach_addon(
    *,
    enabled: bool,
    reason: str,
    max_jobs: int | None = None,
    prepare_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out = {
        "enabled": bool(enabled),
        "executed": False,
        "status": "disabled" if not enabled else "skipped",
        "skip_reason": str(reason or ""),
        "max_jobs": max_jobs,
        "prepared_jobs_count": 0,
        "jobs_claimed": 0,
        "jobs_completed": 0,
        "jobs_failed": 0,
        "jobs_skipped": 0,
    }
    if prepare_summary:
        out["prepare_summary"] = dict(prepare_summary)
        out["prepared_jobs_count"] = int(prepare_summary.get("prepared_jobs_count") or 0)
    return out


def _run_account_session_outreach_addon(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
) -> dict[str, Any]:
    enabled = _account_session_outreach_addon_enabled()
    max_jobs = _account_session_outreach_addon_max_jobs()
    if not enabled:
        return _skip_account_session_outreach_addon(
            enabled=False,
            reason="addon_disabled",
            max_jobs=max_jobs,
        )
    if max_jobs <= 0:
        return _skip_account_session_outreach_addon(
            enabled=True,
            reason="addon_max_jobs_zero",
            max_jobs=max_jobs,
        )

    from outreach_session_orchestrator import (
        dispatch_outreach_session,
        get_last_outreach_session_summary,
        prepare_outreach_session,
    )

    log(
        "info",
        "account_session_outreach_addon_started",
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        max_jobs=max_jobs,
        external_queue_only=True,
    )
    prepare_summary = prepare_outreach_session(
        d,
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        reject_unfollow_handoff_jobs=True,
        max_jobs_override=max_jobs,
    )
    prepare_status = str(prepare_summary.get("session_status") or "")
    prepared_jobs_count = int(prepare_summary.get("prepared_jobs_count") or 0)
    if int(prepare_summary.get("exit_code") or 0) != 0:
        out = _skip_account_session_outreach_addon(
            enabled=True,
            reason=str(prepare_summary.get("failure_reason") or "outreach_prepare_failed"),
            max_jobs=max_jobs,
            prepare_summary=prepare_summary,
        )
        out["status"] = "blocked"
        log("info", "account_session_outreach_addon_blocked", account_id=account_id, run_id=run_id, **out)
        return out
    if prepare_status == "no_quota":
        out = _skip_account_session_outreach_addon(
            enabled=True,
            reason="outreach_no_quota",
            max_jobs=max_jobs,
            prepare_summary=prepare_summary,
        )
        log("info", "account_session_outreach_addon_skipped", account_id=account_id, run_id=run_id, **out)
        return out
    if prepared_jobs_count <= 0:
        out = _skip_account_session_outreach_addon(
            enabled=True,
            reason="no_pending_outreach_job",
            max_jobs=max_jobs,
            prepare_summary=prepare_summary,
        )
        log("info", "account_session_outreach_addon_skipped", account_id=account_id, run_id=run_id, **out)
        return out

    exit_code = dispatch_outreach_session(
        d,
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        prepared_outreach=prepare_summary,
    )
    outreach_summary = get_last_outreach_session_summary()
    jobs_claimed = int(outreach_summary.get("jobs_claimed") or 0)
    jobs_completed = int(outreach_summary.get("jobs_completed") or 0)
    jobs_failed = int(outreach_summary.get("jobs_failed") or 0)
    jobs_skipped = int(outreach_summary.get("jobs_skipped") or 0)
    out = {
        "enabled": True,
        "executed": True,
        "status": str(outreach_summary.get("session_status") or ("completed" if exit_code == 0 else "failed")),
        "exit_code": int(exit_code),
        "max_jobs": max_jobs,
        "prepared_jobs_count": prepared_jobs_count,
        "prepared_job_ids": list(prepare_summary.get("prepared_job_ids") or []),
        "jobs_claimed": jobs_claimed,
        "jobs_completed": jobs_completed,
        "jobs_failed": jobs_failed,
        "jobs_skipped": jobs_skipped,
        "prepare_summary": prepare_summary,
        "outreach_summary": outreach_summary,
    }
    log("info", "account_session_outreach_addon_completed", account_id=account_id, run_id=run_id, **out)
    return out


def _current_package(d: u2.Device) -> str:
    try:
        return str((d.app_current() or {}).get("package") or "")
    except Exception:
        return ""


def _prepare_follow_to_unfollow_probe_surface(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    strict_handoff: bool = False,
    request_id: str | None = None,
    business_action_deadline: str | None = None,
    outreach_reserve_seconds: int = 0,
) -> dict[str, Any]:
    """
    Follow -> Unfollow handoff surface prep shared by H2 probe and H3 real.

    This intentionally does not open Following; the Unfollow orchestrator keeps
    ownership of identity guard, own profile navigation, Following open, and harvest.
    """
    t0 = time.perf_counter()
    aid = str(account_id or "").strip()
    uname = str(account_username or "").strip()
    pkg = str(getattr(config, "INSTAGRAM_PACKAGE", "") or "com.instagram.android")
    method = "home_app_start_own_profile"
    out: dict[str, Any] = {
        "surface_prep_attempted": True,
        "surface_prep_ok": False,
        "surface_prep_method": method,
        "surface_prep_ms": 0.0,
        "surface_prep_failure_reason": "",
        "current_package": _current_package(d),
        "own_profile_verified": False,
    }

    def _finish(ok: bool, failure_reason: str = "") -> dict[str, Any]:
        out["surface_prep_ok"] = bool(ok)
        out["surface_prep_failure_reason"] = str(failure_reason or "")
        out["current_package"] = _current_package(d)
        out["surface_prep_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        log(
            "info",
            "follow_to_unfollow_probe_surface_prep_completed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            ok=out["surface_prep_ok"],
            method=out["surface_prep_method"],
            duration_ms=out["surface_prep_ms"],
            current_package=out["current_package"] or None,
            failure_reason=out["surface_prep_failure_reason"] or None,
            own_profile_verified=out["own_profile_verified"],
        )
        if not ok:
            log(
                "error",
                "follow_to_unfollow_probe_surface_prep_failed",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                method=out["surface_prep_method"],
                duration_ms=out["surface_prep_ms"],
                current_package=out["current_package"] or None,
                failure_reason=out["surface_prep_failure_reason"] or "surface_prep_failed",
            )
        return out

    log(
        "info",
        "follow_to_unfollow_probe_surface_prep_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        method=method,
        current_package=out["current_package"] or None,
    )

    recovery_binding = None

    def h3_recovery_blocker() -> str:
        from instagram_ui_profile_v1 import check_device, snapshot

        nonlocal recovery_binding
        binding = snapshot()
        # The Dispatcher renews this exact lease and signals the existing action
        # latch upon loss. The local admitted binding must survive each dispatch.
        if (not binding or not request_id or not run_id or not binding.get("lease_id")
                or (binding.get("account_id"), binding.get("request_id"), binding.get("run_id"), binding.get("package"))
                != (aid, request_id, run_id, pkg)
                or recovery_binding is not None and binding != recovery_binding):
            return "device_lease_unproved"
        check_device(d)
        recovery_binding = binding
        if read_stop(StopContext.from_env()):
            return "cooperative_stop"
        deadline = business_action_deadline or resolve_business_action_deadline({}, {
            "business_action_deadline": os.environ.get("BUSINESS_ACTION_DEADLINE"),
            "starts_at": os.environ.get("SCHEDULED_SESSION_START"),
            "ends_at": os.environ.get("SCHEDULED_SESSION_END"),
        })
        try:
            budget_available = action_start_allowed(
                deadline=deadline, bounded_action_seconds=outreach_reserve_seconds,
            ) and business_actions_allowed_now(business_action_deadline=deadline)
        except ValueError:
            return "invalid_business_deadline"
        return "" if budget_available else "business_budget_exhausted"

    try:
        press_home(d)
        time.sleep(0.3)
        app_start(d, pkg)
        settle_s = min(float(getattr(config, "APP_START_WAIT_S", 2.5) or 2.5), 2.5)
        if settle_s > 0:
            time.sleep(settle_s)

        if not verify_app_foreground(d, pkg):
            return _finish(False, "instagram_not_foreground_after_app_start")

        handoff_context = {
            "expected_package_name": pkg,
            "strict_handoff": True,
            "h3_recovery_blocker": h3_recovery_blocker,
        } if strict_handoff else {}
        if not open_own_profile_from_bottom_nav(d, expected_username=uname, **handoff_context):
            return _finish(False, "own_profile_open_failed")

        verified, meta = verify_own_profile(d, uname)
        out["own_profile_verified"] = bool(verified)
        out["own_profile_meta"] = meta
        if not verified:
            return _finish(False, "own_profile_verify_failed")

        return _finish(True)
    except Exception as e:
        out["surface_prep_exception"] = str(e)
        return _finish(False, "surface_prep_exception")


def _probe_summary_from_unfollow_summary(
    *,
    enabled: bool,
    executed: bool,
    probe_only: bool,
    exit_code: int | None,
    unfollow_summary: dict[str, Any],
    skip_reason: str = "",
) -> dict[str, Any]:
    actions_sent = int(unfollow_summary.get("unfollow_actions_sent") or 0)
    return {
        "enabled": bool(enabled),
        "executed": bool(executed),
        "probe_only": bool(probe_only),
        "status": str(unfollow_summary.get("status") or ""),
        "exit_code": exit_code,
        "following_surface_ok": bool(unfollow_summary.get("following_surface_ok")),
        "visible_rows_count": int(unfollow_summary.get("visible_rows_count") or 0),
        "visible_plan_matches_count": int(
            unfollow_summary.get("visible_plan_matches_count") or 0
        ),
        "unfollow_actions_sent": actions_sent,
        "unfollow_actions_verified": int(unfollow_summary.get("unfollow_actions_verified") or 0),
        "failure_reason": str(unfollow_summary.get("failure_reason") or ""),
        "total_ms": float(unfollow_summary.get("total_ms") or 0.0),
        "skip_reason": str(skip_reason or ""),
    }


def _real_summary_from_unfollow_summary(
    *,
    enabled: bool,
    executed: bool,
    exit_code: int | None,
    unfollow_summary: dict[str, Any],
    real_max_actions_requested: int,
    real_max_actions_effective: int,
    real_hard_max: int,
    follow_exit_gate: dict[str, Any] | None = None,
    skip_reason: str = "",
) -> dict[str, Any]:
    gate = dict(follow_exit_gate or {})
    mode = str(unfollow_summary.get("unfollow_mode") or "")
    status = str(unfollow_summary.get("status") or "")
    failure_reason = str(unfollow_summary.get("failure_reason") or "")
    actions_sent = int(unfollow_summary.get("unfollow_actions_sent") or 0)
    unfollow_outcome = (
        dict(unfollow_summary.get("unfollow_outcome") or {})
        if isinstance(unfollow_summary.get("unfollow_outcome"), dict)
        else {}
    )
    resolved_real_max_actions_effective = int(
        unfollow_summary.get("real_action_max_per_run")
        if unfollow_summary.get("real_action_max_per_run") is not None
        else real_max_actions_effective
    )
    if _is_unfollow_any_mode(mode):
        if actions_sent > 0:
            skip_reason = "unfollow_any_executed"
        elif failure_reason == "active_instagram_account_mismatch":
            skip_reason = "unfollow_any_identity_guard_failed"
        elif status in {
            "no_visible_eligible_unfollow_target",
            "no_more_following_rows",
        }:
            skip_reason = "unfollow_any_no_safe_candidate"
            failure_reason = failure_reason or "unfollow_any_no_safe_candidate"
        elif status in {"no_quota"} or failure_reason == "unfollow_day_limit_reached":
            skip_reason = "unfollow_any_cap_exhausted"
            failure_reason = failure_reason or "unfollow_any_cap_exhausted"
        elif status in {"failed_open_following", "failed_surface"}:
            skip_reason = "unfollow_any_surface_unavailable"
            failure_reason = failure_reason or "unfollow_any_surface_unavailable"
    return {
        "enabled": bool(enabled),
        "executed": bool(executed),
        "probe_only": False,
        "status": str(unfollow_summary.get("status") or ""),
        "exit_code": exit_code,
        "real_max_actions": resolved_real_max_actions_effective,
        "real_max_actions_requested": int(real_max_actions_requested),
        "real_hard_max": int(real_hard_max),
        "real_max_actions_effective": resolved_real_max_actions_effective,
        "following_surface_ok": bool(unfollow_summary.get("following_surface_ok")),
        "visible_rows_count": int(unfollow_summary.get("visible_rows_count") or 0),
        "visible_plan_matches_count": int(
            unfollow_summary.get("visible_plan_matches_count") or 0
        ),
        "unfollow_actions_sent": actions_sent,
        "unfollow_actions_verified": int(
            unfollow_summary.get("unfollow_actions_verified") or 0
        ),
        "unfollow_actions_failed": int(
            unfollow_summary.get("unfollow_actions_failed") or 0
        ),
        "unfollow_results_persisted_count": int(
            unfollow_summary.get("unfollow_results_persisted_count") or 0
        ),
        "attempted": int(
            unfollow_summary.get("attempted")
            or unfollow_summary.get("unfollow_actions_sent")
            or 0
        ),
        "verified": int(
            unfollow_summary.get("verified")
            or unfollow_summary.get("unfollow_actions_verified")
            or 0
        ),
        "persisted": int(
            unfollow_summary.get("persisted")
            or unfollow_summary.get("unfollow_results_persisted_count")
            or 0
        ),
        "unfollow_observed_success_count": int(
            unfollow_summary.get("unfollow_observed_success_count") or 0
        ),
        "unfollow_observed_success_usernames": list(
            unfollow_summary.get("unfollow_observed_success_usernames") or []
        ),
        "unfollow_observed_successes": list(
            unfollow_summary.get("unfollow_observed_successes") or []
        ),
        "counter_delta": int(unfollow_summary.get("counter_delta") or 0),
        "last_successful_action": unfollow_summary.get("last_successful_action"),
        "plan_cursor_progress": unfollow_summary.get("plan_cursor_progress"),
        "unfollow_execution_context": unfollow_summary.get("unfollow_execution_context"),
        "run_id": unfollow_summary.get("run_id"),
        "root_business_session_id": unfollow_summary.get("root_business_session_id"),
        "attempt_ordinal": unfollow_summary.get("attempt_ordinal"),
        "previous_run_id": unfollow_summary.get("previous_run_id"),
        "candidate_local_retryable_count": int(
            unfollow_summary.get("candidate_local_retryable_count") or 0
        ),
        "failed_candidates": list(unfollow_summary.get("failed_candidates") or []),
        "final_exception": unfollow_summary.get("final_exception"),
        "unfollow_effective_limit": resolved_real_max_actions_effective,
        "last_run_eligible_at_start": int(
            unfollow_summary.get("last_run_eligible_at_start")
            or unfollow_summary.get("candidates_planned_count")
            or 0
        ),
        "last_run_attempted": int(
            unfollow_summary.get("last_run_attempted")
            or unfollow_summary.get("unfollow_actions_sent")
            or 0
        ),
        "last_run_verified": int(
            unfollow_summary.get("last_run_verified")
            or unfollow_summary.get("unfollow_actions_verified")
            or 0
        ),
        "last_run_remaining_eligible": int(
            unfollow_summary.get("last_run_remaining_eligible")
            or unfollow_summary.get("eligible_db_remaining")
            or 0
        ),
        "last_run_coverage_status": str(
            unfollow_summary.get("ui_coverage_status") or "unknown"
        ),
        "last_run_stop_reason": str(
            unfollow_summary.get("multi_action_stop_reason") or ""
        ),
        "unfollow_resume_recommended": bool(
            unfollow_summary.get("resume_recommended")
        ),
        "unfollow_outcome": unfollow_outcome,
        "unfollow_checkpoint": unfollow_summary.get("unfollow_checkpoint"),
        "unfollow_resume_strategy": str(unfollow_summary.get("resume_strategy") or ""),
        "failure_reason": failure_reason,
        "unfollow_total_ms": float(unfollow_summary.get("total_ms") or 0.0),
        "skip_reason": str(skip_reason or ""),
        "follow_exit_code_allowed": bool(gate.get("follow_exit_code_allowed")),
        "follow_exit_code_allow_reason": str(gate.get("follow_exit_code_allow_reason") or ""),
        "follow_exit_code_block_reason": str(gate.get("follow_exit_code_block_reason") or ""),
        "allowed_follow_exit_codes": list(gate.get("allowed_follow_exit_codes") or [0, 97]),
        "safe_partial_follow_exit_code": int(gate.get("safe_partial_follow_exit_code") or 97),
    }


def _exception_summary_preserving_unfollow_progress(
    *,
    progress: dict[str, Any],
    error: Exception,
    real_max_actions_requested: int,
    real_max_actions_effective: int,
    real_hard_max: int,
    follow_exit_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append the terminal exception without erasing canonical action truth."""
    preserved = _real_summary_from_unfollow_summary(
        enabled=True,
        executed=True,
        exit_code=1,
        unfollow_summary=progress,
        real_max_actions_requested=real_max_actions_requested,
        real_max_actions_effective=real_max_actions_effective,
        real_hard_max=real_hard_max,
        follow_exit_gate=follow_exit_gate,
    )
    canonical_reason_before_exception = str(
        progress.get("first_causal_reason")
        or progress.get("failure_reason")
        or ""
    ).strip() or None
    return {
        **preserved,
        "status": "failed_exception",
        "exit_code": 1,
        "failure_reason": str(error),
        "first_causal_reason": str(error),
        "canonical_reason_before_exception": canonical_reason_before_exception,
        "termination_reason": str(error),
        "final_exception": {
            "type": type(error).__name__,
            "reason": str(error)[:500],
        },
        "exception_summary_preserved": True,
    }


def _skip_follow_to_unfollow_probe(
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    probe_enabled: bool,
    skip_reason: str,
    diagnostic: dict[str, Any],
) -> dict[str, Any]:
    summary = {
        "enabled": bool(probe_enabled),
        "executed": False,
        "probe_only": True,
        "skip_reason": str(skip_reason or "probe_skipped"),
        "status": "skipped",
        "unfollow_actions_sent": 0,
        "unfollow_actions_verified": 0,
    }
    log(
        "info",
        "follow_to_unfollow_handoff_probe_skipped",
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        skip_reason=summary["skip_reason"],
        handoff_would_run=bool(diagnostic.get("handoff_would_run")),
        probe_enabled=bool(probe_enabled),
        unfollow_enabled=bool(diagnostic.get("unfollow_enabled")),
        unfollow_mode=str(diagnostic.get("unfollow_mode") or ""),
        has_pending_unfollow=bool(diagnostic.get("has_pending_unfollow")),
    )
    return summary


def _skip_follow_to_unfollow_real(
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    real_enabled: bool,
    skip_reason: str,
    diagnostic: dict[str, Any],
    follow_exit_code: int | None,
    real_max_actions_requested: int,
    real_max_actions_effective: int,
    real_hard_max: int,
    follow_exit_gate: dict[str, Any] | None = None,
    failure_reason: str = "",
    surface_prep: dict[str, Any] | None = None,
) -> dict[str, Any]:
    gate = dict(follow_exit_gate or {})
    summary = {
        "enabled": bool(real_enabled),
        "executed": False,
        "probe_only": False,
        "skip_reason": str(skip_reason or "real_handoff_skipped"),
        "status": "skipped",
        "exit_code": None,
        "real_max_actions": int(real_max_actions_effective),
        "real_max_actions_requested": int(real_max_actions_requested),
        "real_hard_max": int(real_hard_max),
        "real_max_actions_effective": int(real_max_actions_effective),
        "unfollow_actions_sent": 0,
        "unfollow_actions_verified": 0,
        "unfollow_actions_failed": 0,
        "unfollow_results_persisted_count": 0,
        "following_surface_ok": False,
        "visible_rows_count": 0,
        "visible_plan_matches_count": 0,
        "failure_reason": str(failure_reason or ""),
        "follow_exit_code_allowed": bool(gate.get("follow_exit_code_allowed")),
        "follow_exit_code_allow_reason": str(gate.get("follow_exit_code_allow_reason") or ""),
        "follow_exit_code_block_reason": str(gate.get("follow_exit_code_block_reason") or ""),
        "allowed_follow_exit_codes": list(gate.get("allowed_follow_exit_codes") or [0, 97]),
        "safe_partial_follow_exit_code": int(gate.get("safe_partial_follow_exit_code") or 97),
    }
    if surface_prep:
        summary.update(surface_prep)
    log(
        "info",
        "follow_to_unfollow_handoff_real_skipped",
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        skip_reason=summary["skip_reason"],
        real_enabled=bool(real_enabled),
        handoff_would_run=bool(diagnostic.get("handoff_would_run")),
        follow_exit_code=follow_exit_code,
        unfollow_enabled=bool(diagnostic.get("unfollow_enabled")),
        unfollow_mode=str(diagnostic.get("unfollow_mode") or ""),
        has_pending_unfollow=bool(diagnostic.get("has_pending_unfollow")),
        real_max_actions=int(real_max_actions_effective),
        real_max_actions_requested=int(real_max_actions_requested),
        real_max_actions_effective=int(real_max_actions_effective),
        follow_exit_code_allowed=summary["follow_exit_code_allowed"],
        follow_exit_code_allow_reason=summary["follow_exit_code_allow_reason"],
        follow_exit_code_block_reason=summary["follow_exit_code_block_reason"],
        allowed_follow_exit_codes=summary["allowed_follow_exit_codes"],
        safe_partial_follow_exit_code=summary["safe_partial_follow_exit_code"],
        failure_reason=summary["failure_reason"] or None,
    )
    return summary


def _follow_to_unfollow_real_skip_reason(
    *,
    account_id: str,
    account_username: str,
    follow_exit_code: int | None,
    diagnostic: dict[str, Any],
    real_max_actions_effective: int,
    follow_exit_gate: dict[str, Any] | None = None,
) -> str:
    gate = dict(follow_exit_gate or {})
    if not str(account_id or "").strip() or not str(account_username or "").strip():
        return "missing_account_context"
    if not bool(gate.get("follow_exit_code_allowed")):
        return str(gate.get("follow_exit_code_block_reason") or "follow_exit_code_not_allowed_h3_real")
    if not bool(diagnostic.get("unfollow_enabled")):
        return "unfollow_disabled"
    mode = str(diagnostic.get("unfollow_mode") or "")
    is_unfollow_any = _is_unfollow_any_mode(mode)
    if not _h3_supports_unfollow_mode(mode):
        return "unfollow_skipped_mode_not_supported_for_h3_real"
    if int(real_max_actions_effective) < 1:
        return "unfollow_any_cap_exhausted" if is_unfollow_any else "real_max_actions_invalid"
    if not is_unfollow_any and not bool(diagnostic.get("has_pending_unfollow")):
        return "unfollow_skipped_no_safe_candidate"
    if not bool(diagnostic.get("handoff_would_run")):
        return str(diagnostic.get("handoff_skip_reason") or "handoff_gates_not_met")
    return ""


def _evaluate_h3_follow_exit_code_gate(
    *,
    account_id: str,
    account_username: str,
    follow_exit_code: int | None,
    diagnostic: dict[str, Any],
    real_max_actions_effective: int,
    business_action_deadline: str | None = None,
    business_session_id: str | None = None,
    request_id: str | None = None,
    session_attempt: int = 1,
    generation: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    allowed_codes = [0, 53, 97]
    out: dict[str, Any] = {
        "follow_exit_code": follow_exit_code,
        "follow_exit_code_allowed": False,
        "follow_exit_code_allow_reason": "",
        "follow_exit_code_block_reason": "",
        "allowed_follow_exit_codes": allowed_codes,
        "safe_partial_follow_exit_code": 97,
        "follow_phase_executed": True,
        "follows_completed_count": None,
        "follow_session_outcome": "",
        "follow_stop_reason": "",
    }
    if bool(diagnostic.get("unfollow_only_resume_authorized")):
        out.update(
            {
                "follow_exit_code_allowed": True,
                "follow_exit_code_allow_reason": "auto_restart_unfollow_only_resume",
                "follow_phase_executed": False,
            }
        )
        return out
    if follow_exit_code == 0:
        out.update(
            {
                "follow_exit_code_allowed": True,
                "follow_exit_code_allow_reason": "follow_completed",
            }
        )
        return out
    if follow_exit_code not in (53, 97):
        out["follow_exit_code_block_reason"] = "follow_exit_code_not_allowed_h3_real"
        return out

    if follow_exit_code in (53, 97):
        point_d = _evaluate_follow_partial_unfollow_handoff(
            account_id=account_id,
            account_username=account_username,
            run_id=str(diagnostic.get("run_id") or "") or None,
            business_session_id=business_session_id,
            request_id=request_id,
            session_attempt=session_attempt,
            generation=generation,
            follow_outcome=dict(diagnostic.get("follow_outcome") or {}),
            diagnostic=diagnostic,
            real_max_actions_effective=real_max_actions_effective,
            business_action_deadline=business_action_deadline,
            now=now,
        )
        out["follow_partial_handoff"] = point_d
        out["deadline_remaining_seconds"] = point_d.get(
            "deadline_remaining_seconds"
        )
        out["safe_handoff_boundary_source"] = point_d.get(
            "safe_handoff_boundary_source"
        )
        if point_d.get("allowed") is not True:
            out["follow_exit_code_block_reason"] = str(
                point_d.get("block_reason") or "follow_partial_handoff_blocked"
            )
            return out
        out.update(
            {
                "follow_exit_code_allowed": True,
                "follow_exit_code_allow_reason": str(
                    point_d.get("follow_termination_validation_reason")
                    or "follow_partial_safe_for_unfollow"
                ),
            }
        )
        return out


def _canonical_global_unfollow_handoff_blockers(
    diagnostic: dict[str, Any],
) -> list[str]:
    """Consume structured canonical blockers only; never infer from log text."""
    raw = diagnostic.get("canonical_global_blockers")
    blockers: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        for value in raw:
            reason = str(value or "").strip()
            if reason and reason not in blockers:
                blockers.append(reason)
    global_safety_reason = str(
        diagnostic.get("global_safety_reason") or ""
    ).strip()
    if global_safety_reason and global_safety_reason not in blockers:
        blockers.append(global_safety_reason)
    platform_state = str(diagnostic.get("platform_state") or "").strip().lower()
    if platform_state in {"challenge", "restriction", "restricted", "blocked"}:
        reason = f"unsafe_follow_signal_{platform_state}"
        if reason not in blockers:
            blockers.append(reason)
    return blockers


def _follow_partial_unfollow_time_budget(
    *,
    business_action_deadline: str | None,
    executable_count: int,
    max_actions: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Pure Stage-B entry budget using the existing deadline and Unfollow P90."""
    raw = str(business_action_deadline or "").strip()
    estimated_actions = max(1, min(max(0, executable_count), max(0, max_actions)))
    estimated_seconds = float(estimated_actions * HISTORICAL_ACTION_P90_SECONDS)
    if not raw:
        return {
            "allowed": True,
            "deadline_source": "existing_runtime_deadline_fallback",
            "deadline_remaining_seconds": None,
            "estimated_phase_seconds": estimated_seconds,
        }
    try:
        deadline = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return {
            "allowed": False,
            "deadline_source": "invalid_scheduler_business_action_deadline",
            "deadline_remaining_seconds": 0.0,
            "estimated_phase_seconds": estimated_seconds,
        }
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    remaining = max(
        0.0,
        (deadline.astimezone(timezone.utc) - current.astimezone(timezone.utc)).total_seconds(),
    )
    return {
        "allowed": remaining >= estimated_seconds,
        "deadline_source": "scheduler_business_action_deadline",
        "deadline_remaining_seconds": round(remaining, 3),
        "estimated_phase_seconds": estimated_seconds,
    }


def _evaluate_follow_partial_unfollow_handoff(
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    business_session_id: str | None,
    follow_outcome: dict[str, Any],
    diagnostic: dict[str, Any],
    real_max_actions_effective: int,
    business_action_deadline: str | None,
    request_id: str | None = None,
    session_attempt: int = 1,
    generation: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Single Point-D decision: preserve Follow, independently gate Unfollow."""
    valid, validation_reason = validate_follow_termination_decision(
        follow_outcome,
        expected_exit_code=int(follow_outcome.get("exit_code") or 53),
        expected_account_id=account_id,
        expected_request_id=str(request_id or ""),
        expected_run_id=str(run_id or ""),
        expected_business_session_id=str(business_session_id or ""),
        expected_attempt_id=str(session_attempt or 1),
        expected_generation=str(generation or session_attempt or 1),
    )
    executable_count = max(0, int(diagnostic.get("pending_unfollow_count") or 0))
    mode = str(diagnostic.get("unfollow_mode") or "")
    is_unfollow_any = _is_unfollow_any_mode(mode)
    time_budget = _follow_partial_unfollow_time_budget(
        business_action_deadline=business_action_deadline,
        executable_count=(real_max_actions_effective if is_unfollow_any else executable_count),
        max_actions=real_max_actions_effective,
        now=now,
    )
    blockers = _canonical_global_unfollow_handoff_blockers(diagnostic)
    if not valid:
        blockers.append("follow_termination_decision_invalid")
    if not str(account_id or "").strip() or not str(account_username or "").strip():
        blockers.append("missing_account_context")
    if not bool(diagnostic.get("handoff_would_run")):
        blockers.append(
            str(diagnostic.get("handoff_skip_reason") or "handoff_gates_not_met")
        )
    if not bool(diagnostic.get("unfollow_enabled")):
        blockers.append("unfollow_disabled")
    if not _h3_supports_unfollow_mode(mode):
        blockers.append("unfollow_skipped_mode_not_supported_for_h3_real")
    if not is_unfollow_any and executable_count <= 0:
        blockers.append("unfollow_skipped_no_safe_candidate")
    if int(real_max_actions_effective) < 1:
        blockers.append("unfollow_any_cap_exhausted" if is_unfollow_any else "real_max_actions_invalid")
    if time_budget.get("allowed") is not True:
        blockers.append("insufficient_safe_business_time")

    unique_blockers = list(dict.fromkeys(reason for reason in blockers if reason))
    allowed = not unique_blockers
    return {
        "schema": "FOLLOW_PARTIAL_UNFOLLOW_HANDOFF_V1",
        "allowed": allowed,
        "decision": "enter_unfollow" if allowed else "block_unfollow",
        "block_reason": "" if allowed else unique_blockers[0],
        "block_reasons": unique_blockers,
        "follow_termination_validation_reason": validation_reason,
        "account_id": str(account_id or ""),
        "run_id": run_id,
        "business_session_id": str(business_session_id or "") or None,
        "follow_decision_version": follow_outcome.get("schema_version"),
        "safe_boundary": follow_outcome.get("safe_boundary") is True,
        "safe_handoff_boundary_source": (
            "follow_termination_decision.safe_boundary:return_ct_exact_or_canonical_stable_boundary"
            if valid
            else "unproved"
        ),
        "post_follow_recovery_still_pending": valid,
        "new_follow_allowed": False,
        "unfollow_enabled": bool(diagnostic.get("unfollow_enabled")),
        "unfollow_executable_count": executable_count,
        "deadline_remaining_seconds": time_budget.get("deadline_remaining_seconds"),
        "estimated_phase_seconds": time_budget.get("estimated_phase_seconds"),
        "deadline_source": time_budget.get("deadline_source"),
        "global_stop": bool(_canonical_global_unfollow_handoff_blockers(diagnostic)),
    }


def _run_follow_to_unfollow_real(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    follow_exit_code: int | None,
    follow_total_ms: float,
    diagnostic: dict[str, Any],
    business_action_deadline: str | None = None,
    outreach_reserve_seconds: int = 0,
    resume_checkpoint: dict[str, Any] | None = None,
    quota_remaining_hint: int | None = None,
    request_id: str | None = None,
    business_session_id: str | None = None,
    session_attempt: int = 1,
    previous_run_id: str | None = None,
    worker_sha: str | None = None,
) -> dict[str, Any]:
    """H3 only: explicit real Unfollow handoff with a hard low cap."""
    t0 = time.perf_counter()
    aid = str(account_id or "").strip()
    uname = str(account_username or "").strip()
    mode = str(diagnostic.get("unfollow_mode") or "")
    pending_count = int(diagnostic.get("pending_unfollow_count") or 0)
    real_max_requested = _follow_to_unfollow_real_max_actions_requested()
    runtime_cap_resolution = _resolve_follow_to_unfollow_runtime_cap(aid)
    real_hard_max = int(runtime_cap_resolution.get("runtime_hard_cap") or _follow_to_unfollow_real_hard_max())
    real_max_effective = int(runtime_cap_resolution.get("runtime_cap") or 0)
    surface_prep: dict[str, Any] = {}
    follow_exit_gate = _evaluate_h3_follow_exit_code_gate(
        account_id=aid,
        account_username=uname,
        follow_exit_code=follow_exit_code,
        diagnostic=diagnostic,
        real_max_actions_effective=real_max_effective,
        business_action_deadline=business_action_deadline,
        business_session_id=business_session_id,
        request_id=request_id,
        session_attempt=session_attempt,
        generation=str(session_attempt or 1),
    )
    point_d_handoff = dict(follow_exit_gate.get("follow_partial_handoff") or {})
    if follow_exit_code == 53:
        log(
            "info",
            "follow_partial_handoff_evaluated",
            account_id=aid,
            run_id=run_id,
            business_session_id=str(business_session_id or "") or None,
            follow_decision_version=point_d_handoff.get("follow_decision_version"),
            safe_boundary=point_d_handoff.get("safe_boundary"),
            safe_handoff_boundary_source=point_d_handoff.get("safe_handoff_boundary_source"),
            unfollow_enabled=point_d_handoff.get("unfollow_enabled"),
            unfollow_executable_count=point_d_handoff.get("unfollow_executable_count"),
            deadline_remaining_seconds=point_d_handoff.get("deadline_remaining_seconds"),
            block_reason=point_d_handoff.get("block_reason"),
        )
        log(
            "info" if point_d_handoff.get("allowed") is True else "warning",
            (
                "follow_partial_handoff_to_unfollow"
                if point_d_handoff.get("allowed") is True
                else "follow_partial_handoff_blocked"
            ),
            account_id=aid,
            run_id=run_id,
            business_session_id=str(business_session_id or "") or None,
            follow_decision_version=point_d_handoff.get("follow_decision_version"),
            safe_boundary=point_d_handoff.get("safe_boundary"),
            safe_handoff_boundary_source=point_d_handoff.get("safe_handoff_boundary_source"),
            unfollow_enabled=point_d_handoff.get("unfollow_enabled"),
            unfollow_executable_count=point_d_handoff.get("unfollow_executable_count"),
            deadline_remaining_seconds=point_d_handoff.get("deadline_remaining_seconds"),
            block_reason=point_d_handoff.get("block_reason"),
        )

    log(
        "info",
        "follow_to_unfollow_handoff_real_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        previous_phase="follow",
        follow_exit_code=follow_exit_code,
        follow_total_ms=round(float(follow_total_ms), 2),
        unfollow_mode=mode,
        pending_unfollow_count=pending_count,
        real_max_actions=int(real_max_effective),
        real_max_actions_requested=int(real_max_requested),
        real_hard_max=int(real_hard_max),
        real_max_actions_effective=int(real_max_effective),
        runtime_cap_mode=str(runtime_cap_resolution.get("runtime_cap_mode") or ""),
        runtime_cap_source=str(runtime_cap_resolution.get("runtime_cap_source") or ""),
        surface_prep_required=True,
    )
    log(
        "info",
        "follow_to_unfollow_handoff_follow_exit_code_evaluated",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        follow_exit_code=follow_exit_code,
        follow_exit_code_allowed=bool(follow_exit_gate.get("follow_exit_code_allowed")),
        follow_exit_code_allow_reason=str(follow_exit_gate.get("follow_exit_code_allow_reason") or ""),
        follow_exit_code_block_reason=str(follow_exit_gate.get("follow_exit_code_block_reason") or ""),
        allowed_follow_exit_codes=list(follow_exit_gate.get("allowed_follow_exit_codes") or [0, 97]),
        safe_partial_follow_exit_code=int(follow_exit_gate.get("safe_partial_follow_exit_code") or 97),
        follow_phase_executed=bool(follow_exit_gate.get("follow_phase_executed")),
        follows_completed_count=follow_exit_gate.get("follows_completed_count"),
        follow_session_outcome=str(follow_exit_gate.get("follow_session_outcome") or ""),
        follow_stop_reason=str(follow_exit_gate.get("follow_stop_reason") or ""),
    )

    skip_reason = _follow_to_unfollow_real_skip_reason(
        account_id=aid,
        account_username=uname,
        follow_exit_code=follow_exit_code,
        diagnostic=diagnostic,
        real_max_actions_effective=real_max_effective,
        follow_exit_gate=follow_exit_gate,
    )
    if skip_reason:
        return _skip_follow_to_unfollow_real(
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            real_enabled=True,
            skip_reason=skip_reason,
            diagnostic=diagnostic,
            follow_exit_code=follow_exit_code,
            real_max_actions_requested=real_max_requested,
            real_max_actions_effective=real_max_effective,
            real_hard_max=real_hard_max,
            follow_exit_gate=follow_exit_gate,
        )

    try:
        surface_prep = _prepare_follow_to_unfollow_probe_surface(
            d,
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            strict_handoff=True,
            request_id=request_id,
            business_action_deadline=business_action_deadline,
            outreach_reserve_seconds=outreach_reserve_seconds,
        )
        if not bool(surface_prep.get("surface_prep_ok")):
            surface_skip_reason = (
                "unfollow_any_surface_unavailable"
                if _is_unfollow_any_mode(mode)
                else "surface_prep_failed"
            )
            return _skip_follow_to_unfollow_real(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                real_enabled=True,
                skip_reason=surface_skip_reason,
                diagnostic=diagnostic,
                follow_exit_code=follow_exit_code,
                real_max_actions_requested=real_max_requested,
                real_max_actions_effective=real_max_effective,
                real_hard_max=real_hard_max,
                follow_exit_gate=follow_exit_gate,
                failure_reason=str(
                    surface_prep.get("surface_prep_failure_reason")
                    or "surface_prep_failed"
                ),
                surface_prep=surface_prep,
            )

        exit_code = run_unfollow_session(
            d,
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            dry_probe_only=False,
            real_action_enabled_override=True,
            real_action_max_override=real_max_effective,
            business_action_deadline=business_action_deadline,
            outreach_reserve_seconds=outreach_reserve_seconds,
            resume_checkpoint=resume_checkpoint,
            quota_remaining_hint=quota_remaining_hint,
            request_id=request_id,
            business_session_id=business_session_id,
            session_attempt=session_attempt,
            worker_sha=worker_sha,
        )
        unfollow_summary = get_last_unfollow_session_probe_summary()
        out = _real_summary_from_unfollow_summary(
            enabled=True,
            executed=True,
            exit_code=int(exit_code),
            unfollow_summary=unfollow_summary,
            real_max_actions_requested=real_max_requested,
            real_max_actions_effective=real_max_effective,
            real_hard_max=real_hard_max,
            follow_exit_gate=follow_exit_gate,
        )
        out.update(surface_prep)
        out["total_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        if int(out.get("unfollow_actions_sent") or 0) > int(out.get("real_max_actions_effective") or 0):
            out["status"] = "failed_real_actions_cap_exceeded"
            out["failure_reason"] = "real_actions_cap_exceeded"
            log(
                "error",
                "follow_to_unfollow_handoff_real_failed",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                status=out["status"],
                failure_reason=out["failure_reason"],
                unfollow_actions_sent=out.get("unfollow_actions_sent"),
                real_max_actions=int(real_max_effective),
            )

        log(
            "info",
            "follow_to_unfollow_handoff_real_completed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            status=out.get("status"),
            exit_code=out.get("exit_code"),
            unfollow_actions_sent=out.get("unfollow_actions_sent"),
            unfollow_actions_verified=out.get("unfollow_actions_verified"),
            unfollow_actions_failed=out.get("unfollow_actions_failed"),
            unfollow_results_persisted_count=out.get("unfollow_results_persisted_count"),
            following_surface_ok=out.get("following_surface_ok"),
            visible_rows_count=out.get("visible_rows_count"),
            visible_plan_matches_count=out.get("visible_plan_matches_count"),
            failure_reason=out.get("failure_reason"),
            total_ms=out.get("total_ms"),
            real_max_actions=out.get("real_max_actions"),
            real_max_actions_requested=out.get("real_max_actions_requested"),
            real_hard_max=out.get("real_hard_max"),
            real_max_actions_effective=out.get("real_max_actions_effective"),
            follow_exit_code_allowed=out.get("follow_exit_code_allowed"),
            follow_exit_code_allow_reason=out.get("follow_exit_code_allow_reason"),
            follow_exit_code_block_reason=out.get("follow_exit_code_block_reason"),
            surface_prep_attempted=out.get("surface_prep_attempted"),
            surface_prep_ok=out.get("surface_prep_ok"),
        )
        return out
    except Exception as e:
        progress = get_last_unfollow_session_probe_summary()
        progress_is_current_run = (
            str(progress.get("run_id") or "").strip() == str(run_id or "").strip()
        )
        if progress_is_current_run:
            progress = {
                **progress,
                "previous_run_id": str(previous_run_id or "").strip() or None,
            }
        preserved = _exception_summary_preserving_unfollow_progress(
            progress=progress if progress_is_current_run else {},
            error=e,
            real_max_actions_requested=real_max_requested,
            real_max_actions_effective=real_max_effective,
            real_hard_max=real_hard_max,
            follow_exit_gate=follow_exit_gate,
        )
        out = {
            **preserved,
            "enabled": True,
            "executed": True,
            "probe_only": False,
            "status": "failed_exception",
            "exit_code": 1,
            "real_max_actions": int(real_max_effective),
            "real_max_actions_requested": int(real_max_requested),
            "real_hard_max": int(real_hard_max),
            "real_max_actions_effective": int(real_max_effective),
            "follow_exit_code_allowed": bool(follow_exit_gate.get("follow_exit_code_allowed")),
            "follow_exit_code_allow_reason": str(follow_exit_gate.get("follow_exit_code_allow_reason") or ""),
            "follow_exit_code_block_reason": str(follow_exit_gate.get("follow_exit_code_block_reason") or ""),
            "allowed_follow_exit_codes": list(follow_exit_gate.get("allowed_follow_exit_codes") or [0, 97]),
            "safe_partial_follow_exit_code": int(follow_exit_gate.get("safe_partial_follow_exit_code") or 97),
            "unfollow_actions_failed": int(preserved.get("unfollow_actions_failed") or 0),
            "failure_reason": str(e),
            "first_causal_reason": str(e),
            "final_exception": preserved.get("final_exception"),
            "exception_summary_preserved": progress_is_current_run,
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            **surface_prep,
        }
        log(
            "error",
            "follow_to_unfollow_handoff_real_failed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            status=out["status"],
            failure_reason=out["failure_reason"],
            unfollow_actions_sent=out.get("unfollow_actions_sent"),
            unfollow_actions_verified=out.get("unfollow_actions_verified"),
            unfollow_results_persisted_count=out.get("unfollow_results_persisted_count"),
            exception_summary_preserved=out.get("exception_summary_preserved"),
            real_max_actions=int(real_max_effective),
            surface_prep_attempted=out.get("surface_prep_attempted"),
            surface_prep_ok=out.get("surface_prep_ok"),
            total_ms=out["total_ms"],
        )
        return out


def _run_follow_to_unfollow_probe(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    follow_exit_code: int | None,
    follow_total_ms: float,
    diagnostic: dict[str, Any],
) -> dict[str, Any]:
    """H2 only: forced Unfollow probe. Never dispatches real Unfollow."""
    t0 = time.perf_counter()
    aid = str(account_id or "").strip()
    uname = str(account_username or "").strip()
    mode = str(diagnostic.get("unfollow_mode") or "")
    pending_count = int(diagnostic.get("pending_unfollow_count") or 0)
    surface_prep: dict[str, Any] = {}

    log(
        "info",
        "follow_to_unfollow_handoff_probe_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        previous_phase="follow",
        follow_exit_code=follow_exit_code,
        follow_total_ms=round(float(follow_total_ms), 2),
        unfollow_mode=mode,
        pending_unfollow_count=pending_count,
        probe_only=True,
    )

    try:
        surface_prep = _prepare_follow_to_unfollow_probe_surface(
            d,
            account_id=aid,
            account_username=uname,
            run_id=run_id,
        )
        if not bool(surface_prep.get("surface_prep_ok")):
            out = {
                "enabled": True,
                "executed": False,
                "probe_only": True,
                "status": "skipped",
                "exit_code": None,
                "following_surface_ok": False,
                "visible_rows_count": 0,
                "visible_plan_matches_count": 0,
                "unfollow_actions_sent": 0,
                "unfollow_actions_verified": 0,
                "failure_reason": str(
                    surface_prep.get("surface_prep_failure_reason")
                    or "surface_prep_failed"
                ),
                "skip_reason": "surface_prep_failed",
                "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                **surface_prep,
            }
            log(
                "info",
                "follow_to_unfollow_handoff_probe_skipped",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                skip_reason=out["skip_reason"],
                failure_reason=out["failure_reason"],
                probe_only=True,
                surface_prep_attempted=out.get("surface_prep_attempted"),
                surface_prep_ok=out.get("surface_prep_ok"),
                surface_prep_method=out.get("surface_prep_method"),
                surface_prep_ms=out.get("surface_prep_ms"),
                surface_prep_failure_reason=out.get("surface_prep_failure_reason"),
                unfollow_actions_sent=0,
            )
            return out

        # Protection H2: call the low-level probe API with dry_probe_only=True.
        exit_code = run_unfollow_session(
            d,
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            dry_probe_only=True,
        )
        unfollow_summary = get_last_unfollow_session_probe_summary()
        out = _probe_summary_from_unfollow_summary(
            enabled=True,
            executed=True,
            probe_only=True,
            exit_code=int(exit_code),
            unfollow_summary=unfollow_summary,
        )
        out.update(surface_prep)
        out["total_ms"] = float(unfollow_summary.get("total_ms") or round((time.perf_counter() - t0) * 1000.0, 2))
        if int(out.get("unfollow_actions_sent") or 0) != 0:
            out["status"] = "failed_probe_actions_sent_nonzero"
            out["failure_reason"] = "probe_actions_sent_nonzero"
            log(
                "error",
                "follow_to_unfollow_handoff_probe_failed",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                probe_only=True,
                failure_reason=out["failure_reason"],
                unfollow_actions_sent=out.get("unfollow_actions_sent"),
            )
        log(
            "info",
            "follow_to_unfollow_handoff_probe_completed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            probe_only=True,
            status=out.get("status"),
            exit_code=out.get("exit_code"),
            following_surface_ok=out.get("following_surface_ok"),
            visible_rows_count=out.get("visible_rows_count"),
            visible_plan_matches_count=out.get("visible_plan_matches_count"),
            unfollow_actions_sent=out.get("unfollow_actions_sent"),
            unfollow_actions_verified=out.get("unfollow_actions_verified"),
            failure_reason=out.get("failure_reason"),
            surface_prep_attempted=out.get("surface_prep_attempted"),
            surface_prep_ok=out.get("surface_prep_ok"),
            surface_prep_method=out.get("surface_prep_method"),
            surface_prep_ms=out.get("surface_prep_ms"),
            surface_prep_failure_reason=out.get("surface_prep_failure_reason"),
            total_ms=out.get("total_ms"),
        )
        return out
    except Exception as e:
        out = {
            "enabled": True,
            "executed": True,
            "probe_only": True,
            "status": "failed_exception",
            "exit_code": 1,
            "following_surface_ok": False,
            "visible_rows_count": 0,
            "visible_plan_matches_count": 0,
            "unfollow_actions_sent": 0,
            "unfollow_actions_verified": 0,
            "failure_reason": str(e),
            "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            **surface_prep,
        }
        log(
            "error",
            "follow_to_unfollow_handoff_probe_failed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            probe_only=True,
            status=out["status"],
            failure_reason=out["failure_reason"],
            surface_prep_attempted=out.get("surface_prep_attempted"),
            surface_prep_ok=out.get("surface_prep_ok"),
            surface_prep_method=out.get("surface_prep_method"),
            surface_prep_ms=out.get("surface_prep_ms"),
            surface_prep_failure_reason=out.get("surface_prep_failure_reason"),
            unfollow_actions_sent=0,
            total_ms=out["total_ms"],
        )
        return out


def _canonical_terminal_lineage(
    *,
    resume_policy: dict[str, Any] | None,
    run_request_id: str | None,
    supplied_business_session_id: str | None,
    run_id: str | None,
    default_attempt_id: int,
) -> dict[str, Any]:
    policy = dict(resume_policy or {})
    request = str(
        run_request_id
        or policy.get("request_id")
        or policy.get("parent_request_id")
        or ""
    ).strip()
    root = str(
        policy.get("root_business_session_id")
        or policy.get("business_session_id")
        or run_request_id
        or supplied_business_session_id
        or policy.get("prior_run_id")
        or run_id
        or ""
    ).strip()
    parent = str(
        policy.get("parent_request_id")
        or policy.get("request_id")
        or request
        or ""
    ).strip()
    attempt = int(
        policy.get("execution_attempt_no")
        or policy.get("attempt_id")
        or default_attempt_id
        or 1
    )
    return {
        "root_business_session_id": root,
        "business_session_id": root,
        "parent_request_id": parent or None,
        "request_id": request or None,
        "execution_attempt_no": attempt,
        "attempt_id": attempt,
        "current_attempt_id": attempt,
        "retry_index": attempt - 1,
    }


def run_account_session(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    source_profile_username: str,
    run_followers_list_engine_session: FollowEngineRunner,
    supabase_mode: bool,
    warm_session_used: bool,
    force_stop_used: bool,
    target_id: str | None = None,
    follow_targets: list[dict[str, Any]] | None = None,
    max_follow_targets_per_run: int | None = None,
    max_follows_per_target_per_run: int | None = None,
    fast_rotate_to_next_target_from_followers: FastRotationRunner | None = None,
    auto_restart_resume_policy: dict[str, Any] | None = None,
    target_followers_resume_source_request_id: str | None = None,
    business_action_deadline: str | None = None,
    run_request_id: str | None = None,
    follow60_canary_active: bool = False,
    follow60_canary_control: dict[str, Any] | None = None,
    follow60_attempt_id: int = 1,
    business_session_id: str | None = None,
    follow60_mainline_active: bool = False,
    follow60_business_session_binding: dict[str, Any] | None = None,
    worker_runtime_identity: WorkerRuntimeIdentity | None = None,
    verified_current_account_username: str | None = None,
) -> int:
    global _LAST_ACCOUNT_SESSION_SUMMARY
    _LAST_ACCOUNT_SESSION_SUMMARY = {}
    t0 = time.perf_counter()
    aid = str(account_id or "").strip()
    uname = str(account_username or "").strip()
    src = str(source_profile_username or "").strip()
    tid = str(target_id or "").strip()

    log(
        "info",
        "account_session_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        followers_source_username=src or None,
        target_id=tid or None,
    )

    stop_code = _abort_if_operator_stop_requested(account_id=aid, run_id=run_id, phase="session_start")
    if stop_code is not None:
        log(
            "info",
            "account_session_summary",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            total_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            session_status="stopped",
            transition_reason="operator_stop_requested",
        )
        return stop_code

    commercial_policy_revision = load_account_commercial_policy_revision(aid) or {}
    session_policy_revision = str(commercial_policy_revision.get("revision_token") or "").strip() or None
    (
        target_availability_tenant_id,
        target_availability_scope_rejection_reason,
    ) = _resolve_target_availability_tenant_once(
        aid,
        run_id=run_id,
        commercial_policy_revision=commercial_policy_revision,
    )

    t_settings_load = time.perf_counter()
    if not src:
        log("error", "account_session_aborted", reason="missing_followers_source_username")
        log(
            "info",
            "account_session_summary",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            total_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            session_status="failed",
            transition_reason="missing_followers_source_username",
            welcome_enabled=False,
            welcome_phase_executed=False,
            follow_phase_executed=False,
            follow_phase_skipped_reason="missing_followers_source_username",
        )
        return 1

    settings: dict[str, Any] = {}
    try:
        settings = supabase_client.get_account_dm_settings(aid) or {}
    except Exception as e:
        log("error", "account_session_settings_load_failed", error=str(e))
    _startup_timing_log(
        "startup_timing_target_selection_completed",
        t_settings_load,
        phase="target_settings",
        substep="account_dm_settings_load",
        source="account_session_orchestrator",
        cache_hit=False,
        reused_signal=False,
        duplicate_detected=False,
        account_id=aid,
        run_id=run_id,
        settings_loaded=bool(settings),
    )

    welcome_enabled = bool(settings.get("welcome_enabled"))
    if auto_restart_resume_policy:
        from auto_restart_runtime import phase_enabled

        welcome_enabled = phase_enabled("welcome", default=welcome_enabled, policy=auto_restart_resume_policy)
        log(
            "info",
            "auto_restart_resume_policy_applied",
            account_id=aid,
            run_id=run_id,
            prior_run_id=auto_restart_resume_policy.get("prior_run_id"),
            phases_to_run=auto_restart_resume_policy.get("phases_to_run"),
        )
    resume_phases = dict((auto_restart_resume_policy or {}).get("phases_to_run") or {})
    resume_phase_gate = _resolve_auto_restart_follow_phase_gate(
        default_run_follow=True,
        policy=auto_restart_resume_policy,
    )
    unfollow_only_resume = bool(resume_phase_gate["unfollow_only_resume"])
    real_send_enabled, real_send_source = resolve_welcome_dm_real_send_enabled()

    welcome_phase_executed = False
    welcome_bypass_reason: str | None = None
    welcome_exit_code = 0
    welcome_session_status = "skipped"
    welcome_t0 = welcome_t1 = 0.0
    scan_summary: dict[str, Any] = {}
    sender_summary: dict[str, Any] = {}

    if not welcome_enabled:
        welcome_bypass_reason = "welcome_disabled"
        log(
            "info",
            "account_session_welcome_bypassed",
            account_id=aid,
            run_id=run_id,
            reason=welcome_bypass_reason,
        )
    elif _transition_buffer_blocks_business_actions():
        welcome_bypass_reason = SESSION_TRANSITION_BUFFER_ACTIVE_REASON
        welcome_session_status = "skipped"
        log(
            "info",
            "account_session_welcome_bypassed",
            account_id=aid,
            run_id=run_id,
            reason=welcome_bypass_reason,
        )
    elif commercial_policy_boundary_blocks_phase(
        aid,
        bound_revision=session_policy_revision,
        run_id=run_id,
        boundary="before_welcome_phase",
    ):
        welcome_bypass_reason = "commercial_policy_revision_changed"
        welcome_session_status = "skipped"
        log(
            "info",
            "account_session_welcome_bypassed",
            account_id=aid,
            run_id=run_id,
            reason=welcome_bypass_reason,
        )
    elif not real_send_enabled:
        welcome_bypass_reason = "welcome_real_send_disabled"
        welcome_session_status = "failed"
        log(
            "error",
            "account_session_welcome_blocked",
            account_id=aid,
            run_id=run_id,
            reason=welcome_bypass_reason,
            real_send_source=real_send_source,
        )
    else:
        welcome_phase_executed = True
        log(
            "info",
            "account_session_welcome_phase_started",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
        )
        welcome_t0 = time.perf_counter()
        welcome_exit_code = dispatch_welcome_session_send(
            d,
            account_id=aid,
            account_username=uname,
            run_id=run_id,
        )
        welcome_t1 = time.perf_counter()
        scan_summary = get_last_welcome_scan_summary()
        sender_summary = get_last_welcome_list_sender_summary()
        scan_code = 0 if str(scan_summary.get("status") or "") == "success" else 1
        sender_blocked = str(sender_summary.get("sender_status") or "") == "blocked_disabled"
        welcome_session_status = _welcome_session_status_label(
            scan_code,
            welcome_exit_code,
            sender_blocked=sender_blocked,
            sender_status=str(sender_summary.get("sender_status") or ""),
        )
        log(
            "info",
            "account_session_welcome_phase_completed",
            account_id=aid,
            run_id=run_id,
            welcome_exit_code=welcome_exit_code,
            welcome_session_status=welcome_session_status,
            welcome_scan_status=scan_summary.get("status"),
            welcome_sender_status=sender_summary.get("sender_status"),
            welcome_sender_jobs_sent_count=sender_summary.get("jobs_sent_count"),
            welcome_sender_jobs_failed_count=sender_summary.get("jobs_failed_count"),
            welcome_total_ms=round((welcome_t1 - welcome_t0) * 1000.0, 2),
        )

    if _ack_scheduled_stop_at_phase_boundary(
        phase="welcome",
        boundary="after_welcome_terminal_before_follow",
    ):
        return 0

    follow_phase_executed = False
    follow_phase_skipped_reason: str | None = None
    follow_exit_code: int | None = None
    follow_t0 = follow_t1 = 0.0
    follow_engine_summary: dict[str, Any] = {}
    handoff_result: HandoffResult | None = None
    follow_to_unfollow_diagnostic: dict[str, Any] = {}
    follow_to_unfollow_probe: dict[str, Any] = {
        "enabled": _follow_to_unfollow_probe_enabled(),
        "executed": False,
        "probe_only": True,
        "skip_reason": "probe_disabled"
        if not _follow_to_unfollow_probe_enabled()
        else "follow_phase_not_completed",
        "status": "skipped",
        "unfollow_actions_sent": 0,
        "unfollow_actions_verified": 0,
    }
    initial_real_enabled = _follow_to_unfollow_real_enabled(aid)
    initial_real_max_effective = _follow_to_unfollow_real_max_actions_effective(aid)
    follow_to_unfollow_real: dict[str, Any] = {
        "enabled": initial_real_enabled,
        "executed": False,
        "probe_only": False,
        "skip_reason": "real_handoff_disabled"
        if not initial_real_enabled
        else "follow_phase_not_completed",
        "status": "skipped",
        "real_max_actions": initial_real_max_effective,
        "real_max_actions_requested": _follow_to_unfollow_real_max_actions_requested(),
        "real_hard_max": _follow_to_unfollow_real_hard_max(),
        "real_max_actions_effective": initial_real_max_effective,
        "follow_exit_code_allowed": False,
        "follow_exit_code_allow_reason": "",
        "follow_exit_code_block_reason": "",
        "allowed_follow_exit_codes": [0, 97],
        "safe_partial_follow_exit_code": 97,
        "unfollow_actions_sent": 0,
        "unfollow_actions_verified": 0,
        "unfollow_actions_failed": 0,
        "unfollow_results_persisted_count": 0,
    }
    account_session_outreach_addon: dict[str, Any] = _skip_account_session_outreach_addon(
        enabled=_account_session_outreach_addon_enabled(),
        reason="addon_disabled"
        if not _account_session_outreach_addon_enabled()
        else "follow_phase_not_completed",
        max_jobs=_account_session_outreach_addon_max_jobs(),
    )

    run_follow, transition_reason = _should_run_follow_after_welcome(
        welcome_enabled=welcome_enabled,
        real_send_enabled=real_send_enabled,
        welcome_phase_executed=welcome_phase_executed,
        welcome_exit_code=welcome_exit_code,
        scan_summary=scan_summary,
        sender_summary=sender_summary,
        welcome_session_status=welcome_session_status,
    )
    if auto_restart_resume_policy:
        resume_phase_gate = _resolve_auto_restart_follow_phase_gate(
            default_run_follow=run_follow,
            policy=auto_restart_resume_policy,
        )
        run_follow = bool(resume_phase_gate["run_follow"])
        follow_phase_skipped_reason = resume_phase_gate[
            "follow_phase_skipped_reason"
        ]
        unfollow_only_resume = bool(resume_phase_gate["unfollow_only_resume"])
        if bool(resume_phase_gate["follow_quota_authoritative_zero"]):
            follow_engine_summary.update(
                {
                    "follows_completed_count": 0,
                    "follow_processed_count": 0,
                    "follows_goal_effective": 0,
                    "global_follows_goal_effective": 0,
                    "follow_session_outcome": "global_follow_cap_reached",
                    "follow_stop_reason": "global_follow_cap_reached",
                    "candidates_not_scanned_due_to_cap": True,
                }
            )
            merge_follow_outcome(
                follow_engine_summary,
                stable_reason="global_follow_cap_reached",
                verified_actions=0,
                target_actions=0,
                current_target_id=tid or None,
                remaining_target_ids=[],
                safe_boundary=True,
            )
            log(
                "info",
                "account_session_follow_zero_quota_terminalized",
                account_id=aid,
                run_id=run_id,
                stable_reason="global_follow_cap_reached",
                no_follow_ui_action=True,
                unfollow_only_resume=unfollow_only_resume,
                phases_to_run=resume_phases,
            )

    welcome_blocked_follow = not run_follow and welcome_enabled

    if not run_follow:
        if follow_phase_skipped_reason is None:
            follow_phase_skipped_reason = transition_reason
        log(
            "info",
            "account_session_follow_phase_skipped",
            account_id=aid,
            run_id=run_id,
            reason=follow_phase_skipped_reason,
        )
    elif _operator_stop_cancel_requested():
        run_follow = False
        follow_phase_skipped_reason = "operator_stop_requested"
        stop_code = _abort_if_operator_stop_requested(account_id=aid, run_id=run_id, phase="before_follow")
        if stop_code is not None:
            log(
                "info",
                "account_session_summary",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                total_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                session_status="stopped",
                transition_reason="operator_stop_requested",
            )
            return stop_code
        log(
            "info",
            "account_session_follow_phase_skipped",
            account_id=aid,
            run_id=run_id,
            reason=follow_phase_skipped_reason,
        )
    elif _transition_buffer_blocks_business_actions():
        run_follow = False
        follow_phase_skipped_reason = SESSION_TRANSITION_BUFFER_ACTIVE_REASON
        log(
            "info",
            "account_session_follow_phase_skipped",
            account_id=aid,
            run_id=run_id,
            reason=follow_phase_skipped_reason,
        )
    else:
        follow_ready = True
        if welcome_phase_executed:
            handoff_result = prepare_dm_to_follow_handoff(
                d,
                account_username=uname,
                source_profile_username=src,
                welcome_phase_executed=True,
                sender_summary=sender_summary,
            )
            log(
                "info",
                "account_session_handoff_completed",
                account_id=aid,
                run_id=run_id,
                handoff_ok=handoff_result.ok,
                handoff_reason=handoff_result.reason,
                handoff_surface_label=handoff_result.surface_label,
                handoff_prepare_ms=round(handoff_result.prepare_ms, 2),
                handoff_dm_thread_recovered=handoff_result.dm_thread_recovered,
                handoff_followers_surface_ok=handoff_result.followers_surface_ok,
                handoff_resets_applied=handoff_result.resets_applied,
            )
            if not handoff_result.ok:
                follow_ready = False
                follow_phase_skipped_reason = handoff_result.reason
                log(
                    "info",
                    "account_session_follow_phase_skipped",
                    account_id=aid,
                    run_id=run_id,
                    reason=handoff_result.reason,
                    prior_transition_reason=transition_reason,
                )
        if follow_ready:
            if commercial_policy_boundary_blocks_phase(
                aid,
                bound_revision=session_policy_revision,
                run_id=run_id,
                boundary="before_follow_phase",
            ):
                follow_ready = False
                follow_phase_skipped_reason = "commercial_policy_revision_changed"
            log(
                "info",
                "account_session_follow_phase_started",
                account_id=aid,
                run_id=run_id,
                followers_source_username=src,
                target_id=tid or None,
                transition_reason=transition_reason,
                handoff_applied=bool(welcome_phase_executed),
                handoff_reason=(
                    handoff_result.reason if handoff_result is not None else None
                ),
            )
            follow_t0 = time.perf_counter()
            t_rotation_targets = time.perf_counter()
            rotation_targets = _build_follow_rotation_targets(
                follow_targets=follow_targets,
                fallback_source_profile=src,
                fallback_target_id=tid or None,
            )
            _startup_timing_log(
                "startup_timing_target_selection_completed",
                t_rotation_targets,
                phase="target_settings",
                substep="rotation_targets_built",
                source="account_session_orchestrator",
                cache_hit=False,
                reused_signal=bool(follow_targets),
                duplicate_detected=bool(follow_targets),
                account_id=aid,
                run_id=run_id,
                target_count=len(rotation_targets),
            )
            t_rotation_settings = time.perf_counter()
            rotation_settings = _resolve_follow_source_rotation_settings(aid, strict=supabase_mode)
            log(
                "info",
                "follow_source_rotation_settings_loaded",
                account_id=aid,
                run_id=run_id,
                max_follows_per_target_per_run=rotation_settings["max_follows_per_target_per_run"],
                max_targets_per_run=rotation_settings["max_targets_per_run"],
                settings_source=rotation_settings["settings_source"],
                bounds=rotation_settings["bounds"],
            )
            _log_follow_source_rotation_contract_if_needed(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                rotation_settings=rotation_settings,
                supabase_mode=supabase_mode,
            )
            _startup_timing_log(
                "startup_timing_target_selection_completed",
                t_rotation_settings,
                phase="target_settings",
                substep="follow_source_rotation_settings_load",
                source="account_session_orchestrator",
                cache_hit=False,
                reused_signal=False,
                duplicate_detected=False,
                account_id=aid,
                run_id=run_id,
                settings_source=rotation_settings["settings_source"],
            )
            _follow60_rotation_kwargs: dict[str, Any] = {}
            if follow60_canary_active:
                _follow60_rotation_kwargs = {
                    "run_request_id": run_request_id,
                    "follow60_canary_active": True,
                    "follow60_canary_control": follow60_canary_control,
                    "follow60_attempt_id": follow60_attempt_id,
                    "business_session_id": business_session_id,
                }
            elif follow60_mainline_active:
                _follow60_rotation_kwargs = {
                    "run_request_id": run_request_id,
                    "follow60_mainline_active": True,
                    "follow60_business_session_binding": dict(
                        follow60_business_session_binding or {}
                    ),
                    "follow60_attempt_id": follow60_attempt_id,
                    "business_session_id": business_session_id,
                }
                ordering_v2_control_carrier = (
                    _follow60_ordering_v2_runtime_control_carrier(
                        follow60_canary_control
                    )
                )
                if ordering_v2_control_carrier is not None:
                    _follow60_rotation_kwargs["follow60_canary_control"] = (
                        ordering_v2_control_carrier
                    )
            follow_time_handoff = _resolve_follow_time_handoff(
                aid,
                business_action_deadline=business_action_deadline,
            )
            log(
                "info",
                "follow_to_unfollow_time_handoff_resolved",
                account_id=aid,
                run_id=run_id,
                **follow_time_handoff,
            )
            previous_follow_deadline = os.environ.get("FOLLOW_NEW_WORK_DEADLINE")
            if follow_time_handoff.get("follow_new_work_deadline"):
                os.environ["FOLLOW_NEW_WORK_DEADLINE"] = str(
                    follow_time_handoff["follow_new_work_deadline"]
                )
            else:
                os.environ.pop("FOLLOW_NEW_WORK_DEADLINE", None)
            try:
                _identity = worker_runtime_identity
                try:
                    _follow_persistence_settings = (
                        supabase_client.get_account_unfollow_settings(aid) or {}
                    )
                except Exception as exc:
                    log(
                        "error",
                        "account_session_cplus_snapshot_settings_unavailable",
                        account_id=aid,
                        run_id=run_id,
                        reason=type(exc).__name__,
                        device_actions_started=False,
                    )
                    _follow_persistence_settings = {}
                finite_package = {}
                if supabase_mode and not session_policy_revision and (follow60_mainline_active or follow60_canary_active):
                    try:
                        finite_package = supabase_client.get_follow_finite_package_revision(aid) or {}
                    except RuntimeError as exc:
                        log("warning", "follow_finite_package_read_unavailable", account_id=aid,
                            run_id=run_id, reason=type(exc).__name__)
                account_session_snapshot = AccountSessionCPlusSnapshot(
                    schema_version="ACCOUNT_SESSION_CPLUS_SNAPSHOT_V1",
                    created_at=datetime.now(timezone.utc).isoformat(),
                    account_id=aid,
                    request_id=str(run_request_id or ""),
                    run_id=str(run_id or ""),
                    attempt_id=str(follow60_attempt_id or 1),
                    business_session_id=str(business_session_id or ""),
                    worker_runtime_root=str(
                        getattr(_identity, "runtime_root", "") or ""
                    ),
                    worker_full_sha=str(
                        getattr(_identity, "worker_sha", "")
                        or os.environ.get("WORKER_GIT_SHA")
                        or ""
                    ),
                    instagram_package=str(config.INSTAGRAM_PACKAGE or ""),
                    commercial_policy_revision=str(session_policy_revision or finite_package.get("revision_token") or ""),
                    finite_package_ends_at=str(finite_package.get("ends_at") or ""),
                    settings_revision=str(
                        _follow_persistence_settings.get("updated_at") or ""
                    ),
                    resolved_follow_cap=int(
                        _authorized_resume_follow_quota(auto_restart_resume_policy)
                        or 0
                    ),
                    business_action_deadline=str(business_action_deadline or ""),
                    deadline_revision=str(
                        follow_time_handoff.get("business_action_deadline") or ""
                    ),
                    p0c_intent_generation=str(follow60_attempt_id or 1),
                )
                rotation_result = _run_follow_target_rotation(
                    d,
                    verified_current_account_username=verified_current_account_username,
                    account_id=aid,
                    account_username=uname,
                    run_id=run_id,
                    tenant_id=target_availability_tenant_id,
                    target_availability_scope_rejection_reason=target_availability_scope_rejection_reason,
                    follow_targets=rotation_targets,
                    run_followers_list_engine_session=run_followers_list_engine_session,
                    supabase_mode=supabase_mode,
                    warm_session_used=warm_session_used,
                    force_stop_used=force_stop_used,
                    max_targets_per_run=(
                        max_follow_targets_per_run
                        if max_follow_targets_per_run is not None
                        else int(rotation_settings["max_targets_per_run"])
                    ),
                    max_follows_per_target_per_run=(
                        max_follows_per_target_per_run
                        if max_follows_per_target_per_run is not None
                        else int(rotation_settings["max_follows_per_target_per_run"])
                    ),
                    authorized_follow_quota=_authorized_resume_follow_quota(
                        auto_restart_resume_policy
                    ),
                    fast_rotate_to_next_target_from_followers=fast_rotate_to_next_target_from_followers,
                    target_followers_resume_source_request_id=(
                        target_followers_resume_source_request_id
                    ),
                    auto_restart_resume_policy=auto_restart_resume_policy,
                    worker_runtime_identity=worker_runtime_identity,
                    account_session_snapshot=account_session_snapshot,
                    **_follow60_rotation_kwargs,
                )
            finally:
                if previous_follow_deadline is None:
                    os.environ.pop("FOLLOW_NEW_WORK_DEADLINE", None)
                else:
                    os.environ["FOLLOW_NEW_WORK_DEADLINE"] = previous_follow_deadline
            follow_t1 = time.perf_counter()
            follow_phase_executed = True
            follow_exit_code = int(rotation_result.get("exit_code") or 0)
            follow_engine_summary = dict(rotation_result.get("summary") or {})
            follow_engine_summary["rotation_attempts"] = list(rotation_result.get("attempts") or [])
            follow_engine_summary["exhausted_targets"] = list(rotation_result.get("exhausted_targets") or [])
            follow_engine_summary["rotation_reason"] = str(rotation_result.get("reason") or "")
            follow_engine_summary["follow_total_ms"] = round((follow_t1 - follow_t0) * 1000.0, 2)
            follow_outcome = dict(follow_engine_summary.get("follow_outcome") or {})
            cooperative_context = StopContext.from_env()
            cooperative_intent = read_stop(cooperative_context)
            cooperative_reason = str((cooperative_intent or {}).get("reason") or "")
            if cooperative_reason == "scheduled_business_deadline":
                log(
                    "info",
                    "account_session_scheduled_safe_stop_completed",
                    account_id=aid,
                    run_id=run_id,
                    originating_stop_reason=cooperative_reason,
                    first_causal_reason=cooperative_reason,
                    session_termination_class="scheduled_safe_stop",
                    follow_remaining_preserved=True,
                    incident_created=False,
                )
                return 0
            if cooperative_reason == "follow_to_unfollow_time_handoff" and cooperative_context is not None:
                clear_intent_and_ack(cooperative_context)
                finalized_handoff = _finalize_late_cooperative_follow_handoff_summary(
                    exit_code=follow_exit_code,
                    summary=follow_engine_summary,
                    cooperative_reason=cooperative_reason,
                    account_id=aid,
                    request_id=str(run_request_id or ""),
                    run_id=str(run_id or ""),
                    business_session_id=str(business_session_id or ""),
                    attempt_id=str(follow60_attempt_id or 1),
                    generation=str(follow60_attempt_id or 1),
                )
                log(
                    "info",
                    "account_session_follow_time_handoff_consumed",
                    account_id=aid,
                    run_id=run_id,
                    originating_stop_reason=cooperative_reason,
                    session_termination_class="phase_handoff_safe_pause",
                    follow_remaining_preserved=True,
                    authoritative_decision_created=bool(
                        finalized_handoff["created"]
                    ),
                    authoritative_decision_preserved=bool(
                        finalized_handoff["preserved"]
                    ),
                    authoritative_decision_accepted=bool(
                        finalized_handoff["accepted"]
                    ),
                    authoritative_decision_validation_reason=str(
                        finalized_handoff["validation_reason"]
                    ),
                )
            # Consume the immutable rotation result after cooperative intent
            # handling.  Never keep a pre-handoff local projection alive.
            follow_outcome = dict(follow_engine_summary.get("follow_outcome") or {})
            follow_to_unfollow_diagnostic = _run_follow_to_unfollow_handoff_diagnostic(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                followers_source_username=src,
                follow_phase_executed=follow_phase_executed,
                follow_exit_code=follow_exit_code,
                follow_total_ms=(follow_t1 - follow_t0) * 1000.0,
                session_started_at=t0,
                follow_outcome=follow_outcome,
                request_id=run_request_id,
                business_session_id=business_session_id,
                session_attempt=follow60_attempt_id,
                generation=str(follow60_attempt_id or 1),
            )
            probe_enabled = _follow_to_unfollow_probe_enabled()
            real_enabled = _follow_to_unfollow_real_enabled(aid)
            if auto_restart_resume_policy:
                from auto_restart_runtime import phase_enabled

                if not phase_enabled("unfollow", default=real_enabled, policy=auto_restart_resume_policy):
                    real_enabled = False
            if real_enabled and not bool(follow_to_unfollow_diagnostic.get("handoff_would_run")):
                follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                    account_id=aid,
                    account_username=uname,
                    run_id=run_id,
                    real_enabled=True,
                    skip_reason=str(
                        follow_to_unfollow_diagnostic.get("handoff_skip_reason")
                        or "follow_phase_not_globally_completed"
                    ),
                    diagnostic=follow_to_unfollow_diagnostic,
                    follow_exit_code=follow_exit_code,
                    real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                    real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                    real_hard_max=_follow_to_unfollow_real_hard_max(),
                )
            elif real_enabled:
                if commercial_policy_boundary_blocks_phase(
                    aid,
                    bound_revision=session_policy_revision,
                    run_id=run_id,
                    boundary="before_unfollow_phase",
                ):
                    follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                        account_id=aid,
                        account_username=uname,
                        run_id=run_id,
                        real_enabled=False,
                        skip_reason="commercial_policy_revision_changed",
                        diagnostic=follow_to_unfollow_diagnostic,
                        follow_exit_code=follow_exit_code,
                        real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                        real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                        real_hard_max=_follow_to_unfollow_real_hard_max(),
                    )
                else:
                    if probe_enabled:
                        follow_to_unfollow_probe = _skip_follow_to_unfollow_probe(
                            account_id=aid,
                            account_username=uname,
                            run_id=run_id,
                            probe_enabled=True,
                            skip_reason="real_handoff_enabled",
                            diagnostic=follow_to_unfollow_diagnostic,
                        )
                        follow_to_unfollow_probe["probe_bypassed_reason"] = "real_handoff_enabled"
                    follow_to_unfollow_real = _run_follow_to_unfollow_real(
                        d,
                        account_id=aid,
                        account_username=uname,
                        run_id=run_id,
                        follow_exit_code=follow_exit_code,
                        follow_total_ms=(follow_t1 - follow_t0) * 1000.0,
                        diagnostic=follow_to_unfollow_diagnostic,
                        business_action_deadline=business_action_deadline,
                        outreach_reserve_seconds=(
                            int(
                                getattr(
                                    config,
                                    "ACCOUNT_SESSION_OUTREACH_MINIMUM_SECONDS",
                                    5 * 60,
                                )
                            )
                            if _account_session_outreach_addon_enabled()
                            else 0
                        ),
                        resume_checkpoint=(
                            dict((auto_restart_resume_policy or {}).get("unfollow_checkpoint") or {})
                            if isinstance((auto_restart_resume_policy or {}).get("unfollow_checkpoint"), dict)
                            else None
                        ),
                        quota_remaining_hint=_as_optional_int(
                            ((auto_restart_resume_policy or {}).get("quota_remaining") or {}).get("unfollow")
                        ),
                        request_id=run_request_id,
                        business_session_id=business_session_id,
                        session_attempt=follow60_attempt_id,
                        previous_run_id=str(
                            (auto_restart_resume_policy or {}).get("previous_run_id")
                            or (auto_restart_resume_policy or {}).get("prior_run_id")
                            or ""
                        ).strip() or None,
                        worker_sha=(
                            worker_runtime_identity.worker_sha
                            if worker_runtime_identity is not None
                            else os.environ.get("WORKER_GIT_SHA")
                        ),
                    )
            else:
                real_skip_reason = (
                    "unfollow_any_handoff_disabled"
                    if _is_unfollow_any_mode(
                        str(follow_to_unfollow_diagnostic.get("unfollow_mode") or "")
                    )
                    else "real_handoff_disabled"
                )
                follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                    account_id=aid,
                    account_username=uname,
                    run_id=run_id,
                    real_enabled=False,
                    skip_reason=real_skip_reason,
                    diagnostic=follow_to_unfollow_diagnostic,
                    follow_exit_code=follow_exit_code,
                    real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                    real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                    real_hard_max=_follow_to_unfollow_real_hard_max(),
                )
                if not probe_enabled:
                    follow_to_unfollow_probe = _skip_follow_to_unfollow_probe(
                        account_id=aid,
                        account_username=uname,
                        run_id=run_id,
                        probe_enabled=False,
                        skip_reason="probe_disabled",
                        diagnostic=follow_to_unfollow_diagnostic,
                    )
                elif not bool(follow_to_unfollow_diagnostic.get("handoff_would_run")):
                    follow_to_unfollow_probe = _skip_follow_to_unfollow_probe(
                        account_id=aid,
                        account_username=uname,
                        run_id=run_id,
                        probe_enabled=True,
                        skip_reason=str(
                            follow_to_unfollow_diagnostic.get("handoff_skip_reason")
                            or "handoff_gates_not_met"
                        ),
                        diagnostic=follow_to_unfollow_diagnostic,
                    )
                else:
                    follow_to_unfollow_probe = _run_follow_to_unfollow_probe(
                        d,
                        account_id=aid,
                        account_username=uname,
                        run_id=run_id,
                        follow_exit_code=follow_exit_code,
                        follow_total_ms=(follow_t1 - follow_t0) * 1000.0,
                        diagnostic=follow_to_unfollow_diagnostic,
                    )

    if unfollow_only_resume:
        follow_to_unfollow_diagnostic = _run_follow_to_unfollow_handoff_diagnostic(
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            followers_source_username=src,
            follow_phase_executed=False,
            follow_exit_code=None,
            follow_total_ms=0.0,
            session_started_at=t0,
            follow_outcome=dict(follow_engine_summary.get("follow_outcome") or {}),
            unfollow_only_resume_authorized=True,
        )
        real_enabled = _follow_to_unfollow_real_enabled(aid)
        if not real_enabled:
            follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                real_enabled=False,
                skip_reason="real_handoff_disabled",
                diagnostic=follow_to_unfollow_diagnostic,
                follow_exit_code=None,
                real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                real_hard_max=_follow_to_unfollow_real_hard_max(),
            )
        elif not bool(follow_to_unfollow_diagnostic.get("handoff_would_run")):
            follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                real_enabled=True,
                skip_reason=str(
                    follow_to_unfollow_diagnostic.get("handoff_skip_reason")
                    or "handoff_gates_not_met"
                ),
                diagnostic=follow_to_unfollow_diagnostic,
                follow_exit_code=None,
                real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                real_hard_max=_follow_to_unfollow_real_hard_max(),
            )
        elif commercial_policy_boundary_blocks_phase(
            aid,
            bound_revision=session_policy_revision,
            run_id=run_id,
            boundary="before_unfollow_phase",
        ):
            follow_to_unfollow_real = _skip_follow_to_unfollow_real(
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                real_enabled=False,
                skip_reason="commercial_policy_revision_changed",
                diagnostic=follow_to_unfollow_diagnostic,
                follow_exit_code=None,
                real_max_actions_requested=_follow_to_unfollow_real_max_actions_requested(),
                real_max_actions_effective=_follow_to_unfollow_real_max_actions_effective(aid),
                real_hard_max=_follow_to_unfollow_real_hard_max(),
            )
        else:
            follow_to_unfollow_real = _run_follow_to_unfollow_real(
                d,
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                follow_exit_code=None,
                follow_total_ms=0.0,
                diagnostic=follow_to_unfollow_diagnostic,
                business_action_deadline=business_action_deadline,
                outreach_reserve_seconds=0,
                resume_checkpoint=(
                    dict((auto_restart_resume_policy or {}).get("unfollow_checkpoint") or {})
                    if isinstance((auto_restart_resume_policy or {}).get("unfollow_checkpoint"), dict)
                    else None
                ),
                quota_remaining_hint=_as_optional_int(
                    ((auto_restart_resume_policy or {}).get("quota_remaining") or {}).get("unfollow")
                ),
                request_id=run_request_id,
                business_session_id=business_session_id,
                session_attempt=follow60_attempt_id,
                previous_run_id=str(
                    (auto_restart_resume_policy or {}).get("previous_run_id")
                    or (auto_restart_resume_policy or {}).get("prior_run_id")
                    or ""
                ).strip() or None,
                worker_sha=(
                    worker_runtime_identity.worker_sha
                    if worker_runtime_identity is not None
                    else os.environ.get("WORKER_GIT_SHA")
                ),
            )

    if _ack_scheduled_stop_at_phase_boundary(
        phase="unfollow",
        boundary="after_unfollow_terminal_before_outreach",
    ):
        return 0

    if _account_session_outreach_addon_enabled():
        if not follow_phase_executed:
            account_session_outreach_addon = _skip_account_session_outreach_addon(
                enabled=True,
                reason="follow_phase_not_executed",
                max_jobs=_account_session_outreach_addon_max_jobs(),
            )
        elif not bool(follow_to_unfollow_real.get("executed")):
            account_session_outreach_addon = _skip_account_session_outreach_addon(
                enabled=True,
                reason=str(follow_to_unfollow_real.get("skip_reason") or "h3_unfollow_not_executed"),
                max_jobs=_account_session_outreach_addon_max_jobs(),
            )
        else:
            outreach_time_budget = _outreach_time_budget(business_action_deadline)
            log(
                "info",
                "account_session_outreach_time_budget_reevaluated",
                account_id=aid,
                account_username=uname,
                run_id=run_id,
                **outreach_time_budget,
            )
            if not bool(outreach_time_budget.get("allowed")):
                account_session_outreach_addon = _skip_account_session_outreach_addon(
                    enabled=True,
                    reason="outreach_skipped_insufficient_time",
                    max_jobs=_account_session_outreach_addon_max_jobs(),
                )
                account_session_outreach_addon["time_budget"] = outreach_time_budget
            elif commercial_policy_boundary_blocks_phase(
                aid,
                bound_revision=session_policy_revision,
                run_id=run_id,
                boundary="before_outreach_phase",
            ):
                account_session_outreach_addon = _skip_account_session_outreach_addon(
                    enabled=True,
                    reason="commercial_policy_revision_changed",
                    max_jobs=_account_session_outreach_addon_max_jobs(),
                )
            else:
                account_session_outreach_addon = _run_account_session_outreach_addon(
                    d,
                    account_id=aid,
                    account_username=uname,
                    run_id=run_id,
                )

    total_ms = (time.perf_counter() - t0) * 1000.0
    follows_completed_count = _as_optional_int(
        follow_engine_summary.get("follows_completed_count")
    )
    follow_processed_count = _as_optional_int(
        follow_engine_summary.get("follow_processed_count")
    )
    follows_goal_effective = _as_optional_int(
        follow_engine_summary.get("follows_goal_effective")
    )
    follow_quota_target = follows_goal_effective
    follow_quota_remaining = (
        max(0, follow_quota_target - follows_completed_count)
        if follow_quota_target is not None and follows_completed_count is not None
        else None
    )
    follow_session_outcome = str(
        follow_engine_summary.get("follow_session_outcome") or ""
    )
    follow_stop_reason = str(follow_engine_summary.get("follow_stop_reason") or "")
    canonical_follow_outcome = dict(follow_engine_summary.get("follow_outcome") or {})
    follow_partial = bool(canonical_follow_outcome.get("partial"))
    follow_resume_recommended = bool(canonical_follow_outcome.get("resumable"))
    remaining_ct_count = int(canonical_follow_outcome.get("remaining_target_count") or 0)
    current_ct_result = str(canonical_follow_outcome.get("current_ct_result") or "")
    last_safe_checkpoint = str(canonical_follow_outcome.get("last_safe_checkpoint") or "")
    suggested_resume_strategy = str(
        canonical_follow_outcome.get("suggested_resume_strategy") or ""
    )
    (
        welcome_phase_status,
        follow_phase_status,
        unfollow_phase_status,
        outreach_phase_status,
    ) = _phase_statuses(
        welcome_enabled=welcome_enabled,
        welcome_phase_executed=welcome_phase_executed,
        welcome_session_status=welcome_session_status,
        follow_phase_executed=follow_phase_executed,
        follow_phase_skipped_reason=follow_phase_skipped_reason,
        follow_exit_code=follow_exit_code,
        follow_to_unfollow_real=follow_to_unfollow_real,
        account_session_outreach_addon=account_session_outreach_addon,
        follow_outcome=canonical_follow_outcome,
    )
    phase_terminal_contract = _phase_terminal_contract(
        welcome=welcome_phase_status,
        follow=follow_phase_status,
        unfollow=unfollow_phase_status,
        outreach=outreach_phase_status,
    )
    base_session_status = _account_session_status(
        transition_reason=transition_reason,
        follow_phase_executed=follow_phase_executed,
        follow_exit_code=follow_exit_code,
        welcome_blocked_follow=welcome_blocked_follow,
        unfollow_only_resume=unfollow_only_resume,
    )
    session_status = (
        "success"
        if base_session_status == "success" and bool(phase_terminal_contract["ok"])
        else "failed"
    )
    exit_code = 0 if session_status == "success" else 1
    session_termination_class = _session_termination_class(
        session_status=session_status,
        follow_phase_executed=follow_phase_executed,
        follow_exit_code=follow_exit_code,
        follow_quota_remaining=follow_quota_remaining,
        follow_to_unfollow_diagnostic=follow_to_unfollow_diagnostic,
        follow_to_unfollow_real=follow_to_unfollow_real,
        follow_phase_skipped_reason=follow_phase_skipped_reason,
        transition_reason=transition_reason,
        follow_session_outcome=follow_session_outcome,
    )
    restart_eligibility, restart_block_reason = _restart_eligibility(
        session_termination_class=session_termination_class,
        follow_quota_remaining=follow_quota_remaining,
        follow_to_unfollow_diagnostic=follow_to_unfollow_diagnostic,
        follow_to_unfollow_real=follow_to_unfollow_real,
        follow_outcome=canonical_follow_outcome,
    )
    mandatory_unfollow_executed = bool(
        follow_to_unfollow_real.get("executed")
        and int(follow_to_unfollow_real.get("unfollow_actions_sent") or 0) > 0
    )
    no_pending_unfollow = bool(
        str(follow_to_unfollow_diagnostic.get("handoff_skip_reason") or "")
        == "no_pending_unfollow"
        and int(follow_to_unfollow_diagnostic.get("pending_unfollow_count") or 0) == 0
    )
    mandatory_unfollow_satisfied = bool(
        mandatory_unfollow_executed or no_pending_unfollow
    )
    unfollow_quota_target = (
        follow_to_unfollow_real.get("real_max_actions_effective")
        or follow_to_unfollow_real.get("real_max_actions")
    )
    if no_pending_unfollow:
        unfollow_quota_target = 0
    specific_failure_reason = str(
        follow_to_unfollow_real.get("failure_reason") or ""
    ).strip()
    failure_phase = "unfollow" if unfollow_phase_status == "failed" else ""
    root_failure_code = (
        "unfollow_runtime_exception"
        if failure_phase == "unfollow"
        and str(follow_to_unfollow_real.get("status") or "") == "failed_exception"
        else phase_terminal_contract.get("reason") if session_status == "failed" else ""
    )
    is_recoverable_python_failure = (
        session_termination_class == "partial_resumable"
        and root_failure_code == "unfollow_runtime_exception"
        and specific_failure_reason == RECOVERABLE_UNFOLLOW_DUPLICATE_STOP_REASON
    )
    failure_category = (
        RECOVERABLE_PYTHON_FAILURE_CATEGORY
        if is_recoverable_python_failure
        else None
    )
    failure_signature = (
        RECOVERABLE_UNFOLLOW_FAILURE_SIGNATURE
        if is_recoverable_python_failure
        else None
    )
    resume_policy = dict(auto_restart_resume_policy or {})
    retry_generation = int(resume_policy.get("retry_generation") or 0)
    attempt_id = int(
        resume_policy.get("attempt_id")
        or (retry_generation + 1 if resume_policy else 1)
    )
    retry_index = int(resume_policy.get("retry_index") or max(0, attempt_id - 1))
    # The atomic request capsule owns terminal lineage.  A normal first
    # attempt is rooted at its request id; a validated resume may carry the
    # original root.  The social/run ids are legacy fallbacks only when no
    # canonical request lineage exists.
    terminal_lineage = _canonical_terminal_lineage(
        resume_policy=resume_policy,
        run_request_id=run_request_id,
        supplied_business_session_id=business_session_id,
        run_id=run_id,
        default_attempt_id=attempt_id,
    )
    canonical_root_business_session_id = str(terminal_lineage["root_business_session_id"])
    canonical_parent_request_id = str(terminal_lineage.get("parent_request_id") or "")
    canonical_request_id = str(terminal_lineage.get("request_id") or "")
    canonical_execution_attempt_no = int(terminal_lineage["execution_attempt_no"])
    attempt_id = canonical_execution_attempt_no
    retry_index = canonical_execution_attempt_no - 1
    business_session_id = canonical_root_business_session_id
    previous_run_id = str(
        resume_policy.get("previous_run_id")
        or resume_policy.get("prior_run_id")
        or ""
    ).strip()
    auto_restart_v1b_dry_run = auto_restart_resume_policy is None
    auto_restart_v1b_enabled = bool(getattr(config, "AUTO_RESTART_ENABLED", False))
    auto_restart_resume_plan: dict[str, Any] | None = None
    auto_restart_resume_plan_error: str | None = None
    auto_restart_restart_allowed = False
    auto_restart_restart_block_reason = ""
    auto_restart_phases_to_run: dict[str, Any] | None = None
    auto_restart_quota_remaining: dict[str, Any] | None = None
    auto_restart_reason = ""
    try:
        auto_restart_summary = {
            "account_id": aid,
            "account_username": uname,
            "run_id": run_id,
            "session_status": session_status,
            "session_termination_class": session_termination_class,
            "restart_eligibility": restart_eligibility,
            "restart_block_reason": restart_block_reason,
            "business_session_id": business_session_id,
            "root_business_session_id": canonical_root_business_session_id,
            "parent_request_id": canonical_parent_request_id or None,
            "request_id": canonical_request_id or None,
            "execution_attempt_no": canonical_execution_attempt_no,
            "attempt_id": canonical_execution_attempt_no,
            "current_attempt_id": canonical_execution_attempt_no,
            "retry_index": canonical_execution_attempt_no - 1,
            "previous_run_id": previous_run_id or None,
            "welcome_enabled": welcome_enabled,
            "welcome_phase_status": welcome_phase_status,
            "follow_phase_status": follow_phase_status,
            "current_attempt_phases_to_run": dict(resume_phases),
            "unfollow_phase_status": unfollow_phase_status,
            "follow_engine_exit_code": follow_exit_code,
            "follows_completed_count": follows_completed_count,
            "follow_processed_count": follow_processed_count,
            "follows_goal_effective": follows_goal_effective,
            "follow_quota_target": follow_quota_target,
            "follow_quota_remaining": follow_quota_remaining,
            "follow_session_outcome": follow_session_outcome or None,
            "follow_stop_reason": follow_stop_reason or None,
            "follow_outcome": canonical_follow_outcome,
            "follow_partial": follow_partial,
            "follow_resume_recommended": follow_resume_recommended,
            "remaining_follow_quota": follow_quota_remaining,
            "remaining_ct_count": remaining_ct_count,
            "current_ct_result": current_ct_result or None,
            "last_safe_checkpoint": last_safe_checkpoint or None,
            "suggested_resume_strategy": suggested_resume_strategy or None,
            "target_rotation_safe_after_scroll_failure": follow_engine_summary.get(
                "target_rotation_safe_after_scroll_failure"
            ) is True,
            "scroll_recovery_attempts": int(
                follow_engine_summary.get("scroll_recovery_attempts") or 0
            ),
            "scroll_failure_surface_ambiguous": follow_engine_summary.get(
                "scroll_failure_surface_ambiguous"
            ) is True,
            "follow_to_unfollow_handoff_skip_reason": follow_to_unfollow_diagnostic.get(
                "handoff_skip_reason"
            ),
            "pending_unfollow_count": follow_to_unfollow_diagnostic.get(
                "pending_unfollow_count"
            ),
            "mandatory_unfollow_executed": mandatory_unfollow_executed,
            "mandatory_unfollow_satisfied": mandatory_unfollow_satisfied,
            "unfollow_quota_target": unfollow_quota_target,
            "unfollow_actions_verified": follow_to_unfollow_real.get(
                "unfollow_actions_verified"
            ),
            "unfollow_results_persisted_count": follow_to_unfollow_real.get(
                "unfollow_results_persisted_count"
            ),
            "unfollow_outcome": follow_to_unfollow_real.get("unfollow_outcome"),
            "unfollow_checkpoint": follow_to_unfollow_real.get("unfollow_checkpoint"),
            "unfollow_resume_recommended": follow_to_unfollow_real.get(
                "unfollow_resume_recommended"
            ),
            "follow_to_unfollow_real": follow_to_unfollow_real,
            "account_session_outreach_addon": account_session_outreach_addon,
            "root_failure_code": root_failure_code or None,
            "failure_category": failure_category,
            "failure_signature": failure_signature,
        }
        log(
            "info",
            "auto_restart_v1b_dry_run_started",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            auto_restart_enabled=auto_restart_v1b_enabled,
            dry_run=auto_restart_v1b_dry_run,
            session_termination_class=session_termination_class,
            restart_eligibility=restart_eligibility,
        )
        auto_restart_resume_plan = build_account_session_resume_plan(
            auto_restart_summary,
            settings={
                "auto_restart_delay_minutes": getattr(
                    config,
                    "AUTO_RESTART_DELAY_MINUTES",
                    10,
                ),
                "auto_restart_max_retries_after_initial_failure": getattr(
                    config,
                    "AUTO_RESTART_MAX_RETRIES_AFTER_INITIAL_FAILURE",
                    2,
                ),
                "current_attempt_id": attempt_id,
                "business_session_id": business_session_id,
                "root_business_session_id": canonical_root_business_session_id,
                "previous_run_id": previous_run_id or None,
            },
        )
        auto_restart_resume_plan.update(
            {
                "business_session_id": canonical_root_business_session_id,
                "root_business_session_id": canonical_root_business_session_id,
                "parent_request_id": canonical_parent_request_id or None,
                "request_id": canonical_request_id or None,
                "execution_attempt_no": canonical_execution_attempt_no,
                "attempt_id": canonical_execution_attempt_no,
                "current_attempt_id": canonical_execution_attempt_no,
                "retry_index": canonical_execution_attempt_no - 1,
            }
        )
        from instagram_ui_profile_v1 import carry_plan
        auto_restart_resume_plan = carry_plan(auto_restart_resume_plan)
        auto_restart_restart_allowed = bool(
            auto_restart_resume_plan.get("restart_allowed")
        )
        auto_restart_restart_block_reason = str(
            auto_restart_resume_plan.get("restart_block_reason") or ""
        )
        _phases = auto_restart_resume_plan.get("phases_to_run")
        auto_restart_phases_to_run = _phases if isinstance(_phases, dict) else None
        _quota_remaining = auto_restart_resume_plan.get("quota_remaining")
        auto_restart_quota_remaining = (
            _quota_remaining if isinstance(_quota_remaining, dict) else None
        )
        auto_restart_reason = str(auto_restart_resume_plan.get("reason") or "")
        log(
            "info",
            "auto_restart_v1b_dry_run_completed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            auto_restart_enabled=auto_restart_v1b_enabled,
            dry_run=auto_restart_v1b_dry_run,
            restart_allowed=auto_restart_restart_allowed,
            restart_block_reason=auto_restart_restart_block_reason,
            phases_to_run=auto_restart_phases_to_run,
            quota_remaining=auto_restart_quota_remaining,
            reason=auto_restart_reason,
        )
    except Exception as e:
        auto_restart_resume_plan_error = str(e)
        auto_restart_restart_allowed = False
        auto_restart_restart_block_reason = "resume_plan_builder_failed"
        auto_restart_reason = "resume_plan_builder_failed"
        log(
            "warning",
            "auto_restart_v1b_dry_run_failed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            auto_restart_enabled=auto_restart_v1b_enabled,
            dry_run=auto_restart_v1b_dry_run,
            error=auto_restart_resume_plan_error,
        )

    # Patch 3: the terminal resume verdict is authoritative. A missing or
    # ambiguous write becomes a systemic persistence failure; the business
    # outcome remains available in the run summary for bounded reconciliation.
    resume_plan_persistence_status = "not_applicable"
    resume_plan_persistence_error: str | None = None
    if run_id:
        try:
            from account_session_resume_plan_store import record_end_of_session

            resume_plan_persistence = record_end_of_session(
                run_id=run_id,
                session_plan=auto_restart_resume_plan,
                session_status=session_status,
            )
            if resume_plan_persistence.get("persisted") is True:
                resume_plan_persistence_status = str(
                    resume_plan_persistence.get("reason") or "confirmed"
                )
            else:
                resume_plan_persistence_status = "reconciliation_required"
                resume_plan_persistence_error = str(
                    resume_plan_persistence.get("error")
                    or resume_plan_persistence.get("reason")
                    or "terminal_plan_unconfirmed"
                )[:300]
        except Exception as e:
            resume_plan_persistence_status = "reconciliation_required"
            resume_plan_persistence_error = str(e)[:300]

        if resume_plan_persistence_status == "reconciliation_required":
            exit_code = 1
            session_status = "failed"
            root_failure_code = root_failure_code or "resume_plan_reconciliation_required"
            failure_phase = failure_phase or "terminalization"
            failure_category = failure_category or "systemic_persistence_failure"
            specific_failure_reason = (
                specific_failure_reason or "resume_plan_reconciliation_required"
            )
            log(
                "error",
                "resume_plan_end_of_session_persist_failed",
                account_id=aid,
                run_id=run_id,
                reason="resume_plan_reconciliation_required",
                error=resume_plan_persistence_error,
                retry_mutation_allowed=False,
            )

    reliability_v1d_enabled = True
    reliability_v1d_dry_run = True
    admin_reliability_snapshot: dict[str, Any] | None = None
    admin_reliability_snapshot_error: str | None = None
    escalation_event: dict[str, Any] | None = None
    escalation_event_error: str | None = None
    escalation_required = False
    escalation_event_type: str | None = None
    escalation_severity: str | None = None
    escalation_reason: str | None = None
    escalation_action_required: str | None = None
    failure_module = None
    failure_function = None
    if failure_phase == "terminalization":
        failure_module = "account_session_resume_plan_store"
        failure_function = "record_end_of_session"
    elif failure_phase:
        failure_module = "unfollow_session_orchestrator"
        failure_function = "_run_real_unfollow_multi_loop"
    reliability_summary = {
        "account_id": aid,
        "account_username": uname,
        "run_id": run_id,
        "package_name": str(getattr(config, "INSTAGRAM_PACKAGE", "") or ""),
        "session_status": session_status,
        "session_termination_class": session_termination_class,
        "business_session_id": business_session_id,
        "attempt_id": attempt_id,
        "current_attempt_id": attempt_id,
        "retry_index": retry_index,
        "previous_run_id": previous_run_id or None,
        "restart_eligibility": restart_eligibility,
        "restart_block_reason": restart_block_reason,
        "welcome_enabled": welcome_enabled,
        "welcome_phase_status": welcome_phase_status,
        "follow_phase_status": follow_phase_status,
        "unfollow_phase_status": unfollow_phase_status,
        "follow_engine_exit_code": follow_exit_code,
        "follows_completed_count": follows_completed_count,
        "follow_processed_count": follow_processed_count,
        "follows_goal_effective": follows_goal_effective,
        "follow_quota_target": follow_quota_target,
        "follow_quota_remaining": follow_quota_remaining,
        "follow_session_outcome": follow_session_outcome or None,
        "follow_stop_reason": follow_stop_reason or None,
        "follow_outcome": canonical_follow_outcome,
        "follow_partial": follow_partial,
        "follow_resume_recommended": follow_resume_recommended,
        "remaining_follow_quota": follow_quota_remaining,
        "remaining_ct_count": remaining_ct_count,
        "current_ct_result": current_ct_result or None,
        "last_safe_checkpoint": last_safe_checkpoint or None,
        "suggested_resume_strategy": suggested_resume_strategy or None,
        "welcome_sender_jobs_sent_count": sender_summary.get("jobs_sent_count"),
        "mandatory_unfollow_executed": mandatory_unfollow_executed,
        "mandatory_unfollow_satisfied": mandatory_unfollow_satisfied,
        "unfollow_quota_target": unfollow_quota_target,
        "root_failure_code": root_failure_code or None,
        "failure_phase": failure_phase or None,
        "failure_module": failure_module,
        "failure_function": failure_function,
        "specific_failure_reason": specific_failure_reason or None,
        "failure_category": failure_category,
        "failure_signature": failure_signature,
        "unfollow_actions_verified": follow_to_unfollow_real.get(
            "unfollow_actions_verified"
        ),
        "unfollow_results_persisted_count": follow_to_unfollow_real.get(
            "unfollow_results_persisted_count"
        ),
        "unfollow_outcome": follow_to_unfollow_real.get("unfollow_outcome"),
        "unfollow_checkpoint": follow_to_unfollow_real.get("unfollow_checkpoint"),
        "follow_to_unfollow_real": follow_to_unfollow_real,
        "account_session_outreach_addon": account_session_outreach_addon,
        "auto_restart_restart_allowed": auto_restart_restart_allowed,
        "auto_restart_restart_block_reason": auto_restart_restart_block_reason,
        "auto_restart_resume_plan": auto_restart_resume_plan,
        "auto_restart_resume_plan_error": auto_restart_resume_plan_error,
        "resume_plan_persistence_status": resume_plan_persistence_status,
        "resume_plan_persistence_error": resume_plan_persistence_error,
    }
    _LAST_ACCOUNT_SESSION_SUMMARY = {
        "session_status": session_status,
        "session_termination_class": session_termination_class,
        "business_session_id": business_session_id,
        "attempt_id": attempt_id,
        "current_attempt_id": attempt_id,
        "retry_index": retry_index,
        "previous_run_id": previous_run_id or None,
        "exit_code": exit_code,
        "welcome_phase_status": welcome_phase_status,
        "follow_phase_status": follow_phase_status,
        "follows_completed_count": follows_completed_count,
        "follow_quota_target": follow_quota_target,
        "follow_quota_remaining": follow_quota_remaining,
        "follow_stop_reason": follow_stop_reason or None,
        "first_causal_reason": str(
            follow_engine_summary.get("first_causal_reason")
            or canonical_follow_outcome.get("first_causal_reason")
            or follow_stop_reason
            or ""
        ) or None,
        "follow_outcome": canonical_follow_outcome,
        "follow_partial": follow_partial,
        "follow_resume_recommended": follow_resume_recommended,
        "remaining_follow_quota": follow_quota_remaining,
        "remaining_ct_count": remaining_ct_count,
        "current_ct_result": current_ct_result or None,
        "last_safe_checkpoint": last_safe_checkpoint or None,
        "suggested_resume_strategy": suggested_resume_strategy or None,
        "unfollow_phase_status": unfollow_phase_status,
        "outreach_phase_status": outreach_phase_status,
        "phase_terminal_contract": phase_terminal_contract,
        "root_failure_code": root_failure_code or None,
        "failure_phase": failure_phase or None,
        "failure_module": failure_module,
        "failure_function": failure_function,
        "specific_failure_reason": specific_failure_reason or None,
        "failure_category": failure_category,
        "failure_signature": failure_signature,
        "restart_allowed": auto_restart_restart_allowed,
        "restart_block_reason": auto_restart_restart_block_reason,
        "mandatory_unfollow_executed": mandatory_unfollow_executed,
        "mandatory_unfollow_satisfied": mandatory_unfollow_satisfied,
        "unfollow_quota_target": unfollow_quota_target,
        "unfollow_actions_verified": int(follow_to_unfollow_real.get("unfollow_actions_verified") or 0),
        "unfollow_results_persisted_count": int(follow_to_unfollow_real.get("unfollow_results_persisted_count") or 0),
        "unfollow_quota_remaining": max(
            0,
            int(unfollow_quota_target or 0)
            - int(follow_to_unfollow_real.get("unfollow_actions_verified") or 0),
        ),
        "unfollow_effective_limit": follow_to_unfollow_real.get("unfollow_effective_limit"),
        "last_run_eligible_at_start": follow_to_unfollow_real.get("last_run_eligible_at_start"),
        "last_run_attempted": follow_to_unfollow_real.get("last_run_attempted"),
        "last_run_verified": follow_to_unfollow_real.get("last_run_verified"),
        "last_run_remaining_eligible": follow_to_unfollow_real.get("last_run_remaining_eligible"),
        "last_run_coverage_status": follow_to_unfollow_real.get("last_run_coverage_status"),
        "last_run_stop_reason": follow_to_unfollow_real.get("last_run_stop_reason"),
        "unfollow_resume_recommended": follow_to_unfollow_real.get("unfollow_resume_recommended"),
        "unfollow_outcome": follow_to_unfollow_real.get("unfollow_outcome"),
        "unfollow_checkpoint": follow_to_unfollow_real.get("unfollow_checkpoint"),
        "resume_plan_persistence_status": resume_plan_persistence_status,
        "resume_plan_persistence_error": resume_plan_persistence_error,
        **_auto_restart_performance_projection(
            auto_restart_resume_plan,
            error=auto_restart_resume_plan_error,
        ),
    }
    log(
        "info",
        "reliability_v1d_dry_run_started",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        reliability_v1d_enabled=reliability_v1d_enabled,
        dry_run=reliability_v1d_dry_run,
        session_termination_class=session_termination_class,
        restart_eligibility=restart_eligibility,
    )
    try:
        admin_reliability_snapshot = build_admin_reliability_snapshot(
            reliability_summary,
            resume_plan=auto_restart_resume_plan,
        )
    except Exception as e:
        admin_reliability_snapshot_error = str(e)
        log(
            "warning",
            "reliability_v1d_dry_run_failed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            reliability_v1d_enabled=reliability_v1d_enabled,
            dry_run=reliability_v1d_dry_run,
            stage="admin_reliability_snapshot",
            error=admin_reliability_snapshot_error,
        )
    try:
        escalation_event = build_escalation_event(
            reliability_summary,
            resume_plan=auto_restart_resume_plan,
        )
        if isinstance(escalation_event, dict):
            escalation_required = True
            escalation_event_type = str(escalation_event.get("event_type") or "")
            escalation_severity = str(escalation_event.get("severity") or "")
            escalation_reason = str(escalation_event.get("reason") or "")
            escalation_action_required = str(
                escalation_event.get("action_required") or ""
            )
    except Exception as e:
        escalation_event_error = str(e)
        log(
            "warning",
            "reliability_v1d_dry_run_failed",
            account_id=aid,
            account_username=uname,
            run_id=run_id,
            reliability_v1d_enabled=reliability_v1d_enabled,
            dry_run=reliability_v1d_dry_run,
            stage="escalation_event",
            error=escalation_event_error,
        )
    log(
        "info",
        "reliability_v1d_dry_run_completed",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        reliability_v1d_enabled=reliability_v1d_enabled,
        dry_run=reliability_v1d_dry_run,
        snapshot_built=admin_reliability_snapshot is not None,
        escalation_required=escalation_required,
        escalation_event_type=escalation_event_type,
        escalation_severity=escalation_severity,
        escalation_reason=escalation_reason,
        snapshot_error=admin_reliability_snapshot_error,
        escalation_error=escalation_event_error,
    )

    log(
        "info",
        "account_session_summary",
        account_id=aid,
        account_username=uname,
        run_id=run_id,
        total_ms=round(total_ms, 2),
        session_status=session_status,
        session_termination_class=session_termination_class,
        restart_eligibility=restart_eligibility,
        restart_block_reason=restart_block_reason,
        transition_reason=transition_reason,
        welcome_phase_status=welcome_phase_status,
        welcome_enabled=welcome_enabled,
        welcome_phase_executed=welcome_phase_executed,
        welcome_bypass_reason=welcome_bypass_reason,
        welcome_session_status=welcome_session_status,
        welcome_exit_code=welcome_exit_code,
        welcome_scan_status=scan_summary.get("status"),
        welcome_scan_jobs_enqueued_count=scan_summary.get("jobs_enqueued_count"),
        welcome_scan_stop_reason=scan_summary.get("stop_reason"),
        welcome_sender_status=sender_summary.get("sender_status"),
        welcome_sender_exit_code=welcome_exit_code if welcome_phase_executed else None,
        welcome_sender_jobs_claimed_count=sender_summary.get("jobs_claimed_count"),
        welcome_sender_jobs_sent_count=sender_summary.get("jobs_sent_count"),
        welcome_sender_jobs_skipped_count=sender_summary.get("jobs_skipped_count"),
        welcome_sender_jobs_failed_count=sender_summary.get("jobs_failed_count"),
        welcome_sender_loop_exit_reason=sender_summary.get("loop_exit_reason"),
        welcome_total_ms=round((welcome_t1 - welcome_t0) * 1000.0, 2) if welcome_phase_executed else 0.0,
        welcome_scan_total_ms=scan_summary.get("total_ms"),
        welcome_sender_total_ms=sender_summary.get("total_ms"),
        follow_phase_status=follow_phase_status,
        follow_phase_executed=follow_phase_executed,
        follow_phase_skipped_reason=follow_phase_skipped_reason,
        followers_source_username=src,
        follow_engine_exit_code=follow_exit_code,
        follows_completed_count=follows_completed_count,
        follow_session_outcome=follow_session_outcome or None,
        follow_stop_reason=follow_stop_reason or None,
        follow_outcome=canonical_follow_outcome,
        follow_partial=follow_partial,
        follow_resume_recommended=follow_resume_recommended,
        remaining_follow_quota=follow_quota_remaining,
        remaining_ct_count=remaining_ct_count,
        current_ct_result=current_ct_result or None,
        last_safe_checkpoint=last_safe_checkpoint or None,
        suggested_resume_strategy=suggested_resume_strategy or None,
        follow_processed_count=follow_processed_count,
        follows_goal_effective=follows_goal_effective,
        follow_quota_target=follow_quota_target,
        follow_quota_remaining=follow_quota_remaining,
        follow_total_ms=round((follow_t1 - follow_t0) * 1000.0, 2) if follow_phase_executed else 0.0,
        follow_to_unfollow_handoff_diagnostic_status=follow_to_unfollow_diagnostic.get("status"),
        follow_to_unfollow_handoff={
            "diagnostic_only": True,
            "would_run": follow_to_unfollow_diagnostic.get("handoff_would_run"),
            "skip_reason": follow_to_unfollow_diagnostic.get("handoff_skip_reason"),
            "pending_unfollow_count": follow_to_unfollow_diagnostic.get("pending_unfollow_count"),
            "has_pending_unfollow": follow_to_unfollow_diagnostic.get("has_pending_unfollow"),
            "unfollow_mode": follow_to_unfollow_diagnostic.get("unfollow_mode"),
            "plan_reason": follow_to_unfollow_diagnostic.get("plan_reason"),
        } if follow_to_unfollow_diagnostic else None,
        follow_to_unfollow_would_launch_unfollow=follow_to_unfollow_diagnostic.get(
            "would_launch_unfollow"
        ),
        follow_to_unfollow_handoff_would_run=follow_to_unfollow_diagnostic.get(
            "handoff_would_run"
        ),
        follow_to_unfollow_handoff_decision=follow_to_unfollow_diagnostic.get(
            "handoff_decision"
        ),
        follow_to_unfollow_handoff_skip_reason=follow_to_unfollow_diagnostic.get(
            "handoff_skip_reason"
        ),
        pending_unfollow_count=follow_to_unfollow_diagnostic.get("pending_unfollow_count"),
        has_pending_unfollow=follow_to_unfollow_diagnostic.get("has_pending_unfollow"),
        pending_unfollow_count_scope=follow_to_unfollow_diagnostic.get(
            "pending_unfollow_count_scope"
        ),
        follow_to_unfollow_unfollow_enabled=follow_to_unfollow_diagnostic.get(
            "unfollow_enabled"
        ),
        follow_to_unfollow_unfollow_mode=follow_to_unfollow_diagnostic.get("unfollow_mode"),
        follow_to_unfollow_unfollow_plan_reason=follow_to_unfollow_diagnostic.get(
            "unfollow_plan_reason"
        ),
        follow_to_unfollow_diagnostic_ms=follow_to_unfollow_diagnostic.get("diagnostic_ms"),
        unfollow_phase_status=unfollow_phase_status,
        outreach_phase_status=outreach_phase_status,
        phase_terminal_contract=phase_terminal_contract,
        follow_to_unfollow_probe=follow_to_unfollow_probe,
        follow_to_unfollow_real=follow_to_unfollow_real,
        account_session_outreach_addon=account_session_outreach_addon,
        mandatory_unfollow_executed=mandatory_unfollow_executed,
        mandatory_unfollow_satisfied=mandatory_unfollow_satisfied,
        unfollow_quota_target=unfollow_quota_target,
        root_failure_code=root_failure_code or None,
        failure_phase=failure_phase or None,
        failure_module=failure_module,
        failure_function=failure_function,
        specific_failure_reason=specific_failure_reason or None,
        failure_category=failure_category,
        failure_signature=failure_signature,
        business_session_id=business_session_id,
        attempt_id=attempt_id,
        retry_index=retry_index,
        previous_run_id=previous_run_id or None,
        restart_allowed=auto_restart_restart_allowed,
        auto_restart_v1b_enabled=auto_restart_v1b_enabled,
        auto_restart_v1b_dry_run=auto_restart_v1b_dry_run,
        auto_restart_resume_plan=auto_restart_resume_plan,
        auto_restart_resume_plan_error=auto_restart_resume_plan_error,
        resume_plan_persistence_status=resume_plan_persistence_status,
        resume_plan_persistence_error=resume_plan_persistence_error,
        auto_restart_restart_allowed=auto_restart_restart_allowed,
        auto_restart_restart_block_reason=auto_restart_restart_block_reason,
        auto_restart_phases_to_run=auto_restart_phases_to_run,
        auto_restart_quota_remaining=auto_restart_quota_remaining,
        auto_restart_reason=auto_restart_reason,
        reliability_v1d_enabled=reliability_v1d_enabled,
        reliability_v1d_dry_run=reliability_v1d_dry_run,
        admin_reliability_snapshot=admin_reliability_snapshot,
        admin_reliability_snapshot_error=admin_reliability_snapshot_error,
        escalation_event=escalation_event,
        escalation_event_error=escalation_event_error,
        escalation_required=escalation_required,
        escalation_event_type=escalation_event_type,
        escalation_severity=escalation_severity,
        escalation_reason=escalation_reason,
        escalation_action_required=escalation_action_required,
        handoff_ok=handoff_result.ok if handoff_result is not None else None,
        handoff_reason=handoff_result.reason if handoff_result is not None else None,
        handoff_surface_label=handoff_result.surface_label if handoff_result is not None else None,
        handoff_prepare_ms=(
            round(handoff_result.prepare_ms, 2) if handoff_result is not None else None
        ),
        real_send_enabled=real_send_enabled,
        real_send_source=real_send_source,
    )
    return exit_code


def dispatch_account_session(
    d: u2.Device,
    *,
    account_id: str,
    account_username: str,
    run_id: str | None,
    source_profile_username: str,
    run_followers_list_engine_session: FollowEngineRunner,
    supabase_mode: bool,
    warm_session_used: bool,
    force_stop_used: bool,
    target_id: str | None = None,
    follow_targets: list[dict[str, Any]] | None = None,
    max_follow_targets_per_run: int | None = None,
    max_follows_per_target_per_run: int | None = None,
    fast_rotate_to_next_target_from_followers: FastRotationRunner | None = None,
    auto_restart_resume_policy: dict[str, Any] | None = None,
    target_followers_resume_source_request_id: str | None = None,
    business_action_deadline: str | None = None,
    run_request_id: str | None = None,
    follow60_canary_active: bool = False,
    follow60_canary_control: dict[str, Any] | None = None,
    follow60_attempt_id: int = 1,
    business_session_id: str | None = None,
    follow60_mainline_active: bool = False,
    follow60_business_session_binding: dict[str, Any] | None = None,
    worker_runtime_identity: WorkerRuntimeIdentity | None = None,
    verified_current_account_username: str | None = None,
) -> int:
    return run_account_session(
        d,
        verified_current_account_username=verified_current_account_username,
        account_id=account_id,
        account_username=account_username,
        run_id=run_id,
        source_profile_username=source_profile_username,
        target_id=target_id,
        follow_targets=follow_targets,
        max_follow_targets_per_run=max_follow_targets_per_run,
        max_follows_per_target_per_run=max_follows_per_target_per_run,
        fast_rotate_to_next_target_from_followers=fast_rotate_to_next_target_from_followers,
        run_followers_list_engine_session=run_followers_list_engine_session,
        supabase_mode=supabase_mode,
        warm_session_used=warm_session_used,
        force_stop_used=force_stop_used,
        auto_restart_resume_policy=auto_restart_resume_policy,
        target_followers_resume_source_request_id=(
            target_followers_resume_source_request_id
        ),
        business_action_deadline=business_action_deadline,
        run_request_id=run_request_id,
        follow60_canary_active=follow60_canary_active,
        follow60_canary_control=follow60_canary_control,
        follow60_attempt_id=follow60_attempt_id,
        business_session_id=business_session_id,
        follow60_mainline_active=follow60_mainline_active,
        follow60_business_session_binding=follow60_business_session_binding,
        worker_runtime_identity=worker_runtime_identity,
    )
