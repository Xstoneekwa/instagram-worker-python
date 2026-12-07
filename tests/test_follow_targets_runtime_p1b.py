from __future__ import annotations

import ast
import inspect
import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import account_session_orchestrator as session
import instagram_navigation as nav
import navigation_engine
import runner
import supabase_client
from tests.follow60_generic_fixtures import TEST_CANARY_ACCOUNT_ID


class FakeFollowersEngine:
    def __init__(self, responses: list[tuple[int, dict]]) -> None:
        self.responses = responses
        self.calls: list[dict] = []
        self.last_session_summary: dict = {}

    def __call__(self, _device, **kwargs):
        self.calls.append(dict(kwargs))
        idx = len(self.calls) - 1
        exit_code, summary = self.responses[idx]
        self.last_session_summary = dict(summary)
        return exit_code


class FakeDevice:
    def __init__(self) -> None:
        self.presses: list[str] = []

    def press(self, key: str) -> None:
        self.presses.append(key)


def _strong_followers_open_meta(to_target: str, *, action_bar_title: str | None = None) -> dict:
    title = action_bar_title if action_bar_title is not None else to_target
    snap = {
        "is_followers_list": True,
        "own_unified_followers_list_detected": True,
        "action_bar_title": title,
        "open_detection_method": "own_unified_follow_list",
        "candidate_username_count": 8,
        "follow_list_username_count": 8,
        "visible_header_texts": ["8 followers"],
        "signals": [
            "own_unified_followers_list_detected",
            "selected_followers_tab",
            "follow_list_username",
            "follow_list_container",
            "list_chrome_recycler_or_listview",
        ],
    }
    return {
        "source_profile_username": to_target,
        "profile_verified": True,
        "open_detection_method": "own_unified_follow_list",
        "signals": ["own_unified_followers_list_detected"],
        "after_tap_screen_snapshot": dict(snap),
        "last_poll_snapshot": dict(snap),
    }


def _strong_followers_rotation_proof(to_target: str, *, accepted_age_ms: float = 0.0) -> dict:
    meta = _strong_followers_open_meta(to_target)
    proof_details = {
        "source_profile_username": to_target,
        "action_bar_title": to_target,
        "profile_verified": True,
        "open_detection_method": "own_unified_follow_list",
    }
    proof = runner._fast_rotation_followers_list_proof_payload(
        meta,
        proof_details=proof_details,
        to_target=to_target,
    )
    proof["proof_accepted_monotonic"] = time.perf_counter() - (float(accepted_age_ms) / 1000.0)
    return proof


def _recent_search_probe(to_target: str = "source_b") -> dict:
    return {
        "is_global_search": True,
        "is_recent_search_surface": True,
        "is_local_followers_search": False,
        "is_lightweight_search": True,
        "surface_type": "recent_search",
        "surface_reason": "ok",
        "has_search_bar": True,
        "has_recent_label": True,
        "has_recent_targets": True,
        "has_explore_grid": False,
        "next_target_visible_in_recent": to_target == "source_b",
        "is_global_search_empty": False,
        "duration_ms": 1.0,
    }


def _previous_search_results_probe(from_target: str = "source_a") -> dict:
    return {
        "is_global_search": True,
        "is_previous_search_results_surface": True,
        "is_recent_search_surface": False,
        "is_local_followers_search": False,
        "is_lightweight_search": True,
        "surface_type": "previous_target_search_results",
        "surface_reason": "previous_target_search_results",
        "has_search_bar": True,
        "search_query_text": from_target,
        "previous_query_visible": True,
        "previous_target_visible": True,
        "previous_target_result_visible": True,
        "has_account_results": True,
        "account_result_count": 1,
        "has_recent_label": False,
        "has_recent_targets": False,
        "has_explore_grid": False,
        "next_target_visible_in_recent": False,
        "is_global_search_empty": False,
        "duration_ms": 1.0,
    }


def _explore_grid_probe() -> dict:
    return {
        "is_global_search": True,
        "is_recent_search_surface": False,
        "is_local_followers_search": False,
        "is_lightweight_search": True,
        "surface_type": "explore_grid_search",
        "surface_reason": "explore_grid_search_surface",
        "has_search_bar": True,
        "has_recent_label": False,
        "has_recent_targets": False,
        "has_explore_grid": True,
        "next_target_visible_in_recent": False,
        "is_global_search_empty": True,
        "duration_ms": 1.0,
    }


def _global_search_empty_probe() -> dict:
    return {
        "is_global_search": True,
        "is_recent_search_surface": False,
        "is_local_followers_search": False,
        "is_lightweight_search": True,
        "surface_type": "global_search_empty",
        "surface_reason": "global_search_recent_missing",
        "has_search_bar": True,
        "has_recent_label": False,
        "has_recent_targets": False,
        "has_explore_grid": False,
        "next_target_visible_in_recent": False,
        "is_global_search_empty": True,
        "duration_ms": 1.0,
    }


class FakeSearchElement:
    def __init__(self, text: str, rid: str) -> None:
        self._text = text
        self.info = {
            "bounds": {"left": 1, "top": 2, "right": 3, "bottom": 4},
            "resourceName": rid,
            "resourceId": rid,
        }

    def get_text(self) -> str:
        return self._text


class FakeSearchSelector:
    def __init__(self, elements: list[FakeSearchElement] | None = None) -> None:
        self._elements = list(elements or [])

    def all(self) -> list[FakeSearchElement]:
        return list(self._elements)

    def wait(self, timeout: float = 0.0) -> bool:
        return bool(self._elements)


class FakeSearchDevice:
    def __init__(
        self,
        package: str,
        responses: dict[
            tuple[str, str],
            list[FakeSearchElement] | list[list[FakeSearchElement]],
        ],
    ) -> None:
        self.package = package
        self.responses = responses
        self.calls: list[tuple[str, str]] = []
        self.call_counts: dict[tuple[str, str], int] = {}

    def app_current(self) -> dict:
        return {"package": self.package}

    def __call__(self, **kwargs):
        if "resourceId" in kwargs:
            key = ("resourceId", str(kwargs["resourceId"]))
        elif "resourceIdMatches" in kwargs:
            key = ("resourceIdMatches", str(kwargs["resourceIdMatches"]))
        else:
            key = ("other", str(kwargs))
        self.calls.append(key)
        count = self.call_counts.get(key, 0)
        self.call_counts[key] = count + 1
        response = self.responses.get(key, [])
        if response and isinstance(response[0], list):
            sequence = response  # type: ignore[assignment]
            elements = sequence[count] if count < len(sequence) else sequence[-1]
        else:
            elements = response
        return FakeSearchSelector(elements)  # type: ignore[arg-type]


class FakeFollowersEntryDevice:
    def __init__(self, hierarchy_xml: str) -> None:
        self.hierarchy_xml = hierarchy_xml
        self.clicks: list[tuple[int, int]] = []

    def window_size(self) -> tuple[int, int]:
        return 1080, 2340

    def dump_hierarchy(self, compressed: bool = False) -> str:
        return self.hierarchy_xml

    def click(self, x: int, y: int) -> None:
        self.clicks.append((int(x), int(y)))


class FakeFollowersPostTapDevice:
    def __init__(
        self,
        hierarchy_xml: str,
        *,
        package: str = "com.instagram.androie",
        activity: str = "com.instagram.mainactivity.InstagramMainActivity",
    ) -> None:
        self.hierarchy_xml = hierarchy_xml
        self.package = package
        self.activity = activity
        self.dump_calls = 0

    def app_current(self) -> dict:
        return {"package": self.package, "activity": self.activity}

    def dump_hierarchy(self, compressed: bool = False) -> str:
        self.dump_calls += 1
        return self.hierarchy_xml


