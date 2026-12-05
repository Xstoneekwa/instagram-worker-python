"""One-shot reader for an independently bound native session.

The supervisor supplies its private database connection and read-only device resolver.
The sender supplies neither a hierarchy, credentials, nor the identity of the reader.
There is no polling loop or installed runtime identity.
"""
from datetime import datetime, timezone
from hashlib import sha256
from xml.etree import ElementTree as ET

from ai_comment_physical import NativeWitness, post_reference, witness_open_sheet


def native_like(xml, package, author):
    """Require a single visible heart in the action bar of the identified first media."""
    post = post_reference(xml, package, author)
    if not post:
        return None
    root = ET.fromstring(xml)
    prefix = package + ":id/"

    def visible(node):
        if node.get("package", package) != package or node.get("visible-to-user") == "false":
            return
        yield node
        for child in node:
            yield from visible(child)

    def named(node, name):
        return [n for n in visible(node) if n.get("resource-id") == prefix + name]

    if any(node.get("class") == "android.widget.EditText" or node.get("text") == "Comments"
           for node in visible(root)):
        return None
    cards = named(root, "row_feed_media_group")
    if len(cards) == 1:
        card = cards[0]
    elif not cards:
        feeds = named(root, "list")
        if len(feeds) != 1:
            return None
        cells = [n for n in feeds[0] if n.get("package", package) == package and n.get("visible-to-user") != "false"]
        if len(cells) < 3 or named(cells[2], "row_feed_profile_header"):
            return None
        card = cells[2]
    else:
        return None
    buttons = named(card, "row_feed_button_like")
    if len(buttons) != 1 or buttons[0].get("enabled") != "true":
        return None
    label = buttons[0].get("content-desc", "").strip().casefold()
    states = {"like": False, "j’aime": False, "unlike": True, "je n’aime plus": True}
    if label not in states or buttons[0].get("selected") != str(states[label]).lower():
        return None
    return post, states[label]


def observe_once(authority, devices, visit, *, phase):
    """Resolve all expectations from the observer authority, including the lease and serial."""
    expected = authority.expected(visit, phase)
    if not expected:
        return False
    claim = expected["claim"]
    device = devices.bound_readonly(expected["serial"])
    if device is None:
        return False
    binding = device.identity()
    if not binding or any(binding.get(k) != expected[k] for k in
                          ("account", "run", "request", "lease", "serial", "actor", "package", "version")):
        return False
    # The resolver independently joins the certified profile from the local parent
    # ledger. A candidate handle received from the sender has no authority here.
    author = devices.certified_candidate(claim)
    if not author:
        return False
    if phase in ("before_like", "after_like"):
        if device.app_current().get("package") != binding["package"]:
            return False
        native = native_like(device.dump_hierarchy(compressed=False), binding["package"], author)
        observed = datetime.now(timezone.utc)
        if (not native or native[1] != (phase == "after_like") or device.identity() != binding
                or device.app_current().get("package") != binding["package"]):
            return False
        post = sha256((binding["package"] + "|" + native[0]).encode()).hexdigest()
        return authority.like(claim, post, native[1], observed)
    if phase not in ("baseline", "confirmation"):
        return False
    witness = NativeWitness(device, device.identity, author, authority.publication)
    sample = witness.read_current()
    if (not sample or device.identity() != binding or
            sha256((binding["package"] + "|" + sample["post"]).encode()).hexdigest() != expected["post_hash"]):
        return False
    class BoundRead:
        def read_current(self):
            return sample
        def record(self, proof):
            return authority.publication(proof)
    return witness_open_sheet(BoundRead(), dict(expected,post=sample["post"]), token=expected["token"],
                              after=phase == "confirmation")


def observed_change(before, after, expected, possible_at, *, exclusive_continuity):
    """Qualification-only classification. An interval cannot write a confirmation."""
    if not exclusive_continuity or not before or not after:
        return "possible"
    for frame in (before, after):
        if (frame.get("fresh") is not True or frame.get("complete") is not True or
                frame.get("surface") != "comments" or frame.get("reply_mode") is not False or
                any(not expected.get(k) or frame.get(k) != expected[k]
                    for k in ("actor", "package", "version", "post", "run", "lease", "visit"))):
            return "possible"
    stamps = (before.get("observed"), possible_at, after.get("observed"))
    if any(not isinstance(t, datetime) or t.utcoffset() is None for t in stamps) or not stamps[0] <= stamps[1] < stamps[2]:
        return "possible"
    from zoneinfo import ZoneInfo
    zone = ZoneInfo("Africa/Johannesburg")
    if stamps[1].astimezone(zone).date() != stamps[2].astimezone(zone).date():
        return "possible"
    old, new = before.get("rows"), after.get("rows")
    if not isinstance(old, tuple) or not isinstance(new, tuple) or any(x.get("author") == expected["actor"] for x in old):
        return "possible"
    own = [x for x in new if x.get("author") == expected["actor"]]
    if (len(own) != 1 or own[0].get("text") != expected.get("text") or not own[0].get("id")
            or tuple(x for x in new if x not in own) != old or any(x.get("id") == own[0]["id"] for x in old)):
        return "possible"
    return "observed_change_pending_owner"


class DatabaseObserver:
    """Connection owned by the independently authenticated reader."""
    def __init__(self, connection):
        self.connection = connection

    def scalar(self, sql, args):
        with self.connection.cursor() as cursor:
            cursor.execute(sql, args)
            row = cursor.fetchone()
        self.connection.commit()
        return row[0] if row else None

    def expected(self, visit, phase):
        return self.scalar("select ai_comment_private.witness_scope_v2(%s,%s)", (visit, phase))

    def like(self, claim, post, liked, observed):
        import json
        return self.scalar("select ai_comment_private.observe_like_v2(%s::jsonb,%s,%s,%s)",
                           (json.dumps(claim),post,liked,observed)) is True

    def publication(self, proof):
        fields = ("p_token","p_account","p_run","p_like","p_stage","p_author","p_post",
                  "p_version","p_observed","p_published","p_result","p_body_hash")
        return self.scalar("select ai_comment_private.witness_publication_v1("
                           + ",".join(["%s"] * len(fields)) + ")", tuple(proof[k] for k in fields)) is True


class BoundDevices:
    """Consult the existing parent ledger read-only, without constructing a mutable store."""
    def __init__(self, ledger_path, bound_readonly):
        self.ledger_path = ledger_path
        self.bound_readonly = bound_readonly

    def certified_candidate(self, claim):
        import json
        import sqlite3
        from contextlib import closing
        from follow_persistence_rpc import deterministic_action_id
        uri = self.ledger_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute("""
                select action_id,candidate_username,payload_json from follow60_ordering_v2_receipts
                where account_id=? and request_id=? and run_id=? and business_session_id=? and target_id=?
                  and stage='profile_certified'
                """, tuple(claim[k] for k in ("account","request","run","session","ct"))).fetchall()
        hits = [name for action,name,body in rows if sha256(action.encode()).hexdigest()==claim["visual"]
                and json.loads(body).get("proof_hash")==claim["stable"]
                and deterministic_action_id(claim["account"],claim["run"],name)==claim["action"]]
        return hits[0] if len(hits)==1 else None
