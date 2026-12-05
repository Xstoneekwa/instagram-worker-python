"""Offline startup and sender checks used by the PostgreSQL visit fixture."""
import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import runner


def start_scheduled_run(sql, literal, account, request, run, serial, device, instance, lease, worker, pkg, version, sha):
    # Execute the actual mainline producer expressions from the runner. Only
    # host transport and the unrelated resume-plan write are substituted below.
    tree = ast.parse(Path(runner.__file__).read_text())
    expressions = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if ((name == "_SESSION_SOCIAL_ID" and ast.unparse(node.value) == "str(uuid.uuid4())")
                    or (name == "_follow60_business_session_binding"
                        and "create_mainline_business_session_binding" in ast.unparse(node.value))):
                assert name not in expressions
                expressions[name] = compile(ast.Expression(node.value), runner.__file__, "eval")

    from follow60_business_session_binding_v1 import create_mainline_business_session_binding
    from instagram_ui_profile_v1 import CERTIFIED, parse_installed_package
    import instagram_ui_profile_v1 as ui

    where = " where id=" + literal(run)
    read_run = lambda *_args, **_kw: json.loads(sql("select to_jsonb(r) from public.ig_runs r" + where))
    scheduler = json.loads(sql("select to_jsonb(q) from public.account_run_requests q where id=" + literal(request)))
    assert scheduler["root_business_session_id"] == request
    assert scheduler["execution_attempt_no"] == 1 and scheduler["retry_index"] == 0
    social = eval(expressions["_SESSION_SOCIAL_ID"], vars(runner))
    assert social != scheduler["root_business_session_id"]
    bindings = dict(create_mainline_business_session_binding=create_mainline_business_session_binding,
                    _SESSION_SOCIAL_ID=social, account_id=account, run_request_id=request,
                    run_id=run, _follow60_attempt_id=1, _worker_sha=sha)
    mainline = eval(expressions["_follow60_business_session_binding"], bindings)
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    live = dict(device_id=device, request_id=request, account_id=account, worker_id=worker, lease_id=lease,
                app_instance_id=instance, generation=lease, lease_seconds=300, lease_expires_at=expires.isoformat())
    scheduler["metadata_safe"] = {
        **(scheduler.get("metadata_safe") or {}),
        "device_lock_binding": live,
        "fleet_atomic_enqueue_payload": dict(account_id=account, requested_run_type="account_session",
                                            device_id=device, app_instance_id=instance),
    }
    context = dict(account_id=account, device_id=device, app_instance_id=instance, adb_serial=serial,
                   package_name=pkg, assignment_id=request, assignment_found=True, source="account_assignments")
    args = SimpleNamespace(package_name=pkg, expected_app_instance_id=instance, device_serial=serial)
    name, code = next(key for key, profile in CERTIFIED.items() if profile == "UI_PROFILE_" + str(version))
    metadata = parse_installed_package(f"Package [{pkg}] (1):\n  versionName={name}\n  versionCode={code}", pkg)
    writes = []

    def write_startup(method, table, *, query, body, request_timeout, max_retries):
        previous = read_run()
        assert (method, table, request_timeout, max_retries) == ("PATCH", "ig_runs", 5, 0)
        assert query == dict(id="eq."+run, account_id="eq."+account, updated_at="eq."+previous["updated_at"],
                             status="eq."+previous["status"])
        writes.append(body)
        sql("update public.ig_runs set performance_summary=" + literal(body["performance_summary"]) + where)

    with patch.object(runner, "_SESSION_SOCIAL_ID", social), \
            patch.object(runner.config, "INSTAGRAM_PACKAGE", pkg), \
            patch("account_run_control.get_account_run_request", return_value=scheduler), \
            patch("auto_restart_device_lock._load_device_lock", return_value=live), \
            patch("account_session_resume_plan_store.bind_run_ui_profile", return_value={"persisted": True}), \
            patch("supabase_client.load_run_row", side_effect=read_run), \
            patch("supabase_client._request_json", side_effect=write_startup), \
            patch.object(ui, "read_metadata", return_value=metadata), \
            patch.dict(runner.os.environ, WORKER_GIT_SHA=sha, AI_COMMENT_PREMIUM_PREVIEW="1",
                       FLEET_DEVICE_LOCK_BINDING_JSON=json.dumps(live), AUTO_RESTART_RESUME_PLAN_V1=""):
        result = runner._prepare_instagram_ui_profile(context, serial, account, run, request, args=args,
                                                     account_session_run=True, mainline_business_binding=mainline)
        snapshot = ui.snapshot()

    persisted = read_run()["performance_summary"]
    expected = dict(account=account, request=request, run=run, attempt=1, lease=lease,
                    root=scheduler["root_business_session_id"], session=social)
    assert len(writes) == 1 and result.to_dict() == snapshot == persisted[ui.PLAN_KEY]
    assert persisted["ai_comment_visit_binding"] == expected
    assert persisted["qualification_preimage"] == "preserved"
    return social, mainline, snapshot


def reject_foreign_claims(rpc, sender, claim, sql, literal, fixture_id):
    admit = lambda candidate: rpc("ai_comment_visit_v2", dict(p_worker=sender, p_claim=candidate))
    variants = {
        "interchanged": dict(root=claim["session"], session=claim["root"]),
        "other_session": dict(session=fixture_id("other-session", 1)),
        "other_root": dict(root=fixture_id("other-root", 1)),
        "other_account": dict(account=fixture_id("account", 3)),
        "other_request": dict(request=fixture_id("request", 3)),
        "other_run": dict(run=fixture_id("run", 3)),
        "other_ct": dict(ct=fixture_id("foreign-ct", 1)),
        "other_lease": dict(lease=fixture_id("other-lease", 1)),
        "wrong_attempt": dict(attempt=2),
        "other_package": dict(package="com.instagram.foreign"),
    }
    for label, changes in variants.items():
        assert admit(dict(claim, **changes)) is False, label
    assert admit({k: v for k, v in claim.items() if k != "root"}) is False
    where = " where id=" + literal(claim["run"])
    saved = json.loads(sql("select performance_summary from public.ig_runs" + where))
    for projection in (None, dict(saved["ai_comment_visit_binding"], session=claim["root"])):
        altered = dict(saved)
        if projection is None:
            altered.pop("ai_comment_visit_binding")
        else:
            altered["ai_comment_visit_binding"] = projection
        sql("update public.ig_runs set performance_summary=" + literal(altered) + where)
        assert admit(claim) is False
    sql("update public.ig_runs set performance_summary=" + literal(saved) + where)
    return [*variants, "legacy_claim", "missing_projection", "foreign_projection"]