def followers_entry_profile_xml(
    *,
    source: str = "cafecuba_geneve",
    metric: str = "followers",
    bounds: str = "[535,336][794,496]",
    duplicate_followers: bool = False,
) -> str:
    metric_rid = {
        "followers": "profile_header_followers_stacked_familiar",
        "following": "profile_header_following_stacked_familiar",
        "posts": "profile_header_post_count_front_familiar",
    }[metric]
    metric_desc = {
        "followers": "5 443 followers",
        "following": "6 682 following",
        "posts": "1 060 posts",
    }[metric]
    extra = (
        '<node class="android.view.ViewGroup" resource-id="com.instagram.androie:id/profile_header_followers_stacked_familiar" '
        'content-desc="12 followers" bounds="[535,520][794,620]" clickable="true" />'
        if duplicate_followers
        else ""
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<hierarchy>
  <node class="android.widget.TextView" resource-id="com.instagram.androie:id/action_bar_title" text="{source}" bounds="[0,80][1080,180]" />
  <node class="android.view.ViewGroup" resource-id="com.instagram.androie:id/{metric_rid}" content-desc="{metric_desc}" bounds="{bounds}" clickable="true">
    <node class="android.widget.TextView" resource-id="com.instagram.androie:id/profile_header_familiar_followers_value" text="5 443" bounds="[552,359][667,420]" />
    <node class="android.widget.TextView" resource-id="com.instagram.androie:id/profile_header_familiar_followers_label" text="followers" bounds="[552,420][711,473]" />
  </node>
  {extra}
</hierarchy>"""


def followers_list_xml(
    *,
    source: str = "cafecuba_geneve",
    selected_followers_tab: bool = True,
    include_container: bool = True,
    include_recycler: bool = True,
    candidate_count: int = 3,
) -> str:
    selected = ' selected="true"' if selected_followers_tab else ""
    container = (
        '<node class="android.view.ViewGroup" resource-id="com.instagram.androie:id/follow_list_container" bounds="[0,250][1080,2200]">'
        if include_container
        else '<node class="android.view.ViewGroup" bounds="[0,250][1080,2200]">'
    )
    recycler = (
        '<node class="androidx.recyclerview.widget.RecyclerView" bounds="[0,360][1080,2200]">'
        if include_recycler
        else '<node class="android.view.ViewGroup" bounds="[0,360][1080,2200]">'
    )
    rows = "\n".join(
        f'<node class="android.widget.TextView" resource-id="com.instagram.androie:id/follow_list_username" text="candidate_{i}" bounds="[80,{430 + i * 120}][500,{480 + i * 120}]" />'
        for i in range(candidate_count)
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<hierarchy>
  <node class="android.widget.TextView" resource-id="com.instagram.androie:id/action_bar_title" text="{source}" bounds="[0,80][1080,180]" />
  <node class="android.widget.HorizontalScrollView" resource-id="com.instagram.androie:id/unified_follow_list_tab_layout" bounds="[0,180][1080,300]">
    <node class="android.widget.TextView" resource-id="com.instagram.androie:id/title" text="10K followers"{selected} bounds="[0,180][540,300]" />
  </node>
  {container}
    {recycler}
      {rows}
    </node>
  </node>
</hierarchy>"""


def post_tap_xml_fast_diag() -> dict:
    return {
        "entry_engine_v2": True,
        "semantic_followers_metric": True,
        "post_tap_xml_fast_deadline_ms": 1.0,
        "post_tap_xml_fast_interval_ms": 1.0,
    }


def strong_followers_snapshot_meta(
    *,
    source_profile_username: str = "reveaustral",
    candidate_username_count: int = 8,
    open_detection_method: str = "own_unified_follow_list",
    signals: list[str] | None = None,
) -> dict:
    snap = {
        "is_followers_list": True,
        "open_detection_method": open_detection_method,
        "candidate_username_count": candidate_username_count,
        "visible_header_texts": ["688 followers"],
        "visible_usernames_sample": ["emmanuel_wildnature"],
        "signals": signals
        if signals is not None
        else [
            "own_unified_followers_list_detected",
            "selected_followers_tab",
            "follow_list_username",
            "follow_list_container",
            "list_chrome_recycler_or_listview",
            "own_unified:hierarchy_xml",
        ],
    }
    return {
        "source_profile_username": source_profile_username,
        "open_detection_method": open_detection_method,
        "last_poll_snapshot": dict(snap),
        "after_tap_screen_snapshot": dict(snap),
    }


def target(target_id: str, source: str, index: int) -> dict:
    return {
        "target_id": target_id,
        "source_profile": source,
        "target_index": index,
        "selection_source": "ig_targets",
    }


class FollowTargetsRuntimeP1bTest(unittest.TestCase):
    def setUp(self) -> None:
        nav.followers_session_reset_list_committed_open()
        self.recorded_metrics: list[tuple[str, dict]] = []
        self._record_metric_patcher = patch.object(
            session,
            "_record_follow_target_metric",
            side_effect=lambda event, **kw: self.recorded_metrics.append((event, kw)),
        )
        self._record_metric_patcher.start()

    def tearDown(self) -> None:
        self._record_metric_patcher.stop()
        nav.followers_session_reset_list_committed_open()

    def test_follow_ct_clone_exact_rid_short_circuits_when_exact_match_found(self) -> None:
        rid = "com.instagram.androie:id/row_search_user_username"
        d = FakeSearchDevice(
            "com.instagram.androie",
            {("resourceId", rid): [FakeSearchElement("relive.group", rid)]},
        )
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.androie",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(len(out), 1)
        self.assertEqual(d.calls, [("resourceId", rid)])
        self.assertIn("ct_row_detect_selector_short_circuited", [event for event, _ in logs])

    def test_follow_ct_clone_exact_rid_non_exact_keeps_fallbacks(self) -> None:
        clone_rid = "com.instagram.androie:id/row_search_user_username"
        android_rid = "com.instagram.android:id/row_search_user_username"
        d = FakeSearchDevice(
            "com.instagram.androie",
            {("resourceId", clone_rid): [FakeSearchElement("someone_else", clone_rid)]},
        )
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.androie",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(len(out), 1)
        self.assertIn(("resourceId", clone_rid), d.calls)
        self.assertIn(("resourceId", android_rid), d.calls)
        self.assertIn(("resourceIdMatches", r".*/id/row_search_user_username"), d.calls)

    def test_follow_ct_clone_exact_rid_absent_keeps_fallbacks(self) -> None:
        clone_rid = "com.instagram.androie:id/row_search_user_username"
        android_rid = "com.instagram.android:id/row_search_user_username"
        d = FakeSearchDevice("com.instagram.androie", {})
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.androie",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(out, [])
        self.assertIn(("resourceId", clone_rid), d.calls)
        self.assertIn(("resourceId", android_rid), d.calls)
        self.assertIn(("resourceIdMatches", r".*/id/row_search_user_username"), d.calls)

    def test_follow_ct_package_resource_id_clone_exact_short_circuits(self) -> None:
        clone_rid = "com.instagram.androie:id/row_search_user_username"
        android_rid = "com.instagram.android:id/row_search_user_username"
        other_clone_rid = "com.instagram.androii:id/row_search_user_username"
        d = FakeSearchDevice(
            "com.instagram.androie",
            {
                ("resourceId", clone_rid): [
                    [],
                    [FakeSearchElement("relive.group", clone_rid)],
                ],
            },
        )
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.androie",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(len(out), 1)
        self.assertEqual(d.calls.count(("resourceId", clone_rid)), 2)
        self.assertIn(("resourceId", android_rid), d.calls)
        self.assertNotIn(("resourceId", other_clone_rid), d.calls)
        short_circuit_logs = [
            kw for event, kw in logs if event == "ct_row_detect_selector_short_circuited"
        ]
        self.assertEqual(len(short_circuit_logs), 1)
        self.assertEqual(
            short_circuit_logs[0].get("selector_source"),
            "package_resource_id_clone",
        )

    def test_follow_ct_package_resource_id_clone_non_exact_keeps_following_selectors(self) -> None:
        clone_rid = "com.instagram.androie:id/row_search_user_username"
        other_clone_rid = "com.instagram.androii:id/row_search_user_username"
        d = FakeSearchDevice(
            "com.instagram.androie",
            {
                ("resourceId", clone_rid): [
                    [],
                    [FakeSearchElement("someone_else", clone_rid)],
                ],
            },
        )
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.androie",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(len(out), 1)
        self.assertIn(("resourceId", other_clone_rid), d.calls)

    def test_follow_ct_standard_package_exact_rid_still_short_circuits(self) -> None:
        rid = "com.instagram.android:id/row_search_user_username"
        d = FakeSearchDevice(
            "com.instagram.android",
            {("resourceId", rid): [FakeSearchElement("relive.group", rid)]},
        )
        trace = {
            "follow_ct": True,
            "username": "relive.group",
            "expected_package": "com.instagram.android",
            "poll_index": 1,
            "fast_accept": True,
            "trace_state": {},
        }

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.android"):
            out = nav._collect_raw_row_search_elements(d, trace_context=trace)

        self.assertEqual(len(out), 1)
        self.assertEqual(d.calls, [("resourceId", rid)])

    def test_followers_entry_fast_path_exact_clone_xml_taps_followers(self) -> None:
        d = FakeFollowersEntryDevice(followers_entry_profile_xml())
        det = {
            "is_followers_list": True,
            "open_detection_method": "own_unified_follow_list",
            "signals": ["own_unified_followers_list_detected"],
            "visible_usernames_sample": [],
        }
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
            nav, "verify_app_foreground", return_value=True
        ), patch.object(
            nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
        ), patch.object(
            nav, "_guess_profile_screen", return_value="likely_profile"
        ), patch.object(
            nav, "_followers_debug_capture", side_effect=AssertionError("debug capture skipped")
        ), patch.object(
            nav, "_followers_entry_v2_post_tap_confirm", return_value=(True, det, det, 1)
        ) as post_confirm, patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            ok, meta = nav.open_followers_list_from_profile(
                d,
                "cafecuba_geneve",
                "com.instagram.androie",
                profile_verified=True,
            )

        self.assertTrue(ok)
        self.assertEqual(d.clicks, [(664, 416)])
        self.assertEqual(meta["open_method"], "followers_entry_fast_path")
        post_confirm.assert_called_once()
        self.assertEqual(post_confirm.call_args.kwargs["post_tap_settle_s"], 2.0)
        self.assertIn("followers_entry_fast_path_metric_found", [event for event, _ in logs])
        self.assertIn("followers_entry_fast_path_tap_sent", [event for event, _ in logs])

    def test_followers_entry_fast_path_rejects_following_metric_and_falls_back(self) -> None:
        d = FakeFollowersEntryDevice(followers_entry_profile_xml(metric="following"))
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
            nav, "verify_app_foreground", return_value=True
        ), patch.object(
            nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
        ), patch.object(
            nav, "_guess_profile_screen", return_value="likely_profile"
        ), patch.object(
            nav.time, "sleep", return_value=None
        ), patch.object(
            nav, "_followers_debug_capture", return_value={}
        ), patch.object(
            nav, "_open_followers_list_from_profile_v2", return_value=(True, {"open_method": "fallback_v2"})
        ) as fallback_v2, patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            ok, meta = nav.open_followers_list_from_profile(
                d,
                "cafecuba_geneve",
                "com.instagram.androie",
                profile_verified=True,
            )

        self.assertTrue(ok)
        self.assertEqual(meta["open_method"], "fallback_v2")
        self.assertEqual(d.clicks, [])
        fallback_v2.assert_called_once()
        skipped = [kw for event, kw in logs if event == "followers_entry_fast_path_skipped"]
        self.assertEqual(skipped[-1]["reason"], "exact_followers_metric_absent")

    def test_followers_entry_fast_path_absent_or_ambiguous_metric_falls_back(self) -> None:
        for xml in (
            followers_entry_profile_xml(metric="posts"),
            followers_entry_profile_xml(duplicate_followers=True),
        ):
            d = FakeFollowersEntryDevice(xml)
            with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
                nav, "verify_app_foreground", return_value=True
            ), patch.object(
                nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
            ), patch.object(
                nav, "_guess_profile_screen", return_value="likely_profile"
            ), patch.object(
                nav.time, "sleep", return_value=None
            ), patch.object(
                nav, "_followers_debug_capture", return_value={}
            ), patch.object(
                nav, "_open_followers_list_from_profile_v2", return_value=(True, {"open_method": "fallback_v2"})
            ) as fallback_v2:
                ok, meta = nav.open_followers_list_from_profile(
                    d,
                    "cafecuba_geneve",
                    "com.instagram.androie",
                    profile_verified=True,
                )

            self.assertTrue(ok)
            self.assertEqual(meta["open_method"], "fallback_v2")
            self.assertEqual(d.clicks, [])
            fallback_v2.assert_called_once()

    def test_followers_entry_fast_path_unsafe_bounds_falls_back_without_tap(self) -> None:
        d = FakeFollowersEntryDevice(
            followers_entry_profile_xml(bounds="[900,336][1040,496]")
        )

        with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
            nav, "verify_app_foreground", return_value=True
        ), patch.object(
            nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
        ), patch.object(
            nav, "_guess_profile_screen", return_value="likely_profile"
        ), patch.object(
            nav.time, "sleep", return_value=None
        ), patch.object(
            nav, "_followers_debug_capture", return_value={}
        ), patch.object(
            nav, "_open_followers_list_from_profile_v2", return_value=(True, {"open_method": "fallback_v2"})
        ) as fallback_v2:
            ok, meta = nav.open_followers_list_from_profile(
                d,
                "cafecuba_geneve",
                "com.instagram.androie",
                profile_verified=True,
            )

        self.assertTrue(ok)
        self.assertEqual(meta["open_method"], "fallback_v2")
        self.assertEqual(d.clicks, [])
        fallback_v2.assert_called_once()

    def test_followers_entry_fast_path_requires_post_tap_validation_success(self) -> None:
        d = FakeFollowersEntryDevice(followers_entry_profile_xml())
        det = {"is_followers_list": False, "open_detection_method": ""}

        with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
            nav, "verify_app_foreground", return_value=True
        ), patch.object(
            nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
        ), patch.object(
            nav, "_guess_profile_screen", return_value="likely_profile"
        ), patch.object(
            nav, "_followers_entry_v2_post_tap_confirm", return_value=(False, det, det, 1)
        ) as post_confirm:
            ok, meta = nav.open_followers_list_from_profile(
                d,
                "cafecuba_geneve",
                "com.instagram.androie",
                profile_verified=True,
            )

        self.assertFalse(ok)
        self.assertEqual(d.clicks, [(664, 416)])
        self.assertEqual(meta["failure_reason"], "entry_fast_path_transition_not_confirmed")
        post_confirm.assert_called_once()
        self.assertEqual(post_confirm.call_args.kwargs["post_tap_settle_s"], 2.0)

    def test_followers_entry_rendered_strong_rejects_exact_unchanged_source_profile(self) -> None:
        det = {
            "is_followers_list": False,
            "action_bar_title": "the1040restaurant",
            "current_screen_guess": "likely_profile",
            "candidate_username_count": 0,
            "recycler_present": False,
            "listview_present": False,
            "scrollable_present": False,
            "profile_tabs_absent": False,
            "visual_fallback_detail": {
                "visual_match": False,
                "visual_search_area_detected": True,
                "visual_followers_title_hint": True,
                "visual_user_rows_detected": 22,
                "visual_follow_button_count": 1,
                "visual_signals": ["search_strip"],
            },
        }
        tap_diag = {
            "entry_engine_v2": True,
            "semantic_followers_metric": True,
            "entry_v2_source_profile_username": "the1040restaurant",
        }

        ok, reason = nav._followers_entry_v2_transition_visual_rendered_strong_gates(
            FakeFollowersEntryDevice(followers_entry_profile_xml()),
            det,
            tap_diag,
        )

        self.assertFalse(ok)
        self.assertEqual(reason, "unchanged_source_profile")

    def test_followers_entry_unchanged_profile_fast_failure_retries_standard_v2_once(self) -> None:
        d = FakeFollowersEntryDevice(followers_entry_profile_xml())
        unchanged = {
            "is_followers_list": False,
            "action_bar_title": "the1040restaurant",
            "current_screen_guess": "likely_profile",
            "candidate_username_count": 0,
            "recycler_present": False,
            "listview_present": False,
            "scrollable_present": False,
            "profile_tabs_absent": False,
            "visual_fallback_detail": {"visual_match": False},
        }
        failure = {
            "failure_reason": "entry_fast_path_transition_not_confirmed",
            "source_profile_username": "the1040restaurant",
            "current_package": "com.instagram.androie",
            "last_poll_snapshot": unchanged,
            "after_tap_screen_snapshot": unchanged,
        }
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "ENABLE_FOLLOWERS_ENTRY_ENGINE_V2", True), patch.object(
            nav, "verify_app_foreground", return_value=True
        ), patch.object(
            nav, "_followers_current_pkg_activity", return_value={"current_package": "com.instagram.androie"}
        ), patch.object(
            nav, "_guess_profile_screen", return_value="likely_profile"
        ), patch.object(
            nav, "_try_followers_entry_fast_path_from_profile", return_value=("failed", failure)
        ) as fast_path, patch.object(
            nav.time, "sleep", return_value=None
        ), patch.object(
            nav, "_followers_debug_capture", return_value={}
        ), patch.object(
            nav, "_open_followers_list_from_profile_v2", return_value=(True, {"open_method": "standard_v2_retry"})
        ) as standard_v2, patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            ok, meta = nav.open_followers_list_from_profile(
                d,
                "the1040restaurant",
                "com.instagram.androie",
                profile_verified=True,
            )

        self.assertTrue(ok)
        self.assertEqual(meta["open_method"], "standard_v2_retry")
        fast_path.assert_called_once()
        standard_v2.assert_called_once()
        self.assertIn(
            "followers_entry_fast_path_unchanged_profile_retry_standard_v2",
            [event for event, _ in logs],
        )

    def test_followers_entry_fast_failure_without_exact_profile_proof_stays_fail_closed(self) -> None:
        failure = {
            "failure_reason": "entry_fast_path_transition_not_confirmed",
            "source_profile_username": "the1040restaurant",
            "current_package": "com.other.app",
            "last_poll_snapshot": {
                "action_bar_title": "the1040restaurant",
                "current_screen_guess": "likely_profile",
                "profile_tabs_absent": False,
            },
        }

        self.assertFalse(
            nav._followers_entry_fast_path_failure_safe_for_standard_v2_retry(
                failure,
                source_profile_username="the1040restaurant",
                expected_package="com.instagram.androie",
            )
        )

    def test_followers_entry_post_tap_xml_fast_confirms_without_vision(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml())
        tap_diag = post_tap_xml_fast_diag()
        logs: list[tuple[str, dict]] = []

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "_followers_after_tap_immediate_capture_and_detect", side_effect=AssertionError("fallback skipped")
        ), patch.object(
            nav, "_vision_validation_followers_list_open_gate", side_effect=AssertionError("vision skipped")
        ), patch.object(
            nav, "log", side_effect=lambda _level, event, **kw: logs.append((event, kw))
        ):
            ok, after_det, last_det, attempts = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "cafecuba_geneve",
            )

        self.assertTrue(ok)
        self.assertEqual(attempts, 1)
        self.assertEqual(d.dump_calls, 1)
        self.assertEqual(last_det["open_detection_method"], "own_unified_follow_list")
        self.assertEqual(last_det["candidate_username_count"], 3)
        self.assertEqual(after_det, last_det)
        self.assertTrue(tap_diag["followers_entry_post_tap_xml_fast_confirmed"])
        self.assertIn(
            "followers_entry_post_tap_xml_fast_confirmed",
            [event for event, _ in logs],
        )

    def test_followers_entry_post_tap_xml_fast_zero_candidates_falls_back(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml(candidate_count=0))
        tap_diag = post_tap_xml_fast_diag()
        fallback_det = {"is_followers_list": True, "open_detection_method": "fallback_visual"}

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "_followers_after_tap_immediate_capture_and_detect",
            return_value=({"screenshot_path": "shot.png", "xml_path": "x.xml"}, fallback_det),
        ) as fallback, patch.object(
            nav, "_followers_entry_v2_enrich_transition_visual_detail",
            return_value=fallback_det,
        ), patch.object(
            nav, "_followers_entry_v2_list_open_quality_ok", return_value=(True, "ok")
        ), patch.object(
            nav, "_vision_validation_followers_list_open_gate", return_value=(True, "ok")
        ), patch.object(nav.time, "sleep", return_value=None):
            ok, _, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "cafecuba_geneve",
            )

        self.assertTrue(ok)
        self.assertEqual(last_det["open_detection_method"], "fallback_visual")
        fallback.assert_called_once()

    def test_followers_entry_post_tap_xml_fast_wrong_source_falls_back(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml(source="other_source"))
        tap_diag = post_tap_xml_fast_diag()
        fallback_det = {"is_followers_list": True, "open_detection_method": "fallback_visual"}

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "_followers_after_tap_immediate_capture_and_detect",
            return_value=({"screenshot_path": "shot.png", "xml_path": "x.xml"}, fallback_det),
        ) as fallback, patch.object(
            nav, "_followers_entry_v2_enrich_transition_visual_detail",
            return_value=fallback_det,
        ), patch.object(
            nav, "_followers_entry_v2_list_open_quality_ok", return_value=(True, "ok")
        ), patch.object(
            nav, "_vision_validation_followers_list_open_gate", return_value=(True, "ok")
        ), patch.object(nav.time, "sleep", return_value=None):
            ok, _, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "cafecuba_geneve",
            )

        self.assertTrue(ok)
        self.assertEqual(last_det["open_detection_method"], "fallback_visual")
        fallback.assert_called_once()

    def test_followers_entry_post_tap_xml_fast_missing_selected_tab_falls_back(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml(selected_followers_tab=False))
        tap_diag = post_tap_xml_fast_diag()
        fallback_det = {"is_followers_list": True, "open_detection_method": "fallback_visual"}

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "_followers_after_tap_immediate_capture_and_detect",
            return_value=({"screenshot_path": "shot.png", "xml_path": "x.xml"}, fallback_det),
        ) as fallback, patch.object(
            nav, "_followers_entry_v2_enrich_transition_visual_detail",
            return_value=fallback_det,
        ), patch.object(
            nav, "_followers_entry_v2_list_open_quality_ok", return_value=(True, "ok")
        ), patch.object(
            nav, "_vision_validation_followers_list_open_gate", return_value=(True, "ok")
        ), patch.object(nav.time, "sleep", return_value=None):
            ok, _, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "cafecuba_geneve",
            )

        self.assertTrue(ok)
        self.assertEqual(last_det["open_detection_method"], "fallback_visual")
        fallback.assert_called_once()

    def test_followers_entry_post_tap_xml_fast_missing_container_or_chrome_falls_back(self) -> None:
        for xml in (
            followers_list_xml(include_container=False),
            followers_list_xml(include_recycler=False),
        ):
            d = FakeFollowersPostTapDevice(xml)
            tap_diag = post_tap_xml_fast_diag()
            fallback_det = {"is_followers_list": True, "open_detection_method": "fallback_visual"}

            with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
                nav, "_followers_after_tap_immediate_capture_and_detect",
                return_value=({"screenshot_path": "shot.png", "xml_path": "x.xml"}, fallback_det),
            ) as fallback, patch.object(
                nav, "_followers_entry_v2_enrich_transition_visual_detail",
                return_value=fallback_det,
            ), patch.object(
                nav, "_followers_entry_v2_list_open_quality_ok", return_value=(True, "ok")
            ), patch.object(
                nav, "_vision_validation_followers_list_open_gate", return_value=(True, "ok")
            ), patch.object(nav.time, "sleep", return_value=None):
                ok, _, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                    d,
                    tap_diag,
                    "cafecuba_geneve",
                )

            self.assertTrue(ok)
            self.assertEqual(last_det["open_detection_method"], "fallback_visual")
            fallback.assert_called_once()

    def test_followers_entry_post_tap_xml_fast_foreground_mismatch_falls_back(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml(), package="com.other.app")
        tap_diag = post_tap_xml_fast_diag()
        fallback_det = {"is_followers_list": True, "open_detection_method": "fallback_visual"}

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"), patch.object(
            nav, "_followers_after_tap_immediate_capture_and_detect",
            return_value=({"screenshot_path": "shot.png", "xml_path": "x.xml"}, fallback_det),
        ) as fallback, patch.object(
            nav, "_followers_entry_v2_enrich_transition_visual_detail",
            return_value=fallback_det,
        ), patch.object(
            nav, "_followers_entry_v2_list_open_quality_ok", return_value=(True, "ok")
        ), patch.object(
            nav, "_vision_validation_followers_list_open_gate", return_value=(True, "ok")
        ), patch.object(nav.time, "sleep", return_value=None):
            ok, _, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "cafecuba_geneve",
            )

        self.assertTrue(ok)
        self.assertEqual(last_det["open_detection_method"], "fallback_visual")
        fallback.assert_called_once()

    def test_followers_entry_post_tap_xml_fast_snapshot_supports_candidate_reuse(self) -> None:
        d = FakeFollowersPostTapDevice(followers_list_xml(source="reveaustral"))
        tap_diag = post_tap_xml_fast_diag()

        with patch.object(nav.config, "INSTAGRAM_PACKAGE", "com.instagram.androie"):
            ok, after_det, last_det, _ = nav._followers_entry_v2_post_tap_confirm(
                d,
                tap_diag,
                "reveaustral",
            )
        open_list_meta = {
            "source_profile_username": "reveaustral",
            "open_detection_method": last_det.get("open_detection_method"),
            "last_poll_snapshot": last_det,
            "after_tap_screen_snapshot": after_det,
        }
        reuse_det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            open_list_meta,
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )

        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertIsNotNone(reuse_det)
        self.assertEqual(reuse_det["open_detection_method"], "own_unified_follow_list")

    def test_candidate_selection_snapshot_reuse_accepts_strong_snapshot(self) -> None:
        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(),
            source_profile_username="reveaustral",
            snapshot_age_ms=1500.0,
        )

        self.assertEqual(reason, "")
        self.assertIsNotNone(det)
        self.assertTrue(det["is_followers_list"])
        self.assertEqual(det["open_detection_method"], "own_unified_follow_list")
        self.assertEqual(det["candidate_username_count"], 8)

    def test_ct_resume_any_dispatched_swipe_requires_fresh_candidates(self) -> None:
        self.assertTrue(
            runner._ct_resume_requires_fresh_candidate_reacquisition(
                {
                    "whether_physical_swipe_attempted": True,
                    "failure_reason": "anchor_not_recovered_after_excessive_scroll",
                }
            )
        )
        self.assertFalse(
            runner._ct_resume_requires_fresh_candidate_reacquisition(
                {"whether_physical_swipe_attempted": False}
            )
        )
    def test_candidate_selection_snapshot_reuse_falls_back_when_absent_or_stale(self) -> None:
        det_absent, reason_absent = runner._candidate_selection_snapshot_reuse_candidate(
            {},
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )
        det_stale, reason_stale = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(),
            source_profile_username="reveaustral",
            snapshot_age_ms=9000.0,
        )

        self.assertIsNone(det_absent)
        self.assertEqual(reason_absent, "snapshot_absent")
        self.assertIsNone(det_stale)
        self.assertEqual(reason_stale, "snapshot_stale")

    def test_candidate_selection_snapshot_reuse_falls_back_on_wrong_source(self) -> None:
        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(source_profile_username="other_source"),
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )

        self.assertIsNone(det)
        self.assertEqual(reason, "source_profile_mismatch")

    def test_candidate_selection_snapshot_reuse_falls_back_on_zero_candidates(self) -> None:
        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(candidate_username_count=0),
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )

        self.assertIsNone(det)
        self.assertEqual(reason, "candidate_username_count_zero")

    def test_candidate_selection_snapshot_reuse_requires_list_signals(self) -> None:
        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(signals=["selected_followers_tab"]),
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )

        self.assertIsNone(det)
        self.assertEqual(reason, "missing_list_signals")

    def test_candidate_selection_snapshot_reuse_does_not_change_candidate_filters(self) -> None:
        following_row = {"row_cta_xml_class": "following", "row_cta_xml_text": "Following"}
        follow_row = {"row_cta_xml_class": "follow", "row_cta_xml_text": "Follow"}

        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            strong_followers_snapshot_meta(),
            source_profile_username="reveaustral",
            snapshot_age_ms=100.0,
        )

        self.assertIsNotNone(det)
        self.assertEqual(reason, "")
        self.assertEqual(following_row["row_cta_xml_class"], "following")
        self.assertEqual(follow_row["row_cta_xml_class"], "follow")

    def test_post_scroll_hierarchy_snapshot_reuses_rows_even_when_old_open_snapshot_is_stale(
        self,
    ) -> None:
        snapshot = nav.followers_detection_snapshot_from_fresh_hierarchy(
            followers_list_xml(source="reveaustral", candidate_count=3),
            source_profile_username="reveaustral",
            scroll_index=2,
        )
        meta = {
            "source_profile_username": "reveaustral",
            "post_scroll_detection_snapshot": snapshot,
        }

        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            meta,
            source_profile_username="reveaustral",
            snapshot_age_ms=99_000.0,
        )

        self.assertEqual(reason, "")
        self.assertIsNotNone(det)
        self.assertTrue(det["post_scroll_snapshot_verified"])
        self.assertEqual(det["post_scroll_scroll_index"], 2)
        self.assertEqual(
            det["candidate_selection_snapshot_kind"],
            "post_scroll_detection_snapshot",
        )
        self.assertGreater(len(det["candidate_rows_snapshot"]), 0)

    def test_post_scroll_hierarchy_snapshot_expires_fail_closed(self) -> None:
        snapshot = nav.followers_detection_snapshot_from_fresh_hierarchy(
            followers_list_xml(source="reveaustral", candidate_count=3),
            source_profile_username="reveaustral",
            scroll_index=2,
        )
        snapshot["captured_at_perf_counter"] = time.perf_counter() - 4.0

        det, reason = runner._candidate_selection_snapshot_reuse_candidate(
            {
                "source_profile_username": "reveaustral",
                "post_scroll_detection_snapshot": snapshot,
            },
            source_profile_username="reveaustral",
            snapshot_age_ms=99_000.0,
        )

        self.assertIsNone(det)
        self.assertEqual(reason, "snapshot_stale")

    def test_navigation_observer_reuses_one_fresh_foreground_proof_without_ui_action(
        self,
    ) -> None:
        now = time.monotonic()
        det = strong_followers_snapshot_meta()["last_poll_snapshot"]
        with patch.object(navigation_engine, "_foreground_package") as foreground:
            out = navigation_engine.observe_instagram_state(
                Mock(),
                expected_package="com.instagram.android",
                last_known_state="FOLLOWERS_LIST",
                context={
                    "det": det,
                    "foreground_package": "com.instagram.android",
                    "foreground_package_observed_at_monotonic": now,
                },
            )

        foreground.assert_not_called()
        self.assertEqual(out["state"], "FOLLOWERS_LIST")
        self.assertTrue(out["signals"]["foreground_package_reused"])

    def test_navigation_observer_refreshes_expired_foreground_proof(self) -> None:
        det = strong_followers_snapshot_meta()["last_poll_snapshot"]
        with patch.object(
            navigation_engine,
            "_foreground_package",
            return_value="com.instagram.android",
        ) as foreground:
            out = navigation_engine.observe_instagram_state(
                Mock(),
                expected_package="com.instagram.android",
                last_known_state="FOLLOWERS_LIST",
                context={
                    "det": det,
                    "foreground_package": "com.instagram.android",
                    "foreground_package_observed_at_monotonic": time.monotonic() - 1.0,
                },
            )

        foreground.assert_called_once()
        self.assertEqual(out["state"], "FOLLOWERS_LIST")
        self.assertFalse(out["signals"]["foreground_package_reused"])

    def test_exhaustion_classifier_accepts_sparse_and_bounded_exhaustion(self) -> None:
        self.assertTrue(session.is_follow_target_exhaustion_outcome(exit_code=66))
        self.assertTrue(session.is_follow_target_exhaustion_outcome(
            outcome="no_followable_candidates_bounded_exploration",
            summary={"follows_completed_count": 0},
        ))
        self.assertTrue(session.is_follow_target_exhaustion_outcome(
            reason="no_candidates_after_sparse_scrolls",
            summary={"follows_completed_count": 0},
        ))

    def test_exhaustion_classifier_rejects_non_target_errors(self) -> None:
        for reason in [
            "login_required",
            "checkpoint_required",
            "device_unavailable",
            "wrong_surface_abort",
            "credential_review_required",
            "rate_limit",
        ]:
            self.assertFalse(session.is_follow_target_exhaustion_outcome(
                exit_code=96,
                reason=reason,
                summary={"follows_completed_count": 0},
            ))

    def test_rotation_switches_after_exhaustion_and_keeps_target_attribution(self) -> None:
        engine = FakeFollowersEngine([
            (66, {
                "follows_completed_count": 0,
                "follow_session_outcome": "no_followable_candidates_bounded_exploration",
                "follow_stop_reason": "no_candidates_after_sparse_scrolls",
            }),
            (0, {
                "follows_completed_count": 1,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
            )

        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(engine.calls), 2)
        self.assertEqual(engine.calls[0]["target_id"], "t1")
        self.assertEqual(engine.calls[0]["source_profile_username"], "source_one")
        self.assertEqual(engine.calls[1]["target_id"], "t2")
        self.assertEqual(engine.calls[1]["source_profile_username"], "source_two")
        self.assertEqual(result["summary"]["target_id"], "t2")
        self.assertIn("follow_target_switched", [event for _level, event, _kw in logs])

    @staticmethod
    def _target_local_failure_summary(
        reason: str = "search_results_still_blank_after_recovery",
        *,
        outcome: str = "target_unavailable_retryable",
        safe_to_skip: bool = True,
        retryable: bool = True,
    ) -> dict:
        return {
            "follows_completed_count": 0,
            "follow_session_outcome": outcome,
            "follow_stop_reason": reason,
            "target_outcome": outcome,
            "target_reason": reason,
            "target_retryable": retryable,
            "target_safe_to_skip": safe_to_skip,
            "target_completed": False,
            "target_local_failure": True,
            "first_causal_reason": reason,
            "last_recovery_reason": reason,
        }

    def test_nab_fixture_ct2_missing_rotates_to_ct3_without_global_completion(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 30,
                "global_follows_goal_effective": 80,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (7, self._target_local_failure_summary()),
            (0, {
                "follows_completed_count": 20,
                "global_follows_goal_effective": 80,
                "follow_session_outcome": "partial_resumable",
                "follow_stop_reason": "safe_operator_stop",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "ct_one", 0),
                target("t2", "stellar.studio.paris", 1),
                target("t3", "ct_three", 2),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=30,
            authorized_follow_quota=80,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2", "t3"])
        self.assertEqual(result["global_follows_completed"], 50)
        self.assertNotEqual(result["reason"], "target_completed")
        failures = result["summary"]["target_local_failures"]
        self.assertEqual([row["target_id"] for row in failures], ["t2"])
        self.assertEqual(
            result["summary"]["first_causal_reason"],
            "search_results_still_blank_after_recovery",
        )

    def test_failure_on_later_target_owns_terminal_incident(self) -> None:
        from runtime_incident_matrix import classify_terminal_run_failure

        terminal = "followers_recovery_surface_unproved"
        engine = FakeFollowersEngine([
            (7, self._target_local_failure_summary()),
            (42, {"follows_completed_count": 0, "follow_stop_reason": terminal,
                  "follow_session_outcome": "partial_resumable"}),
        ])
        result = session._run_follow_target_rotation(
            object(), account_id="acct", account_username="account", run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True, warm_session_used=False, force_stop_used=False,
            max_targets_per_run=3,
        )
        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        summary = result["summary"]
        self.assertEqual(summary["first_causal_reason"], terminal)
        self.assertEqual(summary["target_local_failures"][0]["first_causal_reason"],
                         "search_results_still_blank_after_recovery")
        decision = classify_terminal_run_failure(
            exit_code=result["exit_code"], run_status="failed",
            run_type="account_session", performance_summary=summary,
        )
        self.assertEqual(decision.reason_code, terminal)
        self.assertTrue(decision.blocking_campaign)

    def test_two_unavailable_targets_are_excluded_and_ct4_runs(self) -> None:
        engine = FakeFollowersEngine([
            (7, self._target_local_failure_summary("ct2_missing")),
            (8, self._target_local_failure_summary(
                "ct3_profile_verify_failed",
                outcome="target_open_failed_retryable",
            )),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 1,
                "follow_session_outcome": "global_follow_cap_reached",
                "follow_stop_reason": "global_follow_cap_reached",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t2", "ct_two", 0),
                target("t3", "ct_three", 1),
                target("t4", "ct_four", 2),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            authorized_follow_quota=1,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t2", "t3", "t4"])
        self.assertEqual(result["reason"], "global_follow_cap_reached")
        self.assertEqual(result["summary"]["attempt_excluded_target_ids"], ["t2", "t3"])

    def test_all_targets_temporarily_unavailable_is_incomplete_and_resumable(self) -> None:
        engine = FakeFollowersEngine([
            (7, self._target_local_failure_summary("ct1_missing")),
            (40, self._target_local_failure_summary(
                "ct2_followers_not_opened",
                outcome="target_open_failed_retryable",
            )),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "ct_one", 0), target("t2", "ct_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
            authorized_follow_quota=80,
        )

        self.assertEqual(result["reason"], "all_targets_temporarily_unavailable")
        self.assertEqual(result["summary"]["follow_session_outcome"], "partial_resumable")
        self.assertFalse(result["summary"]["target_completed"])
        self.assertFalse(result["all_targets_exhausted"])

    def test_missing_local_outcome_never_defaults_to_target_completed(self) -> None:
        engine = FakeFollowersEngine([(7, {"follows_completed_count": 0})])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "ct_one", 0), target("t2", "ct_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
            authorized_follow_quota=80,
        )

        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result["summary"]["follow_session_outcome"], "partial_not_resumable")
        self.assertEqual(result["summary"]["target_outcome"], "target_local_outcome_unknown")
        self.assertNotEqual(result["reason"], "target_completed")

    def test_critical_target_open_failure_still_stops_globally(self) -> None:
        engine = FakeFollowersEngine([(
            73,
            self._target_local_failure_summary(
                "search_surface_wrong_app_launcher",
                outcome="target_open_failed_terminal",
                safe_to_skip=False,
                retryable=False,
            ),
        )])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "ct_one", 0), target("t2", "ct_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
            authorized_follow_quota=80,
        )

        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result["reason"], "search_surface_wrong_app_launcher")
        self.assertEqual(result["summary"]["follow_session_outcome"], "partial_not_resumable")
        self.assertEqual(result["summary"]["safe_next_step"], "manual_review")

    def test_resume_authorized_follow_quota_is_hard_bound_from_first_target(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 1,
                "follow_session_outcome": "global_follow_cap_reached",
                "follow_stop_reason": "global_follow_cap_reached",
                "candidates_not_scanned_due_to_cap": True,
            }),
        ])

        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
            max_follows_per_target_per_run=30,
            authorized_follow_quota=1,
        )

        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(engine.calls[0]["target_follow_budget"], 1)
        self.assertEqual(engine.calls[0]["session_global_follow_cap"], 1)
        self.assertEqual(result["reason"], "global_follow_cap_reached")

    def test_resume_follow_quota_reads_only_validated_enabled_follow_phase(self) -> None:
        self.assertEqual(
            session._authorized_resume_follow_quota(
                {
                    "phases_to_run": {"follow": True, "unfollow": False},
                    "quota_remaining": {"follow": 41},
                }
            ),
            41,
        )
        self.assertIsNone(
            session._authorized_resume_follow_quota(
                {
                    "phases_to_run": {"follow": False, "unfollow": True},
                    "quota_remaining": {"follow": 41},
                }
            )
        )

    def test_rotation_all_exhausted_returns_stable_stop_reason(self) -> None:
        engine = FakeFollowersEngine([
            (66, {
                "follows_completed_count": 0,
                "follow_session_outcome": "no_followable_candidates_bounded_exploration",
                "follow_stop_reason": "no_candidates_after_sparse_scrolls",
            }),
            (0, {
                "follows_completed_count": 0,
                "follow_session_outcome": "no_followable_candidates_bounded_exploration",
                "follow_stop_reason": "list_progressive_exploration_exhausted",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
        )

        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["all_targets_exhausted"])
        self.assertEqual(result["summary"]["follow_stop_reason"], "all_targets_exhausted")
        self.assertEqual(result["summary"]["follow_session_outcome"], "no_followable_candidates_all_targets")
        self.assertEqual(len(engine.calls), 2)

    def test_rotation_respects_max_targets_per_run(self) -> None:
        engine = FakeFollowersEngine([
            (66, {"follows_completed_count": 0, "follow_session_outcome": "no_followable_candidates_bounded_exploration"}),
            (66, {"follows_completed_count": 0, "follow_session_outcome": "no_followable_candidates_bounded_exploration"}),
            (0, {"follows_completed_count": 1, "follow_session_outcome": "follows_completed"}),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "source_one", 0),
                target("t2", "source_two", 1),
                target("t3", "source_three", 2),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
        )

        self.assertEqual(len(engine.calls), 2)
        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertFalse(result["all_targets_exhausted"])
        self.assertEqual(result["summary"]["follow_stop_reason"], "max_targets_per_run_reached")

    def test_budget_reached_switches_without_exhaustion(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
                max_follows_per_target_per_run=2,
            )

        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_budget_reached", events)
        self.assertIn("follow_target_switched", events)
        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [2, 2])
        self.assertIsNone(engine.calls[0]["session_global_follow_cap"])
        self.assertEqual(engine.calls[1]["session_global_follow_cap"], 5)
        self.assertEqual(result["summary"]["target_id"], "t2")

    def test_refreshed_remaining_quota_is_not_misread_as_absolute_cap(self) -> None:
        self.assertEqual(
            runner._resolve_absolute_follow_session_cap(
                current_session_count=25,
                remaining_allowance=25,
                fixed_session_cap=50,
            ),
            50,
        )

    def test_live_quota_shrink_still_tightens_fixed_session_cap(self) -> None:
        self.assertEqual(
            runner._resolve_absolute_follow_session_cap(
                current_session_count=25,
                remaining_allowance=10,
                fixed_session_cap=50,
            ),
            35,
        )

    def test_global_follow_cap_after_success_stops_before_next_target(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 2,
                "follow_session_outcome": "global_follow_cap_reached",
                "follow_stop_reason": "global_follow_cap_reached",
                "candidates_not_scanned_due_to_cap": True,
            }),
        ])
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
                max_follows_per_target_per_run=2,
            )

        events = [event for _level, event, _kw in logs]
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(engine.calls[0]["target_id"], "t1")
        self.assertEqual(result["reason"], "global_follow_cap_reached")
        self.assertEqual(result["summary"]["follow_stop_reason"], "global_follow_cap_reached")
        self.assertEqual(result["summary"]["follows_completed_count"], 2)
        self.assertTrue(result["summary"]["candidates_not_scanned_due_to_cap"])
        self.assertEqual(result["exhausted_targets"], [])
        self.assertIn("target_rotation_stopped_global_cap", events)
        self.assertIn("run_follow_phase_completed_due_to_cap", events)
        self.assertNotIn("follow_target_switched", events)
        self.assertNotIn("follow_target_exhausted", events)

    def test_global_follow_cap_not_recorded_as_target_exhausted_metric(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 0,
                "global_follows_completed": 2,
                "follows_done": 2,
                "cap": 2,
                "global_follows_goal_effective": 2,
                "follow_session_outcome": "global_follow_cap_reached",
                "follow_stop_reason": "global_follow_cap_reached",
                "candidates_not_scanned_due_to_cap": True,
            }),
        ])
        with patch.object(session, "_record_follow_target_metric") as record_metric:
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "mythyllus", 0), target("t2", "healthup.sw", 1)],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
                max_follows_per_target_per_run=1,
            )

        metric_names = [call.args[0] for call in record_metric.call_args_list]
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result["reason"], "global_follow_cap_reached")
        self.assertEqual(result["summary"]["current_target"], "mythyllus")
        self.assertEqual(result["summary"]["follows_completed_count"], 2)
        self.assertEqual(result["summary"]["global_follows_completed"], 2)
        self.assertEqual(result["exhausted_targets"], [])
        self.assertNotIn("target_exhausted", metric_names)
        self.assertNotIn("runtime_error_non_exhaustion", metric_names)

    def test_target_budget_guard_blocks_second_candidate_for_budget_one(self) -> None:
        self.assertFalse(runner.should_stop_for_target_follow_budget(0, 1))
        self.assertTrue(runner.should_stop_for_target_follow_budget(1, 1))
        self.assertTrue(runner.should_stop_for_target_follow_budget(2, 1))
        self.assertFalse(runner.should_stop_for_target_follow_budget(3, None))

    def test_global_follow_cap_guard(self) -> None:
        self.assertFalse(runner.should_stop_for_global_follow_cap(0, 2))
        self.assertFalse(runner.should_stop_for_global_follow_cap(1, 2))
        self.assertTrue(runner.should_stop_for_global_follow_cap(2, 2))
        self.assertTrue(runner.should_stop_for_global_follow_cap(3, 2))
        self.assertFalse(runner.should_stop_for_global_follow_cap(3, None))

    def test_fast_rotation_happy_path_opens_next_followers(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(runner, "followers_surface_quick_revalidate", side_effect=[
            (True, {"open_detection_method": "xml"}),
            (True, {"open_detection_method": "xml"}),
        ]) as reval, patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ) as verify_profile, patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ) as tap_account, patch.object(
            runner, "open_followers_list_from_profile", return_value=(True, {"open_detection_method": "xml"})
        ) as open_followers:
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")
        self.assertEqual(d.presses, ["back", "back"])
        self.assertIn("back_search", result["steps_completed"])
        self.assertIn("open_followers", result["steps_completed"])
        self.assertEqual(reval.call_count, 2)
        verify_profile.assert_any_call(d, "source_a")
        verify_profile.assert_any_call(d, "source_b")
        type_search.assert_called_once()
        tap_account.assert_called_once()
        open_followers.assert_called_once()

    def test_fast_rotation_accepts_recent_search_surface_with_ct_visible(self) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", side_effect=[
            (True, {"open_detection_method": "xml"}),
            (True, {"open_detection_method": "xml"}),
        ]), patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=_recent_search_probe()
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml"}),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(d.presses, ["back", "back"])
        type_search.assert_called_once()
        self.assertIn(
            "follow_target_fast_rotation_search_recent_surface_detected",
            [event for _level, event, _kw in logs],
        )

    def test_fast_rotation_accepts_previous_search_results_surface(self) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=_previous_search_results_probe()
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(d.presses, ["back", "back"])
        type_search.assert_called_once()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_previous_search_results_detected", events)
        self.assertIn("follow_target_fast_rotation_previous_search_results_used", events)
        self.assertNotIn("follow_target_fast_rotation_fallback_standard", events)

    def test_fast_rotation_accepts_previous_query_with_account_results(self) -> None:
        d = FakeDevice()
        probe = _previous_search_results_probe("source_a")
        probe.update(
            {
                "previous_target_visible": False,
                "previous_target_result_visible": False,
                "previous_query_visible": True,
                "has_account_results": True,
            }
        )
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=probe
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        type_search.assert_called_once()
        self.assertIn(
            "follow_target_fast_rotation_previous_search_results_used",
            [event for _level, event, _kw in logs],
        )

    def test_fast_rotation_rejects_explore_grid_search_empty(self) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=_explore_grid_probe()
        ), patch.object(
            runner, "_fast_rotation_recover_global_search_surface", return_value=(False, "recent_search_recovery_failed")
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "wrong_search_surface_rejected")
        type_search.assert_not_called()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_explore_grid_surface_detected", events)
        self.assertIn("follow_target_fast_rotation_wrong_search_surface_rejected", events)

    def test_fast_rotation_explore_grid_after_back_back_uses_extra_back_to_recent(self) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", side_effect=[
            (True, {"open_detection_method": "xml"}),
            (True, {"open_detection_method": "xml"}),
        ]), patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner,
            "_fast_rotation_probe_search_surface",
            side_effect=[_explore_grid_probe(), _recent_search_probe()],
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml"}),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(d.presses, ["back", "back", "back"])
        type_search.assert_called_once()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_explore_grid_surface_detected", events)
        self.assertIn("follow_target_fast_rotation_back_to_recent_search_success", events)

    def test_fast_rotation_global_search_empty_after_back_back_uses_controlled_switcher(
        self,
    ) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", side_effect=[
            (True, {"open_detection_method": "xml"}),
            (True, {"open_detection_method": "xml"}),
        ]), patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner,
            "_fast_rotation_probe_search_surface",
            return_value=_global_search_empty_probe(),
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml"}),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(d.presses, ["back", "back"])
        type_search.assert_called_once()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_switcher_controlled_empty_search_ready", events)
        self.assertIn("follow_target_switcher_type_next_target_started", events)
        self.assertIn("follow_target_switcher_exact_target_row_found", events)
        self.assertIn("follow_target_switcher_followers_open_success", events)
        self.assertNotIn("follow_target_fast_rotation_third_back_started", events)
        self.assertNotIn("follow_target_fast_rotation_fallback_standard", events)

    def test_fast_rotation_controlled_empty_search_does_not_fallback_standard(
        self,
    ) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {"open_detection_method": "xml"})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner,
            "_fast_rotation_probe_search_surface",
            return_value=_global_search_empty_probe(),
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ), patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["reason"], "ok")
        type_search.assert_called_once()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_controlled_empty_search_used", events)
        self.assertIn("follow_target_switcher_controlled_empty_search_ready", events)
        self.assertNotIn("follow_target_fast_rotation_fallback_standard", events)

    def test_fast_rotation_controlled_empty_requires_exact_next_target_row(self) -> None:
        d = FakeDevice()
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {"open_detection_method": "xml"})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner,
            "_fast_rotation_probe_search_surface",
            return_value=_global_search_empty_probe(),
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "tap_account_result", return_value=False
        ) as tap_account, patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ) as open_followers, patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "open_next_target_failed")
        type_search.assert_called_once()
        tap_account.assert_called_once()
        open_followers.assert_not_called()
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_switcher_controlled_empty_search_ready", events)
        self.assertIn("follow_target_switcher_type_next_target_started", events)
        self.assertNotIn("follow_target_switcher_exact_target_row_found", events)

    def test_fast_rotation_local_search_recovers_to_global_without_standard_fallback(
        self,
    ) -> None:
        d = FakeDevice()
        local_probe = {
            "is_global_search": False,
            "is_local_followers_search": True,
            "is_lightweight_search": True,
            "surface_type": "local_followers_search",
            "surface_reason": "followers_list_local_search_surface",
            "duration_ms": 1.0,
        }
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(
            runner, "followers_surface_quick_revalidate", side_effect=[(True, {}), (True, {})]
        ), patch.object(runner, "verify_profile", side_effect=[True, True]), patch.object(
            runner,
            "_fast_rotation_probe_search_surface",
            side_effect=[local_probe, global_probe],
        ), patch.object(
            runner,
            "_fast_rotation_recover_global_search_surface",
            return_value=(True, "ensure_global_search_surface"),
        ) as recover, patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml"}),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        recover.assert_called_once()
        type_search.assert_called_once()

    def test_fast_rotation_search_validation_fail_does_not_type_next_target(self) -> None:
        d = FakeDevice()
        local_probe = {
            "is_global_search": False,
            "is_local_followers_search": True,
            "is_lightweight_search": True,
            "surface_type": "local_followers_search",
            "surface_reason": "followers_list_local_search_surface",
            "duration_ms": 1.0,
        }
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=local_probe
        ), patch.object(
            runner,
            "_fast_rotation_recover_global_search_surface",
            return_value=(False, "global_search_recovery_failed"),
        ), patch.object(
            runner, "type_search", return_value=True
        ) as type_search, patch.object(
            runner, "tap_account_result", return_value=True
        ) as tap_account:
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "back_to_search_not_validated")
        type_search.assert_not_called()
        tap_account.assert_not_called()

    def test_fast_rotation_back_failure_uses_one_proven_canonical_search_reset(self) -> None:
        d = FakeDevice()
        controlled_search = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "is_global_search_empty": True,
            "is_recent_search_surface": False,
            "has_search_bar": True,
            "has_account_results": False,
            "has_explore_grid": False,
            "surface_type": "global_search_empty",
            "surface_reason": "controlled_empty",
        }
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", return_value=True
        ), patch.object(
            runner, "_fast_rotation_back_back_to_global_search", return_value=(False, "back_to_search_not_validated", 2)
        ), patch.object(
            runner, "open_search", return_value=True
        ) as open_search, patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=controlled_search
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml"}),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertIn("canonical_search_reset", result["steps_completed"])
        open_search.assert_called_once_with(d)

    def test_fast_rotation_wrong_result_profile_validation_fails_closed(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", side_effect=[True, False]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner, "open_followers_list_from_profile", return_value=(True, {})
        ) as open_followers:
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "next_profile_not_validated")
        open_followers.assert_not_called()

    def test_fast_rotation_followers_open_fail_returns_stable_reason(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(runner, "followers_surface_quick_revalidate", return_value=(True, {})), patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(False, {"failure_reason": "followers_surface_not_validated"}),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "followers_surface_not_validated")

    def test_fast_rotation_followers_list_strong_open_proof_accepts_own_unified(self) -> None:
        ok, reason, details = runner._fast_rotation_followers_list_strong_open_proof(
            _strong_followers_open_meta("relive.group"),
            to_target="relive.group",
        )
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertEqual(details["open_detection_method"], "own_unified_follow_list")
        self.assertTrue(details["profile_verified"])

    def test_fast_rotation_followers_list_strong_open_proof_rejects_mismatch(self) -> None:
        ok, reason, _details = runner._fast_rotation_followers_list_strong_open_proof(
            _strong_followers_open_meta("relive.group", action_bar_title="other_ct"),
            to_target="relive.group",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "action_bar_title_mismatch")

    def test_fast_rotation_strong_proof_skips_post_open_revalidate(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner, "followers_surface_quick_revalidate", return_value=(True, {})
        ) as reval, patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(reval.call_count, 1)
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_followers_list_proof_accepted", events)
        self.assertNotIn("follow_target_fast_rotation_followers_list_proof_rejected", events)

    def test_fast_rotation_strong_proof_succeeds_when_post_open_revalidate_would_fail(
        self,
    ) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(
            runner,
            "followers_surface_quick_revalidate",
            side_effect=[
                (True, {}),
                (False, {"reason": "time_budget_exceeded"}),
            ],
        ) as reval, patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, _strong_followers_open_meta("source_b")),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(reval.call_count, 1)

    def test_fast_rotation_weak_proof_uses_revalidate_and_can_fail(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "global_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner,
            "followers_surface_quick_revalidate",
            side_effect=[(True, {}), (False, {"reason": "time_budget_exceeded"})],
        ) as reval, patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner,
            "open_followers_list_from_profile",
            return_value=(True, {"open_detection_method": "xml", "profile_verified": True, "source_profile_username": "source_b"}),
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "time_budget_exceeded")
        self.assertEqual(reval.call_count, 2)
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_fast_rotation_followers_list_proof_rejected", events)
        self.assertNotIn("follow_target_fast_rotation_followers_list_proof_accepted", events)

    def test_scan_start_surface_proof_reuses_fresh_strong_followers_list(self) -> None:
        proof = _strong_followers_rotation_proof("source_b")
        # The prior physical run exposed current_screen_guess=likely_profile despite
        # strong own-unified followers signals; strong proof must win this handoff.
        proof["last_poll_snapshot"]["current_screen_guess"] = "likely_profile"
        ok, reason, proof_meta, age_ms = runner._follow_target_scan_start_surface_proof(
            {"fast_target_rotation": {"followers_list_proof": proof}},
            source_profile_username="source_b",
            max_age_ms=15000.0,
        )

        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        self.assertGreaterEqual(age_ms, 0.0)
        self.assertEqual(proof_meta["open_detection_method"], "own_unified_follow_list")

    def test_scan_start_surface_proof_rejects_target_mismatch(self) -> None:
        proof = _strong_followers_rotation_proof("source_b")
        ok, reason, _proof_meta, _age_ms = runner._follow_target_scan_start_surface_proof(
            {"fast_target_rotation": {"followers_list_proof": proof}},
            source_profile_username="source_c",
            max_age_ms=15000.0,
        )

        self.assertFalse(ok)
        self.assertEqual(reason, "source_profile_username_mismatch")

    def test_scan_start_surface_proof_rejects_stale_proof(self) -> None:
        proof = _strong_followers_rotation_proof("source_b", accepted_age_ms=10.0)
        ok, reason, _proof_meta, age_ms = runner._follow_target_scan_start_surface_proof(
            {"fast_target_rotation": {"followers_list_proof": proof}},
            source_profile_username="source_b",
            max_age_ms=1.0,
        )

        self.assertFalse(ok)
        self.assertEqual(reason, "proof_stale")
        self.assertGreater(age_ms, 1.0)

    def test_scan_start_surface_proof_rejects_absent_proof(self) -> None:
        ok, reason, _proof_meta, age_ms = runner._follow_target_scan_start_surface_proof(
            {"fast_target_rotation": {"ok": True}},
            source_profile_username="source_b",
            max_age_ms=15000.0,
        )

        self.assertFalse(ok)
        self.assertEqual(reason, "followers_list_proof_missing")
        self.assertEqual(age_ms, -1.0)

    def test_scan_start_surface_proof_supports_candidate_snapshot_reuse(self) -> None:
        proof = _strong_followers_rotation_proof("source_b")
        reuse_det, reuse_reason = runner._candidate_selection_snapshot_reuse_candidate(
            proof,
            source_profile_username="source_b",
            snapshot_age_ms=500.0,
        )

        self.assertIsNotNone(reuse_det)
        self.assertEqual(reuse_reason, "")
        self.assertEqual(reuse_det["open_detection_method"], "own_unified_follow_list")

    def test_fast_rotation_proof_transmitted_to_next_target_scan(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        fast_rotate = Mock(return_value={
            "ok": True,
            "reason": "ok",
            "from_source_target": "source_one",
            "to_source_target": "source_two",
            "steps_completed": ["back_search", "open_next", "open_followers"],
            "elapsed_ms": 31,
            "followers_list_proof": _strong_followers_rotation_proof("source_two"),
        })

        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            fast_rotate_to_next_target_from_followers=fast_rotate,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=2,
            max_follows_per_target_per_run=1,
        )

        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(engine.calls[1]["start_from_current_followers_list"])
        proof_meta = engine.calls[1]["prevalidated_followers_list_meta"]
        self.assertTrue(proof_meta["fast_target_rotation_prevalidated"])
        self.assertIn("followers_list_proof", proof_meta["fast_target_rotation"])
        self.assertEqual(
            proof_meta["fast_target_rotation"]["followers_list_proof"]["source_profile_username"],
            "source_two",
        )

    def test_budget_one_rotates_across_three_targets(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
        ])
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[
                    target("t1", "source_one", 0),
                    target("t2", "source_two", 1),
                    target("t3", "source_three", 2),
                ],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
                max_follows_per_target_per_run=1,
            )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2", "t3"])
        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [1, 1, 1])
        self.assertEqual([item["follows_completed_count"] for item in result["attempts"]], [1, 1, 1])
        self.assertEqual(result["global_follows_completed"], 3)
        events = [event for _level, event, _kw in logs]
        self.assertGreaterEqual(events.count("follow_target_budget_reached"), 3)
        self.assertIn("follow_target_rotation_requested", events)
        self.assertIn("follow_target_rotation_completed", events)

    def test_fast_rotation_prevalidates_next_target_followers_list(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
        ])
        fast_rotate = Mock(return_value={
            "ok": True,
            "reason": "ok",
            "from_source_target": "source_one",
            "to_source_target": "source_two",
            "steps_completed": ["back_search", "open_followers"],
            "elapsed_ms": 12,
        })
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "source_one", 0),
                target("t2", "source_two", 1),
                target("t3", "source_three", 2),
            ],
            run_followers_list_engine_session=engine,
            fast_rotate_to_next_target_from_followers=fast_rotate,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=1,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2", "t3"])
        self.assertFalse(engine.calls[0].get("start_from_current_followers_list", False))
        self.assertTrue(engine.calls[1]["start_from_current_followers_list"])
        self.assertTrue(engine.calls[2]["start_from_current_followers_list"])
        self.assertEqual(fast_rotate.call_count, 2)
        self.assertEqual(result["global_follows_completed"], 3)

    def test_fast_rotation_failure_falls_back_to_standard_next_target_not_old_target(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 3,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        fast_rotate = Mock(return_value={
            "ok": False,
            "reason": "back_to_search_not_validated",
            "from_source_target": "source_one",
            "to_source_target": "source_two",
            "steps_completed": ["back_profile"],
            "elapsed_ms": 9,
        })
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            result = session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
                run_followers_list_engine_session=engine,
                fast_rotate_to_next_target_from_followers=fast_rotate,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
                max_follows_per_target_per_run=1,
            )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertFalse(engine.calls[1].get("start_from_current_followers_list", False))
        self.assertEqual(result["summary"]["target_id"], "t2")
        self.assertIn("follow_target_fast_rotation_fallback_standard", [event for _level, event, _kw in logs])

    def test_global_cap_one_with_target_budget_two_allows_only_one_follow(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 1,
                "follow_session_outcome": "global_follow_cap_reached",
                "follow_stop_reason": "global_follow_cap_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 1,
                "follow_session_outcome": "follows_completed",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=2,
        )

        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result["global_follows_completed"], 1)
        self.assertEqual(result["summary"]["follow_stop_reason"], "global_follow_cap_reached")

    def test_global_cap_two_with_budget_one_uses_two_targets(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 2,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 2,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 2,
                "follow_session_outcome": "target_budget_reached",
                "follow_stop_reason": "target_budget_reached",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "source_one", 0),
                target("t2", "source_two", 1),
                target("t3", "source_three", 2),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=1,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [1, 1])
        self.assertEqual(result["global_follows_completed"], 2)
        self.assertEqual(result["summary"]["follow_stop_reason"], "global_follow_cap_reached")

    def test_prod_budget_two_allows_two_follows_on_same_target(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=2,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [2, 2])
        self.assertEqual([item["follows_completed_count"] for item in result["attempts"]], [2, 1])

    def test_follow_source_rotation_settings_partial_null_row_uses_safe_fallback(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            session.config,
            "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN",
            2,
        ), patch.object(
            session.config,
            "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN",
            3,
        ), patch.object(
            session.supabase_client,
            "load_account_follow_source_settings",
            return_value={
                "max_follows_per_target_per_run": None,
                "max_targets_per_run": 4,
            },
        ):
            settings = session._resolve_follow_source_rotation_settings("acct")

        self.assertEqual(settings["settings_source"], "account_with_fallback")
        self.assertEqual(settings["max_follows_per_target_per_run"], 2)
        self.assertEqual(settings["max_targets_per_run"], 4)
        self.assertEqual(
            sum(1 for _level, event, _kw in logs if event == "follow_source_rotation_setting_fallback_used"),
            1,
        )

    def test_follow_source_rotation_settings_invalid_zero_values_use_safe_fallback(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            session.config,
            "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN",
            2,
        ), patch.object(
            session.config,
            "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN",
            3,
        ), patch.object(
            session.supabase_client,
            "load_account_follow_source_settings",
            return_value={
                "max_follows_per_target_per_run": 0,
                "max_targets_per_run": -1,
            },
        ):
            settings = session._resolve_follow_source_rotation_settings("acct")

        self.assertEqual(settings["settings_source"], "account_with_fallback")
        self.assertEqual(settings["max_follows_per_target_per_run"], 2)
        self.assertEqual(settings["max_targets_per_run"], 3)

    def test_target_without_candidates_does_not_increment_follows(self) -> None:
        engine = FakeFollowersEngine([
            (66, {
                "follows_completed_count": 0,
                "follow_session_outcome": "no_followable_candidates_bounded_exploration",
                "follow_stop_reason": "no_candidates_after_sparse_scrolls",
            }),
            (0, {
                "follows_completed_count": 1,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=1,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2"])
        self.assertEqual([item["follows_completed_count"] for item in result["attempts"]], [0, 1])
        self.assertFalse(result["all_targets_exhausted"])

    def test_rotation_respects_max_three_targets(self) -> None:
        engine = FakeFollowersEngine([
            (66, {"follows_completed_count": 0, "follow_session_outcome": "no_followable_candidates_bounded_exploration"}),
            (66, {"follows_completed_count": 0, "follow_session_outcome": "no_followable_candidates_bounded_exploration"}),
            (66, {"follows_completed_count": 0, "follow_session_outcome": "no_followable_candidates_bounded_exploration"}),
            (0, {"follows_completed_count": 1, "follow_session_outcome": "follows_completed"}),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "source_one", 0),
                target("t2", "source_two", 1),
                target("t3", "source_three", 2),
                target("t4", "source_four", 3),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
        )

        self.assertEqual([call["target_id"] for call in engine.calls], ["t1", "t2", "t3"])
        self.assertEqual(result["summary"]["follow_stop_reason"], "max_targets_per_run_reached")

    def test_budget_respects_global_follow_cap(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {
                "follows_completed_count": 1,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[
                target("t1", "source_one", 0),
                target("t2", "source_two", 1),
                target("t3", "source_three", 2),
            ],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=2,
        )

        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [2, 2, 1])
        self.assertEqual(sum(item["follows_completed_count"] for item in result["attempts"]), 5)
        self.assertEqual(result["summary"]["follow_stop_reason"], "global_follow_cap_reached")
        self.assertEqual(result["global_follows_completed"], 5)

    def test_mono_target_budget_reached_stops_without_loop(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 2,
                "global_follows_goal_effective": 5,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {"follows_completed_count": 2, "follow_session_outcome": "follows_completed"}),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
            max_follows_per_target_per_run=2,
        )

        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(result["summary"]["follow_stop_reason"], "target_budget_reached")

    def test_non_exhaustion_error_does_not_switch_target(self) -> None:
        engine = FakeFollowersEngine([
            (96, {
                "follows_completed_count": 0,
                "follow_session_outcome": "wrong_surface_abort",
                "follow_stop_reason": "wrong_surface_abort",
            }),
            (0, {"follows_completed_count": 1, "follow_session_outcome": "follows_completed"}),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
        )

        self.assertEqual(result["exit_code"], 96)
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(engine.calls[0]["target_id"], "t1")

    def test_single_target_non_exhausted_matches_p1a_behavior(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=3,
        )

        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["all_targets_exhausted"])
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(engine.calls[0]["target_id"], "t1")

    def test_logs_do_not_include_sensitive_raw_fields(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 1,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        logs: list[tuple[str, str, dict]] = []
        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            session._run_follow_target_rotation(
                object(),
                account_id="acct",
                account_username="account",
                run_id="run",
                follow_targets=[target("t1", "source_one", 0)],
                run_followers_list_engine_session=engine,
                supabase_mode=True,
                warm_session_used=False,
                force_stop_used=False,
                max_targets_per_run=3,
            )

        serialized = repr(logs).lower()
        for forbidden in ["password", "secret", "token", "<node", "xml", "screenshot", "serial", "udid"]:
            self.assertNotIn(forbidden, serialized)

    def test_follow_source_rotation_settings_default_without_supabase_row(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch.object(
            session.supabase_client,
            "load_account_follow_source_settings",
            return_value=None,
        ):
            settings = session._resolve_follow_source_rotation_settings("acct")

        self.assertEqual(settings["settings_source"], "default")
        self.assertEqual(settings["max_follows_per_target_per_run"], 2)
        self.assertEqual(settings["max_targets_per_run"], 3)
        self.assertEqual(settings["bounds"]["max_follows_per_target_per_run"]["max"], 50)
        self.assertEqual(settings["bounds"]["max_targets_per_run"]["max"], 10)

    def test_follow_source_rotation_settings_account_row_overrides_env(self) -> None:
        with patch.dict(os.environ, {
            "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN": "7",
            "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN": "2",
        }, clear=False), patch.object(
            session.supabase_client,
            "load_account_follow_source_settings",
            return_value={
                "max_follows_per_target_per_run": 30,
                "max_targets_per_run": 4,
            },
        ):
            settings = session._resolve_follow_source_rotation_settings("acct")

        self.assertEqual(settings["settings_source"], "account")
        self.assertEqual(settings["max_follows_per_target_per_run"], 30)
        self.assertEqual(settings["max_targets_per_run"], 4)

    def test_follow_source_rotation_contract_logs_default_source(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        rotation_settings = {
            "settings_source": "default",
            "max_follows_per_target_per_run": 2,
            "max_targets_per_run": 3,
        }

        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            emitted = session._log_follow_source_rotation_contract_if_needed(
                account_id="acct-mythyl-like",
                account_username="mythyl_like",
                run_id="run-1",
                rotation_settings=rotation_settings,
                supabase_mode=True,
            )

        self.assertTrue(emitted)
        self.assertEqual(len(logs), 1)
        level, event, fields = logs[0]
        self.assertEqual(level, "warning")
        self.assertEqual(event, "follow_source_rotation_contract_missing_account_settings")
        self.assertEqual(fields["expected_max_follows_per_target_per_run"], 30)
        self.assertEqual(fields["expected_max_targets_per_run"], 4)
        self.assertEqual(fields["actual_settings_source"], "default")
        self.assertEqual(fields["actual_max_follows_per_target_per_run"], 2)
        self.assertEqual(fields["actual_max_targets_per_run"], 3)
        self.assertEqual(fields["account_id"], "acct-mythyl-like")
        self.assertEqual(fields["account_username"], "mythyl_like")
        self.assertFalse(fields["db_mutation_performed"])

    def test_follow_source_rotation_contract_logs_partial_account_fallback(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        rotation_settings = {
            "settings_source": "account_with_fallback",
            "max_follows_per_target_per_run": 2,
            "max_targets_per_run": 4,
        }

        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            emitted = session._log_follow_source_rotation_contract_if_needed(
                account_id="acct",
                account_username="account",
                run_id="run",
                rotation_settings=rotation_settings,
                supabase_mode=True,
            )

        self.assertTrue(emitted)
        self.assertEqual(logs[0][1], "follow_source_rotation_contract_missing_account_settings")
        self.assertEqual(logs[0][2]["actual_settings_source"], "account_with_fallback")
        self.assertEqual(logs[0][2]["actual_max_follows_per_target_per_run"], 2)
        self.assertEqual(logs[0][2]["actual_max_targets_per_run"], 4)

    def test_follow_source_rotation_contract_accepts_account_30_4(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        rotation_settings = {
            "settings_source": "account",
            "max_follows_per_target_per_run": 30,
            "max_targets_per_run": 4,
        }

        with patch.object(session, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            emitted = session._log_follow_source_rotation_contract_if_needed(
                account_id="acct",
                account_username="account",
                run_id="run",
                rotation_settings=rotation_settings,
                supabase_mode=True,
            )

        self.assertFalse(emitted)
        self.assertEqual(logs, [])

    def test_follow_source_rotation_settings_env_fallback_when_no_account_row(self) -> None:
        with patch.dict(os.environ, {
            "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN": "8",
            "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN": "4",
        }, clear=False), patch.object(
            session.config,
            "FOLLOW_TARGET_MAX_FOLLOWS_PER_TARGET_PER_RUN",
            8,
        ), patch.object(
            session.config,
            "FOLLOW_TARGET_ROTATION_MAX_TARGETS_PER_RUN",
            4,
        ), patch.object(
            session.supabase_client,
            "load_account_follow_source_settings",
            return_value=None,
        ):
            settings = session._resolve_follow_source_rotation_settings("acct")

        self.assertEqual(settings["settings_source"], "env")
        self.assertEqual(settings["max_follows_per_target_per_run"], 8)
        self.assertEqual(settings["max_targets_per_run"], 4)

    def test_follow_source_rotation_allows_prod_candidate_budget_without_default_change(self) -> None:
        engine = FakeFollowersEngine([
            (0, {
                "follows_completed_count": 30,
                "global_follows_goal_effective": 35,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
            (0, {
                "follows_completed_count": 5,
                "global_follows_goal_effective": 35,
                "follow_session_outcome": "follows_completed",
                "follow_stop_reason": "",
            }),
        ])
        result = session._run_follow_target_rotation(
            object(),
            account_id="acct",
            account_username="account",
            run_id="run",
            follow_targets=[target("t1", "source_one", 0), target("t2", "source_two", 1)],
            run_followers_list_engine_session=engine,
            supabase_mode=True,
            warm_session_used=False,
            force_stop_used=False,
            max_targets_per_run=4,
            max_follows_per_target_per_run=30,
        )

        self.assertEqual([call["target_follow_budget"] for call in engine.calls], [30, 5])
        self.assertEqual(result["summary"]["follow_stop_reason"], "global_follow_cap_reached")


class FollowTargetRotationPendingTests(unittest.TestCase):
    def setUp(self) -> None:
        runner.reset_follow_target_rotation_pending()

    def test_pre_follow_gap_log_emits_expected_fields_without_secrets(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(
            runner,
            "log",
            side_effect=lambda level, event, **kw: logs.append((level, event, kw)),
        ):
            runner._pre_follow_gap_log(
                "pre_follow_gap_checkpoint",
                target_username="ct_one",
                candidate_username="cand_one",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                phase="social_memory_guard",
                duration_ms=12.34,
                probe_count=2,
                used_cached_context=True,
                fallback_used=False,
                surface_type="candidate_profile",
                safe_to_tap=True,
                follow_state="follow",
                pending_state=False,
                is_private=False,
                reason="unit",
                auth_token="should_not_log",
                password="should_not_log",
                client_secret="should_not_log",
            )

        self.assertEqual(len(logs), 1)
        _level, event, fields = logs[0]
        self.assertEqual(event, "pre_follow_gap_checkpoint")
        for key in (
            "target_username",
            "candidate_username",
            "phase",
            "duration_ms",
            "probe_count",
            "used_cached_context",
            "fallback_used",
            "surface_type",
            "safe_to_tap",
            "follow_state",
            "pending_state",
            "is_private",
            "reason",
        ):
            self.assertIn(key, fields)
        self.assertNotIn("auth_token", fields)
        self.assertNotIn("password", fields)
        self.assertNotIn("client_secret", fields)

    def test_private_skip_fast_path_detects_and_returns_before_follow(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        returns: list[tuple[object, str, str]] = []

        def return_func(d: object, source: str, pkg: str) -> tuple[bool, str]:
            returns.append((d, source, pkg))
            return True, "direct_back_to_followers_list"

        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            return_value={
                "reject": True,
                "private_profile_detected": True,
                "detection_method": "ui_textContains_this_account_private_en",
                "confidence": 0.93,
                "probe_ms": 18.0,
                "hierarchy_fallback_used": False,
                "reason": "candidate_rejected_private_account",
            },
        ) as probe, patch.object(
            runner,
            "mark_visual_follow_target_processed",
        ) as mark_processed, patch.object(
            runner,
            "perform_follow_safe",
        ) as perform_follow, patch.object(
            runner,
            "log",
            side_effect=lambda level, event, **kw: logs.append((level, event, kw)),
        ):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="private_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                pkg="com.instagram.android",
                run_id="run",
                source_account_context="acct",
                return_func=return_func,
            )

        self.assertTrue(out["handled"])
        self.assertTrue(out["return_ok"])
        probe.assert_called_once()
        mark_processed.assert_called_once()
        perform_follow.assert_not_called()
        self.assertEqual(returns, [(returns[0][0], "ct_one", "com.instagram.android")])
        events = [event for _level, event, _kw in logs]
        self.assertLess(events.index("private_skip_fast_path_detected"), events.index("private_skip_fast_path_return_started"))
        self.assertIn("private_skip_fast_path_return_completed", events)
        completed = [kw for _level, event, kw in logs if event == "private_skip_fast_path_completed"][-1]
        self.assertEqual(completed["private_signal"], "ui_textContains_this_account_private_en")
        self.assertTrue(completed["safe_to_skip"])
        self.assertTrue(completed["return_ok"])

    def test_private_skip_fast_path_non_private_falls_back_without_return(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            return_value={
                "reject": False,
                "private_profile_detected": False,
                "detection_method": "none",
                "confidence": 0.0,
                "probe_ms": 11.0,
                "hierarchy_fallback_used": True,
                "reason": "private_not_detected",
            },
        ), patch.object(
            runner,
            "log",
            side_effect=lambda level, event, **kw: logs.append((level, event, kw)),
        ):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="public_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                return_func=Mock(side_effect=AssertionError("return should not run")),
            )

        self.assertFalse(out["handled"])
        events = [event for _level, event, _kw in logs]
        self.assertIn("private_skip_fast_path_rejected", events)
        rejected = [kw for _level, event, kw in logs if event == "private_skip_fast_path_rejected"][-1]
        self.assertTrue(rejected["fallback_used"])
        self.assertFalse(rejected["safe_to_skip"])

    def test_private_skip_fast_path_public_mono_capture_avoids_golden_probe(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        mono = {
            "ok": True,
            "duration_ms": 25.0,
            "exact_identity": True,
            "profile_surface": True,
            "follow_cta_positive": True,
            "package_exact": True,
            "activity": "ProfileActivity",
            "public_profile_proven": True,
            "private_probe_payload": {
                "private_profile_detected": False,
                "public_profile_proven": True,
                "public_profile_proof_method": "single_xml_profile_tabs",
                "detection_method": "single_xml_positive_profile_surface",
            },
        }
        with patch(
            "follow_60s_canary.enabled", return_value=True
        ), patch(
            "follow60_ordering_v2_shadow.enabled_for_account", return_value=True
        ), patch.object(
            runner, "acquire_pre_follow_mono_capture", return_value=mono
        ) as capture, patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            side_effect=AssertionError("Golden private probe must not run"),
        ), patch.object(
            runner,
            "log",
            side_effect=lambda level, event, **kw: logs.append((level, event, kw)),
        ):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="public_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                pkg="com.instagram.android",
            )

        self.assertFalse(out["handled"])
        self.assertIs(out["mono_capture"], mono)
        capture.assert_called_once()
        self.assertTrue(
            capture.call_args.kwargs["prepare_ordering_v2_evidence"]
        )
        used = [
            kw
            for _level, event, kw in logs
            if event == "pre_follow_mono_capture_public_reused"
        ][-1]
        self.assertFalse(used["fallback_used"])

    def test_private_skip_fast_path_ambiguous_signal_falls_back(self) -> None:
        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            return_value={
                "reject": False,
                "private_profile_detected": True,
                "detection_method": "hierarchy:account_is_private",
                "confidence": 0.79,
                "probe_ms": 20.0,
                "hierarchy_fallback_used": True,
                "reason": "private_not_detected",
            },
        ), patch.object(runner, "log"):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="maybe_private",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                return_func=Mock(side_effect=AssertionError("return should not run")),
            )

        self.assertFalse(out["handled"])
        self.assertEqual(out["reason"], "private_not_detected")

    def test_private_skip_fast_path_profile_mismatch_fails_safe_without_probe(self) -> None:
        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
        ) as probe, patch.object(runner, "log"):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="wrong_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                profile_username_matches=False,
                return_func=Mock(side_effect=AssertionError("return should not run")),
            )

        self.assertFalse(out["handled"])
        self.assertEqual(out["reason"], "profile_username_mismatch")
        probe.assert_not_called()

    def test_private_skip_fast_path_private_setting_off_uses_fallback(self) -> None:
        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
        ) as probe, patch.object(runner, "log"):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="private_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=False,
                profile_already_open=True,
                return_func=Mock(side_effect=AssertionError("return should not run")),
            )

        self.assertFalse(out["handled"])
        self.assertEqual(out["reason"], "private_follow_allowed_by_setting")
        probe.assert_not_called()

    def test_private_skip_fast_path_caller_uses_account_id_kwarg(self) -> None:
        src = inspect.getsource(runner._run_followers_list_engine_session)
        self.assertIn("_private_skip_fast_path_handle(", src)
        self.assertIn('source_account_context=str(account_id or "")', src)
        self.assertNotIn('source_account_context=str(source_account_context or "")', src)

    def test_private_skip_fast_path_return_fail_recovery_succeeds(self) -> None:
        device = FakeDevice()
        with patch.object(
            runner,
            "verify_followers_list_surface_is_ct_account",
            side_effect=[False, True],
        ) as verify, patch.object(
            runner,
            "_ct_return_followers_list_or_canonical_reset",
        ) as reset, patch.object(
            runner,
            "_reenter_ct_followers_list_after_canonical_reset",
        ) as reenter:
            ok = runner._recover_ct_followers_list_after_private_skip(
                device,
                source_profile_username="ct_one",
                pkg="com.instagram.android",
                account_id="acct-1",
                candidate_username="private_user",
            )

        self.assertTrue(ok)
        self.assertEqual(verify.call_count, 2)
        reset.assert_called_once()
        reenter.assert_not_called()

    def test_private_skip_fast_path_return_fail_recovery_uses_reenter(self) -> None:
        device = FakeDevice()
        with patch.object(
            runner,
            "verify_followers_list_surface_is_ct_account",
            return_value=False,
        ), patch.object(
            runner,
            "_ct_return_followers_list_or_canonical_reset",
        ) as reset, patch.object(
            runner,
            "_reenter_ct_followers_list_after_canonical_reset",
            return_value=True,
        ) as reenter:
            ok = runner._recover_ct_followers_list_after_private_skip(
                device,
                source_profile_username="ct_one",
                pkg="com.instagram.android",
                account_id="acct-1",
                candidate_username="private_user",
            )

        self.assertTrue(ok)
        reset.assert_called_once()
        reenter.assert_called_once()

    def test_private_skip_fast_path_return_exception_not_success(self) -> None:
        logs: list[tuple[str, str, dict]] = []

        def return_func(_d: object, _src: str, _pkg: str) -> tuple[bool, str]:
            raise RuntimeError("return blew up")

        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            return_value={
                "reject": True,
                "private_profile_detected": True,
                "detection_method": "ui_textContains_this_account_private_en",
                "confidence": 0.93,
                "probe_ms": 18.0,
                "hierarchy_fallback_used": False,
                "reason": "candidate_rejected_private_account",
            },
        ), patch.object(
            runner,
            "mark_visual_follow_target_processed",
        ), patch.object(
            runner,
            "log",
            side_effect=lambda level, event, **kw: logs.append((level, event, kw)),
        ):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="private_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                return_func=return_func,
            )

        self.assertTrue(out["handled"])
        self.assertFalse(out["return_ok"])
        completed = [kw for _level, event, kw in logs if event == "private_skip_fast_path_completed"][-1]
        self.assertFalse(completed["return_ok"])
        self.assertTrue(completed["safe_to_skip"])

    def test_private_skip_fast_path_no_follow_tap_on_private(self) -> None:
        with patch.object(
            runner,
            "visual_candidate_pre_follow_private_gate",
            return_value={
                "reject": True,
                "private_profile_detected": True,
                "detection_method": "ui_textContains_this_account_private_en",
                "confidence": 0.93,
                "probe_ms": 18.0,
                "hierarchy_fallback_used": False,
                "reason": "candidate_rejected_private_account",
            },
        ), patch.object(
            runner,
            "mark_visual_follow_target_processed",
        ), patch.object(
            runner,
            "perform_follow_safe",
        ) as perform_follow, patch.object(
            runner,
            "log",
        ):
            out = runner._private_skip_fast_path_handle(
                FakeDevice(),
                target_username="ct_one",
                candidate_username="private_user",
                source_profile_username="ct_one",
                visual_candidate_id="vc-1",
                dont_follow_private_accounts=True,
                profile_already_open=True,
                return_func=lambda _d, _src, _pkg: (True, "back"),
            )

        self.assertTrue(out["handled"])
        self.assertEqual(out["reason"], "private_account")
        perform_follow.assert_not_called()

    def test_rotation_pending_set_and_scoped_to_target(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            runner.set_follow_target_rotation_pending(
                target_username="ct_one",
                reason="target_budget_reached_after_follow_count",
                target_follow_count=1,
                max_follows_per_target_per_run=1,
                global_follow_remaining=1,
                candidate_username="cand_one",
            )
        state = runner.get_follow_target_rotation_pending_state()
        self.assertTrue(state["rotation_pending"])
        self.assertEqual(state["target_username"], "ct_one")
        self.assertEqual(state["target_follow_count"], 1)
        self.assertTrue(runner.is_follow_target_rotation_pending(target_username="ct_one"))
        self.assertFalse(runner.is_follow_target_rotation_pending(target_username="ct_two"))
        self.assertIn("follow_target_rotation_pending_set", [event for _level, event, _kw in logs])

    def test_rotation_pending_block_logs_click(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner.set_follow_target_rotation_pending(
            target_username="ct_one",
            reason="test",
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            blocked = runner._follow_target_rotation_pending_block(
                action="open_profile",
                target_username="ct_one",
                candidate_username="cand_two",
                reason="rotation_pending_before_open_follower_profile",
            )
        self.assertTrue(blocked)
        self.assertIn(
            "follow_target_candidate_click_blocked_rotation_pending",
            [event for _level, event, _kw in logs],
        )

    def test_should_stop_for_target_budget_guard(self) -> None:
        self.assertTrue(runner.should_stop_for_target_follow_budget(1, 1))
        self.assertFalse(runner.should_stop_for_target_follow_budget(1, 2))
        self.assertFalse(runner.should_stop_for_target_follow_budget(0, 1))

    def test_rotation_pending_not_set_twice(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            runner.set_follow_target_rotation_pending(target_username="ct_one", reason="first")
            runner.set_follow_target_rotation_pending(target_username="ct_one", reason="second")
        self.assertEqual(
            [event for _level, event, _kw in logs].count("follow_target_rotation_pending_set"),
            1,
        )

    def test_rotation_pending_blocks_scan_action(self) -> None:
        runner.set_follow_target_rotation_pending(target_username="ct_one", reason="budget")
        with patch.object(runner, "log") as mock_log:
            blocked = runner._follow_target_rotation_pending_block(
                action="scan",
                target_username="ct_one",
                reason="rotation_pending_before_candidate_selection",
            )
        self.assertTrue(blocked)
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args[0][1], "follow_target_candidate_scan_blocked_rotation_pending")

    def test_rotation_pending_no_block_when_under_budget(self) -> None:
        self.assertFalse(runner.should_stop_for_target_follow_budget(1, 2))
        self.assertFalse(runner.is_follow_target_rotation_pending(target_username="ct_one"))
        self.assertFalse(
            runner._follow_target_rotation_pending_block(
                action="scan",
                target_username="ct_one",
                reason="under_budget",
            )
        )

    def test_snapshot_invalidation_clears_picker_refresh(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        visual_state = {
            "post_return_picker_refresh_pending": True,
            "post_return_picker_refresh_meta": {"username": "cand_two"},
        }
        open_meta: dict = {"injection_evidence": {"rows": [1]}}
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner, "invalidate_followers_injection_evidence"
        ) as invalidate:
            runner._invalidate_follow_target_snapshot_after_budget(
                open_meta,
                visual_state,
                source_profile_username="ct_one",
                reason="target_budget_reached",
            )
        self.assertFalse(visual_state.get("post_return_picker_refresh_pending"))
        self.assertNotIn("post_return_picker_refresh_meta", visual_state)
        invalidate.assert_called_once()
        self.assertIn(
            "follow_target_snapshot_invalidated_budget_reached",
            [event for _level, event, _kw in logs],
        )

    def test_fast_rotation_precheck_accepts_committed_followers_list(self) -> None:
        d = FakeDevice()
        global_probe = {
            "is_global_search": False,
            "is_recent_search_surface": True,
            "is_local_followers_search": False,
            "is_lightweight_search": True,
            "surface_type": "recent_search",
            "surface_reason": "ok",
            "duration_ms": 1.0,
        }
        with patch.object(
            runner, "followers_session_list_committed_open_for", return_value=True
        ) as committed, patch.object(
            runner, "followers_session_committed_open_age_ms", return_value=120.0
        ), patch.object(
            runner, "followers_session_committed_meta", return_value={"followers_list_committed_source": "post_follow"}
        ), patch.object(
            runner, "followers_surface_quick_revalidate", return_value=(True, {"open_detection_method": "xml"})
        ) as reval, patch.object(
            runner, "verify_profile", side_effect=[True, True]
        ), patch.object(
            runner, "_fast_rotation_probe_search_surface", return_value=global_probe
        ), patch.object(
            runner, "type_search", return_value=True
        ), patch.object(
            runner, "open_accounts_tab", return_value=False
        ), patch.object(
            runner, "tap_account_result", return_value=True
        ), patch.object(
            runner, "open_followers_list_from_profile", return_value=(True, {"open_detection_method": "own_unified_follow_list"})
        ):
            result = runner.fast_rotate_to_next_target_from_followers(
                d,
                account_id="acct",
                run_id="run",
                from_source_target="source_a",
                to_source_target="source_b",
            )

        self.assertTrue(result["ok"])
        committed.assert_called_with("source_a")
        self.assertEqual(reval.call_count, 1)
        self.assertEqual(reval.call_args_list[0].kwargs.get("source_profile_username"), "source_b")
        self.assertEqual(d.presses, ["back", "back"])


class DeferredPostReturnPersistTests(unittest.TestCase):
    def setUp(self) -> None:
        self._outbox_tmp = tempfile.TemporaryDirectory()
        self._outbox_env = patch.dict(
            os.environ,
            {"WORKER_DEFERRED_PROJECTION_OUTBOX_PATH": os.path.join(self._outbox_tmp.name, "outbox.sqlite3")},
        )
        self._outbox_env.start()
        runner._DEFERRED_FOLLOW_ACTION_LOG_FLUSHES.clear()
        runner._DEFERRED_POST_RETURN_PERSIST_STEPS.clear()

    def tearDown(self) -> None:
        runner._DEFERRED_FOLLOW_ACTION_LOG_FLUSHES.clear()
        runner._DEFERRED_POST_RETURN_PERSIST_STEPS.clear()
        self._outbox_env.stop()
        self._outbox_tmp.cleanup()

    def test_follow_settings_revision_retries_then_returns_canonical_updated_at(self) -> None:
        with patch.object(
            runner.supabase_client,
            "get_account_unfollow_settings",
            side_effect=[RuntimeError("transient"), {"updated_at": "2026-07-28T23:57:34+00:00"}],
        ) as load, patch.object(runner.time, "sleep") as sleep, patch.object(
            runner, "log"
        ):
            revision = runner._load_follow_persistence_settings_revision(
                TEST_CANARY_ACCOUNT_ID
            )

        self.assertEqual(revision, "2026-07-28T23:57:34+00:00")
        self.assertEqual(load.call_count, 2)
        sleep.assert_called_once_with(0.15)

    def test_follow_settings_revision_missing_fails_closed(self) -> None:
        with patch.object(
            runner.supabase_client,
            "get_account_unfollow_settings",
            return_value={"unfollow_enabled": True},
        ), patch.object(runner.time, "sleep"), patch.object(runner, "log"):
            revision = runner._load_follow_persistence_settings_revision(
                TEST_CANARY_ACCOUNT_ID,
                max_attempts=2,
            )

        self.assertIsNone(revision)

    def test_follow_persistence_request_id_accepts_only_matching_dispatcher_binding(self) -> None:
        with patch.object(runner, "_CURRENT_RUN_REQUEST_ID", "dispatcher-request"), patch.object(
            runner,
            "_CURRENT_FOLLOW_PERSISTENCE_RUN_BINDING",
            {"request_id": "dispatcher-request"},
        ):
            request_id = runner._resolve_follow_persistence_request_id("dispatcher-request")

        self.assertEqual(request_id, "dispatcher-request")

    def test_follow_persistence_request_id_rejects_engine_mismatch(self) -> None:
        with patch.object(runner, "_CURRENT_RUN_REQUEST_ID", "dispatcher-request"), patch.object(
            runner,
            "_CURRENT_FOLLOW_PERSISTENCE_RUN_BINDING",
            {"request_id": "dispatcher-request"},
        ):
            with self.assertRaisesRegex(RuntimeError, "request_id_binding_mismatch"):
                runner._resolve_follow_persistence_request_id("engine-request")

    def test_follow_persistence_request_id_falls_back_to_dispatcher_binding(self) -> None:
        with patch.object(runner, "_CURRENT_RUN_REQUEST_ID", "dispatcher-request"), patch.object(
            runner, "_CURRENT_FOLLOW_PERSISTENCE_RUN_BINDING", None
        ):
            request_id = runner._resolve_follow_persistence_request_id(None)

        self.assertEqual(request_id, "dispatcher-request")

    def test_follow_persistence_request_id_missing_still_fails_closed(self) -> None:
        with patch.object(runner, "_CURRENT_RUN_REQUEST_ID", None), patch.object(
            runner, "_CURRENT_FOLLOW_PERSISTENCE_RUN_BINDING", None
        ):
            request_id = runner._resolve_follow_persistence_request_id(None)

        self.assertEqual(request_id, "")

    def test_same_ct_audits_spool_on_stop_without_sending_synchronously(self) -> None:
        source = inspect.getsource(runner._run_followers_list_engine_session)
        node = next(
            n for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.FunctionDef) and n.name == "_eng_log"
        )
        synchronous = Mock()
        namespace = dict(
            supabase_mode=True, run_id="run", account_id="acct", source_profile_username="ct",
            target_id="target", _safe_supabase_call=synchronous,
            _schedule_deferred_post_return_supabase_step=runner._schedule_deferred_post_return_supabase_step,
        )
        exec(compile(ast.Module(body=[node], type_ignores=[]), "signed_engine_audit", "exec"), namespace)
        audits = [
            ("followers_list_recovered", "success", "return_after_follower"),
            ("follow_target_budget_check", "info", "before_candidate_selection"),
            ("followers_loop_iteration", "info", "followers_loop_iteration"),
        ]
        with (
            patch.object(runner, "_DEFERRED_POST_RETURN_PERSIST_STEPS", []),
            patch.object(runner, "_DEFERRED_FOLLOW_ACTION_LOG_FLUSHES", []),
            patch.object(runner.deferred_projection_outbox, "enqueue", side_effect=len) as enqueue,
            patch.object(runner, "log") as logfile,
        ):
            for kind, status, message in audits:
                namespace["_eng_log"](kind, status, message, {"test": True}, defer_after_return_ack=True)
            synchronous.assert_not_called()
            logfile.assert_not_called()
            runner._spool_noncritical_deferred_projections(reason="manual_stop")
            records = enqueue.call_args.args[0]
            self.assertEqual(len(records), 3)
            for row, (kind, status, message) in zip(records, audits):
                self.assertEqual(row["kind"], "supabase_step")
                self.assertEqual(row["payload"]["fn_name"], "insert_action_log")
                self.assertEqual(row["payload"]["kwargs"], dict(
                    run_id="run", account_id="acct", target_username="ct",
                    action_type=kind, status=status, message=message,
                    payload={"source_profile_username": "ct", "target_id": "target",
                             "source_account_context": "acct", "test": True},
                ))
            self.assertEqual(runner._pending_deferred_follow_action_log_count(), 0)
            namespace["_eng_log"]("followers_list_engine_return_failed", "failed", "unsafe", {})
            synchronous.assert_called_once()

    def test_deferred_action_logs_spool_before_completed_status(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_follow_action_log_flush(
            events=[("follow_tap_sent", {"safe": True})],
            run_id="run",
            account_id="acct",
            target_username="cand_one",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            supabase_mode=True,
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "insert_action_log", return_value={"ok": True}
        ) as insert_log, patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        insert_log.assert_not_called()
        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "completed")
        events = [event for _level, event, _kw in logs]
        self.assertIn("terminal_deferred_projection_spooled", events)
        self.assertIn("run_status_updated", events)

    def test_deferred_action_logs_do_not_wait_for_remote_return(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_follow_action_log_flush(
            events=[("follow_tap_sent", {"safe": True})],
            run_id="run",
            account_id="acct",
            target_username="cand_one",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            supabase_mode=True,
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "insert_action_log", return_value=None
        ), patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "completed")
        events = [event for _level, event, _kw in logs]
        self.assertIn("terminal_deferred_projection_spooled", events)
        self.assertNotIn("post_return_deferred_persist_started", events)

    def test_terminal_status_does_not_wait_on_an_eleven_second_projection(self) -> None:
        runner._schedule_deferred_post_return_supabase_step(
            step="record_post_like_interaction_success",
            fn_name="record_post_like_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            run_id="run",
            account_id="acct",
        )

        def slow_projection(*_args, **_kwargs):
            time.sleep(11)

        with patch.object(
            runner.supabase_client,
            "record_post_like_interaction_success",
            side_effect=slow_projection,
            create=True,
        ) as projection, patch.object(
            runner.supabase_client,
            "update_run_status",
            return_value={"ok": True},
        ):
            started = time.monotonic()
            status = runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )
            elapsed = time.monotonic() - started

        self.assertEqual(status, "completed")
        self.assertLess(elapsed, 1.0)
        projection.assert_not_called()

    def test_deferred_action_log_failure_spools_without_changing_completed_status(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_follow_action_log_flush(
            events=[("follow_tap_sent", {"safe": True})],
            run_id="run",
            account_id="acct",
            target_username="cand_one",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            supabase_mode=True,
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "insert_action_log", side_effect=RuntimeError("boom")
        ), patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "completed")
        events = [event for _level, event, _kw in logs]
        self.assertNotIn("post_return_deferred_persist_failed", events)
        self.assertIn("terminal_deferred_projection_spooled", events)

    def test_local_outbox_failure_never_blocks_terminal_status(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_follow_action_log_flush(
            events=[("follow_tap_sent", {"safe": True})],
            run_id="run",
            account_id="acct",
            target_username="cand_one",
            supabase_mode=True,
        )
        with patch.object(
            runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))
        ), patch.object(
            runner.deferred_projection_outbox, "enqueue", side_effect=OSError("disk unavailable")
        ), patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            status = runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        self.assertEqual(status, "completed")
        update_status.assert_called_once()
        self.assertEqual(runner._pending_deferred_follow_action_log_count(), 0)
        self.assertIn(
            "terminal_deferred_projection_spool_failed",
            [event for _level, event, _kw in logs],
        )

    def test_deferred_post_return_step_spools_before_completed_status(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_post_return_supabase_step(
            step="record_mute_interaction_success",
            fn_name="record_mute_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            kwargs={"run_id": "run", "muted_posts": True, "muted_stories": True},
            run_id="run",
            account_id="acct",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            reason="test",
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "record_mute_interaction_success", return_value={"ok": True}, create=True
        ) as mute_persist, patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        mute_persist.assert_not_called()
        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "completed")
        events = [event for _level, event, _kw in logs]
        self.assertIn("terminal_deferred_projection_spooled", events)

    def test_deferred_post_return_step_failure_spools_without_changing_completed_status(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_post_return_supabase_step(
            step="record_post_like_interaction_success",
            fn_name="record_post_like_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            kwargs={"run_id": "run", "liked_count": 1},
            run_id="run",
            account_id="acct",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            reason="test",
        )
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "record_post_like_interaction_success", side_effect=RuntimeError("boom"), create=True
        ), patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="completed",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={},
            )

        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "completed")
        events = [event for _level, event, _kw in logs]
        self.assertNotIn("post_return_deferred_step_failed", events)
        self.assertIn("terminal_deferred_projection_spooled", events)

    def test_post_return_background_flush_is_nonblocking_and_terminal_does_not_duplicate(self) -> None:
        persist_started = threading.Event()
        release_persist = threading.Event()
        runner._schedule_deferred_post_return_supabase_step(
            step="record_post_like_interaction_success",
            fn_name="record_post_like_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            kwargs={"run_id": "run", "liked_count": 1},
            run_id="run",
            account_id="acct",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            reason="return_ct_stable_live_projection",
        )

        def persist(*_args, **_kwargs):
            persist_started.set()
            self.assertTrue(release_persist.wait(timeout=2.0))
            return {"_supabase_call_ok": True}

        with patch.object(runner, "_timed_safe_supabase_call", side_effect=persist) as persist_call:
            started_at = time.perf_counter()
            thread = runner._start_deferred_post_return_background_flush(
                reason="return_ct_stable_live_projection"
            )
            elapsed = time.perf_counter() - started_at
            self.assertIsNotNone(thread)
            self.assertLess(elapsed, 0.1)
            self.assertTrue(persist_started.wait(timeout=1.0))
            release_persist.set()
            thread.join(timeout=2.0)
            self.assertFalse(thread.is_alive())

            self.assertTrue(
                runner._flush_deferred_post_return_supabase_steps(
                    reason="run_terminal_status_completed"
                )
            )

        persist_call.assert_called_once()
        self.assertEqual(runner._pending_deferred_follow_action_log_count(), 0)

    def test_stopped_status_spools_deferred_verified_post_like(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_post_return_supabase_step(
            step="record_post_like_interaction_success",
            fn_name="record_post_like_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            kwargs={"run_id": "run", "liked_count": 1},
            run_id="run",
            account_id="acct",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            reason="post_like_persist_can_flush_before_completed",
            log_record_count=1,
            success_event="post_likes_persisted",
            success_payload={"target_username": "cand_one", "liked_count": 1},
        )

        with patch.object(
            runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))
        ), patch.object(
            runner.supabase_client,
            "record_post_like_interaction_success",
            return_value={"ok": True},
            create=True,
        ) as like_persist, patch.object(
            runner.supabase_client, "update_run_status", return_value={"ok": True}
        ) as update_status:
            runner._update_run_status_safe(
                run_id="run",
                status="stopped",
                totals={"total": 1, "success": 1, "failed": 0},
                performance_summary={"reason": "manual_stop_graceful_flush_completed"},
            )

        like_persist.assert_not_called()
        update_status.assert_called_once()
        self.assertEqual(update_status.call_args.kwargs["status"], "stopped")
        events = [event for _level, event, _kw in logs]
        self.assertIn("terminal_deferred_projection_spooled", events)

    def test_manual_stop_flush_logs_post_like_persisted_before_stop(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        runner._schedule_deferred_post_return_supabase_step(
            step="record_post_like_interaction_success",
            fn_name="record_post_like_interaction_success",
            args=("acct", "cand_one", "ct_one"),
            kwargs={"run_id": "run", "liked_count": 1},
            run_id="run",
            account_id="acct",
            source_profile_username="ct_one",
            candidate_username="cand_one",
            reason="post_like_persist_can_flush_before_completed",
            log_record_count=1,
        )

        with patch.object(
            runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))
        ), patch.object(
            runner.supabase_client,
            "record_post_like_interaction_success",
            return_value={"ok": True},
            create=True,
        ) as like_persist:
            ok = runner._flush_deferred_persists_for_manual_stop(
                run_id="run",
                account_id="acct",
                signal_number=15,
            )

        self.assertTrue(ok)
        like_persist.assert_called_once()
        events = [event for _level, event, _kw in logs]
        self.assertIn("manual_stop_graceful_flush_started", events)
        self.assertIn("manual_stop_graceful_flush_completed", events)
        self.assertIn("post_like_verified_persisted_before_stop", events)

    def test_manual_stop_replays_only_physically_verified_follow_intent(self) -> None:
        intents = [
            {
                "stage": "follow_physically_verified",
                "action_id": "action-verified",
                "candidate_username": "cand_verified",
                "source_ct_username": "ct_one",
                "source_target_id": "target-one",
                "request_id": "request-one",
                "settings_revision": "revision-one",
                "followed_at": "2026-07-31T00:00:00+00:00",
            },
            {
                "stage": "prepared_before_follow_tap",
                "action_id": "action-prepared",
                "candidate_username": "cand_not_verified",
            },
        ]
        with patch.object(
            runner.follow_persistence_intent,
            "load_nonterminal_intents",
            return_value=intents,
        ), patch.object(
            runner, "_follow60_canary_enabled_for_account", return_value=True
        ), patch.object(
            runner,
            "_persist_verified_follow_success_to_supabase",
            return_value=True,
        ) as persist, patch.object(runner, "log"):
            ok = runner._persist_verified_follow_intents_for_manual_stop(
                supabase_mode=True,
                run_id="run",
                account_id=TEST_CANARY_ACCOUNT_ID,
            )

        self.assertTrue(ok)
        persist.assert_called_once()
        self.assertEqual(persist.call_args.kwargs["follower_un"], "cand_verified")
        self.assertEqual(
            persist.call_args.kwargs["phase"], "manual_stop_before_terminal_status"
        )
        self.assertTrue(persist.call_args.kwargs["defer_source_follow_success"])

    def test_manual_stop_verified_follow_replay_failure_is_not_reported_safe(self) -> None:
        with patch.object(
            runner.follow_persistence_intent,
            "load_nonterminal_intents",
            return_value=[
                {
                    "stage": "follow_physically_verified",
                    "action_id": "action-verified",
                    "candidate_username": "cand_verified",
                    "source_ct_username": "ct_one",
                }
            ],
        ), patch.object(
            runner, "_follow60_canary_enabled_for_account", return_value=True
        ), patch.object(
            runner,
            "_persist_verified_follow_success_to_supabase",
            return_value=False,
        ), patch.object(runner, "log"):
            ok = runner._persist_verified_follow_intents_for_manual_stop(
                supabase_mode=True,
                run_id="run",
                account_id=TEST_CANARY_ACCOUNT_ID,
            )

        self.assertFalse(ok)

    def test_canary_keeps_local_follow_intent_when_rpc_v1_is_off(self) -> None:
        with patch.object(
            runner, "follow_persistence_rpc_v1_enabled", return_value=False
        ), patch.object(
            runner, "_follow60_canary_enabled_for_account",
            side_effect=lambda account_id: account_id == TEST_CANARY_ACCOUNT_ID,
        ):
            self.assertTrue(
                runner._follow_persistence_intent_enabled_for_account(
                    TEST_CANARY_ACCOUNT_ID
                )
            )
            self.assertFalse(
                runner._follow_persistence_intent_enabled_for_account("other-account")
            )

    def test_canary_manual_stop_rpc_replay_closes_verified_intent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ,
            {
                "FOLLOW_PERSISTENCE_INTENT_ROOT": tmp,
                "FOLLOW_PERSISTENCE_RPC_V1_ENABLED": "false",
            },
        ):
            action_id = runner.deterministic_action_id(
                TEST_CANARY_ACCOUNT_ID, "run-j-automatise", "cand_verified"
            )
            runner.follow_persistence_intent.create_prepared_intent(
                action_id=action_id,
                account_id=TEST_CANARY_ACCOUNT_ID,
                run_id="run-j-automatise",
                request_id="request-j-automatise",
                candidate_username="cand_verified",
                source_target_id="target-one",
                source_ct_username="ct_one",
                settings_revision="revision-one",
            )
            runner.follow_persistence_intent.update_intent_stage(
                run_id="run-j-automatise",
                action_id=action_id,
                stage="follow_physically_verified",
                followed_at="2026-07-31T00:00:00+00:00",
            )
            rpc_result = {
                "ok": True,
                "status": "created",
                "action_id": action_id,
                "interaction_id": "interaction-j-automatise",
                "follow_persisted": True,
                "eligible_unfollow_at": "2026-08-03T00:00:00+00:00",
                "audit_persisted": True,
                "counter_applied": True,
                "settings_revision_match": True,
                "invariants_confirmed": [
                    "account_request_run_consistent",
                    "canonical_username_confirmed",
                    "settings_locked_revision_match",
                    "interaction_persisted",
                    "audit_persisted",
                    "counter_applied_or_not_applicable",
                ],
                "failure_reason": None,
            }
            with patch.object(
                runner.supabase_client,
                "persist_verified_follow_success_rpc",
                return_value=rpc_result,
            ) as rpc, patch.object(
                runner, "_follow60_canary_enabled_for_account", return_value=True
            ), patch.object(
                runner, "_timed_safe_supabase_call"
            ) as legacy, patch.object(runner, "log"):
                ok = runner._persist_verified_follow_intents_for_manual_stop(
                    supabase_mode=True,
                    run_id="run-j-automatise",
                    account_id=TEST_CANARY_ACCOUNT_ID,
                )

            self.assertTrue(ok)
            rpc.assert_called_once()
            legacy.assert_not_called()
            self.assertEqual(
                runner.follow_persistence_intent.load_nonterminal_intents(
                    account_id=TEST_CANARY_ACCOUNT_ID,
                    run_id="run-j-automatise",
                ),
                [],
            )
            self.assertEqual(len(runner._DEFERRED_POST_RETURN_PERSIST_STEPS), 0)

    def test_follow_source_success_is_deferred_until_completed_flush(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        follow_out = {"ok": True, "skipped_tap": False}
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "record_follow_interaction_outcome", return_value={"ok": True}, create=True
        ) as follow_outcome, patch.object(
            runner.supabase_client, "record_follow_source_follow_success", return_value={"ok": True}, create=True
        ) as follow_source:
            ok = runner._persist_verified_follow_success_to_supabase(
                supabase_mode=True,
                account_id="acct",
                follower_un="cand_one",
                source_profile_username="ct_one",
                run_id="run",
                follow_out=follow_out,
                fs_af="following",
                f_st="following",
                target_id="target",
                phase="after_post_follow",
                defer_source_follow_success=True,
            )

        self.assertTrue(ok)
        follow_outcome.assert_called_once()
        follow_source.assert_not_called()
        self.assertEqual(len(runner._DEFERRED_POST_RETURN_PERSIST_STEPS), 1)
        events = [event for _level, event, _kw in logs]
        self.assertIn("post_return_critical_persist_step_started", events)
        self.assertIn("post_return_critical_persist_step_completed", events)
        self.assertIn("post_return_deferred_step_scheduled", events)

    def test_critical_follow_persist_failure_does_not_schedule_deferred_source(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        follow_out = {"ok": True, "skipped_tap": False}
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))), patch.object(
            runner.supabase_client, "record_follow_interaction_outcome", return_value={"ok": False}, create=True
        ), patch.object(
            runner.supabase_client, "record_follow_source_follow_success", return_value={"ok": True}, create=True
        ) as follow_source:
            ok = runner._persist_verified_follow_success_to_supabase(
                supabase_mode=True,
                account_id="acct",
                follower_un="cand_one",
                source_profile_username="ct_one",
                run_id="run",
                follow_out=follow_out,
                fs_af="following",
                f_st="following",
                target_id="target",
                phase="after_post_follow",
                defer_source_follow_success=True,
            )

        self.assertFalse(ok)
        follow_source.assert_not_called()
        self.assertEqual(len(runner._DEFERRED_POST_RETURN_PERSIST_STEPS), 0)


