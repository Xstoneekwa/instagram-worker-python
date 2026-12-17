from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, mock_open, patch
from xml.sax.saxutils import quoteattr

import account_run_request_consumer as consumer
import instagram_login_password_form_executor as executor
import instagram_login_provisioner_cli as cli
import instagram_login_provisioner_orchestrator as orchestrator
from tests import test_auto_login_runner_entrypoint as dispatch
from tests import test_instagram_login_password_form_executor as forms
from tests import test_instagram_login_provisioner_orchestrator as flows
from tests.test_instagram_login_password_form_executor import (
    CONNECTED_XML,
    FakeDevice,
    FakeSelector,
    LOGIN_FORM_SIGNALS,
    MultiSelector,
    PASSWORD,
    PASSWORD_ONLY_SIGNALS,
    TrackingSecretValue,
    USERNAME,
)


class Field(FakeSelector):
    def __init__(self, kind, *, value="", focusable=True, persists=True):
        super().__init__(1)
        self.info = {
            "className": "android.widget.EditText",
            "resourceName": f"com.instagram.android:id/login_{kind}",
            "password": kind == "password",
            "focused": False,
            "text": value,
        }
        self.focusable = focusable
        self.persists = persists

    def click(self):
        super().click()
        self.info["focused"] = self.focusable

    def clear_text(self):
        super().clear_text()
        if self.persists:
            self.info["text"] = ""

    def set_text(self, value):
        super().set_text(value)
        if self.persists:
            self.info["text"] = "••••" if value and self.info["password"] else value

    def xml(self):
        return (
            '<node class="android.widget.EditText" '
            f'resource-id={quoteattr(self.info["resourceName"])} '
            f'text={quoteattr(self.info["text"])} '
            f'password="{str(self.info["password"]).lower()}" editable="true" />'
        )


class Form446(FakeDevice):
    def __init__(self, *, password_first=False, focusable=True, persists=True):
        super().__init__()
        self.username = Field("username", focusable=focusable, persists=persists)
        self.password = Field("password")
        self.login = FakeSelector(1)
        self.readback_available = True
        self.after_first_password_read = None
        fields = [self.password, self.username] if password_first else [self.username, self.password]
        self.add_selector("className", "android.widget.EditText", MultiSelector(fields))
        self.add_selector("text", "Username", self.username)
        self.add_selector("text", "Password", self.password)
        self.add_selector("text", "Log in", self.login)

    def dump_login_submit_hierarchy(self):
        if not self.readback_available:
            raise RuntimeError("synthetic observation outage")
        if self.password.info["text"] and self.after_first_password_read:
            self.after_first_password_read()
        return self.username.xml() + self.password.xml() + '<node text="Log in" clickable="true" />'

    def dump_hierarchy(self, compressed=False):
        return CONNECTED_XML if self.login.click_calls else self.dump_login_submit_hierarchy()


