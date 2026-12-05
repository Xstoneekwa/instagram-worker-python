"""Offline Instagram surfaces. No Android transport or provider client is imported."""
from datetime import datetime, timezone
from concurrent.futures import Future
from xml.etree import ElementTree as ET
from types import SimpleNamespace
from unittest import TestCase
from xml.sax.saxutils import quoteattr
from ai_comment_physical import PendingAdmission, execute_on_open_post, read_comments, leave_comments, witness_open_sheet
from ai_comment_premium import stage_key

PKG="com.instagram.android"
ACTOR="test_actor"
TEXT="Le paillage organique protège le sol."


def immediate(operation):
    completed = Future()
    completed.set_result(operation())
    return completed


def hierarchy(version, rows=(), draft="", reply=False):
    def node(text="",rid="",kind="android.widget.TextView",extra=""):
        return f'<node package="{PKG}" class="{kind}" resource-id="{PKG}:id/{rid}" text={quoteattr(text)} {extra}/>'
    content = node("Comments")
    if not rows:
        content += node("No comments yet")
    for row in rows:
        content += "<node>"+node(row["author"],"row_comment_username")+node(row["text"])+"</node>"
    if reply:
        content += node("Replying to test_actor")
    content += node(draft,"editor","android.widget.EditText")
    if draft:
        content += node("Post","layout_comment_thread_post_button",extra='enabled="true" clickable="true"')
    return "<hierarchy>"+(content if version==372 else "<node><node>"+content+"</node></node>")+"</hierarchy>"


class SimulatedPhone:
    """A simulated app owns its own posts. A tap changes its state, never the witness DB."""
    def __init__(self,version):
        self.version=version
        self.post="test_post_1"
        self.actor=ACTOR
        self.sheet=False
        self.keyboard=False
        self.reply=False
        self.draft=""
        self.rows=[]
        self.gestures=0
        self.liked=False
        self.backs=0

    def at_verified_post(self,work):
        return work["post"]==self.post and self.actor==work["actor"] and not self.sheet

    def open_verified_comments(self,work):
        if not self.at_verified_post(work):
            return False
        self.sheet=True
        return True

    def read_sheet(self,work):
        return read_comments(hierarchy(self.version,self.rows,self.draft,self.reply),PKG,self.version,self.actor,self.keyboard)

    def enter_draft(self,text):
        self.draft=text
        self.keyboard=True

    def send_exact_draft(self,work,text,stop):
        if stop() or self.reply or text!=self.draft or not self.sheet or self.post!=work["post"]:
            return False
        self.rows.append({"author":self.actor,"id":self.post+"-comment-"+str(len(self.rows)),
                          "text":self.draft,"published":datetime.now(timezone.utc)})
        self.gestures+=1
        self.draft=""
        return True

    def back(self):
        self.backs+=1
        if self.keyboard:
            self.keyboard=False
        elif self.sheet:
            self.sheet=False

    def read_only_sample(self):
        return dict(package=PKG, version=self.version, actor=self.actor, post=self.post, fresh=True,complete=True,
                    surface="comments" if self.sheet else "post",reply_mode=self.reply, observed=datetime.now(timezone.utc),
                    rows=tuple(dict(row) for row in self.rows))


