"""New mail without a reload (webmail-news.js): an open page asks every few seconds whether
anything in the mailbox changed (every 3 just after it's opened or come back to, 10 while it's in front,
30 out of sight). The engine keeps a state for the messages and one for the folders (JMAP,
RFC 8620 5.1), so a look with nothing new is one small question. When something did, the page brings
its list and counts up to date; when mail came to the Inbox, it's told who it's from too (the sound,
the notification).

  /news?state=&since=     {"state", "since", "changed", "new": {"count", "messages"} or null}

A look is short and nothing stays open between them, so open tabs never use up the threads that serve
the pages. Should the engine be slow to answer, at most AT_ONCE looks in each worker wait for it: the
rest are turned away at once, and ask again later."""
import re
import threading

from flask import Blueprint, request

from . import login_required, messages
from .jmap import ref
from .mail import _mail, reachable

bp = Blueprint("news", __name__)

AT_ONCE = 16      # looks at once in each worker: well under its threads (engine/supervisor.py)
ANSWER_IN = 5     # seconds the engine has to answer a look
NEWEST = 5        # new messages told about at once (the rest are counted)
WHEN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")

_places = threading.BoundedSemaphore(AT_ONCE)


def _state(mail):
    """(where the mailbox is now: the messages' state and the folders', the Inbox's id)."""
    emails, boxes = mail.call(("Email/get", {"ids": [], "properties": ["id"]}), ("Mailbox/get", {"properties": ["role"]}))
    inbox = next((box["id"] for box in boxes["list"] if box.get("role") == "inbox"), None)
    return f"{emails['state']}.{boxes['state']}", inbox


def _latest(mail, inbox):
    """When the newest message in the Inbox came (ISO), or None."""
    if inbox is None:
        return None
    _, got = mail.call(("Email/query", {"filter": {"inMailbox": inbox}, "sort": [{"property": "receivedAt", "isAscending": False}],
                                        "limit": 1}),
                       ("Email/get", {"#ids": ref(0, "Email/query", "/ids"), "properties": ["receivedAt"]}))
    return got["list"][0]["receivedAt"] if got["list"] else None


def _arrived(mail, inbox, since):
    """The messages that came to the Inbox after `since`: (how many, the newest few, the newest's time)."""
    condition = {"inMailbox": inbox}
    if since:
        condition = {"operator": "AND", "conditions": [condition, {"after": since}]}
    query, got = mail.call(("Email/query", {"filter": condition, "sort": [{"property": "receivedAt", "isAscending": False}],
                                            "limit": NEWEST, "calculateTotal": True}),
                           ("Email/get", {"#ids": ref(0, "Email/query", "/ids"),
                                          "properties": ["from", "subject", "preview", "receivedAt", "keywords"]}))
    found = [email for email in got["list"] if email.get("receivedAt") != since]
    newest = [{"id": email["id"], "from": messages.people(email.get("from")) or "(Unknown sender)",
               "subject": email.get("subject") or messages.NO_SUBJECT, "preview": (email.get("preview") or "")[:140]}
              for email in found if "$seen" not in (email.get("keywords") or {})]
    latest = max([email["receivedAt"] for email in found] + ([since] if since else []), default=since)
    known = len(got["list"]) - len(found)   # (`since` itself, when the engine counts it in)
    return max(query.get("total", 0) - known, len(found)), newest, latest


@bp.get("/news")
@login_required
@reachable
def look():
    """What changed since the page's last look (its "state" and "since"); without them, its first:
    only where things are now."""
    if not _places.acquire(blocking=False):
        return {"problem": "Busy. Ask again in a moment."}, 503, {"Cache-Control": "no-store"}
    try:
        mail = _mail()
        mail.timeout = ANSWER_IN
        before, since = request.args.get("state", ""), request.args.get("since", "")
        since = since if WHEN.match(since) else None
        state, inbox = _state(mail)
        new = None
        if not before:
            since = _latest(mail, inbox)
        elif state != before and inbox is not None:
            count, newest, since = _arrived(mail, inbox, since)
            if newest:
                new = {"count": count, "messages": newest}
        return ({"state": state, "since": since, "changed": bool(before) and state != before, "new": new}, 200,
                {"Cache-Control": "no-store"})
    finally:
        _places.release()
