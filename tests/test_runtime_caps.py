from __future__ import annotations

import types
import unittest
from unittest.mock import patch

import supabase_client
from unfollow_session_orchestrator import _effective_real_action_max_per_run
from runtime_caps import (
    resolve_follow_runtime_limits,
    resolve_unfollow_runtime_cap,
    resolve_welcome_send_limits,
)


class RuntimeCapsTest(unittest.TestCase):
    def test_welcome_hard_cap_one_wins_over_db_ten(self) -> None:
        cfg = types.SimpleNamespace(WELCOME_SESSION_SEND_MAX_JOBS=1)
        out = resolve_welcome_send_limits(
            db_welcome_per_session_limit=10,
            welcome_day_remaining_today=50,
            total_dm_day_remaining_today=50,
            config_module=cfg,
            environ={"WELCOME_SESSION_SEND_MAX_JOBS": "1"},
        )

        self.assertEqual(out["effective_welcome_send_max"], 1)
        self.assertTrue(out["hard_cap_present"])
        self.assertEqual(out["hard_cap_label"], "env:WELCOME_SESSION_SEND_MAX_JOBS")

    def test_welcome_default_cap_preserves_existing_behavior(self) -> None:
        cfg = types.SimpleNamespace(WELCOME_SESSION_SEND_MAX_JOBS=3)
        out = resolve_welcome_send_limits(
            db_welcome_per_session_limit=10,
            welcome_day_remaining_today=50,
            total_dm_day_remaining_today=50,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_welcome_send_max"], 3)
        self.assertFalse(out["hard_cap_present"])

    def test_follow_env_caps_resolve_to_one(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=1,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=1,
        )
        out = resolve_follow_runtime_limits(
            config_module=cfg,
            environ={
                "FOLLOW_MAX_PER_RUN": "1",
                "FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN": "1",
            },
        )

        self.assertEqual(out["effective_follow_max"], 1)
        self.assertEqual(out["effective_iterations_max"], 1)
        self.assertTrue(out["env_follow_cap_present"])
        self.assertTrue(out["env_iterations_cap_present"])

    def test_follow_defaults_preserve_existing_behavior(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        out = resolve_follow_runtime_limits(config_module=cfg, environ={})

        self.assertEqual(out["effective_follow_max"], 2)
        self.assertEqual(out["effective_iterations_max"], 5)
        self.assertFalse(out["env_follow_cap_present"])
        self.assertFalse(out["env_iterations_cap_present"])

    def test_follow_db_caps_are_not_limited_by_code_defaults(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=12,
            db_max_follow_per_run=10,
            follow_day_remaining_today=10,
            package_follow_day_cap=80,
            warmup_follow_day_cap=None,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 10)
        self.assertEqual(out["effective_iterations_max"], 10)
        self.assertFalse(out["follow_code_cap_applied"])
        self.assertFalse(out["iterations_code_cap_applied"])

    def test_follow_caps_growth_with_bmb_remaining_quota_case(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        follows_today_before_run = 4
        max_actions_per_day = 12
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=12,
            db_max_follow_per_run=10,
            follow_day_remaining_today=max_actions_per_day - follows_today_before_run,
            package_follow_day_cap=80,
            warmup_follow_day_cap=80,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 8)
        self.assertEqual(out["effective_iterations_max"], 8)
        self.assertFalse(out["follow_code_cap_applied"])

    def test_follow_canonical_session_cap_wins_over_legacy(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=20,
            db_max_follow_per_run=10,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=20,
            warmup_follow_day_cap=120,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 20)
        self.assertFalse(out["legacy_fallback_used"])

    def test_follow_saved_account_session_cap_25_reaches_worker_resolver(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=25,
            db_max_follow_per_run=10,
            account_follow_day_cap=120,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=120,
            warmup_follow_day_cap=120,
            environ={},
        )

        self.assertEqual(out["account_follow_session_cap"], 25)
        self.assertEqual(out["effective_follow_session_cap"], 25)
        self.assertFalse(out["legacy_fallback_used"])

    def test_follow_legacy_session_cap_is_fallback_when_canonical_missing(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=None,
            db_max_follow_per_run=10,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=20,
            warmup_follow_day_cap=120,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 10)
        self.assertTrue(out["legacy_fallback_used"])

    def test_follow_invalid_canonical_session_cap_uses_legacy_fallback(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit="invalid",
            db_max_follow_per_run=10,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=20,
            warmup_follow_day_cap=120,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 10)
        self.assertTrue(out["legacy_fallback_used"])

    def test_follow_package_session_cap_can_limit_canonical_account_cap(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=20,
            db_max_follow_per_run=10,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=15,
            warmup_follow_day_cap=120,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 15)
        self.assertEqual(out["limiting_source"], "package_session_cap")

    def test_follow_remaining_day_can_limit_session(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=20,
            account_follow_day_cap=120,
            follow_day_remaining_today=7,
            package_follow_day_cap=120,
            package_follow_session_cap=20,
            warmup_follow_day_cap=120,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 7)
        self.assertEqual(out["effective_follow_day_cap"], 120)
        self.assertEqual(out["remaining_effective_day_quota"], 7)

    def test_follow_warmup_day_one_limits_session(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=20,
            follow_day_remaining_today=120,
            package_follow_day_cap=120,
            package_follow_session_cap=20,
            warmup_follow_day_cap=10,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 10)

    def test_follow_warmup_sequence_respects_configured_account_cap(self) -> None:
        for warmup_cap, expected in ((10, 10), (20, 20), (40, 40), (80, 50)):
            with self.subTest(warmup_cap=warmup_cap):
                out = resolve_follow_runtime_limits(
                    db_follow_per_session_limit=50,
                    db_max_follow_per_run=10,
                    account_follow_day_cap=120,
                    follow_day_remaining_today=120,
                    package_follow_day_cap=80,
                    package_follow_session_cap=80,
                    warmup_follow_day_cap=warmup_cap,
                    environ={},
                )

                self.assertEqual(out["account_follow_session_cap"], 50)
                self.assertEqual(out["effective_follow_max"], expected)

    def test_follow_day_four_package_cap_limits_higher_account_cap(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=120,
            account_follow_day_cap=120,
            follow_day_remaining_today=120,
            package_follow_day_cap=80,
            package_follow_session_cap=80,
            warmup_follow_day_cap=80,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 80)

    def test_follow_multi_package_matrix_respects_maxima_and_warmup(self) -> None:
        packages = (
            ("growth", 80),
            ("pro", 120),
            ("premium", 120),
            ("internal_test", 20),
        )
        for package_code, package_cap in packages:
            for warmup_cap in (10, 20, 40, package_cap):
                with self.subTest(package_code=package_code, warmup_cap=warmup_cap):
                    configured = min(50, package_cap)
                    out = resolve_follow_runtime_limits(
                        db_follow_per_session_limit=configured,
                        account_follow_day_cap=configured,
                        follow_day_remaining_today=configured,
                        package_follow_day_cap=package_cap,
                        package_follow_session_cap=package_cap,
                        warmup_follow_day_cap=warmup_cap,
                        environ={},
                    )
                    self.assertEqual(out["effective_follow_max"], min(configured, warmup_cap))

    def test_follow_lower_account_override_wins_below_warmup(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=9,
            account_follow_day_cap=9,
            follow_day_remaining_today=9,
            package_follow_day_cap=80,
            package_follow_session_cap=80,
            warmup_follow_day_cap=10,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 9)

    def test_follow_requested_above_warmup_never_exceeds_warmup(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=11,
            account_follow_day_cap=80,
            follow_day_remaining_today=80,
            package_follow_day_cap=80,
            package_follow_session_cap=80,
            warmup_follow_day_cap=10,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 10)

    def test_follow_ops_hard_caps_are_final_worker_limits(self) -> None:
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=80,
            account_follow_day_cap=80,
            follow_day_remaining_today=80,
            package_follow_day_cap=80,
            package_follow_session_cap=80,
            warmup_follow_day_cap=80,
            ops_hard_day_cap=30,
            ops_hard_session_cap=12,
            environ={},
        )

        self.assertEqual(out["effective_follow_day_cap"], 30)
        self.assertEqual(out["effective_follow_max"], 12)
        self.assertEqual(out["limiting_source"], "ops_hard_session_cap")

    def test_follow_env_cap_can_intentionally_limit_db_caps(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=2,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=5,
        )
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=12,
            follow_day_remaining_today=10,
            package_follow_day_cap=80,
            config_module=cfg,
            environ={"FOLLOW_MAX_PER_RUN": "2"},
        )

        self.assertEqual(out["effective_follow_max"], 2)
        self.assertTrue(out["follow_code_cap_applied"])

    def test_follow_uses_minimum_of_db_package_warmup_and_remaining(self) -> None:
        cfg = types.SimpleNamespace(
            FOLLOW_MAX_PER_RUN=120,
            FOLLOWERS_LIST_MAX_ITERATIONS_PER_RUN=120,
        )
        out = resolve_follow_runtime_limits(
            db_follow_per_session_limit=120,
            follow_day_remaining_today=90,
            package_follow_day_cap=120,
            warmup_follow_day_cap=40,
            config_module=cfg,
            environ={},
        )

        self.assertEqual(out["effective_follow_max"], 40)
        self.assertEqual(
            out["source"],
            "day=min(configured_day,package_day,warmup,ops_hard_day);session=min(configured_session,package_session,warmup,ops_hard_session,remaining_effective_day_quota)",
        )

    def test_follow_daily_counter_uses_verified_events_and_sast_boundary(self) -> None:
        captured: dict[str, object] = {}

        def fake_request(method: str, table: str, *, query: dict[str, str], prefer_resolution: str):
            self.assertEqual(prefer_resolution, "count=exact")
            captured.update({"method": method, "table": table, "query": query})
            return [{"id": "event-1", "account_id": "account-a", "run_id": "run",
                     "event_at": query["event_at"][4:], "username": "profile",
                     "event_type": "follow_verified", "event_status": "success"}]

        with patch.object(supabase_client, "_request_json", side_effect=fake_request):
            count = supabase_client.count_successful_follows_today("account-a")

        self.assertEqual(count, 1)
        self.assertEqual(captured["table"], "ig_interaction_events")
        query = captured["query"]
        self.assertIsInstance(query, dict)
        assert isinstance(query, dict)
        self.assertEqual(query["interaction_type"], "eq.follow")
        self.assertEqual(query["interaction_status"], "eq.success")
        self.assertEqual(
            query["event_type"],
            "in.(follow_verified,follow_verified_persisted_v1)",
        )
        self.assertEqual(query["run_id"], "not.is.null")
        self.assertIn("T22:00:00+00:00", query["event_at"])

    def test_follow_runtime_inputs_fall_back_to_package_defaults(self) -> None:
        summary = {
            "account_id": "account-a", "commercial_package_code": "growth", "warmup_status": "warming_up",
            "package_defaults": {"follow_day": 50, "follow_session": 25},
            "package_caps": {"follow_day": 80, "follow_session": 80},
            "effective_caps_preview": {"follow_day": 10, "warmup_follow_day_cap": 10,
                                       "warmup_applied": True, "warmup_enabled": True, "follow_session": 10},
            "warmup_day": 1,
        }
        with patch.object(supabase_client, "_request_json", return_value=[]):
            with patch.object(supabase_client, "get_account_package_summary", return_value=summary):
                with patch.object(supabase_client, "count_successful_follows_today", return_value=0):
                    out = supabase_client.get_follow_runtime_cap_inputs("account-a")

        self.assertEqual(out["db_follow_per_session_limit"], 25)
        self.assertEqual(out["max_actions_per_day_from_db"], 50)
        self.assertEqual(out["package_follow_day_cap"], 80)
        self.assertEqual(out["package_follow_session_cap"], 80)
        self.assertEqual(out["follow_day_remaining_today"], 10)

    def test_unfollow_prod_normal_uses_db_session_not_env_mini_cap(self) -> None:
        out = resolve_unfollow_runtime_cap(
            db_unfollow_per_session_limit=120,
            runtime_cap_mode="prod_normal",
            runtime_safety_cap=None,
            env_real_action_max_per_run=1,
        )

        self.assertEqual(out["runtime_cap"], 120)
        self.assertEqual(out["runtime_cap_mode"], "prod_normal")
        self.assertEqual(out["runtime_cap_source"], "supabase_domain_caps")
        self.assertFalse(out["limited_by_runtime_cap"])

    def test_unfollow_mini_run_can_intentionally_lower_to_one(self) -> None:
        out = resolve_unfollow_runtime_cap(
            db_unfollow_per_session_limit=120,
            runtime_cap_mode="mini_run",
            runtime_safety_cap=1,
            env_real_action_max_per_run=120,
        )

        self.assertEqual(out["runtime_cap"], 1)
        self.assertEqual(out["runtime_cap_mode"], "mini_run")
        self.assertTrue(out["limited_by_runtime_cap"])

    def test_unfollow_effective_cap_ignores_env_mini_cap_in_prod_normal(self) -> None:
        settings = types.SimpleNamespace(
            session_limit=50,
            runtime_cap_mode="prod_normal",
            runtime_safety_cap=None,
        )

        out = _effective_real_action_max_per_run(
            settings,
            env_hard_cap=1,
            day_remaining=200,
        )

        self.assertEqual(out, 50)