class FixtureAndroidDevice:
    """Two layouts of a synthetic native app. All observable state belongs to the app."""
    def __init__(self, phone, author, caption):
        self.phone=phone
        self.author=author
        self.caption=caption
        self.before_frame=lambda:None
        self.parent_surface="post"

    def app_current(self):
        return {"package":PKG}

    def shell(self, command):
        assert command=="dumpsys input_method"
        return SimpleNamespace(exit_code=0,output="mInputShown="+str(self.phone.keyboard).lower())

    def dump_hierarchy(self, compressed=False):
        self.before_frame()
        phone=self.phone
        root=ET.Element("hierarchy")
        def add(parent, rid="", text="", **attrs):
            return ET.SubElement(parent,"node",{"package":PKG,"resource-id":PKG+":id/"+rid,"text":text,**attrs})
        if phone.version==372:
            media=footer=header=add(root,"row_feed_media_group")
        else:
            feed=add(root,"list")
            header=add(add(feed),"row_feed_profile_header")
            media=add(feed)
            footer=add(feed)
        add(header,"row_feed_photo_profile_name",self.author)
        add(media,"zoomable_view_container",**{"content-desc":"https://www.instagram.com/"+phone.post+"/"})
        add(footer,"row_feed_caption",self.caption)
        add(footer,"row_feed_button_like",enabled="true",selected=str(phone.liked).lower(),
            **{"content-desc":"Unlike" if phone.liked else "Like"})
        add(footer,"row_feed_button_comment",clickable="true",enabled="true",
            **{"content-desc":str(len(phone.rows))+" comments"})
        if phone.sheet:
            sheet=add(root)
            add(sheet,text="Comments")
            if not phone.rows:
                add(sheet,text="No comments yet")
            for index,item in enumerate(phone.rows):
                row=add(sheet)
                add(row,"row_comment_username",item["author"])
                add(row,"row_comment_textview_comment",item["text"])
                # Positive fixture exposes a native timestamp and independent row URI.
                add(row,"row_comment_timestamp",item["published"].isoformat(),**{
                    "content-desc":"https://www.instagram.com/"+phone.post+"/c/"+str(index+1)+"/"})
            if phone.reply:
                add(sheet,text="Replying to another account")
            add(sheet,"editor",phone.draft,**{"class":"android.widget.EditText","enabled":"true"})
            if phone.draft:
                add(sheet,"layout_comment_thread_post_button",clickable="true",enabled="true")
        return ET.tostring(root,encoding="unicode")

    def __call__(self, **sel):
        assert sel.pop("packageName")==PKG
        attrs={"resourceId":"resource-id","className":"class"}
        nodes=[node for node in ET.fromstring(self.dump_hierarchy()).iter("node")
               if all(node.get(attrs.get(key,key))==(str(v).lower() if type(v) is bool else v)
                      for key,v in sel.items())]
        def click():
            assert len(nodes)==1
            rid=sel["resourceId"].split(":id/")[1]
            if rid=="row_feed_button_comment":
                assert not self.phone.sheet
                self.phone.sheet=True
            elif rid=="layout_comment_thread_post_button":
                assert self.phone.send_exact_draft({"post":self.phone.post},self.phone.draft,lambda:False)
            else:
                raise AssertionError(rid)
        return SimpleNamespace(count=len(nodes),click=click,set_text=self.phone.enter_draft)

    def press(self, key):
        assert key=="back"
        if self.phone.sheet:
            self.phone.back()
        elif self.parent_surface=="post":
            self.parent_surface="candidate"
        elif self.parent_surface=="candidate":
            self.parent_surface="followers"
        else:
            raise AssertionError("Unexpected Back after Return CT")


