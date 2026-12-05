"""Interpret an open comments surface and guard a single publication attempt.

No device, credential, or transport is opened on import. The navigation caller owns
the open post. The observer's database connection must never be passed to the sender.
"""
from __future__ import annotations

from dataclasses import dataclass
import xml.etree.ElementTree as ET
import re
import threading
from concurrent.futures import Future


@dataclass(frozen=True)
class Surface:
    kind: str = "unknown"
    editor: str = ""
    keyboard: bool | None = None
    own_comment: bool = False
    can_send: bool = False


def read_comments(xml, package, version, actor, keyboard, *, row_nodes=None):
    """Read one native hierarchy. Unknown IME and unrecognised layouts fail closed."""
    if (version not in (372, 446) or not isinstance(package,str) or not package or not isinstance(actor,str) or not actor or not isinstance(xml, str)
            or not 0 < len(xml) <= 128000 or "<!" in xml):
        return Surface()
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError):
        return Surface()
    nodes = []
    parents = {}
    pending=[root]
    while pending:
        node=pending.pop()
        if node.get("visible-to-user")=="false" or node.get("package",package)!=package:
            continue
        nodes.append(node)
        for child in node:
            parents[child]=node
            pending.append(child)
    def ids(node):
        rid = node.get("resource-id", "")
        return rid[len(package)+4:] if rid.startswith(package+":id/") else ""
    titles=[n for n in nodes if n.get("package")==package and
            any(t.casefold().strip() in {"comments","commentaires"} for t in (n.get("text",""),n.get("content-desc","")))]
    editors = [n for n in nodes if n.get("package")==package and n.get("class")=="android.widget.EditText"]
    if len(titles)!=1 or len(editors)!=1:
        return Surface()
    editor = editors[0]
    container=titles[0]
    ancestry=set()
    node=editor
    while node is not None:
        ancestry.add(node)
        node=parents.get(node)
    while container not in ancestry:
        container=parents.get(container)
        if container is None:
            return Surface()
    group=set(container.iter())
    nodes=[n for n in nodes if n in group]
    if any(ids(n) in {"row_feed_profile_header","row_feed_media_group","zoomable_view_container"} for n in nodes):
        return Surface()
    labels={value.casefold().strip() for n in nodes for value in (n.get("text",""),n.get("content-desc","")) if value}
    text = editor.get("text","")
    if text in {editor.get("hint"),"Add a comment…","Add a comment...","Start the conversation...","What do you think of this?"}:
        text = ""
    rows = [n for n in nodes if ids(n) == "row_comment_username"]
    if row_nodes is not None:
        visible=set(nodes)
        for username in rows:
            parent=parents.get(username)
            if parent is not None:
                row_nodes.append((username,[child for child in parent.iter() if child in visible]))
    own = any(n.get("text","").lstrip("@").casefold()==actor.lstrip("@").casefold() for n in rows)
    empty = bool(labels.intersection({"no comments yet","aucun commentaire pour le moment"}))
    if any(label.startswith(("replying to ", "en réponse à ","répondre à ")) for label in labels):
        kind = "reply"
    elif empty and not rows:
        kind = "empty"
    elif rows and not empty:
        kind = "populated"
    else:
        kind = "unknown"
    sends = [n for n in nodes if ids(n)=="layout_comment_thread_post_button" and n.get("enabled")=="true"
             and n.get("clickable")=="true"]
    return Surface(kind, text, keyboard if type(keyboard) is bool else None, own, len(sends)==1)


def leave_comments(ui, post, stopped):
    """Reobserve after each transition and accept only the original verified post."""
    for _ in range(3):
        if stopped():
            return False
        if ui.at_verified_post(post):
            return True
        state = ui.read_sheet(post)
        if state.kind not in {"empty","populated","reply"} or state.keyboard is None:
            return False
        if stopped():
            return False
        ui.back()
        if not state.keyboard and not ui.at_verified_post(post):
            return False
    return not stopped() and ui.at_verified_post(post)


