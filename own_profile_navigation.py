"""Navigation to the logged-in account's own profile and own followers list (V4.1)."""

from __future__ import annotations

import html
import hashlib
import math
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Callable

import uiautomator2 as u2

import config
import ui_continuity_v1
from instagram_human_confirmation_challenge import classify_instagram_human_confirmation
from instagram_ads_data_consent_popup import (
    BUSINESS_PAUSED_REASON as ADS_CONSENT_STOP_REASON,
    classify_instagram_ads_data_consent_popup,
)
from instagram_login_ui_probe import extract_login_screen_signals_from_hierarchy
from instagram_navigation import (
    PROFILE_HEADER_FOLLOWERS_STACKED_FAMILIAR_RID,
    _collect_profile_stats_band_texts,
    _detect_own_unified_followers_list_from_hierarchy_xml,
    _followers_profile_tabs_visible,
    _normalize_handle,
    _parse_ui_bounds_str,
    _tap_profile_followers_stat,
    detect_followers_list_screen,
    followers_session_list_committed_open_for,
    followers_session_merge_det_for_committed_visual_surface,
    open_followers_list_from_profile,
    verify_app_foreground,
    verify_profile,
)
from logs import log
from instagram_post_verification_completion import hierarchy_proves_expected_instagram_foreground

_PROFILE_TAB_RID_SUFFIXES: tuple[str, ...] = (
    "profile_tab",
    "tab_profile",
    "bottom_bar_profile",
    "profile_avatar",
)


class OwnProfileNavigationOutcome(str, Enum):
    """Fresh destination observed after the own-profile tab click."""

    PROFILE_OPENED = "profile_opened"
    WHAT_HAPPENED_SCREEN = "what_happened_screen"
    RESTRICTION_SCREEN = "restriction_screen"
    LOADING_INTERMEDIATE = "loading_intermediate"
    LOADING_INTERMEDIATE_ON_PROFILE = "loading_intermediate_on_profile"
    HOME_FEED = "home_feed"
    LOGIN_CHALLENGE = "login_challenge"
    UNKNOWN_SCREEN = "unknown_screen"


class NetworkContextState(str, Enum):
    """Diagnostic-only connectivity context derived from already-captured UI."""

    OK = "network_ok"
    SUSPECTED_UNAVAILABLE = "network_suspected_unavailable"
    DEGRADED = "network_degraded"
    UNKNOWN = "network_unknown"


@dataclass(frozen=True)
class OwnProfileNavigationResult:
    outcome: OwnProfileNavigationOutcome
    clicked: bool
    selector: str = ""
    hierarchy_xml: str = field(default="", repr=False)
    loading_retry_used: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)
    observed_at_monotonic: float = 0.0
    ui_epoch: int = 0
    observation_generation: int = 1
    first_observation: OwnProfileNavigationResult | None = field(default=None, repr=False)
    reobservation_used: bool = False

    @property
    def ok(self) -> bool:
        return (
            self.outcome is OwnProfileNavigationOutcome.PROFILE_OPENED
            and not self.evidence.get("failure_reason")
        )


_WHAT_HAPPENED_TITLES = frozenset({"what happened", "ce qui s'est passe", "ce qui s’est passe"})
_RESTRICTION_TITLE = "we added a restriction to your account"
_RESTRICTION_DETAILS = frozenset({"you can't send messages", "you cannot send messages"})
_LOGIN_CHALLENGE_MARKERS = (
    "log in to instagram",
    "enter security code",
    "authentication code",
    "help us confirm it's you",
    "help us confirm it’s you",
    "verify your account",
)
_HOME_MARKERS = frozenset({"your story", "suggested for you"})
_PROFILE_STRUCTURE_RID_MARKERS = (
    "profile_header",
    "profile_tabs_container",
    "profile_tab_layout",
    "profile_tab_icon_view",
    "media_tab",
)
_OWN_PROFILE_CONTROL_MARKERS = frozenset(
    {"edit profile", "share profile", "modifier le profil", "partager le profil"}
)
_PROFILE_HANDLE_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_LOADING_SPINNER_RID_MARKERS = (
    "swipe_refresh_animated_progressbar_container",
)


def _normalize_surface_text(value: str) -> str:
    return " ".join(html.unescape(str(value or "")).strip().casefold().split())


def _parse_destination_nodes(hierarchy_xml: str) -> list[dict[str, str]]:
    raw = str(hierarchy_xml or "").strip()
    if not raw:
        return []
    try:
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            root = ET.fromstring(f"<wrap>{raw}</wrap>")
    except Exception:
        return []
    return [
        {
            "text": str(node.get("text") or node.get("content-desc") or "").strip(),
            "resource_id": str(node.get("resource-id") or "").strip(),
            "class_name": str(node.get("class") or "").strip(),
            "selected": str(node.get("selected") or "").strip().casefold(),
        }
        for node in root.iter()
    ]


def _looks_like_profile_handle(raw: str) -> bool:
    value = str(raw or "").strip().lstrip("@")
    return bool(value and _PROFILE_HANDLE_RE.fullmatch(value))