class Login446ReadbackTest(unittest.TestCase):
    def execute(self, d, secret=None):
        return executor.execute_login_form_credentials(
            d, expected_username=USERNAME, password=secret or TrackingSecretValue(PASSWORD),
            prevalidated_signals=LOGIN_FORM_SIGNALS, sleeper=Mock(),
        )

    def test_ime_ack_without_commit_recovers_on_verified_username_field(self):
        d = Form446()
        d.serial = "synthetic-device"

        def acknowledge(_serial, value, **_kwargs):
            if value == PASSWORD:
                d.password.info["text"] = "••••"
            return True, "adb_keyboard_b64", True, True

        with (
            patch.object(executor, "is_fast_ime_available", return_value=True),
            patch.object(executor, "adb_available", return_value=True),
            patch.object(executor, "ensure_adb_keyboard_ready", return_value={"ok": True}),
            patch.object(executor, "run_adb_keyboard_b64_input", side_effect=acknowledge),
        ):
            result = self.execute(d)

        self.assertTrue(result.submit_tapped)
        self.assertEqual(d.username.set_text_calls, [USERNAME])
        self.assertEqual(result.safe_metadata["username_input_confirmed"], "true")

    def test_password_first_variant_selects_the_non_password_field(self):
        d = Form446(password_first=True)
        result = self.execute(d)
        self.assertTrue(result.submit_tapped)
        self.assertEqual(d.username.set_text_calls, [USERNAME])
        self.assertEqual(d.password.set_text_calls, [PASSWORD])

    def test_unproved_focus_uses_targeted_input_instead_of_ime(self):
        d = Form446(focusable=False)
        d.serial = "synthetic-device"

        def acknowledge(_serial, value, **_kwargs):
            if value == PASSWORD:
                d.password.info["text"] = "••••"
            return True, "adb_keyboard_b64", True, True

        with (
            patch.object(executor, "is_fast_ime_available", return_value=True),
            patch.object(executor, "adb_available", return_value=True),
            patch.object(executor, "ensure_adb_keyboard_ready", return_value={"ok": True}),
            patch.object(executor, "run_adb_keyboard_b64_input", side_effect=acknowledge) as ime,
        ):
            result = self.execute(d)

        self.assertTrue(result.submit_tapped)
        self.assertEqual(d.username.set_text_calls, [USERNAME])
        self.assertEqual([call.args[1] for call in ime.call_args_list], [PASSWORD])

    def test_non_persisting_username_never_reveals_the_secret(self):
        d = Form446(persists=False)
        secret = TrackingSecretValue(PASSWORD)
        result = self.execute(d, secret)
        self.assertEqual(result.failure_reason, "username_input_not_persisted")
        self.assertEqual(secret.reveal_calls, 0)
        self.assertEqual(d.password.set_text_calls, [])
        self.assertEqual(d.login.click_calls, 0)

    def test_unavailable_fresh_readback_never_reveals_the_secret(self):
        d = Form446()
        d.readback_available = False
        secret = TrackingSecretValue(PASSWORD)
        result = self.execute(d, secret)
        self.assertEqual(result.failure_reason, "username_readback_unavailable")
        self.assertEqual(secret.reveal_calls, 0)
        self.assertEqual(d.login.click_calls, 0)

    def test_abandoned_proven_form_clears_password_without_submitting(self):
        d = Form446()
        d.after_first_password_read = lambda: d.username.info.update(text="other_account")
        result = self.execute(d)
        self.assertFalse(result.submit_tapped)
        self.assertEqual(result.failure_reason, "login_submit_username_not_exact")
        self.assertEqual(d.password.info["text"], "")
        self.assertEqual(d.login.click_calls, 0)
        self.assertNotIn(PASSWORD, repr(result.safe_metadata))

    def test_exact_prefilled_identity_is_preserved(self):
        d = Form446()
        d.username.info["text"] = USERNAME
        result = self.execute(d)
        self.assertTrue(result.submit_tapped)
        self.assertEqual(d.username.set_text_calls, [])
        self.assertEqual(d.username.clear_calls, 0)
        self.assertEqual(result.safe_metadata["username_input_confirmed"], "true")

    def test_readback_lost_after_set_text_does_not_use_selector_ack(self):
        d = Form446()
        secret = TrackingSecretValue(PASSWORD)
        observe = d.dump_login_submit_hierarchy
        d.dump_login_submit_hierarchy = lambda: "" if d.username.set_text_calls else observe()

        result = self.execute(d, secret)

        self.assertEqual(result.failure_reason, "username_readback_unavailable")
        self.assertEqual(d.username.info["text"], USERNAME)
        self.assertEqual(secret.reveal_calls, 0)
        self.assertEqual(d.login.click_calls, 0)

    def test_ambiguous_hierarchy_cannot_prove_username(self):
        d = Form446()
        secret = TrackingSecretValue(PASSWORD)
        observe = d.dump_login_submit_hierarchy
        d.dump_login_submit_hierarchy = lambda: observe() + '<node class="android.widget.EditText" text="" />'

        result = self.execute(d, secret)

        self.assertEqual(result.failure_reason, "username_readback_unavailable")
        self.assertEqual(d.username.set_text_calls, [])
        self.assertEqual(secret.reveal_calls, 0)

    def test_password_only_stale_identity_stops_before_secret(self):
        d = Form446()
        secret = TrackingSecretValue(PASSWORD)
        d.add_selector("className", "android.widget.EditText", d.password)
        d.dump_login_submit_hierarchy = lambda: (
            '<node text="Continue as other_account" />' + d.password.xml() + '<node text="Log in" />'
        )

        result = executor.execute_login_form_credentials(
            d, expected_username=USERNAME, password=secret,
            prevalidated_signals=PASSWORD_ONLY_SIGNALS, sleeper=Mock(),
        )

        self.assertEqual(result.failure_reason, "username_continuation_not_exact")
        self.assertEqual(secret.reveal_calls, 0)
        self.assertEqual(d.login.click_calls, 0)

    def test_abandonment_losing_surface_does_not_clear_a_stale_selector(self):
        d = Form446()
        observe = d.dump_login_submit_hierarchy
        clears_at_surface_change = []

        def changed_surface():
            if not d.password.info["text"]:
                return observe()
            if not clears_at_surface_change:
                clears_at_surface_change.append(d.password.clear_calls)
            return CONNECTED_XML

        d.dump_login_submit_hierarchy = changed_surface
        result = self.execute(d)

        self.assertEqual(result.failure_reason, "login_submit_wrong_surface")
        self.assertIn("credential_field_cleanup_unverified", result.warnings)
        self.assertEqual(clears_at_surface_change, [d.password.clear_calls])
        self.assertEqual(d.login.click_calls, 0)

    def test_unavailable_cleanup_does_not_claim_field_is_empty(self):
        d = Form446()
        def change_form():
            d.username.info["text"] = "other_account"
            d.password.persists = False
        d.after_first_password_read = change_form

        result = self.execute(d)

        self.assertEqual(result.failure_reason, "login_submit_username_not_exact")
        self.assertIn("credential_field_cleanup_unverified", result.warnings)
        self.assertNotIn("credential_field_cleared_at_abandonment", result.warnings)
        self.assertEqual(d.login.click_calls, 0)

    def test_unblocked_submit_button_requires_another_identity_readback(self):
        d = Form446()
        d.login.info = {"enabled": False}

        def wait(duration):
            if duration == 0.15 and d.password.info["text"]:
                d.login.info["enabled"] = True
                d.username.info["text"] = "other_account"

        result = executor.execute_login_form_credentials(
            d, expected_username=USERNAME, password=TrackingSecretValue(PASSWORD),
            prevalidated_signals=LOGIN_FORM_SIGNALS, sleeper=wait,
        )

        self.assertEqual(result.failure_reason, "login_submit_username_changed_before_tap")
        self.assertEqual(d.login.click_calls, 0)
        self.assertIn("credential_field_cleared_at_abandonment", result.warnings)

    def test_count_only_password_first_does_not_use_ordinals_as_field_roles(self):
        d = Form446(password_first=True)
        d.add_selector("className", "android.widget.EditText", forms.CountOnlySelector(2))
        for index, field in enumerate((d.password, d.username)):
            d.add_selector("className_instance", f"android.widget.EditText:{index}", field)
        self.assertTrue(self.execute(d).submit_tapped)
        self.assertEqual(d.username.set_text_calls, [USERNAME])
        self.assertEqual(d.password.set_text_calls, [PASSWORD])

    def test_unattributed_instance_is_ambiguous_even_with_labels(self):
        d = Form446()
        d.add_selector("className", "android.widget.EditText", forms.CountOnlySelector(2))
        d.add_selector("className_instance", "android.widget.EditText:0", d.username)
        secret = TrackingSecretValue(PASSWORD)
        self.assertEqual(self.execute(d, secret).failure_reason, "ambiguous_login_form")
        self.assertEqual(secret.reveal_calls, 0)

    def test_conflicting_selector_cannot_confirm_prefilled_username(self):
        d = Form446()
        d.username.info["text"] = USERNAME
        xml = d.dump_login_submit_hierarchy()
        d.username.info["text"] = "other_account"
        d.dump_login_submit_hierarchy = lambda: xml
        secret = TrackingSecretValue(PASSWORD)
        result = self.execute(d, secret)
        self.assertEqual(result.failure_reason, "username_readback_conflict")
        self.assertEqual(result.safe_metadata["submit_attempt_count"], 0)
        self.assertEqual(secret.reveal_calls, 0)

    def test_unavailable_or_hidden_field_never_proves_identity(self):
        for flag in ("enabled", "visible-to-user"):
            with self.subTest(flag=flag):
                d = Form446()
                d.username.info["text"] = USERNAME
                xml = d.dump_login_submit_hierarchy().replace("<node ", f'<node {flag}="false" ', 1)
                d.dump_login_submit_hierarchy = lambda: xml
                secret = TrackingSecretValue(PASSWORD)
                self.assertEqual(self.execute(d, secret).failure_reason, "username_readback_unavailable")
                self.assertEqual(secret.reveal_calls, 0)

    def test_focus_transition_changes_username_before_injection(self):
        d = Form446()
        original = d.password.click

        def change_user():
            original()
            d.username.info["text"] = "other_account"

        d.password.click = change_user
        self.assertEqual(self.execute(d).failure_reason, "username_input_not_persisted")
        self.assertEqual(d.password.set_text_calls, [])
        self.assertEqual(d.login.click_calls, 0)

    def test_unknown_focus_does_not_send_untargeted_input(self):
        d = Form446()
        d.serial = "synthetic-device"
        d.username.info["text"] = USERNAME
        d.password.click = lambda: d.password.info.pop("focused", None)
        with patch.object(executor, "is_fast_ime_available", return_value=True), patch.object(
            executor, "run_adb_keyboard_b64_input"
        ) as send:
            result = self.execute(d)
        send.assert_not_called()
        self.assertTrue(result.submit_tapped)
        self.assertEqual(d.password.set_text_calls, [PASSWORD])

    def test_password_focus_failure_does_not_inject(self):
        d = Form446()
        d.password.focusable = False
        self.assertEqual(self.execute(d).failure_reason, "password_field_not_focusable")
        self.assertEqual(d.password.set_text_calls, [])
        self.assertEqual(d.login.click_calls, 0)


