"""Offline qualification of the dormant Worker preview. No provider or device connection."""
from concurrent.futures import Future
from pathlib import Path
from statistics import median, quantiles
from threading import Event
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

import ai_comment_premium as premium

PACKAGE = "com.instagram.android"
CTX = dict(account="a", request="q", run="r", action="act", ct="ct")
FR = dict(text="Le paillage organique protège le sol.", wording="le paillage organique protège le sol",
          anchors=["paillage organique"], topic="jardin", language="fr")
EN = dict(text="Organic mulch protects the soil.", wording="organic mulch protects the soil",
          anchors=["organic mulch"], topic="gardening", language="en")


ACK = "20000000-0000-4000-8000-000000000001"


def ready(scope=CTX, entries=None, **other):
    data = {**scope, "like_event_id": ACK, "like_stage_key": premium.stage_key(scope["action"]), "company": "co", "client": "client",
            "entries": [FR, EN] if entries is None else entries, "revision": 1, "used": []}
    future = Future()
    future.set_result({**data, **other})
    return future


def fixture(caption="Le sol du jardin #paillage_organique", *, handle="cand", version=372):
    # Controlled text layouts. These are synthetic, not version-attested field captures.
    author = f'<node resource-id="{PACKAGE}:id/row_feed_photo_profile_name" text="{handle}"/>'
    text = f'<node resource-id="{PACKAGE}:id/row_feed_caption" text="{caption}"/>'
    body = author + text if version == 372 else f"<node>{author}<node>{text}</node></node>"
    return f'<hierarchy><node resource-id="{PACKAGE}:id/row_feed_media_group">{body}</node></hierarchy>'


def select(future, xml, **kw):
    return premium.select_verified_preview(future, CTX, xml, kw.get("handle", "cand"), PACKAGE,
                                           kw.get("deadline", time.monotonic() + 1), fresh_ack_id=kw.get("ack", ACK))


def native_446_fixture(text="Le paillage organique dans les jardins. Une locali", *, partial=True, tags=()):
    """A manipulable synthetic copy of the observed roles, with no field data."""
    def node(parent, kind="android.view.ViewGroup", resource="", bounds="", **attrs):
        return ET.SubElement(parent, "node", {
            "class": kind, "package": PACKAGE, "resource-id": resource, "bounds": bounds, **attrs,
        })

    root = ET.Element("hierarchy")
    prefix = PACKAGE + ":id/"
    node(root, "android.widget.TextView", prefix + "action_bar_title", text="Posts")
    feed = node(root, "androidx.recyclerview.widget.RecyclerView", "android:id/list", "[0,100][200,600]")
    header = node(feed, resource=prefix + "row_feed_profile_header", bounds="[0,100][200,150]")
    node(header, "android.widget.Button", prefix + "row_feed_photo_profile_name", text="cand", **{"content-desc": "cand"})
    media = node(feed, bounds="[0,150][200,400]")
    node(media, "android.widget.ImageView", prefix + "row_feed_photo_imageview")
    footer = node(feed, bounds="[0,400][200,540]")
    actions = node(footer, resource=prefix + "row_feed_view_group_buttons", bounds="[0,400][200,450]")
    for action in ("like", "comment"):
        node(actions, "android.widget.Button", prefix + "row_feed_button_" + action)
    wrapper = node(footer, bounds="[0,450][200,500]")
    layout = node(wrapper, "com.instagram.ui.widget.textview.IgTextLayoutView", bounds="[0,450][200,500]",
                  text="cand " + text + ("… more" if partial else ""))
    labels = ["cand", *(tags or (text,)), *(["more"] if partial else [])]
    for index, label in enumerate(labels):
        node(layout, "android.widget.Button", bounds=f"[{index * 30},450][{index * 30 + 25},475]",
             **{"content-desc": label, "enabled": "true", "clickable": "true"})
    node(footer, "android.widget.TextView", bounds="[0,510][200,530]",
         text="20 August", **{"content-desc": "20 August", "clickable": "false"})
    return root, feed, header, footer, layout


