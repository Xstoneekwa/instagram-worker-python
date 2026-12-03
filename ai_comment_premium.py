"""Dormant local selection from a committed Like and the verified open post."""
from __future__ import annotations

from concurrent.futures import Future
import re
import hashlib
from uuid import UUID
import threading
import time
import xml.etree.ElementTree as ET
from unicodedata import normalize

_LOOKUP_SLOT = threading.BoundedSemaphore(1)
_TRACE_SLOT = threading.BoundedSemaphore(1)
_FR = frozenset("le la les du des dans avec pour une notre nous cette sur est".split())
_EN = frozenset("the this that with and for from our these your into are".split())

def begin_preview(scope, lookup):
    """One bounded read in flight. A late result never blocks the cycle or feeds another action."""
    if not all(scope.values()) or not _LOOKUP_SLOT.acquire(blocking=False):
        return None
    future = Future()

    def read():
        try:
            future.set_result(lookup(scope))
        except Exception:
            future.set_result(None)
        finally:
            _LOOKUP_SLOT.release()

    try:
        threading.Thread(target=read, name="ai-comment-preview-read", daemon=True).start()
    except RuntimeError:
        _LOOKUP_SLOT.release()
        return None
    return future

def stage_key(action):
    return "follow60:v2:" + hashlib.sha256(action.encode("utf-8")).hexdigest() + ":like_verified"


def valid_ack_id(value):
    if not isinstance(value, str):
        return False
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def first_cell(opened, binding, handle, package):
    if opened.get("ok") is not True or opened.get("post_detected") is not True:
        return False
    intent = opened.get("post_open_intent")
    if isinstance(intent, dict):
        indices = opened.get("comment_cell_indices")
        if not isinstance(indices, tuple) or len(indices) != 2 or any(type(i) is not int or i != 0 for i in indices):
            return False
        return (
            intent.get("version") == "PostOpenIntentV2"
            and all(binding.get(k) and intent.get(k) == binding[k] for k in
                    ("account_id", "request_id", "run_id", "action_id", "attempt_id", "business_session_id"))
            and bool(binding.get("source_target_id")) and intent.get("target_id") == binding["source_target_id"]
            and intent.get("candidate_username") == handle and intent.get("package") == package
            and type(intent.get("absolute_row")) is int and intent["absolute_row"] == 0
            and type(intent.get("absolute_column")) is int and intent["absolute_column"] == 0
        )
    perf = opened.get("likes_perf_post_open") or {}
    return (
        opened.get("open_strategy") == "vision_open_top_left_legacy_safe"
        and opened.get("strict_grid_proof_ok") is True
        and type(perf.get("selected_row")) is int and perf["selected_row"] == 0
        and type(perf.get("selected_col")) is int and perf["selected_col"] == 0
    )


def begin_bound_preview(binding, worker):
    import supabase_client

    scope = {key: binding.get(field) for key, field in (
        ("account", "account_id"), ("request", "request_id"), ("run", "run_id"),
        ("action", "action_id"), ("ct", "source_target_id"),
    )}
    def lookup(current):
        return supabase_client.call_rpc_once("ai_comment_preview_v1", {
            **{"p_" + key: value for key, value in current.items()}, "p_worker": worker,
        }, timeout_seconds=1.0)
    future = begin_preview(scope, lookup)
    return (scope, future) if future is not None else None


def caption_from_verified_view(xml, handle, package):
    """Read only the already verified XML snapshot. Require one visible attributed caption."""
    if not isinstance(xml, str) or not xml or len(xml) > 128000 or "<!" in xml or not handle or not package:
        return ""
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, LookupError, ValueError):
        return ""
    prefix = package + ":id/"
    cards = [n for n in root.iter("node") if n.get("resource-id")==prefix+"row_feed_media_group"]
    if len(cards)!=1 or cards[0].get("visible-to-user")=="false":
        return ""
    nodes = list(cards[0].iter("node"))
    def text_of(resource):
        return [n.get("text","").strip() for n in nodes
                if n.get("resource-id")==prefix+resource and n.get("visible-to-user")!="false"]
    authors = text_of("row_feed_photo_profile_name")
    captions = text_of("row_feed_caption")
    if len(authors)!=1 or authors[0].lstrip("@").casefold()!=handle.lstrip("@").casefold() or len(captions)!=1:
        return ""
    caption = captions[0]
    return caption if 0<len(caption)<=2200 else ""

