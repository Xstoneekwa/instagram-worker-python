"""Option B fixtures for the observer and its nonblocking handoff."""
import ast
from concurrent.futures import Future
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import time
import unittest
from unittest import mock

import ai_comment_premium as premium
from tests.test_ai_comment_premium import ACK, CTX, FR, PACKAGE, fixture, ready


BINDING = dict(account_id="a", request_id="q", run_id="r", action_id="act", source_target_id="ct")


def committed(snapshot):
    receipt = Future()
    receipt.set_result({"event": ACK, "preview": snapshot.result()})
    return receipt


def native_envelope(binding, package=PACKAGE):
    # Only non-device evidence. The integrated field replay also exercises the native dispatcher.
    keys = premium._INTENT_FIELDS
    scope = {k: binding[k] for k in keys}
    handle = binding["candidate_username"]
    bounds = dict(left=1, right=41, top=1, bottom=41)
    intent = dict(scope, version="PostOpenIntentV2", candidate_username=handle, package=package,
                  target_id=binding["source_target_id"], source_branch="SAFE", absolute_row=1, absolute_column=1,
                  bounds=bounds, ttl_ms=1250., one_shot_nonce="test-nonce", fingerprint="test-cell", invalidated=False)
    tap = dict(intent_version=intent["version"], intent_source="SAFE", intent_nonce=intent["one_shot_nonce"],
               stage_binding=dict(scope,target_id=intent["target_id"]), target_id=intent["target_id"],
               candidate_username=handle,package=package,post_bounds=bounds,cell_proof_age_at_tap_ms=5.,
               cell_proof_ttl_ms=1250.,same_stage_no_navigation_before_tap=True,cell_proof_valid_at_tap=True,
               navigation_generation_before="generation", navigation_generation_at_tap="generation",
               scroll_generation_before="generation",scroll_generation_at_tap="generation",invalidated=False)
    viewer = dict(binding,version="PostOpenContextV1",viewer_type="Posts",v5_positive=True,post_identity_confirmed=True,
                  story_or_highlight_detected=False,navigation_generation="generation",package=package,
                  activity="viewer",source_cell_fingerprint="cell",stage_nonce="nonce",proof_hash="hash",ai_comment_intent_nonce="test-nonce")
    verified = dict(scope,candidate_username=handle,version="PostTapLikeVerifyV1",tap_ack=True,v5_positive=True,
                    story_or_highlight_detected=False,package=package,activity="viewer",ai_comment_view_proof="hash")
    return dict(ok=True,post_detected=True,comment_cell_indices=(1,1),post_open_intent=intent,
                post_open_stage_provenance=tap,post_open_context_v1=viewer),verified


