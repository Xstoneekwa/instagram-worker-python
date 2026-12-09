"""Dormant local selection from a committed Like and the verified open post."""
from __future__ import annotations

from concurrent.futures import Future, wait
import re
import hashlib
from uuid import UUID
import threading
import time
from typing import NamedTuple
import xml.etree.ElementTree as ET
from unicodedata import normalize

_LOOKUP_SLOT = threading.BoundedSemaphore(1)
_TRACE_SLOT = threading.BoundedSemaphore(1)
_FR = frozenset("le la les du des dans avec pour une notre nous cette sur est".split())
_EN = frozenset("the this that with and for from our these your into are".split())
_FR_LANGUAGE = _FR | frozenset(
    "à chaque chez je mes quand quel quelle qui votre vos vous leurs sont août février juillet décembre fête".split()
)
_EN_LANGUAGE = _EN | frozenset(
    "does he she they we you what when where which who would could should been were".split()
)
_UNCERTAIN_MEANING = frozenset("pas sans jamais aucun no not without never isn don".split())
_FR_LANGUAGE_PHRASES = (
    ("grossesse", "pilosité"), ("rebelote", "et", "10", "de", "der"),
    ("eau", "calme"), ("petite", "dernière"),
)
_EN_LANGUAGE_PHRASES = (("bucket", "list"), ("strength", "training"))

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


def first_cell(opened, binding, handle, package, *, tap_context=None):
    if opened.get("ok") is not True or opened.get("post_detected") is not True:
        return False
    intent = opened.get("post_open_intent")
    if isinstance(intent, dict):
        indices = opened.get("comment_cell_indices")
        if indices == (1,1) and intent.get("source_branch") == "SAFE":
            # This producer uses one-based positions; authenticate both the grid
            # provenance and the independent post-tap receipt before accepting it.
            observed = post_first_observation(opened,binding,handle,package,
                                              verified_view=True,tap_context=tap_context)
            return bool(observed and observed.get("post"))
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


def _split_feed_caption(root, handle, prefix):
    """Attribute a caption only inside the first header/media/footer group."""
    def visible(n):
        return n.get("visible-to-user") != "false"

    def named(n, name):
        return [x for x in n.iter("node") if visible(x) and x.get("resource-id") == prefix + name]

    lists = named(root, "list")
    if len(lists) != 1:
        return ""
    cells = [n for n in lists[0] if visible(n)]
    if len(cells) < 3:
        return ""
    header, media, footer = cells[:3]
    if len(named(header, "row_feed_profile_header")) != 1 or len(named(media, "zoomable_view_container")) != 1:
        return ""
    authors = named(header, "row_feed_photo_profile_name")
    if len(authors) != 1 or authors[0].get("text", "").casefold() != handle.casefold():
        return ""
    if named(media, "row_feed_profile_header") or named(footer, "row_feed_profile_header"):
        return ""
    if any("collab" in x.get("resource-id","").casefold() for x in header.iter()):
        return ""
    if len(named(footer, "row_feed_button_comment")) != 1:
        return ""
    # The same unlabelled IgTextLayoutView can display an author's own comment.
    # Even an exact username prefix does not establish caption provenance.
    captions = named(footer, "row_feed_caption")
    if len(captions) != 1:
        return ""
    text = captions[0].get("text", "").strip()
    if text.casefold().startswith(handle.casefold() + " "):
        text = text[len(handle):].strip()
    return _complete_caption(text)


def _complete_caption(text):
    if not 0 < len(text) <= 2200 or re.search(r"(?:…|\.\.\.)(?:\s*(?:more|plus|voir plus))?$", text, re.I):
        return ""
    return text


_NATIVE_FEED_CLASS = "androidx.recyclerview.widget.RecyclerView"
_NATIVE_CAPTION_CLASS = "com.instagram.ui.widget.textview.IgTextLayoutView"
_FEED_RECT = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_POST_DATE = re.compile(
    r"(?:\d{1,2} (?:January|February|March|April|May|June|July|August|September|October|November|December)"
    r"(?: \d{4})?|\d+ (?:seconds?|minutes?|hours?|days?|weeks?) ago)(?:\s*•\s*See translation)?"
)
_CAPTION_MORE = re.compile(r"(?:…|\.{3})\s*more$")
_CAPTION_VISIBLE_PREFIX = re.compile(r"\s+(?:…+|\.{3,})$")
_NATIVE_TAG = re.compile(r"(?<![\w#])#[\w]+")
_GENERIC_TERMS = frozenset(
    "about also alors bien bon bonne c ce ces comment comme de des done elle encore et for good great hello ici il ils instagram je just la le les like love mais me merci moi more my nice ok oui photo pl please plus post pour que qui real reel reels salut she so some such super there they toi too top très tu un une very viral voilà vous what when wow you fyp follow followme explore explorepage instagood picoftheday photooftheday tbt trend trending likeforlike likes like4like followforfollow follow4follow beautiful amazing cool content".split()
) | _FR | _EN