def words(text):
    return tuple(re.findall(r"[^\W_]+", normalize("NFKC", text).casefold()))

def has_phrase(tokens, phrase):
    return any(tokens[i:i+len(phrase)]==phrase for i in range(len(tokens)))

def select_preview(future, expected, caption, deadline, *, trace=None):
    """Qualified local phrase selector, bounded by the caller's monotonic deadline."""
    if not future or not future.done():
        return "skip_context_unavailable", None
    data = future.result()
    if not isinstance(data,dict) or not expected.get("action") or not valid_ack_id(data.get("like_event_id")):
        return "skip_like_ack_unavailable", None
    if data.get("like_stage_key") != stage_key(expected["action"]):
        return "skip_binding", None
    if any(not v or data.get(k)!=v for k,v in expected.items()) or not data.get("company") or not data.get("client") or type(data.get("revision")) is not int or data["revision"] < 1:
        return "skip_binding", None
    if not caption or len(caption)>2200:
        if trace is not None:
            trace["reason"] = "skip_context_unavailable"
        return "skip_context_or_budget", None
    if not time.monotonic()<deadline:
        if trace is not None:
            trace["reason"] = "skip_budget"
        return "skip_context_or_budget", None
    tokens = words(caption)
    vocabulary = set(tokens)
    fr,en = len(_FR & vocabulary),len(_EN & vocabulary)
    if vocabulary.intersection(("pas", "sans", "jamais", "aucun", "no", "not", "without", "never", "isn", "don")):
        return "skip_uncertain_meaning", None
    if (fr>=2 and en==0):
        language="fr"
    elif (en>=2 and fr==0):
        language="en"
    else:
        return "skip_language", None
    if trace is not None:
        trace["language"] = language
    entries,used = data.get("entries"),data.get("used")
    if not isinstance(entries,list) or len(entries)>128 or not isinstance(used,list) or len(used)>=7:
        if trace is not None and isinstance(entries,list) and len(entries)<=128 and isinstance(used,list):
            trace["reason"] = "skip_quota"
        return "skip_bank_or_quota", None
    hashtags = {normalize("NFKC", tag).casefold() for tag in re.findall(r"#([^\W_]+)", caption)}
    topics=set()
    selected=None
    selected_index=None
    matched_index=None
    all_matched_used=True
    cache={}
    for index, entry in enumerate(entries):
        if not time.monotonic()<deadline:
            return "skip_budget", None
        if not isinstance(entry,dict) or entry.get("language")!=language or not isinstance(entry.get("topic"),str) or not entry["topic"].strip():
            continue
        anchors=entry.get("anchors")
        if not isinstance(anchors,list) or not 0<len(anchors)<=8:
            continue
        for anchor in anchors:
            if not isinstance(anchor,str) or len(anchor)>80:
                continue
            if anchor not in cache:
                phrase=words(anchor)
                cache[anchor]=len(phrase)>=2 and (has_phrase(tokens,phrase) or "".join(phrase) in hashtags)
            if cache[anchor]:
                topics.add(entry.get("topic"))
                if trace is not None:
                    if matched_index is None:
                        matched_index = index
                    if not entry.get("wording") or entry["wording"] not in used:
                        all_matched_used = False
                if selected is None and entry.get("wording") and entry["wording"] not in used:
                    selected=entry.get("text")
                    if trace is not None and selected:
                        selected_index = index
                break
    if len(topics)!=1 or not selected:
        if trace is not None:
            if not entries:
                trace["reason"] = "skip_empty_bank"
            elif len(topics)>1:
                trace["reason"] = "skip_ambiguous_topics"
            elif not topics:
                trace["reason"] = "skip_no_match"
            elif matched_index is not None and all_matched_used:
                trace.update(reason="skip_all_wordings_used", bank_revision=data["revision"],
                             bank_index=matched_index, like_event=data["like_event_id"],
                             client=data["client"], company=data["company"])
        return "skip_no_unambiguous_match", None
    if not time.monotonic()<deadline:
        if trace is not None:
            trace["reason"] = "skip_budget"
        return "skip_no_unambiguous_match", None
    if trace is not None:
        trace.update(bank_revision=data["revision"], bank_index=selected_index, like_event=data["like_event_id"],
                     client=data["client"], company=data["company"])
    return "selected_preview",selected