class TraceTest(unittest.TestCase):
    def test_post_first_native_envelope_and_witnesses(self):
        binding = dict(BINDING,candidate_username="cand",attempt_id=1,business_session_id="session",
                       worker_sha="a"*40,control_id="r")
        for path, key, value in (
            (None,None,None), ("post_open_intent","absolute_column",0), ("post_open_intent","absolute_row",2),
            (None,"comment_cell_indices",(0,0)), ("post_open_intent","source_branch","GOLDEN"),
            ("post_open_stage_provenance","intent_nonce","other"), ("post_open_stage_provenance","invalidated",True),
            ("post_open_stage_provenance","cell_proof_age_at_tap_ms",1251),
            ("post_open_stage_provenance","navigation_generation_at_tap","other"),
            ("post_open_context_v1","candidate_username","other"), ("verified","tap_ack",False),
            ("verified","ai_comment_view_proof","different_post"), ("post_open_context_v1","ai_comment_intent_nonce","other"),
        ):
            with self.subTest(path=path,key=key):
                opened,verified = native_envelope(binding)
                if key:
                    (verified if path=="verified" else opened[path] if path else opened)[key] = value
                got = premium.post_first_observation(opened,binding,"cand",PACKAGE,verified_view=True,
                                                     xml=fixture(),tap_context=verified)
                if key:
                    self.assertEqual(got["reason"],"skip_first_post_unproven")
                    self.assertFalse(got["post"])
                else:
                    self.assertEqual(got["caption"],"Le sol du jardin #paillage_organique")
                    self.assertEqual(len(got["post"]),64)
                    self.assertEqual(premium.post_first_observation(opened,binding,"cand",PACKAGE,
                                     verified_view=True,already=True)["reason"],"skip_already_liked")

    def test_post_first_work_refuses_crossed_identity_and_post(self):
        from follow_persistence_intent import MUTATION_INTENT_SCHEMA
        from follow_persistence_rpc import deterministic_action_id
        binding = dict(BINDING,candidate_username="cand",attempt_id=1,business_session_id="session",
                       worker_sha="a"*40,control_id="r")
        action = deterministic_action_id("a","r","cand")
        follow = dict(binding,action_type="follow",action_id=action,idempotency_key=action,
                      receipt_schema=MUTATION_INTENT_SCHEMA,attempt_id="1")
        opened,verified = native_envelope(binding)
        seen = premium.post_first_observation(opened,binding,"cand",PACKAGE,verified_view=True,
                                              xml=fixture(),tap_context=verified)
        like = dict(fresh_like_verified=True,real_tap_sent=True,liked_count=1,
                    like_action_state="LIKE_ACTION_PERFORMED_NOW",ai_comment_observed_post=seen["post"])
        self.assertEqual(premium.post_first_work(binding,follow,seen,like)["action_id"],action)
        for key in ("action_id","idempotency_key","action_type","account_id","request_id","run_id",
                    "attempt_id","business_session_id","candidate_username","source_target_id","worker_sha","receipt_schema"):
            self.assertIsNone(premium.post_first_work(binding,dict(follow,**{key:"foreign"}),seen,like),key)
        for key in ("fresh_like_verified","real_tap_sent","liked_count","like_action_state","ai_comment_observed_post"):
            self.assertIsNone(premium.post_first_work(binding,follow,seen,dict(like,**{key:None})),key)
        for key in binding:
            self.assertIsNone(premium.post_first_work(dict(binding,**{key:"other"}),follow,seen,like),key)

    def test_post_first_background_preview_reuses_selector_and_never_sends_caption(self):
        caption = "Le sol du jardin #paillage_organique"
        pending = []
        with mock.patch.object(premium.threading, "Thread",
                               side_effect=lambda target, **_: SimpleNamespace(start=lambda: pending.append(target))):
            self.assertTrue(premium.submit_selection_trace(
                BINDING, None, "worker", ACK, stop_requested=lambda: False, post_first={"caption": caption}))
            self.assertFalse(premium.submit_selection_trace(
                BINDING, {"reason": "skip_already_liked"}, "worker", ACK, stop_requested=lambda: False,
                post_first={"caption": caption}))
            with mock.patch("supabase_client.call_rpc_once", side_effect=[ready().result(), True]) as rpc:
                rpc.assert_not_called()
                pending[0]()
        lookup, record = [call.args for call in rpc.call_args_list]
        self.assertEqual(lookup[0], "ai_comment_post_first_preview_v1")
        self.assertEqual(record[0], "record_ai_comment_selection_v1")
        self.assertEqual(record[1]["p_reason"], "selected_preview")
        self.assertEqual(record[1]["p_like_event"], ACK)
        self.assertNotIn(caption, repr(rpc.call_args_list))

    def test_post_first_stop_between_preview_and_trace_clears_the_work(self):
        pending = []
        stop = Event()
        with mock.patch.object(premium.threading, "Thread",
                               side_effect=lambda target, **_: SimpleNamespace(start=lambda: pending.append(target))):
            self.assertTrue(premium.submit_selection_trace(
                BINDING, None, "worker", ACK, stop_requested=stop.is_set, post_first={"caption": "Le sol du jardin"}))

        def preview(*_args, **_kwargs):
            stop.set()
            return ready().result()

        with mock.patch("supabase_client.call_rpc_once", side_effect=preview) as rpc:
            pending[0]()
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[0], "ai_comment_post_first_preview_v1")

    def test_372_446_keep_selection_and_expose_only_bank_reference(self):
        for version in (372, 446):
            with self.subTest(version=version):
                receipt = committed(ready())
                args = (receipt, CTX, fixture(version=version), "cand", PACKAGE, time.monotonic() + 1)
                self.assertEqual(premium.select_committed_open_preview(*args), ("selected_preview", FR["text"]))
                reason, metadata = premium.observe_committed_open_preview(*args)
                self.assertEqual(reason, "selected_preview")
                self.assertEqual(set(metadata), {
                    "reason", "language", "bank_revision", "bank_index", "like_event", "elapsed_ms", "client", "company",
                })
                self.assertEqual((metadata["bank_revision"], metadata["bank_index"], metadata["language"]), (1, 0, "fr"))
                self.assertGreaterEqual(metadata["elapsed_ms"], 0)
                self.assertNotIn(FR["text"], str(metadata))
                self.assertNotIn("paillage_organique", str(metadata))

    def test_trace_reports_precise_observed_skip_without_changing_reason(self):
        cases = [
            (ready(entries=[]), "skip_no_unambiguous_match", "skip_empty_bank"),
            (ready(used=list(range(7))), "skip_bank_or_quota", "skip_quota"),
            (ready(used=[FR["wording"]]), "skip_no_unambiguous_match", "skip_all_wordings_used"),
            (ready(entries=[FR, {**FR, "topic": "other"}]), "skip_no_unambiguous_match", "skip_ambiguous_topics"),
        ]
        for future, expected, detail in cases:
            with self.subTest(detail=detail):
                args = (committed(future), CTX, fixture(), "cand", PACKAGE, time.monotonic() + 1)
                self.assertEqual(premium.select_committed_open_preview(*args), (expected, None))
                reason, trace = premium.observe_committed_open_preview(*args)
                self.assertEqual((reason, trace["reason"]), (expected, detail))
        _, trace = premium.observe_committed_open_preview(
            Future(), CTX, fixture(), "cand", PACKAGE, time.monotonic() + 1)
        self.assertEqual(trace["reason"], "skip_like_ack_unavailable")
        self.assertNotIn("language", trace)

    def test_no_wait_no_retry_on_full_slot_or_failure(self):
        entered, release, completed = Event(), Event(), Event()
        calls = []

        def rpc(name, args, **options):
            calls.append((name, args, options))
            entered.set()
            self.assertTrue(release.wait(2))
            raise ConnectionError("fixture")

        class Slot:
            def __init__(self):
                self.busy = False

            def acquire(self, *, blocking):
                self.assert_nonblocking = not blocking
                if self.busy:
                    return False
                self.busy = True
                return True

            def release(self):
                self.busy = False
                completed.set()

        slot = Slot()
        trace = {"reason": "skip_already_liked", "caption": "never serialized"}
        with mock.patch.object(premium, "_TRACE_SLOT", slot), mock.patch("supabase_client.call_rpc_once", side_effect=rpc):
            try:
                self.assertTrue(premium.submit_selection_trace(BINDING, trace, "worker", ACK, stop_requested=lambda: False))
                self.assertTrue(entered.wait(1))
                self.assertFalse(premium.submit_selection_trace(BINDING, trace, "worker", ACK, stop_requested=lambda: False))
                self.assertFalse(release.is_set())
            finally:
                release.set()
                self.assertTrue(completed.wait(1))
        self.assertTrue(slot.assert_nonblocking)
        self.assertEqual(len(calls), 1)
        name, args, options = calls[0]
        self.assertEqual(name, "record_ai_comment_selection_v1")
        self.assertEqual(options, {"timeout_seconds": 1.0})
        self.assertEqual(args["p_reason"], "skip_already_liked")
        self.assertNotIn("never serialized", str(args))

    def test_stop_invalid_bail_and_thread_failure(self):
        trace = {"reason": "skip_already_liked"}
        with mock.patch("supabase_client.call_rpc_once") as rpc:
            self.assertFalse(premium.submit_selection_trace(BINDING, trace, "worker", ACK, stop_requested=lambda: True))
            self.assertFalse(premium.submit_selection_trace(BINDING, trace, "worker", None, stop_requested=lambda: False))
            with mock.patch.object(premium.threading, "Thread", side_effect=RuntimeError):
                for _ in range(2):
                    self.assertFalse(premium.submit_selection_trace(BINDING, trace, "worker", ACK, stop_requested=lambda: False))
            rpc.assert_not_called()

    def test_stop_after_enqueue_before_background_rpc(self):
        pending = []
        stopped = Event()
        with mock.patch.object(premium.threading, "Thread",
                               side_effect=lambda target, **_: SimpleNamespace(start=lambda: pending.append(target))):
            self.assertTrue(premium.submit_selection_trace(
                BINDING, {"reason": "skip_already_liked"}, "worker", ACK, stop_requested=stopped.is_set))
        stopped.set()
        with mock.patch("supabase_client.call_rpc_once") as rpc:
            pending[0]()
            rpc.assert_not_called()

    def test_current_runner_handoff_requires_both_receipts_and_real_return(self):
        source = Path(__file__).parents[1] / "runner.py"
        tree = ast.parse(source.read_text())
        handoff = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                       and "_comment_trace" in ast.unparse(node.test) and "_critical_persist_ok" in ast.unparse(node.test))
        code = compile(ast.Module(body=[handoff], type_ignores=[]), str(source), "exec")
        for critical, follow, returned, post_first in (
            (False, True, True, True), (True, False, True, True), (True, True, False, True),
            (True, True, True, True), (True, True, True, False),
        ):
            with self.subTest(critical=critical, follow=follow, returned=returned, post_first=post_first):
                with mock.patch.object(premium, "submit_selection_trace") as submit:
                    exec(code, dict(
                        _comment_trace=None if post_first else {"reason": "skip_already_liked"},
                        _post_first_comment={"reason": "skip_context_unavailable"} if post_first else None,
                        _ordering_v2={"selected": post_first}, _critical_persist_ok=critical,
                        _follow_persist_ok=follow, _pf={"return_ok": returned},
                        _comment_work=BINDING, _comment_worker="worker", _comment_lease=ACK,
                        device_action_latch=SimpleNamespace(stop_requested=lambda: False),
                    ))
                    self.assertEqual(submit.call_count, int(critical and follow and returned))
                    if submit.called:
                        self.assertEqual("post_first" in submit.call_args.kwargs, post_first)


if __name__ == "__main__":
    unittest.main()