class _NativeCaption(NamedTuple):
    attribution: str
    completeness: str = "unknown"
    sufficiency: str = "unassessed"
    caption: str = ""


def _rect(node):
    match = _FEED_RECT.fullmatch(node.get("bounds", ""))
    if match:
        left, top, right, bottom = map(int, match.groups())
        if left < right and top < bottom:
            return left, top, right, bottom
    return None


def _within(inner, outer):
    return bool(inner and outer and outer[0] <= inner[0] < inner[2] <= outer[2]
                and outer[1] <= inner[1] < inner[3] <= outer[3])


def _native_caption_content(text, spans, partial):
    # The last token touching the expander may be clipped, including a hashtag
    # whose accessibility label mirrors the visible prefix.
    caption = text
    tail = re.search(r"(?:#?\w+(?:[’'\-]\w+)*)$", caption) if partial else None
    if tail:
        caption = caption[:tail.start()].rstrip()
    tags = [match[0] for match in _NATIVE_TAG.finditer(caption)]
    if any(tag not in spans or (_FR | _EN).intersection(words(tag)) for tag in tags):
        return "insufficient", ""

    def informative_tag(tag):
        term = normalize("NFKC", tag[1:]).casefold()
        return term.isalpha() and len(term) >= 6 and term not in _GENERIC_TERMS

    prose = _NATIVE_TAG.sub("", caption)
    terms = {term for term in words(prose) if len(term) >= 3 and term.isalpha() and term not in _GENERIC_TERMS}
    # This is an admission floor. The unchanged selector still requires exact
    # bank anchors, unambiguous meaning, and an independently supported language.
    if len(terms) >= 2:
        return "prose", caption
    informative_tags = [tag for tag in tags if informative_tag(tag)]
    if informative_tags and not words(prose):
        return "hashtag", " ".join(informative_tags)
    return "insufficient", ""


