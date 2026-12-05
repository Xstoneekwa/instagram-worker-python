"""Crash-safe local outbox for the account-scoped Follow 60 post-follow receipts.

The UI thread journals each physically verified stage locally.  A single
composite RPC flushes the candidate before any next-candidate UI action.  The
database contract is idempotent, so replay never touches the phone.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from logs import log
from runtime_artifacts import runtime_home


OUTBOX_SCHEMA = "FOLLOW_60S_POST_FOLLOW_OUTBOX_V2"
VERIFIED_LIKE = "independent_like_verified"
VALID_STAGES = (
    "mute_posts_verified",
    "mute_stories_verified",
    "like_verified",
    "return_ct_exact",
)
DEFAULT_PATH = Path(
    os.environ.get(
        "FOLLOW_60S_POST_FOLLOW_OUTBOX_PATH",
        str(runtime_home() / "receipts" / "follow_60s_post_follow_outbox_v2.sqlite3"),
    )
)


def classify_post_follow_flush(
    flush_result: dict[str, Any] | None,
    *,
    canonical_follow_persisted: bool,
) -> dict[str, Any]:
    """Classify a post-Follow barrier without weakening canonical persistence.

    A candidate-local handoff is allowed only when the Follow itself is already
    canonical and the outbox proves that its partial receipts, including the
    exact Return CT boundary, were durably acknowledged and retained for
    idempotent recovery.  Any weaker/unknown result remains fail-closed.
    """
    result = dict(flush_result or {})
    persisted_stages = {
        str(stage) for stage in list(result.get("persisted_stages") or [])
    }
    local_partial = bool(
        canonical_follow_persisted
        and result.get("reason")
        == "follow60_candidate_local_post_follow_recovery_required"
        and result.get("candidate_local") is True
        and result.get("partial_resumable") is True
        and result.get("partial_receipts_persisted") is True
        and result.get("retained_for_idempotent_recovery") is True
        and "return_ct_exact" in persisted_stages
        and str(result.get("action_id_hash") or "").strip()
        and str(result.get("candidate_username") or "").strip()
    )
    if local_partial:
        return {
            "failure_class": "target_local_follow_durable_post_follow_pending",
            "candidate_local": True,
            "partial_resumable": True,
            "safe_boundary": True,
            "safe_next_step": "handoff_to_unfollow",
            "follow_retap_allowed": False,
            "no_new_follow_until_recovered": True,
        }
    if not canonical_follow_persisted:
        return {
            "failure_class": "canonical_follow_persistence_failure",
            "candidate_local": False,
            "partial_resumable": False,
            "safe_boundary": False,
            "safe_next_step": "stop_fail_closed",
            "follow_retap_allowed": False,
            "no_new_follow_until_recovered": True,
        }
    return {
        "failure_class": "post_follow_persistence_unclassified_fail_closed",
        "candidate_local": False,
        "partial_resumable": False,
        "safe_boundary": False,
        "safe_next_step": "stop_fail_closed",
        "follow_retap_allowed": False,
        "no_new_follow_until_recovered": True,
    }


def action_id_hash(action_id: str) -> str:
    return hashlib.sha256(str(action_id or "").encode("utf-8")).hexdigest()


def _connect(path: Path = DEFAULT_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=3.0)
    conn.execute("pragma journal_mode=WAL")
    conn.execute("pragma synchronous=FULL")
    conn.execute("pragma foreign_keys=ON")
    conn.execute(
        """
        create table if not exists post_follow_stage_receipts (
          schema_version text not null,
          account_id text not null,
          original_run_id text not null,
          original_request_id text not null,
          action_id text not null,
          action_id_hash text not null,
          stage text not null,
          candidate_username text not null,
          source_profile text not null,
          attempt_id integer not null,
          business_session_id text not null,
          verified integer not null check (verified = 1),
          event_at text not null,
          proof_type_redacted text not null,
          idempotency_key text not null,
          cycle_complete integer not null check (cycle_complete in (0, 1)),
          delivery_status text not null check (delivery_status in ('pending', 'delivering')),
          attempt_count integer not null default 0,
          last_error_redacted text not null default '',
          payload_json text not null,
          created_at_monotonic real not null,
          primary key (account_id, original_run_id, action_id_hash, stage)
        )
        """
    )
    conn.commit()
    for local_file in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        try:
            if local_file.exists():
                os.chmod(local_file, 0o600)
        except OSError:
            pass
    return conn


def _clean_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    raw = dict(payload or {})
    forbidden = {"xml", "hierarchy", "screenshot", "screenshot_path", "token", "secret"}
    return {
        str(key): value
        for key, value in raw.items()
        if str(key).lower() not in forbidden
        and not str(key).lower().endswith("_xml")
        and not str(key).lower().endswith("_screenshot_path")
    }


def _redact_error(value: object) -> str:
    text = str(value or "").strip()
    text = re.sub(r"(?i)bearer\s+\S+", "bearer [REDACTED]", text)
    text = re.sub(r"https?://\S+", "[REDACTED_URL]", text)
    text = re.sub(r"(?i)(token|secret|password|apikey|api_key)=\S+", r"\1=[REDACTED]", text)
    return text[:160]


def journal_stage(
    *,
    account_id: str,
    original_run_id: str,
    request_id: str,
    action_id: str,
    stage: str,
    candidate_username: str,
    source_profile: str,
    attempt_id: int,
    business_session_id: str,
    verified_at: str,
    payload: dict[str, Any] | None = None,
    path: Path = DEFAULT_PATH,
) -> dict[str, Any]:
    values = {
        "account_id": str(account_id or "").strip(),
        "original_run_id": str(original_run_id or "").strip(),
        "original_request_id": str(request_id or "").strip(),
        "action_id": str(action_id or "").strip(),
        "stage": str(stage or "").strip(),
        "candidate_username": str(candidate_username or "").strip().lstrip("@").lower(),
        "source_profile": str(source_profile or "").strip().lstrip("@").lower(),
        "business_session_id": str(business_session_id or "").strip(),
        "event_at": str(verified_at or "").strip(),
    }
    if (
        any(not values[key] for key in values)
        or values["stage"] not in (*VALID_STAGES, VERIFIED_LIKE)
        or int(attempt_id or 0) < 1
    ):
        raise ValueError("follow60_stage_binding_missing_or_invalid")
    digest = action_id_hash(values["action_id"])
    idempotency_key = ":".join(
        (
            values["account_id"], values["original_run_id"], digest,
            values["stage"],
        )
    )
    cleaned_payload = _clean_payload(payload)
    proof_type = str(cleaned_payload.get("proof_type") or values["stage"])[:120]
    cycle_complete = values["stage"] == "return_ct_exact"
    payload_json = json.dumps(
        cleaned_payload, sort_keys=True, separators=(",", ":"), default=str
    )
    with _connect(path) as conn:
        cur = conn.execute(
            """
            insert or ignore into post_follow_stage_receipts (
              schema_version, account_id, original_run_id, original_request_id,
              action_id, action_id_hash,
              stage, candidate_username, source_profile, attempt_id,
              business_session_id, verified, event_at, proof_type_redacted,
              idempotency_key, cycle_complete, delivery_status, attempt_count,
              last_error_redacted, payload_json, created_at_monotonic
            ) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                OUTBOX_SCHEMA, values["account_id"], values["original_run_id"],
                values["original_request_id"],
                values["action_id"], digest, values["stage"],
                values["candidate_username"], values["source_profile"], int(attempt_id),
                values["business_session_id"], 1, values["event_at"], proof_type,
                idempotency_key, int(cycle_complete), "pending", 0, "",
                payload_json, time.monotonic(),
            ),
        )
        inserted = cur.rowcount == 1
        if not inserted and stage == VERIFIED_LIKE:
            prior = conn.execute("""
                select original_request_id,candidate_username,source_profile,attempt_id,
                       business_session_id,payload_json from post_follow_stage_receipts
                where account_id=? and original_run_id=? and action_id_hash=? and stage=?
            """, (account_id, original_run_id, digest, stage)).fetchone()
            if prior != (request_id, values["candidate_username"], values["source_profile"],
                         attempt_id, business_session_id, payload_json):
                raise ValueError("verified_like_local_binding_conflict")
        if (not inserted and stage == "like_verified"
                and cleaned_payload.get("phase_outcome") in {"success", "failed_safe_continue"}
                and isinstance(cleaned_payload.get("timings_ms"), dict)):
            # The ordinary terminal callback arrives after the early journal write.
            # Join the newly observed facts to the same locally bound receipt.
            conn.execute(
                """
                update post_follow_stage_receipts
                set payload_json=json_patch(payload_json, ?)
                where account_id=? and original_run_id=? and original_request_id=? and action_id_hash=?
                  and stage='like_verified' and candidate_username=? and source_profile=?
                  and attempt_id=? and business_session_id=?
                  and json_extract(payload_json,'$.ai_comment_open_like_v1')=1
                  and json_type(payload_json,'$.phase_outcome') is null
                """,
                (json.dumps({key: cleaned_payload[key] for key in ("phase_outcome", "timings_ms")}),
                 values["account_id"], values["original_run_id"], values["original_request_id"], digest,
                 values["candidate_username"], values["source_profile"], int(attempt_id), values["business_session_id"]),
            )
        conn.commit()
    return {
        "ok": True,
        "inserted": inserted,
        "action_id_hash": digest,
        "idempotency_key": idempotency_key,
        "cycle_complete": cycle_complete,
    }


