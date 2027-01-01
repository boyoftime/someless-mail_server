"""Against a real Stalwart v0.16.23 (set STALWART_BIN to its binary). Skipped otherwise."""
import os
import smtplib
import socket
import ssl

import pytest

from someless import engine as engine_module
from someless.engine import setup
from someless.engine.process import Stalwart

pytestmark = pytest.mark.skipif(not os.environ.get("STALWART_BIN"), reason="set STALWART_BIN to run against Stalwart")


@pytest.fixture
def live(app, tmp_path):
    stalwart = Stalwart(os.environ["STALWART_BIN"], tmp_path / "stalwart")
    # never Let's Encrypt from a test: nothing here can be reached from outside anyway
    app.config.update(ENGINE_ENABLED=True, ENGINE_ACME_DIRECTORY="")
    try:
        with app.app_context():
            setup.run(stalwart)
        yield stalwart
    finally:
        stalwart.stop()


def test_first_setup_leaves_it_running_with_our_listeners(app, live):
    with app.app_context():
        assert engine_module.state()["setup_step"] == "ready"
        names = {listener["name"] for listener in engine_module.client().get("NetworkListener")}
    assert {"submission", "submissions", "http"} <= names
    socket.create_connection(("127.0.0.1", 17587), timeout=5).close()


def _live_domain_and_key(app):
    """example.com authenticated, with a Sender shop@example.com and a key for live-0001."""
    import hashlib
    import time

    from someless.db import get_db
    from someless.domain_records import new_keys
    db = get_db()
    domain_id = db.execute("INSERT INTO domains (name, authenticated, added_at) VALUES ('example.com', 1, 0)").lastrowid
    keys = new_keys()
    db.execute("INSERT INTO domain_keys (domain_id, code, dkim_selector, dkim_private, dkim_public) VALUES (?, ?, 'someless', ?, ?)",
               (domain_id, keys["code"], keys["dkim_private"], keys["dkim_public"]))
    db.execute("INSERT INTO senders (name, email, domain_id, created_at) VALUES ('Shop', 'shop@example.com', ?, 0)", (domain_id,))
    db.execute("INSERT INTO smtp_keys (name, key_hash, hint, variant, created_at, login) VALUES ('Live', ?, 'xxxx', 'standard', ?, 'live-0001')",
               (hashlib.sha256(b"live-key-0123456789").hexdigest(), time.time()))
    db.commit()
    return domain_id


def test_a_key_sends_as_a_sender_only(app, live):
    from someless.engine import sync
    with app.app_context():
        _live_domain_and_key(app)
        assert sync.run(), engine_module.state()["sync_error"]
        engine = engine_module.client()
        assert sync.reconcile(engine, sync.desired_state()) == []   # Stalwart kept it as sent: a second sync changes nothing
        assert engine.get("SystemSettings", ["singleton"])[0]["defaultHostname"] == "mail.example.com"
    context = ssl._create_unverified_context()
    with smtplib.SMTP("127.0.0.1", 17587, timeout=20) as smtp:
        smtp.starttls(context=context)
        smtp.login("live-0001", "live-key-0123456789")
        assert smtp.mail("shop@example.com")[0] == 250
        smtp.rset()
        code, _ = smtp.mail("someone-else@example.com")
    assert code == 501
    with smtplib.SMTP("127.0.0.1", 17587, timeout=20) as smtp:
        smtp.starttls(context=context)
        try:
            smtp.login("live-0001", "wrong")
            raise AssertionError("a wrong key logged in")
        except smtplib.SMTPAuthenticationError as error:
            assert error.smtp_code == 535


def test_a_domain_that_loses_authentication_leaves_the_engine(app, live):
    from someless.db import get_db
    from someless.engine import sync
    with app.app_context():
        domain_id = _live_domain_and_key(app)
        assert sync.run()
        get_db().execute("UPDATE domains SET authenticated = 0 WHERE id = ?", (domain_id,))
        get_db().commit()
        assert sync.run(), engine_module.state()["sync_error"]
        engine = engine_module.client()
        assert "example.com" not in {domain["name"] for domain in engine.get("Domain")}
        rule = engine.get("MtaStageAuth", ["singleton"])[0]["mustMatchSender"]
        assert "shop@example.com" not in str(rule)   # nobody may send as its Senders any more
        assert sync.reconcile(engine, sync.desired_state()) == []   # and a second sync changes nothing


