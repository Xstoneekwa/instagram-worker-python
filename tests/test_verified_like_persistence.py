"""Accounting assertions used by the isolated two-version PostgreSQL/device qualification."""
import json
from datetime import datetime, timezone
from pathlib import Path
import textwrap
from unittest.mock import patch


def qualify(case, sql, literal, version, account, run, request, company, client, operator, source,
            target, handle, result, work, rpc, transport):
    import runner
    import supabase_client as db
    import post_follow_stage_outbox as box

    scope = "account_id="+literal(account)+" and run_id="+literal(run)
    profile = " from public.ig_interacted_users where account_id="+literal(account)+" and username="+literal(handle)
    events = " from public.ig_interaction_events where "+scope+" and username="+literal(handle)
    run_where = " from public.ig_runs where id="+literal(run)
    action_events = events+" and event_type='post_like_success'"
    rows = [g[0] for g in box._load_groups(box.DEFAULT_PATH,accounting=True) if g[0]["account_id"]==account]
    assert len(rows)==1, len(rows)
    row=rows[0]
    assert row["candidate_username"]==handle and work=="follow60:v2:"+row["action_id_hash"]+":like_verified"
    assert runner._SESSION_COUNTERS["likes"]==1
    def deliver(name, args, **kw):
        nonlocal last_args
        assert name=="persist_follow60_verified_like_v1"
        last_args=dict(args)
        return rpc(name, args, **kw)
    last_args={}
    baseline=int(sql("select coalesce(total_like,0)"+run_where))
    early=handle.endswith(("dormant","late"))
    if early:
        with patch.object(db,"call_rpc_once",side_effect=deliver):
            assert box.flush_verified_likes(account=account)
        if case=="replay":
            assert sql("select (event_at at time zone 'Africa/Johannesburg')::date="
                       "(clock_timestamp() at time zone 'Africa/Johannesburg')::date-1"+action_events)=="t"
        return
    assert result["precompleted_like_result"]["verified_like_accounted"]
    def close(method,table,*,query,body,**opts):
        assert (method,table,query)==("PATCH","ig_runs",{"id":"eq."+run})
        sql("update public.ig_runs set "+",".join(k+"="+literal(v) for k,v in body.items())+" where id="+literal(run))
    if case=="partial":
        sql("""create function public.fixture_reject_increment() returns trigger language plpgsql as $$
            begin raise exception 'fixture_refused_increment'; end $$;
            create trigger fixture_reject_increment before update of total_like on public.ig_runs
            for each row execute function public.fixture_reject_increment()""")
        with patch.object(db,"call_rpc_once",side_effect=deliver):
            assert not box.flush_verified_likes(account=account)
        assert int(sql("select count(*)"+action_events))==0 and int(sql("select count(*)"+profile))==0
        assert int(sql("select total_like"+run_where))==baseline
        sql("drop trigger fixture_reject_increment on public.ig_runs; drop function public.fixture_reject_increment()")
        # Reject the event insertion too, independently of the downstream UPDATE failure.
        sql("""create function public.fixture_reject_event() returns trigger language plpgsql as $$
            begin raise exception 'fixture_refused_event'; end $$;
            create trigger fixture_reject_event before insert on public.ig_interaction_events
            for each row execute function public.fixture_reject_event()""")
        with patch.object(db,"call_rpc_once",side_effect=deliver):
            assert not box.flush_verified_likes(account=account)
        assert int(sql("select count(*)"+action_events))==0 and int(sql("select count(*)"+profile))==0
        assert int(sql("select total_like"+run_where))==baseline
        with patch.object(db,"call_rpc_once",side_effect=deliver),patch.object(db,"_request_json",side_effect=close):
            db.update_run_status(run,"stopped",{},{"session_counters":{"likes":baseline+1}})
        assert int(sql("select total_like"+run_where))==baseline
        assert sql("select performance_summary ? 'pending_verified_like_keys_v1'"+run_where)=="f"
        sql("drop trigger fixture_reject_event on public.ig_interaction_events; drop function public.fixture_reject_event()")
        # Reproduce the earlier writer committing only the candidate profile.
        args=dict(run_id=run,session_id=row["business_session_id"],liked_count=1,target_count=1,attempted_count=1,
                  skipped_already_liked_count=0,phase_outcome='success',post_like_mode='ordering_v2_post_first',
                  visual_candidate_id=row["payload"]["visual"])
        def broken_event(method,table,**kw):
            if method=="POST" and table=="ig_interaction_events": raise RuntimeError("isolated event refusal")
            return transport(sql,literal,method,table,**kw)
        with patch.object(db,"_request_json",side_effect=broken_event):
            db.record_follow_interaction_outcome(account,handle,source,run_id=run,session_id=None,
                    follow_ok=False,skipped_tap=False,follow_state_after="follow",follow_status=None,target_id=target)
            assert db.record_post_like_interaction_success(account,handle,source,**args)["ok"]
        assert int(sql("select posts_liked_count"+profile))==1 and int(sql("select count(*)"+action_events))==0
        saved=json.loads(sql("select payload"+profile))
        where=profile.split(" where ",1)[1]
        sql("update public.ig_interacted_users set payload=payload-'already_interacted_like' where "+where)
        with patch.object(db,"call_rpc_once",side_effect=deliver):
            assert not box.flush_verified_likes(account=account)
        assert int(sql("select posts_liked_count"+profile))==1 and int(sql("select count(*)"+action_events))==0
        sql("update public.ig_interacted_users set payload="+literal(saved)+" where "+where)
    if case=="replay":
        def lost(name,args,**kw):
            deliver(name,args,**kw)
            raise TimeoutError("lost ACK")
        with patch.object(db,"call_rpc_once",side_effect=lost):
            assert not box.flush_verified_likes(account=account)
        assert int(sql("select total_like"+run_where))==baseline+1
    if case=="success" and version==372:
        with patch.object(db,"call_rpc_once",side_effect=deliver):
            assert box.flush_verified_likes(account=account)
    if case=="success":
        rev=sql("select updated_at from public.ig_account_unfollow_settings where account_id="+literal(account))
        args=[row["action_id"],account,run,request,handle,target,source,datetime.now(timezone.utc),
              "following",rev,"worker_exact_following_state",{"source":"runner_point3"}]
        assert json.loads(sql("select public.persist_verified_follow_success_v1("+",".join(map(literal,args))+")"))["status"]=="created"
    else:
        # Replay the actual parent failure branch, including its code-42 early return.
        path=Path(runner.__file__)
        source_code=path.read_text()
        begin=source_code.index("                        if supabase_mode and account_id and not _post_tap_unresolved:")
        end=source_code.index("                        _follow_revert_decision =",begin)
        scope_vars=dict(vars(runner), d=None,pkg='fixture',account_id=account,run_id=run,target_id=target,
                        source_profile_username=source,follower_un=handle,pick={'username':handle},
                        follow_out={'ok':False,'follow_state_after':'follow'},fc=33,supabase_mode=True,
                        _post_tap_unresolved=False,_SESSION_SOCIAL_ID=None,_vcid_sm=None,_ordering_v2=result,
                        return_to_followers_list=lambda *_:(case!='return_refused',{}),log=lambda *_a,**_kw:None)
        exec(compile("def failed_branch():\n"+textwrap.indent(textwrap.dedent(source_code[begin:end]),"    "),str(path),"exec"),scope_vars)
        with patch.object(db,"call_rpc_once",side_effect=deliver),patch.object(db,"_request_json",
                side_effect=lambda *a,**kw:transport(sql,literal,*a,**kw)):
            status=scope_vars["failed_branch"]()
        assert status==(42 if case=="return_refused" else None)
    if case=="success":
        import ast
        import instagram_navigation as navigation
        import ai_comment_premium as premium
        from follow_persistence_intent import MUTATION_INTENT_SCHEMA
        observed=result["post_first_comment"]
        stage_binding=dict(observed["scope"])
        intent=dict(stage_binding,action_type="follow",receipt_schema=MUTATION_INTENT_SCHEMA,
                    action_id=row["action_id"],idempotency_key=row["action_id"])
        precompleted=result["precompleted_like_result"]
        bound_work=premium.post_first_work(stage_binding,intent,observed,precompleted)
        assert bound_work and bound_work["action_id"]==row["action_id"]
        lease=sql("select lease_id from public.auto_restart_device_locks where account_id="+literal(account))
        precompleted["ai_comment_post_first_v1"]=premium.post_first_stage_proof(bound_work,observed,lease)
        # Replay the production post-Follow emitter on the real output of the simulated Like.
        code=Path(navigation.__file__).read_text()
        tree=ast.parse(code)
        emit=next(n for n in ast.walk(tree) if isinstance(n,ast.Expr) and isinstance(n.value,ast.Call)
                  and isinstance(n.value.func,ast.Name) and n.value.func.id=="_persist_verified_stage"
                  and "verified_like_observation" in ast.unparse(n))
        stages=[]
        def journal(stage,payload):
            stages.append(dict(stage=stage,event_at=row["event_at"],payload={**payload,"worker_sha":row["payload"]["worker"],
                               "binding_kind":"mainline","control_id":run,"visual_candidate_id":row["payload"]["visual"]}))
        exec(compile(ast.Module(body=[emit],type_ignores=[]),str(navigation.__file__),"exec"),
             dict(_persist_verified_stage=journal,likes_out=precompleted,ordering_v2_like=precompleted,
                  cand=handle,vcid=row["payload"]["visual"]))
        assert len(stages)==1 and stages[0]["payload"]["ai_comment_post_first_v1"]==precompleted["ai_comment_post_first_v1"]
        args=["mainline",run,row["payload"]["worker"],account,run,request,row["action_id"],row["action_id_hash"],
              handle,source,row["attempt_id"],row["business_session_id"],"false",stages]
        composite=json.loads(sql("select public.persist_follow60_post_follow_v3("+",".join(map(literal,args))+")"))
        assert composite["duplicate_stages"]==["like_verified"] and composite["like_increment"]==0
        assert json.loads(sql("select public.persist_follow60_post_follow_v3("+",".join(map(literal,args))+")"))==composite
        assert sql("select evidence_source"+action_events)=="follow60_mainline_post_follow_v3"
        assert sql("select event_reason"+action_events)=="like_verified"
        assert json.loads(sql("select payload->'ai_comment_post_first_v1'"+action_events))==precompleted["ai_comment_post_first_v1"]
    with patch.object(db,"call_rpc_once",side_effect=deliver), patch.object(db,"_request_json",side_effect=close):
        status="stopped"
        db.update_run_status(run,status,{},{"session_counters":{"likes":0}})
        assert box.flush_verified_likes(account=account)
    if case=="replay":
        # A new request/attempt has its own run; recovery still names the original work.
        from uuid import uuid4
        later_run, later_request = str(uuid4()), str(uuid4())
        sql("insert into public.ig_runs(id,account_id,status) values("+",".join(map(literal,[later_run,account,"running"]))+")")
        sql("update public.account_run_requests set status='completed' where id="+literal(request))
        cols="id,account_id,run_id,root_business_session_id,execution_attempt_no,status,requested_run_type,idempotency_key"
        vals=[later_request,account,later_run,row["payload"]["root"],2,"running","account_session",later_request]
        sql("insert into public.account_run_requests("+cols+") values("+",".join(map(literal,vals))+")")
        assert int(sql("select coalesce(total_like,0) from public.ig_runs where id="+literal(later_run)))==0
        original_day=sql("select (event_at at time zone 'Africa/Johannesburg')::date"+action_events)
        assert original_day==sql("select ("+literal(row["event_at"])+"::timestamptz at time zone 'Africa/Johannesburg')::date")
        for invalid in ({"p_request":later_request},{"p_account":str(uuid4())},{"p_attempt":2},
                        {"p_proof":{**last_args["p_proof"],"root":str(uuid4())}}):
            try: rpc("persist_follow60_verified_like_v1",{**last_args,**invalid})
            except AssertionError: pass
            else: raise AssertionError("cross-scope ACK")
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            a,b=pool.map(lambda _:rpc("persist_follow60_verified_like_v1",last_args),range(2))
        assert a==b
        try: rpc("persist_follow60_verified_like_v1",{**last_args,"p_proof":{**last_args["p_proof"],"post":"3"*64}})
        except AssertionError as exc: assert "duplicate_binding_conflict" in str(exc)
        else: raise AssertionError("accepted conflicting post")
    m=json.loads(sql("select json_build_object('total',total_like,'session',performance_summary#>'{session_counters,likes}','status',status)"+run_where))
    assert m=={"total":baseline+1,"session":baseline+1,"status":status},m
    assert int(sql("select count(*)"+action_events))==1 and int(sql("select posts_liked_count"+profile))==1
    raw=rpc("read_ai_comment_control_center_v1",dict(p_operator=operator,p_client=client,p_account=account,p_company=company,p_limit=50))
    assert [r["state"] for r in raw["receipts"] if r["work_ref"]==work]==["confirmed"]
    assert int(sql("select count(*)"+events+" and event_type in ('follow_verified','follow_verified_persisted_v1')"))==int(case=="success")
    assert not any(g[0]["account_id"]==account for g in box._load_groups(box.DEFAULT_PATH,accounting=True))
    quota=int(sql("select (select count(*) from jsonb_array_elements_text(ai_comment_private.used_wordings(account_id,confirmed_day)) used(value) where value=wording)"
                  " from ai_comment_private.receipt where "+scope+" and state='confirmed' and action_id="+literal(row["action_id"])))
    assert quota==1
    assert int(sql("select count(*)"+events+" and event_type='return_ct_exact'"))==0
    with patch.object(db,"load_run_row",return_value=json.loads(sql("select to_jsonb(r) from public.ig_runs r where id="+literal(run)))):
        runner._reset_session_counters()
        assert runner._restore_verified_like_session(account,run)
        assert runner._SESSION_COUNTERS["likes"]==baseline+1
    return dict(version=version,case=case,run=m,baseline=baseline,like_events=1,profile_likes=1,
                restored_likes=runner._SESSION_COUNTERS["likes"],charged_comment=quota,
                simulated_post_phase_ms=result["timings_ms"]["post_v5_like_back_ms"],
                confirmed_comments=1,successful_follows=int(case=="success"),return_code=42 if case=="return_refused" else None)


