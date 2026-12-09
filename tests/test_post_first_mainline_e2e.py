"""Test both independent Mainline entry points at the actual Option B scope join."""
from concurrent.futures import Future
from hashlib import sha256
import time
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from ai_comment_premium import (
    _STAGE_FIELDS, begin_v2_like_read, decide_v2_before_back, decide_v2_open, fallback_work, post_first_work, stage_key,
)
from follow60_business_session_binding_v1 import create_mainline_business_session_binding, build_candidate_stage_binding
from follow60_ordering_v2_behavioral_canary_v1 import build_mainline_ordering_v2_binding
from follow_persistence_intent import MUTATION_INTENT_SCHEMA
from follow_persistence_rpc import deterministic_action_id


class MainlinePostFirstJoinTests(TestCase):
    def test_before_back_only_waits_for_a_pending_admission_within_the_remaining_budget(self):
        for arrival, budget, scheduling_overrun, expected_wait, consumed in (
            (0, 1, 0, 0, True),
            (0.021, 1, 0, 0.021, True),
            (0.062, 1, 0, 0.062, True),
            (0.070, 1, 0, 0.068, False),
            (0.020, 0.012, 0, 0.010, False),
            (0.021, 0.001, 0, 0, False),
            (0.062, 1, 0.070, 0.070, False),
        ):
            with self.subTest(arrival=arrival, budget=budget, scheduling_overrun=scheduling_overrun):
                clock = 0.0
                future = Future()
                if not arrival:
                    future.set_result({})

                def wake(futures, timeout):
                    nonlocal clock
                    self.assertEqual(futures, (future,))
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, 0.008)
                    clock = max(min(clock + timeout, arrival), scheduling_overrun)
                    if clock >= arrival:
                        future.set_result({})

                with patch("ai_comment_premium.time.monotonic", side_effect=lambda: clock), \
                     patch("ai_comment_premium.wait", side_effect=wake), \
                     patch("ai_comment_premium.decide_v2_open") as decide:
                    pending = ({}, future)
                    decide_v2_before_back(pending, {}, "xml", "actor", "pkg", budget, lambda: True)
                    self.assertAlmostEqual(clock, expected_wait)
                    self.assertEqual(decide.call_count, int(consumed))
                    if consumed:
                        self.assertEqual(decide.call_args.args[0], pending)
                        self.assertAlmostEqual(decide.call_args.args[5], clock + 0.002)
                    else:
                        if not future.done():
                            future.set_result({})  # Response after the caller's first Back.
                        decide.assert_not_called()

    def test_before_back_discards_result_when_visit_is_invalidated(self):
        for cause in ("stop", "lease_lost", "surface_replaced", "generation_changed"):
            with self.subTest(cause=cause):
                future = Future()
                guards = Mock(side_effect=[True, False])

                def invalidate(*args, **kwargs):
                    future.set_result({})

                with patch("ai_comment_premium.wait", side_effect=invalidate), \
                     patch("ai_comment_premium.decide_v2_open") as decide:
                    self.assertEqual(decide_v2_before_back(({}, future), {}, "xml", "actor", "pkg",
                                                           time.monotonic() + 1, guards),
                                     "hold_execution_unverified")
                    decide.assert_not_called()

    def test_before_back_without_admission_does_not_wait(self):
        guard, sender = Mock(), Mock()
        with patch("ai_comment_premium.wait") as wait:
            for pending in (None, ({}, None)):
                self.assertIsNone(decide_v2_before_back(pending, {}, "xml", "actor", "pkg",
                                                        time.monotonic() + 1, guard, sender))
        guard.assert_not_called()
        wait.assert_not_called()
        sender.assert_not_called()

    def test_both_producers_and_strict_durable_identity(self):
        account, run, request, session, target = (str(uuid4()) for _ in range(5))
        args = dict(account_id=account, run_id=run, request_id=request,
                    business_session_id=session, attempt_id=1, worker_sha="a"*40)
        immutable = create_mainline_business_session_binding(**args)
        early, reason = build_mainline_ordering_v2_binding(immutable.to_dict(), **args)
        self.assertEqual(reason, "v2_mainline_binding_valid")
        self.assertEqual(early.lease_id, "mainline:"+run)
        candidate = "synthetic_candidate"
        visual = "xml_list:"+candidate
        observation_scope = dict(account_id=early.account_id, request_id=early.request_id,
                                 run_id=early.run_id, business_session_id=early.business_session_id,
                                 attempt_id=early.attempt_id, worker_sha=early.actual_worker_sha,
                                 control_id=early.control_id, action_id=visual,
                                 candidate_username=candidate, source_target_id=target)
        late = build_candidate_stage_binding(immutable.to_dict(), action_id=visual,
                                            candidate_username=candidate, source_target_id=target)
        self.assertEqual((early.control_id, late["control_id"]), (run, run))
        action = deterministic_action_id(account, run, candidate)
        follow = dict(args, source_target_id=target, candidate_username=candidate,
                      action_id=action, idempotency_key=action, action_type="follow",
                      receipt_schema=MUTATION_INTENT_SCHEMA)
        post = "b"*64
        observed = dict(scope=observation_scope, post=post)
        like = dict(ai_comment_observed_post=post, fresh_like_verified=True, real_tap_sent=True,
                    like_action_state="LIKE_ACTION_PERFORMED_NOW", liked_count=1)
        self.assertEqual(post_first_work(late, follow, observed, like)["action_id"], action)
        self.assertEqual(fallback_work(late, follow)["action_id"], action)
        for name in ("request_id", "run_id", "attempt_id", "candidate_username", "source_target_id", "idempotency_key"):
            with self.subTest(fallback=name):
                self.assertIsNone(fallback_work(late, dict(follow, **{name:"other"})))
        for field in _STAGE_FIELDS:
            with self.subTest(field=field):
                self.assertIsNone(post_first_work(late, follow, dict(observed, scope={**observation_scope, field: "other"}), like))
        self.assertIsNone(post_first_work({**late, "control_id": "mainline:"+run}, follow, observed, like))
        self.assertIsNone(post_first_work(late, follow, dict(observed, scope={**observation_scope,"control_id":"mainline:"+run}), like))

    def test_late_or_crossed_read_cannot_send_or_block_the_first_back(self):
        scope = {key: str(uuid4()) for key in ("account", "request", "run", "ct", "action", "visit")}
        seen = {"reason": "skip_like_ack_unavailable", "open": {"context":"attributed", "signal":"fr"}}
        send = Mock(side_effect=AssertionError("unexpected sender"))
        pending = Mock(spec=Future)
        pending.done.return_value = False
        decide_v2_open((scope,pending), seen, "", "actor", "pkg", time.monotonic()+1, send)
        pending.result.assert_not_called()
        for result in ({"claim":dict(scope, visit="other")}, {"claim":scope,"event":str(uuid4()),
                       "preview":dict(scope,like_event_id=str(uuid4()),quota_reached=True)}):
            completed = Future()
            completed.set_result(result)
            decide_v2_open((scope,completed), seen, "", "actor", "pkg", time.monotonic()+1, send)
        self.assertEqual(seen["reason"], "skip_like_ack_unavailable")
        self.assertEqual(seen["open"]["signal"], "fr")
        send.assert_not_called()

    def test_open_admission_uses_exact_parent_receipt_and_allows_preview_without_media_reference(self):
        account, run, request, session, target, root = (str(uuid4()) for _ in range(6))
        candidate = "synthetic_candidate"
        action = deterministic_action_id(account, run, candidate)
        stable, nonce, visual = "a" * 64, "b" * 32, "xml_list:synthetic_candidate"
        scope = dict(account_id=account, run_id=run, request_id=request, business_session_id=session,
                     attempt_id=1, source_target_id=target, action_id=visual, worker_sha="c" * 40)
        visit = dict(account=account, run=run, request=request, session=session, attempt=1, ct=target,
                     package="com.instagram.android", action=action, visual=sha256(visual.encode()).hexdigest(),
                     visit=sha256(f"{stable}|{nonce}".encode()).hexdigest(), stable=stable, root=root, version=446)
        viewer = dict(ai_comment_intent_nonce=nonce, navigation_generation="ui:6", proof_hash="d" * 64)
        proof = dict(post=viewer["proof_hash"], generation="ui:6", stable=stable, ct=target,
                     root=root, worker=scope["worker_sha"], visual=visual, method="roi")
        observation = dict(proof=proof, observed_at="2026-12-08T16:00:00+00:00")
        seen = dict(scope=scope, post="e" * 64, reason="skip_like_ack_unavailable",
                    open={"context": "attributed", "signal": "fr"})
        pre = dict(already_liked=False, semantic_like_state="like")
        verified = dict(liked_verified=True, verification_method="roi")
        rpc = Mock()
        future = Future()

        def immediate(job):
            job()
            return future

        with patch("ai_comment_physical.post_reference", return_value=None), \
             patch("ai_comment_physical.submit_io", side_effect=immediate), \
             patch("supabase_client.call_rpc_once", rpc):
            for change in ({"generation": "ui:7"}, {"post": "f" * 64}, {"root": session}, {"stable": "f" * 64}):
                wrong = dict(observation, proof=dict(proof, **change))
                self.assertIsNone(begin_v2_like_read(visit, seen, "xml", candidate, visit["package"], pre,
                                                    verified, "worker", observation=wrong, viewer=viewer))
            self.assertIsNone(begin_v2_like_read(visit, seen, "xml", candidate, visit["package"], pre,
                                                verified, "worker", observation=None, viewer=viewer))
            rpc.assert_not_called()
            pending = begin_v2_like_read(visit, seen, "xml", candidate, visit["package"], pre, verified,
                                         "worker", observation=observation, viewer=viewer)
        claim = dict(visit, post=None)
        rpc.assert_called_once_with("ai_comment_parent_like_v2",
                                    {"p_worker": "worker", "p_claim": claim, "p_observation": observation},
                                    timeout_seconds=1)
        self.assertEqual(pending, (claim, future))
        event = str(uuid4())
        preview = {key: visit[key] for key in ("account", "request", "run", "ct", "action")}
        from tests.test_ai_comment_premium import FR
        preview.update(like_event_id=event, like_stage_key=stage_key(action), revision=1, client=str(uuid4()),
                       company=str(uuid4()), entries=[FR], used=[], publication_versions=[446])
        future.set_result(dict(claim=claim, event=event, preview=preview, proof_source="follow60_parent_journal"))
        sender = Mock()
        with patch("ai_comment_premium.caption_from_verified_view", side_effect=AssertionError("unexpected reread")):
            self.assertIsNone(decide_v2_open(pending, seen, "xml", candidate, visit["package"], time.monotonic()+1,
                                            sender, caption="Le sol du jardin #paillage_organique"))
        self.assertEqual(seen["reason"], "selected_preview")
        self.assertEqual(seen["open"]["signal"], "fr")
        sender.assert_not_called()