def test_an_unreachable_lets_encrypt_still_leaves_keys_working(app, live):
    from someless.engine import sync
    app.config["ENGINE_ACME_DIRECTORY"] = "http://127.0.0.1:9/directory"   # nothing answers there
    with app.app_context():
        _live_domain_and_key(app)
        assert not sync.run()
        assert "ACME" in engine_module.state()["sync_error"]
    with smtplib.SMTP("127.0.0.1", 17587, timeout=20) as smtp:
        smtp.starttls(context=ssl._create_unverified_context())
        smtp.login("live-0001", "live-key-0123456789")
        assert smtp.mail("shop@example.com")[0] == 250


def test_a_test_email_is_followed_to_its_end(app, live):
    """The panel sends through the engine as someless-panel, and the engine's report of what
    became of it comes back to /engine/events (the panel runs on a free port for this)."""
    import threading
    import time

    from werkzeug.serving import make_server

    from someless.engine import deliveries, sync
    panel = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=panel.serve_forever, daemon=True).start()
    app.config["ENGINE_EVENTS_URL"] = f"http://127.0.0.1:{panel.server_port}/engine/events"
    try:
        with app.app_context():
            _live_domain_and_key(app)
            assert sync.run(), engine_module.state()["sync_error"]
            queue_id = deliveries.send_test("shop@example.com", 1, "nobody@example.invalid", "Live test", "Hello", from_name="Shop")
            assert queue_id
            for _ in range(30):   # .invalid never resolves: a bounce report has to come
                found = deliveries.status(queue_id)
                if found["status"] != "queued":
                    break
                time.sleep(1)
        assert found["status"] == "bounced", found
        assert found["detail"]
    finally:
        panel.shutdown()


def test_a_mailbox_receives_mail_and_its_mail_app_reads_it(app, live):
    """Mail from outside on port 25 lands in the mailbox (or its Junk Mail); IMAP reads it with
    the mailbox's password, which the engine only ever got as a hash; a new password works at once."""
    import imaplib
    import time

    from someless import mail_password
    from someless.db import get_db
    from someless.engine import sync
    with app.app_context():
        domain_id = _live_domain_and_key(app)
        db = get_db()
        mailbox_id = db.execute("INSERT INTO mailboxes (email, domain_id, quota_bytes, password_hash, created_at)"
                                " VALUES ('ceo@example.com', ?, ?, ?, 0)",
                                (domain_id, 50 * 1024 ** 2, mail_password.hash_password("Mailbox-Pass-123!"))).lastrowid
        db.execute("INSERT INTO mailbox_aliases (mailbox_id, email, domain_id, created_at) VALUES (?, 'hello@example.com', ?, 0)",
                   (mailbox_id, domain_id))
        db.commit()
        assert sync.run(), engine_module.state()["sync_error"]
        assert sync.reconcile(engine_module.client(), sync.desired_state()) == []   # kept as sent

    with smtplib.SMTP("127.0.0.1", 25, timeout=20) as smtp:   # another mail server, no login
        smtp.ehlo("mx.friend.test")
        assert smtp.mail("friend@friend.test")[0] == 250
        assert smtp.rcpt("ceo@example.com")[0] == 250
        assert smtp.rcpt("hello@example.com")[0] == 250
        assert smtp.rcpt("nobody@example.com")[0] == 550
        assert smtp.data(b"From: friend@friend.test\r\nTo: ceo@example.com\r\nSubject: Hello\r\n\r\nHi!\r\n")[0] == 250

    context = ssl._create_unverified_context()
    found = 0
    for _ in range(20):
        imap = imaplib.IMAP4_SSL("127.0.0.1", 17993, ssl_context=context)
        imap.login("ceo@example.com", "Mailbox-Pass-123!")
        found = sum(int(imap.select(folder)[1][0]) for folder in ("INBOX", '"Junk Mail"'))
        imap.logout()
        if found:
            break
        time.sleep(0.5)
    assert found >= 1

    with app.app_context():
        db = get_db()
        db.execute("UPDATE mailboxes SET password_hash = ?, password_version = 2 WHERE id = ?",
                   (mail_password.hash_password("Brand-New-456!"), mailbox_id))
        db.commit()
        assert sync.run(), engine_module.state()["sync_error"]
    imap = imaplib.IMAP4_SSL("127.0.0.1", 17993, ssl_context=context)
    assert imap.login("ceo@example.com", "Brand-New-456!")[0] == "OK"
    imap.logout()
    try:
        imaplib.IMAP4_SSL("127.0.0.1", 17993, ssl_context=context).login("ceo@example.com", "Mailbox-Pass-123!")
        raise AssertionError("the old password still works")
    except imaplib.IMAP4.error:
        pass