def _load_groups(path: Path = DEFAULT_PATH, *, accounting: bool = False) -> list[list[dict[str, Any]]]:
    if not path.exists():
        return []
    with _connect(path) as conn:
        rows = conn.execute(
            """
            select schema_version, account_id, original_run_id, original_request_id,
                   action_id,
                   action_id_hash, stage, candidate_username, source_profile,
                   attempt_id, business_session_id, verified, event_at,
                   proof_type_redacted, idempotency_key, cycle_complete,
                   delivery_status, attempt_count, last_error_redacted, payload_json
            from post_follow_stage_receipts
            where (stage = ?) = ?
            order by created_at_monotonic, stage
            """, (VERIFIED_LIKE, int(accounting))
        ).fetchall()
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        record = {
            "schema_version": row[0], "account_id": row[1],
            "original_run_id": row[2], "original_request_id": row[3],
            "action_id": row[4], "action_id_hash": row[5], "stage": row[6],
            "candidate_username": row[7], "source_profile": row[8],
            "attempt_id": int(row[9]), "business_session_id": row[10],
            "verified": bool(row[11]), "event_at": row[12],
            "proof_type_redacted": row[13], "idempotency_key": row[14],
            "cycle_complete": bool(row[15]), "delivery_status": row[16],
            "attempt_count": int(row[17]), "last_error_redacted": row[18],
            "payload": json.loads(row[19] or "{}"),
        }
        grouped[(row[1], row[2], row[5])].append(record)
    return list(grouped.values())



