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


class TraceTest(unittest.TestCase):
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
        for critical, follow, returned in ((False, True, True), (True, False, True), (True, True, False), (True, True, True)):
            with self.subTest(critical=critical, follow=follow, returned=returned):
                with mock.patch.object(premium, "submit_selection_trace") as submit:
                    exec(code, dict(
                        _comment_trace={"reason": "skip_already_liked"}, _critical_persist_ok=critical,
                        _follow_persist_ok=follow, _pf={"return_ok": returned},
                        _pf_expected_stage_binding=BINDING, _comment_worker="worker", _comment_lease=ACK,
                        device_action_latch=SimpleNamespace(stop_requested=lambda: False),
                    ))
                    self.assertEqual(submit.call_count, int(critical and follow and returned))


if __name__ == "__main__":
    unittest.main()
