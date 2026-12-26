import unittest
from fleet_runtime_barrier import FleetBlocked, FleetRuntimeBarrier, follow_allowance


class FollowCapTests(unittest.TestCase):
    def setUp(self):
        self.saved = []
        self.b = FleetRuntimeBarrier('tenant', 'account', self.saved.append)
        self.b.register_owner('runner')

    def cap(self, value=60):
        self.b.apply('cap', expected_revision=0, operation='cap', cap=value, package_max=120)

    def boundary(self, **kw):
        return self.b.safe_follow_boundary('runner', self.b.snapshot()['revision'],
            normal_cap=120, canonical_consumed=52, **kw)

    def test_normal_cap(self): self.assertEqual(follow_allowance(120, None, 52), (120, 68))
    def test_manual_preserved(self): self.assertEqual(follow_allowance(20, 60, 3), (20, 17))
    def test_lower_cap(self): self.assertEqual(follow_allowance(120, 60, 52), (60, 8))
    def test_below_consumed(self): self.assertEqual(follow_allowance(120, 60, 65), (60, 0))
    def test_zero_is_real(self): self.assertEqual(follow_allowance(120, 0, 0), (0, 0))
    def test_invalid_counter(self):
        with self.assertRaises(FleetBlocked): follow_allowance(120, 60, None)
    def test_boolean_cap_refused(self):
        with self.assertRaises(FleetBlocked): follow_allowance(120, True, 0)
    def test_above_package_refused(self):
        with self.assertRaises(FleetBlocked): self.cap(121)
    def test_composite_not_interrupted(self):
        self.cap()
        with self.assertRaises(FleetBlocked): self.boundary(composite_reconciled=False)
        self.assertEqual(self.b.snapshot()['cap_state'], 'CAP_REQUESTED')
    def test_safe_boundary_ack(self):
        self.cap(); self.assertEqual(self.boundary(composite_reconciled=True), (60, 8))
        self.assertEqual(self.b.snapshot()['cap_state'], 'CAP_ACTIVE')
    def test_wrong_boundary(self):
        self.cap()
        with self.assertRaises(FleetBlocked): self.boundary(composite_reconciled=True, boundary='mid_follow')
    def test_clear_restores_normal(self):
        self.cap(); self.b.apply('clear', expected_revision=1, operation='clear_cap')
        self.assertEqual(self.boundary(composite_reconciled=True), (120, 68))
    def test_all_owners_must_ack(self):
        self.b.register_owner('second'); self.cap(); self.boundary(composite_reconciled=True)
        self.assertEqual(self.b.snapshot()['cap_state'], 'CAP_REQUESTED')
    def test_no_policy_boundary_no_persistence(self):
        count = len(self.saved); self.boundary(composite_reconciled=True)
        self.assertEqual(len(self.saved), count)



class RunnerBoundaryTransportTests(unittest.TestCase):
    def setUp(self):
        from fleet_runtime_barrier import FleetRunnerBoundary
        self.frame = dict(schema='FLEET_RUNTIME_LOCAL_V1', account_id='account',
                          request_id='request', owner_boot_id='boot', business_day='2026-09-06',
                          revision=1, canonical_follows_before_run=0,
                          normal_effective_day_cap=120, emergency_cap=60)
        self.acks = []
        self.adapter = FleetRunnerBoundary(account_id='account', request_id='request',
            owner_boot_id='boot', read_local=lambda: dict(self.frame), write_ack=self.acks.append)

    def consume(self, count=52, **kwargs):
        return self.adapter.consume(session_follows=count, business_day='2026-09-06',
                                    composite_reconciled=kwargs.pop('reconciled', True), **kwargs)

    def test_52_of_60(self): self.assertEqual(self.consume()['remaining'], 8)
    def test_65_of_60(self): self.assertEqual(self.consume(65)['remaining'], 0)
    def test_manual_20(self):
        self.frame['normal_effective_day_cap'] = 20
        self.assertEqual(self.consume(10)['effective_day_cap'], 20)
    def test_warmup_20(self):
        self.frame['normal_effective_day_cap'] = 20
        self.assertEqual(self.consume(10)['remaining'], 10)
    def test_clear_restores_normal(self):
        self.consume(); self.frame.update(revision=2, emergency_cap=None)
        self.assertEqual(self.consume()['remaining'], 68)
    def test_composite_does_not_ack(self):
        with self.assertRaises(FleetBlocked): self.consume(reconciled=False)
        self.assertEqual(self.acks, [])
        self.frame.update(revision=2, emergency_cap=55)
        self.assertEqual(self.consume()['remaining'], 3)
        self.assertEqual(self.acks[-1]['revision'], 2)
    def test_stale_boot(self):
        self.frame['owner_boot_id'] = 'previous-boot'
        with self.assertRaises(FleetBlocked): self.consume()
        self.assertEqual(self.acks, [])
    def test_cross_account(self):
        self.frame['account_id'] = 'other'
        with self.assertRaises(FleetBlocked): self.consume()
    def test_stale_revision(self):
        self.consume(); self.frame['revision'] = 0
        with self.assertRaises(FleetBlocked): self.consume()
    def test_same_revision_conflict(self):
        self.consume(); self.frame['emergency_cap'] = 70
        with self.assertRaises(FleetBlocked): self.consume()
    def test_rollover_requires_canonical_refresh(self):
        self.frame['business_day'] = '2026-09-05'
        with self.assertRaises(FleetBlocked): self.consume()
    def test_partial_counters_fail_closed(self):
        del self.frame['canonical_follows_before_run']
        with self.assertRaises(FleetBlocked): self.consume()
    def test_ack_once_per_policy_revision(self):
        self.consume(52); self.consume(53)
        self.assertEqual(len(self.acks), 1)
    def test_failed_ack_is_not_certified(self):
        def fail(value): raise OSError('local ACK failure')
        self.adapter.write_ack = fail
        with self.assertRaises(OSError): self.consume()
        self.assertEqual(self.adapter.acked_revision, -1)
        self.adapter.write_ack = self.acks.append
        self.consume(); self.assertEqual(len(self.acks), 1)