def interruption(sql,literal,version,account,run,request,handle,mode,gestures,rpc,socket):
    import subprocess
    import sys
    import post_follow_stage_outbox as box
    from follow_persistence_rpc import deterministic_action_id
    action=deterministic_action_id(account,run,handle)
    pending=[g[0] for g in box._load_groups(box.DEFAULT_PATH,accounting=True) if g[0]["action_id"]==action]
    assert len(pending)==int(mode!="late")
    # Restart Python with the same local journal. The delivery interpreter has only the
    # PostgreSQL socket transport and no device instance or UI action callbacks.
    script="""import json,sys,subprocess
from unittest.mock import patch
import post_follow_stage_outbox as box
def rpc(name,args):
    assert name=='persist_follow60_verified_like_v1'
    def literal(v):
        if isinstance(v,dict): return literal(json.dumps(v))+'::jsonb'
        return "'"+str(v).replace("'","''")+"'"
    stmt="set role service_role;set request.jwt.claim.role='service_role';select public."+name+"("+",".join(k+"=>"+literal(v) for k,v in args.items())+");"
    raw=subprocess.check_output(['/opt/homebrew/opt/postgresql@17/bin/psql','-XqAt','-h',sys.argv[1],'-p','57431','-U','fixture_visit_sender','-d','ai_comment_option_b','-v','ON_ERROR_STOP=1','-c',stmt],text=True)
    return json.loads(raw)
with patch('supabase_client.call_rpc_once',side_effect=rpc):
    assert box.flush_verified_likes(account=sys.argv[2])
"""
    subprocess.run([sys.executable,"-B","-c",script,str(socket),account],cwd=Path(box.__file__).parent,check=True)
    remaining=[g for g in box._load_groups(box.DEFAULT_PATH,accounting=True) if g[0]["action_id"]==action]
    assert not remaining
    count=int(sql("select count(*) from public.ig_interaction_events where event_type='post_like_success' and account_id="
                  +literal(account)+" and run_id="+literal(run)+" and username="+literal(handle)))
    assert count==int(mode!="late")
    state=sql("select coalesce(max(state),'') from ai_comment_private.receipt where account_id="+literal(account)+" and run_id="
              +literal(run)+" and action_id="+literal(action))
    assert state==("possible" if mode=="uncertain" else ""),state
    return dict(version=version,case="interrupt",boundary=mode,like_events=count,comment_state=state or "none",
                simulated_comment_gestures=gestures,independent_recovery_process=True)