def pending_verified_like_keys(run: str, path: Path = DEFAULT_PATH) -> list[str]:
    return ["follow60:v2:" + group[0]["action_id_hash"] + ":like_verified"
            for group in _load_groups(path, accounting=True) if group[0]["original_run_id"] == run]


def flush_verified_likes(*, account="", run="", path=DEFAULT_PATH):
    """Deliver the original stage only. Completion and permission to resume have separate owners."""
    import supabase_client
    from uuid import UUID

    if not account and not run:
        raise ValueError("verified_like_recovery_scope_required")
    for group in _load_groups(path, accounting=True):
        row = group[0]
        if (account and row["account_id"] != account) or (run and row["original_run_id"] != run):
            continue
        expected = {
            "account": row["account_id"], "run": row["original_run_id"],
            "request": row["original_request_id"], "action": row["action_id"],
            "post": row["payload"]["post"], "key": "follow60:v2:" + row["action_id_hash"] + ":like_verified",
        }
        args = {
            "p_account": expected["account"], "p_run": expected["run"], "p_request": expected["request"],
            "p_action": expected["action"], "p_username": row["candidate_username"], "p_source": row["source_profile"],
            "p_attempt": row["attempt_id"], "p_session": row["business_session_id"], "p_at": row["event_at"],
            "p_proof": row["payload"],
        }
        try:
            ack = supabase_client.call_rpc_once("persist_follow60_verified_like_v1", args)
            if any(ack.get(k) != v for k, v in expected.items()) or str(UUID(ack["event"])) != ack["event"]:
                raise ValueError("verified_like_ack_binding_mismatch")
        except Exception as exc:
            log("error", "verified_like_outbox_pending", run_id=expected["run"], error=_redact_error(exc))
            return False
        with _connect(path) as conn:
            conn.execute("""delete from post_follow_stage_receipts where account_id=? and original_run_id=?
                and action_id_hash=? and stage=? and original_request_id=? and event_at=? and payload_json=?""",
                (expected["account"], expected["run"], row["action_id_hash"], VERIFIED_LIKE, expected["request"],
                 row["event_at"], json.dumps(row["payload"],sort_keys=True,separators=(",",":"))))
    return True


def _wire_open_prefix(group):
    stages = []
    for row in group:
        payload = dict(row["payload"])
        if row["stage"] == "like_verified":
            for marker in ("ai_comment_open_like_v1", "ai_comment_ct", "ai_comment_lease_fingerprint",
                           "ai_comment_open_event_id", "phase_outcome", "timings_ms"):
                payload.pop(marker, None)
        stages.append({"stage": row["stage"], "event_at": row["event_at"], "payload": payload})
    return stages