def _extract_canonical_profile_username_from_nodes(
    nodes: list[dict[str, str]],
    *,
    hierarchy_xml_len: int,
) -> tuple[str, str, dict[str, Any]]:
    meta: dict[str, Any] = {
        "action_bar_title": "",
        "candidate_texts": [],
        "hierarchy_xml_len": hierarchy_xml_len,
    }
    if not nodes:
        return "", "hierarchy_xml_parse_failed", meta

    candidates: list[tuple[int, str, str]] = []
    for node in nodes:
        rid = node["resource_id"].casefold()
        value = str(node["text"] or "").strip().lstrip("@")
        if not _looks_like_profile_handle(value):
            continue
        if "action_bar_title" in rid or "action_bar_large_title" in rid:
            meta["action_bar_title"] = value
            candidates.append((0, value, "action_bar_title"))
        elif "profile_header" in rid and "username" in rid:
            candidates.append((1, value, "profile_header_username"))
        elif "username" in rid and "row_search" not in rid:
            candidates.append((2, value, "username_resource_id"))
        elif "title" in rid:
            candidates.append((3, value, "title_resource_id"))
    if not candidates:
        return "", "own_profile_username_not_found", meta
    candidates.sort(key=lambda item: item[0])
    meta["candidate_texts"] = [
        {"username": value, "method": method, "rank": rank}
        for rank, value, method in candidates[:8]
    ]
    _, username, method = candidates[0]
    return username, method, meta


def extract_canonical_profile_username_from_hierarchy(
    hierarchy_xml: str,
) -> tuple[str, str, dict[str, Any]]:
    """Extract the strongest profile title/username from one hierarchy.

    This is shared by destination classification and Identity Guard so the
    same Instagram resource-id variants cannot be interpreted differently.
    """
    raw = str(hierarchy_xml or "")
    return _extract_canonical_profile_username_from_nodes(
        _parse_destination_nodes(raw),
        hierarchy_xml_len=len(raw),
    )


def _loading_signal_present(nodes: list[dict[str, str]], text_set: set[str]) -> bool:
    return (
        any(
            value in {"loading", "loading...", "chargement", "chargement..."}
            for value in text_set
        )
        or any("progressbar" in node["class_name"].casefold() for node in nodes)
        or any(
            marker in node["resource_id"].casefold()
            for node in nodes
            for marker in _LOADING_SPINNER_RID_MARKERS
        )
    )


def classify_own_profile_destination(
    hierarchy_xml: str,
    *,
    expected_username: str = "",
) -> tuple[OwnProfileNavigationOutcome, dict[str, Any]]:
    """Classify one fresh post-click hierarchy without treating the click as proof."""
    nodes = _parse_destination_nodes(hierarchy_xml)
    texts = [_normalize_surface_text(node["text"]) for node in nodes if node["text"]]
    text_set = set(texts)
    evidence: dict[str, Any] = {
        "hierarchy_xml_len": len(str(hierarchy_xml or "")),
        "action_bar_title": "",
        "expected_username": str(expected_username or "").strip().lstrip("@"),
        "profile_structure_present": False,
        "own_profile_control_present": False,
        "profile_tab_selected": False,
        "network_context": NetworkContextState.UNKNOWN.value,
    }

    if _RESTRICTION_TITLE in text_set or any(value in _RESTRICTION_DETAILS for value in text_set):
        return OwnProfileNavigationOutcome.RESTRICTION_SCREEN, evidence
    if any(value in _WHAT_HAPPENED_TITLES for value in text_set):
        return OwnProfileNavigationOutcome.WHAT_HAPPENED_SCREEN, evidence
    if any(marker in value for value in texts for marker in _LOGIN_CHALLENGE_MARKERS):
        return OwnProfileNavigationOutcome.LOGIN_CHALLENGE, evidence

    action_bar_title, title_method, title_meta = _extract_canonical_profile_username_from_nodes(
        nodes,
        hierarchy_xml_len=len(str(hierarchy_xml or "")),
    )
    profile_structure_present = False
    profile_tab_selected = False
    for node in nodes:
        rid = node["resource_id"].casefold()
        if any(marker in rid for marker in _PROFILE_STRUCTURE_RID_MARKERS):
            profile_structure_present = True
        if rid.endswith("/profile_tab") and node["selected"] == "true":
            profile_tab_selected = True
    own_profile_control_present = any(value in _OWN_PROFILE_CONTROL_MARKERS for value in text_set)
    evidence.update(
        {
            "action_bar_title": action_bar_title,
            "profile_title_method": title_method,
            "profile_title_candidate_count": len(title_meta.get("candidate_texts") or []),
            "profile_structure_present": profile_structure_present,
            "own_profile_control_present": own_profile_control_present,
            "profile_tab_selected": profile_tab_selected,
        }
    )

    expected = _normalize_handle(expected_username or "")
    actual = _normalize_handle(action_bar_title)
    exact_expected_title = bool(expected and actual and actual == expected)
    generic_profile_proof = bool(
        action_bar_title
        and (profile_structure_present or own_profile_control_present or profile_tab_selected)
    )
    loading_present = _loading_signal_present(nodes, text_set)
    evidence["loading_present"] = loading_present
    evidence["network_context"] = (
        NetworkContextState.SUSPECTED_UNAVAILABLE.value
        if loading_present
        else NetworkContextState.OK.value
        if exact_expected_title or generic_profile_proof
        else NetworkContextState.UNKNOWN.value
    )

    confirmed_alternate_title = bool(
        expected and actual and actual != expected and generic_profile_proof
    )
    if confirmed_alternate_title:
        # A positively detected alternate username remains authoritative even
        # if a spinner is also visible. Connectivity context cannot suppress a
        # confirmed mismatch at the later Identity Guard boundary.
        evidence["destination_proof"] = "confirmed_own_profile_alternate_title"
        return OwnProfileNavigationOutcome.PROFILE_OPENED, evidence

    profile_ready_despite_refresh = bool(
        own_profile_control_present and (exact_expected_title or generic_profile_proof)
    )
    if loading_present and (exact_expected_title or generic_profile_proof) and not profile_ready_despite_refresh:
        evidence["destination_proof"] = "profile_surface_loading"
        return OwnProfileNavigationOutcome.LOADING_INTERMEDIATE_ON_PROFILE, evidence

    if exact_expected_title or generic_profile_proof:
        evidence["destination_proof"] = (
            "exact_expected_action_bar_title" if exact_expected_title else "profile_surface_composite"
        )
        return OwnProfileNavigationOutcome.PROFILE_OPENED, evidence

    if loading_present:
        return OwnProfileNavigationOutcome.LOADING_INTERMEDIATE, evidence

    home_marker_count = len(_HOME_MARKERS.intersection(text_set))
    feed_tab_selected = any(
        node["resource_id"].casefold().endswith("/feed_tab") and node["selected"] == "true"
        for node in nodes
    )
    if feed_tab_selected or "your story" in text_set:
        evidence["home_marker_count"] = home_marker_count
        return OwnProfileNavigationOutcome.HOME_FEED, evidence
    return OwnProfileNavigationOutcome.UNKNOWN_SCREEN, evidence


