"""Supervised Run Control dispatcher for account_run_requests.

RunControl-2: health-only mode (heartbeat, no claim/launch).
RunControl-4: claim + controlled subprocess launch when explicitly enabled.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import json
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import config
import runtime_heartbeat
from device import runner_subprocess_env
from account_run_control import (
    ACTIVE_REQUEST_STATUSES,
    claim_next_account_run_request,
    complete_account_run_request,
    get_account_run_request,
    finalize_auto_login_failure,
    insert_manual_run_audit,
    link_account_run_request_run,
    mark_account_run_request_starting,
    normalize_request_uuid,
    renew_account_run_request_lease,
    reconcile_linked_ig_run_terminal,
    reclaim_stale_account_run_requests,
)
from auto_login_failure_contract import normalize_auto_login_failure
from account_session_phase_notification import (
    build_account_session_phase_notification_summary,
)
from assignment_dispatch_resolver import resolve_account_assignment_runtime_context
from account_commercial_policy import evaluate_queued_run_commercial_policy, sensitive_log_fields
from auto_restart_dispatcher_tick import (
    consume_auto_restart_startup_tick_skip_once,
    run_auto_restart_dispatcher_tick,
    should_run_auto_restart_tick,
)
from auto_restart_device_lock import device_lock_binding_from_request, release_device_lock, release_device_lock_for_request, renew_device_lock, transfer_device_lock
from auto_restart_runtime import (
    is_auto_restart_request,
    is_hard_stop_reason,
    log_auto_restart_claim_validation,
    runner_env_for_resume_policy,
    validate_claimed_auto_restart_request,
)
from logs import log
from run_latency_observability_v1 import observed_operation, timing_enabled


import incident_notifications
import runtime_incidents
import supabase_client
import deferred_projection_outbox
import follow_persistence_receipt_replay
import orphan_run_reconciliation
import storage_health
import control_plane_health
from follow60_ordering_v2_behavioral_canary_v1 import (
    behavioral_runtime_scope_for_account,
)
from worker_runtime_identity import (
    WorkerRuntimeIdentity,
    WorkerRuntimeIdentityError,
    bind_worker_runtime_identity,
    export_worker_runtime_identity,
    resolve_worker_runtime_identity,
    worker_runtime_identity_env,
)
from account_protection_lists import (
    SNAPSHOT_ENV as ACCOUNT_PROTECTION_SNAPSHOT_ENV,
    load_snapshot_for_run,
    serialize_snapshot,
)
from runtime_incident_matrix import (
    DEVICE_LOCK_RENEWAL_NOT_PROVEN,
    build_run_failure_incident_payload,
    classify_recoverable_python_retry,
    classify_terminal_run_failure,
)
from follow60_mainline_integrity_v3 import verify_runtime_integrity
from runtime_artifacts import runtime_artifact_path, runtime_home
from cooperative_business_stop import (
    StopContext,
    clear_context as clear_cooperative_stop_context,
    parse_utc as parse_cooperative_stop_utc,
    read_ack as read_cooperative_stop_ack,
    read_stop as read_cooperative_stop_intent,
    record_termination_origin,
    request_stop as request_cooperative_stop,
)


def _observed_device_lock(action, outcome_key: str, *, run_id=None, enabled=True, **params):
    """Observe one fenced call at its existing site. The result still belongs to the caller."""
    if not enabled or not timing_enabled():
        return action(**params)
    expected = params.get("expected_lease_id")
    with observed_operation(
        f"device_lock_{outcome_key}", kind="control_plane", emit=log,
        request_id=params.get("request_id"), run_id=run_id,
        account_id=params.get("account_id"), device_id=params.get("device_id"),
        expected_generation_ref=hashlib.sha256(expected.encode()).hexdigest()[:16]
        if isinstance(expected, str) and expected else None,
    ) as trace:
        result = action(**params)
        proved = isinstance(result, dict) and result.get("ok") is True and result.get(outcome_key) is True
        reason = result.get("reason") if isinstance(result, dict) else None
        trace["status"] = "proven" if proved else "unproven"
        if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason):
            trace["reason"] = reason
        generation = result.get("generation") if proved else None
        if isinstance(generation, str) and generation:
            trace["verified_generation_ref"] = hashlib.sha256(generation.encode()).hexdigest()[:16]
        return result

LOGIN_RUN_TYPES = frozenset({"login_provisioning", "login_email_code_resume"})
ORPHAN_RECOVERY_RUN_TYPE = "login_orphan_challenge_recovery"
DEVICE_BOUND_RUN_TYPES = frozenset({
    "account_session",
    "outreach_session",
    "scheduled_session_preflight",
    "login_provisioning",
    "login_email_code_resume",
    "login_orphan_challenge_recovery",
})
PREFLIGHT_RUN_TYPE = "scheduled_session_preflight"
PRE_DEVICE_SAFE_STOP_EXIT_CODE = 91
_last_integration_noop_proof: dict[str, Any] | None = None
_CERTIFIED_RUNTIME_IDENTITY: WorkerRuntimeIdentity | None = None
_LAST_STORAGE_INCIDENT_AT = 0.0
_LAST_STORAGE_WARNING_AT = 0.0
_STORAGE_BLOCK_ACTIVE = False


# Fleet V1 uses only existing request/admission responses for authority delivery.
# No policy adds no RPC or network I/O; isolated launch identity is persisted locally.
from uuid import uuid4 as _fleet_uuid4
_FLEET_CONSUMER_BOOT_ID = _fleet_uuid4().hex
_FLEET_EXECUTIONS: dict[str, Any] = {}


def _fleet_bind_authority(request_id, account_id, worker_id, response, child=None):
    frame = response.get('fleet_runtime_v1') if isinstance(response, dict) else None
    existing = _FLEET_EXECUTIONS.get(request_id)
    if frame is None:
        if existing is not None:
            raise RuntimeError('fleet_authority_missing_after_enrollment')
        return None
    from fleet_runtime_barrier import FleetBlocked, FleetConsumerSession
    if not isinstance(frame, dict) or frame.get('account_id') != account_id or frame.get('request_id') != request_id:
        raise FleetBlocked('fleet_request_binding_mismatch')
    if existing is not None:
        existing.observe(frame)
        return existing
    binding = dict(account_id=account_id, request_id=request_id,
                   attempt_id=str(frame.get('attempt_id') or ''),
                   consumer_instance_id=worker_id, consumer_boot_id=_FLEET_CONSUMER_BOOT_ID)
    registration_state = frame.get('execution_registered')
    if registration_state is not True and registration_state is not False:
        raise FleetBlocked('ambiguous_consumer_registration_state')
    if frame.get('consumer_instance_id') != worker_id:
        raise FleetBlocked('misbound_consumer_instance_authority')
    succession = None
    if registration_state is True:
        if frame.get('consumer_boot_id') != _FLEET_CONSUMER_BOOT_ID:
            proposal = frame.get('succession')
            previous = dict(binding, consumer_boot_id=frame.get('consumer_boot_id'))
            if (child is not None or not isinstance(proposal, dict)
                    or proposal.get('schema') != 'FLEET_OWNER_SUCCESSION_V1'
                    or proposal.get('previous_binding') != previous
                    or type(proposal.get('previous_generation')) is not int
                    or proposal['previous_generation'] < 1
                    or proposal.get('old_owner_reconciled') is not True
                    or proposal.get('old_attempts_open') != 0
                    or type(proposal.get('old_attempts_open')) is not int
                    or proposal.get('old_process_group_quiescent') is not True
                    or type(proposal.get('process_group_id')) is not int
                    or proposal['process_group_id'] <= 1
                    or not isinstance(proposal.get('terminal_evidence_sha256'), str)
                    or len(proposal['terminal_evidence_sha256']) != 64
                    or any(c not in '0123456789abcdef' for c in proposal['terminal_evidence_sha256'])
                    or not isinstance(proposal.get('process_generation'), str)
                    or not proposal['process_generation']):
                raise FleetBlocked('stale_consumer_boot_authority')
            from fleet_runtime_barrier import fleet_process_group_absent
            if not fleet_process_group_absent(proposal['process_group_id']):
                raise FleetBlocked('stale_consumer_boot_authority')
            succession = dict(proposal, observed_process_group_absent=True)
    elif frame.get('consumer_boot_id') not in (None, ''):
        raise FleetBlocked('unregistered_authority_contains_boot_identity')
    expected_revision = frame.get('revision')
    if type(expected_revision) is not int or expected_revision < 0:
        raise FleetBlocked('invalid_registration_revision')
    registered = supabase_client.fleet_execution_rpc_v1('register',
        dict(binding, registration_intent='REGISTER_SUCCESSOR' if succession is not None else 'REGISTER_OR_RETRY',
             succession=succession, revision=frame.get('revision'), authority=frame,
             child_pid=child.pid if child is not None else None))
    if not isinstance(registered, dict) or registered.get('ok') is not True:
        raise FleetBlocked('registration_not_accepted')
    for key, expected in binding.items():
        if registered.get(key) != expected:
            raise FleetBlocked('misbound_registration_response')
    if type(registered.get('revision')) is not int or registered['revision'] != expected_revision:
        raise FleetBlocked('registration_revision_mismatch')
    authority = registered.get('authority')
    if not isinstance(authority, dict) or authority.get('execution_registered') is not True:
        raise FleetBlocked('registration_authority_not_registered')
    for key, expected in binding.items():
        if authority.get(key) != expected:
            raise FleetBlocked('misbound_registered_authority')
    if type(authority.get('revision')) is not int or authority['revision'] != expected_revision:
        raise FleetBlocked('registered_authority_revision_mismatch')
    if authority.get('tenant_id') != frame.get('tenant_id'):
        raise FleetBlocked('registered_authority_tenant_mismatch')
    if succession is not None:
        generation = succession['previous_generation'] + 1
        if (type(registered.get('owner_generation')) is not int
                or registered['owner_generation'] != generation
                or type(authority.get('owner_generation')) is not int
                or authority['owner_generation'] != generation):
            raise FleetBlocked('successor_generation_mismatch')
    session = FleetConsumerSession(binding=binding, authority=authority,
        root=runtime_artifact_path('fleet-control-v1'),
        rpc=supabase_client.fleet_execution_rpc_v1, child=child)
    if child is not None:
        session.register_late_child_isolation(child)
    _FLEET_EXECUTIONS[request_id] = session
    return session


def _fleet_supervise_existing(request_id, account_id, worker_id, latest, proc):
    from fleet_runtime_barrier import FleetBlocked
    session = _fleet_bind_authority(request_id, account_id, worker_id, latest, child=proc)
    if session is None:
        return latest
    canonical_cancel = session.request_canonical_cancel()
    try:
        session.flush_cap_ack()
    except FleetBlocked as exc:
        if canonical_cancel is None or str(exc) != 'stale_or_misbound_cap_ack':
            raise
        # Cancellation is already canonical/durable. Deliver it to the existing
        # child-stop path before surfacing the strict validation failure.
        # This is not an accepted ACK; finish must fail after safe reconciliation.
        session.pending_cap_ack_error = exc
    if canonical_cancel is not None:
        return dict(latest, **canonical_cancel)
    return latest



def _fleet_spawn_with_request_link(request_id, launch_binding, environment, spawn):
    """Only the parent may submit the one link requested by its own child."""
    import threading

    if not launch_binding or launch_binding.get("attempt_id") != request_id:
        return spawn(environment, {})
    worker = launch_binding["consumer_instance_id"]
    parent, endpoint = socket.socketpair()
    try:
        descriptor = endpoint.fileno()
        child = spawn({**environment, "X05_LINK_FD": str(descriptor)},
                      {"pass_fds": (descriptor,)})
    except BaseException:
        parent.close()
        raise
    finally:
        endpoint.close()

    def link_once():
        with parent:
            try:
                parent.settimeout(120)
                raw = parent.recv(37, socket.MSG_WAITALL)
                if len(raw) != 36:
                    return
                run_id = normalize_request_uuid(raw.decode("ascii"))
                if not run_id:
                    return
                linked = link_account_run_request_run(request_id, worker, run_id)
                if (linked and linked.get("id") == request_id and linked.get("run_id") == run_id
                        and linked.get("claimed_by") == worker and linked.get("status") == "running"):
                    parent.sendall(b"1")
            except Exception:
                log("warning", "x05_request_link_refused", request_id=request_id)

    threading.Thread(target=link_once, name="request-link", daemon=True).start()
    return child


def _fleet_spawn_or_legacy(request_id, command, workdir, environment, *,
                           launch_binding=None, popen_options=None):
    from fleet_runtime_barrier import FleetBlocked, fleet_spawn_isolated_v1
    options = dict(popen_options or {})
    if set(options) - {'stdout', 'stderr', 'text'}:
        raise FleetBlocked('unsupported_runner_popen_options')
    session = _FLEET_EXECUTIONS.get(request_id)

    def launch(env):
        return _fleet_spawn_with_request_link(
            request_id, launch_binding, env,
            lambda child_env, fds: subprocess.Popen(
                command, cwd=str(workdir), env=child_env, start_new_session=True,
                **options, **fds),
        )

    if session is None:
        if not isinstance(launch_binding, dict) or launch_binding.get('request_id') != request_id:
            raise FleetBlocked('missing_isolated_launch_binding')
        return fleet_spawn_isolated_v1(
            lambda: launch(environment),
            binding=launch_binding, root=runtime_artifact_path('runner-isolation-v1'))
    try:
        child = session.spawn(lambda: launch({**environment, **session.environment()}))
    except FleetBlocked:
        session.reconcile(unstarted=True)
        return None
    session.register_child(child)
    return child


def _fleet_session_for_child(proc):
    from fleet_runtime_barrier import FleetBlocked
    matches = [session for session in _FLEET_EXECUTIONS.values() if session.child is proc]
    if len(matches) > 1:
        raise FleetBlocked('ambiguous_child_execution_binding')
    return matches[0] if matches else None


def _fleet_child_fully_exited(request_id, proc):
    from fleet_runtime_barrier import FleetBlocked
    session = _FLEET_EXECUTIONS.get(request_id)
    if session is None:
        return True
    if session.child is not proc:
        raise FleetBlocked('exited_child_binding_mismatch')
    if session.is_legacy_unisolated():
        return True  # Historical leader completion is not a Fleet ACK.
    return session.process_group_quiescent()


def _fleet_finish_execution(request_id):
    session = _FLEET_EXECUTIONS.get(request_id)
    if session is None:
        return
    # Terminal proof and Hold reconciliation may not be skipped by cap fencing.
    session.reconcile()
    pending = getattr(session, 'pending_cap_ack_error', None)
    if pending is not None:
        raise pending
    session.flush_cap_ack()
    _FLEET_EXECUTIONS.pop(request_id, None)


class AtomicAdmissionRejected(RuntimeError):
    pass


def _dispatcher_storage_gate(
    cfg: "DispatcherConfig",
    *,
    boundary: str,
) -> tuple[bool, dict[str, Any]]:
    """Return a cheap host-wide dispatch decision without claiming work."""

    global _LAST_STORAGE_INCIDENT_AT, _LAST_STORAGE_WARNING_AT, _STORAGE_BLOCK_ACTIVE
    if storage_health.storage_pressure_state().get("active"):
        storage_health.reset_storage_pressure_after_health_restore()
    snapshot = storage_health.inspect_storage_health(force=True)
    payload = snapshot.to_dict()
    if snapshot.status != storage_health.CRITICAL:
        now = time.monotonic()
        if (
            snapshot.status == storage_health.WARNING
            and (_LAST_STORAGE_WARNING_AT <= 0.0 or now - _LAST_STORAGE_WARNING_AT >= 60.0)
        ):
            log(
                "warning",
                "host_storage_warning",
                worker_id=cfg.worker_id,
                boundary=boundary,
                **payload,
            )
            _LAST_STORAGE_WARNING_AT = now
        if _STORAGE_BLOCK_ACTIVE:
            log(
                "info",
                "host_storage_dispatch_resumed",
                worker_id=cfg.worker_id,
                boundary=boundary,
                **payload,
            )
        _STORAGE_BLOCK_ACTIVE = False
        return True, payload

    _STORAGE_BLOCK_ACTIVE = True
    now = time.monotonic()
    if _LAST_STORAGE_INCIDENT_AT <= 0.0 or now - _LAST_STORAGE_INCIDENT_AT >= 60.0:
        log(
            "critical",
            "host_storage_dispatch_blocked",
            worker_id=cfg.worker_id,
            boundary=boundary,
            new_dispatch_allowed=False,
            **payload,
        )
        incident = runtime_incidents.build_host_storage_critical_incident(
            host=socket.gethostname(),
            storage_snapshot=payload,
        )
        runtime_incidents.publish_account_incident(**incident)
        _LAST_STORAGE_INCIDENT_AT = now
    try:
        _heartbeat(
            cfg,
            status="unhealthy:host_storage_critical",
            metadata={"storage_gate": payload, "new_dispatch_allowed": False},
        )
    except Exception:
        pass
    return False, payload


def _runner_runtime_identity_env(request_id: str) -> dict[str, str]:
    """Freeze the consumer-certified identity into the runner subprocess env."""

    identity = _CERTIFIED_RUNTIME_IDENTITY
    if identity is None:
        raise WorkerRuntimeIdentityError(
            "identity_not_propagated",
            stage="consumer_runner_handoff",
            diagnostics={"consumer_identity_certified": False},
        )
    bound = bind_worker_runtime_identity(
        identity,
        request_id=request_id,
        consumer_pid=os.getpid(),
    )
    return worker_runtime_identity_env(bound)


def _follow60_control_applies(
    *, account_id: str, run_id: str | None, request_id: str
) -> bool:
    """Resolve special terminal handling from the canonical bound control."""
    if not account_id or not run_id or not request_id:
        return False
    try:
        from follow_60s_canary_binding_v2 import validate_consumer_binding

        control = supabase_client.get_follow_60s_canary_control_v1(account_id)
        verdict = validate_consumer_binding(
            control,
            account_id=account_id,
            active_worker_sha=str(os.environ.get("WORKER_GIT_SHA") or ""),
            run_id=str(run_id),
            request_id=str(request_id),
        )
        if not verdict.valid and control:
            log(
                "warning", "follow60_consumer_binding_rejected",
                account_id=account_id, run_id=run_id, request_id=request_id,
                reason=verdict.reason, fallback="golden_current",
            )
        return bool(verdict.valid)
    except Exception as exc:
        log(
            "warning", "follow60_consumer_binding_read_failed",
            account_id=account_id, run_id=run_id, request_id=request_id,
            error_type=type(exc).__name__, fallback="golden_current",
        )
        return False


def _integration_mode_enabled() -> bool:
    return _env_bool("RUN_CONTROL_INTEGRATION_MODE", False)


def _control_plane_reliability_v1_enabled() -> bool:
    # Approval 1 installs the dormant contract only. Approval 2 is required
    # before setting this true in any runtime environment.
    return _env_bool("CONTROL_PLANE_RELIABILITY_V1_ENABLED", False)


def _integration_noop_runner_enabled() -> bool:
    return _integration_mode_enabled() and _env_bool("RUN_CONTROL_INTEGRATION_NOOP_RUNNER", False)


def _is_loopback_supabase_url(url: str) -> bool:
    lowered = str(url or "").strip().lower()
    return any(host in lowered for host in ("127.0.0.1", "localhost", "[::1]", "::1"))


def _assert_integration_safety() -> None:
    if not _integration_mode_enabled():
        return
    url = str(os.environ.get("SUPABASE_URL") or os.environ.get("NEXT_PUBLIC_SUPABASE_URL") or "").strip()
    if not url or not _is_loopback_supabase_url(url):
        raise RuntimeError("integration mode requires loopback SUPABASE_URL")
    if _integration_noop_runner_enabled():
        for forbidden in ("ANDROID_SERIAL", "ADB_SERIAL", "U2_DEVICE"):
            if str(os.environ.get(forbidden) or "").strip():
                raise RuntimeError(f"integration noop forbids env {forbidden}")


def _is_device_bound_run_type(run_type: str) -> bool:
    return str(run_type or "").strip().lower() in DEVICE_BOUND_RUN_TYPES


def _pending_manual_lock_worker_id(request_id: str) -> str:
    return f"pending-request:{request_id}"


@dataclass
class DispatcherConfig:
    enabled: bool
    health_only: bool
    launch_enabled: bool
    worker_id: str
    poll_seconds: float
    lease_seconds: int
    heartbeat_seconds: float
    allowed_run_types: list[str]
    test_account_ids: set[str]
    subprocess_timeout_seconds: int
    require_assignment: bool
    enforce_assignment_window: bool
    max_consecutive_loop_errors: int = 10
    max_concurrent_subprocesses: int = 4
    # Stable physical-host identity shared with the device heartbeat service.
    # It must not depend on DHCP/mDNS's mutable socket hostname.
    host_machine: str = ""


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return bool(getattr(config, name, default))
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        try:
            return int(getattr(config, name, default))
        except (TypeError, ValueError):
            return int(default)
    try:
        return int(str(raw).strip())
    except ValueError:
        return int(default)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        try:
            return float(getattr(config, name, default))
        except (TypeError, ValueError):
            return float(default)
    try:
        return float(str(raw).strip())
    except ValueError:
        return float(default)


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None:
        return str(getattr(config, name, default)).strip()
    value = str(raw).strip()
    return value if value else str(default)


def load_dispatcher_config() -> DispatcherConfig:
    host = socket.gethostname()
    default_worker_id = f"run-dispatcher:{host}"
    configured_worker_id = _env_str("RUN_CONTROL_DISPATCHER_WORKER_ID", default_worker_id)
    allowed_raw = _env_str(
        "RUN_CONTROL_DISPATCHER_ALLOWED_RUN_TYPES",
        "account_session,outreach_session,login_provisioning,login_email_code_resume,login_orphan_challenge_recovery,scheduled_session_preflight",
    )
    allowed = [part.strip().lower() for part in allowed_raw.split(",") if part.strip()]
    test_ids_raw = _env_str("RUN_CONTROL_DISPATCHER_TEST_ACCOUNT_IDS", "")
    test_ids = {part.strip() for part in test_ids_raw.split(",") if part.strip()}
    return DispatcherConfig(
        enabled=_env_bool("RUN_CONTROL_DISPATCHER_ENABLED", False),
        health_only=_env_bool("RUN_CONTROL_DISPATCHER_HEALTH_ONLY", True),
        launch_enabled=_env_bool("RUN_CONTROL_DISPATCHER_LAUNCH_ENABLED", False),
        worker_id=configured_worker_id,
        poll_seconds=max(1.0, _env_float("RUN_CONTROL_DISPATCHER_POLL_SECONDS", 5.0)),
        lease_seconds=max(30, _env_int("RUN_CONTROL_DISPATCHER_LEASE_SECONDS", 120)),
        heartbeat_seconds=max(5.0, _env_float("RUN_CONTROL_DISPATCHER_HEARTBEAT_SECONDS", 20.0)),
        allowed_run_types=allowed,
        test_account_ids=test_ids,
        subprocess_timeout_seconds=max(60, _env_int("RUN_CONTROL_DISPATCHER_SUBPROCESS_TIMEOUT_SECONDS", 7200)),
        require_assignment=_env_bool("RUN_CONTROL_DISPATCHER_REQUIRE_ASSIGNMENT", False),
        enforce_assignment_window=_env_bool("RUN_CONTROL_DISPATCHER_ENFORCE_ASSIGNMENT_WINDOW", False),
        max_consecutive_loop_errors=max(1, _env_int("RUN_CONTROL_DISPATCHER_MAX_CONSECUTIVE_LOOP_ERRORS", 5)),
        max_concurrent_subprocesses=max(
            1,
            _env_int("RUN_CONTROL_DISPATCHER_MAX_CONCURRENT_SUBPROCESSES", 4),
        ),
        host_machine=_env_str("RUN_CONTROL_DISPATCHER_HOST_MACHINE", host),
    )


def dispatcher_is_healthy(cfg: DispatcherConfig | None = None) -> bool:
    """Return True when dispatcher is enabled and heartbeat is fresh."""
    cfg = cfg or load_dispatcher_config()
    if not cfg.enabled:
        return False
    try:
        rows = supabase_client._request_json(
            "GET",
            "worker_heartbeats",
            query={
                "select": "worker_id,status,last_seen_at",
                "worker_id": f"eq.{cfg.worker_id}",
                "limit": "1",
            },
        ) or []
    except Exception:
        return False
    if not rows:
        return False
    row = rows[0]
    status = str(row.get("status") or "").strip().lower()
    if status not in {"starting", "idle", "running"}:
        return False
    last_seen_raw = str(row.get("last_seen_at") or "").strip()
    if not last_seen_raw:
        return False
    try:
        last_seen = datetime.fromisoformat(last_seen_raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    age_seconds = (datetime.now(timezone.utc) - last_seen.astimezone(timezone.utc)).total_seconds()
    return age_seconds <= max(cfg.heartbeat_seconds * 3, 60.0)


def _allow_existing_queue_on_startup() -> bool:
    return _env_bool("RUN_CONTROL_DISPATCHER_ALLOW_EXISTING_QUEUE", False)


def count_active_account_run_requests() -> int:
    """Read-only count of active queue rows for safe startup preflight."""
    try:
        rows = supabase_client._request_json(
            "GET",
            "account_run_requests",
            query={
                "select": "id",
                "status": f"in.({','.join(sorted(ACTIVE_REQUEST_STATUSES))})",
            },
        ) or []
    except Exception:
        return -1
    return len(rows)


def _classify_queue_read_failure(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, supabase_client.SupabaseRestError):
        return str(exc.reason or "active_queue_read_failed"), str(exc)[:200]
    err = str(exc)
    lowered = err.lower()
    if "timed out" in lowered:
        return "supabase_rest_timeout", err[:200]
    if "401" in err:
        return "supabase_auth_401", err[:200]
    if "403" in err:
        return "supabase_auth_403", err[:200]
    if "dns" in lowered or "name or service not known" in lowered:
        return "supabase_dns_failed", err[:200]
    if "ssl" in lowered or "tls" in lowered:
        return "supabase_tls_failed", err[:200]
    return "active_queue_read_failed", err[:200]


def summarize_active_account_run_requests(limit: int = 20) -> dict[str, Any]:
    """Safe startup summary without secrets or device identifiers."""
    try:
        rows = supabase_client._request_json(
            "GET",
            "account_run_requests",
            query={
                "select": "id,account_id,status,requested_run_type,created_at",
                "status": f"in.({','.join(sorted(ACTIVE_REQUEST_STATUSES))})",
                "order": "created_at.asc",
                "limit": str(max(1, int(limit))),
            },
        ) or []
    except Exception as exc:
        reason, err = _classify_queue_read_failure(exc)
        return {
            "active_count": -1,
            "requests": [],
            "read_failed": True,
            "error": err,
            "supabase_reason": reason,
        }
    safe_rows: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        safe_rows.append(
            {
                "request_id": normalize_request_uuid(row.get("id")),
                "account_id": normalize_request_uuid(row.get("account_id")),
                "status": str(row.get("status") or "").strip().lower() or None,
                "requested_run_type": str(row.get("requested_run_type") or "").strip().lower() or None,
                "created_at": str(row.get("created_at") or "").strip() or None,
            }
        )
    return {
        "active_count": len(safe_rows),
        "requests": safe_rows,
        "read_failed": False,
        "error": None,
    }


def _reconcile_legacy_requests_with_terminal_runs(
    cfg: DispatcherConfig,
    *,
    limit: int = 20,
) -> dict[str, Any]:
    """Idempotently close active queue rows whose linked run is terminal.

    A terminal ``ig_runs`` row is only published after Runner cleanup.  It is
    therefore the durable recovery marker when the dispatch Future is lost or
    the dispatcher restarts between child exit and request completion.
    """
    try:
        requests = supabase_client._request_json(
            "GET",
            "account_run_requests",
            query={
                "select": "id,account_id,status,run_id,requested_run_type,metadata_safe",
                "metadata_safe->outreach_slot_v1": "is.null",
                "status": f"in.({','.join(sorted(ACTIVE_REQUEST_STATUSES))})",
                "run_id": "not.is.null",
                "order": "created_at.asc",
                "limit": str(max(1, int(limit))),
            },
            request_timeout=5.0,
            max_retries=0,
        ) or []
        run_ids = [
            str(row.get("run_id") or "").strip()
            for row in requests
            if isinstance(row, dict) and str(row.get("run_id") or "").strip()
        ]
        if not run_ids:
            return {"ok": True, "observed": 0, "terminalized": 0}
        runs = supabase_client._request_json(
            "GET",
            "ig_runs",
            query={
                "select": "id,status,finished_at,updated_at",
                "id": f"in.({','.join(run_ids)})",
            },
            request_timeout=5.0,
            max_retries=0,
        ) or []
    except Exception as exc:
        log(
            "warning",
            "terminal_run_request_reconciliation_read_failed",
            worker_id=cfg.worker_id,
            error=str(exc)[:200],
        )
        if supabase_client.is_transient_control_plane_exception(exc):
            raise
        return {"ok": False, "observed": 0, "terminalized": 0, "error": str(exc)[:200]}

    terminal_runs = {
        str(row.get("id") or "").strip(): dict(row)
        for row in runs
        if isinstance(row, dict)
        and str(row.get("status") or "").strip().lower()
        in {"completed", "failed", "stopped", "canceled", "blocked", "aborted"}
    }
    terminalized = 0
    for request in requests:
        if not isinstance(request, dict):
            continue
        if isinstance(request.get("metadata_safe"), dict) and "outreach_slot_v1" in request["metadata_safe"]:
            continue
        request_id = normalize_request_uuid(request.get("id"))
        run_id = str(request.get("run_id") or "").strip()
        run = terminal_runs.get(run_id)
        if not request_id or not run:
            continue
        run_status = str(run.get("status") or "").strip().lower()
        request_status = {
            "completed": "completed",
            "stopped": "canceled",
            "canceled": "canceled",
            "blocked": "blocked",
        }.get(run_status, "failed")
        try:
            result = _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                request_status,
                error_code=(
                    None
                    if request_status in {"completed", "canceled"}
                    else f"linked_run_{run_status}"
                ),
                error_message_safe=(
                    None
                    if request_status in {"completed", "canceled"}
                    else "Linked worker session reached a terminal failure state."
                ),
                bounded_control_plane=True,
            )
        except Exception as exc:
            log(
                "warning",
                "terminal_run_request_reconciliation_write_failed",
                worker_id=cfg.worker_id,
                request_id=request_id,
                run_id=run_id,
                run_status=run_status,
                error=str(exc)[:200],
            )
            continue
        if not result:
            log(
                "warning",
                "terminal_run_request_reconciliation_not_persisted",
                worker_id=cfg.worker_id,
                request_id=request_id,
                run_id=run_id,
                run_status=run_status,
                request_status=request_status,
            )
            continue
        terminalized += 1
        log(
            "info",
            "terminal_run_request_reconciled",
            worker_id=cfg.worker_id,
            request_id=request_id,
            run_id=run_id,
            run_status=run_status,
            request_status=request_status,
            persisted=True,
        )
    return {"ok": True, "observed": len(requests), "terminalized": terminalized}


def reconcile_requests_with_terminal_runs(cfg: DispatcherConfig, *, limit: int = 20) -> dict[str, Any]:
    legacy = _reconcile_legacy_requests_with_terminal_runs(cfg, limit=limit)
    try:
        probe = supabase_client._request_json("GET", "account_run_requests", query={
            "select": "id,metadata_safe", "metadata_safe->outreach_slot_v1": "not.is.null",
            "status": f"in.({','.join(sorted(ACTIVE_REQUEST_STATUSES))})", "run_id": "not.is.null", "limit": "1",
        }, request_timeout=5.0, max_retries=0) or []
        if not any(isinstance(r, dict) and isinstance(r.get("metadata_safe"), dict)
                   and "outreach_slot_v1" in r["metadata_safe"] for r in probe):
            return legacy
        managed = _reconcile_managed_requests_with_terminal_runs(cfg, limit=limit)
        return {"ok": legacy.get("ok") is True and managed.get("ok") is True,
                "observed": legacy.get("observed", 0) + managed.get("observed", 0),
                "terminalized": legacy.get("terminalized", 0) + managed.get("terminalized", 0)}
    except Exception as exc:
        if supabase_client.is_transient_control_plane_exception(exc):
            raise
        return {**legacy, "ok": False, "error": "managed_terminal_read_failed"}


def _reconcile_managed_requests_with_terminal_runs(cfg: DispatcherConfig, *, limit: int = 20) -> dict[str, Any]:
    """One durable, owner-scoped fair page; no business retry or receipt deadline."""
    from reconciliation_scan import ReconciliationScan, OPERATOR_ESCALATION_DELAY
    with ReconciliationScan(cfg.worker_id) as scan:
        if scan is None:
            log('info', 'terminal_reconciliation_scan_busy', worker_id=cfg.worker_id)
            return {'ok': True, 'observed': 0, 'terminalized': 0}
        try:
            return _reconcile_terminal_page(cfg, limit=limit, scan=scan)
        finally:
            log('info', 'terminal_reconciliation_pass_v24', worker_id=cfg.worker_id,
                operator_escalation_delay=OPERATOR_ESCALATION_DELAY, **scan.metrics)


def _reconcile_terminal_page(
    cfg: DispatcherConfig,
    *,
    limit: int = 20,
    scan,
) -> dict[str, Any]:
    """Idempotently close active queue rows whose linked run is terminal.

    A terminal ``ig_runs`` row is the legacy recovery marker. Dedicated outreach
    additionally requires its exact durable receipt. Missing proof is revisited;
    invalid visible proof is held for operator review, without business retry.
    """
    try:
        requests = scan.fetch(supabase_client._request_json, {
            "select": "id,created_at,account_id,status,run_id,requested_run_type,metadata_safe",
            "metadata_safe->outreach_slot_v1": "not.is.null",
            "status": f"in.({','.join(sorted(ACTIVE_REQUEST_STATUSES))})",
            "run_id": "not.is.null",
        }, max(1, int(limit)), log=log)
        run_ids = [
            str(row.get("run_id") or "").strip()
            for row in requests
            if isinstance(row, dict) and str(row.get("run_id") or "").strip()
        ]
        if not run_ids:
            return {"ok": True, "observed": 0, "terminalized": 0}
        runs = supabase_client._request_json(
            "GET",
            "ig_runs",
            query={
                "select": "id,status,finished_at,updated_at",
                "id": f"in.({','.join(run_ids)})",
            },
            request_timeout=5.0,
            max_retries=0,
        ) or []
    except Exception as exc:
        log(
            "warning",
            "terminal_run_request_reconciliation_read_failed",
            worker_id=cfg.worker_id,
            error=str(exc)[:200],
        )
        if supabase_client.is_transient_control_plane_exception(exc):
            raise
        return {"ok": False, "observed": 0, "terminalized": 0, "error": str(exc)[:200]}

    terminal_runs = {
        str(row.get("id") or "").strip(): dict(row)
        for row in runs
        if isinstance(row, dict)
        and str(row.get("status") or "").strip().lower()
        in {"completed", "failed", "stopped", "canceled", "blocked", "aborted"}
    }
    terminalized = 0
    for request in requests:
        if not isinstance(request, dict):
            continue
        request_id = normalize_request_uuid(request.get("id"))
        run_id = str(request.get("run_id") or "").strip()
        run = terminal_runs.get(run_id)
        if not request_id or not run:
            continue
        scan.metrics['rows_evaluated'] += 1
        run_status = str(run.get("status") or "").strip().lower()
        request_status = {
            "completed": "completed",
            "stopped": "canceled",
            "canceled": "canceled",
            "blocked": "blocked",
        }.get(run_status, "failed")
        metadata = request.get('metadata_safe')
        if (str(request.get('requested_run_type') or '').strip().lower() == 'outreach_session'
                or isinstance(metadata, dict) and ('outreach_slot_v1' in metadata or 'outreach_campaign_v1' in metadata)):
            from outreach_terminal_receipt import validate_terminal_receipt, receipt_allows_success, InvalidTerminalReceipt
            if scan.held(request_id, run_id):
                scan.metrics['rows_operator_required'] += 1
                log('warning', 'outreach_terminal_reconciliation_operator_required',
                    request_id=request_id, run_id=run_id, reason='invalid_receipt_held', business_retry=False)
                continue
            receipt = None
            try:
                context = metadata.get('outreach_slot_v1') if isinstance(metadata, dict) else None
                expected = dict(context) if isinstance(context, dict) else {}
                expected.update(request_id=request_id, account_id=request.get('account_id'))
                receipt = supabase_client.call_rpc_once(
                    'read_outreach_terminal_v2', {'p_request_id':request_id}, timeout_seconds=5.0)
                scan.metrics['rows_validated'] += 1
                receipt = validate_terminal_receipt(receipt, expected, run_id=run_id)
                # Neither a completed run nor a valid *failure* receipt implies success.
                if request_status == 'completed' and not receipt_allows_success(receipt):
                    request_status = 'failed'
            except Exception as exc:
                # Absence and transport failure remain recheckable without a clock.
                # Only the shared validator can classify a visible receipt invalid.
                if receipt is not None and isinstance(exc, InvalidTerminalReceipt):
                    scan.hold(request_id, run_id, exc)
                    scan.metrics['rows_operator_required'] += 1
                    log('warning', 'outreach_terminal_reconciliation_operator_required',
                        request_id=request_id, run_id=run_id, worker_id=cfg.worker_id,
                        reason='invalid_receipt_held', error=str(exc)[:200], business_retry=False)
                else:
                    scan.metrics['rows_deferred'] += 1
                log('warning','outreach_terminal_reconciliation_pending',
                    request_id=request_id, run_id=run_id, worker_id=cfg.worker_id,
                    reason='terminal_receipt_unproven', error=str(exc)[:200],
                    business_retry=False)
                continue
        try:
            result = _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                request_status,
                error_code=(
                    None
                    if request_status in {"completed", "canceled"}
                    else f"linked_run_{run_status}"
                ),
                error_message_safe=(
                    None
                    if request_status in {"completed", "canceled"}
                    else "Linked worker session reached a terminal failure state."
                ),
                bounded_control_plane=True,
            )
        except Exception as exc:
            log(
                "warning",
                "terminal_run_request_reconciliation_write_failed",
                worker_id=cfg.worker_id,
                request_id=request_id,
                run_id=run_id,
                run_status=run_status,
                error=str(exc)[:200],
            )
            continue
        if not result:
            log(
                "warning",
                "terminal_run_request_reconciliation_not_persisted",
                worker_id=cfg.worker_id,
                request_id=request_id,
                run_id=run_id,
                run_status=run_status,
                request_status=request_status,
            )
            continue
        terminalized += 1
        scan.metrics['rows_progressed'] += 1
        log(
            "info",
            "terminal_run_request_reconciled",
            worker_id=cfg.worker_id,
            request_id=request_id,
            run_id=run_id,
            run_status=run_status,
            request_status=request_status,
            persisted=True,
        )
    return {"ok": True, "observed": len(requests), "terminalized": terminalized}


def evaluate_launch_mode_startup_preflight(cfg: DispatcherConfig) -> dict[str, Any]:
    """Block launch mode when an active queue exists unless explicitly overridden."""
    if cfg.health_only or not cfg.launch_enabled:
        return {
            "ok": True,
            "mode": "health_only",
            "active_count": 0,
            "allow_existing_queue": _allow_existing_queue_on_startup(),
        }

    summary = summarize_active_account_run_requests()
    active_count = int(summary.get("active_count") or 0)
    if summary.get("read_failed"):
        return {
            "ok": False,
            "reason": str(summary.get("supabase_reason") or "active_queue_read_failed"),
            "active_count": active_count,
            "allow_existing_queue": _allow_existing_queue_on_startup(),
            "requests": [],
            "error": summary.get("error"),
        }

    if active_count > 0 and not _allow_existing_queue_on_startup():
        return {
            "ok": False,
            "reason": "active_queue_present",
            "active_count": active_count,
            "allow_existing_queue": False,
            "requests": list(summary.get("requests") or []),
        }

    return {
        "ok": True,
        "reason": "ready",
        "active_count": active_count,
        "allow_existing_queue": _allow_existing_queue_on_startup(),
        "requests": list(summary.get("requests") or []),
    }


def _heartbeat(cfg: DispatcherConfig, *, status: str = "idle", metadata: dict[str, Any] | None = None) -> None:
    with _force_runtime_heartbeats():
        runtime_heartbeat.heartbeat_worker(
            worker_id=cfg.worker_id,
            status=status,
            host_machine=cfg.host_machine or socket.gethostname(),
            metadata={
                "component": "run_control_dispatcher",
                "dispatcher_worker_id": cfg.worker_id,
                "canonical_host_machine": cfg.host_machine or socket.gethostname(),
                "observed_socket_hostname": socket.gethostname(),
                "health_only": cfg.health_only,
                "launch_enabled": cfg.launch_enabled,
                "manual_profile_observation_worker_sha": (
                    _CERTIFIED_RUNTIME_IDENTITY.worker_sha if _CERTIFIED_RUNTIME_IDENTITY else None
                ),
                **(metadata or {}),
            },
            force=True,
        )


class _force_runtime_heartbeats:
    def __enter__(self) -> None:
        self._previous = bool(getattr(config, "RUNTIME_HEARTBEATS_ENABLED", False))
        config.RUNTIME_HEARTBEATS_ENABLED = True

    def __exit__(self, exc_type, exc, tb) -> None:
        config.RUNTIME_HEARTBEATS_ENABLED = self._previous


def _account_is_launch_allowed(account_id: str, cfg: DispatcherConfig) -> tuple[bool, str | None]:
    if cfg.test_account_ids and account_id not in cfg.test_account_ids:
        return False, "test_account_only"
    account = supabase_client.load_account(account_id=account_id)
    if not account:
        return False, "account_not_found"
    lifecycle = str(account.get("status") or account.get("lifecycle_status") or "active").strip().lower()
    if lifecycle in {"archived", "trashed", "canceled", "stopped", "deleted"}:
        return False, "account_not_active"
    return True, None


def _validate_assignment(account_id: str, run_type: str, cfg: DispatcherConfig) -> tuple[bool, str | None, dict[str, Any]]:
    login_requires_assignment = _is_login_run_type(run_type)
    ctx = resolve_account_assignment_runtime_context(
        account_id,
        run_type,
        require_assignment=cfg.require_assignment or login_requires_assignment,
        enforce_window=cfg.enforce_assignment_window,
    )
    reason = str(ctx.get("reason") or "")
    if reason == "assignment_device_missing_adb_serial":
        if _integration_noop_runner_enabled() and not login_requires_assignment:
            ctx = dict(ctx)
            ctx["adb_serial"] = "integration-noop"
            return True, None, ctx
        return False, reason, ctx
    if (cfg.require_assignment or login_requires_assignment) and not bool(ctx.get("assignment_found")):
        reason = str(ctx.get("reason") or "assignment_not_found")
        return False, reason, ctx
    if login_requires_assignment and (reason != "assignment_resolved" or ctx.get("fallback_used")):
        return False, reason or "assignment_not_proven", ctx
    return True, None, ctx


def _is_login_run_type(run_type: str) -> bool:
    return str(run_type or "").strip().lower() in LOGIN_RUN_TYPES


AUTO_LOGIN_APP_INSTANCE_BINDING_VERSION = "auto_login_app_instance_v1"


def _validate_login_request_binding(
    metadata_safe: dict[str, Any],
    dispatch_ctx: dict[str, Any],
) -> tuple[bool, str | None, dict[str, Any]]:
    """Verify the immutable server binding against fresh assignment context."""
    metadata = dict(metadata_safe or {})
    required_strings = (
        "assignment_id",
        "device_id",
        "app_instance_id",
        "package_name",
    )
    binding: dict[str, Any] = {
        "binding_version": str(metadata.get("binding_version") or "").strip(),
        **{key: str(metadata.get(key) or "").strip() for key in required_strings},
        "clone_index": metadata.get("clone_index"),
    }
    try:
        binding["clone_index"] = int(binding["clone_index"])
    except (TypeError, ValueError):
        return False, "auto_login_app_instance_binding_missing", binding

    if (
        binding["binding_version"] != AUTO_LOGIN_APP_INSTANCE_BINDING_VERSION
        or any(not binding[key] for key in required_strings)
        or not re.fullmatch(r"[A-Za-z0-9_.]+", binding["package_name"])
        or binding["clone_index"] < 0
    ):
        return False, "auto_login_app_instance_binding_missing", binding

    resolved_package = str(
        dispatch_ctx.get("package_name")
        or dispatch_ctx.get("app_package")
        or dispatch_ctx.get("package")
        or ""
    ).strip()
    resolved_index = dispatch_ctx.get("app_instance_index")
    if resolved_index is None:
        resolved_index = dispatch_ctx.get("clone_index")
    try:
        resolved_index = int(resolved_index)
    except (TypeError, ValueError):
        resolved_index = None

    comparisons = {
        "assignment_id": str(dispatch_ctx.get("assignment_id") or "").strip(),
        "device_id": str(dispatch_ctx.get("device_id") or "").strip(),
        "app_instance_id": str(dispatch_ctx.get("app_instance_id") or "").strip(),
        "package_name": resolved_package,
        "clone_index": resolved_index,
    }
    if any(binding[key] != comparisons[key] for key in comparisons):
        return False, "assigned_instagram_app_instance_mismatch", binding
    return True, None, binding


def _is_orphan_recovery_run_type(run_type: str) -> bool:
    return str(run_type or "").strip().lower() == ORPHAN_RECOVERY_RUN_TYPE


def _is_scheduled_session_preflight_run_type(run_type: str) -> bool:
    return str(run_type or "").strip().lower() == PREFLIGHT_RUN_TYPE


def _build_scheduled_session_preflight_command(
    account_id: str,
    request_id: str,
    *,
    device_serial: str | None = None,
    package_name: str | None = None,
    expected_username: str | None = None,
    metadata_safe: dict[str, Any] | None = None,
) -> list[str]:
    meta = dict(metadata_safe or {})
    username = str(expected_username or meta.get("expected_username") or "").strip()
    if not username:
        username = _load_expected_username(account_id)
    runner_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scheduled_session_preflight_runner.py")
    return [
        sys.executable,
        runner_path,
        "--account-id",
        account_id,
        "--request-id",
        request_id,
        "--device-serial",
        str(device_serial or "").strip(),
        "--package-name",
        str(package_name or "").strip(),
        "--expected-username",
        username,
        "--preflight-id",
        str(meta.get("preflight_id") or "").strip(),
        "--metadata-json",
        json.dumps(meta, separators=(",", ":"), sort_keys=True),
    ]


def _load_expected_username(account_id: str) -> str:
    account = supabase_client.load_account(account_id=account_id)
    if not account:
        return ""
    return str(account.get("username") or "").strip()


def _build_login_provisioner_command(
    account_id: str,
    run_type: str,
    request_id: str,
    *,
    run_request_id: str | None = None,
    device_serial: str | None = None,
    package_name: str | None = None,
    app_instance_id: str | None = None,
    metadata_safe: dict[str, Any] | None = None,
) -> list[str]:
    package = str(package_name or "").strip()
    if not package:
        raise ValueError("auto_login_package_binding_required")
    app_instance = str(app_instance_id or "").strip()
    if not app_instance:
        raise ValueError("auto_login_app_instance_binding_required")
    expected_username = _load_expected_username(account_id)
    normalized_run_type = str(run_type or "").strip().lower()
    meta = dict(metadata_safe or {})
    observation = meta.get("manual_profile_observation") == "v1"
    # Every login path enters the same authoritative engine.  The historical
    # 07ee tree is retained only as forensic source material; routing a live
    # request through it would silently drop modern recovery and challenge
    # contracts added to the canonical implementation.
    cli_module = "instagram_login_provisioner_cli"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve().parent / (cli_module + ".py")),
        "--account-id",
        account_id,
        "--expected-username",
        expected_username if observation else (expected_username or "unknown"),
        "--publish",
        "--json",
        "--run-id",
        request_id,
    ]
    original_request_id = str(run_request_id or request_id or "").strip()
    if original_request_id:
        cmd.extend(["--request-id", original_request_id])
    serial = str(device_serial or "").strip()
    if serial:
        cmd.extend(["--device-serial", serial])
    cmd.extend(["--package-name", package])
    cmd.extend(["--expected-app-instance-id", app_instance])
    device_id = str(meta.get("device_id") or "").strip()
    if device_id:
        cmd.extend(["--device-id", device_id])
    if normalized_run_type == "login_provisioning" and not observation and (
        meta.get("source_surface") == "instagram_client_connect"
        or (not meta.get("source_surface") and meta.get("source") == "client_connect_enqueue"
            and not meta.get("assistance_action_id"))
    ):
        cmd.append("--single-attempt")
    if normalized_run_type == "login_email_code_resume":
        cmd.append("--resume-email-code-from-action")
        action_id = str(meta.get("action_id") or meta.get("verification_action_id") or "").strip()
        if action_id:
            cmd.extend(["--verification-action-id", action_id])
    if observation:
        if normalized_run_type != "login_provisioning":
            raise ValueError("manual_profile_observation_run_type_invalid")
        cmd.append("--verify-manual-open-profile")
    return cmd


def _build_orphan_recovery_command(
    account_id: str,
    request_id: str,
    *,
    device_serial: str | None = None,
    package_name: str | None = None,
    app_instance_id: str | None = None,
    assignment_id: str | None = None,
    credentials_version: int | None = None,
    assignment_updated_at: str | None = None,
) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "login_orphan_challenge_recovery_cli",
        "--account-id",
        account_id,
        "--run-id",
        request_id,
        "--json",
    ]
    serial = str(device_serial or "").strip()
    if serial:
        cmd.extend(["--device-serial", serial])
    package = str(package_name or "").strip()
    if package:
        cmd.extend(["--package-name", package])
    app_instance = str(app_instance_id or "").strip()
    if app_instance:
        cmd.extend(["--expected-app-instance-id", app_instance])
    assignment = str(assignment_id or "").strip()
    if assignment:
        cmd.extend(["--assignment-id", assignment])
    if credentials_version is not None:
        cmd.extend(["--credentials-version", str(int(credentials_version))])
    updated_at = str(assignment_updated_at or "").strip()
    if updated_at:
        cmd.extend(["--assignment-updated-at", updated_at])
    return cmd


def _build_runner_command(
    account_id: str,
    run_type: str,
    request_id: str,
    *,
    run_request_id: str | None = None,
    device_serial: str | None = None,
    package_name: str | None = None,
    app_instance_id: str | None = None,
    admitted_run_id: str | None = None,
    metadata_safe: dict[str, Any] | None = None,
) -> list[str]:
    if _integration_noop_runner_enabled():
        if _is_login_run_type(run_type) or _is_orphan_recovery_run_type(run_type):
            raise RuntimeError("integration noop runner cannot execute login flows")
        noop_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_restart_integration_noop_runner.py")
        return [
            sys.executable,
            noop_path,
            "--request-id",
            request_id,
            "--account-id",
            account_id,
        ]
    if _is_login_run_type(run_type):
        return _build_login_provisioner_command(
            account_id,
            run_type,
            request_id,
            run_request_id=run_request_id,
            device_serial=device_serial,
            package_name=package_name,
            app_instance_id=app_instance_id,
            metadata_safe=metadata_safe,
        )
    if _is_scheduled_session_preflight_run_type(run_type):
        return _build_scheduled_session_preflight_command(
            account_id,
            request_id,
            device_serial=device_serial,
            package_name=package_name,
            metadata_safe=metadata_safe,
        )
    if _is_orphan_recovery_run_type(run_type):
        meta = dict(metadata_safe or {})
        credentials_version = meta.get("credentials_version")
        return _build_orphan_recovery_command(
            account_id,
            request_id,
            device_serial=device_serial,
            package_name=package_name,
            app_instance_id=app_instance_id,
            assignment_id=str(meta.get("assignment_id") or ""),
            credentials_version=int(credentials_version) if credentials_version is not None else None,
            assignment_updated_at=str(meta.get("assignment_updated_at") or ""),
        )
    runner_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runner.py")
    cmd = [
        sys.executable,
        runner_path,
        "--account-id",
        account_id,
        "--run-type",
        run_type,
        "--run-request-id",
        request_id,
    ]
    serial = str(device_serial or "").strip()
    if serial:
        cmd.extend(["--device-serial", serial])
    package = str(package_name or "").strip()
    if package:
        cmd.extend(["--package-name", package])
    app_instance = str(app_instance_id or "").strip()
    if app_instance:
        cmd.extend(["--expected-app-instance-id", app_instance])
    admitted = str(admitted_run_id or "").strip()
    if admitted and str(run_type or "").strip().lower() == "account_session":
        cmd.extend(["--admitted-run-id", admitted])
    return cmd


def _admit_account_session_v1(
    *,
    request_id: str,
    worker_id: str,
    dispatch_ctx: dict[str, Any],
    device_lock_binding: dict[str, Any],
) -> str:
    """Atomically create the run + PRE_DEVICE capsule before process spawn."""
    if device_lock_binding.get("worker_id") != worker_id:
        raise AtomicAdmissionRejected("device_lock_owner_mismatch")
    try:
        device_lock_binding = device_lock_binding_from_request(
            {"metadata_safe": {"device_lock_binding": device_lock_binding}},
            account_id=device_lock_binding.get("account_id"), request_id=request_id,
            device_id=str(dispatch_ctx.get("device_id") or ""))
    except ValueError as exc:
        raise AtomicAdmissionRejected(str(exc)) from exc
    expected_package = str(
        dispatch_ctx.get("package_name")
        or dispatch_ctx.get("app_package")
        or dispatch_ctx.get("package")
        or ""
    ).strip()
    payload = {
        "p_request_id": request_id,
        "p_worker_id": worker_id,
        "p_assignment_id": str(dispatch_ctx.get("assignment_id") or "").strip()
        or None,
        "p_device_id": str(dispatch_ctx.get("device_id") or "").strip() or None,
        "p_app_instance_id": str(dispatch_ctx.get("app_instance_id") or "").strip()
        or None,
        "p_expected_package": expected_package or None,
        "p_scheduled_window_start": dispatch_ctx.get("starts_at"),
        "p_scheduled_window_end": dispatch_ctx.get("ends_at"),
        "p_lease_seconds": 300,
        "p_expected_lease_id": device_lock_binding["lease_id"],
    }
    try:
        result = supabase_client.call_rpc_once(
            "admit_account_run_attempt_v1", payload, timeout_seconds=5.0
        )
    except Exception as failure:
        # A refusal is definitive. A lost acknowledgement may be reconciled
        # against the exact canonical PRE_DEVICE record, never retransmitted.
        if (getattr(failure, "status", None) is not None
                or str(failure).startswith("x05_dispatch_")):
            raise AtomicAdmissionRejected("dispatch_admission_refused") from None
        # Admission is idempotent.  Reconcile a response lost after commit
        # before surfacing the outage to the dispatcher breaker.
        try:
            canonical = get_account_run_request(request_id, bounded_pre_device=True) or {}
            canonical_run_id = str(canonical.get("run_id") or "").strip()
            capsule = (
                supabase_client.load_zero_work_capsule_v1(run_id=canonical_run_id)
                if canonical_run_id
                else None
            ) or {}
        except Exception:
            canonical = {}
            canonical_run_id = ""
            capsule = {}
        try:
            canonical_lease = datetime.fromisoformat(
                str(canonical.get("lease_expires_at") or "").replace("Z", "+00:00")
            )
            lease_valid = canonical_lease > datetime.now(timezone.utc)
        except (TypeError, ValueError):
            lease_valid = False
        if (
            canonical_run_id
            and all((canonical.get("metadata_safe") or {}).get("device_lock_binding", {}).get(k)
                    == device_lock_binding.get(k)
                    for k in ("lease_id", "generation", "device_id", "account_id", "request_id", "worker_id"))
            and str(canonical.get("status") or "").strip().lower() == "running"
            and str(canonical.get("claimed_by") or "").strip() == worker_id
            and not canonical.get("cancel_requested_at")
            and not canonical.get("cancel_reason")
            and lease_valid
            and capsule.get("zero_work_contract_version") == 1
            and capsule.get("irreversible_work_state") == "PRE_DEVICE"
            and str(capsule.get("run_request_id") or "") == request_id
        ):
            return canonical_run_id
        raise
    if not isinstance(result, dict) or not bool(result.get("ok")):
        reason = str((result or {}).get("reason") or "atomic_admission_rejected")
        raise AtomicAdmissionRejected(reason)
    run_id = str(result.get("run_id") or "").strip()
    if not run_id:
        raise AtomicAdmissionRejected("atomic_admission_missing_run_id")
    if result.get('fleet_runtime_v1') is not None:
        _fleet_bind_authority(request_id, str(result['fleet_runtime_v1'].get('account_id') or ''),
                              worker_id, result)
    return run_id


def _login_provisioner_env() -> dict[str, str]:
    env = runner_subprocess_env()
    env["LOGIN_PROVISIONER_PUBLISH_ENABLED"] = "true"
    return env


def _account_session_deadline_env(
    metadata_safe: dict[str, Any] | None,
    dispatch_ctx: dict[str, Any] | None,
) -> dict[str, str]:
    """Resolve the scheduler window once and pass it unchanged to the runner."""
    from session_transition_buffer import resolve_business_action_deadline

    metadata = dict(metadata_safe or {})
    dispatch = dict(dispatch_ctx or {})
    deadline = resolve_business_action_deadline(metadata, dispatch)
    starts_at = str(
        metadata.get("scheduled_session_start")
        or metadata.get("scheduled_session_at")
        or dispatch.get("starts_at")
        or ""
    ).strip()
    ends_at = str(
        metadata.get("scheduled_session_end")
        or metadata.get("scheduled_session_ends_at")
        or dispatch.get("ends_at")
        or ""
    ).strip()
    out: dict[str, str] = {}
    if deadline:
        out["BUSINESS_ACTION_DEADLINE"] = deadline
    if starts_at:
        out["SCHEDULED_SESSION_START"] = starts_at
    if ends_at:
        out["SCHEDULED_SESSION_END"] = ends_at
    return out


def _create_and_link_login_run(account_id: str, request_id: str, worker_id: str) -> str | None:
    try:
        run = supabase_client.create_run(account_id=account_id)
        run_id = str(run.get("id") or "").strip()
        if not run_id:
            return None
        linked = link_account_run_request_run(request_id, worker_id, run_id)
        if (not linked or linked.get("id") != request_id or linked.get("run_id") != run_id
                or linked.get("status") != "running" or linked.get("claimed_by") != worker_id):
            return None
        _audit(
            account_id=account_id,
            action_type="manual_run_started",
            status="success",
            message="Manual login run linked to ig_runs.",
            run_id=run_id,
            payload={"request_id": request_id, "run_type": "login_provisioning"},
        )
        return run_id
    except Exception as exc:
        log(
            "warning",
            "login_run_link_create_failed",
            account_id=account_id,
            request_id=request_id,
            error=str(exc)[:200],
        )
        return None


def _known_login_bootstrap_failure(stderr: str | None) -> dict[str, Any]:
    """Recognize only interpreter refusals that prove CLI code never ran.

    Missing engine summaries, tracebacks and arbitrary nonzero exits do not
    prove this boundary. Never persist stderr or exception values here.
    """
    text = str(stderr or "")
    if len(text) > 4096:
        return {}
    line = text.strip()
    module_error = f"{sys.executable}: No module named instagram_login_provisioner_cli"
    cli_path = str(Path(__file__).resolve().parent / "instagram_login_provisioner_cli.py")
    file_errors = {
        f"{sys.executable}: can't open file '{cli_path}': [Errno 2] No such file or directory",
        f"{sys.executable}: can't open file '{cli_path}': [Errno 13] Permission denied",
    }
    if line != module_error and line not in file_errors:
        return {}
    return {"reason": "worker_start_failed", "phase": "worker_start",
            "app_start_attempted": False, "bootstrap_failure": "entrypoint_unavailable"}


def _read_login_bootstrap_stderr(handle: Any) -> str:
    """Bound classification input, preserving the existing private stderr sink."""
    handle.seek(0)
    diagnostic = handle.read(4097)
    handle.seek(0)
    try:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            sys.stderr.write(chunk)
        sys.stderr.flush()
    except (OSError, ValueError):
        # A logging sink failure must not bypass terminalization/lease cleanup.
        log("warning", "login_child_stderr_sink_unavailable")
    return diagnostic


def _safe_login_provisioner_summary_for_audit(run_id: str | None) -> dict[str, Any]:
    safe_run_id = str(run_id or "").strip()
    if not safe_run_id:
        return {}
    log_path = runtime_artifact_path("instagram_login_provisioner.jsonl")
    try:
        with open(log_path, "r", encoding="utf-8") as handle:
            matches = [
                json.loads(line)
                for line in handle
                if line.strip() and f'"run_id":"{safe_run_id}"' in line
            ]
    except Exception as exc:
        log("warning", "login_provisioner_summary_read_failed", run_id=safe_run_id, error=str(exc)[:200])
        return {}
    if not matches:
        return {}
    summary = dict(matches[-1])
    allowed_keys = {
        "run_id",
        "ok",
        "completed",
        "final_outcome",
        "reason",
        "failure_reason",
        "status_candidate",
        "published",
        "publish_enabled",
        "publish_result",
        "publish_reason",
        "publish_error_code",
        "app_start_attempted",
        "app_start_ok",
        "package_name",
        "expected_package_name",
        "actual_foreground_package",
        "package_guard_mismatch",
        "package_guard_checked",
        "transient_foreground_recovery_attempted",
        "transient_foreground_recovery_succeeded",
        "transient_foreground_packages_seen",
        "screen_after_app_start",
        "screen_after_app_start_initial",
        "screen_after_app_start_final",
        "screen_type",
        "screen_before_submit",
        "selected_route",
        "selected_route_reason",
        "final_terminal_screen",
        "post_submit_screens",
        "submit_executed",
        "single_attempt",
        "submit_attempt_count",
        "retry_count",
        "username_input_confirmed",
        "expected_identity_verified",
        "would_submit_password",
        "login_form_empty_detected",
        "login_form_after_join_landing_detected",
        "credentials_error_code",
        "credentials_stage",
        "credentials_invalid_reason",
        "credential_metadata_found",
        "secret_loaded",
        "username_input_result",
        "password_input_result",
        "username_field_focused_before_input",
        "password_field_focused_before_input",
        "warnings",
        "dashboard_action_type",
        "final_login_status",
        "final_provisioning_status",
        "final_onboarding_status",
        "email_code_challenge_detected",
        "challenge_type",
    }
    return {key: summary.get(key) for key in allowed_keys if key in summary}


def _log_auto_login_foreground_package_result(
    *,
    account_id: str,
    request_id: str,
    request_metadata: dict[str, Any],
    summary: dict[str, Any],
) -> None:
    if not summary.get("package_guard_checked"):
        return
    package_mismatch = bool(summary.get("package_guard_mismatch"))
    binding = dict(request_metadata or {})
    log(
        "error" if package_mismatch else "info",
        "auto_login_app_instance_mismatch"
        if package_mismatch
        else "auto_login_foreground_package_verified",
        account_id=account_id,
        request_id=request_id,
        assignment_id=binding.get("assignment_id"),
        device_id=binding.get("device_id"),
        app_instance_id=binding.get("app_instance_id"),
        expected_package=summary.get("expected_package_name") or binding.get("package_name"),
        observed_package=summary.get("actual_foreground_package"),
        clone_index=binding.get("clone_index"),
        phase="open_instagram",
        reason=(
            "assigned_instagram_app_instance_mismatch"
            if package_mismatch
            else "foreground_package_verified"
        ),
    )


LOGIN_VERIFICATION_PAUSE_OUTCOMES = frozenset(
    {
        "verification_pending",
        "needs_2fa",
        "checkpoint",
        "unsupported_post_submit_challenge",
    }
)

LOGIN_VERIFICATION_PAUSE_ACTIONS = frozenset(
    {
        "enter_email_verification_code",
        "complete_two_factor",
        "resolve_checkpoint",
        "review_login_challenge",
    }
)

LOGIN_PROVISIONING_BLOCKED_REASONS = frozenset(
    {
        "orphan_challenge_provenance_weak",
        "pre_input_challenge_orphan",
        "historical_provenance_partial",
        "historical_app_instance_mismatch",
        "historical_assignment_mismatch",
        "historical_run_mismatch",
        "historical_challenge_expired",
        "assignment_changed_since_challenge",
    }
)

CLIENT_SAFE_ORPHAN_CHALLENGE_MESSAGE = (
    "Sign-in requires a security verification before it can continue."
)


def _is_login_verification_pause_summary(summary: dict[str, Any]) -> bool:
    if not summary:
        return False
    final_outcome = str(summary.get("final_outcome") or "").strip().lower()
    if final_outcome in LOGIN_VERIFICATION_PAUSE_OUTCOMES:
        return True
    dashboard_action_type = str(summary.get("dashboard_action_type") or "").strip()
    return dashboard_action_type in LOGIN_VERIFICATION_PAUSE_ACTIONS


def _is_login_provisioning_blocked_summary(summary: dict[str, Any]) -> bool:
    if not summary:
        return False
    if str(summary.get("final_outcome") or "").strip().lower() != "blocked":
        return False
    reason = str(summary.get("reason") or summary.get("failure_reason") or "").strip().lower()
    return reason in LOGIN_PROVISIONING_BLOCKED_REASONS or reason.startswith("orphan_challenge")


def _safe_complete_account_run_request(
    request_id: str | None,
    worker_id: str,
    status: str,
    *,
    error_code: str | None = None,
    error_message_safe: str | None = None,
    bounded_control_plane: bool = False,
) -> dict[str, Any] | None:
    normalized_request_id = normalize_request_uuid(request_id)
    if not normalized_request_id:
        log(
            "warning",
            "run_control_skip_transition_invalid_request_id",
            transition="complete",
            terminal_status=status,
            worker_id=worker_id,
        )
        return None
    if bounded_control_plane:
        params: dict[str, Any] = {
            "p_request_id": normalized_request_id,
            "p_worker_id": worker_id,
            "p_status": status,
        }
        if error_code:
            params["p_error_code"] = error_code
        if error_message_safe:
            params["p_error_message_safe"] = error_message_safe
        try:
            value = supabase_client.call_rpc_once(
                "complete_account_run_request", params, timeout_seconds=5.0
            )
            return dict(value) if isinstance(value, dict) else None
        except Exception:
            canonical = get_account_run_request(
                normalized_request_id, bounded_pre_device=True
            ) or {}
            if str(canonical.get("status") or "").lower() == str(status).lower():
                return {**canonical, "reconciled": True}
            raise
    return complete_account_run_request(
        normalized_request_id,
        worker_id,
        status,
        error_code=error_code,
        error_message_safe=error_message_safe,
    )


def _terminalize_auto_login_failure(
    *,
    cfg: DispatcherConfig,
    request_id: str,
    account_id: str,
    run_id: str | None,
    internal_reason: str,
    phase: str | None,
    exit_code: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Persist a terminal Auto Login state before incident/notification work.

    The only persistence path is one PostgreSQL transaction. The call is
    retried once because the RPC is idempotent for an already-failed request;
    no split request/run fallback is allowed.
    """
    contract = normalize_auto_login_failure(
        internal_reason,
        phase=phase,
        correction_deployed=True,
    )
    safe_summary = {
        "domain": "auto_login",
        "reason_code": contract.persisted_error_code,
        "phase": contract.phase,
        "retryable": contract.retryable,
        "severity": contract.severity,
        "operator_message": contract.operator_message,
        "recommended_action": contract.recommended_action,
        "client_safe_message": contract.client_safe_message,
        "request_id": request_id,
        "run_id": run_id,
        "account_id": account_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "operator_action_required": True,
    }
    if not run_id:
        raise RuntimeError("auto_login_terminalization_run_id_missing")
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            terminal = finalize_auto_login_failure(
                request_id=request_id,
                worker_id=cfg.worker_id,
                account_id=account_id,
                run_id=run_id,
                persisted_error_code=contract.persisted_error_code,
                error_message_safe="Auto Login could not be completed. Review the correlated incident.",
                internal_worker_reason=contract.internal_worker_reason,
                phase=contract.phase,
                exit_code=exit_code,
            )
            return terminal, safe_summary
        except Exception as exc:
            last_error = exc
            log(
                "warning",
                "auto_login_atomic_terminalization_retry_required",
                request_id=request_id,
                run_id=run_id,
                error_code=contract.persisted_error_code,
                attempt=attempt + 1,
                error_type=type(exc).__name__,
            )
            if attempt == 0:
                time.sleep(0.2)
    raise RuntimeError("auto_login_atomic_terminalization_failed") from last_error