class X05BoundaryTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import supabase_client as api
        self.api = api
        self.ident = SimpleNamespace(worker_sha="a"*40,release_head="a"*40,
            request_id="q",run_id="r",attempt_id=1,runtime_root_ok=True)
        day = api.sast_business_day_window()[0]
        self.obs = dict(account_id="a",tenant_id="client",epoch="epoch",postmaster="boot",
                        business_day=day,day_cap=50,session_cap=25,verified=1,fleet=None)
        self.proof = dict(schema="X05_REOPEN_V1",worker_sha=self.ident.worker_sha,
            registry_sha256="b"*64,observation=self.obs,previous_day_cap=20,
            previous_session_cap=8,previous_remaining=19)
        self.calls = []
        def send(method,name,**kw):
            self.assertEqual((method,name,kw["max_retries"]),("POST","rpc/x05_follow_boundary_v1",0))
            v=kw["body"]["p_input"]
            self.calls.append(v)
            return dict(v,ok=True,epoch=self.obs["epoch"],business_day=day)
        def replace(name,**kw):
            control=patch.object(api,name,**kw)
            self.addCleanup(control.stop)
            return control.start()
        replace("log")
        self.cycle_reader = api._x05_cycle_witness
        self.witness=replace("_x05_cycle_witness",return_value=self.proof)
        self.fleet=replace("fleet_follow_boundary_local_v1",return_value=None)
        self.rpc=replace("_request_json",side_effect=send)

    def check(self,**extra):
        values=dict(identity=self.ident,account_id="a",request_id="q",run_id="r",
                    spent=1,session_spent=3,remaining=100)
        return self.api.x05_follow_boundary(**dict(values,**extra))

    def test_both_boundaries_with_and_without_local_fleet(self):
        for fleet in [None,dict(revision=7,remaining=2)]:
            self.obs["fleet"]=None if fleet is None else dict(revision=7)
            self.fleet.return_value=fleet
            entry=self.check()
            self.assertTrue(entry)
            self.assertTrue(self.check(admitted=entry,recipient="target"))
            self.assertEqual(self.calls[-1]["remaining"],2 if fleet else 5)
            self.assertNotEqual(self.calls[-2]["nonce"],self.calls[-1]["nonce"])

    def test_no_bootstrap_from_missing_or_stale_state(self):
        for k,v in [("tenant_id",None),("account_id","B"),("epoch",""),("postmaster",None),
                    ("business_day","2000-01-01"),("verified",2),("session_cap",None),("day_cap",True)]:
            self.witness.return_value=dict(self.proof,observation=dict(self.obs,**{k:v}))
            self.assertIsNone(self.check())
        self.witness.side_effect=FileNotFoundError()
        self.assertIsNone(self.check())
        self.rpc.assert_not_called()

    def test_cycle_reader_binds_sql_proof_to_current_execution_and_registry(self):
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import follow60_external_deployment_lock_v2 as seal
        import json
        import phonefarm_runtime_control as runtime

        with TemporaryDirectory() as directory:
            registry = Path(directory) / "registry.json"
            registry.write_text(json.dumps({"components": {"worker": {"production": {"sha": self.ident.worker_sha}}}}))
            digest = sha256(registry.read_bytes()).hexdigest()
            binding = dict(account_id="a", request_id="q", run_id="r", attempt_id=1,
                           worker_sha=self.ident.worker_sha, registry_sha256=digest)
            proof = dict(self.proof, authority="X05_CYCLE_POLICY_V1", policy_sha256="e"*64, registry_sha256=digest)
            with patch.object(runtime,"DEFAULT_CANONICAL_REGISTRY",registry), patch.object(seal,"_storage"), \
                 patch.object(self.api,"_x05_cycle_witness",new=self.cycle_reader), \
                 patch.object(self.api,"_request_json") as rpc:
                rpc.return_value = dict(binding,witness=proof)
                self.assertEqual(self.api._x05_cycle_witness("a","q","r",1,self.ident.worker_sha),proof)
                rpc.assert_called_once_with("POST","rpc/x05_cycle_witness_v1",body={"p_input":binding},
                                            max_retries=0,request_timeout=3.0)
                for key,value in (("account_id","other"),("request_id","other"),("run_id","other"),
                                  ("attempt_id",True),("registry_sha256","9"*64)):
                    rpc.return_value = dict(binding,witness=proof)
                    rpc.return_value[key] = value
                    with self.assertRaises(ValueError):
                        self.api._x05_cycle_witness("a","q","r",1,self.ident.worker_sha)
                for key,value in (("authority","X05_REOPEN_BATCH_V1"),("policy_sha256",""),
                                  ("worker_sha","9"*40),("registry_sha256","9"*64)):
                    rpc.return_value = dict(binding,witness=dict(proof,**{key:value}))
                    with self.assertRaises(ValueError):
                        self.api._x05_cycle_witness("a","q","r",1,self.ident.worker_sha)

    def test_no_tap_with_changed_proof_or_lease(self):
        entry=self.check()
        self.assertTrue(entry)
        self.witness.return_value=dict(self.proof,observation=dict(self.obs,epoch="successor"))
        self.assertIsNone(self.check(recipient="target",admitted=entry))
        self.assertIsNone(self.check(recipient="target"))
        self.witness.return_value=self.proof
        for name in (None, "", 1, "   "):
            self.assertIsNone(self.check(recipient=name,admitted=entry))
        self.ident.attempt_id=2
        self.assertIsNone(self.check(recipient="target",admitted=entry))
        self.assertEqual(len(self.calls),1)

    def test_rpc_loss_mismatch_and_rotation_after_claim(self):
        entry=self.check()
        self.witness.side_effect=[self.proof,dict(self.proof,previous_remaining=18)]
        self.assertIsNone(self.check(recipient="target",admitted=entry))
        self.witness.side_effect=None
        for result in [TimeoutError(),{},dict(ok=True,remaining=5),self.calls[-1]]:
            self.rpc.side_effect=[result]
            self.assertIsNone(self.check(recipient="target",admitted=entry))
        self.assertEqual(self.rpc.call_count,6)

    def test_ambiguous_and_fleet_hold(self):
        for change in [dict(remaining=0),dict(session_spent=8),dict(spent=20),dict(spent=None),
                       dict(request_id="old"),dict(run_id="old"),dict(session_spent=False)]:
            self.assertIsNone(self.check(**change))
        self.obs["fleet"]={"revision":9}
        for override in [None,dict(revision=8,remaining=40),dict(revision=9,remaining=0)]:
            self.fleet.return_value=override
            self.assertIsNone(self.check())
        self.rpc.assert_not_called()

    def test_no_unprotected_managed_dispatch_site(self):
        from pathlib import Path
        import ast
        tree=ast.parse((Path(__file__).resolve().parents[1]/"runner.py").read_bytes())
        calls=[node for node in ast.walk(tree) if isinstance(node,ast.Call) and
               getattr(node.func,"id","")=="perform_follow_safe"]
        self.assertEqual(len(calls),2)
        for call in calls:
            self.assertTrue(any(k.arg=="prepare_before_follow_tap" for k in call.keywords))