def _dump_fresh_hierarchy(d: u2.Device) -> str:
    try:
        try:
            return str(d.dump_hierarchy(compressed=False) or "")
        except TypeError:
            return str(d.dump_hierarchy() or "")
    except Exception:
        return ""


def _instagram_package_candidates(
    d: u2.Device,
    expected_package_name: str | None = None,
) -> list[str]:
    pkgs: list[str] = []
    expected = str(expected_package_name or "").strip()
    if expected:
        pkgs.append(expected)
    try:
        cur = (d.app_current() or {}).get("package")
        if cur:
            pkgs.append(str(cur))
    except Exception:
        pass
    cfg = str(getattr(config, "INSTAGRAM_PACKAGE", "") or "").strip()
    if cfg and cfg not in pkgs:
        pkgs.append(cfg)
    if "com.instagram.android" not in pkgs:
        pkgs.append("com.instagram.android")
    return pkgs


def _own_profile_operator_reason(hierarchy: str, package: str) -> str:
    """Classify already-read interruptions; never perform a recovery gesture."""
    if classify_instagram_human_confirmation(hierarchy, package_name=package).detected:
        return "instagram_human_confirmation_required"
    if classify_instagram_ads_data_consent_popup(hierarchy, package_name=package).detected:
        return ADS_CONSENT_STOP_REASON
    screen = str(extract_login_screen_signals_from_hierarchy(hierarchy).get("screen_type") or "")
    if screen in {
        "save_login_info_prompt", "instagram_turn_on_notifications_prompt",
        "connected_post_login_location_services_prompt", "android_instagram_notification_settings",
        "google_password_manager_save_prompt", "samsung_pass_save_password_prompt",
        "password_required_dialog", "logout_confirmation_prompt",
        "login_form_empty", "login_form_prefilled_username", "continue_password_only",
        "join_instagram_landing", "account_picker", "continue_as_candidate",
        "add_account_sheet", "account_switcher_sheet",
    }:
        return "own_profile_interruption_requires_operator"
    return ""


def _own_profile_xml_package_proved(hierarchy: str, package: str) -> bool:
    """Package evidence for a read-only reobservation, never proof of readiness."""
    if not hierarchy or not package:
        return False
    try:
        packages = {n.get("package") for n in ET.fromstring(hierarchy).iter() if n.get("package")}
    except ET.ParseError:
        return False
    return package in packages and packages <= {package, "com.android.systemui"}


_NATIVE_PROFILE_METRICS = (
    ("followers", "profile_header_followers_stacked_familiar", "profile_header_familiar_followers_value", r"followers?|abonnés?"),
    ("following", "profile_header_following_stacked_familiar", "profile_header_familiar_following_value", r"following|abonnements?"),
    ("posts", "profile_header_post_count_front_familiar", "profile_header_familiar_post_count_value", r"posts?|publications?"),
)


def _exact_profile_header_count(value: str, label: str = "") -> int | None:
    count = r"[0-9]{1,10}|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3}){1,3}"
    suffix = rf"\s*(?:{label})" if label else ""
    match = re.fullmatch(rf"({count}){suffix}", value.strip(), re.IGNORECASE)
    if not match:
        return None
    number = int(re.sub(r"\s", "", match[1]))
    return number if number <= 2147483647 else None