def test_a_mailbox_can_share_its_name_with_an_account_of_the_engine(app, live):
    """admin@ and postmaster@ are mailboxes people want: the engine's own admin account (in
    someless.internal) doesn't stand in their way."""
    import imaplib

    from someless import mail_password
    from someless.db import get_db
    from someless.engine import sync
    with app.app_context():
        domain_id = _live_domain_and_key(app)
        db = get_db()
        for local in ("admin", "postmaster"):
            db.execute("INSERT INTO mailboxes (email, domain_id, quota_bytes, password_hash, created_at) VALUES (?, ?, ?, ?, 0)",
                       (f"{local}@example.com", domain_id, 50 * 1024 ** 2, mail_password.hash_password("Mailbox-Pass-123!")))
        db.commit()
        assert sync.run(), engine_module.state()["sync_error"]

    context = ssl._create_unverified_context()
    for local in ("admin", "postmaster"):
        imap = imaplib.IMAP4_SSL("127.0.0.1", 17993, ssl_context=context)
        assert imap.login(f"{local}@example.com", "Mailbox-Pass-123!")[0] == "OK"
        imap.logout()


def test_a_sender_with_capitals_sends_whatever_the_case_it_is_typed_in(app, live):
    """Senders keep the case they were typed in (Sales@example.com); the engine compares
    addresses in lowercase."""
    from someless.db import get_db
    from someless.engine import sync
    with app.app_context():
        domain_id = _live_domain_and_key(app)
        get_db().execute("INSERT INTO senders (name, email, domain_id, created_at) VALUES ('Sales', 'Sales@example.com', ?, 0)",
                         (domain_id,))
        get_db().commit()
        assert sync.run(), engine_module.state()["sync_error"]
    with smtplib.SMTP("127.0.0.1", 17587, timeout=20) as smtp:
        smtp.starttls(context=ssl._create_unverified_context())
        smtp.login("live-0001", "live-key-0123456789")
        for address in ("Sales@example.com", "sales@example.com", "SALES@EXAMPLE.COM"):
            assert smtp.mail(address)[0] == 250, address
            smtp.rset()