class CtCheckpointV1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_enabled = getattr(runner.config, "FOLLOW_CT_CHECKPOINT_V1_ENABLED", True)
        runner.config.FOLLOW_CT_CHECKPOINT_V1_ENABLED = True

    def tearDown(self) -> None:
        runner.config.FOLLOW_CT_CHECKPOINT_V1_ENABLED = self._orig_enabled

    def _new_checkpoint(self, **overrides: object) -> dict:
        ck = runner._ct_checkpoint_new(
            source_username="ct_one",
            source_target_id="tid-1",
            account_id="acct-1",
            run_id="run-1",
        )
        ck.update(overrides)
        return ck

    def test_checkpoint_new_has_expected_fields(self) -> None:
        ck = self._new_checkpoint()
        self.assertEqual(ck["source_username"], "ct_one")
        self.assertEqual(ck["last_scroll_index"], -1)
        self.assertEqual(ck["seen_count"], 0)
        self.assertFalse(ck["scroll_resume_applied"])

    def test_checkpoint_common_fields_preserves_zero_scroll_index(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        fields = runner._ct_checkpoint_common_fields(ck)
        self.assertEqual(fields["scroll_index"], 0)

    def test_same_immutable_viewport_allows_stale_snapshot_without_navigation(self) -> None:
        generation = 123.456
        ck = self._new_checkpoint(
            last_scroll_index=0,
            last_visible_usernames=["user_a", "user_b"],
            last_visible_surface_generation=generation,
        )
        meta = strong_followers_snapshot_meta(source_profile_username="ct_one")
        meta["last_poll_snapshot"]["candidate_rows_snapshot"] = [
            {"username": "user_a"},
            {"username": "user_b"},
        ]
        proved, reason = runner._ct_checkpoint_same_immutable_viewport_proved(
            ck,
            meta,
            source_username="ct_one",
            account_id="acct-1",
            run_id="run-1",
            scroll_used=0,
            committed_meta={
                "followers_list_committed_open": True,
                "followers_list_committed_for": "ct_one",
                "followers_list_committed_at": generation,
            },
        )
        det, reuse_reason = runner._candidate_selection_snapshot_reuse_candidate(
            meta,
            source_profile_username="ct_one",
            snapshot_age_ms=90_000.0,
            same_immutable_viewport_proved=proved,
        )
        self.assertTrue(proved)
        self.assertEqual(reason, "same_immutable_viewport:last_poll_snapshot")
        self.assertIsNotNone(det)
        self.assertEqual(reuse_reason, "")

    def test_same_immutable_viewport_is_invalid_after_profile_navigation(self) -> None:
        ck = self._new_checkpoint(
            last_scroll_index=0,
            last_visible_usernames=["user_a"],
            last_visible_surface_generation=123.0,
        )
        meta = strong_followers_snapshot_meta(source_profile_username="ct_one")
        meta["last_poll_snapshot"]["candidate_rows_snapshot"] = [
            {"username": "user_a"}
        ]
        proved, reason = runner._ct_checkpoint_same_immutable_viewport_proved(
            ck,
            meta,
            source_username="ct_one",
            account_id="acct-1",
            run_id="run-1",
            scroll_used=0,
            committed_meta={
                "followers_list_committed_open": True,
                "followers_list_committed_for": "ct_one",
                "followers_list_committed_at": 124.0,
            },
        )
        self.assertFalse(proved)
        self.assertEqual(reason, "surface_generation_mismatch")

    def test_same_immutable_viewport_is_invalid_after_scroll_or_row_change(self) -> None:
        generation = 123.0
        ck = self._new_checkpoint(
            last_scroll_index=1,
            last_visible_usernames=["user_a"],
            last_visible_surface_generation=generation,
        )
        meta = strong_followers_snapshot_meta(source_profile_username="ct_one")
        meta["last_poll_snapshot"]["candidate_rows_snapshot"] = [
            {"username": "different_user"}
        ]
        common = {
            "source_username": "ct_one",
            "account_id": "acct-1",
            "run_id": "run-1",
            "committed_meta": {
                "followers_list_committed_open": True,
                "followers_list_committed_for": "ct_one",
                "followers_list_committed_at": generation,
            },
        }
        proved_scroll, reason_scroll = runner._ct_checkpoint_same_immutable_viewport_proved(
            ck, meta, scroll_used=0, **common
        )
        proved_rows, reason_rows = runner._ct_checkpoint_same_immutable_viewport_proved(
            ck, meta, scroll_used=1, **common
        )
        self.assertFalse(proved_scroll)
        self.assertEqual(reason_scroll, "checkpoint_scroll_mismatch")
        self.assertFalse(proved_rows)
        self.assertEqual(reason_rows, "snapshot_rows_mismatch")

    def test_update_visible_window_emits_created_then_updated(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        ck = self._new_checkpoint()
        candidates = [{"username": "user_a"}, {"username": "user_b"}]
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            runner._ct_checkpoint_update_visible_window(
                ck,
                candidates,
                scroll_used=0,
                loop_iteration=1,
                reason="after_collect_candidates",
            )
            runner._ct_checkpoint_update_visible_window(
                ck,
                candidates,
                scroll_used=1,
                loop_iteration=2,
                reason="after_collect_candidates",
            )
        events = [event for _level, event, _kw in logs]
        self.assertIn("follow_target_checkpoint_created", events)
        self.assertIn("follow_target_checkpoint_updated", events)
        self.assertEqual(ck["last_visible_usernames"], ["user_a", "user_b"])
        self.assertEqual(ck["last_scroll_index"], 1)

    def test_mark_rejected_feeds_checkpoint_and_seen(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        ck = self._new_checkpoint()
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            runner._ct_checkpoint_mark_rejected(
                ck,
                "private_user",
                reason="private_account",
                source_phase="private_gate",
            )
        self.assertEqual(ck["rejected_count"], 1)
        self.assertEqual(ck["private_rejected_count"], 1)
        self.assertIn("private_user", ck["last_rejected_candidate_usernames"])
        self.assertIn("private_user", ck["last_seen_candidate_usernames"])

    def test_fast_skip_rejected_visible_candidate(self) -> None:
        ck = self._new_checkpoint()
        ck["last_visible_usernames"] = ["known_reject", "fresh_user"]
        ck["last_rejected_candidate_usernames"] = {"known_reject": "private_account"}
        ck["seen_count"] = 1
        skip, reason = runner._ct_checkpoint_should_fast_skip_visible_candidate(
            ck,
            {"username": "known_reject"},
            runtime_followed=set(),
            runtime_seen=set(),
            runtime_skipped=set(),
        )
        self.assertTrue(skip)
        self.assertEqual(reason, "private_account")

    def test_fast_skip_does_not_skip_unknown_candidate(self) -> None:
        ck = self._new_checkpoint()
        ck["last_visible_usernames"] = ["fresh_user"]
        skip, reason = runner._ct_checkpoint_should_fast_skip_visible_candidate(
            ck,
            {"username": "fresh_user"},
            runtime_followed=set(),
            runtime_seen=set(),
            runtime_skipped=set(),
        )
        self.assertFalse(skip)
        self.assertEqual(reason, "")

    def test_fast_skip_requires_fresh_visible_window(self) -> None:
        ck = self._new_checkpoint()
        ck["last_visible_usernames"] = ["other_user"]
        ck["last_rejected_candidate_usernames"] = {"known_reject": "private_account"}
        skip, _reason = runner._ct_checkpoint_should_fast_skip_visible_candidate(
            ck,
            {"username": "known_reject"},
            runtime_followed=set(),
            runtime_seen=set(),
            runtime_skipped=set(),
        )
        self.assertFalse(skip)

    def test_validate_rejects_mismatch_and_stale(self) -> None:
        ck = self._new_checkpoint()
        ok, reason = runner._ct_checkpoint_validate(
            ck,
            source_username="ct_two",
            account_id="acct-1",
            run_id="run-1",
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "source_username_mismatch")

        stale = self._new_checkpoint(updated_at_epoch=time.time() - 3600.0)
        ok2, reason2 = runner._ct_checkpoint_validate(
            stale,
            source_username="ct_one",
            account_id="acct-1",
            run_id="run-1",
        )
        self.assertFalse(ok2)
        self.assertEqual(reason2, "checkpoint_stale")

    def test_plan_scroll_resume_when_all_known(self) -> None:
        logs: list[tuple[str, str, dict]] = []
        ck = self._new_checkpoint()
        ck["last_scroll_index"] = 2
        ck["last_visible_usernames"] = ["seen_a", "seen_b"]
        ck["last_rejected_candidate_usernames"] = {"seen_a": "private_account", "seen_b": "filter_rejected"}
        ck["seen_count"] = 2
        candidates = [{"username": "seen_a"}, {"username": "seen_b"}]
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            resume_idx, ok, reason = runner._ct_checkpoint_plan_scroll_resume(
                ck,
                scroll_used=2,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                candidates=candidates,
                runtime_followed=set(),
                runtime_seen=set(),
                runtime_skipped=set(),
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "visible_window_all_known")
        self.assertEqual(resume_idx, 3)
        self.assertIn("follow_target_scroll_resume_planned", [event for _level, event, _kw in logs])

    def test_plan_scroll_resume_rejects_unknown_window(self) -> None:
        ck = self._new_checkpoint()
        ck["last_visible_usernames"] = ["seen_a", "fresh_user"]
        ck["last_rejected_candidate_usernames"] = {"seen_a": "private_account"}
        ck["seen_count"] = 1
        candidates = [{"username": "seen_a"}, {"username": "fresh_user"}]
        _resume_idx, ok, reason = runner._ct_checkpoint_plan_scroll_resume(
            ck,
            scroll_used=0,
            source_username="ct_one",
            account_id="acct-1",
            run_id="run-1",
            candidates=candidates,
            runtime_followed=set(),
            runtime_seen=set(),
            runtime_skipped=set(),
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "visible_window_has_unknown_candidate")

    def test_visible_window_all_skipped_with_quota_requires_scroll(self) -> None:
        self.assertTrue(
            runner._followers_visible_window_exhausted_scroll_required(
                candidates_len=8,
                visible_skip_count=8,
                follows_completed=0,
                follows_goal_effective=3,
                scroll_used=0,
                max_scroll=12,
            )
        )

    def test_failed_scroll_continuation_prefers_fresh_primary_rows_then_see_more(self) -> None:
        self.assertEqual(
            runner._followers_post_scroll_failure_continuation_action(
                {"state": "PRIMARY_ROWS_AVAILABLE"}
            ),
            "continue_primary_rows",
        )
        self.assertEqual(
            runner._followers_post_scroll_failure_continuation_action(
                {"state": "EXPAND_PRIMARY_LIST_AVAILABLE"}
            ),
            "expand_primary_list",
        )
        self.assertEqual(
            runner._followers_post_scroll_failure_continuation_action(
                {"state": "AMBIGUOUS_SURFACE"}
            ),
            "rotate_safe",
        )

    def test_runtime_follow_cap_check_accepts_resolved_db_cap(self) -> None:
        old_count = runner._RUNTIME_FOLLOW_COUNT
        try:
            runner._RUNTIME_FOLLOW_COUNT = 2
            with patch.object(runner.config, "FOLLOW_MAX_PER_RUN", 2, create=True):
                self.assertTrue(runner._runtime_follow_cap_exceeded())
                self.assertFalse(runner._runtime_follow_cap_exceeded(6))
                runner._RUNTIME_FOLLOW_COUNT = 6
                self.assertTrue(runner._runtime_follow_cap_exceeded(6))
        finally:
            runner._RUNTIME_FOLLOW_COUNT = old_count

    def test_follow_session_cap_checkpoints_all_use_resolved_cap(self) -> None:
        tree = ast.parse(inspect.getsource(runner._run_followers_list_engine_session))
        calls: list[ast.Call] = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_runtime_follow_cap_exceeded"
        ]

        self.assertGreaterEqual(len(calls), 5)
        self.assertTrue(all(len(call.args) == 1 for call in calls))
        self.assertTrue(
            all(
                isinstance(call.args[0], ast.Name)
                and call.args[0].id == "_follow_max_per_run"
                for call in calls
            )
        )

    def test_visible_window_not_all_skipped_does_not_force_scroll(self) -> None:
        self.assertFalse(
            runner._followers_visible_window_exhausted_scroll_required(
                candidates_len=8,
                visible_skip_count=7,
                follows_completed=0,
                follows_goal_effective=3,
                scroll_used=0,
                max_scroll=12,
            )
        )

    def test_visible_window_scroll_not_required_when_quota_or_scroll_budget_closed(self) -> None:
        self.assertFalse(
            runner._followers_visible_window_exhausted_scroll_required(
                candidates_len=8,
                visible_skip_count=8,
                follows_completed=3,
                follows_goal_effective=3,
                scroll_used=0,
                max_scroll=12,
            )
        )
        self.assertFalse(
            runner._followers_visible_window_exhausted_scroll_required(
                candidates_len=8,
                visible_skip_count=8,
                follows_completed=0,
                follows_goal_effective=3,
                scroll_used=12,
                max_scroll=12,
            )
        )
        self.assertFalse(
            runner._followers_visible_window_exhausted_scroll_required(
                candidates_len=8,
                visible_skip_count=8,
                follows_completed=0,
                follows_goal_effective=3,
                scroll_used=0,
                max_scroll=12,
                should_stop_scrolling=True,
            )
        )

    def test_visible_window_scroll_helper_does_not_depend_on_checkpoint_flag(self) -> None:
        helper_src = inspect.getsource(runner._followers_visible_window_exhausted_scroll_required)
        self.assertNotIn("_ct_checkpoint_enabled", helper_src)
        self.assertNotIn("FOLLOW_CT_CHECKPOINT_V1_ENABLED", helper_src)

    def test_visible_window_scroll_strategy_progresses_soft_soft_strong(self) -> None:
        first = runner._followers_visible_window_scroll_strategy(scroll_used=0)
        second = runner._followers_visible_window_scroll_strategy(scroll_used=1)
        third = runner._followers_visible_window_scroll_strategy(scroll_used=2)

        self.assertEqual(first["strategy"], "soft_initial")
        self.assertEqual(first["scroll_profile"], "soft_initial")
        self.assertEqual(first["distance_ratio"], 0.25)
        self.assertEqual(first["expected_new_rows_min"], 7)
        self.assertEqual(second["strategy"], "soft_retry")
        self.assertEqual(second["scroll_profile"], "soft_retry")
        self.assertEqual(second["distance_ratio"], 0.27)
        self.assertEqual(second["expected_new_rows_min"], 7)
        self.assertEqual(third["strategy"], "strong_search")
        self.assertEqual(third["scroll_profile"], "accelerated_skip_streak")
        self.assertEqual(third["distance_ratio"], 0.56)

    def test_followers_scroll_helper_exposes_soft_and_strong_logs(self) -> None:
        scroll_src = inspect.getsource(nav._followers_scroll_list_forward)
        self.assertIn('"soft_initial"', scroll_src)
        self.assertIn('"soft_retry"', scroll_src)
        self.assertIn("followers_list_soft_scroll_started", scroll_src)
        self.assertIn("followers_list_soft_scroll_completed", scroll_src)
        self.assertIn("_soft_steps = 4", scroll_src)
        self.assertIn("expected_new_rows_min=7", scroll_src)
        self.assertIn("followers_list_strong_scroll_started", scroll_src)
        self.assertIn("followers_list_strong_scroll_completed", scroll_src)

    def test_mark_followed_updates_checkpoint(self) -> None:
        ck = self._new_checkpoint()
        runner._ct_checkpoint_mark_followed(ck, "followed_user", reason="follow_verify_success")
        self.assertEqual(ck["last_followed_candidate_username"], "followed_user")
        self.assertEqual(ck["followed_count"], 1)
        self.assertIn("followed_user", ck["last_seen_candidate_usernames"])

    def test_target_rejection_record_feeds_checkpoint(self) -> None:
        tracker = runner._target_rejection_tracker("ct_one")
        ck = self._new_checkpoint()
        tracker["_ct_checkpoint"] = ck
        runner._target_rejection_record(
            tracker,
            reason="private_account",
            source_phase="private_gate",
            candidate_username="private_user",
            emit_log=False,
        )
        self.assertEqual(ck["rejected_count"], 1)
        self.assertIn("private_user", ck["last_rejected_candidate_usernames"])

    def test_fast_skip_runtime_seen_without_bypassing_unknown(self) -> None:
        ck = self._new_checkpoint()
        ck["last_visible_usernames"] = ["runtime_seen_user"]
        skip, reason = runner._ct_checkpoint_should_fast_skip_visible_candidate(
            ck,
            {"username": "runtime_seen_user"},
            runtime_followed=set(),
            runtime_seen={"runtime_seen_user"},
            runtime_skipped=set(),
        )
        self.assertTrue(skip)
        self.assertEqual(reason, "runtime_seen")

    def test_post_return_picker_refresh_can_skip_with_fresh_checkpoint(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        visual_state = {
            "post_return_picker_refresh_pending": True,
            "post_return_picker_refresh_meta": {
                "return_method": "compact_safe_back_then_list",
                "follower_username": "candidate_one",
            },
        }
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_picker_refresh(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=visual_state,
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "checkpoint_visible_window_fresh")

    def test_private_skip_requires_current_return_proof_even_with_fresh_checkpoint(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_two"]
        for age, source, expected in ((0, "ct_one", True), (3.2, "ct_one", False), (0, "foreign", False)):
            with self.subTest(age=age, source=source), patch.object(
                runner, "followers_session_list_committed_open_for", return_value=True
            ):
                state = self._post_return_visual_state(
                    "private_skip_exact_ct_return", source_username=source,
                    proof_at_mono=time.perf_counter() - age,
                )
                result, _ = runner._ct_checkpoint_should_reuse_post_return_visible_window(
                    ck, source_username="ct_one", account_id="acct-1", run_id="run-1",
                    scroll_used=0, visual_loop_state=state,
                )
                self.assertEqual(result, expected)

    def test_post_return_picker_refresh_falls_back_on_scroll_mismatch(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        visual_state = {
            "post_return_picker_refresh_pending": True,
            "post_return_picker_refresh_meta": {
                "return_method": "compact_safe_back_then_list",
                "follower_username": "candidate_one",
            },
        }
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_picker_refresh(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=1,
                visual_loop_state=visual_state,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "checkpoint_scroll_index_mismatch")

    def _post_return_visual_state(
        self,
        return_method: str = "compact_safe_back_then_list",
        *,
        source_username: str = "ct_one",
        proof_at_mono: float | None = None,
    ) -> dict:
        if proof_at_mono is None:
            proof_at_mono = time.perf_counter()
        return {
            "post_return_picker_refresh_pending": True,
            "post_return_picker_refresh_meta": {
                "return_method": return_method,
                "follower_username": "candidate_one",
                "source_username": source_username,
                "post_return_proof_at_mono": proof_at_mono,
            },
        }

    def _post_return_reuse_det(self, source_username: str = "ct_one") -> dict:
        return {
            "is_followers_list": True,
            "open_detection_method": "own_unified_follow_list",
            "candidate_username_count": 2,
            "signals": ["own_unified_followers_list_detected", "follow_list_username"],
            "visible_header_texts": ["123 followers"],
            "source_profile_username": source_username,
        }

    def test_post_return_list_revalidation_can_skip_with_fresh_checkpoint(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(proof_at_mono=0.0),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "checkpoint_visible_window_fresh")

    def test_post_return_list_revalidation_skip_log_emitted(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        logs: list[tuple[str, str, dict]] = []
        with patch.object(runner, "log", side_effect=lambda level, event, **kw: logs.append((level, event, kw))):
            runner._ct_checkpoint_emit_post_return_list_revalidation_skipped(
                ck,
                source_username="ct_one",
                reason="checkpoint_visible_window_fresh",
                scroll_used=0,
                committed_age_ms=700.0,
                open_detection_method="own_unified_follow_list",
            )
        self.assertEqual(logs[0][1], "followers_post_return_list_revalidation_skipped_checkpoint_fresh")
        self.assertFalse(logs[0][2]["fallback_used"])
        self.assertTrue(logs[0][2]["safe_to_recollect"])

    def test_post_return_picker_refresh_skip_log_contract(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        visual_state = self._post_return_visual_state()
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_picker_refresh(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=visual_state,
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "checkpoint_visible_window_fresh")

    def test_post_return_list_revalidation_falls_back_on_ct_mismatch(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_two",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(),
                reuse_det=self._post_return_reuse_det("ct_two"),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "source_username_mismatch")

    def test_post_return_list_revalidation_falls_back_on_stale_checkpoint(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0, updated_at_epoch=time.time() - 61.0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(proof_at_mono=0.0),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "checkpoint_visible_window_stale")

    def test_post_return_list_revalidation_allows_old_checkpoint_with_fresh_return_proof(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0, updated_at_epoch=time.time() - 67.0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertTrue(ok)
        self.assertEqual(reason, "checkpoint_visible_window_fresh")

    def test_post_return_list_revalidation_falls_back_on_stale_return_proof(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0, updated_at_epoch=time.time() - 67.0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        stale_proof = time.perf_counter() - 20.0
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(proof_at_mono=stale_proof),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "checkpoint_visible_window_stale")

    def test_post_return_list_revalidation_falls_back_on_post_return_source_mismatch(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state(source_username="ct_other"),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "post_return_source_mismatch")

    def test_post_return_list_revalidation_falls_back_on_scroll_mismatch(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=1,
                visual_loop_state=self._post_return_visual_state(),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "checkpoint_scroll_index_mismatch")

    def test_post_return_list_revalidation_falls_back_without_post_return_proof(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state={},
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "post_return_proof_missing")

    def test_post_return_list_revalidation_falls_back_on_ambiguous_return_method(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        with patch.object(runner, "followers_session_list_committed_open_for", return_value=True):
            ok, reason = runner._ct_checkpoint_should_skip_post_return_list_revalidation(
                ck,
                source_username="ct_one",
                account_id="acct-1",
                run_id="run-1",
                scroll_used=0,
                visual_loop_state=self._post_return_visual_state("unknown_return_method"),
                reuse_det=self._post_return_reuse_det(),
                committed_age_ms=700.0,
            )
        self.assertFalse(ok)
        self.assertEqual(reason, "return_method_not_reusable")

    def test_post_return_list_revalidation_unknown_candidate_keeps_normal_flow(self) -> None:
        ck = self._new_checkpoint(last_scroll_index=0)
        ck["last_visible_usernames"] = ["candidate_one", "candidate_two"]
        skip, reason = runner._ct_checkpoint_should_fast_skip_visible_candidate(
            ck,
            {"username": "candidate_two"},
            runtime_followed=set(),
            runtime_seen=set(),
            runtime_skipped=set(),
        )
        self.assertFalse(skip)
        self.assertEqual(reason, "")


class FollowVisibleWindowScrollPatchScopeTests(unittest.TestCase):
    def test_patch_symbols_scoped_to_runner_followers_engine(self) -> None:
        engine_src = inspect.getsource(runner._run_followers_list_engine_session)
        self.assertIn("_followers_visible_window_exhausted_scroll_required", engine_src)
        self.assertIn("follow_target_visible_window_exhausted_scroll_required", engine_src)
        self.assertIn("bypass_post_tap_capture_gate=bool(_visible_window_scroll_required)", engine_src)

        rotation_src = inspect.getsource(session._run_follow_target_rotation)
        self.assertNotIn("_followers_visible_window_exhausted_scroll_required", rotation_src)
        self.assertNotIn("follow_target_visible_window_exhausted_scroll_required", rotation_src)

    def test_non_follow_modules_do_not_reference_visible_window_scroll_patch(self) -> None:
        for module in (
            "welcome_baseline_scanner",
            "welcome_scan_producer",
            "unfollow_session_orchestrator",
            "instagram_login_provisioner_orchestrator",
        ):
            with self.subTest(module=module):
                mod = __import__(module)
                src = inspect.getsource(mod)
                self.assertNotIn("follow_target_visible_window_exhausted_scroll_required", src)
                self.assertNotIn("_followers_visible_window_exhausted_scroll_required", src)

    def test_scroll_bypass_still_respects_post_tap_lock_in_navigation_helper(self) -> None:
        scroll_src = inspect.getsource(nav._followers_scroll_list_forward)
        lock_idx = scroll_src.index("_followers_abort_scroll_if_post_tap_lock")
        gate_idx = scroll_src.index("if not bypass_post_tap_capture_gate")
        self.assertLess(lock_idx, gate_idx)


class FollowTargetPrivateStreakRuntimeIntegrationTests(unittest.TestCase):
    def test_archived_target_is_ineligible_for_future_selection(self) -> None:
        ok, reason = supabase_client._is_eligible_follow_target_row(
            {
                "id": "target-1",
                "target_username": "travel.antwerpen",
                "status": "archived",
                "archived_at": "2026-09-10T00:00:00+00:00",
            }
        )
        self.assertFalse(ok)
        self.assertIn(reason, {"status_not_active", "status_blocked", "archived"})

    def test_archive_uses_canonical_transactional_rpc(self) -> None:
        returned = {
            "contract": "archive_transition_v1",
            "account_id": "account-1",
            "items": [{
                "target_id": "target-1",
                "outcome": "archived",
                "archived_at": "2026-09-10T00:00:00+00:00",
            }],
        }
        ownership = [{"client_id": "tenant-1", "account_id": "account-1"}]
        with patch.object(supabase_client, "get_active_client_instagram_account_ownership_rows", return_value=ownership), patch.object(supabase_client, "call_rpc", return_value=returned) as call_rpc, patch.object(supabase_client, "_request_json") as request_json:
            out = supabase_client.archive_follow_target_private_streak(
                target_id="target-1",
                account_id="account-1",
                run_id="run-1",
                threshold=8,
                observed_streak=8,
            )
        self.assertTrue(out["ok"])
        request_json.assert_not_called()
        self.assertEqual(call_rpc.call_args.args[0], "archive_targets_transition_batch_v1")
        request_body = call_rpc.call_args.args[1]["p_request"]
        self.assertEqual(request_body["tenant_id"], "tenant-1")
        self.assertEqual(request_body["account_id"], "account-1")
        self.assertEqual(request_body["target_ids"], ["target-1"])
        self.assertEqual(request_body["source"], "private_streak")
        self.assertEqual(request_body["reason"], "consecutive_private_opened_profiles")
        self.assertEqual(request_body["actor_type"], "system")
        self.assertEqual(out["archive_intent_id"], request_body["archive_intent_id"])

    def test_archive_fails_closed_when_rpc_result_is_missing(self) -> None:
        ownership = [{"client_id": "tenant-1", "account_id": "account-1"}]
        with patch.object(supabase_client, "get_active_client_instagram_account_ownership_rows", return_value=ownership), patch.object(supabase_client, "call_rpc", return_value={"contract": "archive_transition_v1", "account_id": "account-1", "items": []}):
            with self.assertRaisesRegex(RuntimeError, "rpc_result_invalid"):
                supabase_client.archive_follow_target_private_streak(
                    target_id="target-1",
                    account_id="account-1",
                    run_id="run-1",
                    threshold=8,
                    observed_streak=8,
                )

    def test_archive_retry_reuses_deterministic_intent(self) -> None:
        ownership = [{"client_id": "tenant-1", "account_id": "account-1"}]
        returned = {
            "contract": "archive_transition_v1",
            "account_id": "account-1",
            "items": [{"target_id": "target-1", "outcome": "archived", "archived_at": "2026-09-10T00:00:00+00:00"}],
        }
        with patch.object(supabase_client, "get_active_client_instagram_account_ownership_rows", return_value=ownership), patch.object(supabase_client, "call_rpc", return_value=returned):
            first = supabase_client.archive_follow_target_private_streak(target_id="target-1", account_id="account-1", run_id="run-1", threshold=8, observed_streak=8)
            retry = supabase_client.archive_follow_target_private_streak(target_id="target-1", account_id="account-1", run_id="run-1", threshold=8, observed_streak=9)
        self.assertEqual(first["archive_intent_id"], retry["archive_intent_id"])

    def test_archive_fails_closed_on_ambiguous_tenant_scope(self) -> None:
        with patch.object(supabase_client, "get_active_client_instagram_account_ownership_rows", return_value=[]), patch.object(supabase_client, "call_rpc") as call_rpc:
            with self.assertRaisesRegex(RuntimeError, "tenant_scope_ambiguous"):
                supabase_client.archive_follow_target_private_streak(target_id="target-1", account_id="account-1", run_id="run-1", threshold=8, observed_streak=8)
        call_rpc.assert_not_called()

    def test_runner_archives_only_after_resume_lease_release(self) -> None:
        source = inspect.getsource(runner._run_followers_list_engine_session)
        release_index = source.index("target_followers_resume_controller.release()")
        archive_index = source.index("supabase_client.archive_follow_target_private_streak")
        self.assertLess(release_index, archive_index)
        self.assertIn("target_exhausted_private_streak_retired", source)
        self.assertIn("no_new_candidate_started=True", source)


class PrivateSourceCtIntegrationTests(unittest.TestCase):
    account = "10000000-0000-4000-8000-000000000002"
    tenant = "10000000-0000-4000-8000-000000000001"
    private_id = "10000000-0000-4000-8000-000000000010"
    public_id = "10000000-0000-4000-8000-000000000011"
    request = "10000000-0000-4000-8000-000000000020"
    run_id = "10000000-0000-4000-8000-000000000021"

    def test_refresh_and_node_diagnostics_do_not_add_foreground_queries(self):
        device = FakeFollowersPostTapDevice("<hierarchy/>")
        with patch.object(device, "app_current", wraps=device.app_current) as foreground, \
                patch.object(nav.time, "sleep"), patch.object(nav, "log"):
            nav.followers_force_hierarchy_refresh(device, source_profile_username="fixture.ct")
            self.assertEqual(device.dump_calls, 3)
            foreground.assert_called_once_with()
            nav.followers_dump_visible_nodes_for_debug(
                device, source_profile_username="fixture.ct", hierarchy_xml="<hierarchy/>",
            )
            foreground.assert_called_once_with()

    def private_xml(self, package):
        return f'''<hierarchy>
          <node package="{package}" resource-id="{package}:id/profile_action_bar">
            <node package="{package}" resource-id="{package}:id/action_bar_title" text="fixture.private" />
          </node>
          <node package="{package}" resource-id="{package}:id/profile_header_container">
            <node package="{package}" resource-id="{package}:id/row_profile_header_empty_profile_notice_container">
              <node package="{package}" resource-id="{package}:id/row_profile_header_empty_profile_notice_title"
                    text="This account is private" visible-to-user="true" />
            </node>
          </node>
        </hierarchy>'''

    def test_conflicting_visual_fallback_never_overrides_exact_native_private_proof(self):
        for package in ("com.instagram.android", "com.instagram.androie"):
            with self.subTest(package=package):
                xml = self.private_xml(package)
                device = FakeFollowersPostTapDevice(xml, package=package)
                with patch.object(nav.config, "INSTAGRAM_PACKAGE", package), patch.object(
                    nav, "detect_followers_list_screen_visual_fallback",
                    return_value={"visual_match": True, "visual_user_rows_detected": 21},
                ) as visual:
                    proof = nav.detect_followers_list_screen(
                        device, source_profile_username="fixture.private", hierarchy_xml=xml
                    )
                    result = nav._followers_apply_visual_fallback_if_needed(
                        device, proof, None, "fixture.private", phase="fixture"
                    )
                    valid, reason = nav._followers_entry_v2_transition_visual_rendered_strong_gates(
                        device, result, {"semantic_followers_metric": True},
                    )
                self.assertFalse(result["is_followers_list"])
                self.assertFalse(valid)
                self.assertEqual(reason, "source_ct_private_confirmed")
                visual.assert_not_called()
                self.assertFalse(nav._source_ct_private_from_xml(xml, "fixture.other", package))
                self.assertFalse(nav._source_ct_private_from_xml(xml, "fixture.private", package + ".other"))
                self.assertFalse(nav._source_ct_private_from_xml(
                    xml.replace("profile_header_container", "suggested_accounts"),
                    "fixture.private", package,
                ))

    def test_native_private_archive_requires_receipt_before_real_rotation(self):
        for package in ("com.instagram.android", "com.instagram.androie"):
            for failure in (None, "lost_then_replayed", "lost_response", "wrong_receipt",
                            "lease_active", "renamed", "missing_version", "stale_under_lock"):
                with self.subTest(package=package, failure=failure):
                    self._archive_and_rotate(package, failure)

    def _archive_and_rotate(self, package, failure, *, private_xml=None, read_targets=None, archive=None):
        device = FakeFollowersEntryDevice(private_xml or self.private_xml(package))
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        archived_at = datetime.now(timezone.utc).isoformat()
        version = "2026-12-07T10:00:00.12345+00:00"
        state = {
            self.private_id: dict(id=self.private_id, account_id=self.account,
                                  target_username="fixture.private", status="valid", quality_status="eligible",
                                  updated_at=version),
            self.public_id: dict(id=self.public_id, account_id=self.account,
                                 target_username="fixture.public", status="valid", quality_status="eligible"),
        }
        calls = []
        request_bytes = []
        receipts = {}

        def rest(method, table, *, query, **kwargs):
            self.assertEqual(method, "GET")
            if table == "account_run_requests":
                return [dict(id=self.request, run_id=self.run_id, account_id=self.account,
                             status="running", lease_expires_at=expiry)]
            if table == "ig_target_followers_resume_checkpoints":
                return [dict(lease_owner_run_id="other", lease_expires_at=expiry)] if failure == "lease_active" else []
            if table == "ig_targets":
                if read_targets is not None:
                    return read_targets(query)
                if "id" in query:
                    row = dict(state[query["id"].removeprefix("eq.")])
                    if failure == "renamed":
                        row["target_username"] = "fixture.other"
                    if failure == "missing_version":
                        row.pop("updated_at")
                    return [row]
                return [dict(row) for row in state.values() if row["status"] in {"valid", "active"}]
            self.fail(f"unexpected fixture read: {table}")

        def urlopen(http_request, *, timeout):
            self.assertEqual(http_request.full_url, "http://fixture.invalid/rest/v1/rpc/archive_targets_transition_batch_v1")
            self.assertEqual(timeout, 5.0)
            request_bytes.append(http_request.data)
            request = json.loads(http_request.data)["p_request"]
            self.assertEqual(request["tenant_id"], self.tenant)
            self.assertEqual(request["account_id"], self.account)
            self.assertEqual(request["target_ids"], [self.private_id])
            self.assertEqual(request["source"], "verification_ineligible")
            self.assertEqual(request["expected_target"], {
                "target_id": self.private_id, "normalized_username": "fixture.private", "updated_at": version,
            })
            calls.append(request)
            if failure == "lost_response":
                raise TimeoutError("fixture unavailable")
            if archive is not None:
                receipt = archive(request)
            elif failure == "stale_under_lock":
                receipt = None
            else:
                intent = request["archive_intent_id"]
                if intent not in receipts:
                    state[self.private_id].update(request["target_patch"], status="archived",
                                                  archived_at=archived_at, updated_at=archived_at)
                    receipts[intent] = dict(
                        contract="archive_transition_v1", account_id=self.account, archive_intent_id=intent,
                        target_ids=[self.private_id],
                        items=[dict(target_id=self.private_id, outcome="archived", archived_at=archived_at)],
                    )
                receipt = receipts[intent]
            if receipt is None:
                raise HTTPError(http_request.full_url, 400, "Check violation", None, io.BytesIO(
                    b'{"code":"23514","message":"archive_transition_target_identity_stale"}'
                ))
            if failure == "lost_then_replayed" and len(request_bytes) == 1:
                raise TimeoutError("first reply lost after commit")
            if failure == "wrong_receipt":
                receipt = {**receipt, "archive_intent_id": "invalid"}
            return io.BytesIO(json.dumps(receipt).encode())

        def scan(device, **kwargs):
            if kwargs["target_id"] == self.public_id:
                calls.append("rotated_to_public")
                scan.last_session_summary = {"follows_completed_count": 1, "follow_stop_reason": "global_follow_cap_reached"}
                return 0
            summary = {}
            code = runner._run_followers_list_engine_session(device, invocation_summary=summary, **kwargs)
            scan.last_session_summary = summary
            return code

        with ExitStack() as stack:
            for module, names in (
                (runner, dict(_CURRENT_RUN_REQUEST_ID=self.request, _RUNTIME_FOLLOW_COUNT=0)),
                (nav.config, dict(INSTAGRAM_PACKAGE=package, ENABLE_FOLLOWERS_ENTRY_ENGINE_V2=True)),
            ):
                for name, value in names.items():
                    stack.enter_context(patch.object(module, name, value))
            for module, fns in (
                (runner, {
                    "_process_follow_candidate_recovery_batch": (True, 0, ""),
                    "_project_future_v1_post_tap_follow_intents": True,
                    "_recover_verified_follow_persistence_intents": "RECOVERY_NOT_REQUIRED",
                    "_follow_persistence_intent_enabled_for_account": False,
                    "_safe_supabase_call": None, "ensure_global_search_surface": {"ok": True},
                    "_open_search_with_recovery": True, "type_search": True, "open_accounts_tab": True,
                    "tap_account_result": True, "verify_profile": True,
                }),
                (nav, {"verify_app_foreground": True, "_guess_profile_screen": "likely_profile",
                       "_followers_current_pkg_activity": {"current_package": package}}),
                (supabase_client, {"get_follow_runtime_cap_inputs": {},
                                   "get_active_client_instagram_account_ownership_rows":
                                   [{"client_id": self.tenant, "account_id": self.account}]}),
                (session, {"_record_follow_target_metric": None, "_observe_target_availability": None}),
            ):
                for name, value in fns.items():
                    stack.enter_context(patch.object(module, name, return_value=value))
            stack.enter_context(patch("account_commercial_policy.load_account_commercial_policy_revision", return_value={}))
            stack.enter_context(patch.object(runner.device_action_latch, "stop_requested", return_value=False))
            stack.enter_context(patch.object(supabase_client, "_request_json", side_effect=rest))
            stack.enter_context(patch.object(supabase_client, "_base_url", return_value="http://fixture.invalid"))
            stack.enter_context(patch.object(supabase_client, "_service_key", return_value="fixture"))
            stack.enter_context(patch.object(supabase_client, "_rest_retry_backoff_seconds", return_value=0))
            stack.enter_context(patch.object(supabase_client.request, "urlopen", side_effect=urlopen))
            result = session._run_follow_target_rotation(
                device, account_id=self.account, account_username="account", run_id=self.run_id,
                follow_targets=[target(self.private_id, "fixture.private", 0), target(self.public_id, "fixture.public", 1)],
                run_followers_list_engine_session=scan, supabase_mode=True,
                warm_session_used=False, force_stop_used=False, max_targets_per_run=2,
                authorized_follow_quota=1,
            )
            self.assertEqual(device.clicks, [])
            if failure in (None, "lost_then_replayed"):
                self.assertEqual(calls[-1], "rotated_to_public")
                self.assertEqual(result["global_follows_completed"], 1)
                self.assertEqual([r["id"] for r in supabase_client.load_eligible_follow_targets(self.account)], [self.public_id])
                if archive is None:
                    self.assertEqual(len(receipts), 1)
            else:
                self.assertNotIn("rotated_to_public", calls)
                self.assertEqual(result["global_follows_completed"], 0)
                self.assertEqual(result["reason"], "source_ct_private_archive_unconfirmed")
                if failure in {"lease_active", "renamed", "missing_version"}:
                    self.assertEqual(calls, [])
            if failure in {"lost_then_replayed", "lost_response"}:
                self.assertEqual(len(request_bytes), 2)
                self.assertEqual(request_bytes[0], request_bytes[1])
            elif failure == "stale_under_lock":
                self.assertEqual(len(request_bytes), 1)


if __name__ == "__main__":
    unittest.main()