def read_native_own_profile_counts(hierarchy: str, *, package: str, username: str) -> dict[str, int]:
    """Read only exact counts from the package-bound, already verified header."""
    if not _own_profile_xml_package_proved(hierarchy, package):
        return {}
    expected = _normalize_handle(username)
    outcome, evidence = classify_own_profile_destination(hierarchy, expected_username=expected)
    if (outcome is not OwnProfileNavigationOutcome.PROFILE_OPENED or not expected
            or _normalize_handle(evidence["action_bar_title"]) != expected
            or not evidence["own_profile_control_present"] or not evidence["profile_tab_selected"]
            or evidence["profile_title_method"] not in {"action_bar_title", "profile_header_username"}):
        return {}

    prefix = f"{package}:id/"
    nodes = [node for node in ET.fromstring(hierarchy).iter("node") if node.get("package") == package]
    titles = {
        _normalize_handle(node.get("text") or node.get("content-desc") or "")
        for node in nodes if node.get("resource-id") in {
            prefix + "action_bar_title", prefix + "action_bar_large_title_auto_size", prefix + "profile_header_username",
        } and (node.get("text") or node.get("content-desc"))
    }
    if titles != {expected} or any("dialog" in (node.get("class") or "").casefold() for node in nodes):
        return {}
    headers = [node for node in nodes if node.get("resource-id") == prefix + "profile_header_container"]
    if len(headers) != 1 or not any(
        node.get("package") == package and node.get("clickable") == "true" and node.get("enabled") != "false"
        and _normalize_surface_text(node.get("content-desc") or node.get("text") or "") in {"edit profile", "modifier le profil"}
        for node in headers[0].iter("node")
    ):
        return {}

    counts = {}
    header_nodes = [node for node in headers[0].iter("node") if node.get("package") == package]
    for metric, container_id, value_id, label in _NATIVE_PROFILE_METRICS:
        containers = [node for node in header_nodes if node.get("resource-id") == prefix + container_id]
        if len(containers) != 1:
            continue
        container = containers[0]
        values = {_exact_profile_header_count(container.get("content-desc") or "", label)}
        for node in container.iter("node"):
            if node.get("package") == package and node.get("resource-id") == prefix + value_id:
                values.add(_exact_profile_header_count(node.get("text") or node.get("content-desc") or ""))
        values.discard(None)
        if len(values) == 1:
            counts[metric] = values.pop()
    return counts


def _h3_recovery_nodes(xml: str, package: str) -> list[ET.Element]:
    nodes = list(ET.fromstring(xml).iter("node"))
    empty_chrome = {f"{package}:id/{name}" for name in (
        "modal_container", "overlay_layout_container", "bottom_sheet_camera_container",
    )}
    for node in nodes:
        resource_id = node.get("resource-id", "")
        if resource_id in empty_chrome:
            if len(node) or node.get("clickable") == "true" or node.get("text") or node.get("content-desc"):
                return []
        elif ("dialog" in node.get("class", "").casefold()
              or any(marker in resource_id.casefold() for marker in (
                  "bottom_sheet", "dialog", "modal", "notification_shade", "notification_panel",
              ))):
            return []
    return nodes


def _h3_back_source_title(nodes: list[ET.Element], package: str, navigation_ids: tuple[str, ...]) -> str:
    """Prove the visible Back control and a unique header on a nested surface."""
    ids = {f"{package}:id/{name}" for name in navigation_ids}
    if any(n.get("resource-id") in ids for n in nodes):
        return ""
    clone_nodes = [n for n in nodes if n.get("package") == package]
    back = [n for n in clone_nodes if n.get("resource-id") == f"{package}:id/action_bar_button_back"]
    titles = [n for n in clone_nodes if n.get("resource-id") == f"{package}:id/action_bar_title"]
    if len(back) != 1 or len(titles) != 1:
        return ""
    button = back[0]
    bounds = _parse_ui_bounds_str(button.get("bounds"))
    if (button.get("enabled") != "true" or button.get("clickable") != "true"
            or button.get("visible-to-user") == "false" or titles[0].get("visible-to-user") == "false"
            or not bounds or bounds["left"] < 0 or bounds["top"] < 0):
        return ""
    title = str(titles[0].get("text") or titles[0].get("content-desc") or "").strip()
    return _normalize_handle(title) if _looks_like_profile_handle(title) else ""