def select_verified_preview(future, scope, xml, handle, package, deadline, *, fresh_ack_id, trace=None):
    if not valid_ack_id(fresh_ack_id):
        return "skip_like_ack_unavailable", None
    if not future or not future.done():
        return "skip_context_unavailable", None
    data = future.result()
    if not isinstance(data, dict) or data.get("like_event_id") != fresh_ack_id:
        return "skip_like_ack_mismatch", None
    if any(not value or data.get(key) != value for key, value in scope.items()):
        return "skip_binding", None
    if time.monotonic() >= deadline:
        return "skip_budget", None
    caption = caption_from_verified_view(xml, handle, package)
    return select_preview(future, scope, caption, deadline, trace=trace)


def select_committed_open_preview(receipt, scope, xml, handle, package, deadline, *, trace=None):
    """Consume a completed Backend response while the original post is still open."""
    if receipt is None or not receipt.done() or time.monotonic() >= deadline:
        return "skip_like_ack_unavailable", None
    try:
        response = receipt.result()
    except Exception:
        return "skip_like_ack_unavailable", None
    if not isinstance(response, dict) or not valid_ack_id(response.get("event")):
        return "skip_like_ack_unavailable", None
    snapshot = Future()
    snapshot.set_result(response.get("preview"))
    return select_verified_preview(snapshot, scope, xml, handle, package, deadline,
                                   fresh_ack_id=response["event"], trace=trace)


def observe_committed_open_preview(receipt, scope, xml, handle, package, deadline):
    trace = {}
    started = time.monotonic_ns()
    reason, _ = select_committed_open_preview(receipt, scope, xml, handle, package, deadline, trace=trace)
    trace.setdefault("reason", reason)
    trace["elapsed_ms"] = round((time.monotonic_ns() - started) / 1_000_000, 3)
    return reason, trace


def post_first_stage_proof(binding, lease):
    """Bind the observed first cell to the canonical Like receipt."""
    message = f"{lease}:{binding['account_id']}:{binding['run_id']}:{binding['action_id']}"
    return {"ct": binding["source_target_id"], "lease": hashlib.sha256(message.encode("utf-8")).hexdigest()}


def _post_first_selection_trace(params, caption, call_rpc, stop_requested):
    if not caption:
        return {"reason": "skip_context_unavailable"}
    scope = {name: params["p_" + name] for name in ("account", "request", "run", "action", "ct")}
    data = call_rpc("ai_comment_post_first_preview_v1", params, timeout_seconds=1.0)
    if stop_requested():
        return None
    if data is None:
        return {"reason": "skip_like_ack_unavailable"}
    started = time.monotonic()
    ready = Future()
    ready.set_result(data)
    trace = {}
    reason, _ = select_preview(ready, scope, caption, started + 0.002, trace=trace)
    trace.setdefault("reason", reason)
    trace["elapsed_ms"] = round((time.monotonic() - started) * 1000, 3)
    return trace