class PhysicalTest(TestCase):
    def test_relative_observation_remains_diagnostic(self):
        from datetime import timedelta
        from ai_comment_witness import observed_change
        scope=dict(actor=ACTOR,package=PKG,version=446,post="test-post",run="test-run",lease="test-lease",visit="test-visit",text=TEXT)
        possible=datetime(2026,12,5,12,tzinfo=timezone.utc)
        initial=dict(scope,fresh=True,complete=True,surface="comments",reply_mode=False,rows=(),observed=possible-timedelta(seconds=2))
        own=dict(id="test:native-comment",author=ACTOR,text=TEXT)
        final=dict(initial,rows=(own,),observed=possible+timedelta(seconds=1))
        def classify(a=initial,b=final,exclusive=True,time=possible):
            return observed_change(a,b,scope,time,exclusive_continuity=exclusive)
        self.assertEqual(classify(),"observed_change_pending_owner")
        self.assertEqual(classify(exclusive=False),"possible")
        for altered in (dict(final,post="other"),dict(final,lease="other"),dict(final,fresh=False),
                        dict(final,rows=(own,own)),dict(final,complete=False),dict(final,reply_mode=True),
                        dict(final,rows=({**own,"id":""},)),dict(final,rows=({**own,"text":"old"},))):
            self.assertEqual(classify(b=altered),"possible")
        self.assertEqual(classify(a=dict(initial,rows=(own,))),"possible")
        midnight=datetime(2026,12,5,22,tzinfo=timezone.utc)
        self.assertEqual(classify(b=dict(final,observed=midnight),time=midnight-timedelta(seconds=1)),"possible")

    def test_native_like_reader_rejects_crossed_and_ambiguous_surfaces(self):
        from ai_comment_witness import native_like
        for version in (372,446):
            phone=SimulatedPhone(version)
            phone.post="p/fixture"
            d=FixtureAndroidDevice(phone,"cand","Le sol du jardin")
            for liked in (False,True):
                phone.liked=liked
                xml=d.dump_hierarchy()
                self.assertEqual(native_like(xml,PKG,"cand"),("p/fixture",liked))
                self.assertIsNone(native_like(xml,PKG,"neighbour"))
                self.assertIsNone(native_like(xml.replace("row_feed_button_like","foreign"),PKG,"cand"))
                self.assertIsNone(native_like(xml.replace('enabled="true"','enabled="false"'),PKG,"cand"))
            phone.sheet=True
            self.assertIsNone(native_like(d.dump_hierarchy(),PKG,"cand"))

    def test_manual_surface_variants_remain_distinct(self):
        for version in (372,446):
            with self.subTest(version=version):
                def read(**kw):
                    return read_comments(hierarchy(version,**kw),PKG,version,ACTOR,False)
                self.assertEqual(read().kind,"empty")
                own = [{"author":ACTOR,"text":"nice"}]
                third = [{"author":"other","text":"nice"}]
                self.assertEqual(read(rows=own).kind,"populated")
                self.assertTrue(read(rows=own).own_comment)
                self.assertFalse(read(rows=third).own_comment)
                self.assertEqual(read(reply=True,draft="@other ").kind,"reply")
                self.assertTrue(read(draft="test").can_send)
                self.assertEqual(read_comments(hierarchy(version),"other.package",version,ACTOR,True).kind,"unknown")
                self.assertEqual(read_comments(hierarchy(version),PKG,0,ACTOR,True).kind,"unknown")

    def test_uncertain_result_suspends_parent_without_retry(self):
        phone=SimulatedPhone(446)
        work={"post":phone.post,"actor":ACTOR}
        tokens=[]
        def reserve(*args):
            if tokens:
                return None
            tokens.append("token")
            return tokens[0]
        authority=SimpleNamespace(work=work,permitted=lambda w:True,reserve=reserve,baseline_ready=lambda *a:True,
                                  mark_possible=lambda *a:True,independently_confirmed=lambda *a:False)
        admission = PendingAdmission(authority, True, immediate)
        self.assertEqual(execute_on_open_post(phone,admission,work,TEXT,lambda:False),"hold_possible")
        self.assertEqual((phone.gestures,phone.backs),(1,0))
        self.assertFalse(phone.at_verified_post(work))

    def test_reply_or_preexisting_comment_releases_reservation_without_arming(self):
        for own,reply in ((True,False),(False,True)):
            phone=SimulatedPhone(372)
            phone.rows=[dict(author=ACTOR if own else "other",text="prior")]
            phone.reply=reply
            work=dict(post=phone.post,actor=ACTOR)
            released=[]
            authority=SimpleNamespace(work=work,permitted=lambda w:True,reserve=lambda *a:"reserved",
                                      release_unsent=lambda token,w:released.append(token))
            auth=PendingAdmission(authority,True,immediate)
            self.assertIn(execute_on_open_post(phone,auth,work,TEXT,lambda:False),("skip_existing_comment","skip_composer"))
            self.assertTrue(phone.at_verified_post(work))
            self.assertEqual(phone.gestures,0)
            self.assertEqual(released,["reserved"])

    def test_late_reservation_only_releases_and_cannot_send(self):
        phone=SimulatedPhone(446)
        work=dict(post=phone.post,actor=ACTOR)
        reservation=Future()
        released=[]
        authority=SimpleNamespace(work=work,release_unsent=lambda token,w:released.append(token))
        queued=[]
        def submit(task):
            queued.append(task)
            return reservation if len(queued)==1 else immediate(task)
        admission=PendingAdmission(authority,True,submit)
        self.assertEqual(execute_on_open_post(phone,admission,work,TEXT,lambda:False),"skip_reservation")
        self.assertTrue(phone.at_verified_post(work))
        phone.post="next post"
        reservation.set_result("late token")
        self.assertEqual((released,phone.gestures),(["late token"],0))

    def test_late_possible_cannot_dispatch_a_gesture(self):
        phone=SimulatedPhone(372)
        work=dict(post=phone.post,actor=ACTOR)
        possible=Future()
        admission=SimpleNamespace(enabled_for=lambda w:True,start_reserve=lambda *a:immediate(lambda:"reserved"),
                                  start_possible=lambda *a:possible)
        self.assertEqual(execute_on_open_post(phone,admission,work,TEXT,lambda:False),"hold_possible")
        possible.set_result(True)
        self.assertEqual((phone.gestures,phone.backs),(0,0))

    def test_stop_before_admission_and_after_possible(self):
        for version in (372,446):
            phone=SimulatedPhone(version)
            work=dict(post=phone.post,actor=ACTOR)
            stopped=[True]
            possible=[]
            def arm(*args):
                possible.append(True)
                stopped[0]=True
                return immediate(lambda:True)
            admission=SimpleNamespace(enabled_for=lambda w:True,start_reserve=lambda *args:immediate(lambda:"token"),
                                      start_possible=arm)
            self.assertEqual(execute_on_open_post(phone,admission,work,TEXT,lambda:stopped[0]),"skip_closed")
            self.assertFalse(possible)
            stopped[0]=False
            self.assertEqual(execute_on_open_post(phone,admission,work,TEXT,lambda:stopped[0]),"hold_possible")
            self.assertEqual((phone.gestures,phone.backs),(0,0))
            self.assertFalse(phone.draft)

    def test_independent_reader_refuses_ambiguous_or_mismatched_evidence(self):
        phone=SimulatedPhone(446)
        work=dict(post=phone.post,actor=ACTOR,package=PKG,version=446,text=TEXT,account="a",run="r",event="e",stage=stage_key("work"))
        phone.sheet=True
        recorded=[]
        port=SimpleNamespace(read_current=phone.read_only_sample,record=lambda proof:recorded.append(proof) is None)
        self.assertTrue(witness_open_sheet(port,work,token="t",after=False))
        for changes in (dict(fresh=False),dict(complete=False),dict(reply_mode=True),dict(actor="other"),dict(post="other")):
            port.read_current=lambda:dict(phone.read_only_sample(),**changes)
            self.assertFalse(witness_open_sheet(port,work,token="t",after=False))
        port.read_current=phone.read_only_sample
        self.assertFalse(witness_open_sheet(port,work,token="t",after=True))
        phone.rows=[dict(author=ACTOR,text=TEXT,id="",published="1s")]
        self.assertFalse(witness_open_sheet(port,work,token="t",after=True))
        self.assertEqual(len(recorded),1)

    def test_return_must_prove_original_post(self):
        phone=SimulatedPhone(446)
        phone.sheet=True
        self.assertFalse(leave_comments(phone,dict(post="foreign",actor=ACTOR),lambda:False))
        self.assertFalse(leave_comments(phone,dict(post=phone.post,actor=ACTOR),lambda:True))