class MemberConnectionTests(unittest.TestCase):
    def command(self, metadata, run_type="login_provisioning"):
        with patch.object(consumer, "_load_expected_username", return_value=flows.USERNAME):
            cmd = consumer._build_runner_command(
                flows.ACCOUNT_ID, run_type, "fixture-run", device_serial="fixture-device",
                package_name="com.instagram.android", app_instance_id="fixture-slot",
                metadata_safe=metadata,
            )
        return cli.build_parser().parse_args(cmd[2:])

    def test_member_request_dispatches_one_child_and_terminalizes_uncertain_click(self):
        summary = self.member_flow("exception")
        line = json.dumps({**summary, "run_id": dispatch.RUN, "discard_me": "synthetic"}, separators=(",", ":"))
        with patch.object(consumer, "runtime_artifact_path", return_value="unused"), patch(
            "builtins.open", mock_open(read_data=line)
        ):
            safe = consumer._safe_login_provisioner_summary_for_audit(dispatch.RUN)
        self.assertNotIn("discard_me", safe)
        self.assertTrue(safe["single_attempt"])
        self.assertEqual(safe["submit_attempt_count"], 1)
        self.assertEqual(safe["retry_count"], 0)
        cfg, request, _, row, mocks, order = dispatch.DispatcherTerminalizationTests.fixture(self, native_summary=safe)
        request["source_surface"] = "instagram_client_connect"
        consumer._handle_claimed_request(cfg, request)
        self.assertEqual(order, ["spawn", "wait", "release", "terminalize"])
        mocks["spawn"].assert_called_once()
        mocks["Popen"].assert_not_called()
        mocks["release"].assert_called_once()
        mocks["terminal"].assert_called_once()
        command = mocks["spawn"].call_args.args[1]
        self.assertEqual(command.count("--single-attempt"), 1)
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["lease_expires_at"])
        self.assertEqual(mocks["terminal"].call_args.kwargs["persisted_error_code"], "login_submit_outcome_uncertain")

    def test_restriction_is_bound_to_member_request(self):
        server = {"source": "client_connect_enqueue", "connect_attempt_id": "fixture"}
        self.assertTrue(self.command(server).single_attempt)
        self.assertTrue(self.command({"source_surface": "instagram_client_connect"}).single_attempt)
        self.assertFalse(self.command({}).single_attempt)
        self.assertFalse(self.command({**server, "source_surface": "instagram_dashboard_assisted_connect"}).single_attempt)
        self.assertFalse(self.command({**server, "assistance_action_id": "assisted"}).single_attempt)
        self.assertFalse(self.command(server, "login_email_code_resume").single_attempt)
        self.assertFalse(self.command({**server, "manual_profile_observation": "v1"}).single_attempt)

    def member_flow(self, case):
        args = self.command({"source": "client_connect_enqueue", "connect_attempt_id": "fixture"})
        d, selectors = flows.configured_device(
            flows.EMAIL_CODE_CHALLENGE_XML if case == "challenge" else flows.CONNECTED_XML
        )
        if case == "return":
            d.hierarchies = [forms.LOADING_XML, forms.LOGGED_OUT_XML]
        if case == "exception":
            selectors["login"].click_exc = RuntimeError("synthetic")
        if case == "unreadable":
            d.dump_login_submit_hierarchy = lambda: ""
        if case == "startup":
            d.app_start = Mock(side_effect=RuntimeError("synthetic"))
        getter = Mock(return_value=flows.credentials())
        verify = Mock(return_value=flows.verified_identity_result(
            expected_account_username="other_account" if case == "wrong_pair" else flows.USERNAME
        ))

        def flow(device, **options):
            self.assertEqual(options["max_retry_attempts"], 0)
            options.update(
                initial_signals=None if case == "startup" else flows.LOGIN_FORM_SIGNALS,
                observe_current_screen_only=case != "startup", start_app_before_probe=case == "startup",
                connected_identity_verifier=verify, publish_enabled=False,
            )
            return orchestrator.run_login_provisioning_flow(device, **options)

        with (
            patch.object(cli, "_load_dotenv_if_present"),
            patch.object(cli, "_append_safe_jsonl"),
            patch.object(cli, "_build_credentials_getter", return_value=getter),
            patch("follow_source_rotation_settings.maybe_provision_follow_source_rotation_on_ready", return_value={}),
            patch("time.sleep"),
        ):
            code, summary = cli.run_cli_command(args, connect_func=lambda _: d, run_flow_func=flow)
        clicks = 0 if case in {"startup", "unreadable"} else 1
        self.assertEqual(selectors["login"].click_calls, clicks)
        self.assertTrue(summary["single_attempt"])
        self.assertEqual(summary["retry_count"], 0)
        self.assertEqual(code, 0 if case == "success" else 1)
        self.assertEqual(summary["expected_identity_verified"], case == "success")
        if case == "startup":
            d.app_start.assert_called_once()
            getter.assert_not_called()
        else:
            self.assertEqual(summary["submit_attempt_count"], clicks)
            getter.assert_called_once()
        if case in {"success", "wrong_pair"}:
            verify.assert_called_once()
            self.assertEqual(verify.call_args.kwargs["expected_package_name"], "com.instagram.android")
        else:
            verify.assert_not_called()
        self.assertNotIn(flows.PASSWORD, str(summary))
        return summary

    def test_member_success_with_exact_identity(self):
        self.assertEqual(self.member_flow("success")["final_outcome"], "connected")

    def test_member_unreadable_username_prevents_submit(self):
        self.assertEqual(self.member_flow("unreadable")["reason"], "username_readback_unavailable")

    def test_member_click_exception_consumes_attempt(self):
        summary = self.member_flow("exception")
        self.assertEqual(summary["reason"], "login_submit_outcome_uncertain")
        self.assertFalse(summary["submit_executed"])
        self.assertIn("credential_field_cleanup_unverified", summary["warnings"])

    def test_member_startup_failure_does_not_restart(self):
        self.assertEqual(self.member_flow("startup")["reason"], "app_start_failed")

    def test_member_verification_challenge_stops_after_one_click(self):
        self.assertEqual(self.member_flow("challenge")["final_outcome"], "verification_pending")

    def test_member_form_return_is_not_success(self):
        self.assertEqual(self.member_flow("return")["final_outcome"], "logged_out")

    def test_member_consistent_but_foreign_identity_is_not_success(self):
        summary = self.member_flow("wrong_pair")
        self.assertEqual(summary["reason"], "expected_identity_not_proven")
        self.assertFalse(summary["publish_attempted"])

    def test_terminal_cannot_infer_success_from_a_pair_or_publish_for_another_target(self):
        for target, verified in (("expected", None), ("other", True), ("expected", True)):
            with self.subTest(target=target, verified=verified):
                metadata = dict(expected_username=target, actual_logged_in_username=target,
                                profile_opened=True, selected_route="login_form_empty")
                if verified:
                    metadata["expected_identity_verified"] = True
                publisher = Mock(return_value={"published": True})
                with patch("follow_source_rotation_settings.maybe_provision_follow_source_rotation_on_ready",
                           return_value={}) as provision:
                    result = orchestrator._finalize(
                        ok=True, completed=True, final_outcome="connected", reason="login_connected",
                        account_id="fixture", expected_username="expected", actions_taken=[], timings={},
                        warnings=[], extra_metadata=metadata, total_start=0, timer=lambda: 1,
                        publisher=publisher, publish_enabled=True, final_login_status="connected",
                        final_provisioning_status="ready", should_publish_status=True,
                    )
                success = target == "expected" and verified is True
                self.assertEqual(result.ok, success)
                self.assertEqual(provision.call_count, int(success))
                self.assertEqual(publisher.call_count, int(success))
                if not success:
                    self.assertEqual(result.failure_reason, "expected_identity_not_proven")

    def test_profile_must_be_open_and_verified_for_requested_username(self):
        proof = dict(ok=True, profile_opened=True, expected_account_username="@Expected",
                     actual_logged_in_username="expected")
        for change in ({}, {"ok": False}, {"profile_opened": False}, {"meta": {"profile_opened": False}},
                       {"expected_account_username": ""}, {"actual_logged_in_username": "other_account"}):
            with self.subTest(change=change):
                result = orchestrator._connected_identity_safe_metadata({**proof, **change}, "expected")
                self.assertEqual(result["expected_identity_verified"], not change)

    def test_member_never_resubmits_on_form_return_dialog_or_uncertain_click(self):
        for case in ("overlay_click_exception", "password_required", "loading_then_form"):
            with self.subTest(case=case):
                d, _, _, button = forms.configured_device()
                signals = LOGIN_FORM_SIGNALS
                if case == "overlay_click_exception":
                    d.password_only_form = True
                    signals = {**PASSWORD_ONLY_SIGNALS, "overlay_present": True}
                    button.click_failures_remaining = 1
                elif case == "password_required":
                    d.add_selector("text", "OK", FakeSelector(1))
                    d.hierarchies = [forms.PASSWORD_REQUIRED_XML, CONNECTED_XML]
                else:
                    d.hierarchies = [forms.LOADING_XML, *([forms.LOGGED_OUT_XML] * 3),
                                     forms.FILLED_LOGIN_FORM_XML, forms.EMAIL_CODE_CHALLENGE_XML]
                result = executor.execute_login_form_credentials(
                    d, expected_username=USERNAME, password=TrackingSecretValue(PASSWORD),
                    prevalidated_signals=signals, single_attempt=True, post_submit_wait_ms=0,
                    post_submit_observation_interval_ms=1, max_post_submit_observations=4, sleeper=Mock(),
                )
                self.assertEqual(button.click_calls, 1)
                self.assertEqual(result.safe_metadata["submit_attempt_count"], 1)
                self.assertFalse(result.safe_metadata["second_submit_executed"])
                if case == "loading_then_form":
                    self.assertEqual(result.post_submit_outcome, "logged_out")
                else:
                    self.assertFalse(result.ok)