def execute_on_open_post(ui, admission, work, text, stopped):
    """Consume asynchronous admission replies only when ready while the original post is open.

    Each database operation runs off the navigation thread. If the projection or a
    commit is late, the caller never waits for it or sends on a later visit.
    """
    if stopped() or not text or not admission.enabled_for(work) or not ui.at_verified_post(work):
        return "skip_closed"
    token = None
    possible_requested = False
    def leave(reason):
        return reason if leave_comments(ui, work, stopped) else "hold_surface"
    reservation = admission.start_reserve(work, text)
    if reservation is None:
        return "skip_reservation"
    try:
        if not ui.open_verified_comments(work):
            return "hold_surface"
        state = ui.read_sheet(work)
        if state.own_comment:
            return leave("skip_existing_comment")
        if state.kind not in {"empty","populated"} or state.editor or state.keyboard is None or stopped():
            return leave("skip_composer")
        if not reservation.done() or not (token := reservation.result()):
            return leave("skip_reservation")
        possible = admission.start_possible(token, work)
        if possible is None:
            return leave("skip_witness")
        possible_requested = True
        if stopped():
            return "hold_possible"
        ui.enter_draft(text)
        state = ui.read_sheet(work)
        if possible.done() and possible.result() is False and not stopped():
            # A definitive refusal occurred before any send. Discard only our own draft.
            if state.editor and (state.editor!=text or not ui.clear_draft(work,text)):
                return "hold_surface"
            return leave("skip_witness")
        if (stopped() or state.own_comment or state.kind not in {"empty","populated"} or state.keyboard is None or state.editor != text
                or not state.can_send or not possible.done() or possible.result() is not True):
            return "hold_possible"
        if not ui.send_exact_draft(work, text, stopped):
            return "hold_possible"
        confirmed = admission.start_confirmation(token, work)
        # Reread the live surface after the gesture. It may change to reply, close,
        # switch account or leave the post; none of those proves the publication.
        state = ui.read_sheet(work)
        if (stopped() or state.kind not in {"empty","populated"} or not state.own_comment
                or confirmed is None or not confirmed.done() or confirmed.result() is not True):
            return "hold_possible"
        return leave("confirmed")
    except Exception:
        return "hold_possible" if possible_requested else "hold_surface"
    finally:
        if not possible_requested:
            admission.cancel_unsent(reservation, work)



def witness_open_sheet(port, expected, *, token, after):
    """Called by the independent reader, with read-only native access and its own credential.

    read_current() independently resolves the foreground account, post, publication IDs,
    text and timestamps. No gesture response or supplied 'success' flag is accepted.
    """
    from hashlib import sha256
    from datetime import datetime

    sample = port.read_current()
    if (not sample or sample.get("package") != expected["package"]
            or sample.get("version") != expected["version"] or expected["version"] not in (372, 446)
            or sample.get("actor") != expected["actor"] or sample.get("post") != expected["post"]
            or not expected["post"] or sample.get("surface") != "comments"
            or sample.get("reply_mode") is not False or sample.get("fresh") is not True
            or not isinstance(sample.get("observed"), datetime) or sample["observed"].tzinfo is None
            or not isinstance(sample.get("rows"), tuple)):
        return False
    own = [row for row in sample["rows"] if row.get("author")==expected["actor"]]
    digest = lambda value: sha256(value.encode("utf-8")).hexdigest()
    proof = {"p_token":token, "p_account":expected["account"], "p_run":expected["run"],
             "p_like":expected["event"], "p_stage":expected["stage"], "p_author":sample["actor"], "p_version":sample["version"],
             "p_post":digest(sample["package"]+"|"+sample["post"]), "p_observed":sample["observed"].isoformat(),
             "p_result":None,"p_body_hash":None,"p_published":None}
    if after:
        hits = [row for row in own if row.get("text")==expected["text"]]
        if len(hits)!=1:
            return False
        row = hits[0]
        when = row.get("published")
        if not isinstance(when,datetime) or when.tzinfo is None or when>sample["observed"]:
            return False
        from datetime import timezone
        # An independent native timestamp, exact actor and body on the bound post also
        # identify the witnessed change within this visit. No persistent IG identifier is required.
        observation_id=row.get("id") or "|".join((sample["post"],sample["actor"],
            when.astimezone(timezone.utc).isoformat(),digest(row["text"])))
        proof.update(p_published=when.isoformat(), p_result=digest(sample["package"]+"|"+observation_id),
                     p_body_hash=digest(row["text"]))
    elif own or sample.get("complete") is not True:
        return False
    return port.record(proof) is True


