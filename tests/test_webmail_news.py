"""New mail without a reload (webmail/news.py): an open page asks every few seconds whether anything
changed, and its list is brought up to date only when something did. Each look is short: nothing stays
open, so open tabs can never use up the threads that serve the pages. The engine is the made-up one."""
import threading
from pathlib import Path

import pytest

from someless import mail_password
from someless.webmail import create_webmail_app, news
from jmap_fake import FakeJmap
from test_engine_sync import a_mailbox, authenticated_domain

PASSWORD = "Mailbox-Pass-1!"
JSON = {"Accept": "application/json"}


@pytest.fixture
def jmap():
    return FakeJmap()


@pytest.fixture
def mailbox(app):
    return a_mailbox(app, "ceo@pineloop.online", authenticated_domain(app), password_hash=mail_password.hash_password(PASSWORD))


@pytest.fixture
def webmail(app, jmap, mailbox):
    return create_webmail_app({"TESTING": True, "DATA_DIR": app.config["DATA_DIR"], "WTF_CSRF_ENABLED": False,
                               "JMAP": lambda email: jmap})


@pytest.fixture
def mail(webmail):
    client = webmail.test_client()
    client.post("/login", data={"email": "ceo@pineloop.online", "password": PASSWORD})
    return client


def look(client, before=None, at=""):
    asked = {"state": before["state"], "since": before["since"] or ""} if before else {}
    return client.get(f"{at}/news", query_string=asked, headers=JSON)


def test_the_first_look_says_only_where_things_are(mail, jmap):
    jmap.add(subject="Old", received="2026-09-28T10:00:00Z")

    answer = look(mail)

    assert answer.status_code == 200 and answer.headers["Cache-Control"] == "no-store"
    first = answer.get_json()
    assert first["state"] and first["since"] == "2026-09-28T10:00:00Z"
    assert first["changed"] is False and first["new"] is None   # (mail there already doesn't ring)


def test_with_nothing_new_a_look_is_one_small_question(mail, jmap, monkeypatch):
    jmap.add(subject="Old")
    first = look(mail).get_json()
    asked = []
    call = jmap.call
    monkeypatch.setattr(jmap, "call", lambda *calls, **more: asked.append([name for name, _ in calls]) or call(*calls, **more))

    again = look(mail, first).get_json()

    assert again["changed"] is False and again["new"] is None and again["state"] == first["state"]
    assert asked == [["Email/get", "Mailbox/get"]]   # (its state alone: no list, no messages)


def test_new_mail_says_who_its_from(mail, jmap):
    jmap.add(subject="Old", received="2026-09-28T10:00:00Z")
    first = look(mail).get_json()
    jmap.add(subject="Budget", sender=("Amina Hassan", "amina@example.com"), received="2026-09-28T11:00:00Z")
    jmap.add(subject="Read already", received="2026-09-28T11:30:00Z", unread=False)
    jmap.add(folder="junk", subject="Spam", received="2026-09-28T12:00:00Z")

    second = look(mail, first).get_json()

    assert second["changed"] is True and second["since"] == "2026-09-28T11:30:00Z"
    assert [(one["from"], one["subject"]) for one in second["new"]["messages"]] == [("Amina Hassan", "Budget")]
    assert look(mail, second).get_json()["new"] is None   # (told once)


def test_the_first_mail_in_an_empty_inbox_is_new(mail, jmap):
    first = look(mail).get_json()
    assert first["since"] is None
    jmap.add(subject="Welcome")

    assert look(mail, first).get_json()["new"]["messages"][0]["subject"] == "Welcome"


def test_something_changed_elsewhere_is_no_new_mail(mail, jmap):
    email_id = jmap.add(subject="Old")
    first = look(mail).get_json()
    jmap.call(("Email/set", {"update": {email_id: {"keywords/$seen": True}}}))   # (read on a phone)

    second = look(mail, first).get_json()

    assert second["changed"] is True and second["new"] is None