def test_notices_of_undelivered_mail_go_to_their_folder(app, live):
    """The Undelivered folder (webmail/undelivered.py): the engine files a delivery report and an old
    server's plain bounce there as they come, never a person's mail; the ones that came to the
    Inbox before are found to move."""
    import time

    from someless import mail_password
    from someless.db import get_db
    from someless.engine import sync
    from someless.webmail import folders, sieve, undelivered
    from someless.webmail.jmap import Jmap
    report = (b"From: Mail Delivery Subsystem <MAILER-DAEMON@friend.test>\r\nTo: ceo@example.com\r\n"
              b"Subject: Failed to deliver message\r\nMIME-Version: 1.0\r\n"
              b"Content-Type: multipart/report; report-type=delivery-status; boundary=\"b1\"\r\n\r\n"
              b"--b1\r\nContent-Type: text/plain\r\n\r\nYour message could not be delivered.\r\n"
              b"--b1\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; friend.test\r\n\r\n"
              b"Final-Recipient: rfc822; nobody@gmail.com\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n--b1--\r\n")
    plain = (b"From: Mail Delivery System <Mailer-Daemon@cpl109.main-hosting.eu>\r\nTo: ceo@example.com\r\n"
             b"Subject: Mail delivery failed: returning message to sender\r\n\r\nThis message was created automatically.\r\n")
    person = b"From: friend@friend.test\r\nTo: ceo@example.com\r\nSubject: Lunch?\r\n\r\nHi!\r\n"

    def deliver(*messages):
        with smtplib.SMTP("127.0.0.1", 25, timeout=20) as smtp:
            smtp.ehlo("mx.friend.test")
            for message in messages:
                assert smtp.sendmail("" if b"aemon@" in message else "friend@friend.test", ["ceo@example.com"], message) == {}

    def where(subject):
        boxes = {box["id"]: box["name"] for box in jmap.call(("Mailbox/get", {"properties": ["name"]}))[0]["list"]}
        for _ in range(20):
            found = jmap.call(("Email/query", {"filter": {"subject": subject}}),
                              ("Email/get", {"#ids": {"resultOf": "0", "name": "Email/query", "path": "/ids"},
                                             "properties": ["mailboxIds"]}))[1]["list"]
            if found:
                return sorted(boxes[box] for email in found for box in email["mailboxIds"])
            time.sleep(0.5)
        return []

    with app.app_context():
        domain_id = _live_domain_and_key(app)
        db = get_db()
        db.execute("INSERT INTO mailboxes (email, domain_id, quota_bytes, password_hash, created_at)"
                   " VALUES ('ceo@example.com', ?, ?, ?, 0)", (domain_id, 50 * 1024 ** 2, mail_password.hash_password("Mailbox-Pass-123!")))
        db.commit()
        sieve.save_settings(db.execute("SELECT id FROM mailboxes").fetchone()[0], undelivered_on=False)   # (switched off: on to begin with)
        assert sync.run(), engine_module.state()["sync_error"]
        jmap = Jmap("ceo@example.com", engine_module.secret("webmail_password"))

    deliver(report, plain)   # before it's switched on: to the Inbox
    assert where("Failed to deliver message") == ["Inbox"] and where("Mail delivery failed") == ["Inbox"]
    tree = folders.load(jmap)
    assert len(undelivered.notices_in(jmap, tree.role("inbox"))) == 2

    folder_id = undelivered.make_folder(jmap, tree)
    tree = folders.load(jmap)
    kept = {"forward_to": None, "forward_on": False, "forward_keep": True, "reply_on": False, "reply_start": None,
            "reply_end": None, "reply_subject": "", "reply_html": "", "undelivered_on": True}
    sieve.install(jmap, sieve.script(kept, [], {}, ["ceo@example.com"],
                                     {"id": folder_id, "name": tree.engine_path(tree.role("undelivered"))}))
    assert undelivered.move(jmap, tree) == 2
    deliver(report, plain, person)

    assert where("Failed to deliver message") == ["Undelivered", "Undelivered"]
    assert where("Mail delivery failed") == ["Undelivered", "Undelivered"]
    assert where("Lunch?") in (["Inbox"], ["Junk Mail"])   # (a person's mail: wherever the spam filter puts it)