def _tap_handoff_profile_tab(
    d: u2.Device, package: str, expected: str,
    *, h3_recovery_blocker: Callable[[], str] | None = None,
) -> bool:
    """Select the clone's actual tab in the same fresh hierarchy used for admission."""
    import device_action_latch
    from uiautomator2.xpath import PageSource
    from instagram_post_verification_completion import (
        classify_navigation_education_prompt, dismiss_navigation_education_prompt_once,
    )

    if not expected or not re.fullmatch(r"com\.instagram\.[a-zA-Z0-9_.]+", package):
        return False
    tab_ids = tuple(name for name in _PROFILE_TAB_RID_SUFFIXES if name != "profile_avatar")
    bar_ids = ("tab_bar", "main_tab_bar", "bottom_navigation", "bottom_nav")
    def ids(names):
        return " or ".join(f"@resource-id='{package}:id/{name}'" for name in names)

    package_predicate = f"@package='{package}'"
    tab = f"//*[{package_predicate} and ({ids(tab_ids)})]"
    bar = f"//*[{package_predicate} and ({ids(bar_ids)})]"
    label = " or ".join(f"@{attr}='{value}'" for attr in ("content-desc", "text")
                        for value in ("Profile", "Profil"))
    scoped = f"{bar}//*[{package_predicate} and ({label} or {ids(('profile_avatar',))})]"
    returns = 0
    parent = ""
    recovery_deadline = 0.0

    def recovery_allows_dispatch() -> bool:
        reason = h3_recovery_blocker() if h3_recovery_blocker is not None else "recovery_disabled"
        if not reason and time.monotonic() >= recovery_deadline:
            reason = "navigation_budget_exhausted"
        if reason:
            log("info", "h3_followers_recovery_blocked", reason=reason, back_count=returns)
        return not reason

    # One existing education dismissal, up to two guarded Returns and a final observation.
    for attempt in range(4):
        epoch = ui_continuity_v1.observe("h3_profile_tab:source")
        xml = _dump_fresh_hierarchy(d)
        if not _own_profile_xml_package_proved(xml, package) or not verify_app_foreground(d, package):
            return False
        verdict, evidence = classify_own_profile_destination(xml, expected_username=expected)
        if verdict in {OwnProfileNavigationOutcome.RESTRICTION_SCREEN, OwnProfileNavigationOutcome.LOGIN_CHALLENGE,
                       OwnProfileNavigationOutcome.WHAT_HAPPENED_SCREEN} or _own_profile_operator_reason(xml, package):
            return False
        if (evidence.get("own_profile_control_present") or evidence.get("profile_tab_selected")) and (
                evidence.get("action_bar_title") and _normalize_handle(evidence["action_bar_title"]) != _normalize_handle(expected)):
            return False
        education = classify_navigation_education_prompt(xml, expected_package_name=package)
        if education["state"] != "absent":
            if attempt or education["state"] != "proved":
                return False
            ui_continuity_v1.require_epoch(epoch, "h3_profile_tab:known_recovery")
            device_action_latch.assert_device_action_allowed("h3_profile_tab:known_recovery")
            if not dismiss_navigation_education_prompt_once(d, hierarchy_xml=xml, expected_package_name=package).dismissed:
                return False
            continue
        recovery_nodes = _h3_recovery_nodes(xml, package) if returns else None
        if returns and (not recovery_nodes or any(
            node.get("resource-id") in {
                f"{package}:id/unified_follow_list_tab_layout",
                f"{package}:id/follow_list_container",
            } for node in recovery_nodes
        )):
            return False
        admitted = hierarchy_proves_expected_instagram_foreground(xml, package) or verdict in {
            OwnProfileNavigationOutcome.HOME_FEED, OwnProfileNavigationOutcome.PROFILE_OPENED,
        }
        matches = []
        if admitted:
            source = PageSource(xml)
            matches = d.xpath(tab).all(source=source) or d.xpath(scoped).all(source=source)
        if returns == 1 and verdict is OwnProfileNavigationOutcome.PROFILE_OPENED:
            if _normalize_handle(evidence["action_bar_title"]) not in {parent, _normalize_handle(expected)}:
                return False
        if len(matches) == 1:
            node = matches[0]
            x1, y1, x2, y2 = node.bounds
            if x1 < 0 or y1 < 0 or x2 <= x1 or y2 <= y1 or node.attrib.get("enabled") == "false":
                return False
            if returns and not recovery_allows_dispatch():
                return False
            ui_continuity_v1.require_epoch(epoch, "h3_profile_tab:dispatch")
            device_action_latch.assert_device_action_allowed("h3_profile_tab:dispatch")
            node.click()
            return True
        if matches or h3_recovery_blocker is None or returns >= 2:
            return False
        if recovery_nodes is None:
            recovery_nodes = _h3_recovery_nodes(xml, package)
        title = _h3_back_source_title(recovery_nodes, package, bar_ids + _PROFILE_TAB_RID_SUFFIXES)
        if not title:
            return False
        followers = _detect_own_unified_followers_list_from_hierarchy_xml(
            xml, source_profile_username=title,
        )
        if returns == 0:
            if (admitted or title == _normalize_handle(expected) or not followers["detected"]
                    or _normalize_handle(followers["action_bar_title"]) != title):
                return False
            parent = title
            recovery_deadline = time.monotonic() + min(2.5, float(config.BACK_TO_SEARCH_MAX_WAIT_S))
        elif (followers["has_tab_layout"] or followers["follow_list_container_present"]
              or title != parent or verdict is not OwnProfileNavigationOutcome.PROFILE_OPENED
              or not evidence["profile_structure_present"] or evidence.get("loading_present")
              or _normalize_handle(evidence["action_bar_title"]) != parent):
            return False
        if not recovery_allows_dispatch():
            return False
        ui_continuity_v1.require_epoch(epoch, "h3_profile_tab:followers_back")
        device_action_latch.assert_device_action_allowed("h3_profile_tab:followers_back")
        d.press("back")
        returns += 1
        log("info", "h3_followers_recovery_back_dispatched", back_count=returns)
    return False


