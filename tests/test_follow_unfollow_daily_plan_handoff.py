from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import unfollow_session_orchestrator as unfollow
from unfollow_daily_plan import checkpoint_daily_plan, prepare_authoritative_daily_plan


ACCOUNT_ID = "00000000-0000-4000-8000-000000000001"
BUSINESS_DATE = "2026-08-10"


def _settings(*, after_days: int = 3) -> SimpleNamespace:
    return SimpleNamespace(
        enabled=True,
        unfollow_only=False,
        do_unfollow_first=False,
        after_days=after_days,
        mode="unfollow",
        sort_mode="default",
        session_limit=120,
        day_limit=120,
        runtime_cap_mode="prod_normal",
        runtime_safety_cap=None,
        package_default_snapshot={"package": "pro"},
    )


def _candidates() -> list[dict[str, str]]:
    return [
        {"username": "candidate_one", "username_normalized": "candidate_one"},
        {"username": "candidate_two", "username_normalized": "candidate_two"},
    ]


class FollowUnfollowDailyPlanHandoffTests(unittest.TestCase):
    def _run_until_identity_guard(
        self,
        *,
        resume_checkpoint: dict | None = None,
        after_days: int = 3,
        h3_device=None,
    ) -> tuple[int, dict]:
        captured: dict = {}
        real_prepare = prepare_authoritative_daily_plan

        def capture_prepare(**kwargs):
            captured.update(kwargs)
            result = real_prepare(**kwargs)
            captured["result"] = result
            return result

        identity_failure = SimpleNamespace(
            ok=False,
            actual_logged_in_username=None,
            failure_reason="test_stop_after_plan_resolution",
            verification_method="test",
            meta={},
        )
        def capture_candidates(_account_id, *, settings, **_kwargs):
            captured["planning_after_days"] = settings.after_days
            return {
                "candidates": _candidates(),
                "candidates_count": 2,
                "diagnostic_eligible_candidates_at_start": _candidates(),
            }

        with (
            patch.object(
                unfollow,
                "load_unfollow_settings",
                return_value=_settings(after_days=after_days),
            ),
            patch.object(unfollow.supabase_client, "count_successful_unfollows_today", return_value=0),
            patch.object(
                unfollow.supabase_client,
                "sast_business_day_window",
                return_value=(BUSINESS_DATE, "start", "end"),
            ),
            patch.object(
                unfollow.account_protection_lists,
                "unfollow_whitelist_for_run",
                return_value=set(),
            ),
            patch.object(
                unfollow,
                "plan_unfollow_targets",
                side_effect=capture_candidates,
            ),
            patch.object(unfollow, "prepare_authoritative_daily_plan", side_effect=capture_prepare),
            patch.object(
                unfollow,
                "verify_active_instagram_account_matches_expected",
                return_value=identity_failure,
            ),
        ):
            if h3_device is not None:
                import account_session_orchestrator as orchestration
                import own_profile_navigation as nav
                with (
                    patch.object(orchestration, "_resolve_follow_to_unfollow_runtime_cap",return_value={"runtime_cap":120}),
                    patch.object(orchestration, "press_home"), patch.object(orchestration, "app_start"),
                    patch.object(orchestration, "verify_app_foreground",return_value=True),
                    patch.object(nav, "verify_app_foreground",return_value=True),
                    patch.object(nav, "detect_followers_list_screen", return_value={"is_followers_list":False}),
                    patch.object(nav, "_followers_profile_tabs_visible", return_value=False),
                    patch.object(nav, "_header_has_follow_others_cta", return_value=False),
                    patch.object(nav, "verify_profile", return_value=False),
                    patch.object(orchestration.config, "INSTAGRAM_PACKAGE","com.instagram.android"),
                    patch.object(nav.time, "sleep"),
                ):
                    verdict = orchestration._run_follow_to_unfollow_real(h3_device, account_id=ACCOUNT_ID,
                        account_username="expected", run_id="follow-handoff-run", follow_total_ms=100,
                        follow_exit_code=0, diagnostic={"has_pending_unfollow":True,"unfollow_enabled":True,
                        "unfollow_mode":"unfollow","pending_unfollow_count":2,"handoff_would_run":True},
                        business_session_id="business-session-one", quota_remaining_hint=120)
                return verdict,captured
            exit_code = unfollow.run_unfollow_session(
                object(),
                account_id=ACCOUNT_ID,
                account_username="account_one",
                run_id="follow-handoff-run",
                business_session_id="business-session-one",
                dry_probe_only=True,
                real_action_enabled_override=True,
                real_action_max_override=120,
                resume_checkpoint=resume_checkpoint,
                quota_remaining_hint=120,
            )
        return exit_code, captured

    def test_real_h3_surface_continues_into_existing_unfollow_plan(self):
        from tests.test_own_profile_navigation import H3BottomTabTests, OwnProfileBoundedObservationTests
        fixture = H3BottomTabTests()
        for intermediate in ([], [OwnProfileBoundedObservationTests.LOADING]):
            device = fixture.device("<hierarchy>"+fixture.bar+"</hierarchy>", *intermediate, fixture.ready, fixture.ready)
            verdict, captured = self._run_until_identity_guard(h3_device=device)
            self.assertTrue(verdict["surface_prep_ok"], verdict.get("skip_reason"))
            self.assertIn("result",captured)
            self.assertEqual(device.click.call_count,1)
        device = fixture.device("<hierarchy>"+fixture.content+"</hierarchy>")
        verdict, captured = self._run_until_identity_guard(h3_device=device)
        self.assertFalse(verdict["surface_prep_ok"])
        self.assertNotIn("result",captured)
        device.click.assert_not_called()

    def test_normal_handoff_creates_daily_plan_v1_with_canonical_session_cap(self) -> None:
        exit_code, captured = self._run_until_identity_guard()

        self.assertEqual(exit_code, 1)
        self.assertEqual(captured["daily_quota_target"], 120)
        self.assertEqual(captured["session_quota_target"], 120)
        self.assertEqual(captured["business_date_sast"], BUSINESS_DATE)
        self.assertFalse(captured["result"]["resume_reused"])
        self.assertEqual(captured["result"]["daily_plan"]["schema"], "UNFOLLOW_DAILY_PLAN_V1")

    def test_resume_reuses_daily_plan_v1_without_run_or_attempt_scoping(self) -> None:
        first = prepare_authoritative_daily_plan(
            account_id=ACCOUNT_ID,
            business_date_sast=BUSINESS_DATE,
            package_contract_version=unfollow.unfollow_daily_plan_contract_version(_settings()),
            daily_quota_target=120,
            session_quota_target=120,
            current_unfollow_after_days=3,
            current_eligible_candidates=_candidates(),
            created_at="2026-08-10T16:00:00+00:00",
        )
        checkpoint = checkpoint_daily_plan(
            first["daily_plan"],
            {"remaining_usernames": ["candidate_two"]},
        )

        exit_code, captured = self._run_until_identity_guard(resume_checkpoint=checkpoint)

        self.assertEqual(exit_code, 1)
        self.assertTrue(captured["result"]["resume_reused"])
        self.assertEqual(
            captured["result"]["daily_plan"]["plan_id"],
            first["daily_plan"]["plan_id"],
        )
        self.assertEqual(
            [row["username_normalized"] for row in captured["result"]["candidates"]],
            ["candidate_two"],
        )

    def test_same_day_resume_uses_frozen_after_days_for_candidate_planning(self) -> None:
        first = prepare_authoritative_daily_plan(
            account_id=ACCOUNT_ID,
            business_date_sast=BUSINESS_DATE,
            package_contract_version=unfollow.unfollow_daily_plan_contract_version(_settings()),
            daily_quota_target=120,
            session_quota_target=120,
            current_unfollow_after_days=3,
            current_eligible_candidates=_candidates(),
        )
        checkpoint = checkpoint_daily_plan(
            first["daily_plan"],
            {"remaining_usernames": ["candidate_two"]},
        )

        exit_code, captured = self._run_until_identity_guard(
            resume_checkpoint=checkpoint,
            after_days=10,
        )

        self.assertEqual(exit_code, 1)
        self.assertEqual(captured["planning_after_days"], 3)
        self.assertEqual(captured["current_unfollow_after_days"], 10)
        self.assertTrue(captured["result"]["resume_reused"])
        self.assertEqual(captured["result"]["daily_plan"]["plan_id"], first["daily_plan"]["plan_id"])


if __name__ == "__main__":
    unittest.main()
