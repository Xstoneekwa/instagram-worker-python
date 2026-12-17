"""Tests for Run Control helper module."""

from __future__ import annotations

import unittest
from unittest.mock import patch

import account_run_control


class AccountRunControlTest(unittest.TestCase):
    def test_create_account_run_request_calls_rpc(self) -> None:
        with patch.object(
            account_run_control.supabase_client,
            "call_rpc",
            return_value={"id": "req-1", "status": "queued"},
        ) as rpc:
            row = account_run_control.create_account_run_request(
                account_id="00000000-0000-4000-8000-000000000001",
                requested_run_type="account_session",
                idempotency_key="dashboard:test",
            )
        self.assertEqual(row["id"], "req-1")
        self.assertEqual(rpc.call_args.args[0], "create_account_run_request")
        self.assertEqual(
            rpc.call_args.args[1]["p_account_id"],
            "00000000-0000-4000-8000-000000000001",
        )

    def test_claim_next_account_run_request_returns_none(self) -> None:
        with patch.object(account_run_control.supabase_client, "call_rpc", return_value=None):
            row = account_run_control.claim_next_account_run_request("run-dispatcher:test")
        self.assertIsNone(row)

    def test_claim_next_account_run_request_rejects_row_without_uuid(self) -> None:
        with patch.object(
            account_run_control.supabase_client,
            "call_rpc_once",
            return_value={"status": "claimed"},
        ):
            row = account_run_control.claim_next_account_run_request("run-dispatcher:test", observation_worker_sha="a"*40)
        self.assertIsNone(row)

    def test_observation_capable_worker_uses_versioned_claim_once(self) -> None:
        request_id = "00000000-0000-4000-8000-000000000001"
        sha = "a" * 40
        with (
            patch.object(account_run_control.supabase_client, "call_rpc_once", return_value={"id": request_id}) as claim,
            patch.object(account_run_control.supabase_client, "call_rpc") as legacy,
        ):
            row = account_run_control.claim_next_account_run_request(
                "run-dispatcher:test", allowed_run_types=["login_provisioning"], observation_worker_sha=sha,
            )
        self.assertEqual(row["id"], request_id)
        claim.assert_called_once_with(
            "claim_next_account_run_request_v2",
            {"p_worker_id": "run-dispatcher:test", "p_lease_seconds": 120,
             "p_allowed_run_types": ["login_provisioning"], "p_observation_worker_sha": sha},
            timeout_seconds=30,
        )
        legacy.assert_not_called()

    def test_missing_versioned_rpc_never_downgrades(self) -> None:
        missing = account_run_control.supabase_client.SupabaseRestError(
            "supabase_rpc_not_available", status=404, detail='{"code":"PGRST202","message":"Function not found"}',
        )
        with (
            patch.object(account_run_control.supabase_client, "call_rpc_once", side_effect=missing) as claim,
            patch.object(account_run_control.supabase_client, "call_rpc", return_value=None) as legacy,
        ):
            with self.assertRaises(account_run_control.supabase_client.SupabaseRestError):
                account_run_control.claim_next_account_run_request("run-dispatcher:test", observation_worker_sha="a" * 40)
        self.assertIsNone(claim.call_args.args[1]["p_allowed_run_types"])
        legacy.assert_not_called()

    def test_uncertain_versioned_claim_never_attempts_legacy_claim(self) -> None:
        for failure in (
            account_run_control.supabase_client.SupabaseRestError("supabase_timeout"),
            account_run_control.supabase_client.SupabaseRestError(
                "supabase_rpc_not_available", status=404, detail='{"code":"42883"}',
            ),
        ):
            with self.subTest(failure=failure):
                with (
                    patch.object(account_run_control.supabase_client, "call_rpc_once", side_effect=failure) as claim,
                    patch.object(account_run_control.supabase_client, "call_rpc") as legacy,
                ):
                    with self.assertRaises(account_run_control.supabase_client.SupabaseRestError):
                        account_run_control.claim_next_account_run_request(
                            "run-dispatcher:test", observation_worker_sha="a" * 40,
                        )
                    claim.assert_called_once()
                    legacy.assert_not_called()

    def test_complete_account_run_request_skips_empty_request_id(self) -> None:
        with patch.object(account_run_control.supabase_client, "call_rpc") as rpc:
            row = account_run_control.complete_account_run_request(
                "",
                "run-dispatcher:test",
                "failed",
            )
        self.assertIsNone(row)
        rpc.assert_not_called()

    def test_normalize_request_uuid_accepts_canonical_value(self) -> None:
        value = account_run_control.normalize_request_uuid(
            "00000000-0000-4000-8000-000000000099"
        )
        self.assertEqual(value, "00000000-0000-4000-8000-000000000099")

    def test_is_account_run_request_cancel_requested(self) -> None:
        with patch.object(account_run_control.supabase_client, "call_rpc", return_value=True):
            self.assertTrue(
                account_run_control.is_account_run_request_cancel_requested(
                    "00000000-0000-4000-8000-000000000099"
                )
            )

    def test_reclaim_stale_account_run_requests_parses_int(self) -> None:
        with patch.object(account_run_control.supabase_client, "call_rpc_once", return_value=3):
            self.assertEqual(account_run_control.reclaim_stale_account_run_requests("worker"), 3)

    def test_reconcile_linked_ig_run_no_run_id_is_noop(self) -> None:
        result = account_run_control.reconcile_linked_ig_run_terminal(
            run_id=None,
            terminal_status="failed",
        )
        self.assertFalse(result["reconciled"])
        self.assertEqual(result["reason"], "no_run_id")

    def test_reconcile_linked_ig_run_nonzero_exit_marks_failed(self) -> None:
        run_id = "00000000-0000-4000-8000-000000000010"
        account_id = "00000000-0000-4000-8000-000000000001"
        with (
            patch.object(
                account_run_control,
                "get_ig_run_by_id",
                return_value={"id": run_id, "account_id": account_id, "status": "running"},
            ),
            patch.object(account_run_control.supabase_client, "_request_json") as request_json,
        ):
            result = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="failed",
                account_id=account_id,
            )
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["terminal_status"], "failed")
        request_json.assert_called_once()
        self.assertEqual(request_json.call_args.kwargs["body"]["status"], "failed")

    def test_reconcile_linked_ig_run_without_run_id_does_not_patch(self) -> None:
        with patch.object(account_run_control.supabase_client, "_request_json") as request_json:
            result = account_run_control.reconcile_linked_ig_run_terminal(
                run_id="",
                terminal_status="failed",
            )
        self.assertFalse(result["reconciled"])
        request_json.assert_not_called()

    def test_reconcile_canceled_maps_to_stopped(self) -> None:
        run_id = "00000000-0000-4000-8000-000000000011"
        with (
            patch.object(
                account_run_control,
                "get_ig_run_by_id",
                return_value={"id": run_id, "account_id": "acct-1", "status": "running"},
            ),
            patch.object(account_run_control.supabase_client, "_request_json") as request_json,
        ):
            result = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="canceled",
            )
        self.assertTrue(result["reconciled"])
        self.assertEqual(result["terminal_status"], "stopped")
        self.assertEqual(request_json.call_args.kwargs["body"]["status"], "stopped")

    def test_reconcile_exit_zero_marks_completed(self) -> None:
        run_id = "00000000-0000-4000-8000-000000000012"
        with (
            patch.object(
                account_run_control,
                "get_ig_run_by_id",
                return_value={"id": run_id, "account_id": "acct-1", "status": "running"},
            ),
            patch.object(account_run_control.supabase_client, "_request_json") as request_json,
        ):
            result = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="completed",
            )
        self.assertTrue(result["reconciled"])
        self.assertEqual(request_json.call_args.kwargs["body"]["status"], "completed")
        self.assertIn("completed_at", request_json.call_args.kwargs["body"])

    def test_reconcile_is_idempotent_when_already_terminal(self) -> None:
        run_id = "00000000-0000-4000-8000-000000000013"
        snapshots = [
            {"id": run_id, "account_id": "acct-1", "status": "running"},
            {"id": run_id, "account_id": "acct-1", "status": "failed"},
        ]

        def _get_run(_run_id: str) -> dict:
            return snapshots.pop(0) if snapshots else {"id": run_id, "account_id": "acct-1", "status": "failed"}

        with (
            patch.object(account_run_control, "get_ig_run_by_id", side_effect=_get_run),
            patch.object(account_run_control.supabase_client, "_request_json") as request_json,
        ):
            first = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="failed",
            )
            second = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="failed",
            )
        self.assertTrue(first["reconciled"])
        self.assertFalse(second["reconciled"])
        self.assertEqual(second["reason"], "already_terminal")
        request_json.assert_called_once()

    def test_reconcile_rejects_account_mismatch(self) -> None:
        run_id = "00000000-0000-4000-8000-000000000014"
        with patch.object(
            account_run_control,
            "get_ig_run_by_id",
            return_value={
                "id": run_id,
                "account_id": "00000000-0000-4000-8000-000000000099",
                "status": "running",
            },
        ):
            result = account_run_control.reconcile_linked_ig_run_terminal(
                run_id=run_id,
                terminal_status="failed",
                account_id="00000000-0000-4000-8000-000000000001",
            )
        self.assertFalse(result["reconciled"])
        self.assertEqual(result["reason"], "account_mismatch")