def test_it_needs_a_login(webmail):
    answer = look(webmail.test_client())

    assert answer.status_code == 401 and answer.get_json()["login"]


def test_each_tab_asks_for_its_own_mailbox(mail, mailbox):
    page = mail.get(f"/u/{mailbox}/mail/inbox").get_data(as_text=True)

    assert f'data-news-url="/u/{mailbox}/news"' in page and f'data-mailbox="{mailbox}"' in page
    assert look(mail, at=f"/u/{mailbox}").status_code == 200
    assert look(mail, at="/u/999").status_code == 401


def test_the_page_says_where_to_look_and_with_what_sound(mail):
    page = mail.get("/mail/inbox").get_data(as_text=True)

    assert 'data-news-url="/news"' in page and "sounds/new-mail.mp3" in page and "js/webmail-news.js" in page
    assert 'data-sound="1"' in page and 'data-notify="0"' in page   # the sound on, notifications off, to begin with


def test_it_looks_faster_while_someone_waits(mail):
    """A code on its way: every 3 seconds for 2 minutes after the page is opened, come back to or
    refreshed, then 10 while it's in front, and 30 out of sight."""
    script = mail.get("/static/js/webmail-news.js").get_data(as_text=True)

    for line in ("WAITING = 3000;", "WAITS = 120000;", "IN_FRONT = 10000;", "EVERY = 30000;"):
        assert line in script, line


def test_the_refresh_arrows_turn_with_each_look(mail):
    script = mail.get("/static/js/webmail-news.js").get_data(as_text=True)
    css = mail.get("/static/css/webmail-app.css").get_data(as_text=True)

    assert 'classList.add("is-looking")' in script and "wm.reduceMotion" in script
    assert ".wm-icon.is-looking svg { animation: spin" in css


def test_a_look_never_touches_the_login(mail):
    """A look in the background, answered late, would put back the login as it was when it was asked:
    signed in again after Log out, or without a mailbox opened meanwhile."""
    assert "Set-Cookie" not in look(mail).headers
    assert "Set-Cookie" in mail.get("/mail/inbox").headers   # (pages do keep it going)


def test_looks_never_take_all_the_threads(mail, jmap, monkeypatch):
    """The engine slow to answer: past AT_ONCE looks are turned away at once, and pages still open."""
    from someless.engine import supervisor
    threads = int(supervisor.WEBMAIL_GUNICORN[supervisor.WEBMAIL_GUNICORN.index("--threads") + 1])
    assert news.AT_ONCE <= threads // 2
    monkeypatch.setattr(news, "_places", threading.BoundedSemaphore(1))
    waiting, answered = threading.Event(), threading.Event()
    call = jmap.call

    def slow(*calls, **more):
        waiting.set()
        answered.wait(10)
        return call(*calls, **more)
    monkeypatch.setattr(jmap, "call", slow)
    slow_look = {}
    thread = threading.Thread(target=lambda: slow_look.update(status=look(mail).status_code))
    thread.start()
    assert waiting.wait(5)

    turned_away = look(mail)

    assert turned_away.status_code == 503 and mail.get("/healthz").status_code == 200
    answered.set()
    thread.join(10)
    assert slow_look["status"] == 200 and look(mail).status_code == 200   # (its place is free again)


def test_the_engine_down_frees_its_place(mail, jmap, monkeypatch):
    monkeypatch.setattr(news, "_places", threading.BoundedSemaphore(1))
    jmap.down = True
    assert look(mail).status_code == 503 and look(mail).status_code == 503
    jmap.down = False

    assert look(mail).status_code == 200


def test_nothing_stays_open_any_more(webmail):
    """Pages from before the update still ask for the old connection: refused at once."""
    answer = webmail.test_client().get("/live", headers={"Upgrade": "websocket", "Connection": "Upgrade"})

    assert answer.status_code == 404
    requirements = (Path(__file__).resolve().parent.parent / "app" / "requirements.txt").read_text()
    assert "flask-sock" not in requirements and "simple-websocket" not in requirements