def _read_native_446_caption(feed, handle, prefix, *, allow_spaced_ellipsis=False):
    """Read the first contiguous Posts group in the verified 446 hierarchy."""
    def named(node, resource):
        return [child for child in node.iter("node") if child.get("resource-id") == prefix + resource]

    if len(feed) < 3:
        return _NativeCaption("footer_out_of_view")
    header, media, footer = feed[:3]
    viewport = _rect(feed)
    positions = [_rect(cell) for cell in (header, media, footer)]
    if (not all(_within(pos, viewport) and pos[0::2] == viewport[0::2] for pos in positions)
            or positions[0][1] != viewport[1]
            or any(left[3] != right[1] for left, right in zip(positions, positions[1:]))):
        return _NativeCaption("first_group_unproven")
    headers = named(header, "row_feed_profile_header")
    if len(headers) != 1 or named(media, "row_feed_profile_header") or named(footer, "row_feed_profile_header"):
        return _NativeCaption("first_group_unproven")
    authors = named(headers[0], "row_feed_photo_profile_name")
    if (len(authors) != 1 or authors[0].get("text", "").casefold() != handle.casefold()
            or authors[0].get("content-desc", "").casefold() != handle.casefold()
            or any("collab" in node.get("resource-id", "").casefold() for node in header.iter("node"))):
        return _NativeCaption("author_or_collaboration_unproven")
    media_ids = {node.get("resource-id", "") for node in media.iter("node")}
    if (not any(prefix + resource in media_ids for resource in
                ("row_feed_photo_imageview", "carousel_image_media_group", "carousel_video_media_group"))
            or named(media, "row_feed_view_group_buttons")):
        return _NativeCaption("media_unproven")

    if not len(footer):
        return _NativeCaption("caption_not_observed")
    actions, *body = footer
    if (actions.get("resource-id") != prefix + "row_feed_view_group_buttons"
            or len(named(actions, "row_feed_button_like")) != 1
            or len(named(actions, "row_feed_button_comment")) != 1
            or any(node.get("resource-id", "").startswith(prefix + "row_comment_") for node in footer.iter("node"))):
        return _NativeCaption("post_actions_or_comment_ambiguous")
    if not any(node.get("class") == _NATIVE_CAPTION_CLASS for node in footer.iter("node")):
        return _NativeCaption("caption_not_observed")

    # Proven footer order: post actions, optional social Like summary, exactly
    # one standalone text container, post timestamp. An inline comment action,
    # second text container or cropped date invalidates this attribution.
    if len(body) == 3:
        summary, *body = body
        summary_text = [node for node in summary.iter("node")
                        if node.get("class") == "android.widget.TextView" and node.get("text")]
        if (len(summary_text) != 1 or not summary_text[0].get("text", "").startswith("Liked by ")
                or any(node.get("class") == _NATIVE_CAPTION_CLASS for node in summary.iter("node"))):
            return _NativeCaption("footer_ambiguous")
    if len(body) != 2:
        return _NativeCaption("post_date_or_caption_slot_unproven")
    wrapper, date = body
    date_text = date.get("text", "")
    if (wrapper.get("resource-id") or wrapper.get("class") != "android.view.ViewGroup"
            or len(wrapper) != 1 or wrapper[0].get("class") != _NATIVE_CAPTION_CLASS
            or date.get("class") != "android.widget.TextView" or date.get("resource-id")
            or len(date) or date.get("clickable") != "false" or date.get("content-desc") != date_text
            or not _POST_DATE.fullmatch(date_text)):
        return _NativeCaption("post_date_or_caption_slot_unproven")
    layout = wrapper[0]
    rect = _rect(layout)
    ordered = [_rect(node) for node in footer]
    if (not all(_within(pos, positions[2]) for pos in ordered)
            or any(left[3] > right[1] for left, right in zip(ordered, ordered[1:]))
            or not _within(rect, _rect(wrapper))):
        return _NativeCaption("footer_bounds_unproven")

    # Accessibility sometimes mirrors a clickable span at identical bounds.
    # Only collapse identical duplicates, never distinct controls.
    spans = {}
    for node in layout:
        label = node.get("content-desc", "")
        bounds = _rect(node)
        if (node.get("class") != "android.widget.Button" or node.get("resource-id")
                or node.get("clickable") != "true" or node.get("enabled") != "true"
                or len(node) or not label or not _within(bounds, rect)):
            return _NativeCaption("caption_spans_unproven")
        spans[label, bounds] = None
    labels = [label for label, _ in spans]
    text = layout.get("text", "").strip()
    if (not labels or labels[0].casefold() != handle.casefold()
            or not text.casefold().startswith(handle.casefold() + " ") or len(text) > 2200
            or any(label.casefold() == handle.casefold() for label in labels[1:])):
        return _NativeCaption("caption_author_unproven")
    text = text[len(handle):].strip()
    more = _CAPTION_MORE.search(text)
    if more and labels[-1] == "more" and labels.count("more") == 1:
        text = text[:more.start()]
        # Either one exact clickable caption span or the exact complete set of
        # clickable hashtags in the visible excerpt must corroborate the body.
        body_spans = labels[1:-1]
        tokens = text.split()
        prose_spans = [span for span in body_spans if not _NATIVE_TAG.fullmatch(span)]
        if prose_spans != [text.rstrip()] and not (tokens == body_spans and all(_NATIVE_TAG.fullmatch(t) for t in tokens)):
            return _NativeCaption("caption_spans_unproven", "partial")
        completeness = "partial"
    elif ("more" not in labels and text.split() == labels[1:]
          and labels[1:] and all(_NATIVE_TAG.fullmatch(tag) for tag in labels[1:])):
        # Exact visible links prove whole tags. A collapsed state elsewhere on
        # the post remains possible when there is no expander in the snapshot.
        completeness = "unknown"
    elif len(labels) == 1 and _complete_caption(text):
        # The proved caption slot can expose plain prose with only the author
        # span. The visible body says nothing about the rest of the caption.
        completeness = "unknown"
    elif allow_spaced_ellipsis and len(labels) == 1 and (suffix := _CAPTION_VISIBLE_PREFIX.search(text)):
        text = text[:suffix.start()]
        completeness = "partial"
    else:
        return _NativeCaption("caption_spans_unproven")
    sufficiency, caption = _native_caption_content(text, labels[1:], completeness == "partial")
    return _NativeCaption("attributed", completeness, sufficiency, caption)