class AttemptAuthority:
    """Sender capability. Its one-shot RPC cannot write an independent observation."""

    def __init__(self, rpc, work, wording):
        from hashlib import sha256
        from ai_comment_premium import words
        self.rpc = rpc
        self.work = dict(work)
        self.wording = wording
        self.params = {"p_"+k:work[k] for k in ("account","client","company","revision","request","run",
                                                "worker","lease","action","ct","version")}
        self.params.update(p_like=work["event"], p_wording=" ".join(words(wording)),
                           p_post=sha256((work["package"]+"|"+work["post"]).encode()).hexdigest())
        self.token = None

    def call(self, mode, token=None):
        args = dict(self.params, p_claim=self.work["claim"], p_mode=mode, p_token=token)
        if mode == "reserve":
            args["p_decision"] = self.work["decision"]
        return self.rpc("ai_comment_open_attempt_v2", args, timeout_seconds=1.0)

    def permitted(self, work):
        if work != self.work:
            return False
        if self.token is not None:
            return self.call("baseline", self.token) is True
        return self.call("permitted") is True

    def reserve(self, work, text):
        from ai_comment_premium import valid_ack_id
        if work != self.work or text != self.wording or self.token:
            return None
        token = self.call("reserve")
        self.token = token if valid_ack_id(token) else None
        return self.token

    def baseline_ready(self, token, work):
        return work == self.work and self.token == token and self.call("baseline",token) is True

    def mark_possible(self, token, work):
        return work == self.work and self.token == token and self.call("possible",token) is True

    def independently_confirmed(self, token, work):
        return work == self.work and self.token == token and self.call("status",token) == "confirmed"

    def release_unsent(self, token, work):
        if work == self.work and self.token == token:
            self.call("release",token)


class PendingAdmission:
    """Bounded one-shot IO. Only the UI thread owns gestures. Late completions have no gesture callback."""
    def __init__(self, authority, enabled, submit):
        self.authority = authority
        self.enabled = enabled
        self.submit = submit

    def enabled_for(self, work):
        return self.enabled is True and work == self.authority.work

    def start_reserve(self, work, text):
        return self.submit(lambda: self.authority.reserve(work,text) if self.authority.permitted(work) else None)

    def start_possible(self, token, work):
        def arm():
            if self.authority.baseline_ready(token,work):
                return self.authority.mark_possible(token,work)
            self.authority.release_unsent(token,work)
            return False
        return self.submit(arm)

    def start_confirmation(self, token, work):
        return self.submit(lambda: self.authority.independently_confirmed(token,work))

    def cancel_unsent(self, pending, work):
        def release(completed):
            try:
                token = completed.result()
                if token:
                    self.submit(lambda: self.authority.release_unsent(token,work))
            except Exception:
                pass
        pending.add_done_callback(release)


_IO_SLOTS = threading.BoundedSemaphore(3)


def submit_io(operation):
    """Bound outstanding requests. A completion may release a reservation, never touch the phone."""
    if not _IO_SLOTS.acquire(blocking=False):
        return None
    result = Future()
    def run():
        try:
            value = operation()
        except Exception as error:
            _IO_SLOTS.release()
            result.set_exception(error)
        else:
            _IO_SLOTS.release()
            result.set_result(value)
    try:
        threading.Thread(target=run, name="ai-comment-admission", daemon=True).start()
    except RuntimeError:
        _IO_SLOTS.release()
        return None
    return result


def post_reference(xml, package, author):
    """Read a first-party post reference from the verified first media, never from caption text."""
    if not isinstance(xml,str) or len(xml)>128000 or "<!" in xml or not author:
        return None
    try:
        root=ET.fromstring(xml)
    except (ValueError,ET.ParseError):
        return None
    prefix=package+":id/"
    def elements(parent):
        if parent.get("visible-to-user")=="false" or parent.get("package",package)!=package:
            return
        yield parent
        for child in parent:
            yield from elements(child)
    def named(parent,rid):
        return [n for n in elements(parent) if n.get("resource-id")==prefix+rid]
    cards=named(root,"row_feed_media_group")
    if len(cards)==1:
        header=media=cards[0]
    elif not cards:
        lists=named(root,"list")
        if len(lists)!=1:
            return None
        cells=[c for c in lists[0] if c.get("visible-to-user")!="false" and c.get("package",package)==package]
        if len(cells)<2 or not named(cells[0],"row_feed_profile_header") or named(cells[1],"row_feed_profile_header"):
            return None
        header,media=cells[:2]
    else:
        return None
    authors=named(header,"row_feed_photo_profile_name")
    if len(authors)!=1 or authors[0].get("text","").casefold()!=author.casefold():
        return None
    anchors=named(media,"zoomable_view_container")
    if len(anchors)!=1:
        return None
    # A native URI explicitly attached to the media can independently identify it.
    # Unlabelled text and generic photo descriptions cannot identify the same post after Back.
    refs=set()
    for attr in ("content-desc","text"):
        link=anchors[0].get(attr,"").strip()
        match=re.fullmatch(r"https://(?:www\.)?instagram\.com/(p|reel)/([A-Za-z0-9_-]+)/?",link)
        if match:
            refs.add("/".join(match.groups()))
    if refs:
        return refs.pop() if len(refs)==1 else None
    # When the native viewer exposes no link, compare the original visit's
    # independently readable author, full attributed caption and media description.
    # No recovery or subsequent visit may use this fingerprint to reopen a post.
    from ai_comment_premium import caption_from_verified_view
    from hashlib import sha256
    import json
    caption=caption_from_verified_view(xml,author,package)
    images=named(anchors[0],"row_feed_photo_image")
    if not caption or len(images)!=1 or images[0].get("class")!="android.widget.ImageView":
        return None
    description=images[0].get("content-desc","").strip()
    if not description or description.casefold() in {"photo","image","video","vidéo",author.casefold(),caption.casefold()}:
        return None
    fields=[package,author.casefold(),caption,description]
    return "visit/"+sha256(json.dumps(fields,ensure_ascii=False).encode("utf-8")).hexdigest()