def journal_open_like_prefix(binding, source, lease, facts, *, path=DEFAULT_PATH):
    """Offer only the ordered, locally verified prefix of this work."""
    account, run, request, action = (
        binding[k] for k in ("account_id", "run_id", "request_id", "action_id")
    )
    def group_for_work():
        return next((group for group in _load_groups(path)
                     if (group[0]["account_id"], group[0]["original_run_id"],
                         group[0]["original_request_id"], group[0]["action_id"]) ==
                        (account, run, request, action)), [])
    mute = group_for_work()
    if [row["stage"] for row in mute] != ["mute_posts_verified", "mute_stories_verified"]:
        return None
    if not all(row["payload"].get(k) == binding[k] for row in mute
               for k in ("binding_kind", "control_id", "worker_sha")):
        return None
    marker = hashlib.sha256(f"{lease}:{account}:{run}:{action}".encode()).hexdigest()
    from datetime import datetime, timezone

    receipt = journal_stage(
        account_id=account, original_run_id=run, request_id=request, action_id=action,
        candidate_username=binding["candidate_username"], source_profile=source,
        stage="like_verified", attempt_id=binding["attempt_id"],
        business_session_id=binding["business_session_id"],
        verified_at=datetime.now(timezone.utc).isoformat(),
        payload={**facts, "action_id": action, "visual_candidate_id": action,
                 **{key: binding[key] for key in ("binding_kind", "control_id", "worker_sha")},
                 "ai_comment_open_like_v1": True, "ai_comment_ct": binding["source_target_id"],
                 "ai_comment_lease_fingerprint": marker},
        path=path,
    )
    if not receipt["inserted"]:
        return None
    group = group_for_work()
    if [row["stage"] for row in group] != [*VALID_STAGES[:3]]:
        return None
    return group[-1], _wire_open_prefix(group)


def pending_count(path: Path = DEFAULT_PATH) -> int:
    if not path.exists():
        return 0
    with _connect(path) as conn:
        row = conn.execute("select count(*) from post_follow_stage_receipts").fetchone()
    return int((row or [0])[0] or 0)


def _normalized_active_binding(active_binding: dict[str, Any] | None) -> dict[str, str]:
    raw = dict(active_binding or {})
    binding = {
        "binding_kind": str(raw.get("binding_kind") or "canary").strip().lower(),
        "account_id": str(raw.get("account_id") or "").strip(),
        "run_id": str(raw.get("run_id") or "").strip(),
        "request_id": str(raw.get("request_id") or "").strip(),
        "control_id": str(raw.get("control_id") or "").strip(),
        "worker_sha": str(raw.get("worker_sha") or "").strip().lower(),
    }
    missing = [key for key, value in binding.items() if not value]
    if (
        missing
        or binding["binding_kind"] not in {"canary", "mainline"}
        or not re.fullmatch(r"[0-9a-f]{40}", binding["worker_sha"])
        or (
            binding["binding_kind"] == "mainline"
            and binding["control_id"] != binding["run_id"]
        )
    ):
        raise ValueError("follow60_active_outbox_binding_missing_or_invalid")
    return binding


def _group_control_binding(group: list[dict[str, Any]]) -> dict[str, str]:
    first = group[0]
    control_ids = {
        str(dict(row.get("payload") or {}).get("control_id") or "").strip()
        for row in group
    }
    worker_shas = {
        str(dict(row.get("payload") or {}).get("worker_sha") or "").strip().lower()
        for row in group
    }
    binding_kinds = {
        str(dict(row.get("payload") or {}).get("binding_kind") or "canary")
        .strip().lower()
        for row in group
    }
    if len(control_ids) != 1 or len(worker_shas) != 1 or len(binding_kinds) != 1:
        raise ValueError("follow60_stage_binding_missing_or_invalid")
    return {
        "binding_kind": next(iter(binding_kinds)),
        "account_id": str(first.get("account_id") or "").strip(),
        "run_id": str(first.get("original_run_id") or "").strip(),
        "request_id": str(first.get("original_request_id") or "").strip(),
        "control_id": next(iter(control_ids)),
        "worker_sha": next(iter(worker_shas)),
    }


def _active_binding_mismatch_reason(
    receipt_binding: dict[str, str],
    active_binding: dict[str, str],
) -> str:
    for field in ("binding_kind", "account_id", "run_id", "request_id", "worker_sha"):
        if receipt_binding[field].lower() != active_binding[field].lower():
            return f"follow60_active_binding_{field}_mismatch"
    return ""