def navigate_to_own_profile_from_bottom_nav(
    d: u2.Device,
    *,
    expected_package_name: str | None = None,
    expected_username: str = "",
    strict_handoff: bool = False,
    on_first_refusal: Callable[[OwnProfileNavigationResult], bool | None] | None = None,
    h3_recovery_blocker: Callable[[], str] | None = None,
) -> OwnProfileNavigationResult:
    """Click own profile and return a bounded, fresh destination verdict."""
    log("info", "welcome_baseline_own_profile_open_started")
    pkg = str(
        expected_package_name
        or getattr(config, "INSTAGRAM_PACKAGE", "")
        or ""
    ).strip()
    if not verify_app_foreground(d, pkg):
        actual_package = ""
        try:
            actual_package = str((d.app_current() or {}).get("package") or "").strip()
        except Exception:
            actual_package = ""
        hierarchy = ""
        if not actual_package:
            try:
                hierarchy = str(d.dump_hierarchy(compressed=False) or "")
            except TypeError:
                hierarchy = str(d.dump_hierarchy() or "")
            except Exception:
                hierarchy = ""
        if not hierarchy_proves_expected_instagram_foreground(hierarchy, pkg):
            log(
                "info",
                "welcome_baseline_own_profile_open_failed",
                reason="not_foreground",
                actual_package=actual_package,
                hierarchy_foreground_proof=False,
            )
            return OwnProfileNavigationResult(
                outcome=OwnProfileNavigationOutcome.UNKNOWN_SCREEN,
                clicked=False,
                evidence={"failure_reason": "not_foreground"},
            )
        log(
            "info",
            "welcome_baseline_foreground_proved_by_fresh_hierarchy",
            hierarchy_foreground_proof=True,
        )

    clicked = False
    click_name = ""
    if strict_handoff:
        clicked = _tap_handoff_profile_tab(d, pkg, expected_username, h3_recovery_blocker=h3_recovery_blocker)
        click_name = "h3_package_bound_profile_tab" if clicked else ""
    else:
        for suffix in _PROFILE_TAB_RID_SUFFIXES:
            try:
                sel = d(resourceIdMatches=f".*:id/{suffix}")
                if sel.wait(timeout=0.08):
                    sel.click()
                    clicked = True
                    click_name = f"rid_matches_{suffix}"
                    break
            except Exception:
                continue

        if not clicked:
            for ipkg in _instagram_package_candidates(d, pkg):
                for suffix in _PROFILE_TAB_RID_SUFFIXES:
                    rid = f"{ipkg}:id/{suffix}"
                    try:
                        s = d(resourceId=rid)
                        if s.wait(timeout=0.06):
                            s.click()
                            clicked = True
                            click_name = rid
                            break
                    except Exception:
                        continue
                if clicked:
                    break

        if not clicked:
            for name, factory in (
                ("desc_profile_en", lambda: d(descriptionContains="Profile")),
                ("desc_profile_fr", lambda: d(descriptionContains="Profil")),
                ("text_profile", lambda: d(text="Profile")),
            ):
                try:
                    o = factory()
                    if o.wait(timeout=0.08):
                        o.click()
                        clicked = True
                        click_name = name
                        break
                except Exception:
                    continue

        if not clicked:
            try:
                w, h = d.window_size()
                d.click(int(w * 0.92), int(h * 0.94))
                click_name = "percent_fallback_bottom_right"
                clicked = True
            except Exception:
                pass

    if not clicked:
        log("info", "welcome_baseline_own_profile_open_failed", reason="profile_tab_not_found")
        return OwnProfileNavigationResult(
            outcome=OwnProfileNavigationOutcome.UNKNOWN_SCREEN,
            clicked=False,
            evidence={"failure_reason": "profile_tab_not_found"},
        )

    settle = float(getattr(config, "WELCOME_BASELINE_OWN_PROFILE_SETTLE_S", 1.2) or 1.2)
    if settle > 0:
        time.sleep(settle)

    def observe(generation: int) -> OwnProfileNavigationResult:
        epoch = ui_continuity_v1.observe("own_profile:observation_begin")
        hierarchy = _dump_fresh_hierarchy(d)
        observed_at = time.monotonic()
        outcome, evidence = classify_own_profile_destination(
            hierarchy, expected_username=expected_username,
        )
        operator_reason = _own_profile_operator_reason(hierarchy, pkg)
        if operator_reason:
            outcome = OwnProfileNavigationOutcome.UNKNOWN_SCREEN
            evidence = {**evidence, "failure_reason": operator_reason, "operator_action_required": True}
        evidence = {
            **evidence,
            "first_refused_predicate": (
                "operator_interruption_absent" if operator_reason
                else "destination_not_proved" if outcome is not OwnProfileNavigationOutcome.PROFILE_OPENED
                else ""
            ),
        }
        ui_continuity_v1.finish_observation(epoch, "own_profile:observation_complete")
        return OwnProfileNavigationResult(
            outcome=outcome, clicked=True, selector=click_name, hierarchy_xml=hierarchy,
            evidence=evidence, observed_at_monotonic=observed_at, ui_epoch=epoch,
            observation_generation=generation,
        )

    first = observe(1)
    result = first
    extra_started_at = time.monotonic()
    if not first.ok:
        # Retain the causal bytes before any wait/read or possible continuity loss.
        retained = on_first_refusal(first) if on_first_refusal is not None else None
        eligible = first.outcome in {
            OwnProfileNavigationOutcome.UNKNOWN_SCREEN,
            OwnProfileNavigationOutcome.LOADING_INTERMEDIATE,
            OwnProfileNavigationOutcome.LOADING_INTERMEDIATE_ON_PROFILE,
        } and not first.evidence.get("operator_action_required")
        package_proved = _own_profile_xml_package_proved(first.hierarchy_xml, pkg)
        if retained is False:
            result = replace(first, evidence={**first.evidence, "failure_reason": "first_observation_retention_failed"})
        elif eligible and package_proved:
            try:
                retry_s = float(getattr(config, "OWN_PROFILE_DESTINATION_LOADING_RETRY_S", 1.0))
                retry_s = min(1.0, max(0.0, retry_s)) if math.isfinite(retry_s) else 1.0
            except (TypeError, ValueError):
                retry_s = 1.0
            if time.monotonic() - extra_started_at + retry_s <= 5.0:
                ui_continuity_v1.require_epoch(first.ui_epoch, "own_profile:before_reobservation")
                if retry_s:
                    time.sleep(retry_s)
                if time.monotonic() - extra_started_at <= 5.0:
                    result = observe(2)
                    # The new XML replaces all prior surface/identity authority.
                    failure = ""
                    if not _own_profile_xml_package_proved(result.hierarchy_xml, pkg):
                        failure = "reobservation_package_unproved"
                    elif result.ok and not verify_app_foreground(d, pkg):
                        failure = "reobservation_foreground_unproved"
                    elif not result.ok:
                        failure = result.evidence.get("failure_reason") or "destination_unproved_after_reobservation"
                    if time.monotonic() - extra_started_at > 5.0:
                        failure = "reobservation_budget_exceeded"
                    ui_continuity_v1.require_epoch(first.ui_epoch, "own_profile:reobservation_admission")
                    result = replace(
                        result, first_observation=first, reobservation_used=True,
                        loading_retry_used=first.outcome in {
                            OwnProfileNavigationOutcome.LOADING_INTERMEDIATE,
                            OwnProfileNavigationOutcome.LOADING_INTERMEDIATE_ON_PROFILE,
                        },
                        evidence={**result.evidence, **({"failure_reason": failure} if failure else {})},
                    )
                else:
                    result = replace(first, evidence={**first.evidence, "failure_reason": "reobservation_budget_exceeded"})
            else:
                result = replace(first, evidence={**first.evidence, "failure_reason": "reobservation_budget_exceeded"})
        elif eligible:
            result = replace(first, evidence={**first.evidence, "failure_reason": "initial_observation_package_unproved"})

    evidence = {
        **result.evidence,
        "first_destination_outcome": first.outcome.value,
        "first_refused_predicate": first.evidence.get("first_refused_predicate", ""),
        "first_hierarchy_sha256": hashlib.sha256(first.hierarchy_xml.encode("utf-8")).hexdigest(),
        "hierarchy_sha256": hashlib.sha256(result.hierarchy_xml.encode("utf-8")).hexdigest(),
        "reobservation_used": result.reobservation_used,
        "observation_generation": result.observation_generation,
    }
    if strict_handoff and result.ok:
        ui_continuity_v1.require_epoch(result.ui_epoch, "h3_profile_tab:destination")
        if (not _own_profile_xml_package_proved(result.hierarchy_xml, pkg)
                or not verify_app_foreground(d, pkg)
                or not expected_username
                or _normalize_handle(evidence.get("action_bar_title", "")) != _normalize_handle(expected_username)):
            evidence["failure_reason"] = "h3_own_profile_identity_unproved"
    result = replace(result, evidence=evidence)

    if not result.ok:
        log(
            "info",
            "welcome_baseline_own_profile_open_failed",
            reason=result.evidence.get("failure_reason") or first.evidence.get("failure_reason") or "destination_not_proved",
            selector=click_name,
            destination_outcome=result.outcome.value,
            loading_retry_used=result.loading_retry_used,
            destination_evidence=evidence,
        )
        return result

    log(
        "info",
        "welcome_baseline_own_profile_open_success",
        selector=click_name,
        destination_outcome=result.outcome.value,
        destination_evidence=evidence,
    )
    return result


