from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import account_identity_guard as guard
import own_profile_navigation as navigation
import run_latency_observability_v1 as observation
import runner
import supabase_client


PACKAGE = "com.instagram.example"
USERNAME = "fixture.profile"


def own_profile(*, followers="12", description="12followers", following="3", posts="0"):
    return f"""<hierarchy>
      <node package="{PACKAGE}" resource-id="{PACKAGE}:id/action_bar_title" text="{USERNAME}"/>
      <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_tab" selected="true"/>
      <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_container">
        <node package="{PACKAGE}" resource-id="{PACKAGE}:id/button_container" content-desc="Edit profile" clickable="true"/>
        <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_followers_stacked_familiar" content-desc="{description}">
          <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_familiar_followers_value" text="{followers}"/>
        </node>
        <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_following_stacked_familiar">
          <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_familiar_following_value" text="{following}"/>
        </node>
        <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_post_count_front_familiar">
          <node package="{PACKAGE}" resource-id="{PACKAGE}:id/profile_header_familiar_post_count_value" text="{posts}"/>
        </node>
      </node>
    </hierarchy>"""


class NativeProfileSnapshotTests(unittest.TestCase):
    def test_partial_exact_zero_compact_and_conflicting_counts(self):
        for xml, counts in [
            (own_profile(), {"followers": 12, "following": 3, "posts": 0}),
            (own_profile(followers="1.2K", description="1.2K followers", following=""), {"posts": 0}),
            (own_profile(followers="1.2K", description="1\u202f234 followers", posts=""), {"followers": 1234, "following": 3}),
            (own_profile(description="13followers"), {"following": 3, "posts": 0}),
        ]:
            self.assertEqual(navigation.read_native_own_profile_counts(xml, package=PACKAGE, username=USERNAME), counts)

    def test_wrong_account_wrong_clone_and_372_third_party_are_refused(self):
        xml = own_profile()
        self.assertEqual(navigation.read_native_own_profile_counts(xml, package=PACKAGE, username="neighbor"), {})
        self.assertEqual(navigation.read_native_own_profile_counts(xml, package="com.instagram.other", username=USERNAME), {})
        self.assertEqual(navigation.read_native_own_profile_counts(xml.replace('selected="true"', 'selected="false"'),
                                                                  package=PACKAGE, username=USERNAME), {})
        fixture = Path(__file__).parent / "fixtures/welcome_jtm_physical_d4c3a70d/profile-jtm.xml"
        self.assertEqual(navigation.read_native_own_profile_counts(fixture.read_text(),
            package="com.instagram.androie", username="jtm.signature"), {})

    def test_passive_capture_never_repeats_a_dump_or_substitutes_failed_frames(self):
        reply = own_profile()
        device = Mock()
        device.dump_hierarchy.side_effect = [reply, TypeError("original device failure")]
        capture = observation.FinalHierarchyCapture(device, ui_epoch=lambda: 4)
        self.assertIs(capture.dump_hierarchy(compressed=False), reply)
        self.assertIs(capture.last.xml, reply)
        self.assertEqual(capture.last.ui_epoch, 4)
        with self.assertRaises(TypeError):
            capture.dump_hierarchy()
        self.assertEqual(device.dump_hierarchy.call_count, 2)
        self.assertIsNone(capture.last)

    def test_owner_guard_receives_the_same_frames_and_returns_the_same_verdict(self):
        preliminary = "<hierarchy/>"
        final = own_profile()
        nav = navigation.OwnProfileNavigationResult(
            outcome=navigation.OwnProfileNavigationOutcome.PROFILE_OPENED,
            clicked=True, hierarchy_xml=preliminary, ui_epoch=0,
        )
        results = []
        for enabled in (False, True):
            device = Mock()
            device.dump_hierarchy.side_effect = [final]
            with patch.object(guard, "_pre_classify_screen_before_profile_open", return_value=({}, None, preliminary)), \
                 patch.object(guard, "navigate_to_own_profile_from_bottom_nav", return_value=nav):
                arguments = {"expected_account_username": USERNAME, "expected_package_name": PACKAGE}
                if enabled:
                    result, capture = runner._verify_identity_with_native_profile_capture(
                        device, guard.verify_active_instagram_account_matches_expected, **arguments,
                    )
                    self.assertIs(capture.xml, final)
                else:
                    result = guard.verify_active_instagram_account_matches_expected(device, **arguments)
                results.append(result)
            device.dump_hierarchy.assert_called_once_with(compressed=False)
        self.assertTrue(results[0].ok)
        self.assertEqual(results[0], results[1])

    def test_queue_contains_only_counts_and_reuses_claimed_generation(self):
        binding = {"account_id": "account", "request_id": "request", "device_id": "device",
                   "app_instance_id": "instance", "run_id": "run", "package": PACKAGE, "username": USERNAME}
        context = SimpleNamespace(account_id="account", request_id="request", device_id="device",
                                  run_id="run", generation="2026-12-12T01:00:00Z")
        captured = observation.CapturedHierarchy(own_profile(following=""), 1797037500123456000, 0)
        with patch.object(runner, "_PENDING_NATIVE_PROFILE_SNAPSHOT", (captured, binding)), \
             patch("cooperative_business_stop.StopContext.from_env", return_value=context), \
             patch.object(runner, "_device_lock_token_for_initial_gate", return_value="lease"), \
             patch.object(runner, "_run_control_dispatcher_worker_id", return_value="worker"), \
             patch.object(runner.deferred_projection_outbox, "enqueue", return_value=1) as enqueue:
            runner._queue_native_profile_snapshot()
            runner._queue_native_profile_snapshot()
        enqueue.assert_called_once()
        record = enqueue.call_args.args[0][0]
        payload = record["payload"]["args"][0]
        self.assertEqual(record["kind"], "supabase_step")
        self.assertEqual(record["payload"]["fn_name"], "record_native_social_profile_snapshot_v1")
        self.assertEqual(payload["p_lease_id"], "lease")
        self.assertEqual(payload["p_claimed_at"], "2026-12-12T01:00:00+00:00")
        self.assertEqual(payload["p_followers_count"], 12)
        self.assertIsNone(payload["p_following_count"])
        self.assertEqual(payload["p_posts_count"], 0)
        self.assertNotIn("xml", repr(payload))

    def test_domain_refusal_is_consumed_and_transport_errors_are_replayable(self):
        with patch.object(supabase_client, "call_rpc_once", return_value={"status": "rejected"}) as rpc:
            self.assertEqual(supabase_client.record_native_social_profile_snapshot_v1({}), {"status": "rejected"})
            rpc.assert_called_once_with("record_native_social_profile_snapshot_v1", {}, timeout_seconds=2.0)
        with patch.object(supabase_client, "call_rpc_once", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                supabase_client.record_native_social_profile_snapshot_v1({})


if __name__ == "__main__":
    unittest.main()