def _active_pending_count(
    groups: list[list[dict[str, Any]]],
    *,
    active_binding: dict[str, str],
    action_id_hash_value: str = "",
) -> int:
    total = 0
    for group in groups:
        if not group:
            continue
        first = group[0]
        if str(first.get("account_id") or "") != active_binding["account_id"]:
            continue
        try:
            receipt_binding = _group_control_binding(group)
        except ValueError:
            continue
        if receipt_binding["control_id"] != active_binding["control_id"]:
            continue
        if _active_binding_mismatch_reason(receipt_binding, active_binding):
            total += len(group)
            continue
        if action_id_hash_value and str(first.get("action_id_hash") or "") != action_id_hash_value:
            continue
        total += len(group)
    return total


def _delete_confirmed(
    group: list[dict[str, Any]], path: Path, closed_like_id: str | None = None,
    *, original_fingerprint: str | None = None, require_no_return: bool = False,
) -> bool:
    first = group[0]
    work = (first["account_id"], first["original_run_id"], first["action_id_hash"])
    with _connect(path) as conn:
        # The transport can yield between taking the snapshot and retiring it. An
        # early Like appended meanwhile must retain its Mute siblings for replay.
        cur = conn.execute(
            """
            delete from post_follow_stage_receipts
            where stage <> 'independent_like_verified' and account_id=? and original_run_id=? and action_id_hash=?
              and not exists (
                select 1 from post_follow_stage_receipts pending
                 where pending.account_id=? and pending.original_run_id=? and pending.action_id_hash=?
                   and (
                     (? and (pending.stage='return_ct_exact' or (pending.stage='like_verified'
                       and json_type(pending.payload_json,'$.phase_outcome') is not null))) or
                     (pending.stage='like_verified'
                      and json_extract(pending.payload_json, '$.ai_comment_open_like_v1')=1
                      and (case
                        when json_extract(pending.payload_json, '$.ai_comment_open_event_id') is not null
                        then json_extract(pending.payload_json, '$.ai_comment_open_event_id') is ?
                        else ? is not null and json_extract(pending.payload_json, '$.ai_comment_lease_fingerprint') is ?
                      end) is not true)
                   )
              )
            """, (*work, *work, require_no_return, closed_like_id, original_fingerprint, original_fingerprint),
        )
        remaining = cur.rowcount == 0 and conn.execute(
            "select 1 from post_follow_stage_receipts where stage <> 'independent_like_verified' and account_id=? and original_run_id=? and action_id_hash=? limit 1",
            work,
        ).fetchone()
        conn.commit()
    return not remaining


def _mark_delivery_attempt(group: list[dict[str, Any]], path: Path) -> None:
    first = group[0]
    with _connect(path) as conn:
        conn.execute(
            """
            update post_follow_stage_receipts
            set delivery_status='delivering', attempt_count=attempt_count+1,
                last_error_redacted=''
            where account_id=? and original_run_id=? and action_id_hash=?
            """,
            (first["account_id"], first["original_run_id"], first["action_id_hash"]),
        )
        conn.commit()


def _mark_delivery_error(
    group: list[dict[str, Any]], path: Path, reason: object,
) -> None:
    first = group[0]
    with _connect(path) as conn:
        conn.execute(
            """
            update post_follow_stage_receipts
            set delivery_status='pending', last_error_redacted=?
            where account_id=? and original_run_id=? and action_id_hash=?
            """,
            (
                _redact_error(reason), first["account_id"], first["original_run_id"],
                first["action_id_hash"],
            ),
        )
        conn.commit()