if __name__ == "__main__":
    unittest.main()

class DispatchProofTests(unittest.TestCase):
    def setUp(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        import supabase_client as client
        self.client = client
        saved = patch.object(client, "_dispatch_session", None)
        saved.start()
        self.addCleanup(saved.stop)
        self.payload = dict(instance="b2cb1ce7-8808-40b4-9194-b183fa1381d0",
                            worker="runner:private", generation=73, transaction="release:fixture",
                            key=os.urandom(32).hex(), sha="b"*40)
        self.identity = SimpleNamespace(worker_sha="b"*40, release_head="b"*40,
                                        runtime_root_ok=True, consumer_pid=os.getpid())

    def bind(self, **changes):
        import json
        import os
        r, w = os.pipe()
        with os.fdopen(w, "wb") as stream:
            stream.write(json.dumps({**self.payload, **changes}).encode() + b"\n")
        with patch.dict(os.environ, {"X05_DISPATCH_FD": str(r)}):
            self.client.bind_dispatch_session(self.identity, "runner:private")
            self.assertNotIn("X05_DISPATCH_FD", os.environ)
        with self.assertRaises(OSError):
            os.fstat(r)

    def claim(self):
        return account_run_control.claim_next_account_run_request(
            "runner:private", allowed_run_types=["account_session"],
            observation_worker_sha=self.identity.worker_sha)

    def test_shared_credential_is_not_an_admission(self):
        with patch.object(self.client, "_request_urlopen") as send:
            with self.assertRaisesRegex(RuntimeError, "authority_missing"):
                self.claim()
            with self.assertRaisesRegex(RuntimeError, "legacy_claim"):
                self.client.call_rpc("claim_next_account_run_request", {})
            send.assert_not_called()

    def test_invalid_handoff_and_child_process(self):
        for changes in (dict(worker="wrong"), dict(instance=""), dict(extra=True),
                        dict(generation=True), dict(sha="d"*40), dict(key="")):
            with self.assertRaisesRegex(RuntimeError, "handoff_refused"):
                self.bind(**changes)
        self.bind()
        with patch.object(self.client.os, "getpid", return_value=-1):
            with self.assertRaisesRegex(RuntimeError, "authority_missing"):
                self.claim()

    def test_typed_proofs_are_different_and_unrelated_calls_unchanged(self):
        import hmac
        import json
        self.bind()
        with patch.object(self.client, "_base_url", return_value="https://fixture.invalid"), \
             patch.object(self.client, "_service_key", return_value="fake"), \
             patch.object(self.client, "_request_urlopen", return_value=b"null") as send:
            self.claim()
            request = send.call_args.args[0]
            self.assertEqual(send.call_args.kwargs["max_retries"], 0)
            first = request.get_header("X-x05-admission")
            n, t, signature = first.split(".")
            self.assertEqual(n, "1")
            frame = ["X05-1",self.payload["instance"],73,"release:fixture","b"*40,
                     "claim_next_account_run_request_v2",1,int(t),
                     ["runner:private",120,["account_session"],"b"*40]]
            self.assertEqual(signature, hmac.digest(bytes.fromhex(self.payload["key"]),
                             json.dumps(frame).encode(),"sha256").hex())
            self.assertNotIn(self.payload["key"], str(request.header_items()))
            self.claim()
            self.assertNotEqual(first,send.call_args.args[0].get_header("X-x05-admission"))
            self.client.call_rpc("independent_terminal_rpc", {})
            self.assertFalse(send.call_args.args[0].has_header("X-x05-admission"))
            self.assertIsNone(send.call_args.kwargs["max_retries"])

    def test_missing_bound_and_extra_keys_never_reach_transport(self):
        self.bind()
        with patch.object(self.client, "_rpc_transport") as send:
            for types in ([], ["a", "a"], ["*"]):
                with self.assertRaisesRegex(RuntimeError, "binding_refused"):
                    account_run_control.claim_next_account_run_request(
                        self.payload["worker"], allowed_run_types=types,
                        observation_worker_sha=self.identity.worker_sha)
            with self.assertRaisesRegex(RuntimeError, "binding_refused"):
                self.client.call_rpc("mark_account_run_request_starting",
                    dict(p_request_id=self.payload["instance"],p_worker_id=self.payload["worker"],extra=1))
            send.assert_not_called()

    def test_lost_reply_never_retries_or_exposes_header(self):
        self.bind()
        with patch.object(self.client, "_base_url", return_value="https://fixture.invalid"), \
             patch.object(self.client, "_service_key", return_value="fake"), \
             patch.object(self.client, "_request_urlopen", side_effect=self.client.SupabaseRestError(
                 "internal", status=503, detail="private marker")) as send:
            with self.assertRaises(self.client.SupabaseRestError) as cm:
                self.claim()
            self.assertNotIn("private marker", str(cm.exception))
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.kwargs["max_retries"],0)