def test_a_new_mailbox_files_its_notices_in_undelivered_from_the_start(app, live):
    """On to begin with (webmail/sieve.py): the sync that makes a mailbox's account installs its
    rules, so its first bounce skips the Inbox with nobody ever opening its webmail."""
    import time

    from someless import mail_password
    from someless.db import get_db
    from someless.engine import sync
    from someless.webmail.jmap import Jmap
    report = (b"From: Mail Delivery Subsystem <MAILER-DAEMON@friend.test>\r\nTo: new@example.com\r\n"
              b"Subject: Failed to deliver message\r\nMIME-Version: 1.0\r\n"
              b"Content-Type: multipart/report; report-type=delivery-status; boundary=\"b1\"\r\n\r\n"
              b"--b1\r\nContent-Type: text/plain\r\n\r\nYour message could not be delivered.\r\n"
              b"--b1\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; friend.test\r\n\r\n"
              b"Final-Recipient: rfc822; nobody@gmail.com\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n--b1--\r\n")
    person = b"From: friend@friend.test\r\nTo: new@example.com\r\nSubject: Welcome aboard\r\n\r\nHi!\r\n"

    with app.app_context():
        domain_id = _live_domain_and_key(app)
        db = get_db()
        mailbox_id = db.execute("INSERT INTO mailboxes (email, domain_id, quota_bytes, password_hash, created_at)"
                                " VALUES ('new@example.com', ?, ?, ?, 0)",
                                (domain_id, 50 * 1024 ** 2, mail_password.hash_password("Mailbox-Pass-123!"))).lastrowid
        db.commit()
        assert sync.run(), engine_module.state()["sync_error"]
        assert db.execute("SELECT rules_installed_at FROM mailboxes WHERE id = ?", (mailbox_id,)).fetchone()[0]
        jmap = Jmap("new@example.com", engine_module.secret("webmail_password"))

    with smtplib.SMTP("127.0.0.1", 25, timeout=20) as smtp:
        smtp.ehlo("mx.friend.test")
        assert smtp.sendmail("", ["new@example.com"], report) == {}
        assert smtp.sendmail("friend@friend.test", ["new@example.com"], person) == {}

    def where(subject):
        boxes = {box["id"]: box["name"] for box in jmap.call(("Mailbox/get", {"properties": ["name"]}))[0]["list"]}
        for _ in range(20):
            found = jmap.call(("Email/query", {"filter": {"subject": subject}}),
                              ("Email/get", {"#ids": {"resultOf": "0", "name": "Email/query", "path": "/ids"},
                                             "properties": ["mailboxIds"]}))[1]["list"]
            if found:
                return sorted(boxes[box] for email in found for box in email["mailboxIds"])
            time.sleep(0.5)
        return []

    assert where("Failed to deliver message") == ["Undelivered"]
    assert where("Welcome aboard") in (["Inbox"], ["Junk Mail"])


def test_a_look_for_new_mail_sees_what_the_engine_has(app, live):
    """The webmail's look (webmail/news.py): the engine's states stay put while nothing happens, and
    move when mail comes, when it's read and when it's deleted."""
    import time

    from someless import mail_password
    from someless.db import get_db
    from someless.engine import sync
    from someless.webmail import news
    from someless.webmail.jmap import Jmap

    with app.app_context():
        domain_id = _live_domain_and_key(app)
        db = get_db()
        db.execute("INSERT INTO mailboxes (email, domain_id, quota_bytes, password_hash, created_at)"
                   " VALUES ('ceo@example.com', ?, ?, ?, 0)", (domain_id, 50 * 1024 ** 2, mail_password.hash_password("Mailbox-Pass-123!")))
        db.commit()
        assert sync.run(), engine_module.state()["sync_error"]
        jmap = Jmap("ceo@example.com", engine_module.secret("webmail_password"))

    def put(subject):
        blob = jmap.upload(f"From: amina@friend.test\r\nTo: ceo@example.com\r\nSubject: {subject}\r\n\r\nHi!\r\n".encode(), "message/rfc822")
        made = jmap.call(("Email/import", {"emails": {"one": {"blobId": blob["blobId"], "mailboxIds": {inbox: True}}}}))[0]
        return made["created"]["one"]["id"]

    empty, inbox = news._state(jmap)
    assert inbox and news._latest(jmap, inbox) is None
    first = put("First")
    one, _ = news._state(jmap)
    assert one != empty and news._state(jmap)[0] == one   # (and stays put)
    count, newest, since = news._arrived(jmap, inbox, None)
    assert count == 1 and newest[0]["subject"] == "First"
    time.sleep(1.1)
    put("Second")
    count, newest, since = news._arrived(jmap, inbox, since)
    assert (count, [message["subject"] for message in newest]) == (1, ["Second"])
    two, _ = news._state(jmap)
    jmap.call(("Email/set", {"update": {first: {"keywords/$seen": True}}}))
    read, _ = news._state(jmap)
    jmap.call(("Email/set", {"destroy": [first]}))
    assert len({empty, one, two, read, news._state(jmap)[0]}) == 5
    assert news._arrived(jmap, inbox, since)[1] == []