class X05MandateTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime, timezone
        import supabase_client as api

        self.api = api
        self.now = datetime(2026, 12, 26, 10, tzinfo=timezone.utc)
        self.account = "00000000-0000-0000-0000-000000000010"
        self.tenant = "00000000-0000-0000-0000-000000000020"
        self.day = "2026-12-26"
        self.mandate = {
            "schema":"X05_REOPEN_BATCH_V1", "operation":"REOPEN_HISTORIC_FOLLOW", "nonce":"1"*32,
            "issued_at":"2026-12-26T00:00:00+00:00", "expires_at":"2026-12-27T00:00:00+00:00",
            "worker_sha":"a"*40, "registry_sha256":"b"*64, "project":"project",
            "catalogue_sha256":"c"*64, "eligible_sha256":"d"*64, "plan_sha256":"e"*64,
        }
        self.historic = dict(tenant_id=self.tenant, entitlement_sha256="e"*64,
            history_sha256="f"*64, valid_until="2026-12-26T20:00:00+00:00",
            previous_day_cap=25, previous_session_cap=8, previous_remaining=23, verified=2)
        self.index = {self.account:{self.day:self.historic}}
        self.obs = dict(account_id=self.account, tenant_id=self.tenant, epoch="g", postmaster="pg",
                        business_day=self.day, day_cap=40, session_cap=15, verified=5, fleet=None)

    def test_mandate_only_covers_matching_worker_and_registry(self):
        verify = self.api._x05_mandate_authority
        verify(self.mandate,worker="a"*40,registry="b"*64,now=self.now)
        for changed in (dict(registry="c"*64),dict(worker="c"*40)):
            args = dict(worker="a"*40,registry="b"*64,now=self.now) | changed
            with self.assertRaises(ValueError):
                verify(self.mandate,**args)

    def test_historical_credit_debits_survive_resume(self):
        witness = self.api._x05_bound_witness(self.mandate,self.index,self.account,self.obs,self.now)
        self.assertEqual(witness["schema"],"X05_REOPEN_V1")
        self.assertEqual([witness[k] for k in ("previous_day_cap","previous_session_cap","previous_remaining")],
                         [25,8,20])
        reduced = self.api._x05_bound_witness(self.mandate,self.index,self.account,
                                               self.obs | {"day_cap":12},self.now)
        self.assertEqual(reduced["previous_remaining"],7)

    def test_tenant_day_consumption_and_expiration_refuse(self):
        from datetime import timedelta
        for values in ({"tenant_id":"elsewhere"},{"business_day":"2026-12-25"},{"verified":1},
                       {"session_cap":False},{"day_cap":5}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.api._x05_bound_witness(self.mandate,self.index,self.account,self.obs | values,self.now)
        with self.assertRaises(ValueError):
            self.api._x05_bound_witness(self.mandate,self.index,self.account,self.obs,self.now+timedelta(hours=10))
        with self.assertRaises(KeyError):
            self.api._x05_bound_witness(self.mandate,{},self.account,self.obs,self.now)

    def test_duplicate_entries_and_non_objects_refuse(self):
        for invalid in (b'{"tenant":1,"tenant":2}',b'[]'):
            with self.assertRaises(ValueError):
                self.api._x05_decode(invalid)


    def test_detached_mandate_and_tampered_index(self):
        from hashlib import sha256
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        with TemporaryDirectory() as directory:
            root = Path(directory)
            key, document, sidecar, indexed = [root / name for name in ("key","mandate","sig","index")]
            private = Ed25519PrivateKey.generate()
            key.write_bytes(private.public_key().public_bytes(Encoding.PEM,PublicFormat.SubjectPublicKeyInfo))
            indexed.write_text(json.dumps(self.index))
            self.mandate["eligible_sha256"] = sha256(indexed.read_bytes()).hexdigest()
            document.write_text(json.dumps(self.mandate))
            sidecar.write_bytes(private.sign(document.read_bytes()))
            inputs = (document,sidecar,indexed,key)
            with patch.object(self.api,"_x05_protected_bytes",side_effect=lambda path,trusted:path.read_bytes()):
                def read():
                    identities = tuple(self.api._x05_file_identity(p.lstat()) for p in inputs)
                    return self.api._x05_read_authority(
                        *inputs,sha256(document.read_bytes()).hexdigest(),identities)
                self.assertEqual(read(),(self.mandate,self.index))
                indexed.write_text("{}")
                with self.assertRaisesRegex(ValueError,"x05_mandate_changed"):
                    read()
                indexed.write_text(json.dumps(self.index))
                sidecar.write_bytes(b"F"*64)
                with self.assertRaisesRegex(ValueError,"x05_unsigned_mandate"):
                    read()


if __name__ == '__main__': unittest.main()