def open_own_profile_from_bottom_nav(
    d: u2.Device,
    *,
    expected_package_name: str | None = None,
    expected_username: str = "",
    strict_handoff: bool = False,
    h3_recovery_blocker: Callable[[], str] | None = None,
) -> bool:
    """Compatibility wrapper that is true only after own-profile destination proof."""
    return navigate_to_own_profile_from_bottom_nav(
        d,
        expected_package_name=expected_package_name,
        expected_username=expected_username,
        strict_handoff=strict_handoff,
        h3_recovery_blocker=h3_recovery_blocker,
    ).ok


def _header_has_follow_others_cta(d: u2.Device) -> bool:
    """True when a Follow/Suivre CTA is visible anywhere on screen (not header-scoped)."""
    probes = (
        lambda: d(text="Follow"),
        lambda: d(text="Suivre"),
        lambda: d(textContains="Follow back"),
        lambda: d(descriptionContains="Follow"),
    )
    for fact in probes:
        try:
            if fact().exists(timeout=0.06):
                return True
        except Exception:
            continue
    return False


def _strict_own_profile_username_verified(
    d: u2.Device,
    expected_username: str,
) -> tuple[bool, dict[str, Any]]:
    """Require exact handle proof (live signals or hierarchy) before bypassing Follow CTA heuristics."""
    meta: dict[str, Any] = {}
    exp = _normalize_handle(expected_username or "")
    if not exp:
        return False, meta

    ok = verify_profile(d, expected_username)
    meta["verify_profile_ok"] = bool(ok)
    if ok:
        meta["verification_method"] = "verify_profile"
        return True, meta

    try:
        from account_identity_guard import (
            _dump_hierarchy,
            _extract_own_profile_username_from_hierarchy,
            normalize_account_username,
        )

        hierarchy = _dump_hierarchy(d)
        actual_raw, method, hier_meta = _extract_own_profile_username_from_hierarchy(hierarchy)
        meta["hierarchy_meta"] = hier_meta
        if normalize_account_username(actual_raw) == exp:
            meta["verification_method"] = f"own_profile_username_exact:{method}"
            return True, meta
    except Exception:
        pass
    return False, meta


