"""Mailboxes opened side by side with a link (the panel's Open webmail, an app's sign-in link): each
opens in its own address (/u/<id>/...) beside the ones open already, never in their place, so an admin
can work in several at once, one a tab. They're kept for the browser only, never linked to one another
(no "Add another account" list is changed), and Log out in a tab closes only its own."""
import pytest

from someless import mail_password, webmail_site
from someless.db import get_db
from someless.webmail import accounts
from test_engine_sync import a_mailbox
from test_webmail_accounts import JSON, PASSWORD, boxes, jmap, listed, sign_in, text, webmail  # noqa: F401 (fixtures)


def ticket(app, mailbox_id):
    with app.app_context():
        return webmail_site.new_ticket(mailbox_id)


def sso_token(app, mailbox_id):
    with app.app_context():
        return webmail_site.new_ticket(mailbox_id, api_key_id=0)[0]


def open_from_panel(client, app, mailbox_id):
    return client.get(f"/enter?ticket={ticket(app, mailbox_id)}")


def active(client, mailbox_id):
    """The address the card shows as in sight on that mailbox's tab (None if it doesn't open)."""
    page = client.get(f"/u/{mailbox_id}/mail/inbox")
    if page.status_code != 200:
        return None
    return next((email for email, on in listed(text(page)) if on), None)


@pytest.fixture
def admin(webmail):
    return webmail.test_client()   # (a browser where nobody's signed in yet)


def test_each_opens_in_its_own_tab_beside_the_others(app, admin, boxes):
    answers = [open_from_panel(admin, app, boxes[local]) for local in ("ceo", "info", "sales")]

    assert [answer.headers["Location"] for answer in answers] == [f"/u/{boxes[local]}/" for local in ("ceo", "info", "sales")]
    for local in ("ceo", "info", "sales"):
        assert active(admin, boxes[local]) == f"{local}@pineloop.online", local
    card = listed(text(admin.get(f"/u/{boxes['sales']}/mail/inbox")))
    assert [email for email, _ in card] == ["ceo@pineloop.online", "info@pineloop.online", "sales@pineloop.online"]


def test_opening_another_never_moves_a_tab_already_open(app, admin, boxes):
    open_from_panel(admin, app, boxes["ceo"])
    admin.get(f"/u/{boxes['ceo']}/mail/inbox")

    open_from_panel(admin, app, boxes["info"])
    admin.get(f"/u/{boxes['info']}/mail/inbox")

    # ceo@'s tab, asking for more of its list and doing something, is still ceo@'s
    assert admin.get(f"/u/{boxes['ceo']}/list/inbox", headers=JSON).status_code == 200
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online"


def test_they_are_never_linked_to_one_another(app, webmail, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM webmail_accounts").fetchone()[0] == 0
    elsewhere = webmail.test_client()   # ceo@'s owner, signing in with the password
    sign_in(elsewhere)
    assert listed(text(elsewhere.get("/mail/inbox"))) == [("ceo@pineloop.online", True)]


def test_an_apps_sign_in_links_open_side_by_side_too(app, admin, boxes):
    first = admin.get(f"/sso/{sso_token(app, boxes['ceo'])}")
    second = admin.get(f"/sso/{sso_token(app, boxes['info'])}")

    assert first.headers["Location"] == f"/u/{boxes['ceo']}/" and second.headers["Location"] == f"/u/{boxes['info']}/"
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online" and active(admin, boxes["info"]) == "info@pineloop.online"


def test_beside_a_mailbox_signed_in_with_its_password(app, webmail, boxes):
    client = webmail.test_client()
    sign_in(client)

    open_from_panel(client, app, boxes["info"])

    assert active(client, boxes["ceo"]) == "ceo@pineloop.online" and active(client, boxes["info"]) == "info@pineloop.online"


def test_opening_one_already_open_just_shows_it(app, admin, boxes):
    open_from_panel(admin, app, boxes["ceo"])
    open_from_panel(admin, app, boxes["info"])

    again = open_from_panel(admin, app, boxes["ceo"])

    assert again.headers["Location"] == f"/u/{boxes['ceo']}/"
    assert len(listed(text(admin.get(f"/u/{boxes['ceo']}/mail/inbox")))) == 2


def test_log_out_closes_only_that_tabs_mailbox(app, admin, boxes):
    for local in ("ceo", "info", "sales"):
        open_from_panel(admin, app, boxes[local])

    out = admin.post(f"/u/{boxes['info']}/logout")

    assert out.status_code == 302
    assert active(admin, boxes["info"]) is None
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online" and active(admin, boxes["sales"]) == "sales@pineloop.online"


def test_logging_out_the_first_keeps_the_rest(app, admin, boxes):
    for local in ("ceo", "info", "sales"):
        open_from_panel(admin, app, boxes[local])

    admin.post(f"/u/{boxes['ceo']}/logout")

    assert active(admin, boxes["ceo"]) is None
    assert active(admin, boxes["info"]) == "info@pineloop.online" and active(admin, boxes["sales"]) == "sales@pineloop.online"
    assert [email for email, _ in listed(text(admin.get(f"/u/{boxes['info']}/mail/inbox")))] == [
        "info@pineloop.online", "sales@pineloop.online"]


def test_logging_out_the_last_signs_the_browser_out(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    admin.post(f"/u/{boxes['info']}/logout")
    last = admin.post(f"/u/{boxes['ceo']}/logout")

    assert last.headers["Location"] == "/login"
    assert admin.get("/mail/inbox").headers["Location"] == "/login"


def test_one_taken_off_the_card_closes(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    answer = admin.post(f"/u/{boxes['ceo']}/accounts/{boxes['info']}/remove", headers=JSON)

    assert answer.status_code == 200 and active(admin, boxes["info"]) is None
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online"


def test_one_whose_password_changed_closes_alone(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])
    with app.app_context():
        get_db().execute("UPDATE mailboxes SET password_version = password_version + 1 WHERE id = ?", (boxes["info"],))
        get_db().commit()

    assert active(admin, boxes["info"]) is None and active(admin, boxes["ceo"]) == "ceo@pineloop.online"


def test_a_new_password_set_in_an_opened_one_keeps_it_open(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    answer = admin.post(f"/u/{boxes['info']}/settings/password", headers=JSON,
                        json={"current": PASSWORD, "password": "Another-Pass-2!", "confirm": "Another-Pass-2!"})

    assert answer.status_code == 200 and "login" not in answer.get_json()
    assert active(admin, boxes["info"]) == "info@pineloop.online" and active(admin, boxes["ceo"]) == "ceo@pineloop.online"


def test_twenty_at_most_at_once(app, admin, boxes):
    with app.app_context():
        domain_id = get_db().execute("SELECT id FROM domains").fetchone()["id"]
    hashed = mail_password.hash_password(PASSWORD)
    more = [a_mailbox(app, f"box{number}@pineloop.online", domain_id, password_hash=hashed) for number in range(18)]
    for mailbox_id in [boxes["ceo"], boxes["info"], *more]:
        assert open_from_panel(admin, app, mailbox_id).status_code == 302

    refused = open_from_panel(admin, app, boxes["sales"])

    assert refused.status_code == 400
    assert f"{accounts.MOST_OPENED} mailboxes open" in text(refused)
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online"   # (the ones open stay)