def _audit(
    *,
    account_id: str,
    action_type: str,
    status: str,
    message: str,
    run_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    try:
        insert_manual_run_audit(
            account_id=account_id,
            action_type=action_type,
            status=status,
            message=message,
            run_id=run_id,
            payload=payload or {},
        )
    except Exception as exc:
        log("warning", "manual_run_audit_failed", action_type=action_type, error=str(exc)[:200])


def _reconcile_linked_run(
    *,
    account_id: str,
    run_id: str | None,
    terminal_status: str,
    request_id: str,
    exit_code: int | None = None,
) -> dict[str, Any]:
    is_follow60_canary = _follow60_control_applies(
        account_id=account_id, run_id=run_id, request_id=request_id
    )
    mapped_terminal_status = (
        "stopped"
        if str(terminal_status or "").strip().lower() in {"canceled", "cancelled"}
        else str(terminal_status or "").strip().lower()
    )
    if mapped_terminal_status not in {
        "completed", "failed", "stopped", "canceled", "blocked", "aborted"
    }:
        mapped_terminal_status = "failed"

    # Dedicated V2 controls are independent from the generic Follow60
    # evaluation control.  The RPC is an idempotent no-op for every unbound
    # run and preserves exact 3/7/9 counters on an operator Stop.
    v2_runtime_scoped, _v2_runtime_scope_reason = (
        behavioral_runtime_scope_for_account(account_id)
    )
    if run_id and v2_runtime_scoped:
        try:
            v2_terminal = (
                supabase_client.terminalize_follow60_ordering_v2_behavioral_control_v1(
                    account_id=account_id,
                    run_id=str(run_id),
                    request_id=request_id,
                    terminal_status=mapped_terminal_status,
                    reason=f"run_terminal_{mapped_terminal_status}",
                )
            )
            if v2_terminal.get("reason") != "v2_control_not_bound_noop":
                log(
                    "info", "follow60_ordering_v2_control_terminalized",
                    account_id=account_id, run_id=run_id, request_id=request_id,
                    terminal_status=mapped_terminal_status,
                    control_status=v2_terminal.get("status"),
                    v2_complete_count=v2_terminal.get("v2_complete_count"),
                    v1_fallback_count=v2_terminal.get("v1_fallback_count"),
                )
        except Exception as v2_terminal_exc:
            log(
                "error", "follow60_ordering_v2_control_terminalization_failed",
                account_id=account_id, run_id=run_id, request_id=request_id,
                reason=str(v2_terminal_exc)[:200],
            )

    # Every run is reconciled from durable canonical events.  This makes an
    # operator Stop and a natural terminal exit equivalent for counters and is
    # idempotent under consumer recovery/replay.
    if run_id:
        try:
            canonical = supabase_client.reconcile_ig_run_canonical_totals_v1(
                run_id=str(run_id),
                account_id=account_id,
                terminal_status=mapped_terminal_status,
                metadata_safe={
                    "request_id": request_id,
                    "exit_code": exit_code,
                    "follow60_bound": bool(is_follow60_canary),
                },
            )
            if canonical.get("ok") is True:
                result = {
                    "reconciled": True,
                    "reason": "canonical_event_reconciliation",
                    "run_id": run_id,
                    "terminal_status": mapped_terminal_status,
                    "previous_status": None,
                    "canonical": canonical,
                }
                if is_follow60_canary:
                    try:
                        from follow_60s_canary_binding_v2 import parse_control

                        control = supabase_client.get_follow_60s_canary_control_v1(account_id)
                        binding = parse_control(control)
                        control_terminal_status: str | None
                        if mapped_terminal_status in {"failed", "blocked", "aborted"}:
                            control_terminal_status = "activation_failed"
                        elif mapped_terminal_status in {"stopped", "canceled"}:
                            control_terminal_status = (
                                None
                                if binding.control_status == "waiting_operator_evaluation"
                                else "canceled"
                            )
                        elif mapped_terminal_status == "completed":
                            control_terminal_status = (
                                None
                                if binding.control_status == "waiting_operator_evaluation"
                                else "completed"
                            )
                        else:
                            control_terminal_status = "activation_failed"
                        if binding.control_id and control_terminal_status:
                            supabase_client.terminalize_follow_60s_canary_control_v1(
                                control_id=binding.control_id,
                                account_id=account_id,
                                run_id=str(run_id),
                                request_id=request_id,
                                status=control_terminal_status,
                                reason=f"run_terminal_{mapped_terminal_status}",
                                metadata_safe={"canonical_totals_reconciled": True},
                            )
                    except Exception as control_exc:
                        log(
                            "error", "follow60_control_terminalization_failed",
                            account_id=account_id, run_id=run_id,
                            request_id=request_id, reason=str(control_exc)[:200],
                        )
                log(
                    "info", "ig_run_canonical_totals_reconciled",
                    account_id=account_id, run_id=run_id, request_id=request_id,
                    terminal_status=mapped_terminal_status,
                    total_follow=canonical.get("total_follow"),
                    total_like=canonical.get("total_like"),
                    source="canonical_event_reconciliation",
                )
                return result
        except Exception as canonical_exc:
            log(
                "error" if is_follow60_canary else "warning",
                "ig_run_canonical_totals_reconciliation_failed",
                account_id=account_id, run_id=run_id, request_id=request_id,
                reason=str(canonical_exc)[:240],
                follow60_bound=bool(is_follow60_canary),
            )

    canary_terminal_payload: dict[str, Any] | None = None
    if is_follow60_canary:
        try:
            events = supabase_client._request_json(
                "GET",
                "ig_interaction_events",
                query={
                    "select": "id,event_type,event_status,username,payload,stage_idempotency_key,event_at",
                    "account_id": f"eq.{account_id}",
                    "run_id": f"eq.{run_id}",
                    "event_status": "in.(success,partial)",
                    "limit": "10000",
                },
            ) or []
            follows: set[str] = set()
            likes: dict[str, int] = {}
            stages: set[str] = set()
            for row in events if isinstance(events, list) else []:
                event_type = str(row.get("event_type") or "")
                username = str(row.get("username") or "").strip().lower()
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                if event_type in {"follow_verified", "follow_verified_persisted_v1"} and username:
                    follows.add(username)
                if event_type in {"post_like_success", "post_like_verified"}:
                    key = str(row.get("stage_idempotency_key") or row.get("id") or "")
                    likes[key] = max(1, int(payload.get("liked_count") or 1))
                stage_key = str(row.get("stage_idempotency_key") or "")
                if stage_key:
                    stages.add(stage_key)
            trace_path = runtime_artifact_path("follow60-stop-traces", f"{run_id}.json")
            stop_trace: dict[str, Any] = {}
            if trace_path.is_file():
                stop_trace = json.loads(trace_path.read_text(encoding="utf-8"))
            summary = {
                "reason": "canonical_follow60_terminal_reconciliation_v1",
                "session_counters": {
                    "follows": len(follows),
                    "likes": sum(likes.values()),
                    "stages_persisted": len(stages),
                },
                "stop_trace": stop_trace,
                "terminalized_after_worker_exit": True,
            }
            canary_terminal_payload = {
                "totals": {
                    "total": len(follows) + sum(likes.values()),
                    "success": len(follows) + sum(likes.values()),
                    "failed": 0,
                },
                "summary": summary,
                "total_follow": len(follows),
                "total_like": sum(likes.values()),
            }
            log(
                "info", "follow_60s_terminal_summary_rebuilt_before_db_terminal",
                account_id=account_id, request_id=request_id, run_id=run_id,
                total_follow=len(follows), total_like=sum(likes.values()),
                stop_trace=stop_trace,
            )
        except Exception as exc:
            log(
                "error", "follow_60s_terminal_totals_rebuild_failed",
                account_id=account_id, request_id=request_id, run_id=run_id,
                reason=str(exc)[:240],
            )
            # Fail closed: never claim DB terminalization for this canary until
            # canonical receipts and the post-exit stop trace are readable.
            return {
                "reconciled": False,
                "reason": "follow_60s_canonical_summary_unavailable",
                "run_id": run_id,
                "terminal_status": None,
                "previous_status": None,
            }

    if is_follow60_canary and canary_terminal_payload is not None:
        rows = supabase_client._request_json(
            "GET",
            "ig_runs",
            query={
                "select": "id,account_id,status",
                "id": f"eq.{run_id}",
                "limit": "1",
            },
        ) or []
        row = dict(rows[0]) if isinstance(rows, list) and rows else {}
        previous_status = str(row.get("status") or "").strip().lower()
        if not row:
            result = {
                "reconciled": False,
                "reason": "run_not_found",
                "run_id": run_id,
                "terminal_status": None,
                "previous_status": None,
            }
        elif str(row.get("account_id") or "") != account_id:
            result = {
                "reconciled": False,
                "reason": "account_mismatch",
                "run_id": run_id,
                "terminal_status": None,
                "previous_status": previous_status or None,
            }
        elif previous_status in {"completed", "failed", "stopped", "canceled", "blocked", "aborted"}:
            result = {
                "reconciled": False,
                "reason": "already_terminal",
                "run_id": run_id,
                "terminal_status": previous_status,
                "previous_status": previous_status,
            }
        else:
            mapped_status = (
                "stopped"
                if str(terminal_status or "").strip().lower() in {"canceled", "cancelled"}
                else str(terminal_status or "").strip().lower()
            )
            if mapped_status not in {"completed", "failed", "stopped", "canceled", "blocked", "aborted"}:
                mapped_status = "failed"
            # One PATCH writes canonical totals, stop trace and the terminal
            # status together.  This is deliberately not preceded by the
            # generic status-only reconciler.
            supabase_client.update_run_status(
                str(run_id),
                mapped_status,
                dict(canary_terminal_payload["totals"]),
                dict(canary_terminal_payload["summary"]),
            )
            result = {
                "reconciled": True,
                "reason": "follow_60s_atomic_terminal_reconciliation",
                "run_id": run_id,
                "terminal_status": mapped_status,
                "previous_status": previous_status or None,
            }
            log(
                "info", "follow_60s_terminal_totals_rebuilt_from_canonical_events",
                account_id=account_id, request_id=request_id, run_id=run_id,
                total_follow=canary_terminal_payload["total_follow"],
                total_like=canary_terminal_payload["total_like"],
                db_terminal_status=mapped_status,
            )
    else:
        result = reconcile_linked_ig_run_terminal(
            run_id=run_id,
            terminal_status=terminal_status,
            account_id=account_id,
        )
    if result.get("reconciled"):
        payload: dict[str, Any] = {
            "request_id": request_id,
            "previous_status": result.get("previous_status"),
            "terminal_status": result.get("terminal_status"),
        }
        if exit_code is not None:
            payload["exit_code"] = exit_code
        _audit(
            account_id=account_id,
            action_type="orphan_running_run_reconciled",
            status="success",
            message="Linked ig_runs row reconciled after subprocess exit.",
            run_id=str(result.get("run_id") or run_id or "") or None,
            payload=payload,
        )
        log(
            "info",
            "orphan_running_run_reconciled",
            account_id=account_id,
            request_id=request_id,
            run_id=result.get("run_id"),
            previous_status=result.get("previous_status"),
            terminal_status=result.get("terminal_status"),
        )
    return result


def _upsert_operator_review_action(
    *,
    decision: IncidentDecision,
    incident_id: str,
    account_id: str,
    request_id: str,
    run_id: str | None,
) -> dict[str, Any]:
    if not decision.requires_operator_review:
        return {}
    is_wrong_password = (
        decision.reason_code == "instagram_credentials_rejected"
        and decision.metadata_safe.get("domain") == "auto_login"
    )
    action_type = "update_instagram_password" if is_wrong_password else "operator_review_required"
    action_status = "pending" if is_wrong_password else "pending_verification"
    action_title = (
        "Mot de passe Instagram à mettre à jour"
        if is_wrong_password
        else decision.operator_label or "Runtime failure requires operator review"
    )
    dedupe_key = (
        f"account:{account_id}:dashboard_action:update_instagram_password"
        if is_wrong_password
        else f"account:{account_id}:run:{run_id or request_id}:dashboard_action:operator_review_required"
    )
    action_metadata = {
        "source": "run_dispatcher",
        "request_id": request_id,
        "run_id": run_id,
        "reason": decision.reason_code,
        "reason_code": decision.reason_code,
        "phase": decision.metadata_safe.get("phase"),
        "incident_type": decision.incident_type,
        "causal_contract": "same_event_wrong_password_v1" if is_wrong_password else "canonical_operator_review",
    }
    return supabase_client.call_rpc(
        "upsert_account_dashboard_action",
        {
            "p_account_id": account_id,
            "p_client_id": None,
            "p_incident_id": incident_id,
            "p_action_type": action_type,
            "p_status": action_status,
            "p_title": action_title,
            "p_dedupe_key": dedupe_key,
            "p_safe_client_message": (
                "Instagram a refusé les identifiants enregistrés. Mettez à jour le mot de passe pour reprendre la connexion."
                if is_wrong_password
                else None
            ),
            "p_admin_message": decision.admin_message or decision.action_required,
            "p_assistant_message": decision.action_required or "Human review is required before the next launch.",
            "p_action_label": "Mettre à jour le mot de passe" if is_wrong_password else "Mark reviewed",
            "p_action_deep_link": "/instagram-client?view=account" if is_wrong_password else "/instagram-dashboard/incidents",
            "p_severity": decision.severity,
            "p_audience": "client" if is_wrong_password else "admin",
            "p_requires_client_action": is_wrong_password,
            "p_blocking_campaign": decision.blocking_campaign,
            "p_metadata": action_metadata,
        },
    )


def _update_incident_recovery_state(
    *,
    incident_id: str,
    state: str,
    original_run_id: str | None,
    resume_run_id: str | None,
) -> None:
    """Best-effort enrichment for the existing human-resume incident."""
    iid = str(incident_id or "").strip()
    if not iid:
        return
    try:
        rows = supabase_client._request_json(
            "GET",
            "account_incidents",
            query={"select": "id,metadata", "id": f"eq.{iid}", "limit": "1"},
        ) or []
        existing = rows[0].get("metadata") if rows and isinstance(rows[0], dict) else {}
        metadata = dict(existing) if isinstance(existing, dict) else {}
        metadata.update(
            {
                "recovery_state": str(state or "").strip(),
                "original_run_id": str(original_run_id or "").strip() or None,
                "resume_run_id": str(resume_run_id or "").strip() or None,
            }
        )
        supabase_client._request_json(
            "PATCH",
            "account_incidents",
            query={"id": f"eq.{iid}"},
            body={"metadata": metadata, "updated_at": datetime.now(timezone.utc).isoformat()},
            prefer_representation=False,
        )
    except Exception as exc:
        log(
            "warning",
            "incident_recovery_state_update_failed",
            incident_id=iid,
            state=state,
            error=str(exc)[:200],
        )


def _project_missing_worker_terminal_summary(*, run_row: dict[str, Any], account_id: str,
                                             run_id: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Missing worker terminal output: reuse already-reconciled canonical totals.

    No receipt reread/replay. Unknown quota remains unknown if the worker died
    before persisting it; never infer it from a different run or current settings.
    """
    from terminal_summary_projection import project_terminal_summary, terminal_reason
    summary = dict(run_row.get("performance_summary") or {})
    count = run_row.get("total_follow")
    if (run_row.get("id") != run_id or run_row.get("account_id") != account_id
        or summary.get("terminal_reconciliation_source") != "canonical_event_reconciliation"
        or "terminal_progress_reconciled" in summary
        or summary.get("terminal_exception_intercepted") is True
        or "follows_completed_count" in summary
        or not isinstance(count, int) or isinstance(count, bool) or count < 0):
        return summary, None
    from account_session_resume_plan_store import load_resume_plan
    try:
        existing = load_resume_plan(run_id=run_id, request_timeout=3.0, max_retries=0) or {}
    except Exception as exc:
        log("error", "process_death_resume_plan_read_failed", run_id=run_id,
            error_type=type(exc).__name__)
        existing = {}
    plan = existing.get("plan") or {}
    if "follow_quota_target" not in summary:
        target = plan.get("follow_quota_target", (plan.get("quota_targets") or {}).get("follow"))
        if isinstance(target, int) and not isinstance(target, bool) and target >= 0:
            summary["follow_quota_target"] = target
    summary.update(account_id=account_id, run_id=run_id)
    if terminal_reason(summary) == "unknown":
        summary["root_failure_code"] = "worker_exit_nonzero"
    summary = project_terminal_summary(summary, persisted_follow_count=count)
    summary["terminal_progress_source"] = "reconcile_ig_run_canonical_totals_v1"
    summary["worker_terminal_projection_missing"] = True
    try:
        supabase_client._request_json("PATCH", "ig_runs",
            query={"id": f"eq.{run_id}", "account_id": f"eq.{account_id}"},
            body={"performance_summary": summary}, request_timeout=3.0, max_retries=0)
    except Exception as exc:
        log("error", "process_death_summary_projection_write_failed", run_id=run_id,
            error_type=type(exc).__name__)
    return summary, existing


def _proven_preflight_binding_error(*, request: dict, run: dict, hold: dict) -> bool:
    """A cleared hold proves physical success; a summary flag alone never does."""
    record = lambda value: value if isinstance(value, dict) else {}
    metadata = record(request.get("metadata_safe"))
    policy = record(metadata.get("resume_plan"))
    summary = record(run.get("performance_summary"))
    from instagram_action_restriction import validate_restriction_preflight_policy
    valid, _, incident = validate_restriction_preflight_policy(policy)
    present = lambda value: isinstance(value, str) and bool(value.strip())
    return bool(
        valid and request.get("requested_run_type") == "account_session"
        and metadata.get("recovery_mode") == "human_confirmed_resume"
        and metadata.get("restriction_preflight_only") is True
        and all(present(request.get(k)) for k in ("id", "account_id", "run_id"))
        and request.get("run_id") == run.get("id")
        and request.get("account_id") == run.get("account_id") == hold.get("account_id")
        and policy.get("account_id") == request.get("account_id")
        and present(metadata.get("authorization_id"))
        and policy.get("authorization_id") == metadata.get("authorization_id")
        and present(metadata.get("resume_plan_id"))
        and policy.get("resume_plan_id") == metadata.get("resume_plan_id")
        and incident == metadata.get("incident_id") == hold.get("incident_id")
        and summary.get("physical_preflight_passed") is True
        and summary.get("restriction_preflight_only") is True
        and type(summary.get("business_actions_executed")) is int
        and summary["business_actions_executed"] == 0
        and all(type(run.get(k)) is int and run[k] == 0
                for k in ("total_follow", "total_like", "total_dm", "total_story"))
        and hold.get("status") == "cleared"
        and hold.get("verified_by_run_id") == run.get("id")
        and present(hold.get("verified_cleared_at"))
    )


def _authoritative_success_before_internal_failure(
    *, request: dict, run: dict, hold: dict | None,
    failure_summary: dict, cleanup_completed: bool | None,
    lock_released: bool | None,
    proof_sources: tuple[dict, ...] = (),
) -> tuple[bool, str]:
    """Recognize existing durable success; never infer it from an error flag."""
    if cleanup_completed is not True or lock_released is not True:
        return False, "cleanup_or_lock_unproved"
    if not all(isinstance(value, dict) for value in (request, run, failure_summary)):
        return False, "record_invalid"
    if not request.get("id") or not request.get("run_id") or not request.get("account_id"):
        return False, "request_binding_missing"
    if request.get("run_id") != run.get("id") or request.get("account_id") != run.get("account_id"):
        return False, "request_run_binding_mismatch"
    metadata = request.get("metadata_safe") if isinstance(request.get("metadata_safe"), dict) else {}
    if metadata.get("restriction_preflight_only") is True:
        if not isinstance(hold, dict):
            return False, "preflight_hold_missing"
        from restriction_preflight_terminal_contract import validate_terminal
        summary = run.get("performance_summary") if isinstance(run.get("performance_summary"), dict) else {}
        # Inspect original sources as well as the merged view. Presence includes
        # null/malformed values: dictionary precedence must never erase rejection.
        key = "restriction_preflight_terminal_contract"
        sources = (summary, failure_summary, *proof_sources)
        if any(not isinstance(source, dict) for source in sources):
            return False, "record_invalid"
        proofs = [source[key] for source in sources if key in source]
        if proofs:
            for source in sources:
                if any(name in source and (
                           type(source[name]) is not type(summary.get(name))
                           or source[name] != summary.get(name))
                       for name in ("physical_preflight_passed", "restriction_preflight_only",
                                    "business_actions_executed", "preflight_cleanup_completed")):
                    return False, "restriction_preflight_terminal_proof_rejected"
            for proof in proofs:
                candidate = {**run, "performance_summary": {**summary, key: proof}}
                validated = validate_terminal(
                    request=request, run=candidate, hold=hold,
                    cleanup_completed=cleanup_completed, lock_released=lock_released,
                )
                if validated.get("ok") is not True or proof != proofs[0]:
                    return False, "restriction_preflight_terminal_proof_rejected"
            return True, "restriction_preflight_terminal_success"
        # Compatibility for the already-observed failure shape where the
        # internal serializer replaced the successful summary. The separate
        # cleared hold and exact zero-action bindings remain mandatory.
        candidate = dict(run)
        candidate["performance_summary"] = {**(run.get("performance_summary") or {}), **failure_summary}
        return (_proven_preflight_binding_error(request=request, run=candidate, hold=hold),
                "restriction_preflight_terminal_success")

    persisted = run.get("performance_summary") if isinstance(run.get("performance_summary"), dict) else {}
    incoming_contract = (failure_summary.get("phase_terminal_contract")
                         if isinstance(failure_summary.get("phase_terminal_contract"), dict) else {})
    if (failure_summary.get("session_status") in {"failed", "aborted"}
            or failure_summary.get("exit_code") not in (None, 0)
            or incoming_contract.get("ok") is False):
        # A later operation's explicit terminal failure cannot be hidden by a
        # previously persisted success snapshot from another causal boundary.
        return False, "incoming_terminal_failure_contradicts_persisted_success"
    contract = persisted.get("phase_terminal_contract") if isinstance(persisted.get("phase_terminal_contract"), dict) else {}
    phases = contract.get("phases") if isinstance(contract.get("phases"), dict) else {}
    from account_session_orchestrator import _TERMINAL_PHASE_STATUSES
    proven = bool(
        request.get("requested_run_type") == "account_session"
        and run.get("status") == "completed" and bool(run.get("finished_at"))
        and persisted.get("session_status") == "success"
        and persisted.get("exit_code") == 0
        and contract.get("ok") is True
        and contract.get("reason") == "all_planned_phases_terminal"
        and set(phases) == {"welcome", "follow", "unfollow", "outreach"}
        and all(value in _TERMINAL_PHASE_STATUSES for value in phases.values())
        and contract.get("terminal_statuses") == sorted(_TERMINAL_PHASE_STATUSES)
        and isinstance(contract.get("non_terminal_phases"), dict)
        and not contract["non_terminal_phases"]
    )
    return proven, ("account_session_phase_terminal_success" if proven
                    else "account_session_success_unproved")


def _publish_run_failure_incident(
    *,
    request_id: str,
    account_id: str,
    run_id: str | None,
    run_type: str | None,
    exit_code: int,
    timed_out: bool,
    canceled: bool,
    worker_summary: dict[str, Any] | None = None,
    request_snapshot: dict[str, Any] | None = None,
    request_metadata: dict[str, Any] | None = None,
    cleanup_completed: bool | None = None,
    lock_released: bool | None = None,
    device_lock_stop: bool = False,
) -> None:
    try:
        effective_request_metadata = dict(
            request_metadata
            or (request_snapshot or {}).get("metadata_safe")
            or {}
        )
        terminal_existing_plan = None
        run_status: str | None = None
        performance_summary: dict[str, Any] | None = dict(worker_summary or {}) or None
        if device_lock_stop:
            performance_summary = {**(performance_summary or {}),
                                   "canonical_stop_reason": DEVICE_LOCK_RENEWAL_NOT_PROVEN}
        if run_id:
            try:
                run_row = supabase_client.load_run_row(run_id) or {}
                run_status = str(run_row.get("status") or "").strip() or None
                raw_summary = run_row.get("performance_summary")
                failure = {**(raw_summary if isinstance(raw_summary, dict) else {}),
                           **(performance_summary or {})}
                if failure:
                    performance_summary = failure
                # Classification is evidence-driven. Any downstream error name
                # may reach this boundary, so only the exact persisted success
                # contract can suppress a new account-blocking incident.
                proof_candidate = bool(
                    run_status == "completed"
                    or (isinstance(raw_summary, dict)
                        and raw_summary.get("physical_preflight_passed") is True)
                )
                if not (timed_out or device_lock_stop or canceled) and proof_candidate:
                    try:
                        request_row = get_account_run_request(request_id) or {}
                        evidence_run, evidence_hold = run_row, None
                        if (request_row.get("metadata_safe") or {}).get("restriction_preflight_only") is True:
                            from restriction_preflight_terminal_contract import load_terminal_evidence
                            request_incident_id = str(
                                (request_row.get("metadata_safe") or {}).get("incident_id") or ""
                            )
                            evidence_run, evidence_hold = load_terminal_evidence(
                                run_id=run_id, account_id=account_id,
                                incident_id=request_incident_id)
                        proven, proof_kind = _authoritative_success_before_internal_failure(
                            request=request_row, run=evidence_run, hold=evidence_hold,
                            failure_summary=failure, cleanup_completed=cleanup_completed,
                            lock_released=lock_released,
                            proof_sources=(
                                raw_summary if raw_summary is not None else {},
                                worker_summary if worker_summary is not None else {},
                            ))
                    except Exception as proof_exc:
                        proven, proof_kind = False, "success_proof_load_failed"
                        log("warning", "post_success_proof_load_failed",
                            account_id=account_id, request_id=request_id, run_id=run_id,
                            error=str(proof_exc)[:300])
                    if proven:
                        reason = str(failure.get("reason") or failure.get("root_failure_code") or "internal_error")
                        log("error", "post_success_internal_reconciliation_failed",
                            account_id=account_id, request_id=request_id, run_id=run_id,
                            reason=reason, failure_module=failure.get("failure_module"),
                            failure_function=failure.get("failure_function"), success_proof=proof_kind)
                        _audit(account_id=account_id,
                            action_type="account_session_terminal_contract_failed", status="failed",
                            message="Authoritative operation success preserved; internal reconciliation requires repair.",
                            run_id=run_id, payload={"request_id": request_id, "reason": reason,
                                "authoritative_success_preserved": True, "success_proof": proof_kind,
                                "failure_module": failure.get("failure_module"),
                                "failure_function": failure.get("failure_function")})
                        return
                if performance_summary is None and isinstance(raw_summary, dict):
                    performance_summary = raw_summary
                if run_type == "outreach_session" and performance_summary:
                    from terminal_summary_projection import project_terminal_summary
                    performance_summary = project_terminal_summary(performance_summary)
                if run_type == "account_session" and run_status in {"failed", "aborted"}:
                    effective_row = {**run_row, "performance_summary": {
                        **(raw_summary if isinstance(raw_summary, dict) else {}),
                        **(performance_summary or {}),
                    }}
                    performance_summary, terminal_existing_plan = _project_missing_worker_terminal_summary(
                        run_row=effective_row, account_id=account_id, run_id=run_id,
                    )
            except Exception as exc:
                log(
                    "warning",
                    "run_incident_summary_load_failed",
                    account_id=account_id,
                    request_id=request_id,
                    run_id=run_id,
                    error=str(exc)[:300],
                )
        if performance_summary is None and _is_login_run_type(run_type):
            request_reason = str((request_snapshot or {}).get("error_code") or "").strip()
            if request_reason and request_reason not in {
                "worker_exit_nonzero",
                "run_worker_failure",
                "unknown_error",
                "no_structured_reason",
            }:
                auto_login_metadata = dict((request_snapshot or {}).get("metadata_safe") or {})
                performance_summary = {
                    "domain": "auto_login",
                    "run_type": run_type,
                    "reason_code": request_reason,
                    "phase": str(auto_login_metadata.get("phase") or "").strip() or None,
                    "request_id": request_id,
                    "run_id": run_id,
                }
        retry_decision = None if device_lock_stop else classify_recoverable_python_retry(
            performance_summary=performance_summary,
            request_metadata=effective_request_metadata,
            run_id=run_id,
            cleanup_completed=cleanup_completed,
            lock_released=lock_released,
        )
        if retry_decision is not None and retry_decision.applies and (
            retry_decision.restart_allowed or retry_decision.retries_exhausted
        ):
            plan = (
                performance_summary.get("auto_restart_resume_plan")
                if isinstance(performance_summary, dict)
                else {}
            )
            plan = dict(plan) if isinstance(plan, dict) else {}
            persistence_status = str(
                (performance_summary or {}).get("resume_plan_persistence_status") or ""
            ).strip()
            if persistence_status in {
                "confirmed_after_write",
                "confirmed_after_ambiguous_response",
            }:
                persisted = {
                    "persisted": True,
                    "reason": "authoritative_worker_plan_confirmed",
                }
            else:
                from account_session_resume_plan_store import (
                    record_automatic_retry_terminal_state,
                )

                persisted = record_automatic_retry_terminal_state(
                    run_id=str(run_id or ""),
                    retry_decision=retry_decision,
                    cleanup_completed=cleanup_completed is True,
                    lock_released=lock_released is True,
                    quota_remaining=plan.get("quota_remaining")
                    if isinstance(plan.get("quota_remaining"), dict)
                    else {},
                    phases_to_run=plan.get("phases_to_run")
                    if isinstance(plan.get("phases_to_run"), dict)
                    else {},
                    scheduled_at=str(effective_request_metadata.get("scheduled_at") or "")
                    or None,
                    claimed_at=str(effective_request_metadata.get("claimed_at") or "")
                    or None,
                )
            if retry_decision.retries_exhausted:
                try:
                    supabase_client.insert_runtime_event(
                        {
                            "event_type": retry_decision.event_type,
                            "severity": "warning",
                            "visibility": "admin_only",
                            "account_id": account_id,
                            "run_id": run_id,
                            "job_id": request_id,
                            "source": "run_dispatcher",
                            "reason": "auto_restart_retries_exhausted",
                            "message": "Recoverable Python retries exhausted.",
                            "metadata": {
                                "business_session_id": retry_decision.business_session_id,
                                "attempt_id": retry_decision.attempt_id,
                                "retry_index": retry_decision.retry_index,
                                "root_failure_code": retry_decision.root_failure_code,
                                "failure_signature": retry_decision.failure_signature,
                                "retries_completed": "2/2",
                            },
                        }
                    )
                except Exception as exc:
                    log(
                        "warning",
                        "recoverable_python_retries_exhausted_event_failed",
                        account_id=account_id,
                        run_id=run_id,
                        error=str(exc)[:200],
                    )
                try:
                    account_username = supabase_client.get_account_username(account_id) or "unknown"
                except Exception:
                    account_username = "unknown"
                incident_notifications.dispatch_python_retries_exhausted_notification(
                    account_id=account_id,
                    account_username=account_username,
                    run_id=run_id,
                    request_id=request_id,
                    business_session_id=retry_decision.business_session_id,
                    phase=str((performance_summary or {}).get("failure_phase") or "unfollow"),
                    root_failure_code=retry_decision.root_failure_code,
                    failure_signature=retry_decision.failure_signature,
                    quota_remaining=plan.get("quota_remaining")
                    if isinstance(plan.get("quota_remaining"), dict)
                    else {},
                    cleanup_completed=cleanup_completed is True,
                )
            log(
                "info",
                retry_decision.event_type,
                account_id=account_id,
                request_id=request_id,
                run_id=run_id,
                business_session_id=retry_decision.business_session_id,
                attempt_id=retry_decision.attempt_id,
                retry_index=retry_decision.retry_index,
                restart_allowed=retry_decision.restart_allowed,
                retries_exhausted=retry_decision.retries_exhausted,
                persisted=bool(persisted.get("persisted")),
            )
            return

        decision = classify_terminal_run_failure(
            exit_code=exit_code,
            timed_out=timed_out,
            run_status=run_status,
            canceled=canceled,
            performance_summary=performance_summary,
            run_type=run_type,
            device_lock_stop=device_lock_stop,
        )
        log(
            "info",
            "run_incident_classified",
            account_id=account_id,
            request_id=request_id,
            run_id=run_id,
            run_type=run_type or None,
            exit_code=exit_code,
            timed_out=timed_out,
            **decision.to_log_fields(),
        )
        if not decision.should_publish:
            return
        try:
            account_username = supabase_client.get_account_username(account_id) or None
        except Exception:
            account_username = None
        original_run_ref = (
            str(
                effective_request_metadata.get("original_run_id")
                or effective_request_metadata.get("prior_run_id")
                or ""
            ).strip()
            if str(effective_request_metadata.get("recovery_mode") or "")
            == "human_confirmed_resume"
            else ""
        )
        payload = build_run_failure_incident_payload(
            decision,
            account_id=account_id,
            account_username=account_username,
            run_id=run_id,
            run_request_id=request_id,
            run_type=run_type,
            dedupe_run_ref=original_run_ref or None,
            device_id=str((request_snapshot or {}).get("device_id") or "").strip() or None,
            app_instance_id=str((request_snapshot or {}).get("app_instance_id") or "").strip() or None,
        )
        if run_type == "account_session":
            phase_summary = build_account_session_phase_notification_summary(
                performance_summary,
                effective_request_metadata,
                primary_failure_reason=str(payload.get("failure_reason") or ""),
            )
            payload_metadata = payload.get("metadata")
            if isinstance(payload_metadata, dict):
                payload_metadata["phase_summary"] = phase_summary
        if original_run_ref and run_id:
            # Preserve the original incident's dedupe lineage without replacing
            # the authoritative physical run.  Recovery finalization is
            # intentionally latest-run scoped and must resolve the resume plan
            # that actually failed.
            payload["metadata"]["resume_run_id"] = run_id
            payload["metadata"]["original_run_id"] = original_run_ref
        result = runtime_incidents.publish_account_incident(**payload)
        incident_id = str(result.get("incident_id") or "").strip()
        if run_id and incident_id:
            if str(effective_request_metadata.get("recovery_mode") or "") == "human_confirmed_resume":
                original_run_id = str(
                    effective_request_metadata.get("original_run_id")
                    or effective_request_metadata.get("prior_run_id")
                    or ""
                ).strip()
                from account_session_resume_plan_store import mark_resume_outcome

                mark_resume_outcome(
                    original_run_id=original_run_id,
                    succeeded=False,
                    reason_code=decision.reason_code,
                )
                _update_incident_recovery_state(
                    incident_id=str(effective_request_metadata.get("incident_id") or incident_id),
                    state="reintervention_required",
                    original_run_id=original_run_id,
                    resume_run_id=run_id,
                )
            # Original outcome/dedupe is history; the actual failed run owns
            # the current plan and the next human authorization. Do this last
            # so updating the original plan cannot hide the current terminal.
            from account_session_resume_plan_store import record_terminal_failure

            terminal_result = record_terminal_failure(
                run_id=run_id,
                incident_type=decision.incident_type,
                reason_code=decision.reason_code,
                incident_id=incident_id,
                **({"terminal_summary": performance_summary,
                    "existing_resume_plan": terminal_existing_plan}
                   if device_lock_stop or (performance_summary or {}).get("terminal_progress_reconciled") is True else {}),
            )
            if not terminal_result.get("persisted"):
                log("error", "resume_plan_terminal_reconciliation_required",
                    account_id=account_id, request_id=request_id, run_id=run_id,
                    incident_id=incident_id, reason_code=decision.reason_code,
                    persist_reason=terminal_result.get("reason"))
        action_id = None
        if (
            incident_id
            and decision.requires_operator_review
            and str(effective_request_metadata.get("recovery_mode") or "")
            != "human_confirmed_resume"
        ):
            action = _upsert_operator_review_action(
                decision=decision,
                incident_id=incident_id,
                account_id=account_id,
                request_id=request_id,
                run_id=run_id,
            )
            action_id = action.get("id") if isinstance(action, dict) else None
            if action_id:
                _audit(
                    account_id=account_id,
                    action_type="operator_review_action_created",
                    status="success",
                    message="Canonical operator review action created for a runtime incident.",
                    run_id=run_id,
                    payload={
                        "incident_id": incident_id,
                        "dashboard_action_id": str(action_id),
                        "request_id": request_id,
                        "incident_type": decision.incident_type,
                        "reason": decision.reason_code,
                        "blocking_campaign": decision.blocking_campaign,
                    },
                )
                # Auto Login uses the canonical incident notifier so one
                # failure cannot emit both a precise incident notification and
                # a second generic operator-review notification.
                if decision.metadata_safe.get("domain") != "auto_login":
                    incident_notifications.dispatch_operator_review_action_notification(
                        event="created",
                        action_id=str(action_id),
                        incident_id=incident_id,
                        account_id=account_id,
                        account_username=account_username or "unknown",
                        reason=decision.admin_message or decision.reason_code,
                        final_status="pending_verification",
                        operator_id="system",
                    )
        log(
            "info",
            "run_incident_publish_result",
            account_id=account_id,
            request_id=request_id,
            run_id=run_id,
            incident_type=decision.incident_type,
            reason_code=decision.reason_code,
            published=bool(result.get("published")),
            publish_reason=result.get("reason"),
            incident_id=incident_id or None,
            dashboard_action_id=action_id,
            occurrence_count=result.get("occurrence_count"),
        )
    except Exception as exc:
        log(
            "warning",
            "run_incident_publish_unexpected_error",
            account_id=account_id,
            request_id=request_id,
            run_id=run_id,
            error=str(exc)[:300],
        )


def _finalize_manual_run_after_subprocess(
    cfg: DispatcherConfig,
    *,
    request_id: str,
    account_id: str,
    exit_code: int,
    timed_out: bool = False,
    request_snapshot: dict[str, Any] | None = None,
    cleanup_completed: bool | None = None,
    lock_released: bool | None = None,
    cooperative_stop: dict[str, Any] | None = None,
    login_bootstrap_stderr: str | None = None,
) -> None:
    canonical_latest = get_account_run_request(
        request_id,
        bounded_pre_device=(int(exit_code) == PRE_DEVICE_SAFE_STOP_EXIT_CODE),
    )
    latest = canonical_latest or request_snapshot or {}
    run_id = str(latest.get("run_id") or "").strip() or None
    run_type = str(
        latest.get("requested_run_type")
        or (request_snapshot or {}).get("requested_run_type")
        or ""
    ).strip().lower()
    canceled = bool(latest.get("cancel_requested_at")) or str(latest.get("status") or "").strip().lower() == "canceled"
    request_metadata = dict(
        latest.get("metadata_safe")
        or (request_snapshot or {}).get("metadata_safe")
        or {}
    )
    if run_type == 'outreach_session' and request_metadata.get('outreach_slot_v1'):
        from outreach_terminal_receipt import validate_terminal_receipt, receipt_allows_success
        terminal = None
        try:
            terminal = supabase_client.call_rpc_once('read_outreach_terminal_v2', {'p_request_id': request_id}, timeout_seconds=5.0)
            if not terminal and timed_out:
                terminal = supabase_client.call_rpc_once('finish_outreach_slot_v2', {
                    'p_request_id':request_id, 'p_reason':'dispatcher_watchdog',
                    'p_cleanup_ok':False, 'p_observations':{}}, timeout_seconds=5.0)
            expected = dict(request_metadata['outreach_slot_v1'])
            expected.update(request_id=request_id, account_id=account_id)
            terminal = validate_terminal_receipt(terminal, expected, run_id=run_id)
        except Exception as exc:
            terminal = None
            log('error','outreach_terminal_projection_unavailable',request_id=request_id,error=str(exc)[:160])
        cleanup_completed = bool(terminal and terminal.get('cleanup_ok'))
        if exit_code == 0 and (not terminal or not receipt_allows_success(terminal)):
            exit_code = 1
    if latest.get("claimed_at"):
        request_metadata.setdefault("claimed_at", latest.get("claimed_at"))

    # Fleet cancellation is NOT an operator override. Only a freshly loaded,
    # canonical receipt may select this path; malformed Fleet provenance must
    # never fall through to the historical incident-resolving Stop branch.
    fleet_marked = (latest.get('cancel_reason') == 'fleet_hold'
                    or 'fleet_cancellation_v1' in request_metadata)
    if fleet_marked:
        from fleet_runtime_barrier import FleetBlocked
        receipt = request_metadata.get('fleet_cancellation_v1')
        if (not isinstance(canonical_latest, dict) or not canonical_latest
                or not canceled or not isinstance(receipt, dict)
                or latest.get('cancel_reason') != 'fleet_hold'
                or latest.get('id') != request_id
                or latest.get('account_id') != account_id
                or receipt.get('termination_source') != 'fleet_control'
                or receipt.get('termination_reason') != 'fleet_hold'
                or type(receipt.get('revision')) is not int
                or receipt['revision'] < 0):
            raise FleetBlocked('fleet_cancellation_provenance_unproven')
        session = _FLEET_EXECUTIONS.get(request_id)
        expected = dict(account_id=account_id, request_id=request_id,
                        attempt_id=run_id, consumer_instance_id=cfg.worker_id)
        if (session is None or not run_id
                or any(receipt.get(k) != v for k, v in expected.items())
                or any(session.binding.get(k) != v for k, v in expected.items())
                or not receipt.get('consumer_boot_id')
                or receipt['consumer_boot_id'] != session.binding.get('consumer_boot_id')):
            raise FleetBlocked('fleet_cancellation_owner_unproven')
        # This path proves group absence, persists canonical reconciliation,
        # and only then submits the exact-revision ACK. No business incident,
        # resume authorization, restriction, or account setting is rewritten.
        session.reconcile()
        _audit(
            account_id=account_id, action_type='fleet_run_canceled',
            status='success', message='Run reconciled for Fleet Hold.',
            run_id=run_id,
            payload={'request_id': request_id, 'exit_code': exit_code,
                     'termination_source': 'fleet_control',
                     'termination_reason': 'fleet_hold'},
        )
        return

    stop_proof = dict(cooperative_stop or {})
    device_lock_stop = (
        run_type == "account_session"
        and timed_out
        and stop_proof.get("originating_stop_reason") == DEVICE_LOCK_RENEWAL_NOT_PROVEN
    )
    owner_stop_during_renewal = bool(
        run_type == "account_session"
        and timed_out
        and canceled
        and canonical_latest
        and canonical_latest.get("id") == request_id
        and canonical_latest.get("account_id") == account_id
        and canonical_latest.get("cancel_reason") == "botapp_manual_stop"
        and run_id
        and stop_proof.get("lock_renewal_request_mismatch_run_id") == run_id
    )
    if (
        run_type == "account_session"
        and not device_lock_stop
        and int(exit_code) == PRE_DEVICE_SAFE_STOP_EXIT_CODE
        and run_id
    ):
        result = supabase_client.mark_pre_device_safe_stop_v1(
            run_id=run_id,
            request_id=request_id,
            worker_id=cfg.worker_id,
            reason_code="control_plane_unavailable_pre_device",
        )
        if not bool(result.get("ok")):
            raise RuntimeError(
                str(result.get("reason") or "pre_device_safe_stop_rejected")
            )
        log(
            "warning",
            "account_session_pre_device_safe_stop_committed",
            account_id=account_id,
            request_id=request_id,
            run_id=run_id,
            zero_work_certified=True,
            generic_terminalization_used=False,
        )
        # Recovery is evaluated immediately after the canonical zero-work
        # certificate instead of waiting for the periodic Auto Restart cadence.
        run_auto_restart_dispatcher_tick(
            worker_id=cfg.worker_id,
            dispatcher_reliable=True,
        )
        return

    if stop_proof:
        request_metadata["cooperative_stop"] = stop_proof
    if (
        run_type == "account_session"
        and stop_proof.get("acknowledged") is True
        and stop_proof.get("originating_stop_reason") == "scheduled_business_deadline"
    ):
        _safe_complete_account_run_request(request_id, cfg.worker_id, "completed")
        _reconcile_linked_run(
            account_id=account_id,
            run_id=run_id,
            terminal_status="completed",
            request_id=request_id,
            exit_code=0,
        )
        if run_id:
            from account_session_resume_plan_store import record_end_of_session

            record_end_of_session(
                run_id=run_id,
                session_plan={
                    "restart_allowed": False,
                    "restart_block_reason": "scheduled_business_deadline",
                    "terminal_reason_code": "scheduled_business_deadline",
                    "session_termination_class": "scheduled_safe_stop",
                    "first_causal_reason": "scheduled_business_deadline",
                },
                session_status="success",
            )
        _audit(
            account_id=account_id,
            action_type="account_session_scheduled_safe_stop",
            status="success",
            message="Account session cooperatively stopped at its canonical business deadline.",
            run_id=run_id,
            payload={"request_id": request_id, **stop_proof},
        )
        return

    if timed_out and not (owner_stop_during_renewal or (device_lock_stop and canceled)):
        lock_stop_message = (
            "Dispatcher stopped the Worker because device lock renewal could not be proven."
            if device_lock_stop else ""
        )
        if _is_login_run_type(run_type):
            _terminal_result, timeout_summary = _terminalize_auto_login_failure(
                cfg=cfg,
                request_id=request_id,
                account_id=account_id,
                run_id=run_id,
                internal_reason="dispatcher_watchdog_timeout",
                phase="cleanup",
                exit_code=exit_code,
            )
            timeout_summary["run_type"] = run_type
        else:
            timeout_summary = {}
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "failed",
                error_code=(DEVICE_LOCK_RENEWAL_NOT_PROVEN if device_lock_stop else "dispatcher_watchdog_timeout"),
                error_message_safe=lock_stop_message or "Worker did not exit before the canonical device boundary.",
            )
            _reconcile_linked_run(
                account_id=account_id,
                run_id=run_id,
                terminal_status="failed",
                request_id=request_id,
                exit_code=exit_code,
            )
        _audit(
            account_id=account_id,
            action_type="manual_run_failed",
            status="failed",
            message=(lock_stop_message or
                     "Dispatcher watchdog terminated a Worker that missed its cooperative stop boundary."),
            run_id=run_id,
            payload={"request_id": request_id, **stop_proof},
        )
        _publish_run_failure_incident(
            request_id=request_id,
            account_id=account_id,
            run_id=run_id,
            run_type=run_type,
            exit_code=exit_code,
            timed_out=not device_lock_stop,
            canceled=canceled,
            worker_summary=timeout_summary or None,
            request_snapshot=request_snapshot,
            request_metadata=request_metadata,
            cleanup_completed=cleanup_completed,
            lock_released=lock_released,
            device_lock_stop=device_lock_stop,
        )
        return

    # Cancellation is authoritative even if the child handles SIGTERM and
    # exits with code 0.  Terminalize the durable phase-plan projection too;
    # otherwise a canceled request/run can leave a stale ``run_active`` row
    # indefinitely and make future restart diagnostics contradictory.
    if canceled:
        _safe_complete_account_run_request(request_id, cfg.worker_id, "canceled")
        _reconcile_linked_run(
            account_id=account_id,
            run_id=run_id,
            terminal_status="canceled",
            request_id=request_id,
            exit_code=exit_code,
        )
        if run_id and run_type == "account_session":
            from account_session_resume_plan_store import record_end_of_session

            record_end_of_session(
                run_id=run_id,
                session_plan={
                    "restart_allowed": False,
                    "restart_block_reason": "operator_canceled",
                    "terminal_reason_code": "operator_canceled",
                },
                session_status="success",
            )
            try:
                override = supabase_client.reconcile_operator_canceled_run_v1(
                    account_id=account_id,
                    run_id=run_id,
                    request_id=request_id,
                )
                if override.get("ok") is not True:
                    raise RuntimeError(
                        str(override.get("reason") or "operator_canceled_override_rejected")
                    )
            except Exception as exc:
                # Terminalization already won. Never create an immediate retry;
                # a remaining blocker keeps the natural scheduler fail-closed.
                log(
                    "error",
                    "operator_canceled_override_reconciliation_failed",
                    account_id=account_id,
                    run_id=run_id,
                    request_id=request_id,
                    error_type=type(exc).__name__,
                )
        _audit(
            account_id=account_id,
            action_type="manual_run_canceled",
            status="success",
            message="Manual run canceled.",
            run_id=run_id,
            payload={"request_id": request_id, "exit_code": exit_code},
        )
        return

    if exit_code == 0:
        if _is_orphan_recovery_run_type(run_type):
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "completed",
                error_code="login_surface_restored",
                error_message_safe="Login surface restored.",
            )
            _audit(
                account_id=account_id,
                action_type="login_orphan_recovery_completed",
                status="success",
                message="Orphan login challenge recovery restored login surface.",
                run_id=run_id,
                payload={"request_id": request_id, "exit_code": exit_code, "recovery_state": "login_surface_restored"},
            )
            return
        if run_type == "account_session":
            run_row = supabase_client.load_run_row(run_id or "") or {}
            performance_summary = run_row.get("performance_summary")
            contract = (
                performance_summary.get("phase_terminal_contract")
                if isinstance(performance_summary, dict)
                else None
            )
            # A physical restriction preflight has no business phases. Its
            # success must be proven from the current persisted run and hold;
            # neither exit 0 nor a reason string can bypass the business gate.
            from restriction_preflight_terminal_contract import validate_terminal, load_terminal_evidence
            preflight_marked = (
                request_metadata.get("restriction_preflight_only") is True
                or isinstance(performance_summary, dict)
                and performance_summary.get("restriction_preflight_only") is True
            )
            preflight = {"ok": False}
            if preflight_marked:
                try:
                    run_row, hold = load_terminal_evidence(run_id=run_id,
                        account_id=account_id, incident_id=str(request_metadata.get("incident_id") or ""))
                except Exception:
                    hold = {}  # Missing authoritative evidence cannot grant success.
                preflight = validate_terminal(request=canonical_latest or {}, run=run_row, hold=hold,
                    cleanup_completed=cleanup_completed, lock_released=lock_released)
                if preflight["ok"]:
                    from account_session_resume_plan_store import complete_restriction_preflight
                    stored = complete_restriction_preflight(
                        run_id=run_id, request_id=request_id, account_id=account_id,
                        terminal_summary=performance_summary)
                    if stored.get("persisted") is not True:
                        # The durable physical/terminal proof was validated
                        # above. A bookkeeping failure cannot erase that proof
                        # or be published as another account-blocking incident.
                        # Keep request reconciliation failed and observable.
                        _safe_complete_account_run_request(
                            request_id, cfg.worker_id, "failed",
                            error_code="resume_plan_reconciliation_required",
                            error_message_safe="Successful preflight requires internal plan reconciliation.",
                        )
                        _audit(
                            account_id=account_id,
                            action_type="account_session_terminal_contract_failed",
                            status="failed",
                            message="Successful preflight preserved; internal plan reconciliation failed.",
                            run_id=run_id,
                            payload={"request_id": request_id,
                                     "reason": "resume_plan_reconciliation_required",
                                     "physical_success_preserved": True,
                                     "terminal_checks": preflight.get("checks")},
                        )
                        return
            terminal_ok = (preflight["ok"] if preflight_marked else
                           isinstance(contract, dict) and contract.get("ok") is True)
            if not terminal_ok:
                reason = preflight.get("reason", "account_session_phase_not_terminal")
                _safe_complete_account_run_request(
                    request_id,
                    cfg.worker_id,
                    "failed",
                    error_code=reason,
                    error_message_safe="Account session stopped before every planned phase reached a terminal state.",
                )
                _reconcile_linked_run(
                    account_id=account_id,
                    run_id=run_id,
                    terminal_status="failed",
                    request_id=request_id,
                    exit_code=1,
                )
                _audit(
                    account_id=account_id,
                    action_type="account_session_terminal_contract_failed",
                    status="failed",
                    message="Account session terminal contract was not satisfied.",
                    run_id=run_id,
                    payload={"request_id": request_id, "phase_terminal_contract": contract},
                )
                _publish_run_failure_incident(
                    request_id=request_id,
                    account_id=account_id,
                    run_id=run_id,
                    run_type=run_type,
                    exit_code=1,
                    timed_out=False,
                    canceled=False,
                    request_metadata=request_metadata,
                    cleanup_completed=cleanup_completed,
                    lock_released=lock_released,
                )
                return
        _safe_complete_account_run_request(request_id, cfg.worker_id, "completed")
        _reconcile_linked_run(
            account_id=account_id,
            run_id=run_id,
            terminal_status="completed",
            request_id=request_id,
            exit_code=exit_code,
        )
        summary = _safe_login_provisioner_summary_for_audit(run_id or request_id)
        if _is_login_run_type(run_type):
            _log_auto_login_foreground_package_result(
                account_id=account_id,
                request_id=request_id,
                request_metadata=request_metadata,
                summary=summary,
            )
        _audit(
            account_id=account_id,
            action_type="manual_run_completed",
            status="success",
            message="Manual run completed.",
            run_id=run_id,
            payload={
                "request_id": request_id,
                "exit_code": exit_code,
                **({"login_provisioner_summary": summary} if summary else {}),
            },
        )
        if (
            is_auto_restart_request(request_metadata)
            and str(request_metadata.get("failure_category") or "")
            == "recoverable_python_runtime_failure"
            and run_id
        ):
            from account_session_resume_plan_store import mark_automatic_retry_success

            mark_automatic_retry_success(
                run_id=run_id,
                request_metadata=request_metadata,
            )
        return

    summary = _safe_login_provisioner_summary_for_audit(run_id or request_id)
    if not summary and _is_login_run_type(run_type):
        summary = _known_login_bootstrap_failure(login_bootstrap_stderr)
    if _is_login_run_type(run_type):
        _log_auto_login_foreground_package_result(
            account_id=account_id,
            request_id=request_id,
            request_metadata=request_metadata,
            summary=summary,
        )
    if request_metadata.get("manual_profile_observation") == "v1" and summary:
        reason = str(summary.get("failure_reason") or summary.get("reason") or "")
        if reason in {
            "manual_profile_binding_missing", "manual_profile_foreground_package_mismatch",
            "manual_profile_not_open_or_unproved", "manual_profile_identity_ambiguous",
            "active_instagram_account_mismatch", "manual_profile_publish_disabled",
            "manual_profile_publish_failed", "manual_profile_publish_unproved", "connect_failed",
        }:
            _safe_complete_account_run_request(
                request_id, cfg.worker_id, "blocked", error_code=reason,
                error_message_safe="Manual profile observation did not confirm the current session.",
            )
            _reconcile_linked_run(
                account_id=account_id, run_id=run_id, terminal_status="failed",
                request_id=request_id, exit_code=exit_code,
            )
            _audit(account_id=account_id, action_type="manual_profile_observation_blocked", status="blocked",
                   message="Manual profile observation did not confirm the current session.", run_id=run_id,
                   payload={"request_id": request_id, "reason": reason})
            return
    if _is_orphan_recovery_run_type(run_type):
        from login_orphan_recovery_state import resolve_orphan_recovery_state

        recovery_state = resolve_orphan_recovery_state(account_id)
        terminal_status = "blocked" if recovery_state.get("state") != "login_surface_restored" else "completed"
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            terminal_status,
            error_code=str(recovery_state.get("state") or "recovery_blocked"),
            error_message_safe="Orphan login challenge recovery stopped without restoring login surface.",
        )
        _audit(
            account_id=account_id,
            action_type="login_orphan_recovery_blocked",
            status="blocked",
            message="Orphan login challenge recovery blocked.",
            run_id=run_id,
            payload={
                "request_id": request_id,
                "exit_code": exit_code,
                "recovery_state": recovery_state,
            },
        )
        return
    if _is_login_verification_pause_summary(summary):
        _audit(
            account_id=account_id,
            action_type="manual_run_verification_paused",
            status="paused",
            message="Login provisioning paused awaiting client verification.",
            run_id=run_id,
            payload={
                "request_id": request_id,
                "exit_code": exit_code,
                **({"login_provisioner_summary": summary} if summary else {}),
            },
        )
        log(
            "info",
            "manual_run_verification_paused",
            account_id=account_id,
            request_id=request_id,
            run_id=run_id,
            worker_id=cfg.worker_id,
            exit_code=exit_code,
            final_outcome=str(summary.get("final_outcome") or ""),
            dashboard_action_type=str(summary.get("dashboard_action_type") or ""),
        )
        return

    if _is_login_provisioning_blocked_summary(summary):
        blocked_reason = str(summary.get("failure_reason") or summary.get("reason") or "orphan_challenge_provenance_weak")
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code="orphan_challenge_provenance_weak",
            error_message_safe=CLIENT_SAFE_ORPHAN_CHALLENGE_MESSAGE,
        )
        _reconcile_linked_run(
            account_id=account_id,
            run_id=run_id,
            terminal_status="failed",
            request_id=request_id,
            exit_code=exit_code,
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message="Login provisioning blocked pending canonical challenge recovery.",
            run_id=run_id,
            payload={
                "request_id": request_id,
                "exit_code": exit_code,
                "blocked_reason": blocked_reason,
                **({"login_provisioner_summary": summary} if summary else {}),
            },
        )
        return

    structured_summary = dict(summary or {})
    if run_type == "outreach_session" and run_id:
        from terminal_summary_projection import project_terminal_summary
        try:
            native_run = supabase_client.load_run_row(
                run_id, request_timeout=5.0, max_retries=0,
            ) or {}
            if native_run.get("id") == run_id and native_run.get("account_id") == account_id:
                structured_summary = project_terminal_summary(
                    dict(native_run.get("performance_summary") or {})
                )
        except Exception as exc:
            log("warning", "run_incident_summary_load_failed",
                account_id=account_id, request_id=request_id, run_id=run_id,
                error=type(exc).__name__)
    is_auto_login = _is_login_run_type(run_type)
    internal_reason = str(
        structured_summary.get("reason_code")
        or structured_summary.get("failure_reason")
        or structured_summary.get("reason")
        or ""
    ).strip()
    if is_auto_login:
        terminal_result, structured_summary = _terminalize_auto_login_failure(
            cfg=cfg,
            request_id=request_id,
            account_id=account_id,
            run_id=run_id,
            internal_reason=internal_reason or "unclassified_auto_login_failure",
            phase=str(summary.get("phase") or "").strip() or None,
            exit_code=exit_code,
        )
        structured_summary.update(
            {
                "run_type": run_type,
                "device_id": str((request_snapshot or {}).get("device_id") or "").strip() or None,
                "app_instance_id": str((request_snapshot or {}).get("app_instance_id") or "").strip() or None,
                **({"app_start_attempted": False,
                    "bootstrap_failure": "entrypoint_unavailable"}
                   if summary.get("bootstrap_failure") == "entrypoint_unavailable" else {}),
            }
        )
    else:
        from terminal_summary_projection import native_reason_code
        terminal_code = (
            native_reason_code(internal_reason)
            if run_type == "outreach_session" else ""
        ) or "worker_exit_nonzero"
        terminal_result = _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "failed",
            error_code=terminal_code,
            error_message_safe=f"Worker subprocess exited with code {exit_code}.",
        ) or {}
        _reconcile_linked_run(
            account_id=account_id,
            run_id=run_id,
            terminal_status="failed",
            request_id=request_id,
            exit_code=exit_code,
        )
    _audit(
        account_id=account_id,
        action_type="manual_run_failed",
        status="failed",
        message=f"Manual run failed with exit code {exit_code}.",
        run_id=run_id,
        payload={
            "request_id": request_id,
            "exit_code": exit_code,
            "terminalization": {
                "request_status": terminal_result.get("request_status"),
                "run_status": terminal_result.get("run_status"),
                "persisted_error_code": terminal_result.get("persisted_error_code"),
                "contract": terminal_result.get("reason"),
            },
            **({"login_provisioner_summary": structured_summary} if is_auto_login else {}),
        },
    )
    _publish_run_failure_incident(
        request_id=request_id,
        account_id=account_id,
        run_id=run_id,
        run_type=run_type,
        exit_code=exit_code,
        timed_out=False,
        canceled=canceled,
        worker_summary=structured_summary if is_auto_login or run_type == "outreach_session" else None,
        request_snapshot=request_snapshot,
        request_metadata=request_metadata,
        cleanup_completed=cleanup_completed,
        lock_released=lock_released,
    )


def _terminate_subprocess(
    proc: subprocess.Popen[Any], *, graceful_timeout_seconds: float = 30.0
) -> int:
    fleet_session = _fleet_session_for_child(proc)
    if fleet_session is not None and not fleet_session.is_legacy_unisolated():
        return fleet_session.terminate_process_group(
            graceful_timeout_seconds=graceful_timeout_seconds)
    proc.send_signal(signal.SIGTERM)
    try:
        return int(proc.wait(timeout=max(1.0, float(graceful_timeout_seconds))))
    except subprocess.TimeoutExpired:
        proc.kill()
        return int(proc.wait(timeout=10))


def _wait_for_subprocess(
    cfg: DispatcherConfig,
    proc: subprocess.Popen[Any],
    *,
    request_id: str,
    account_id: str,
    run_type: str | None = None,
    device_id: str | None = None,
    device_lock_renewal: bool = False,
    device_lock_binding: dict[str, Any] | None = None,
    stop_context: StopContext | None = None,
    business_action_deadline: str | None = None,
    scheduled_session_end: str | None = None,
    diagnostics: dict[str, Any] | None = None,
    outreach_cleanup_grace_ms: int | None = None,
) -> tuple[int, bool]:
    if device_lock_renewal:
        try:
            device_lock_binding = device_lock_binding_from_request(
                {"metadata_safe": {"device_lock_binding": device_lock_binding}},
                account_id=account_id, request_id=request_id, device_id=device_id)
            if device_lock_binding["worker_id"] != cfg.worker_id:
                raise ValueError("device_lock_owner_mismatch")
        except ValueError:
            return _terminate_subprocess(proc), True
    fallback_deadline = time.monotonic() + cfg.subprocess_timeout_seconds
    business_deadline = parse_cooperative_stop_utc(business_action_deadline)
    hard_deadline = parse_cooperative_stop_utc(scheduled_session_end)
    if hard_deadline is None and business_deadline is not None:
        hard_deadline = business_deadline + timedelta(minutes=10)
    soft_stop_requested = False
    next_lock_renew = time.monotonic()
    next_request_lease_renew = next_lock_renew
    lock_renew_interval = max(30.0, float(cfg.heartbeat_seconds) * 2.0)
    last_control_plane_error_logged_at: float | None = None
    lease_expiry_event_logged = False

    def capture_cooperative_stop_proof() -> None:
        if stop_context is None or diagnostics is None:
            return
        intent = read_cooperative_stop_intent(stop_context)
        ack = read_cooperative_stop_ack(stop_context)
        if intent is not None:
            diagnostics.update(
                {
                    "soft_stop_requested": True,
                    "originating_stop_reason": intent.get("reason"),
                    "business_action_deadline": intent.get("deadline"),
                    "stop_intent_requested_at": intent.get("requested_at"),
                }
            )
        if ack is not None:
            diagnostics.update(
                {
                    "acknowledged": True,
                    "safe_boundary": ack.get("safe_boundary"),
                    "phase": ack.get("phase"),
                    "session_termination_class": ack.get("session_termination_class"),
                    "stop_acknowledged_at": ack.get("acknowledged_at"),
                }
            )

    while True:
        exit_code = proc.poll()
        if exit_code is not None and _fleet_child_fully_exited(request_id, proc):
            # The Worker can request and ACK a preemptive safe stop before the
            # dispatcher reaches the nominal deadline. Capture that terminal
            # proof before cleanup removes the exact-session token.
            capture_cooperative_stop_proof()
            return int(exit_code), False

        try:
            latest = get_account_run_request(request_id)
            latest = _fleet_supervise_existing(request_id, account_id, cfg.worker_id, latest, proc)
        except Exception as exc:
            # A control-plane read failure must not detach the child.  The old
            # behaviour raised out of this loop, discarded the dispatch Future,
            # and left the request running even when the orphaned Runner later
            # published a terminal ig_runs status.
            latest = None
            now = time.monotonic()
            if (
                last_control_plane_error_logged_at is None
                or now - last_control_plane_error_logged_at >= 60.0
            ):
                log(
                    "warning",
                    "manual_run_control_plane_read_failed_while_child_active",
                    account_id=account_id,
                    request_id=request_id,
                    worker_id=cfg.worker_id,
                    error=str(exc)[:200],
                )
                last_control_plane_error_logged_at = now
        if latest and (latest.get("status") == "canceled" or latest.get("cancel_requested_at")):
            if outreach_cleanup_grace_ms is not None and stop_context is not None:
                if not soft_stop_requested:
                    request_cooperative_stop(stop_context,reason='human_manual_stop')
                    soft_stop_requested = True
                    manual_end = datetime.now(timezone.utc) + timedelta(milliseconds=outreach_cleanup_grace_ms)
                    hard_deadline = min(hard_deadline, manual_end) if hard_deadline else manual_end
            else:
                canonical_manual_stop = (
                    run_type == "account_session"
                    and stop_context is not None
                    and stop_context.account_id == account_id
                    and stop_context.request_id == request_id
                    and stop_context.device_id == device_id
                    and bool(stop_context.run_id and stop_context.generation)
                    and latest.get("id") == request_id
                    and latest.get("account_id") == account_id
                    and latest.get("run_id") == stop_context.run_id
                    and latest.get("cancel_reason") == "botapp_manual_stop"
                )
                if canonical_manual_stop:
                    try:
                        intent = request_cooperative_stop(stop_context, reason="human_manual_stop")
                        if intent.get("reason") != "human_manual_stop":
                            return _terminate_subprocess(proc), False
                    except OSError as exc:
                        log(
                            "warning", "manual_run_stop_intent_publish_failed",
                            request_id=request_id, account_id=account_id,
                            error_code=type(exc).__name__,
                        )
                        return _terminate_subprocess(proc), False
                log(
                    "info",
                    "manual_run_subprocess_cancel_requested",
                    account_id=account_id,
                    request_id=request_id,
                    worker_id=cfg.worker_id,
                )
                if stop_context is not None:
                    record_termination_origin(stop_context, reason="human_manual_stop")
                # The scoped Follow 60s canary may need to replay one verified Follow intent and
                # flush bounded deferred projections. Keep every other account on
                # the exact Golden 30-second termination contract.
                if _follow60_control_applies(
                    account_id=account_id,
                    run_id=str(latest.get("run_id") or ""),
                    request_id=request_id,
                ):
                    return _terminate_subprocess(
                        proc, graceful_timeout_seconds=90.0
                    ), False
                return _terminate_subprocess(proc), False

        request_lease_now = time.monotonic()
        if latest and request_lease_now >= next_request_lease_renew:
            linked_run_id = str(latest.get("run_id") or "").strip()
            lease_expires_raw = str(latest.get("lease_expires_at") or "").strip()
            if lease_expires_raw and not lease_expiry_event_logged:
                try:
                    lease_expires_at = datetime.fromisoformat(
                        lease_expires_raw.replace("Z", "+00:00")
                    )
                    if lease_expires_at <= datetime.now(timezone.utc):
                        log(
                            "error",
                            "lease_expired_while_run_active",
                            account_id=account_id,
                            request_id=request_id,
                            run_id=linked_run_id or None,
                            worker_id=cfg.worker_id,
                            child_active=True,
                            lease_expires_at=lease_expires_raw,
                        )
                        lease_expiry_event_logged = True
                except ValueError:
                    pass
            try:
                renewed = renew_account_run_request_lease(
                    request_id,
                    cfg.worker_id,
                    linked_run_id,
                    lease_seconds=max(120, int(lock_renew_interval * 3)),
                )
                if not renewed:
                    raise RuntimeError("account_run_request_lease_renewal_rejected")
                log(
                    "info",
                    "account_run_request_lease_renewed_while_child_active",
                    account_id=account_id,
                    request_id=request_id,
                    run_id=linked_run_id,
                    worker_id=cfg.worker_id,
                )
                log(
                    "info",
                    "lease_renewed",
                    request_id=request_id,
                    run_id=linked_run_id,
                    worker_id=cfg.worker_id,
                    child_active=True,
                )
            except Exception as exc:
                log(
                    "warning",
                    "account_run_request_lease_renew_failed_while_child_active",
                    account_id=account_id,
                    request_id=request_id,
                    run_id=linked_run_id or None,
                    worker_id=cfg.worker_id,
                    error=str(exc)[:200],
                )
                log(
                    "warning",
                    "lease_renewal_failed",
                    request_id=request_id,
                    run_id=linked_run_id or None,
                    worker_id=cfg.worker_id,
                    child_active=True,
                    error_type=type(exc).__name__,
                )
            next_request_lease_renew = request_lease_now + lock_renew_interval

        if device_lock_renewal and device_id and time.monotonic() >= next_lock_renew:
            try:
                renewal_result = _observed_device_lock(
                    renew_device_lock, "renewed", enabled=run_type == "account_session",
                    run_id=(latest or {}).get("run_id"),
                    device_id=device_id,
                    worker_id=cfg.worker_id,
                    request_id=request_id,
                    expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
                )
                if renewal_result.get("ok") is not True or renewal_result.get("renewed") is not True:
                    reason = renewal_result.get("reason")
                    log("error", "device_lock_generation_lost_while_child_active",
                        account_id=account_id, request_id=request_id,
                        reason=reason)
                    exit_code = _terminate_subprocess(proc)
                    if (run_type == "account_session" and reason == DEVICE_LOCK_RENEWAL_NOT_PROVEN
                            and diagnostics is not None):
                        # Keep the forced-stop cleanup contract and report the actual cause.
                        diagnostics["originating_stop_reason"] = reason
                    if (
                        run_type == "account_session"
                        and reason == "device_lock_request_mismatch"
                        and diagnostics is not None
                        and latest
                        and latest.get("id") == request_id
                        and latest.get("account_id") == account_id
                        and latest.get("run_id")
                    ):
                        diagnostics["lock_renewal_request_mismatch_run_id"] = str(latest["run_id"])
                    return exit_code, True
            except Exception as exc:
                log(
                    "warning",
                    "manual_run_device_lock_renew_failed_while_child_active",
                    account_id=account_id,
                    request_id=request_id,
                    worker_id=cfg.worker_id,
                    error=str(exc)[:200],
                )
            next_lock_renew = time.monotonic() + lock_renew_interval

        now_utc = datetime.now(timezone.utc)
        if business_deadline is not None and not soft_stop_requested and now_utc >= business_deadline:
            if stop_context is not None:
                request_cooperative_stop(
                    stop_context,
                    reason="scheduled_business_deadline",
                    deadline=business_action_deadline,
                )
                soft_stop_requested = True
                if diagnostics is not None:
                    diagnostics.update(
                        {
                            "soft_stop_requested": True,
                            "originating_stop_reason": "scheduled_business_deadline",
                            "business_action_deadline": business_action_deadline,
                        }
                    )
                log(
                    "info",
                    "account_session_cooperative_stop_requested",
                    account_id=account_id,
                    request_id=request_id,
                    reason="scheduled_business_deadline",
                    business_action_deadline=business_action_deadline,
                )

        capture_cooperative_stop_proof()

        if hard_deadline is not None and now_utc >= hard_deadline:
            if stop_context is not None:
                record_termination_origin(stop_context, reason="dispatcher_watchdog")
            if diagnostics is not None:
                diagnostics.update(
                    {
                        "hard_watchdog_used": True,
                        "originating_stop_reason": "dispatcher_watchdog",
                        "hard_deadline": scheduled_session_end or business_action_deadline,
                    }
                )
            return _terminate_subprocess(proc), True

        # The historical fixed ceiling remains only for unscheduled/manual
        # subprocesses.  It no longer acts as an account-session deadline.
        if hard_deadline is None and time.monotonic() >= fallback_deadline:
            if stop_context is not None:
                record_termination_origin(stop_context, reason="dispatcher_watchdog")
            if diagnostics is not None:
                diagnostics.update(
                    {
                        "hard_watchdog_used": True,
                        "originating_stop_reason": "dispatcher_watchdog",
                        "hard_deadline": "fixed_unscheduled_safety_ceiling",
                    }
                )
            return _terminate_subprocess(proc), True

        time.sleep(1.0)


def _finalize_unstarted_login_lease(
    *, request: dict[str, Any], request_id: str, account_id: str,
    run_type: str, reason_code: str, phase: str,
) -> dict[str, Any]:
    """Release only the captured enqueue generation of a proven prelaunch failure."""
    denied = {"applicable": True, "ok": False, "released": False}
    if (not _is_login_run_type(run_type)
            or phase not in {"request", "request_binding", "package_runtime_contract"}):
        return {"applicable": False, "ok": False, "released": False}
    try:
        if (request.get("id") != request_id or request.get("account_id") != account_id
                or request.get("requested_run_type") != run_type
                or request.get("started_at") is not None or request.get("run_id") is not None):
            return {**denied, "reason": "prelaunch_request_binding_not_proven"}
        binding = device_lock_binding_from_request(
            request, account_id=account_id, request_id=request_id)
        if binding["worker_id"] != "pending-request:" + request_id:
            return {**denied, "reason": "prelaunch_pending_lease_owner_not_proven"}
        canonical = get_account_run_request(request_id, bounded_pre_device=True)
        if (not isinstance(canonical, dict)
                or not {"run_id", "started_at", "metadata_safe"} <= canonical.keys()
                or canonical.get("id") != request_id or canonical.get("account_id") != account_id
                or canonical.get("requested_run_type") != run_type
                or canonical.get("status") not in {"blocked", "failed"}
                or canonical.get("error_code") != reason_code
                or not canonical.get("completed_at")
                or canonical.get("run_id") is not None or canonical.get("started_at") is not None):
            return {**denied, "reason": "prelaunch_terminal_request_not_proven"}
        current_binding = device_lock_binding_from_request(
            canonical, account_id=account_id, request_id=request_id)
        frozen_fields = ("binding_version", "assignment_id", "device_id", "app_instance_id", "package_name", "clone_index")
        original_metadata = request.get("metadata_safe") or {}
        current_metadata = canonical["metadata_safe"]
        if (current_binding != binding or any(original_metadata.get(k) != current_metadata.get(k)
                                              for k in frozen_fields)):
            return {**denied, "reason": "prelaunch_captured_binding_changed"}
        # Existing adapter makes one CAS, then only reads its exact receipt if the reply is lost.
        result = release_device_lock_for_request(
            request_id=request_id, worker_id=binding["worker_id"],
            device_id=binding["device_id"], account_id=account_id,
            expected_lease_id=binding["lease_id"])
        expected = {k: binding[k] for k in ("request_id", "worker_id", "device_id", "account_id", "lease_id", "generation")}
        if (not isinstance(result, dict) or result.get("ok") is not True
                or result.get("released") is not True
                or any(result.get(k) != value for k, value in expected.items())):
            return {**denied, "reason": "prelaunch_lease_release_not_proven"}
        return {"applicable": True, "ok": True, "released": True,
                "reconciled": result.get("reconciled") is True}
    except Exception as exc:
        log("error", "auto_login_prelaunch_lease_cleanup_not_proven",
            account_id=account_id, request_id=request_id, reason_code=reason_code,
            phase=phase, error_type=type(exc).__name__)
        return {**denied, "reason": "prelaunch_lease_cleanup_not_proven"}


def _publish_auto_login_dispatch_failure(
    *,
    request: dict[str, Any],
    request_id: str,
    account_id: str,
    run_type: str,
    reason_code: str,
    phase: str,
    device_id: str | None = None,
    app_instance_id: str | None = None,
) -> None:
    """Publish one structured Auto Login incident before a worker result exists."""
    if not _is_login_run_type(run_type):
        return
    cleanup = _finalize_unstarted_login_lease(
        request=request, request_id=request_id, account_id=account_id,
        run_type=run_type, reason_code=reason_code, phase=phase)
    if cleanup.get("applicable"):
        log("info" if cleanup.get("ok") else "error", "auto_login_prelaunch_lease_cleanup",
            account_id=account_id, request_id=request_id, phase=phase,
            reason_code=reason_code, cleanup=cleanup)
    snapshot = {
        **request,
        "error_code": reason_code,
        "device_id": device_id or request.get("device_id"),
        "app_instance_id": app_instance_id or request.get("app_instance_id"),
        "metadata_safe": {
            **dict(request.get("metadata_safe") or {}),
            "phase": phase,
        },
    }
    _publish_run_failure_incident(
        request_id=request_id,
        account_id=account_id,
        run_id=None,
        run_type=run_type,
        exit_code=1,
        timed_out=False,
        canceled=False,
        worker_summary={
            "domain": "auto_login",
            "run_type": run_type,
            "phase": phase,
            "reason_code": reason_code,
            "request_id": request_id,
            "run_id": None,
            "account_id": account_id,
            "device_id": snapshot.get("device_id"),
            "app_instance_id": snapshot.get("app_instance_id"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "prelaunch_lease_cleanup": cleanup,
        },
        request_snapshot=snapshot,
    )


PACKAGE_RUNTIME_CONTRACT_REASONS = {
    "assignment_package_mismatch",
    "app_instance_package_mismatch",
    "clone_package_mismatch",
    "package_settings_incomplete",
    "runtime_profile_mismatch",
}


def _load_package_runtime_contract(account_id: str) -> tuple[bool, str, dict[str, Any]]:
    """Fail closed before any device lock or subprocess when the DB contract is incomplete."""
    try:
        value = supabase_client.call_rpc(
            "account_package_runtime_contract_status",
            {"p_account_id": account_id},
        )
    except Exception as exc:
        log(
            "error",
            "package_runtime_contract_preflight_failed",
            account_id=account_id,
            reason="package_settings_incomplete",
            error_type=type(exc).__name__,
        )
        return False, "package_settings_incomplete", {}
    contract = dict(value) if isinstance(value, dict) else {}
    reason = str(contract.get("reason") or "package_settings_incomplete").strip()
    if reason not in PACKAGE_RUNTIME_CONTRACT_REASONS and reason != "ready":
        reason = "package_settings_incomplete"
    ok = contract.get("ok") is True and reason == "ready"
    log(
        "info" if ok else "warning",
        "package_runtime_contract_preflight_completed",
        account_id=account_id,
        ok=ok,
        reason=reason,
        commercial_package_code=contract.get("commercial_package_code"),
        runtime_profile=contract.get("runtime_profile"),
    )
    return ok, reason, contract


def _load_account_protection_snapshot(account_id: str) -> tuple[bool, str, str, dict[str, Any]]:
    """Load exactly once before device access and freeze the result for the subprocess."""
    try:
        snapshot = load_snapshot_for_run(account_id, supabase_client.call_rpc)
        serialized = serialize_snapshot(snapshot)
        metadata = {
            "protection_lists_source": "canonical_v1",
            "protection_lists_storage": snapshot.source,
            "lists_loaded_at": snapshot.loaded_at,
            "lists_version": dict(snapshot.versions),
            "blacklist_count": len(snapshot.interaction_blacklist),
            "interaction_blacklist_version": snapshot.versions["interaction_blacklist"],
            "interaction_blacklist_count": len(snapshot.interaction_blacklist),
            "unfollow_whitelist_version": snapshot.versions["unfollow_whitelist"],
            "unfollow_whitelist_count": len(snapshot.unfollow_whitelist),
        }
        log("info", "account_protection_lists_snapshot_loaded", account_id=account_id, **metadata)
        return True, "ready", serialized, metadata
    except Exception as exc:
        detail = str(exc)
        reason = (
            "unfollow_whitelist_load_failed"
            if "unfollow_whitelist" in detail and "interaction_blacklist" not in detail
            else "interaction_blacklist_load_failed"
        )
        log(
            "error",
            "account_protection_lists_snapshot_failed",
            account_id=account_id,
            reason=reason,
            error_type=type(exc).__name__,
        )
        return False, reason, "", {}


def _handle_claimed_request(cfg: DispatcherConfig, request: dict[str, Any]) -> None:
    request_id = normalize_request_uuid(request.get("id"))
    account_id = normalize_request_uuid(request.get("account_id"))
    run_type = str(request.get("requested_run_type") or "").strip().lower()
    if not request_id or not account_id or not run_type:
        log(
            "warning",
            "run_control_skip_claimed_request_invalid_row",
            has_request_id=bool(request_id),
            has_account_id=bool(account_id),
            has_run_type=bool(run_type),
            worker_id=cfg.worker_id,
        )
        return

    allowed, block_reason = _account_is_launch_allowed(account_id, cfg)
    if not allowed:
        failure_reason = block_reason or "auto_login_not_ready"
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code=failure_reason,
            error_message_safe=f"Run request blocked: {failure_reason}.",
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message=f"Run request blocked: {failure_reason}.",
            payload={"request_id": request_id, "reason": block_reason},
        )
        _publish_auto_login_dispatch_failure(
            request=request,
            request_id=request_id,
            account_id=account_id,
            run_type=run_type,
            reason_code=failure_reason,
            phase="request",
        )
        return

    contract_ok, contract_reason, _contract = _load_package_runtime_contract(account_id)
    if not contract_ok:
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code=contract_reason,
            error_message_safe=f"Package runtime contract blocked: {contract_reason}.",
        )
        _audit(
            account_id=account_id,
            action_type="package_runtime_contract_blocked",
            status="blocked",
            message=f"Run request blocked before device access: {contract_reason}.",
            payload={"request_id": request_id, "reason": contract_reason},
        )
        _publish_auto_login_dispatch_failure(
            request=request,
            request_id=request_id,
            account_id=account_id,
            run_type=run_type,
            reason_code=contract_reason,
            phase="package_runtime_contract",
        )
        return

    v1_atomic_account_session = (
        run_type == "account_session" and _control_plane_reliability_v1_enabled()
    )
    if not v1_atomic_account_session:
        starting = mark_account_run_request_starting(request_id, cfg.worker_id)
        if not starting:
            return

    ok_assignment, assignment_reason, dispatch_ctx = _validate_assignment(account_id, run_type, cfg)
    managed_outreach = isinstance(request.get("metadata_safe"), dict) and any(key in request["metadata_safe"] for key in ("outreach_campaign_v1", "outreach_slot_v1"))
    if ok_assignment and managed_outreach:
        try:
            gate = supabase_client.call_rpc_once("validate_outreach_dispatch_v1", {
                "p_account_id": account_id, "p_run_type": run_type, "p_request_id": request_id,
            }, timeout_seconds=5.0)
            if not isinstance(gate, dict):
                raise ValueError("outreach_dispatch_authority_missing")
            if gate.get("applies") is not True or not isinstance(gate.get("campaign"), dict):
                raise ValueError("outreach_managed_dispatch_not_authorized")
            dispatch_ctx["outreach_campaign_v1"] = gate["campaign"]
            if gate.get("mode") == "slot" and run_type == "outreach_session":
                slot = gate["slot"]
                for key in ("account_id", "assignment_id", "device_id", "app_instance_id", "adb_serial", "package_name"):
                    if slot.get(key) != dispatch_ctx.get(key):
                        raise ValueError("outreach_dispatch_binding_mismatch:" + key)
                dispatch_ctx["outreach_slot_v1"] = slot
            elif gate.get("mode") != "prepared" or run_type != "account_session":
                raise ValueError("outreach_managed_dispatch_mode_mismatch")
        except Exception as exc:
            ok_assignment, assignment_reason = False, "outreach_dispatch_blocked:" + str(exc)[:160]
    safe_dispatch = sensitive_log_fields(dispatch_ctx)
    if not ok_assignment:
        error_code = assignment_reason or "assignment_blocked"
        if (
            _is_scheduled_session_preflight_run_type(run_type)
            and error_code == "assignment_device_missing_adb_serial"
        ):
            from scheduled_session_preflight_control import terminalize_scheduled_session_preflight_request

            terminalize_scheduled_session_preflight_request(
                request=request,
                worker_id=cfg.worker_id,
                preflight_status="preflight_blocked",
                reason_code="device_serial_missing",
            )
            error_code = "device_serial_missing"
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code=error_code,
            error_message_safe=f"Assignment blocked: {error_code}.",
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message=f"Assignment blocked: {error_code}.",
            payload={"request_id": request_id, "assignment": safe_dispatch},
        )
        _publish_auto_login_dispatch_failure(
            request=request,
            request_id=request_id,
            account_id=account_id,
            run_type=run_type,
            reason_code=error_code,
            phase="request",
            device_id=str(dispatch_ctx.get("device_id") or "").strip() or None,
            app_instance_id=str(dispatch_ctx.get("app_instance_id") or "").strip() or None,
        )
        return

    protection_snapshot_json = ""
    protection_metadata: dict[str, Any] = {}
    if run_type in {"account_session", "outreach_session"}:
        protection_ok, protection_reason, protection_snapshot_json, protection_metadata = _load_account_protection_snapshot(account_id)
        if not protection_ok:
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "blocked",
                error_code=protection_reason,
                error_message_safe="Run request blocked before device access: account protection lists unavailable.",
            )
            _audit(
                account_id=account_id,
                action_type="account_protection_lists_blocked",
                status="blocked",
                message="Run request blocked before device access: account protection lists unavailable.",
                payload={"request_id": request_id, "reason": protection_reason},
            )
            return

    request_metadata = {
        **dict(request.get("metadata_safe") or {}),
        **protection_metadata,
    }
    login_binding: dict[str, Any] | None = None
    if run_type == "login_provisioning" and request.get("source_surface"):
        request_metadata["source_surface"] = request["source_surface"]
    if "manual_profile_observation" in request_metadata or request.get("source_surface") == "botapp_manual_profile_observation":
        identity = _CERTIFIED_RUNTIME_IDENTITY
        if (request_metadata.get("manual_profile_observation") != "v1"
                or request.get("source_surface") != "botapp_manual_profile_observation"
                or not request.get("requested_by")
                or run_type != "login_provisioning"
                or request_metadata.get("execution_worker_id") != cfg.worker_id
                or not identity or identity.worker_sha != request_metadata.get("observation_worker_sha")):
            _safe_complete_account_run_request(
                request_id, cfg.worker_id, "blocked", error_code="manual_profile_observation_authority_unproved",
                error_message_safe="Manual profile observation scope or Worker identity could not be verified.",
            )
            return
    if _is_login_run_type(run_type):
        binding_ok, binding_reason, login_binding = _validate_login_request_binding(
            request_metadata,
            dispatch_ctx,
        )
        if not binding_ok:
            reason = binding_reason or "auto_login_app_instance_binding_missing"
            event = (
                "auto_login_app_instance_binding_missing"
                if reason == "auto_login_app_instance_binding_missing"
                else "auto_login_app_instance_mismatch"
            )
            log(
                "error",
                event,
                account_id=account_id,
                request_id=request_id,
                assignment_id=(login_binding or {}).get("assignment_id") or None,
                device_id=(login_binding or {}).get("device_id") or None,
                app_instance_id=(login_binding or {}).get("app_instance_id") or None,
                expected_package=(login_binding or {}).get("package_name") or None,
                clone_index=(login_binding or {}).get("clone_index"),
                phase="request_binding",
                reason=reason,
            )
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "blocked",
                error_code=reason,
                error_message_safe=(
                    "Auto Login blocked: assigned Instagram app instance binding is missing."
                    if reason == "auto_login_app_instance_binding_missing"
                    else "Auto Login blocked: assigned Instagram app instance binding changed."
                ),
            )
            _audit(
                account_id=account_id,
                action_type="auto_login_app_instance_binding_blocked",
                status="blocked",
                message="Auto Login app-instance binding failed closed before launch.",
                payload={"request_id": request_id, "reason": reason},
            )
            _publish_auto_login_dispatch_failure(
                request=request,
                request_id=request_id,
                account_id=account_id,
                run_type=run_type,
                reason_code=reason,
                phase="request_binding",
                device_id=(login_binding or {}).get("device_id") or None,
                app_instance_id=(login_binding or {}).get("app_instance_id") or None,
            )
            return
        log(
            "info",
            "auto_login_app_instance_binding_resolved",
            account_id=account_id,
            request_id=request_id,
            assignment_id=login_binding.get("assignment_id"),
            device_id=login_binding.get("device_id"),
            app_instance_id=login_binding.get("app_instance_id"),
            expected_package=login_binding.get("package_name"),
            clone_index=login_binding.get("clone_index"),
            phase="request_binding",
            reason="binding_verified",
        )
    policy_ok, policy_reason, policy_ctx = evaluate_queued_run_commercial_policy(
        account_id,
        request_metadata,
        request_created_at=str(request.get("created_at") or "").strip() or None,
    )
    if not policy_ok:
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code=policy_reason or "commercial_policy_revision_changed",
            error_message_safe="Run request blocked: commercial package changed since queue.",
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message="Run request blocked: commercial package changed since queue.",
            payload={"request_id": request_id, "policy": policy_ctx},
        )
        _publish_auto_login_dispatch_failure(
            request=request,
            request_id=request_id,
            account_id=account_id,
            run_type=run_type,
            reason_code=policy_reason or "commercial_policy_revision_changed",
            phase="request",
            device_id=str(dispatch_ctx.get("device_id") or "").strip() or None,
            app_instance_id=str(dispatch_ctx.get("app_instance_id") or "").strip() or None,
        )
        return

    if _is_scheduled_session_preflight_run_type(run_type):
        from scheduled_session_preflight_control import (
            evaluate_scheduled_session_preflight_claim,
            terminalize_scheduled_session_preflight_request,
        )

        ok_preflight, terminal_status, terminal_reason = evaluate_scheduled_session_preflight_claim(request=request)
        if not ok_preflight:
            terminalize_scheduled_session_preflight_request(
                request=request,
                worker_id=cfg.worker_id,
                preflight_status=str(terminal_status or "preflight_invalidated"),
                reason_code=str(terminal_reason or "preflight_unavailable"),
            )
            _audit(
                account_id=account_id,
                action_type="manual_run_blocked",
                status="blocked",
                message=f"Scheduled session preflight terminalized: {terminal_reason or terminal_status}.",
                payload={"request_id": request_id, "run_type": run_type, "reason": terminal_reason},
            )
            return

    adb_serial = str(dispatch_ctx.get("adb_serial") or "").strip()
    log(
        "info",
        "run_dispatcher_device_serial_resolved",
        **safe_dispatch,
        adb_serial_present=bool(adb_serial),
    )

    _audit(
        account_id=account_id,
        action_type="manual_run_claimed",
        status="success",
        message="Manual run request claimed by dispatcher.",
        payload={
            "request_id": request_id,
            "worker_id": cfg.worker_id,
            "assignment": safe_dispatch,
            "adb_serial_present": bool(adb_serial),
            "commercial_policy": policy_ctx,
        },
    )

    auto_restart_policy: dict[str, Any] | None = None
    device_id = str(dispatch_ctx.get("device_id") or "").strip()
    device_lock_active = False
    lock_owner_worker_id = cfg.worker_id
    device_lock_binding = None
    if device_id and (is_auto_restart_request(request_metadata) or _is_device_bound_run_type(run_type)):
        try:
            device_lock_binding = device_lock_binding_from_request(
                request, account_id=account_id, request_id=request_id, device_id=device_id)
        except ValueError as exc:
            _safe_complete_account_run_request(
                request_id, cfg.worker_id, "blocked", error_code=str(exc),
                error_message_safe="Device lock binding unavailable before Worker spawn.")
            return
    if is_auto_restart_request(request_metadata):
        ok_resume, resume_reason, auto_restart_policy = validate_claimed_auto_restart_request(
            account_id=account_id,
            metadata=request_metadata,
            claimed_request=request,
        )
        log_auto_restart_claim_validation(
            account_id=account_id,
            request_id=request_id,
            ok=ok_resume,
            reason=resume_reason,
        )
        if not ok_resume:
            if is_hard_stop_reason(resume_reason):
                from auto_restart_hard_stop import execute_auto_restart_hard_stop

                execute_auto_restart_hard_stop(
                    account_id=account_id,
                    reason=resume_reason,
                    request_id=request_id,
                    device_id=device_id or None,
                    clone_id=str(dispatch_ctx.get("clone_id") or "").strip() or None,
                    app_instance_id=str(dispatch_ctx.get("app_instance_id") or "").strip() or None,
                    execution_worker_id=str(request_metadata.get("execution_worker_id") or "").strip() or None,
                    trigger_source=str(request_metadata.get("trigger_source") or "").strip() or None,
                    worker_id=cfg.worker_id,
                    evidence={"metadata_redacted": True, "claim_validation": resume_reason, "execution_worker_id": cfg.worker_id, "worker_id": cfg.worker_id},
                    cancel_pending=False,
                )
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "blocked",
                error_code=resume_reason or "resume_runtime_not_supported",
                error_message_safe=f"Auto Restart blocked: {resume_reason or 'resume_runtime_not_supported'}.",
            )
            if device_lock_binding is not None:
                _observed_device_lock(
                    release_device_lock, "released", enabled=run_type == "account_session",
                    device_id=device_lock_binding["device_id"],
                    worker_id=device_lock_binding["worker_id"], request_id=request_id,
                    expected_lease_id=device_lock_binding["lease_id"], account_id=account_id)
            return
    if device_lock_binding is not None:
        transfer_result = _observed_device_lock(
            transfer_device_lock, "transferred", enabled=run_type == "account_session",
            device_id=device_id, request_id=request_id, new_worker_id=cfg.worker_id,
            previous_worker_id=device_lock_binding["worker_id"],
            expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
            lease_seconds=device_lock_binding["lease_seconds"])
        if transfer_result.get("ok") is not True or transfer_result.get("transferred") is not True:
            _safe_complete_account_run_request(
                request_id, cfg.worker_id, "blocked",
                error_code=transfer_result.get("reason") or "device_lock_transfer_not_proven",
                error_message_safe="Device lock transfer rejected before Worker spawn.")
            return
        device_lock_binding = dict(transfer_result)
        request_metadata = {**request_metadata, "device_lock_binding": dict(device_lock_binding)}
        request = {**request, "metadata_safe": request_metadata}
        device_lock_active = True
        lock_owner_worker_id = cfg.worker_id

    if (_is_login_run_type(run_type) or _is_orphan_recovery_run_type(run_type)) and not adb_serial:
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code="login_device_serial_required",
            error_message_safe="Login run blocked: assigned device serial is required.",
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message="Login run blocked: assigned device serial is required.",
            payload={"request_id": request_id, "run_type": run_type},
        )
        _publish_auto_login_dispatch_failure(
            request=request,
            request_id=request_id,
            account_id=account_id,
            run_type=run_type,
            reason_code="login_device_serial_required",
            phase="open_instagram",
            device_id=device_id or None,
            app_instance_id=str(dispatch_ctx.get("app_instance_id") or "").strip() or None,
        )
        if device_lock_active and device_id:
            _observed_device_lock(
                release_device_lock, "released", enabled=run_type == "account_session",
                device_id=device_id, worker_id=lock_owner_worker_id, request_id=request_id,
                expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
            )
        return

    if _is_scheduled_session_preflight_run_type(run_type) and not adb_serial:
        from scheduled_session_preflight_control import terminalize_scheduled_session_preflight_request

        terminalize_scheduled_session_preflight_request(
            request=request,
            worker_id=cfg.worker_id,
            preflight_status="preflight_blocked",
            reason_code="device_serial_missing",
        )
        _safe_complete_account_run_request(
            request_id,
            cfg.worker_id,
            "blocked",
            error_code="device_serial_missing",
            error_message_safe="Scheduled session preflight blocked: device serial missing.",
        )
        _audit(
            account_id=account_id,
            action_type="manual_run_blocked",
            status="blocked",
            message="Scheduled session preflight blocked: device serial missing.",
            payload={"request_id": request_id, "run_type": run_type, "assignment": safe_dispatch},
        )
        if device_lock_active and device_id:
            _observed_device_lock(
                release_device_lock, "released", enabled=run_type == "account_session",
                device_id=device_id, worker_id=lock_owner_worker_id, request_id=request_id,
                expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
            )
        return

    if run_type == "login_email_code_resume":
        action_id = str(
            request_metadata.get("action_id") or request_metadata.get("verification_action_id") or ""
        ).strip()
        if action_id:
            try:
                from login_challenge_runtime import mark_verification_action_resume_running

                mark_verification_action_resume_running(
                    action_id=action_id,
                    account_id=account_id,
                    run_request_id=request_id,
                )
            except Exception as exc:
                log(
                    "warning",
                    "login_resume_action_state_update_failed",
                    account_id=account_id,
                    request_id=request_id,
                    error=str(exc)[:200],
                )

    admitted_run_id: str | None = None
    if run_type == "account_session" and _control_plane_reliability_v1_enabled():
        try:
            with observed_operation("dispatcher_admission", kind="control_plane", emit=log,
                                    request_id=request_id, account_id=account_id, device_id=device_id) as trace:
                admitted_run_id = _admit_account_session_v1(
                    request_id=request_id,
                    worker_id=cfg.worker_id,
                    dispatch_ctx=dispatch_ctx,
                    device_lock_binding=device_lock_binding,
                )
                trace["admitted_run_id"] = admitted_run_id
        except AtomicAdmissionRejected as exc:
            reason = str(exc)[:120] or "atomic_admission_rejected"
            _safe_complete_account_run_request(
                request_id,
                cfg.worker_id,
                "blocked",
                error_code=reason,
                error_message_safe="Account session atomic admission rejected before Worker spawn.",
            )
            if device_id and device_lock_active:
                _observed_device_lock(
                    release_device_lock, "released", enabled=run_type == "account_session",
                    device_id=device_id,
                    worker_id=lock_owner_worker_id,
                    request_id=request_id,
                 expected_lease_id=device_lock_binding["lease_id"], account_id=account_id)
            log(
                "warning",
                "account_session_atomic_admission_rejected",
                account_id=account_id,
                request_id=request_id,
                reason=reason,
                worker_spawned=False,
                device_actions_started=False,
            )
            return
        log(
            "info",
            "account_session_atomic_admission_completed",
            account_id=account_id,
            request_id=request_id,
            run_id=admitted_run_id,
            irreversible_work_state="PRE_DEVICE",
            device_actions_started=False,
        )

    linked_login_run_id = None
    if _is_login_run_type(run_type):
        linked_login_run_id = _create_and_link_login_run(account_id, request_id, cfg.worker_id)
        if not linked_login_run_id:
            # No device work on an unacknowledged link. Leave the uncertain
            # request/run for the existing lease recovery, without a retry.
            log("warning", "login_link_unconfirmed", request_id=request_id)
            return

    cmd = _build_runner_command(
        account_id,
        run_type,
        linked_login_run_id or request_id,
        run_request_id=request_id,
        device_serial=adb_serial,
        package_name=(login_binding or {}).get("package_name")
        if _is_login_run_type(run_type)
        else dispatch_ctx.get("package_name") or dispatch_ctx.get("app_package") or dispatch_ctx.get("package"),
        app_instance_id=(login_binding or {}).get("app_instance_id")
        if _is_login_run_type(run_type)
        else dispatch_ctx.get("app_instance_id"),
        admitted_run_id=admitted_run_id,
        metadata_safe={
            **request_metadata,
            "assignment_id": dispatch_ctx.get("assignment_id"),
            "assignment_updated_at": dispatch_ctx.get("assignment_updated_at"),
            "credentials_version": dispatch_ctx.get("credentials_version"),
            "device_id": dispatch_ctx.get("device_id"),
        },
    )
    log(
        "info",
        "manual_run_subprocess_starting",
        account_id=account_id,
        request_id=request_id,
        run_type=run_type,
        worker_id=cfg.worker_id,
        device_id=dispatch_ctx.get("device_id"),
        app_instance_id=dispatch_ctx.get("app_instance_id"),
        adb_serial_present=bool(adb_serial),
    )
    if _is_login_run_type(run_type):
        log(
            "info",
            "auto_login_runner_launch_requested",
            account_id=account_id,
            request_id=request_id,
            assignment_id=(login_binding or {}).get("assignment_id"),
            device_id=(login_binding or {}).get("device_id"),
            app_instance_id=(login_binding or {}).get("app_instance_id"),
            expected_package=(login_binding or {}).get("package_name"),
            clone_index=(login_binding or {}).get("clone_index"),
            phase="worker_start",
            reason="explicit_bound_cli_launch",
        )
    _heartbeat(cfg, status="running", metadata={"active_request_id": request_id, "account_id": account_id})

    subprocess_env = (
        _login_provisioner_env()
        if _is_login_run_type(run_type) or _is_orphan_recovery_run_type(run_type)
        else runner_subprocess_env()
    )
    runtime_identity_env = _runner_runtime_identity_env(request_id)
    subprocess_env = {**subprocess_env, **runtime_identity_env,
                      "FLEET_DEVICE_LOCK_BINDING_JSON": json.dumps(device_lock_binding or {})}
    log(
        "info",
        "worker_runtime_identity_propagated_to_runner",
        account_id=account_id,
        request_id=request_id,
        worker_sha=runtime_identity_env.get("WORKER_GIT_SHA"),
        runtime_root=runtime_identity_env.get("WORKER_RUNTIME_ROOT"),
        identity_source=runtime_identity_env.get("WORKER_GIT_SHA_SOURCE"),
        consumer_pid=os.getpid(),
        identity_transport_present=True,
    )
    if protection_snapshot_json:
        subprocess_env = {
            **subprocess_env,
            ACCOUNT_PROTECTION_SNAPSHOT_ENV: protection_snapshot_json,
            "ACCOUNT_PROTECTION_LISTS_REQUIRED": "1",
        }
        log(
            "info",
            "account_protection_lists_snapshot_propagated",
            account_id=account_id,
            request_id=request_id,
            run_type=run_type,
            **protection_metadata,
        )
    if dispatch_ctx.get("outreach_slot_v1"):
        subprocess_env = {**subprocess_env, "OUTREACH_SLOT_CONTEXT_V1": json.dumps(dispatch_ctx["outreach_slot_v1"])}
    if dispatch_ctx.get("outreach_campaign_v1"):
        subprocess_env = {**subprocess_env, "OUTREACH_CAMPAIGN_CONTEXT_V1": json.dumps(dispatch_ctx["outreach_campaign_v1"])}
    deadline_env: dict[str, str] = {}
    if dispatch_ctx.get("outreach_slot_v1"):
        slot = dispatch_ctx["outreach_slot_v1"]
        from outreach_measurements import dispatcher_deadlines
        try:
            deadline_env = dispatcher_deadlines(slot)
        except ValueError as exc:
            # A deterministic policy refusal is terminal before spawn, not a
            # stale starting request for the natural lease reclaimer to retry.
            reason = str(exc)
            if reason not in {
                "measurement_timestamp_invalid", "outreach_measurements_required",
                "outreach_policy_binding_mismatch", "outreach_policy_invalid_or_stale",
                "outreach_bootstrap_scope_invalid", "outreach_measurement_provenance_invalid",
                "outreach_mode_invalid", "outreach_policy_invalid",
            }:
                reason = "outreach_policy_invalid"
            log("warning", "outreach_pre_spawn_policy_rejected",
                account_id=account_id, request_id=request_id, reason=reason,
                phase="dispatcher_deadlines", worker_spawned=False, device_actions_started=False)
            terminal = _safe_complete_account_run_request(
                request_id, cfg.worker_id, "blocked", error_code=reason,
                error_message_safe=f"Outreach policy rejected before Worker spawn: {reason}.",
                bounded_control_plane=True)
            if not terminal:
                # The owner may have canceled between validation and completion.
                terminal = get_account_run_request(request_id, bounded_pre_device=True) or {}
            if (terminal.get("id") != request_id or terminal.get("account_id") != account_id
                    or terminal.get("run_id") is not None or terminal.get("lease_expires_at") is not None
                    or not (terminal.get("status") == "canceled"
                            or (terminal.get("status") == "blocked"
                                and terminal.get("claimed_by") == cfg.worker_id
                                and terminal.get("error_code") == reason))):
                raise RuntimeError("outreach_pre_spawn_terminal_unconfirmed") from exc
            if device_id and device_lock_active:
                released = _observed_device_lock(
                    release_device_lock, "released", enabled=run_type == "account_session",
                    device_id=device_id, worker_id=lock_owner_worker_id,
                    request_id=request_id, expected_lease_id=device_lock_binding["lease_id"],
                    account_id=account_id)
                if not released or released.get("ok") is not True or released.get("released") is not True:
                    raise RuntimeError("outreach_pre_spawn_device_lease_release_unconfirmed") from exc
            _audit(account_id=account_id, action_type="manual_run_blocked",
                   status=terminal["status"],
                   message=f"Outreach policy rejected before Worker spawn: {reason}.",
                   payload={"request_id": request_id, "run_type": run_type,
                            "reason": reason, "phase": "dispatcher_deadlines"})
            return

    cooperative_stop_context: StopContext | None = None
    cooperative_stop_diagnostics: dict[str, Any] = {}
    if run_type == "account_session" or dispatch_ctx.get("outreach_slot_v1"):
        if run_type == "account_session":
            deadline_env = _account_session_deadline_env(request_metadata, dispatch_ctx)
        business_session_id = str(
            request_metadata.get("business_session_id")
            or request_metadata.get("schedule_session_id")
            or request_id
        ).strip()
        cooperative_stop_context = StopContext(
            account_id=account_id,
            request_id=request_id,
            device_id=str(device_id or dispatch_ctx.get("device_id") or "").strip(),
            business_session_id=business_session_id,
            run_id=str(request.get("run_id") or "").strip(),
            generation=str(request.get("claimed_at") or request_id).strip(),
        )
        clear_cooperative_stop_context(cooperative_stop_context)
        cooperative_env = {
            "COOPERATIVE_STOP_ACCOUNT_ID": cooperative_stop_context.account_id,
            "COOPERATIVE_STOP_REQUEST_ID": cooperative_stop_context.request_id,
            "COOPERATIVE_STOP_DEVICE_ID": cooperative_stop_context.device_id,
            "COOPERATIVE_STOP_BUSINESS_SESSION_ID": cooperative_stop_context.business_session_id,
            "COOPERATIVE_STOP_RUN_ID": cooperative_stop_context.run_id,
            "COOPERATIVE_STOP_GENERATION": cooperative_stop_context.generation,
        }
        subprocess_env = {**subprocess_env, **deadline_env, **cooperative_env}
        log(
            "info",
            "account_session_deadline_propagated",
            account_id=account_id,
            request_id=request_id,
            session_deadline=deadline_env.get("BUSINESS_ACTION_DEADLINE"),
            scheduled_session_start=deadline_env.get("SCHEDULED_SESSION_START"),
            scheduled_session_end=deadline_env.get("SCHEDULED_SESSION_END"),
            deadline_source=(
                "scheduler_request_metadata"
                if deadline_env.get("BUSINESS_ACTION_DEADLINE")
                else "fallback_required"
            ),
        )
    if auto_restart_policy:
        subprocess_env = {**subprocess_env, **runner_env_for_resume_policy(auto_restart_policy)}

    # Keep the immutable release tree out of the child process working
    # directory as well as out of every explicitly managed artifact path.
    # This closes the remaining escape hatch for libraries that create a
    # relative cache, temporary file, or diagnostic without using our path
    # helpers.
    runner_workdir = runtime_home()
    runner_workdir.mkdir(parents=True, exist_ok=True)

    login_bootstrap_stderr = None
    global _last_integration_noop_proof
    _last_integration_noop_proof = None
    if _integration_noop_runner_enabled():
        subprocess_env = {
            **os.environ,
            **subprocess_env,
            "RUN_CONTROL_INTEGRATION_MODE": "1",
            "RUN_CONTROL_INTEGRATION_NOOP_RUNNER": "1",
            "RUN_CONTROL_INTEGRATION_NO_ADB": "1",
        }
        noop_proc = _fleet_spawn_or_legacy(
                request_id, cmd, runner_workdir, subprocess_env,
                launch_binding={
                    'account_id': account_id, 'request_id': request_id,
                    'attempt_id': str(admitted_run_id or linked_login_run_id or request.get('run_id') or request_id),
                    'consumer_instance_id': cfg.worker_id,
                    'consumer_boot_id': _FLEET_CONSUMER_BOOT_ID,
                },
                popen_options={'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE, 'text': True})
        if noop_proc is None:
            if device_id and device_lock_active:
                _observed_device_lock(
                    release_device_lock, "released", enabled=run_type == "account_session",
                    device_id=device_id, worker_id=lock_owner_worker_id, request_id=request_id,
                    expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
                )
            if cooperative_stop_context is not None:
                clear_cooperative_stop_context(cooperative_stop_context)
            return
        noop_stdout, noop_stderr = noop_proc.communicate()
        completed = subprocess.CompletedProcess(cmd, noop_proc.returncode, noop_stdout, noop_stderr)
        for line in (completed.stdout or "").splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                parsed = json.loads(stripped)
                if parsed.get("runner") == "auto_restart_integration_noop":
                    _last_integration_noop_proof = parsed
                    break
            except json.JSONDecodeError:
                continue
        exit_code = int(completed.returncode)
        timed_out = False
        if _is_login_run_type(run_type):
            login_bootstrap_stderr = completed.stderr
    else:
        if str(run_type or "").strip().lower() == "account_session":
            subprocess_env["ACCOUNT_RUN_WORKER_SPAWNED_AT"] = datetime.now(
                timezone.utc
            ).isoformat()
        if request_id not in _FLEET_EXECUTIONS and request.get('fleet_runtime_v1') is not None:
            _fleet_bind_authority(request_id, account_id, cfg.worker_id, request)
        # Login-only capture cannot block on a full PIPE. The temporary file
        # is unlinked/closed by its context, outside immutable release sources.
        with (tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
              if _is_login_run_type(run_type) else contextlib.nullcontext(None)) as stderr_capture:
            spawn_observation = (observed_operation(
                "dispatcher_worker_spawn", kind="control_plane", emit=log,
                request_id=request_id, run_id=admitted_run_id, account_id=account_id, device_id=device_id,
            ) if run_type == "account_session" else contextlib.nullcontext({}))
            with spawn_observation as trace:
                proc = _fleet_spawn_or_legacy(
                        request_id, cmd, runner_workdir, subprocess_env,
                        launch_binding={
                            'account_id': account_id, 'request_id': request_id,
                            'attempt_id': str(admitted_run_id or linked_login_run_id or request.get('run_id') or request_id),
                            'consumer_instance_id': cfg.worker_id,
                            'consumer_boot_id': _FLEET_CONSUMER_BOOT_ID,
                        },
                        popen_options={'stderr': stderr_capture} if stderr_capture is not None else None)
                trace["status"] = "spawned" if proc is not None else "not_spawned"
            if proc is None:
                if device_id and device_lock_active:
                    _observed_device_lock(
                        release_device_lock, "released", enabled=run_type == "account_session",
                        device_id=device_id, worker_id=lock_owner_worker_id, request_id=request_id,
                        expected_lease_id=device_lock_binding["lease_id"], account_id=account_id,
                    )
                if cooperative_stop_context is not None:
                    clear_cooperative_stop_context(cooperative_stop_context)
                return
            exit_code, timed_out = _wait_for_subprocess(
                cfg,
                proc,
                request_id=request_id,
                account_id=account_id,
                run_type=run_type,
                device_id=device_id if device_lock_active else None,
                device_lock_renewal=device_lock_active,
                stop_context=cooperative_stop_context,
                business_action_deadline=deadline_env.get("BUSINESS_ACTION_DEADLINE"),
                scheduled_session_end=deadline_env.get("SCHEDULED_SESSION_END"),
                diagnostics=cooperative_stop_diagnostics,
                outreach_cleanup_grace_ms=(dispatch_ctx.get('outreach_slot_v1') or {}).get('execution_policy',{}).get('cleanup_grace_ms'),
             device_lock_binding=device_lock_binding)

            if stderr_capture is not None:
                login_bootstrap_stderr = _read_login_bootstrap_stderr(stderr_capture)

    lock_released = False
    if device_id and device_lock_active:
        if _is_scheduled_session_preflight_run_type(run_type) and int(exit_code) == 0:
            _observed_device_lock(
                renew_device_lock, "renewed", enabled=run_type == "account_session",
                    run_id=admitted_run_id,
                device_id=device_id,
                worker_id=lock_owner_worker_id,
                request_id=request_id,
             expected_lease_id=device_lock_binding["lease_id"], account_id=account_id)
        else:
            if dispatch_ctx.get('outreach_slot_v1'):
                try:
                    release_result = _observed_device_lock(
                        release_device_lock, "released", enabled=run_type == "account_session",
                    run_id=admitted_run_id,
                        device_id=device_id,
                        worker_id=lock_owner_worker_id,
                        request_id=request_id,
                     expected_lease_id=device_lock_binding["lease_id"], account_id=account_id)
                    lock_released = bool((release_result or {}).get("released"))
                except Exception as exc:
                    log('error','outreach_device_lease_release_failed',request_id=request_id,error=str(exc)[:160])
                if not lock_released:
                    exit_code = 1
            else:
                release_result = _observed_device_lock(
                    release_device_lock, "released", enabled=run_type == "account_session",
                    run_id=admitted_run_id,
                    device_id=device_id,
                    worker_id=lock_owner_worker_id,
                    request_id=request_id,
                 expected_lease_id=device_lock_binding["lease_id"], account_id=account_id)
                lock_released = bool((release_result or {}).get("released"))

    _finalize_manual_run_after_subprocess(
        cfg,
        request_id=request_id,
        account_id=account_id,
        exit_code=int(exit_code),
        timed_out=timed_out,
        request_snapshot={
            **request,
            "device_id": dispatch_ctx.get("device_id"),
            "app_instance_id": dispatch_ctx.get("app_instance_id"),
        },
        # Every normal runner return passes through _return_with_cleanup. A
        # timeout/forced termination cannot make that guarantee.
        cleanup_completed=not timed_out,
        lock_released=lock_released,
        cooperative_stop=cooperative_stop_diagnostics,
        login_bootstrap_stderr=login_bootstrap_stderr,
    )
    _fleet_finish_execution(request_id)
    if cooperative_stop_context is not None:
        clear_cooperative_stop_context(cooperative_stop_context)


def _claim_next_dispatch_request(
    cfg: DispatcherConfig,
    *,
    heartbeat_status: str = "idle",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if not cfg.enabled:
        return None, {"ok": False, "reason": "disabled"}

    storage_ok, storage_snapshot = _dispatcher_storage_gate(
        cfg,
        boundary="before_claim",
    )
    if not storage_ok:
        return None, {
            "ok": True,
            "mode": "storage_critical",
            "reason": storage_health.HOST_STORAGE_CRITICAL,
            "storage": storage_snapshot,
        }

    _heartbeat(cfg, status=heartbeat_status)
    reclaimed = reclaim_stale_account_run_requests(cfg.worker_id)
    try:
        from scheduled_session_preflight_control import reconcile_stale_scheduled_session_preflight_requests

        reconciled = reconcile_stale_scheduled_session_preflight_requests(
            worker_id=cfg.worker_id,
            allowed_run_types=cfg.allowed_run_types,
        )
        if reconciled:
            log(
                "info",
                "scheduled_session_preflight_stale_reconciled",
                worker_id=cfg.worker_id,
                reconciled_count=reconciled,
            )
    except Exception as exc:
        log(
            "warning",
            "scheduled_session_preflight_reconcile_failed",
            worker_id=cfg.worker_id,
            error=str(exc)[:200],
        )

    if cfg.health_only or not cfg.launch_enabled:
        return None, {"ok": True, "mode": "health_only", "reclaimed": reclaimed}

    identity = _CERTIFIED_RUNTIME_IDENTITY
    request = claim_next_account_run_request(
        cfg.worker_id,
        lease_seconds=cfg.lease_seconds,
        allowed_run_types=cfg.allowed_run_types,
        **({"observation_worker_sha": identity.worker_sha} if identity else {}),
    )
    if not request:
        return None, {"ok": True, "mode": "idle", "reclaimed": reclaimed}

    request_id = normalize_request_uuid(request.get("id"))
    if not request_id:
        log(
            "warning",
            "run_control_skip_invalid_claim_row",
            worker_id=cfg.worker_id,
        )
        return None, {
            "ok": True,
            "mode": "idle",
            "reason": "invalid_claim_row",
            "reclaimed": reclaimed,
        }

    account_id = normalize_request_uuid(request.get("account_id"))
    result: dict[str, Any] = {
        "ok": True,
        "mode": "processed",
        "request_id": request_id,
        "account_id": account_id,
        "reclaimed": reclaimed,
    }
    if _last_integration_noop_proof:
        result["noop_proof"] = _last_integration_noop_proof
    return request, result


def run_once(cfg: DispatcherConfig | None = None) -> dict[str, Any]:
    _assert_integration_safety()
    cfg = cfg or load_dispatcher_config()
    request, result = _claim_next_dispatch_request(cfg)
    if request is not None:
        _handle_claimed_request(cfg, request)
    return result


def evaluate_launch_mode_startup_preflight_with_retries(cfg: DispatcherConfig) -> dict[str, Any]:
    storage_ok, storage_snapshot = _dispatcher_storage_gate(
        cfg,
        boundary="dispatcher_startup_preflight",
    )
    if not storage_ok:
        return {
            "ok": False,
            "reason": storage_health.HOST_STORAGE_CRITICAL,
            "storage": storage_snapshot,
            "active_count": 0,
        }
    max_attempts = max(1, _env_int("RUN_CONTROL_DISPATCHER_PREFLIGHT_RETRIES", 3))
    backoff_s = max(0.0, _env_float("RUN_CONTROL_DISPATCHER_PREFLIGHT_RETRY_SECONDS", 2.0))
    last: dict[str, Any] = {"ok": False, "reason": "active_queue_read_failed"}
    for attempt in range(1, max_attempts + 1):
        last = evaluate_launch_mode_startup_preflight(cfg)
        if last.get("ok"):
            return last
        reason = str(last.get("reason") or "")
        if reason == "active_queue_present":
            return last
        if not reason.startswith("supabase_"):
            return last
        if attempt < max_attempts:
            log(
                "warning",
                "run_control_dispatcher_preflight_retry",
                worker_id=cfg.worker_id,
                attempt=attempt,
                max_attempts=max_attempts,
                reason=reason,
                error=str(last.get("error") or "")[:200],
            )
            if backoff_s > 0:
                time.sleep(backoff_s * attempt)
    return last


def _collect_completed_dispatch_tasks(
    active_tasks: set[Future[None]],
) -> None:
    completed_tasks = {task for task in active_tasks if task.done()}
    active_tasks.difference_update(completed_tasks)
    for task in completed_tasks:
        task.result()


def _submit_dispatch_task_if_capacity(
    executor: ThreadPoolExecutor,
    active_tasks: set[Future[None]],
    cfg: DispatcherConfig,
    request: dict[str, Any],
) -> bool:
    if len(active_tasks) >= cfg.max_concurrent_subprocesses:
        return False
    active_tasks.add(executor.submit(_handle_claimed_request, cfg, request))
    return True


def initialize_auto_restart_tick_state(
    *,
    worker_id: str,
    now_monotonic: float | None = None,
    startup_state: dict[str, float] | None = None,
) -> float:
    """Consume once per startup, before ANY startup tick, or fail closed.

    The caller-owned cache is scoped to this startup, not a later restart.
    """

    if startup_state is not None and "cadence_marker" in startup_state:
        return startup_state["cadence_marker"]

    startup_tick_guard = consume_auto_restart_startup_tick_skip_once()
    if startup_tick_guard.get("consumed"):
        if not startup_tick_guard.get("cleanup_ok"):
            raise RuntimeError("startup_tick_skip:guard_consumed_cleanup_failed")
        initial_tick_monotonic = (
            now_monotonic if now_monotonic is not None else time.monotonic()
        )
        log(
            "info",
            "auto_restart_startup_tick_skipped",
            worker_id=worker_id,
            one_shot=True,
            token_consumed=True,
            token_cleanup_ok=bool(startup_tick_guard.get("cleanup_ok")),
        )
        if startup_state is not None:
            startup_state["cadence_marker"] = initial_tick_monotonic
        return initial_tick_monotonic

    guard_reason = str(startup_tick_guard.get("reason") or "")
    if guard_reason not in {"guard_absent", "guard_not_configured"}:
        log(
            "warning",
            "auto_restart_startup_tick_skip_guard_invalid",
            worker_id=worker_id,
            reason=guard_reason,
        )
        raise RuntimeError(f"startup_tick_skip:{guard_reason}")
    if startup_state is not None:
        startup_state["cadence_marker"] = 0.0
    return 0.0


def run_forever(cfg: DispatcherConfig | None = None) -> int:
    cfg = cfg or load_dispatcher_config()
    if not cfg.enabled:
        log("error", "run_control_dispatcher_disabled")
        return 2

    storage_wait_logged = False
    while True:
        storage_ok, storage_snapshot = _dispatcher_storage_gate(
            cfg,
            boundary="dispatcher_startup",
        )
        if storage_ok:
            break
        if not storage_wait_logged:
            log(
                "error",
                "run_control_dispatcher_storage_preflight_blocked",
                worker_id=cfg.worker_id,
                reason=storage_health.HOST_STORAGE_CRITICAL,
                storage=storage_snapshot,
                new_dispatch_allowed=False,
                process_exit=False,
            )
            storage_wait_logged = True
        time.sleep(min(cfg.poll_seconds, 5.0))

    # Must precede the initial control-plane recovery tick. Never short-circuit
    # consumption with a recovery marker: that was the startup bypass.
    startup_state: dict[str, float] = {}
    try:
        startup_tick_marker = initialize_auto_restart_tick_state(
            worker_id=cfg.worker_id, startup_state=startup_state,
        )
    except RuntimeError as exc:
        log("error", "run_control_dispatcher_startup_skip_blocked",
            worker_id=cfg.worker_id, reason=str(exc), dispatch_allowed=False)
        return 5
    skip_startup_tick = startup_tick_marker != 0.0

    control_plane = (
        control_plane_health.CircuitBreaker()
        if _control_plane_reliability_v1_enabled()
        else None
    )
    recovery_tick_monotonic = 0.0
    while control_plane is not None and not control_plane.snapshot.dispatch_allowed:
        if not control_plane.probe_due():
            time.sleep(min(cfg.poll_seconds, 1.0))
            continue
        try:
            supabase_client.probe_control_plane_v1(timeout_seconds=5.0)
            health_snapshot, became_healthy = control_plane.record_probe_success()
            if became_healthy and not skip_startup_tick:
                recovery_tick_monotonic = time.monotonic()
                run_auto_restart_dispatcher_tick(
                    worker_id=cfg.worker_id,
                    dispatcher_reliable=True,
                )
            log(
                "info",
                "control_plane_probe_succeeded",
                worker_id=cfg.worker_id,
                state=health_snapshot.state,
                generation=health_snapshot.generation,
                dispatch_allowed=health_snapshot.dispatch_allowed,
            )
        except Exception as exc:
            reason_family = str(getattr(exc, "reason", "") or type(exc).__name__)
            health_snapshot = control_plane.record_probe_failure(reason_family)
            log(
                "warning",
                "control_plane_probe_failed",
                worker_id=cfg.worker_id,
                state=health_snapshot.state,
                reason_family=health_snapshot.reason_family,
                consecutive_failures=health_snapshot.consecutive_failures,
                process_exit=False,
                claims_allowed=False,
            )

    # Recover subprocesses that exceeded the dispatcher's maximum lifetime and
    # have no live worker heartbeat or device lease. This is deliberately more
    # conservative than lease expiry alone because account request leases are
    # not renewed for the full duration of a healthy session.
    orphan_run_reconciliation.reconcile_orphaned_active_runs(cfg)

    # Recover terminal sessions before startup queue preflight so stale active
    # rows cannot permanently prevent a safe dispatcher restart.
    reconcile_requests_with_terminal_runs(cfg)
    while True:
        preflight = evaluate_launch_mode_startup_preflight_with_retries(cfg)
        if str(preflight.get("reason") or "") != storage_health.HOST_STORAGE_CRITICAL:
            break
        time.sleep(min(cfg.poll_seconds, 5.0))
    if not preflight.get("ok"):
        reason = str(preflight.get("reason") or "blocked")
        log(
            "error",
            "run_control_dispatcher_launch_preflight_blocked",
            worker_id=cfg.worker_id,
            reason=reason,
            active_count=int(preflight.get("active_count") or 0),
            allow_existing_queue=bool(preflight.get("allow_existing_queue")),
            active_requests=list(preflight.get("requests") or [])[:5],
            error=str(preflight.get("error") or "")[:200],
        )
        if reason.startswith("supabase_"):
            try:
                _heartbeat(
                    cfg,
                    status=f"unhealthy:{reason}",
                    metadata={"preflight_blocked": True, "supabase_reason": reason},
                )
            except Exception as heartbeat_exc:
                log(
                    "warning",
                    "run_control_dispatcher_unhealthy_heartbeat_failed",
                    worker_id=cfg.worker_id,
                    reason=reason,
                    error=str(heartbeat_exc)[:200],
                )
        return 3

    receipt_replay = follow_persistence_receipt_replay.replay_verified_receipts(
        limit=100,
        time_budget_seconds=8.0,
    )
    if not bool(receipt_replay.get("ok")):
        log(
            "error",
            "candidate_local_receipt_replay_blocked_dispatcher_startup",
            device_actions_started=False,
            **receipt_replay,
        )
        return 4
    log(
        "info",
        "candidate_local_receipt_replay_completed_dispatcher_startup",
        device_actions_started=False,
        **receipt_replay,
    )

    log(
        "info",
        "run_control_dispatcher_started",
        worker_id=cfg.worker_id,
        health_only=cfg.health_only,
        launch_enabled=cfg.launch_enabled,
        allowed_run_types=cfg.allowed_run_types,
        startup_active_count=int(preflight.get("active_count") or 0),
        startup_allow_existing_queue=bool(preflight.get("allow_existing_queue")),
    )
    _heartbeat(cfg, status="starting")

    stop = False

    def _handle_signal(signum, frame) -> None:
        nonlocal stop
        stop = True
        signal_origin = str(
            os.environ.get("RUN_CONTROL_SIGNAL_ORIGIN")
            or "control_plane_service_stop"
        ).strip()
        log(
            "info",
            "run_control_dispatcher_stop_signal",
            signal=signum,
            termination_origin=signal_origin,
            human_manual_stop=False,
        )

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    last_heartbeat = 0.0
    # Start the unchanged natural cadence after startup completes, even if
    # network/storage preflight took longer than a tick interval.
    last_auto_restart_tick = (
        time.monotonic() if skip_startup_tick else recovery_tick_monotonic
    )
    last_loop_error_key = ""
    last_loop_error_logged_at = 0.0
    consecutive_loop_errors = 0
    active_tasks: set[Future[None]] = set()
    executor = ThreadPoolExecutor(
        max_workers=cfg.max_concurrent_subprocesses,
        thread_name_prefix="run-dispatch",
    )
    try:
        while not stop:
            try:
                _collect_completed_dispatch_tasks(active_tasks)

                if control_plane is not None and not control_plane.snapshot.dispatch_allowed:
                    if control_plane.probe_due():
                        try:
                            supabase_client.probe_control_plane_v1(timeout_seconds=5.0)
                            health_snapshot, became_healthy = (
                                control_plane.record_probe_success()
                            )
                            if became_healthy:
                                last_auto_restart_tick = time.monotonic()
                                run_auto_restart_dispatcher_tick(
                                    worker_id=cfg.worker_id,
                                    dispatcher_reliable=True,
                                )
                            log(
                                "info",
                                "control_plane_probe_succeeded",
                                worker_id=cfg.worker_id,
                                state=health_snapshot.state,
                                generation=health_snapshot.generation,
                                immediate_auto_restart_tick=became_healthy,
                            )
                        except Exception as probe_exc:
                            reason_family = str(
                                getattr(probe_exc, "reason", "")
                                or type(probe_exc).__name__
                            )
                            health_snapshot = control_plane.record_probe_failure(
                                reason_family
                            )
                            log(
                                "warning",
                                "control_plane_probe_failed",
                                worker_id=cfg.worker_id,
                                state=health_snapshot.state,
                                reason_family=health_snapshot.reason_family,
                                process_exit=False,
                                claims_allowed=False,
                            )
                    time.sleep(min(cfg.poll_seconds, 1.0))
                    continue

                storage_ok, _storage_snapshot = _dispatcher_storage_gate(
                    cfg,
                    boundary="dispatcher_loop",
                )
                if not storage_ok:
                    consecutive_loop_errors = 0
                    time.sleep(min(cfg.poll_seconds, 5.0))
                    continue

                reconcile_requests_with_terminal_runs(cfg)

                # Reconcile secondary projections independently from business
                # terminalization.  The bounded durable queue prevents a
                # transient Supabase outage from leaving a session running.
                deferred_projection_outbox.drain(limit=25, time_budget_seconds=4.0)

                now_loop = time.monotonic()
                if should_run_auto_restart_tick(
                    last_tick_monotonic=last_auto_restart_tick,
                    now_monotonic=now_loop,
                ):
                    last_auto_restart_tick = now_loop
                    tick_result = run_auto_restart_dispatcher_tick(
                        worker_id=cfg.worker_id,
                        dispatcher_reliable=consecutive_loop_errors == 0,
                    )
                    if tick_result.get("ok"):
                        log(
                            "info",
                            "auto_restart_dispatcher_tick_observed",
                            worker_id=cfg.worker_id,
                            skipped=bool(tick_result.get("skipped")),
                        )
                    elif tick_result.get("skipped"):
                        log(
                            "info",
                            "auto_restart_dispatcher_tick_skipped",
                            worker_id=cfg.worker_id,
                            reason=str(tick_result.get("reason") or "skipped"),
                        )
                if len(active_tasks) < cfg.max_concurrent_subprocesses:
                    request, _claim_result = _claim_next_dispatch_request(
                        cfg,
                        heartbeat_status="running" if active_tasks else "idle",
                    )
                    if request is not None:
                        _submit_dispatch_task_if_capacity(
                            executor,
                            active_tasks,
                            cfg,
                            request,
                        )
                last_loop_error_key = ""
                consecutive_loop_errors = 0
                if control_plane is not None:
                    control_plane.record_operation_success()
            except Exception as exc:
                if storage_health.is_storage_io_error(exc):
                    storage_health.mark_storage_pressure(
                        exc,
                        source="dispatcher_loop",
                    )
                    _dispatcher_storage_gate(
                        cfg,
                        boundary="dispatcher_loop_storage_io_error",
                    )
                    consecutive_loop_errors = 0
                    time.sleep(min(cfg.poll_seconds, 5.0))
                    continue
                if (
                    control_plane is not None
                    and supabase_client.is_transient_control_plane_exception(exc)
                ):
                    health_snapshot = control_plane.record_failure(
                        str(getattr(exc, "reason", "") or type(exc).__name__)
                    )
                    log(
                        "warning",
                        "run_control_dispatcher_control_plane_transient",
                        worker_id=cfg.worker_id,
                        state=health_snapshot.state,
                        reason_family=health_snapshot.reason_family,
                        consecutive_failures=health_snapshot.consecutive_failures,
                        process_exit=False,
                        claims_allowed=health_snapshot.dispatch_allowed,
                    )
                    consecutive_loop_errors = 0
                    time.sleep(min(cfg.poll_seconds, 1.0))
                    continue
                consecutive_loop_errors += 1
                err = str(exc)[:500]
                now = time.monotonic()
                err_key = err[:200]
                if err_key != last_loop_error_key or (now - last_loop_error_logged_at) >= 60.0:
                    log(
                        "error",
                        "run_control_dispatcher_loop_failed",
                        error=err,
                        consecutive_loop_errors=consecutive_loop_errors,
                        max_consecutive_loop_errors=cfg.max_consecutive_loop_errors,
                    )
                    last_loop_error_key = err_key
                    last_loop_error_logged_at = now
                if consecutive_loop_errors >= cfg.max_consecutive_loop_errors:
                    log(
                        "error",
                        "run_control_dispatcher_exit_after_repeated_loop_errors",
                        worker_id=cfg.worker_id,
                        consecutive_loop_errors=consecutive_loop_errors,
                    )
                    return 4
            now = time.monotonic()
            if now - last_heartbeat >= cfg.heartbeat_seconds:
                _heartbeat(
                    cfg,
                    status="running" if active_tasks else "idle",
                    metadata={"active_subprocesses": len(active_tasks)},
                )
                last_heartbeat = now
            # Five seconds leaves a second five-second window for one transient
            # reconciliation retry while meeting the 10-second terminalization
            # target under a healthy control plane.
            time.sleep(min(cfg.poll_seconds, 5.0))
    finally:
        executor.shutdown(wait=True)

    _heartbeat(cfg, status="stopping")
    log("info", "run_control_dispatcher_stopped", worker_id=cfg.worker_id)
    return 0


def main(argv: list[str] | None = None) -> int:
    global _CERTIFIED_RUNTIME_IDENTITY
    args = list(argv or sys.argv[1:])
    machine_json_preflight = bool(
        args
        and args[0] in {"--preflight", "preflight"}
        and "--json" in args
    )
    runtime_identity = resolve_worker_runtime_identity(Path(__file__).resolve().parent)
    _CERTIFIED_RUNTIME_IDENTITY = bind_worker_runtime_identity(
        runtime_identity,
        consumer_pid=os.getpid(),
    )
    export_worker_runtime_identity(_CERTIFIED_RUNTIME_IDENTITY)
    identity_log_context = (
        contextlib.redirect_stdout(sys.stderr)
        if machine_json_preflight
        else contextlib.nullcontext()
    )
    with identity_log_context:
        log(
            "info",
            "worker_runtime_identity_resolved",
            worker_sha=runtime_identity.worker_sha,
            runtime_root=runtime_identity.runtime_root,
            identity_source=runtime_identity.source,
            runtime_root_ok=True,
        )
    integrity = verify_runtime_integrity(
        Path(__file__).resolve().parent,
        runtime_mode="mainline",
        binding_kind="mainline",
        engine="FOLLOW60_V2_MAINLINE_V1",
    )
    if not integrity.get("ok"):
        log(
            "error",
            "follow60_dispatcher_startup_integrity_failed",
            reason="FOLLOW60_MAINLINE_INTEGRITY_MISMATCH",
            integrity_reason=str(integrity.get("reason") or "unknown"),
            device_actions_started=False,
        )
        return 5
    if args and args[0] in {"--preflight", "preflight"}:
        cfg = load_dispatcher_config()
        if "--json" in args:
            with contextlib.redirect_stdout(sys.stderr):
                result = evaluate_launch_mode_startup_preflight_with_retries(cfg)
            print(json.dumps(result, default=str, sort_keys=True))
        else:
            result = evaluate_launch_mode_startup_preflight_with_retries(cfg)
            print(result)
        return 0 if result.get("ok") else 3
    cfg = load_dispatcher_config()
    if cfg.enabled and cfg.launch_enabled and not cfg.health_only:
        try:
            supabase_client.bind_dispatch_session(_CERTIFIED_RUNTIME_IDENTITY, cfg.worker_id)
        except RuntimeError:
            log("error", "dispatcher_admission_refused", device_actions_started=False)
            return 5
    if args and args[0] in {"--once", "once"}:
        result = run_once()
        print(result)
        return 0 if result.get("ok") else 1
    return run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