def verify_own_profile(
    d: u2.Device,
    expected_username: str,
) -> tuple[bool, dict[str, Any]]:
    """
    Confirm we are on the logged-in account profile (not a candidate / external profile).
    """
    meta: dict[str, Any] = {
        "expected_username": str(expected_username or ""),
        "profile_tabs_visible": False,
        "stats_band_present": False,
        "follow_cta_on_header": False,
        "on_followers_list": False,
    }
    exp = _normalize_handle(expected_username or "")
    det_list = detect_followers_list_screen(
        d, source_profile_username=str(expected_username or "")
    )
    meta["on_followers_list"] = bool(det_list.get("is_followers_list"))
    if meta["on_followers_list"]:
        log(
            "info",
            "welcome_baseline_own_profile_open_failed",
            reason="still_on_followers_list",
        )
        return False, meta

    meta["profile_tabs_visible"] = bool(_followers_profile_tabs_visible(d))
    try:
        w, h = d.window_size()
        band = _collect_profile_stats_band_texts(d, w, h)
        meta["stats_band_present"] = bool(band)
    except Exception:
        meta["stats_band_present"] = False

    meta["follow_cta_on_header"] = _header_has_follow_others_cta(d)

    strict_username_ok = False
    if exp:
        strict_username_ok, strict_meta = _strict_own_profile_username_verified(
            d,
            expected_username,
        )
        meta.update(strict_meta)

    if strict_username_ok:
        if meta["follow_cta_on_header"]:
            log(
                "info",
                "welcome_baseline_follow_cta_present_on_verified_own_profile_ignored",
                expected_username=expected_username,
                verification_method=str(meta.get("verification_method") or ""),
                profile_tabs_visible=meta["profile_tabs_visible"],
                stats_band_present=meta["stats_band_present"],
            )
        log(
            "info",
            "welcome_baseline_own_profile_verified",
            expected_username=expected_username,
            profile_tabs_visible=meta["profile_tabs_visible"],
            stats_band_present=meta["stats_band_present"],
            verification_method=str(meta.get("verification_method") or ""),
            follow_cta_ignored=bool(meta["follow_cta_on_header"]),
        )
        return True, meta

    if meta["follow_cta_on_header"]:
        log(
            "info",
            "welcome_baseline_own_profile_open_failed",
            reason="follow_cta_present_not_own_profile",
        )
        return False, meta

    if not exp:
        ok = bool(meta["profile_tabs_visible"] or meta["stats_band_present"])
        if ok:
            log("info", "welcome_baseline_own_profile_verified", username_match="skipped_no_expected")
        return ok, meta

    ok = bool(meta.get("verify_profile_ok"))
    if not ok and meta["profile_tabs_visible"] and meta["stats_band_present"]:
        ok = True
        meta["verify_profile_fallback"] = "profile_chrome_without_username_match"
    if ok:
        log(
            "info",
            "welcome_baseline_own_profile_verified",
            expected_username=expected_username,
            profile_tabs_visible=meta["profile_tabs_visible"],
            stats_band_present=meta["stats_band_present"],
        )
    return bool(ok), meta


def _merge_det_if_followers_list_committed_open(
    det: dict[str, Any],
    account_username: str,
    open_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Reuse visual_fallback proof from open_followers_list_from_profile when session is committed."""
    if not followers_session_list_committed_open_for(account_username):
        return det
    return followers_session_merge_det_for_committed_visual_surface(
        det,
        session_vf_detail_for_loop=None,
        open_list_meta=open_meta if isinstance(open_meta, dict) else None,
    )


def open_own_followers_list_from_own_profile(
    d: u2.Device,
    account_username: str,
    *,
    pkg: str | None = None,
    followers_open_wait_s: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """
    Tap Followers stat on own profile and confirm followers list surface.
    Reuses followers-list open helpers with source = own account username.
    """
    pkg = pkg or str(getattr(config, "INSTAGRAM_PACKAGE", "") or "")
    account_username = str(account_username or "").strip()
    log("info", "welcome_baseline_own_followers_open_started", account_username=account_username)

    det_pre = detect_followers_list_screen(d, source_profile_username=account_username)
    if bool(det_pre.get("is_followers_list")):
        log(
            "info",
            "welcome_baseline_own_followers_open_success",
            method="already_on_followers_list",
        )
        return True, {"open_method": "already_on_followers_list", "det": det_pre}

    ok_open, open_meta = open_followers_list_from_profile(
        d,
        account_username,
        pkg,
        profile_verified=True,
    )
    if not ok_open:
        log(
            "info",
            "welcome_baseline_own_followers_open_failed",
            reason=str((open_meta or {}).get("failure_reason") or "open_followers_list_failed"),
        )
        return False, open_meta if isinstance(open_meta, dict) else {}

    wait_s = (
        float(followers_open_wait_s)
        if followers_open_wait_s is not None
        else float(getattr(config, "WELCOME_BASELINE_FOLLOWERS_OPEN_WAIT_S", 4.0) or 4.0)
    )
    if wait_s > 0:
        time.sleep(min(wait_s, 8.0))

    det = detect_followers_list_screen(d, source_profile_username=account_username)
    det = _merge_det_if_followers_list_committed_open(det, account_username, open_meta)
    if not bool(det.get("is_followers_list")):
        ok_tap, tap_diag = _tap_profile_followers_stat(d)
        if ok_tap:
            time.sleep(min(wait_s, 6.0))
            det = detect_followers_list_screen(d, source_profile_username=account_username)
            det = _merge_det_if_followers_list_committed_open(det, account_username, open_meta)
        if not bool(det.get("is_followers_list")):
            log(
                "info",
                "welcome_baseline_own_followers_open_failed",
                reason="followers_list_not_detected",
                tap_retried=bool(ok_tap),
            )
            return False, {
                "open_meta": open_meta,
                "tap_diag": tap_diag,
                "det": det,
            }

    log(
        "info",
        "welcome_baseline_own_followers_open_success",
        open_detection_method=str(det.get("open_detection_method") or open_meta.get("open_detection_method") or ""),
        candidate_username_count=int(det.get("candidate_username_count") or 0),
    )
    log(
        "info",
        "welcome_baseline_followers_surface_verified",
        is_followers_list=True,
        signals=list(det.get("signals") or [])[:12],
        action_bar_title=str(det.get("action_bar_title") or "")[:80],
    )
    return True, {"open_meta": open_meta, "det": det}