class ManagedFollowTest(unittest.TestCase):
    def resolve(self, *, cap=50, used=17, session=50, current=0, remaining=33, ops=20):
        return resolve_follow_runtime_limits(
            managed_account=True, follows_done_today=used, session_consumed=current,
            db_follow_per_session_limit=session, managed_session_ceiling=session,
            account_follow_day_cap=120, package_follow_day_cap=120, package_follow_session_cap=120,
            warmup_follow_day_cap=cap, follow_day_remaining_today=remaining,
            ops_hard_day_cap=ops, environ={})

    def test_reconcile_independent_remainders(self):
        self.assertEqual(self.resolve()["effective_follow_max"], 3)
        self.assertEqual(self.resolve(remaining=2)["effective_follow_max"], 2)
        self.assertEqual(self.resolve(current=14, session=15)["effective_follow_max"], 1)
        self.assertEqual(self.resolve(used=27, cap=30, remaining=3, ops=0)["effective_follow_max"], 3)
        for kwargs in (dict(used=20),dict(used=25),dict(session=0),dict(used=None),
                       dict(used=True),dict(remaining=None),dict(remaining=0),dict(current=50)):
            self.assertEqual(self.resolve(**kwargs)["effective_iterations_max"], 0)
        self.assertEqual(resolve_follow_runtime_limits(managed_account=True,environ={})["effective_follow_max"],0)

    def test_all_days_and_session_boundaries(self):
        for cap in (10,20,30,40,50,50,120,120):
            for ops in (0,20,63):
                for used in range(125):
                    for current in (0, 7, 50):
                        result=self.resolve(cap=cap,used=used,current=current,remaining=max(0,cap-used),ops=ops)
                        self.assertEqual(result["effective_follow_max"],max(0,min(min(cap,50)-current,min(cap,ops or cap)-used)))

    def test_reject_missing_stale_malformed_cross_tenant_and_divergent_inputs(self):
        day=supabase_client.sast_business_day_window()[0]
        preview=dict(warmup_policy_version=2, warmup_enabled=True, warmup_applied=True,
                     warmup_schedule=[10,20,30,40,50,50,120], warmup_follow_day_cap=30, follow_day=30,
                     follow_session=30, follow_business_day=day, follow_verified_today=29)
        summary=dict(account_id="a",commercial_package_code="pro",warmup_day=3,warmup_status="warming_up",
                     package_caps=dict(follow_day=120,follow_session=120), effective_caps_preview=preview)
        with patch.object(supabase_client,"_request_json",return_value=[dict(account_id="a",follow_limit=120,max_actions_per_day=120)]), \
                patch.object(supabase_client,"count_successful_follows_today",return_value=29), \
                patch.object(supabase_client,"get_account_package_summary",return_value=summary) as get:
            self.assertEqual(supabase_client.get_follow_runtime_cap_inputs("a")["follow_day_remaining_today"],1)
            for bad in [None,{},dict(summary,account_id="b"),dict(summary,commercial_package_code="outreach_standalone"),
                        *[dict(summary,effective_caps_preview=dict(preview,**values)) for values in
                          (dict(follow_day=None),dict(follow_verified_today=28),dict(follow_business_day="2020-01-01"),
                           dict(follow_session="bad"),dict(warmup_policy_version=3),dict(warmup_schedule=[]),
                           dict(warmup_policy_version=1),dict(warmup_schedule=[None,20,30,40,50,50,120]))]]:
                get.return_value=bad
                with self.assertRaises(ValueError):supabase_client.get_follow_runtime_cap_inputs("a")

    def test_s03_proof_order_idempotence_distinct_actions_and_cold_resume(self):
        from datetime import timedelta
        day, start, end = supabase_client.sast_business_day_window()
        proof = dict(account_id="A", run_id="R", username="@Case_1", id="live", event_status="success",
                     event_type="follow_verified", event_at=start.isoformat())
        deferred = dict(proof, id="stored", username="case_1", request_id="one",
                        event_type="follow_verified_persisted_v1",
                        event_at=start.astimezone(supabase_client.BUSINESS_TIMEZONE).isoformat())
        summary = dict(account_id="A", commercial_package_code="pro", warmup_day=1, warmup_status="warming_up",
                       package_caps=dict(follow_day=120, follow_session=120),
                       package_defaults=dict(follow_day=120, follow_session=120),
                       effective_caps_preview=dict(warmup_schedule=[10,20,30,40,50,50,120],
                         warmup_policy_version=2, warmup_enabled=True, warmup_applied=True,
                         warmup_follow_day_cap=10, follow_day=10, follow_session=10,
                         follow_business_day=day, follow_verified_today=1))
        for rows in ([proof], [deferred], [proof,deferred], [deferred,proof],
                     [dict(proof,id=str(index)) for index in range(30)]+[deferred]):
            with patch.object(supabase_client, "_request_json", side_effect=[[],rows]) as fetch, \
                 patch.object(supabase_client, "get_account_package_summary", return_value=summary):
                inputs = supabase_client.get_follow_runtime_cap_inputs("A")
                self.assertEqual(fetch.call_count,2)
                self.assertEqual(inputs["follow_day_remaining_today"],9)
                self.assertEqual(inputs["follows_done_today"],1)
        for other in (dict(proof, username="second", id="two"),dict(proof,run_id="R2",id="two")):
            with patch.object(supabase_client,"_request_json",return_value=[proof,other]):
                self.assertEqual(supabase_client.count_successful_follows_today("A"),2)
        for bad in (dict(deferred,account_id="B"),dict(deferred,username="@@"),dict(deferred,run_id=None),
                    dict(deferred,event_at=end.isoformat()),dict(deferred,event_at=None),
                    dict(deferred,event_at=(start+timedelta(microseconds=1)).isoformat()),
                    dict(deferred,id="live"),dict(deferred,event_status="failed"),
                    dict(deferred,request_id="two"),dict(deferred,event_type="follow_requested")):
            with patch.object(supabase_client,"_request_json",return_value=[dict(proof,request_id="one"),bad]):
                with self.assertRaises(ValueError):
                    supabase_client.count_successful_follows_today("A")
        with patch.object(supabase_client,"_request_json",return_value=[proof]), \
             patch.object(supabase_client,"sast_business_day_window",side_effect=[(day,start,end),("other",start,end)]):
            with self.assertRaises(ValueError):
                supabase_client.count_successful_follows_today("A")

    def test_s03_page_integrity_before_folding_and_stale_snapshot(self):
        import io,json
        day, start, _ = supabase_client.sast_business_day_window()
        proof=dict(account_id="a",run_id="r",username="same",event_type="follow_verified",
                   event_status="success",event_at=start.isoformat())
        with patch.object(supabase_client,"_base_url",return_value="https://fixture.invalid"), \
             patch.object(supabase_client,"_service_key",return_value="fixture"), \
             patch.object(supabase_client.request,"urlopen") as open_page:
            for size in (2,999,1000):
                response=io.BytesIO(json.dumps([dict(proof,id=str(i)) for i in range(size)]).encode())
                response.headers={"Content-Range":f"0-{size-1}/{size}"}
                open_page.return_value=response
                if size<1000:
                    self.assertEqual(supabase_client.count_successful_follows_today("a"),1)
                else:
                    with self.assertRaises(ValueError):
                        supabase_client.count_successful_follows_today("a")

    def test_counter_exact_page_and_zero(self):
        import io
        with patch.object(supabase_client,"_base_url",return_value="https://fixture.invalid"), \
             patch.object(supabase_client,"_service_key",return_value="fixture"), \
             patch.object(supabase_client.request,"urlopen") as open_page:
            for content_range in ("*/0", "0-0/9", "", "*/1"):
                response=io.BytesIO(b"[]")
                response.headers={"Content-Range":content_range}
                open_page.return_value=response
                if content_range=="*/0":
                    self.assertEqual(supabase_client.count_successful_follows_today("a"),0)
                    self.assertIn("event_at.lt.",open_page.call_args.args[0].full_url)
                else:
                    with self.assertRaises(supabase_client.SupabaseRestError):
                        supabase_client.count_successful_follows_today("a")
        with patch.object(supabase_client,"_request_json",return_value=None):
            with self.assertRaises(ValueError):supabase_client.count_successful_follows_today("a")