class AndroidComments:
    """The existing bound Android device, used only on the original verified open visit."""
    def __init__(self,device,work,author,stopped):
        self.device=device
        self.work=work
        self.author=author
        self.stopped=stopped
        self.sheet_opened=False

    def xml(self):
        if self.stopped() or self.device.app_current().get("package")!=self.work["package"]:
            return ""
        return self.device.dump_hierarchy(compressed=False)

    def at_verified_post(self,work):
        if self.work!=work:
            return False
        xml=self.xml()
        if read_comments(xml,work["package"],work["version"],work["actor"],None).kind!="unknown":
            return False
        # An unidentified overlay with an editor may obscure the original post.
        if 'android.widget.EditText' in xml:
            return False
        return post_reference(xml,work["package"],self.author)==work["post"]

    def unique(self,**selector):
        obj=self.device(packageName=self.work["package"],**selector)
        return obj if obj.count==1 else None

    def open_verified_comments(self,work):
        if not self.at_verified_post(work):
            return False
        bubble=self.unique(resourceId=work["package"]+":id/row_feed_button_comment",enabled=True,clickable=True)
        if bubble is None or self.stopped():
            return False
        bubble.click()
        self.sheet_opened=True
        return True

    def read_sheet(self,work):
        if work!=self.work or not self.sheet_opened:
            return Surface()
        xml=self.xml()
        if not xml or post_reference(xml,work["package"],self.author)!=work["post"]:
            return Surface()
        result=self.device.shell("dumpsys input_method")
        states=set(re.findall(r"\bmInputShown=(true|false)\b",result.output)) if result.exit_code==0 else set()
        ime=next(iter(states))=="true" if len(states)==1 else None
        return read_comments(xml,work["package"],work["version"],work["actor"],ime)

    def enter_draft(self,text):
        state=self.read_sheet(self.work)
        editor=self.unique(className="android.widget.EditText",enabled=True)
        if state.kind in {"empty","populated"} and not state.editor and not state.own_comment and editor is not None and not self.stopped():
            editor.set_text(text)

    def clear_draft(self,work,text):
        state=self.read_sheet(work)
        editor=self.unique(className="android.widget.EditText",enabled=True)
        if state.kind not in {"empty","populated"} or state.editor!=text or editor is None or self.stopped():
            return False
        editor.set_text("")
        result=self.read_sheet(work)
        return result.kind in {"empty","populated"} and not result.editor

    def send_exact_draft(self,work,text,stopped):
        state=self.read_sheet(work)
        if (state.kind not in {"empty","populated"} or state.own_comment or state.editor!=text
                or not state.can_send or state.keyboard is None):
            return False
        button=self.unique(resourceId=work["package"]+":id/layout_comment_thread_post_button",enabled=True,clickable=True)
        if button is None or stopped() or self.stopped():
            return False
        button.click()
        return True

    def back(self):
        if not self.stopped() and self.read_sheet(self.work).kind in {"empty","populated","reply"}:
            self.device.press("back")


