"""Mailboxes opened side by side with a link (the panel's Open webmail, an app's sign-in link): each
opens in its own address (/u/<id>/...) beside the ones open already, never in their place, so an admin
can work in several at once, one a tab. They're kept for the browser only, never linked to one another,
and each tab's card shows only its own mailbox and the ones on its own list: "Add another account"
(with the other mailbox's password) puts one on the list of the mailbox in that tab, wherever it was
opened from. Log out in a tab closes only its own. Past twenty, the one opened first closes."""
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


def test_each_tabs_card_shows_only_its_own_mailbox(app, admin, boxes):
    for local in ("ceo", "info", "sales"):
        open_from_panel(admin, app, boxes[local])

    for local in ("ceo", "info", "sales"):
        page = text(admin.get(f"/u/{boxes[local]}/mail/inbox"))
        assert listed(page) == [(f"{local}@pineloop.online", True)], local
    unread = admin.get(f"/u/{boxes['info']}/accounts/unread", headers=JSON).get_json()
    assert list(unread) == [str(boxes["info"])]   # (counted for the card: its own alone)


def linked_to(app, mailbox_id):
    with app.app_context():
        return [row["mailbox_id"] for row in get_db().execute(
            "SELECT mailbox_id FROM webmail_accounts WHERE owner_id = ? ORDER BY id", (mailbox_id,))]


def test_every_tab_offers_add_another_account(app, admin, boxes):
    for local in ("ceo", "info"):   # (the first opened, and one beside it)
        open_from_panel(admin, app, boxes[local])

    for local in ("ceo", "info"):
        assert "Add another account" in text(admin.get(f"/u/{boxes[local]}/mail/inbox")), local


def test_one_added_in_an_opened_tab_goes_on_that_mailboxs_own_list(app, webmail, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    added = admin.post(f"/u/{boxes['info']}/login", data={"add": "1", "email": "sales@pineloop.online", "password": PASSWORD})

    assert added.status_code == 302 and added.headers["Location"] == f"/u/{boxes['sales']}/"
    assert linked_to(app, boxes["info"]) == [boxes["sales"]] and linked_to(app, boxes["ceo"]) == []
    assert [email for email, _ in listed(text(admin.get(f"/u/{boxes['info']}/mail/inbox")))] == [
        "info@pineloop.online", "sales@pineloop.online"]
    assert active(admin, boxes["sales"]) == "sales@pineloop.online"
    assert listed(text(admin.get(f"/u/{boxes['ceo']}/mail/inbox"))) == [("ceo@pineloop.online", True)]   # (not ceo@'s)
    owner = webmail.test_client()   # info@'s owner, signing in with the password: it's on their own list
    owner.post("/login", data={"email": "info@pineloop.online", "password": PASSWORD})
    assert [email for email, _ in listed(text(owner.get(f"/u/{boxes['info']}/mail/inbox")))] == [
        "info@pineloop.online", "sales@pineloop.online"]


def test_adding_needs_the_other_mailboxs_password(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    wrong = admin.post(f"/u/{boxes['info']}/login", data={"add": "1", "email": "sales@pineloop.online", "password": "wrong"})

    assert wrong.status_code == 400 and linked_to(app, boxes["info"]) == []


def test_one_added_in_an_opened_tab_can_be_taken_off_its_list(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])
    admin.post(f"/u/{boxes['info']}/login", data={"add": "1", "email": "sales@pineloop.online", "password": PASSWORD})

    answer = admin.post(f"/u/{boxes['info']}/accounts/{boxes['sales']}/remove", headers=JSON)

    assert answer.status_code == 200 and linked_to(app, boxes["info"]) == []
    assert listed(text(admin.get(f"/u/{boxes['info']}/mail/inbox"))) == [("info@pineloop.online", True)]


def test_a_mailboxs_own_list_still_shows_in_its_own_tab(app, webmail, boxes):
    client = webmail.test_client()
    sign_in(client)
    client.post("/login", data={"add": "1", "email": "info@pineloop.online", "password": PASSWORD})   # (ceo@'s own list)

    open_from_panel(client, app, boxes["sales"])

    assert [email for email, _ in listed(text(client.get(f"/u/{boxes['ceo']}/mail/inbox")))] == [
        "ceo@pineloop.online", "info@pineloop.online"]
    assert "Add another account" in text(client.get(f"/u/{boxes['ceo']}/mail/inbox"))
    assert listed(text(client.get(f"/u/{boxes['sales']}/mail/inbox"))) == [("sales@pineloop.online", True)]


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
    twice = open_from_panel(admin, app, boxes["info"])

    assert again.headers["Location"] == f"/u/{boxes['ceo']}/" and twice.headers["Location"] == f"/u/{boxes['info']}/"
    with admin.session_transaction() as session:
        assert session["opened"] == [[boxes["info"], 1]]   # (once)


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


def test_logging_out_the_last_signs_the_browser_out(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    admin.post(f"/u/{boxes['info']}/logout")
    last = admin.post(f"/u/{boxes['ceo']}/logout")

    assert last.headers["Location"] == "/login"
    assert admin.get("/mail/inbox").headers["Location"] == "/login"


def test_one_opened_beside_another_isnt_on_its_card_to_take_off(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])

    answer = admin.post(f"/u/{boxes['ceo']}/accounts/{boxes['info']}/remove", headers=JSON)

    assert answer.status_code == 400 and active(admin, boxes["info"]) == "info@pineloop.online"


def test_a_new_password_for_one_on_an_opened_ones_list_keeps_it(app, admin, boxes):
    for local in ("ceo", "info"):
        open_from_panel(admin, app, boxes[local])
    admin.post(f"/u/{boxes['info']}/login", data={"add": "1", "email": "sales@pineloop.online", "password": PASSWORD})

    answer = admin.post(f"/u/{boxes['sales']}/settings/password", headers=JSON,
                        json={"current": PASSWORD, "password": "Another-Pass-2!", "confirm": "Another-Pass-2!"})

    assert answer.status_code == 200 and "login" not in answer.get_json()
    assert active(admin, boxes["sales"]) == "sales@pineloop.online" and linked_to(app, boxes["info"]) == [boxes["sales"]]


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


def test_past_twenty_the_one_opened_first_closes(app, admin, boxes):
    with app.app_context():
        domain_id = get_db().execute("SELECT id FROM domains").fetchone()["id"]
    hashed = mail_password.hash_password(PASSWORD)
    more = [a_mailbox(app, f"box{number}@pineloop.online", domain_id, password_hash=hashed)
            for number in range(accounts.MOST_OPENED - 1)]
    for mailbox_id in [boxes["ceo"], boxes["info"], *more]:   # (ceo@ signed in, then twenty beside it)
        assert open_from_panel(admin, app, mailbox_id).status_code == 302

    newest = open_from_panel(admin, app, boxes["sales"])

    assert newest.status_code == 302 and active(admin, boxes["sales"]) == "sales@pineloop.online"
    assert active(admin, boxes["info"]) is None   # (the first opened beside it: closed)
    assert active(admin, boxes["ceo"]) == "ceo@pineloop.online" and active(admin, more[0]) == "box0@pineloop.online"