def _caption_language(caption, tokens):
    """Require two distinct language cues in prose and refuse mixed signals."""
    vocabulary = set(tokens)
    if not _UNCERTAIN_MEANING.isdisjoint(vocabulary):
        return None, "skip_uncertain_meaning"
    if "#" in caption:
        tokens = words(_NATIVE_TAG.sub("", caption))
        vocabulary = set(tokens)
    fr, en = len(_FR_LANGUAGE & vocabulary), len(_EN_LANGUAGE & vocabulary)
    if fr >= 2 and not en:
        return "fr", None
    if en >= 2 and not fr:
        return "en", None
    # These expressions each supply two distinct cues. Their individual
    # words do not expand the general vocabulary or count in hashtags.
    phrase_fr = any(has_phrase(tokens, phrase) for phrase in _FR_LANGUAGE_PHRASES)
    phrase_en = any(has_phrase(tokens, phrase) for phrase in _EN_LANGUAGE_PHRASES)
    if phrase_fr and not (en or phrase_en):
        return "fr", None
    if phrase_en and not (fr or phrase_fr):
        return "en", None
    return None, "skip_language"


def open_context(caption):
    if not caption:
        return {"context": "unavailable", "signal": None}
    language, _ = _caption_language(caption, words(caption))
    return {"context": "attributed", "signal": language}


def caption_from_verified_view(xml, handle, package, *, native_diagnostics=None, allow_spaced_ellipsis=False):
    """Read only the already verified XML snapshot. Require one visible attributed caption."""
    if not isinstance(xml, str) or not xml or len(xml) > 128000 or "<!" in xml or not handle or not package:
        return ""
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, LookupError, ValueError):
        return ""
    # A visible descendant under a hidden parent is not an admissible native observation.
    pending=[root]
    while pending:
        parent=pending.pop()
        for child in list(parent):
            if child.get("visible-to-user")=="false" or child.get("package",package)!=package:
                parent.remove(child)
            else:
                pending.append(child)
    if root.get("visible-to-user")=="false" or root.get("package",package)!=package:
        return ""
    prefix = package + ":id/"
    cards = [n for n in root.iter("node") if n.get("resource-id")==prefix+"row_feed_media_group"]
    if not cards:
        native = [node for node in root.iter("node") if node.get("resource-id") == "android:id/list"
                  and node.get("class") == _NATIVE_FEED_CLASS and node.get("package") == package]
        # The physical post-reference reader requires the package-scoped list.
        # Keep its full-caption fallback on the historical branch, even for a
        # hierarchy containing both kinds of list.
        if native and not any(node.get("resource-id") == prefix + "list" for node in root.iter("node")):
            titles = [node for node in root.iter("node") if node.get("resource-id") == prefix + "action_bar_title"]
            comment_overlay = any(node.get("class") == "android.widget.EditText" or
                                  node.get("resource-id") == prefix + "layout_comment_thread_post_button"
                                  for node in root.iter("node"))
            result = (_read_native_446_caption(native[0], handle, prefix, allow_spaced_ellipsis=allow_spaced_ellipsis)
                      if len(native) == len(titles) == 1 and titles[0].get("text") == "Posts" and not comment_overlay
                      else _NativeCaption("posts_surface_unproven"))
            if native_diagnostics is not None:
                native_diagnostics.update(attribution=result.attribution, completeness=result.completeness,
                                          sufficiency=result.sufficiency)
            return result.caption
        return _split_feed_caption(root, handle, prefix)
    if len(cards)!=1 or cards[0].get("visible-to-user")=="false":
        return ""
    nodes = list(cards[0].iter("node"))
    if any("collab" in n.get("resource-id","").casefold() for n in nodes):
        return ""
    def text_of(resource):
        return [n.get("text","").strip() for n in nodes
                if n.get("resource-id")==prefix+resource and n.get("visible-to-user")!="false"]
    authors = text_of("row_feed_photo_profile_name")
    captions = text_of("row_feed_caption")
    if len(authors)!=1 or authors[0].lstrip("@").casefold()!=handle.lstrip("@").casefold() or len(captions)!=1:
        return ""
    caption = captions[0]
    return _complete_caption(caption)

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
    language, language_refusal = _caption_language(caption, tokens)
    if language_refusal is not None:
        return language_refusal, None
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
    caption = caption_from_verified_view(xml, handle, package, allow_spaced_ellipsis=True)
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