class NativeWitness:
    """A separately authenticated reader of the phone's current state. No device action methods.

    An independently bound account, package and version identify the session. A
    timestamp or publication identity that this native frame does not expose stays
    unknown. A relative label such as '1s' cannot give the exact publication time.
    """
    def __init__(self, device, identity, author, record):
        self.device=device
        self.identity=identity
        self.author=author
        self.record=record

    def read_current(self):
        from datetime import datetime, timezone
        binding=self.identity()
        if not binding or binding.get("version") not in (372,446) or not binding.get("actor"):
            return None
        pkg=binding.get("package")
        if not pkg or self.device.app_current().get("package")!=pkg:
            return None
        xml=self.device.dump_hierarchy(compressed=False)
        post=post_reference(xml,pkg,self.author)
        row_nodes=[]
        state=read_comments(xml,pkg,binding["version"],binding["actor"],None,row_nodes=row_nodes)
        if not post or state.kind not in {"empty","populated"} or self.identity()!=binding:
            return None
        prefix=pkg+":id/"
        rows=[]
        for author,children in row_nodes:
            def values(rid):
                return [n for n in children if n.get("resource-id")==prefix+rid]
            if len(values("row_comment_username"))!=1:
                return None
            body=values("row_comment_textview_comment")
            timestamps=values("row_comment_timestamp")
            when=identifier=None
            if len(timestamps)==1:
                timestamp=timestamps[0]
                try:
                    when=datetime.fromisoformat(timestamp.get("text","").replace("Z","+00:00"))
                except ValueError:
                    pass
                # Accept only a permalink for this exact post and native comment.
                link=re.fullmatch(r"https://(?:www\.)?instagram\.com/"+re.escape(post)+r"/c/([0-9]+)/?",
                                  timestamp.get("content-desc",""))
                if link:
                    identifier=post+"/c/"+link.group(1)
            rows.append(dict(author=author.get("text","").lstrip("@").casefold(),
                             text=body[0].get("text") if len(body)==1 else None,id=identifier,published=when))
        if self.device.app_current().get("package")!=pkg:
            return None
        complete=state.kind=="empty"
        if state.kind=="populated":
            tree=ET.fromstring(xml)
            counts=[]
            pending=[tree]
            while pending:
                node=pending.pop()
                if node.get("visible-to-user")=="false" or node.get("package",pkg)!=pkg:
                    continue
                if node.get("resource-id")==prefix+"row_feed_button_comment":
                    label=node.get("content-desc","").strip().casefold()
                    match=re.fullmatch(r"(?:view all |voir les )?([0-9]+) (?:comments?|commentaires?)",label)
                    counts.append(int(match.group(1)) if match else None)
                pending.extend(node)
            complete=counts==[len(rows)] and bool(rows) and all(row["author"] and row["text"] for row in rows)
        return dict(binding,post=post,surface="comments",fresh=True,reply_mode=False,
                    complete=complete,rows=tuple(rows),observed=datetime.now(timezone.utc))


def run_selected_open(device, scope, decision, wording, *, versions, xml, binding, actor, author, worker, lease,
                      stopped, rpc, submit=submit_io, claim=None):
    """Bridge the existing selection, attested runtime binding and sender-only database role."""
    if not claim or not versions or not binding or not actor or stopped():
        return "skip_closed"
    version={"UI_PROFILE_372":372,"UI_PROFILE_446":446}.get(binding.get("ui_profile"))
    if (version not in versions or binding.get("lease_id")!=lease or not binding.get("package")
            or any(binding.get(k+"_id")!=scope.get(k) for k in ("account","run","request"))):
        return "skip_closed"
    ref=post_reference(xml,binding["package"],author)
    from hashlib import sha256
    if (not ref or claim.get("post") != sha256((binding["package"]+"|"+ref).encode()).hexdigest()
            or any(claim.get(k) != scope[k] for k in ("account","request","run","ct","action"))
            or claim.get("version") != version or claim.get("lease") != lease):
        return "skip_unproven_post"
    from ai_comment_premium import stage_key, visit_decision_payload
    work=dict(scope,claim=dict(claim),decision=visit_decision_payload(decision),package=binding["package"],version=version,post=ref,actor=actor,worker=worker,
              lease=lease,client=decision["client"],company=decision["company"],revision=decision["bank_revision"],
              event=decision["like_event"],stage=stage_key(scope["action"]),text=wording)
    authority=AttemptAuthority(rpc,work,wording)
    return execute_on_open_post(AndroidComments(device,work,author,stopped),PendingAdmission(authority,True,submit),
                                work,wording,stopped)