def submit_selection_trace(binding, trace, worker, lease, *, stop_requested, post_first=None):
    """One optional write in flight. No receipt, retry, or dependency for Follow."""
    if bool(trace) == bool(post_first) or stop_requested() or not valid_ack_id(lease):
        return False
    if not isinstance(trace or post_first, dict):
        return False
    params = {key: binding.get(field) for key, field in (
        ("p_account", "account_id"), ("p_request", "request_id"), ("p_run", "run_id"),
        ("p_action", "action_id"), ("p_ct", "source_target_id"),
    )}
    if not worker or not all(params.values()) or not _TRACE_SLOT.acquire(blocking=False):
        return False
    params.update(p_worker=worker, p_lease=lease)

    def write():
        try:
            if stop_requested():
                return
            from supabase_client import call_rpc_once

            result = trace
            if post_first:
                result = (
                    {"reason": post_first["reason"]} if "reason" in post_first
                    else _post_first_selection_trace(params, post_first.get("caption"), call_rpc_once, stop_requested)
                )
            if result and not stop_requested():
                call_rpc_once("record_ai_comment_selection_v1", {**params, **{
                    "p_" + key: result.get(key) for key in (
                        "reason", "language", "elapsed_ms", "like_event", "bank_revision", "bank_index", "client", "company",
                    )
                }}, timeout_seconds=1.0)
        except Exception:
            pass
        finally:
            _TRACE_SLOT.release()

    try:
        threading.Thread(target=write, name="ai-comment-selection-write", daemon=True).start()
    except RuntimeError:
        _TRACE_SLOT.release()
        return False
    return True

# The control-plane response never supplies a gesture. Worker startup uses the same
# exact receipt contract to close a validated interruption.
def reconcile_open_like(row, *, worker, lease, request=None, run=None, stages=None):
    payload = row["payload"]
    origin = payload.get("ai_comment_lease_fingerprint")
    ct = payload.get("ai_comment_ct")
    if not origin or not ct:
        return None
    terminal = None
    if payload.get("phase_outcome") and isinstance(payload.get("timings_ms"), dict):
        terminal = {k: payload[k] for k in ("phase_outcome", "timings_ms")}
    if request is None:
        if terminal is None:
            return None
        mode = "terminal"
        recovery = None
    else:
        mode = "interrupted"
        recovery = {"request": request, "run": run, "original_fingerprint": origin}
    return _call_open_like(row, ct, worker, lease, mode, stages=stages,
                           event=payload.get("ai_comment_open_event_id"), terminal=terminal, recovery=recovery)


def _call_open_like(row, ct, worker, lease, mode, *, stages=None, event=None, terminal=None, recovery=None):
    import supabase_client

    payload = row["payload"]
    return supabase_client.call_rpc_once("ai_comment_open_post_like_ack_v1", {
        "p_mode": mode, "p_account": row["account_id"], "p_request": row["original_request_id"],
        "p_run": row["original_run_id"], "p_worker": worker, "p_lease": lease,
        "p_action": row["action_id"], "p_ct": ct, "p_candidate": row["candidate_username"],
        "p_source": row["source_profile"], "p_kind": payload["binding_kind"],
        "p_control": payload["control_id"], "p_worker_sha": payload["worker_sha"],
        "p_attempt": row["attempt_id"], "p_session": row["business_session_id"],
        "p_stages": stages, "p_event": event, "p_terminal": terminal, "p_recovery": recovery,
    }, timeout_seconds=1.0)


def begin_open_like(binding, source, worker, lease, facts):
    """Journal the real Like and request its ACK off the navigation thread."""
    from post_follow_stage_outbox import journal_open_like_prefix

    scope = {k: binding.get(v) for k, v in (
        ("account", "account_id"), ("request", "request_id"), ("run", "run_id"),
        ("action", "action_id"), ("ct", "source_target_id"),
    )}
    if not valid_ack_id(lease) or not source:
        return None
    def lookup(_scope):
        prefix = journal_open_like_prefix(binding, source, lease, facts)
        if prefix:
            row, stages = prefix
            return _call_open_like(row, scope["ct"], worker, lease, "open", stages=stages)
        return None

    result = begin_preview(scope, lookup)
    return (scope, result) if result is not None else None