def flush_pending(
    *,
    active_binding: dict[str, Any],
    finalize_open_like: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any] | None] | None = None,
    recover_open_like: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any] | None] | None = None,
    recovery_source_request_id: str | None = None,
    recovery_source_run_id: str | None = None,
    action_id_hash_value: str = "",
    path: Path = DEFAULT_PATH,
) -> dict[str, Any]:
    binding = _normalized_active_binding(active_binding)
    action_hash = str(action_id_hash_value or "").strip().lower()
    groups = _load_groups(path)
    flushed = 0
    ledger_acks: list[dict[str, Any]] = []
    recovery_requests = {binding["request_id"], recovery_source_request_id}
    historical_receipts = 0
    other_account_receipts = 0
    other_action_receipts = 0
    for group in groups:
        first = group[0]
        expected_stages = {str(row["stage"]) for row in group}
        return_ct_present = "return_ct_exact" in expected_stages
        required_mute_stages = {
            "mute_posts_verified",
            "mute_stories_verified",
        }
        missing_required_mute_stages = sorted(
            required_mute_stages - expected_stages
        )
        # The RPC's historical ``p_cycle_complete`` flag closes the receipt
        # batch when Return CT is present.  It is not the completed-cycle
        # ledger verdict.  Keep that wire contract intact, then gate the
        # authoritative ledger ACK separately on both required Mute stages.
        rpc_receipt_batch_complete = bool(return_ct_present)
        completed_cycle_ready = bool(
            return_ct_present and not missing_required_mute_stages
        )
        binding_fields = (
            "account_id", "original_run_id", "original_request_id", "action_id",
            "action_id_hash", "candidate_username", "source_profile", "attempt_id",
            "business_session_id",
        )
        if any(any(row[field] != first[field] for row in group) for field in binding_fields):
            return {"ok": False, "reason": "follow60_stage_binding_missing_or_invalid", "flushed": flushed}
        if str(first["account_id"]) != binding["account_id"]:
            other_account_receipts += len(group)
            continue
        try:
            receipt_binding = _group_control_binding(group)
        except ValueError as exc:
            return {"ok": False, "reason": str(exc), "flushed": flushed}
        if not receipt_binding["control_id"]:
            return {
                "ok": False,
                "reason": "follow60_receipt_control_id_missing",
                "flushed": flushed,
            }
        open_like = next((row for row in group if row["stage"] == "like_verified"
                          and row["payload"].get("ai_comment_open_like_v1") is True), None)

        reconciled_event = None
        current_work = (
            receipt_binding["control_id"] == binding["control_id"]
            and not _active_binding_mismatch_reason(receipt_binding, binding)
        )
        recovery_target = (
            first["original_request_id"] in recovery_requests
            or first["original_run_id"] == recovery_source_run_id
        )
        if (open_like and recover_open_like and recovery_target
                and (not return_ct_present or open_like["payload"].get("phase_outcome"))):
            payload = open_like["payload"]
            try:
                resolution = recover_open_like(open_like, _wire_open_prefix([r for r in group if r["stage"] != "return_ct_exact"]))
            except Exception:
                resolution = None
            if isinstance(resolution, dict) and (
                resolution.get("account"), resolution.get("request"), resolution.get("run"),
                resolution.get("action_hash"),
            ) == (
                first["account_id"], first["original_request_id"], first["original_run_id"],
                first["action_id_hash"],
            ):
                disposition = resolution.get("state")
                event = resolution.get("event")
                exact_event = (
                    isinstance(event, str) and re.fullmatch(r"[0-9a-f-]{36}", event)
                    and payload.get("ai_comment_open_event_id") in (None, event)
                )
                if disposition == "INTERRUPTED_BEFORE_RETURN_OBSERVED" and exact_event and not return_ct_present:
                    if _delete_confirmed(group, path, event,
                                         original_fingerprint=payload.get("ai_comment_lease_fingerprint"),
                                         require_no_return=True):
                        flushed += 1
                        continue
                elif disposition == "RETURN_DIAGNOSTICS_PRESERVED" and exact_event:
                    reconciled_event = event
                no_historical_commit = disposition == "NO_COMMITTED_LIKE" and event is None
                if not current_work and (no_historical_commit or reconciled_event):
                    # Only the original certified binding delivers historical UI
                    # proofs. Keep them intact while the admitted run resumes.
                    historical_receipts += len(group)
                    continue
            if not (reconciled_event or (current_work and payload.get("phase_outcome"))):
                return {
                    "ok": False, "reason": "ai_comment_open_like_terminal_pending",
                    "flushed": flushed, "pending": pending_count(path),
                    "retained_for_idempotent_recovery": True,
                }
        if receipt_binding["control_id"] != binding["control_id"]:
            historical_receipts += len(group)
            log(
                "info", "historical_outbox_receipt_excluded_from_active_binding",
                account_id=first["account_id"],
                original_run_id=first["original_run_id"],
                original_request_id=first["original_request_id"],
                action_id_hash=first["action_id_hash"],
                receipt_control_id=receipt_binding["control_id"],
                active_control_id=binding["control_id"],
                stage_count=len(group),
                preserved_pending=True,
            )
            continue
        mismatch_reason = _active_binding_mismatch_reason(receipt_binding, binding)
        if mismatch_reason:
            return {
                "ok": False,
                "reason": mismatch_reason,
                "flushed": flushed,
                "pending": _active_pending_count(
                    groups,
                    active_binding=binding,
                    action_id_hash_value=action_hash,
                ),
            }
        if action_hash and str(first["action_id_hash"]).lower() != action_hash:
            other_action_receipts += len(group)
            continue
        # A prefix can already be committed while the return outcome is still unknown.
        # The ordinary composite acknowledges stages even without Return CT, then deletes
        # the group. Only the dedicated terminal reconciliation can release a marked group.
        closed = {"terminal": True, "event": reconciled_event} if reconciled_event else None
        if open_like:
            payload = open_like["payload"]
            if not closed and finalize_open_like and payload.get("phase_outcome") and isinstance(payload.get("timings_ms"), dict):
                try:
                    closed = finalize_open_like(open_like, _wire_open_prefix([r for r in group if r["stage"] != "return_ct_exact"]))
                except Exception:
                    closed = None
            expected_event = payload.get("ai_comment_open_event_id")
            if not (
                isinstance(closed, dict) and closed.get("terminal") is True
                and isinstance(closed.get("event"), str)
                and (closed["event"] == expected_event if expected_event else
                     payload.get("ai_comment_lease_fingerprint") and re.fullmatch(r"[0-9a-f-]{36}", closed["event"]))
            ):
                return {
                    "ok": False,
                    "reason": "ai_comment_open_like_terminal_pending",
                    "flushed": flushed,
                    "pending": _active_pending_count(groups, active_binding=binding, action_id_hash_value=action_hash),
                    "retained_for_idempotent_recovery": True,
                }
        _mark_delivery_attempt(group, path)
        try:
            import supabase_client

            persist_kwargs = dict(
                account_id=first["account_id"], run_id=first["original_run_id"],
                request_id=first["original_request_id"], action_id=first["action_id"],
                action_id_hash_value=first["action_id_hash"],
                username=first["candidate_username"], source_profile=first["source_profile"],
                attempt_id=first["attempt_id"], business_session_id=first["business_session_id"],
                cycle_complete=rpc_receipt_batch_complete,
                stages=[
                    {
                        "stage": row["stage"],
                        "event_at": row["event_at"],
                        "payload": row["payload"],
                    }
                    for row in group
                ],
            )
            if binding["binding_kind"] == "mainline":
                out = supabase_client.persist_follow60_post_follow_v3(
                    binding_kind="mainline", binding_id=binding["control_id"],
                    worker_sha=binding["worker_sha"], **persist_kwargs,
                )
            else:
                out = supabase_client.persist_follow_60s_post_follow_v2(**persist_kwargs)
        except Exception as exc:
            _mark_delivery_error(group, path, type(exc).__name__)
            return {"ok": False, "reason": str(exc)[:240], "flushed": flushed}
        if not bool(out.get("ok")) or out.get("binding_valid") is not True:
            _mark_delivery_error(group, path, out.get("reason") or "rpc_not_confirmed")
            return {"ok": False, "reason": str(out.get("reason") or "rpc_not_confirmed"), "flushed": flushed}
        confirmed_stages = {
            str(stage)
            for stage in (
                list(out.get("inserted_stages") or [])
                + list(out.get("duplicate_stages") or [])
            )
        }
        if not expected_stages.issubset(confirmed_stages):
            _mark_delivery_error(group, path, "rpc_stage_confirmation_incomplete")
            return {
                "ok": False,
                "reason": "rpc_stage_confirmation_incomplete",
                "flushed": flushed,
            }
        if return_ct_present and not completed_cycle_ready:
            # The candidate-local UI cycle is incomplete, but every stage
            # acknowledged above is authoritative.  Keep the journal group so
            # a bounded recovery can complete the missing Mute axis without
            # repeating Follow or fabricating a cycle-complete receipt.
            _mark_delivery_error(
                group,
                path,
                "candidate_local_post_follow_recovery_required",
            )
            log(
                "error",
                "follow60_candidate_local_post_follow_recovery_required",
                account_id=first["account_id"],
                run_id=first["original_run_id"],
                request_id=first["original_request_id"],
                action_id_hash=first["action_id_hash"],
                candidate_username=first["candidate_username"],
                persisted_stages=sorted(expected_stages),
                missing_required_stages=missing_required_mute_stages,
                cycle_ledger_ack_skipped=True,
                next_candidate_blocked=True,
                partial_resumable=True,
                retained_for_idempotent_recovery=True,
            )
            return {
                "ok": False,
                "reason": "follow60_candidate_local_post_follow_recovery_required",
                "flushed": flushed,
                "candidate_local": True,
                "partial_resumable": True,
                "partial_receipts_persisted": True,
                "account_id": first["account_id"],
                "run_id": first["original_run_id"],
                "request_id": first["original_request_id"],
                "action_id_hash": first["action_id_hash"],
                "candidate_username": first["candidate_username"],
                "source_profile": first["source_profile"],
                "persisted_stages": sorted(expected_stages),
                "missing_required_stages": missing_required_mute_stages,
                "retained_for_idempotent_recovery": True,
                "pending": _active_pending_count(
                    _load_groups(path),
                    active_binding=binding,
                    action_id_hash_value=action_hash,
                ),
            }
        if completed_cycle_ready:
            return_row = next(
                (row for row in group if row["stage"] == "return_ct_exact"), None
            )
            return_payload = dict((return_row or {}).get("payload") or {})
            like_verified = "like_verified" in expected_stages
            like_terminal_status = (
                "verified" if like_verified
                else str(return_payload.get("like_terminal_status") or "")
            )
            like_terminal_reason = (
                "like_verified" if like_verified
                else str(return_payload.get("like_terminal_reason") or "")
            )
            control_id = str(return_payload.get("control_id") or "").strip()
            worker_sha = str(return_payload.get("worker_sha") or "").strip().lower()
            if (
                return_row is None
                or like_terminal_status not in {"verified", "safe_skip"}
                or not like_terminal_reason
                or not control_id
                or not re.fullmatch(r"[0-9a-f]{40}", worker_sha)
            ):
                _mark_delivery_error(group, path, "cycle_ledger_binding_incomplete")
                return {
                    "ok": False,
                    "reason": "cycle_ledger_binding_incomplete",
                    "flushed": flushed,
                }
            try:
                ledger_kwargs = dict(
                    account_id=first["account_id"],
                    run_id=first["original_run_id"],
                    request_id=first["original_request_id"],
                    action_id=first["action_id"],
                    action_id_hash_value=first["action_id_hash"],
                    attempt_id=first["attempt_id"],
                    business_session_id=first["business_session_id"],
                    candidate_username=first["candidate_username"],
                    source_profile=first["source_profile"],
                    worker_sha=worker_sha,
                    like_terminal_status=like_terminal_status,
                    like_terminal_reason=like_terminal_reason,
                )
                if binding["binding_kind"] == "mainline":
                    ledger_out = supabase_client.ack_follow60_completed_cycle_v2(
                        binding_kind="mainline", binding_id=control_id, **ledger_kwargs,
                    )
                else:
                    ledger_out = supabase_client.ack_follow_60s_completed_cycle_v1(
                        control_id=control_id, **ledger_kwargs,
                    )
            except Exception as exc:
                _mark_delivery_error(group, path, type(exc).__name__)
                return {"ok": False, "reason": str(exc)[:240], "flushed": flushed}
            if not bool(ledger_out.get("ok")):
                _mark_delivery_error(
                    group, path, ledger_out.get("reason") or "cycle_ledger_not_confirmed"
                )
                return {
                    "ok": False,
                    "reason": str(
                        ledger_out.get("reason") or "cycle_ledger_not_confirmed"
                    ),
                    "flushed": flushed,
                }
            ledger_acks.append(dict(ledger_out))
        closed_like_id = closed["event"] if closed else None
        fingerprint = open_like["payload"].get("ai_comment_lease_fingerprint") if open_like else None
        if not _delete_confirmed(group, path, closed_like_id, original_fingerprint=fingerprint):
            return {
                "ok": False, "reason": "ai_comment_open_like_terminal_pending",
                "flushed": flushed, "pending": pending_count(path),
                "retained_for_idempotent_recovery": True,
            }
        flushed += 1
        log(
            "info", "follow_60s_post_follow_composite_persisted_v2",
            account_id=first["account_id"], run_id=first["original_run_id"],
            request_id=first["original_request_id"], action_id_hash=first["action_id_hash"],
            candidate_username=first["candidate_username"],
            inserted_stages=out.get("inserted_stages"), duplicate_stages=out.get("duplicate_stages"),
        )
    return {
        "ok": True,
        "flushed": flushed,
        "pending": _active_pending_count(
            _load_groups(path),
            active_binding=binding,
            action_id_hash_value=action_hash,
        ),
        "total_pending": pending_count(path),
        "historical_pending": historical_receipts,
        "other_account_pending": other_account_receipts,
        "other_action_pending": other_action_receipts,
        "ledger_acks": ledger_acks,
        "latest_ledger_ack": ledger_acks[-1] if ledger_acks else {},
    }


def flush_pending_bounded(
    *,
    active_binding: dict[str, Any],
    action_id_hash_value: str = "",
    budget_s: float = 0.55,
    path: Path = DEFAULT_PATH,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "reason": "bounded_flush_timeout"}

    def _run() -> None:
        result.clear()
        result.update(flush_pending(
            active_binding=active_binding,
            action_id_hash_value=action_id_hash_value,
            path=path,
        ))

    thread = threading.Thread(target=_run, name="follow60-post-follow-flush", daemon=True)
    thread.start()
    thread.join(max(0.05, float(budget_s)))
    if thread.is_alive():
        return {"ok": False, "reason": "bounded_flush_timeout", "pending": pending_count(path)}
    return dict(result)
