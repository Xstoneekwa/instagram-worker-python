"""Test both independent Mainline entry points at the actual Option B scope join."""
from unittest import TestCase
from uuid import uuid4

from ai_comment_premium import _STAGE_FIELDS, post_first_work
from follow60_business_session_binding_v1 import create_mainline_business_session_binding, build_candidate_stage_binding
from follow60_ordering_v2_behavioral_canary_v1 import build_mainline_ordering_v2_binding
from follow_persistence_intent import MUTATION_INTENT_SCHEMA
from follow_persistence_rpc import deterministic_action_id


class MainlinePostFirstJoinTests(TestCase):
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
        for field in _STAGE_FIELDS:
            with self.subTest(field=field):
                self.assertIsNone(post_first_work(late, follow, dict(observed, scope={**observation_scope, field: "other"}), like))
        self.assertIsNone(post_first_work({**late, "control_id": "mainline:"+run}, follow, observed, like))
        self.assertIsNone(post_first_work(late, follow, dict(observed, scope={**observation_scope,"control_id":"mainline:"+run}), like))