class TransitionLimits(unittest.TestCase):
    @staticmethod
    def helpers():
        # Run actual decision expressions without importing navigation or device bindings.
        import ast
        from pathlib import Path
        import time
        tree = ast.parse((Path(__file__).resolve().parents[1] / "runner.py").read_bytes())
        names = {"_resolve_managed_follow_budget", "_x05_check"}
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        assert len(functions) == len(names)
        ns = dict(config=types.SimpleNamespace(), resolve_follow_runtime_limits=resolve_follow_runtime_limits,
                  supabase_client=supabase_client, time=time, _RUNTIME_FOLLOW_COUNT=0)
        exec(compile(ast.Module(body=functions, type_ignores=[]), "runner.py", "exec"), ns)
        return ns

    def test_existing_lower_bound_and_session_debits(self):
        ns = self.helpers()
        run = ns["_resolve_managed_follow_budget"]
        for cap, spent, consumed, expected in [
            (10, 1, 0, 9), (50, 0, 3, 47), (25, 0, 0, 25), (13, 0, 0, 13), (8, 2, 3, 5),
            (10, 10, 0, 0), (0, 0, 0, 0),
        ]:
            values = dict(follows_done_today=spent, follow_session_ceiling=cap,
                          db_follow_per_session_limit=120, db_max_follow_per_run=120,
                          max_actions_per_day_from_db=120, follow_day_remaining_today=max(0, cap-spent),
                          package_follow_day_cap=120, package_follow_session_cap=120,
                          warmup_follow_day_cap=cap)
            self.assertEqual(run(True, "a", values, consumed)["effective_follow_max"], expected)
        self.assertEqual(run(True, "a", {}, 0)["effective_follow_max"], 0)

    def test_reentry_and_count_after_entry_are_not_double_charged(self):
        ns = self.helpers()
        ns["_RUNTIME_FOLLOW_COUNT"] = 5
        check = ns["_x05_check"]
        identity = types.SimpleNamespace(request_id="q", run_id="r")
        inputs = {"follows_done_today":7,"follow_day_end_epoch":4102444800}
        with patch.object(supabase_client,"x05_follow_boundary",return_value="ok") as boundary:
            self.assertEqual(check(identity,"a",inputs,3,8),"ok")
            args = boundary.call_args.kwargs
            self.assertEqual((args["spent"],args["session_spent"],args["remaining"]),(9,5,3))
            for params in [(None,inputs,3,8),(identity,{},3,8),(identity,inputs,6,8),(identity,inputs,3,5),
                           (identity,dict(inputs,follow_day_end_epoch=0),3,8)]:
                self.assertIsNone(check(params[0],"a",*params[1:]))
            self.assertEqual(boundary.call_count,1)


if __name__ == "__main__":
    unittest.main()