def observe_committed_open_preview(receipt, scope, xml, handle, package, deadline, *, on_selected=None):
    trace = {}
    started = time.monotonic_ns()
    reason, wording = select_committed_open_preview(receipt, scope, xml, handle, package, deadline, trace=trace)
    trace.setdefault("reason", reason)
    trace["elapsed_ms"] = round((time.monotonic_ns() - started) / 1_000_000, 3)
    unbound = reason in {"skip_binding", "skip_like_ack_unavailable", "skip_like_ack_mismatch", "skip_first_post_unproven"}
    caption = "" if unbound else caption_from_verified_view(xml, handle, package, allow_spaced_ellipsis=True)
    trace["open"] = {**open_context(caption), "at_ms": time.time_ns() // 1_000_000}
    if on_selected is not None and reason == "selected_preview" and wording:
        trace["execution"] = on_selected(wording, trace)
    return reason, trace


_INTENT_FIELDS = ("account_id", "request_id", "run_id", "action_id", "business_session_id",
                  "attempt_id", "control_id", "worker_sha")
_STAGE_FIELDS = (*_INTENT_FIELDS, "source_target_id", "candidate_username")


def fallback_work(binding, follow):
    """Join V1 collection to the parent's persisted work. This supplies no publication capability."""
    from follow_persistence_intent import MUTATION_INTENT_SCHEMA
    from follow_persistence_rpc import deterministic_action_id
    if not isinstance(binding, dict) or not isinstance(follow, dict):
        return None
    fields = ("account_id", "run_id", "request_id", "business_session_id", "worker_sha",
              "source_target_id", "candidate_username")
    if (any(not binding.get(k) or follow.get(k) != binding[k] for k in fields)
            or not binding.get("attempt_id") or str(binding["attempt_id"]) != str(follow.get("attempt_id"))
            or follow.get("receipt_schema") != MUTATION_INTENT_SCHEMA or follow.get("action_type") != "follow"):
        return None
    action = deterministic_action_id(binding["account_id"], binding["run_id"], binding["candidate_username"])
    if action != follow.get("action_id") or action != follow.get("idempotency_key"):
        return None
    return dict(binding, action_id=action)


def fallback_open_trace(xml, handle, package, first_proven):
    """A V1 selection can contribute an attributed context, with no right to send."""
    caption = caption_from_verified_view(xml, handle, package, allow_spaced_ellipsis=True) if first_proven else ""
    return {"reason": "skip_follow60_v1_fallback",
            "open": {**open_context(caption), "at_ms": time.time_ns() // 1_000_000}}


def post_first_observation(opened, binding, handle, package, *, verified_view, already=False, xml="", tap_context=None,
                           caption_out=None):
    """Observe the already opened SAFE cell. Its producer uses one-based absolute indices."""
    scope = {k: binding.get(k) for k in _STAGE_FIELDS}
    if not all(scope.values()) or scope["candidate_username"] != handle:
        return None
    intent = opened.get("post_open_intent") or {}
    tap = opened.get("post_open_stage_provenance") or {}
    if not isinstance(tap, dict) or not isinstance(intent, dict):
        return None
    tap_scope = tap.get("stage_binding") or {}
    indices = opened.get("comment_cell_indices")
    viewer = opened.get("post_open_context_v1") or {}
    verified_tap = tap_context or {}
    age, ttl = tap.get("cell_proof_age_at_tap_ms"), tap.get("cell_proof_ttl_ms")
    if not all(isinstance(value, dict) for value in (viewer, verified_tap, intent, tap, tap_scope)):
        return None
    native_cell = (
        opened.get("ok") is True and opened.get("post_detected") is True and verified_view
        and intent.get("version") == tap.get("intent_version") == "PostOpenIntentV2"
        and intent.get("source_branch") == tap.get("intent_source") == "SAFE"
        and isinstance(indices, tuple) and len(indices) == 2
        and all(type(n) is int and n == 1 for n in (*indices, intent.get("absolute_row"), intent.get("absolute_column")))
        and all(intent.get(k) == tap_scope.get(k) == scope[k] for k in _INTENT_FIELDS)
        and viewer.get("version") == "PostOpenContextV1" and viewer.get("viewer_type") == "Posts"
        and viewer.get("post_identity_confirmed") is True and viewer.get("v5_positive") is True
        and viewer.get("story_or_highlight_detected") is False
        and all(viewer.get(k) == scope[k] for k in _STAGE_FIELDS)
        and viewer.get("navigation_generation") == tap.get("navigation_generation_at_tap")
        and viewer.get("package") == package and viewer.get("source_cell_fingerprint")
        and viewer.get("stage_nonce") and isinstance(viewer.get("proof_hash"),str) and viewer["proof_hash"]
        and (already or (verified_tap.get("version") == "PostTapLikeVerifyV1"
                         and verified_tap.get("tap_ack") is True and verified_tap.get("v5_positive") is True
                         and verified_tap.get("ai_comment_view_proof") == viewer["proof_hash"]
                         and verified_tap.get("story_or_highlight_detected") is False
                         and all(verified_tap.get(k) == scope[k] for k in (*_INTENT_FIELDS, "candidate_username"))
                         and verified_tap.get("package") == package and verified_tap.get("activity") == viewer.get("activity")))
        and intent.get("candidate_username") == tap.get("candidate_username") == handle
        and intent.get("target_id") == tap.get("target_id") == tap_scope.get("target_id") == scope["source_target_id"]
        and intent.get("package") == tap.get("package") == package
        and intent.get("bounds") and intent["bounds"] == tap.get("post_bounds")
        and isinstance(intent.get("one_shot_nonce"),str) and intent["one_shot_nonce"] and intent["one_shot_nonce"] == tap.get("intent_nonce")
        and viewer.get("ai_comment_intent_nonce") == intent["one_shot_nonce"]
        and isinstance(intent.get("fingerprint"),str) and intent["fingerprint"] and intent.get("invalidated") is False and tap.get("invalidated") is False
        and tap.get("cell_proof_valid_at_tap") is True and tap.get("same_stage_no_navigation_before_tap") is True
        and type(age) in (int, float) and type(ttl) in (int, float) and 0 <= age <= ttl == intent.get("ttl_ms")
        and all(tap.get(k+"_before") and tap[k+"_before"] == tap.get(k+"_at_tap")
                for k in ("navigation_generation", "scroll_generation"))
    )
    if not native_cell:
        return None if already else {"scope": scope, "post": "", "reason": "skip_first_post_unproven"}
    post = hashlib.sha256(":".join((intent["one_shot_nonce"], intent["fingerprint"],
                                    viewer["proof_hash"])).encode()).hexdigest()
    # Context can use the visible prefix. The default reader used by the
    # independent media reference retains its original evidence requirements.
    caption = caption_from_verified_view(xml, handle, package, allow_spaced_ellipsis=True)
    if caption_out is not None:
        caption_out.append(caption)
    reason = "skip_already_liked" if already else (
        "skip_like_ack_unavailable" if caption else "skip_context_unavailable"
    )
    return {"scope": scope, "post": post, "reason": reason,
            "open": {**open_context(caption), "at_ms": time.time_ns() // 1_000_000}}


def v2_visit(binding, ordering, lease, package, version):
    """Tie the two producer identities to the admitted, still deferred Follow."""
    from follow_persistence_rpc import deterministic_action_id

    stable = ordering.get("stable_proof") or {}
    intent = ordering.get("deferred_follow") or {}
    shared = ("account_id", "request_id", "run_id", "action_id", "worker_sha",
              "candidate_username", "control_id")
    if (version not in (372, 446) or not valid_ack_id(lease) or not package
            or any(not binding.get(k) or stable.get(k) != binding[k] or intent.get(k) != binding[k] for k in shared)
            or stable.get("binding_kind") != "mainline" or stable.get("business_session_id") != binding["business_session_id"]
            or stable.get("attempt_id") != binding["attempt_id"] or stable.get("target_id") != binding["source_target_id"]
            or stable.get("candidate_identity_exact") is not True or stable.get("private_detected") is not False
            or stable.get("direct_grid_safe") is not True or stable.get("follow_budget_reserved") is not True
            or stable.get("filter_verdict") != "v1_filter_gate_passed"
            or stable.get("eligibility_verdict") != "v1_eligibility_gate_passed"
            or intent.get("follow_budget_reserved") is not True or intent.get("initial_cta_identity") != "follow"
            or intent.get("pre_post_bounds_invalidated") is not True
            or not re.fullmatch(r"[0-9a-f]{64}", str(stable.get("proof_hash", "")))
            or intent.get("stable_proof_hash") != stable["proof_hash"]
            or not re.fullmatch(r"[0-9a-f]{32}", str(intent.get("intent_nonce", "")))):
        return None
    digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
    return {"account": binding["account_id"], "request": binding["request_id"], "run": binding["run_id"],
            "ct": binding["source_target_id"], "lease": lease, "session": binding["business_session_id"],
            "attempt": binding["attempt_id"], "version": version, "package": package,
            "action": deterministic_action_id(binding["account_id"], binding["run_id"], binding["candidate_username"]),
            "visual": digest(binding["action_id"]), "stable": stable["proof_hash"],
            "visit": digest(stable["proof_hash"] + "|" + intent["intent_nonce"])}


def begin_v2_like_read(visit, seen, xml, handle, package, pre, verification, worker, *, observation, viewer):
    """Offer the exact committed parent observation without waiting on navigation."""
    from ai_comment_physical import post_reference, submit_io
    from follow_persistence_rpc import deterministic_action_id
    import supabase_client

    if (not visit or not seen.get("post") or seen.get("reason") != "skip_like_ack_unavailable"
            or pre.get("already_liked") is not False or pre.get("semantic_like_state") != "like"
            or verification.get("liked_verified") is not True or not verification.get("verification_method")
            or not isinstance(observation, dict) or not isinstance(observation.get("observed_at"), str)
            or not isinstance(observation.get("proof"), dict)):
        return None
    scope = seen["scope"]
    generation = viewer.get("navigation_generation")
    if not viewer.get("ai_comment_intent_nonce") or not generation or not viewer.get("proof_hash"):
        return None
    expected = {
        "account": scope["account_id"], "request": scope["request_id"], "run": scope["run_id"],
        "session": scope["business_session_id"], "attempt": scope["attempt_id"], "ct": scope["source_target_id"],
        "package": package, "action": deterministic_action_id(scope["account_id"], scope["run_id"], handle),
        "visual": hashlib.sha256(scope["action_id"].encode()).hexdigest(),
    }
    parent_proof = {
        "post": viewer["proof_hash"], "generation": str(generation), "stable": visit["stable"],
        "ct": expected["ct"], "root": visit["root"], "worker": scope["worker_sha"],
        "visual": scope["action_id"], "method": verification["verification_method"],
    }
    if any(visit.get(key) != value for key, value in expected.items()) or observation["proof"] != parent_proof:
        return None
    native_reference = post_reference(xml, package, handle)
    media_hash = hashlib.sha256((package + "|" + native_reference).encode()).hexdigest() if native_reference else None
    claim = dict(visit, post=media_hash)
    future = submit_io(lambda: supabase_client.call_rpc_once("ai_comment_parent_like_v2",
                       {"p_worker": worker, "p_claim": claim, "p_observation": observation}, timeout_seconds=1))
    return claim, future


def decide_v2_open(pending, seen, xml, handle, package, deadline, execute=None, *, caption=""):
    """Keep contribution evidence even when the Like acknowledgement is late."""
    if pending is None:
        return None
    claim, future = pending
    if future is None or not future.done():
        return None
    try:
        response = future.result()
    except Exception:
        return None
    if (not isinstance(response, dict) or response.get("claim") != claim
            or response.get("proof_source") != "follow60_parent_journal"):
        return None
    scope = {k: claim[k] for k in ("account", "request", "run", "ct", "action")}
    preview = response.get("preview")
    if (not isinstance(preview, dict) or not valid_ack_id(response.get("event"))
            or preview.get("like_event_id") != response["event"]
            or preview.get("like_stage_key") != stage_key(claim["action"])
            or any(preview.get(k) != value for k, value in scope.items())):
        return None
    exhausted = time.monotonic() >= deadline
    if exhausted or preview.get("quota_reached") is True:
        seen["reason"] = "skip_budget" if exhausted else "skip_quota"
        seen["open"] = dict(seen["open"], at_ms=time.time_ns() // 1_000_000)
        return None
    # This caption was attributed on entry to the same visit. Reuse it within
    # the bounded decision window and keep its text out of the observation.
    started = time.monotonic_ns()
    snapshot = Future()
    snapshot.set_result(preview)
    detail = {}
    reason, _ = select_preview(snapshot, scope, caption, deadline, trace=detail)
    if reason in ("skip_binding", "skip_like_ack_mismatch", "skip_like_ack_unavailable"):
        return None
    detail.setdefault("reason", reason)
    detail["elapsed_ms"] = round((time.monotonic_ns() - started) / 1_000_000, 3)
    # The context belongs to the observation at the native tap, including on a SKIP.
    detail["open"] = dict(seen["open"], at_ms=time.time_ns() // 1_000_000)
    seen.update(detail)
    if reason == "selected_preview" and claim.get("post") and execute is not None:
        preview = response["preview"]
        versions = preview.get("publication_versions") or []
        if claim["version"] in versions:
            entry = preview["entries"][detail["bank_index"]]
            return execute(scope, detail, entry["text"], versions, xml, handle, claim)
    return None


def decide_v2_before_back(pending, seen, xml, handle, package, deadline, still_open, execute=None, *, caption=""):
    """Allow a pending admission a bounded window owned by this visit."""
    if pending is None or pending[1] is None:
        return None
    _, future = pending
    now = time.monotonic()
    selection_seconds = 0.002
    if not still_open():
        return "hold_execution_unverified"
    if not future.done():
        wait_deadline = min(now + 0.068, deadline - selection_seconds)
        remaining = wait_deadline - time.monotonic()
        while remaining > 0:
            wait((future,), timeout=min(remaining, 0.008))
            if not still_open():
                return "hold_execution_unverified"
            ready = future.done()
            remaining = wait_deadline - time.monotonic()
            if ready and remaining > 0:
                break
        else:
            return None
    return decide_v2_open(
        pending, seen, xml, handle, package, min(deadline, time.monotonic() + selection_seconds),
        execute, caption=caption,
    )


def visit_decision_payload(observation):
    fields = ("reason", "open", "language", "bank_revision", "bank_index", "client", "company", "like_event", "elapsed_ms")
    return {k: observation[k] for k in fields if k in observation}


def persist_v2_decision(pending, observation, worker):
    from ai_comment_physical import submit_io
    from supabase_client import call_rpc_once

    claim, future = pending
    if observation.get("reason") != "skip_like_ack_unavailable":
        if not future or not future.done():
            return
        try:
            response = future.result()
        except Exception:
            return
        if (not isinstance(response, dict) or response.get("claim") != claim
                or response.get("proof_source") != "follow60_parent_journal"):
            return
    decision = visit_decision_payload(observation)
    submit_io(lambda: call_rpc_once("record_ai_comment_visit_decision_v2",
              {"p_claim": claim, "p_worker": worker, "p_decision": decision}, timeout_seconds=1))


def post_first_work(binding, follow, observation, like):
    """Join the visual observation to the Follow intent that keys the durable outbox."""
    from follow_persistence_rpc import deterministic_action_id
    from follow_persistence_intent import MUTATION_INTENT_SCHEMA

    scope = {k: binding.get(k) for k in _STAGE_FIELDS}
    if not all(isinstance(item,dict) for item in (follow, observation, like)):
        return None
    reason = observation.get("reason")
    post = observation.get("post")
    if reason == "skip_first_post_unproven":
        if post != "":
            return None
    elif not isinstance(post,str) or re.fullmatch(r"[0-9a-f]{64}",post) is None:
        return None
    if (not all(scope.values()) or scope != observation.get("scope")
            or observation.get("post") != like.get("ai_comment_observed_post")
            or follow.get("receipt_schema") != MUTATION_INTENT_SCHEMA or follow.get("action_type") != "follow"
            or any(follow.get(k) != scope[k] for k in
                   ("account_id", "run_id", "request_id", "business_session_id", "worker_sha",
                    "source_target_id", "candidate_username"))
            or str(follow.get("attempt_id")) != str(scope["attempt_id"])):
        return None
    action = deterministic_action_id(scope["account_id"], scope["run_id"], scope["candidate_username"])
    if follow.get("action_id") != action or follow.get("idempotency_key") != action:
        return None
    if observation.get("reason") == "skip_already_liked":
        if not (like.get("real_tap_sent") is False and like.get("fresh_like_verified") is False
                and like.get("skipped_reason") == "likes_skipped_already_liked"):
            return None
    elif not (like.get("fresh_like_verified") is True and like.get("real_tap_sent") is True
              and like.get("like_action_state") == "LIKE_ACTION_PERFORMED_NOW" and like.get("liked_count") == 1):
        return None
    return {**scope, "action_id": action}


def post_first_stage_proof(work, observation, lease):
    state = observation.get("reason", "fresh")
    if observation.get("post") and state not in {"skip_already_liked", "skip_context_unavailable"}:
        state = "fresh"
    message = f"{lease}:{work['account_id']}:{work['run_id']}:{work['action_id']}"
    return {"ct": work["source_target_id"], "lease": hashlib.sha256(message.encode()).hexdigest(),
            "follow": work["action_id"], "visual": observation["scope"]["action_id"],
            "session": work["business_session_id"], "attempt": str(work["attempt_id"]),
            "post": observation["post"], "observation": state,
            **({"open_digest": open_digest(observation["post"], observation["reason"], observation["open"])}
               if "open" in observation else {})}


def open_digest(post, reason, observation):
    parts = (post, reason, observation["context"], observation["signal"] or "", str(observation["at_ms"]))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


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

            result = post_first or trace
            if result and result.get("reason") and not stop_requested():
                observation = result.get("open")
                rpc = "record_ai_comment_open_selection_v1" if observation else "record_ai_comment_selection_v1"
                extra = {"p_open": observation} if observation else {}
                call_rpc_once(rpc, {**params, **extra, **{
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