class PreviewTests(unittest.TestCase):
    def test_native_446_spaced_ellipsis_preserves_only_the_proven_prefix(self):
        for text, expected in (
            ("Le cerf d'une vie.... 1er de ca longue carrière ........", "Le cerf d'une vie.... 1er de ca longue"),
            ("Les week-ends ajaccien bien entourés ....", "Les week-ends ajaccien bien"),
        ):
            with self.subTest(text=text):
                root, _, _, _, layout = native_446_fixture(text, partial=False)
                layout.remove(layout[1])
                frame = ET.tostring(root, encoding="unicode")
                self.assertFalse(premium.caption_from_verified_view(frame, "cand", PACKAGE))
                diagnostics = {}
                caption = premium.caption_from_verified_view(frame, "cand", PACKAGE, native_diagnostics=diagnostics,
                                                             allow_spaced_ellipsis=True)
                self.assertEqual(caption, expected)
                self.assertEqual(diagnostics, dict(attribution="attributed", completeness="partial", sufficiency="prose"))
                layout[0].set("content-desc", "neighbor")
                self.assertFalse(premium.caption_from_verified_view(ET.tostring(root, encoding="unicode"), "cand", PACKAGE,
                                                                  allow_spaced_ellipsis=True))

    def test_compact_language_phrases_share_the_editorial_threshold(self):
        for caption, expected in (
            ("✨ Grossesse & pilosité : une solution existe.", "fr"),
            ("Rebelote et 10 de der ! ..️....", "fr"),
            ("L’ EAU CALME\nLA PLUIE", "fr"),
            ("Ma petite dernière ..", "fr"),
            ("Bucket list, Jackson done ..", "en"),
            ("Strength Training — Hana’my Studio✨", "en"),
            ("Éva Luna Beach Villa | Maha", None),
            ("Super sangre barcelonesa ....\nTQ mamie Violeta ♥️", None),
            ("Strength coach, training", None),
            ("Strength Training et la pluie", None),
            ("Bucket list, petite dernière", None),
            ("#strength #training", None),
            ("No strength training", None),
        ):
            with self.subTest(caption=caption):
                trace = {}
                verdict, _ = premium.select_preview(ready(entries=[]), CTX, caption, time.monotonic() + 1, trace=trace)
                self.assertEqual(trace.get("language"), expected)
                self.assertEqual(premium.open_context(caption)["signal"], expected)
                if expected:
                    self.assertEqual(trace["reason"], "skip_empty_bank")
                else:
                    self.assertIn(verdict, ("skip_language", "skip_uncertain_meaning"))

    def test_native_446_partial_and_independently_verified_hashtag(self):
        root, _, _, _, _ = native_446_fixture()
        frame = ET.tostring(root, encoding="unicode")
        diagnostics = {}
        caption = premium.caption_from_verified_view(frame, "cand", PACKAGE, native_diagnostics=diagnostics)
        self.assertEqual(caption, "Le paillage organique dans les jardins. Une")
        self.assertEqual(diagnostics, dict(attribution="attributed", completeness="partial", sufficiency="prose"))
        self.assertEqual(select(ready(), frame), ("selected_preview", FR["text"]))
        self.assertEqual(select(ready(), frame, ack=None), ("skip_like_ack_unavailable", None))
        self.assertEqual(select(ready(), frame, deadline=0), ("skip_budget", None))

        root, _, _, _, _ = native_446_fixture("#PaillageOrganique", partial=False, tags=("#PaillageOrganique",))
        caption = premium.caption_from_verified_view(ET.tostring(root, encoding="unicode"), "cand", PACKAGE)
        self.assertEqual(caption, "#PaillageOrganique")
        self.assertEqual(premium.open_context(caption), {"context": "attributed", "signal": None})
        root, _, _, _, layout = native_446_fixture("Le jardin durable avec #PaillageOrganique.")
        tag_control = ET.SubElement(layout, "node", {**layout[1].attrib, "content-desc": "#PaillageOrganique",
                                                      "bounds": "[150,450][195,475]"})
        layout.remove(tag_control)
        layout.insert(2, tag_control)
        frame = ET.tostring(root, encoding="unicode")
        self.assertEqual(select(ready(), frame), ("selected_preview", FR["text"]))

    def test_native_446_plain_caption_in_the_proved_post_footer(self):
        for text, expected, state in (
            ("Paris, 31 août 2025, fête de Lord Ganesh.", True, "prose"),
            ("Merci.", False, "insufficient"),
            ("#PaillageOrganique", False, "insufficient"),
            ("Un jardin avec paillage organique…", False, "unassessed"),
        ):
            with self.subTest(text=text):
                root, _, _, _, layout = native_446_fixture(text, partial=False)
                layout.remove(layout[1])
                diagnostics = {}
                caption = premium.caption_from_verified_view(ET.tostring(root, encoding="unicode"), "cand", PACKAGE,
                                                             native_diagnostics=diagnostics)
                self.assertEqual(caption, text if expected else "")
                self.assertEqual(diagnostics["completeness"], "unknown")
                self.assertEqual(diagnostics["sufficiency"], state)

        for defect in ("author", "reply", "unmatched_span"):
            with self.subTest(defect=defect):
                root, _, _, footer, layout = native_446_fixture("Un jardin avec paillage organique.", partial=False)
                layout.remove(layout[1])
                if defect == "author":
                    layout[0].set("content-desc", "other")
                elif defect == "reply":
                    footer[0][0].set("resource-id", PACKAGE + ":id/row_comment_like")
                else:
                    ET.SubElement(layout, "node", {**layout[0].attrib, "content-desc": "another caption"})
                self.assertFalse(premium.caption_from_verified_view(ET.tostring(root, encoding="unicode"), "cand", PACKAGE))

    def test_contribution_and_selection_share_conservative_language_evidence(self):
        for caption, language, refusal in (
            ("Merci à tous mes auditeurs, à chaque ville et chaque pays", "fr", "skip_no_unambiguous_match"),
            ("Paris, 31 août 2025, fête de Lord Ganesh.", "fr", "skip_no_unambiguous_match"),
            ("What does December says?", "en", "skip_no_unambiguous_match"),
            ("He took a constitution and kept one promise.", "en", "skip_no_unambiguous_match"),
            ("Escolher uma professora de francês vai muito além de encontrar alguém", None, "skip_language"),
            ("Cómo elegir una profesora de francés", None, "skip_language"),
            ("Was macht den Garten gesund?", None, "skip_language"),
            ("Merci à tous, what does December say?", None, "skip_language"),
            ("À demain.", None, "skip_language"),
            ("What does not belong here?", None, "skip_uncertain_meaning"),
            ("#what #does", None, "skip_language"),
        ):
            with self.subTest(caption=caption):
                trace = {}
                verdict, text = premium.select_preview(ready(entries=[]), CTX, caption, time.monotonic() + 1, trace=trace)
                self.assertEqual((verdict, text), (refusal, None))
                self.assertEqual(trace.get("language"), language)
                self.assertEqual(premium.open_context(caption)["signal"], language)
                if language:
                    self.assertEqual(trace["reason"], "skip_empty_bank")

        self.assertEqual(select(ready(), fixture("Je vous conseille le paillage organique.")), ("selected_preview", FR["text"]))
        self.assertEqual(select(ready(), fixture("What does organic mulch do?")), ("selected_preview", EN["text"]))

    def test_native_446_rejects_unproven_and_uninformative_context(self):
        def caption(tree):
            return premium.caption_from_verified_view(ET.tostring(tree, encoding="unicode"), "cand", PACKAGE)

        def add_comment_heart(footer, layout, author):
            layout[0].set("content-desc", author)
            footer[1].append(ET.Element("node", {"class": "android.widget.Button", "content-desc": "Like"}))

        for author in ("cand", "thirdparty"):
            root, _, _, footer, layout = native_446_fixture()
            add_comment_heart(footer, layout, author)
            self.assertEqual(caption(root), "")

        root, feed, _, footer, _ = native_446_fixture()
        neighbor = ET.fromstring(ET.tostring(feed))
        self.assertEqual(len(neighbor), 3)
        feed.extend(neighbor)
        self.assertTrue(caption(root))
        # The next post shows the exact same author and caption. Losing the
        # first footer must never promote the matching next post.
        feed.remove(footer)
        self.assertEqual(caption(root), "")

        root, _, _, footer, _ = native_446_fixture()
        footer.remove(footer[-1])
        self.assertEqual(caption(root), "")
        root, _, header, _, _ = native_446_fixture()
        ET.SubElement(header, "node", {"resource-id": PACKAGE + ":id/collaborator"})
        self.assertEqual(caption(root), "")
        root, _, header, _, _ = native_446_fixture()
        header[0].set("text", "wrong")
        self.assertEqual(caption(root), "")
        root, feed, _, _, _ = native_446_fixture()
        feed.set("package", "other.app")
        self.assertEqual(caption(root), "")
        root, _, _, _, layout = native_446_fixture()
        layout.set("visible-to-user", "false")
        self.assertEqual(caption(root), "")
        root, _, _, _, _ = native_446_fixture()
        root[0].set("text", "Profile")
        self.assertEqual(caption(root), "")
        root, _, _, _, _ = native_446_fixture()
        ET.SubElement(root, "node", {"class": "android.widget.EditText", "package": PACKAGE})
        self.assertEqual(caption(root), "")
        root, _, _, _, _ = native_446_fixture()
        ET.SubElement(root, "node", {"resource-id": PACKAGE + ":id/list"})
        self.assertEqual(caption(root), "")

        for text, tags in (("#followme", ("#followme",)), ("#Paillag", ()),
                           ("un extrait de", ()), ("Like this great post", ())):
            with self.subTest(text=text):
                root, _, _, _, _ = native_446_fixture(text, tags=tags)
                self.assertEqual(caption(root), "")

    def test_split_446_first_media_and_caption_provenance(self):
        from tests.test_ai_comment_physical import FixtureAndroidDevice, SimulatedPhone
        phone=SimulatedPhone(446)
        phone.post="p/fixture"
        xml=FixtureAndroidDevice(phone,"cand","Le sol du jardin").dump_hierarchy()
        read=lambda frame:premium.caption_from_verified_view(frame,"cand",PACKAGE)
        self.assertEqual(read(xml),"Le sol du jardin")
        self.assertEqual(read(xml.replace("</hierarchy>","<node package='wrong'></node></hierarchy>")),"Le sol du jardin")
        for frame in (xml.replace("row_feed_caption","row_comment_textview_comment"),
                      xml.replace("row_feed_caption","unlabelled"),xml.replace("Le sol du jardin","Le sol…"),
                      xml.replace('text="cand"','text="other"'),
                      xml.replace('resource-id="'+PACKAGE+':id/row_feed_caption"', 'package-ignored="x" visible-to-user="false"'),
                      xml.replace('resource-id="'+PACKAGE+':id/row_feed_caption"', 'resource-id="another:id/row_feed_caption"'),
                      xml.replace("row_feed_photo_profile_name","collaborator"),
                      xml.replace("row_feed_button_comment","no_comment_control")):
            self.assertEqual(read(frame),"")
        neighbor='<node><node resource-id="'+PACKAGE+':id/row_feed_caption" text="Other post"/></node>'
        self.assertEqual(read(xml.replace("</hierarchy>",neighbor+"</hierarchy>")),"Le sol du jardin")

    def test_synthetic_attributed_caption_hashtags_and_languages(self):
        for version in (372,446):
            with self.subTest(version=version):
                self.assertEqual(select(ready(),fixture(version=version)),("selected_preview",FR["text"]))
                self.assertEqual(select(ready(),fixture("The garden with #OrganicMulch",version=version)),("selected_preview",EN["text"]))

    def test_no_attributable_caption_in_archived_like_fixtures(self):
        root=Path(__file__).parent/"fixtures/follow60_compact_gridtab_exactlike_v5"
        for name in ("bri","christian"):
            self.assertIsNone(select(ready(),(root/(name+"_post_viewer.xml")).read_text(),handle=name+"_candidate")[1])

    def test_wrong_author_language_scope_ambiguous_scene_and_negation(self):
        for xml in (fixture(handle="other"),fixture("Le sol sans paillage organique"),
                    fixture("Le sol and the organic mulch"),fixture("#organicmulch"),
                    fixture().replace("</hierarchy>",fixture()+"</hierarchy>"),
                    fixture().replace("row_feed_media_group\"", 'row_feed_media_group" visible-to-user="false"')):
            self.assertIsNone(select(ready(),xml)[1])
        for key in CTX:
            self.assertIsNone(select(ready(**{key:"foreign"}),fixture())[1])
        self.assertIsNone(select(ready(entries=[FR,{**FR,"topic":"other"}]),fixture())[1])

    def test_repeat_quota_identity_and_budget(self):
        for future in (ready(used=[FR["wording"]]),ready(used=list(range(7))),ready(like_event_id=None),
                       ready(company=""),ready(entries=[]),Future()):
            self.assertIsNone(select(future,fixture())[1])
        with mock.patch.object(premium,"caption_from_verified_view",side_effect=AssertionError("unnecessary parse")):
            for f in (Future(),ready(like_event_id=None),ready(account="foreign"),ready()):
                self.assertIsNone(select(f,fixture(),deadline=0)[1])

    def test_single_bounded_read_and_no_retry(self):
        release=Event()
        started=Event()
        def lookup(_scope):
            started.set()
            release.wait(2)
            raise RuntimeError("offline fixture")
        future=premium.begin_preview(CTX,lookup)
        self.assertTrue(started.wait(1))
        try:
            self.assertIsNone(premium.begin_preview(CTX,lookup))
            self.assertIsNone(select(future,fixture())[1])
        finally:
            release.set()
        self.assertIsNone(future.result(timeout=2))

    def test_exact_scoped_read_only_rpc(self):
        binding=dict(account_id="a",request_id="q",run_id="r",source_target_id="ct",action_id="act")
        with mock.patch("supabase_client.call_rpc_once",return_value=None) as rpc:
            scope,future=premium.begin_bound_preview(binding,"fixture")
            future.result(timeout=1)
            self.assertEqual(scope,CTX)
            rpc.assert_called_once_with("ai_comment_preview_v1",{**{"p_"+k:v for k,v in CTX.items()},"p_worker":"fixture"},timeout_seconds=1.0)
            self.assertIsNone(premium.begin_bound_preview({},"fixture"))

    def test_real_like_phase_mocked_device_has_same_calls_and_return(self):
        from tests import test_post_follow_like_samsung_fast as existing
        nav=existing.nav
        original=nav.run_post_follow_post_likes_phase
        observed=[]
        def run(enabled, receipt_ready):
            def read(facts, binding):
                self.assertTrue(facts["fresh_like_verified"])
                scope=dict(account=binding["account_id"],request=binding["request_id"],run=binding["run_id"],
                           action=binding["action_id"],ct=binding["source_target_id"])
                if not receipt_ready:
                    return scope, Future()
                committed = Future()
                committed.set_result({"event":ACK, "preview":ready(scope).result()})
                return scope, committed
            def phase(device,**kwargs):
                if enabled:
                    kwargs["open_like_ack"] = lambda facts: read(facts, kwargs["expected_stage_binding"])
                sender = mock.Mock(side_effect=AssertionError("V1 cannot send"))
                kwargs["comment_execution"] = sender
                def leave(device, **options):
                    if options.get("before_post_back"):
                        options["before_post_back"]()
                    return {"ok": True}
                nav.visual_return_to_profile_from_post.side_effect = leave
                dispatch = nav._dispatch_post_open_intent_v2_tap
                issue_intent = dispatch.side_effect
                def dispatch_with_payload(device, **opts):
                    issued = issue_intent(device, **opts)
                    return {**issued, "intent_payload": opts["intent"].payload()}
                dispatch.side_effect = dispatch_with_payload
                verify=nav.visual_verify_post_liked.return_value
                verify["comment_verified_xml"]=fixture()
                out=original(device,**kwargs)
                self.assertEqual(out.get("ai_comment_preview"), "skip_follow60_v1_fallback" if enabled else None)
                sender.assert_not_called()
                self.assertEqual(out["fresh_like_verified"],True)
                self.assertEqual(nav.visual_verify_post_liked.call_args.kwargs.get("collect_comment_caption",False),enabled)
                self.assertGreater(nav.visual_return_to_profile_from_post.call_count, 0)
                observed.append(([str(call) for call in device.mock_calls],nav.visual_return_to_profile_from_post.call_count,
                                 out["liked_count"],out["phase_outcome"]))
                return out
            with mock.patch.object(nav,"run_post_follow_post_likes_phase",side_effect=phase):
                case=existing.PostFollowLikeSamsungFastTest("test_canary_fresh_post_grid_bounds_open_directly_without_golden")
                result=unittest.TestResult()
                case.run(result)
                self.assertTrue(result.wasSuccessful(),result.errors+result.failures)
        run(False, False)
        run(True, True)
        run(True, False)
        self.assertEqual(observed[0],observed[1])
        self.assertEqual(observed[0],observed[2])

    def test_synthetic_first_cell_requires_bound_positive_open(self):
        b=dict(account_id="a",request_id="q",run_id="r",action_id="x",attempt_id=1,business_session_id="b",source_target_id="ct")
        i={**b,"target_id":"ct","candidate_username":"cand","package":PACKAGE,"version":"PostOpenIntentV2",
           "absolute_row":0,"absolute_column":0}
        opened=dict(ok=True,post_detected=True,post_open_intent=i,comment_cell_indices=(0,0))
        self.assertTrue(premium.first_cell(opened,b,"cand",PACKAGE))
        for indices in (None, (None, 0), (False, 0), (0, 1)):
            self.assertFalse(premium.first_cell({**opened,"comment_cell_indices":indices},b,"cand",PACKAGE))
        for changes in ({"absolute_column":1},{"absolute_row":None},{"run_id":"foreign"},{"target_id":"other"},{"candidate_username":"wrong"}):
            self.assertFalse(premium.first_cell({**opened,"post_open_intent":{**i,**changes}},b,"cand",PACKAGE))
        legacy=dict(ok=True,post_detected=True,open_strategy="vision_open_top_left_legacy_safe",strict_grid_proof_ok=True,
                    likes_perf_post_open={"selected_row":0,"selected_col":0})
        self.assertTrue(premium.first_cell(legacy,b,"cand",PACKAGE))
        self.assertFalse(premium.first_cell({**legacy,"strict_grid_proof_ok":False},b,"cand",PACKAGE))

    def test_old_or_missing_ack_cannot_authorize_fresh_like(self):
        self.assertIsNone(select(ready(),fixture(),ack=None)[1])
        self.assertIsNone(select(ready(),fixture(),ack="20000000-0000-4000-8000-000000000002")[1])
        self.assertIsNone(select(ready(like_stage_key="other"),fixture())[1])

    def test_ack_is_journaled_after_like_phase_and_before_return_ct(self):
        from tests import test_post_follow_verified_context_fast_path as path
        nav = path.nav
        parent = nav.run_visual_candidate_post_follow_phase
        events = []
        def exercise(device, **kwargs):
            def fresh_like(*args, **options):
                events.append("like_phase_finished")
                return {**nav._post_follow_post_likes_out_template(), "liked_count":1,
                        "like_action_state":"LIKE_ACTION_PERFORMED_NOW", "phase_outcome":"success",
                        "real_tap_sent":True, "fresh_like_verified":True}
            def return_ct(*args, **options):
                events.append("return_ct")
                return True, "fixture", None
            nav.run_post_follow_post_likes_phase.side_effect = fresh_like
            nav.post_follow_controlled_return_to_followers_list.side_effect = return_ct
            return parent(device, **kwargs, open_like_ack=lambda facts: None)
        def record(stage, payload):
            events.append(stage)
            return True
        with mock.patch.object(nav, "run_visual_candidate_post_follow_phase", side_effect=exercise):
            out, _ = path._run_phase(device=path._Device(action_bar_title="candidate"), stage_persist_callback=record)
            self.assertTrue(out["return_ok"])
            self.assertLess(events.index("like_phase_finished"), events.index("like_verified"))
            self.assertLess(events.index("like_verified"), events.index("return_ct"))
            events.clear()
            _, probes = path._run_phase(device=path._Device(action_bar_title="candidate"),
                                         precompleted_like_result=path._likes_out(), stage_persist_callback=record)
            self.assertEqual(probes["like_calls"], 0)
            self.assertNotIn("like_verified", events)

    def test_post_first_does_not_start_comment_preview(self):
        from tests import test_follow60_ordering_v2_runner_integration as path
        import os
        original = path.runner._follow60_ordering_v2_prepare_candidate
        observed = []
        def exercise(*args, **kwargs):
            result = original(*args, **kwargs)
            observed.append(path.runner.run_post_follow_post_likes_phase.call_args.kwargs)
            return result
        case = path.Follow60OrderingV2RunnerIntegrationTests(
            "test_direct_grid_safe_runs_post_first_once_and_returns_fresh_follow_context")
        with mock.patch.dict(os.environ, {"AI_COMMENT_PREMIUM_PREVIEW":"1"}), mock.patch.object(
                path.runner, "_follow60_ordering_v2_prepare_candidate", side_effect=exercise):
            result = unittest.TestResult()
            case.run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(len(observed), 1)
        self.assertFalse(observed[0]["follow_success_verified"])
        self.assertFalse(observed[0].get("open_like_ack"))

    def test_committed_preview_only_accepts_the_current_response(self):
        scope = dict(CTX)
        snapshot = ready().result()
        late = Future()
        def check(future):
            return premium.select_committed_open_preview(future, scope, fixture(), "cand", PACKAGE, time.monotonic()+1)
        self.assertEqual(check(late), ("skip_like_ack_unavailable", None))
        for reply in ({"like_event_id":ACK}, {"event":ACK, "preview":{**snapshot,"action":"foreign"}},
                      {"event":"20000000-0000-4000-8000-000000000002","preview":snapshot}):
            result = Future()
            result.set_result(reply)
            self.assertIsNone(check(result)[1])
        result = Future()
        result.set_result({"event":ACK,"preview":snapshot})
        self.assertEqual(check(result), ("selected_preview", FR["text"]))
        self.assertIsNone(premium.select_committed_open_preview(result,scope,fixture(),"cand",PACKAGE,time.monotonic()-1)[1])
        failed = Future()
        failed.set_exception(TimeoutError())
        self.assertIsNone(check(failed)[1])

    def test_confirmed_terminal_can_retire_and_wrong_event_retains_group(self):
        from tests.test_follow_60s_post_follow_persistence_v2 import Follow60PostFollowOutboxV2Test, outbox
        case = Follow60PostFollowOutboxV2Test()
        case.setUp()
        self.addCleanup(case.tearDown)
        case._journal("like_verified", {"ai_comment_open_like_v1": True, "ai_comment_open_event_id": ACK,
                      "phase_outcome":"success", "timings_ms":{"likes_total_ms":1}})
        opts = dict(active_binding=case.active_binding, path=case.path)
        with mock.patch("supabase_client.persist_follow_60s_post_follow_v2", return_value={
                "ok":True, "binding_valid":True, "duplicate_stages":["like_verified"]}) as rpc:
            wrong = outbox.flush_pending(**opts, finalize_open_like=lambda row, stages: {"terminal":True, "event":"foreign"})
            self.assertFalse(wrong["ok"])
            rpc.assert_not_called()
            self.assertEqual(outbox.pending_count(case.path),1)
            right = outbox.flush_pending(**opts, finalize_open_like=lambda row, stages: {"terminal":True, "event":ACK})
            self.assertTrue(right["ok"])
            self.assertEqual(outbox.pending_count(case.path),0)

    def test_new_early_like_arriving_during_older_flush_is_preserved(self):
        from tests.test_follow_60s_post_follow_persistence_v2 import Follow60PostFollowOutboxV2Test, outbox
        case = Follow60PostFollowOutboxV2Test()
        case.setUp()
        self.addCleanup(case.tearDown)
        case._journal("mute_posts_verified")
        def deliver(**kwargs):
            case._journal("like_verified", {"ai_comment_open_like_v1": True})
            return {"ok":True, "binding_valid":True, "inserted_stages":["mute_posts_verified"]}
        with mock.patch("supabase_client.persist_follow_60s_post_follow_v2",side_effect=deliver):
            result=outbox.flush_pending(active_binding=case.active_binding,path=case.path)
        self.assertFalse(result["ok"])
        self.assertEqual(outbox.pending_count(case.path),2)

    def test_fixture_cost(self):
        for version in (372,446):
            xml=fixture(version=version)
            future=ready(entries=[{**FR,"wording":FR["wording"]+str(i)} for i in range(128)])
            reads=[]
            selections=[]
            for _ in range(150):
                t=time.perf_counter_ns()
                caption=premium.caption_from_verified_view(xml,"cand",PACKAGE)
                mid=time.perf_counter_ns()
                self.assertEqual(premium.select_preview(future,CTX,caption,time.monotonic()+1)[0],"selected_preview")
                end=time.perf_counter_ns()
                reads.append((mid-t)/1e6)
                selections.append((end-mid)/1e6)
            print(f"synthetic {version}, 150 samples, xml/select p50 ms {median(reads):.3f}/{median(selections):.3f}, p95 ms {quantiles(reads,n=100)[94]:.3f}/{quantiles(selections,n=100)[94]:.3f}")

if __name__=="__main__":
    unittest.main()
