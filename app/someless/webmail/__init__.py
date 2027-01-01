"""The webmail: a site of its own on port 17090 (the supervisor runs it beside the panel; Nginx
Proxy Manager can put webmail.example.com in front of it), made to work and look like PrivateEmail
(docs/superpowers/plans/2026-09-28-webmail-full.md). A mailbox logs in with its address and
password, on a page that looks like the panel's login, checked here against the hash the panel
keeps: never through the mail engine, which would ban 127.0.0.1 after a few wrong passwords. So
many wrong passwords in a row lock an address for a while (Settings > Miscellaneous,
webmail_lock.py). A login link can fill the address in (/login?email=..., shared from the
Mailboxes page). The mail itself comes from the engine (mail.py, jmap.py).

Its session cookie has its own name and its own key: browsers share cookies between ports of
the same host, and the admin's login mustn't be a mailbox's, or the other way round."""
import functools
import os
import re
import secrets
import time
from pathlib import Path

from flask import Flask, g, redirect, render_template, request, session, url_for
from markupsafe import Markup, escape
from flask.sessions import SecureCookieSessionInterface
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError, generate_csrf
from werkzeug.middleware.proxy_fix import ProxyFix

from .. import (FLOAT_ICONS, LOGIN_LASTS, STATIC_CACHE_SECONDS, VERSION, db, disabling, fingerprint_static_links, picked_theme,
                webmail_lock, webmail_site)
from ..db import get_db
from . import accounts

WRONG ="The email or password is wrong."
LEFT_OPEN = "This page was open for a long time. Log in again."


def _load_secret_key(data_dir):
    path = data_dir / "webmail_secret_key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


def _load_mailbox():
    """The mailbox this request is for: the one signed in with, while its password is the one it
    signed in with, or one on its list (accounts.py), or one opened beside it with a link: the
    tab's own (/u/<id>/...), else the one used last. g.mailbox is it; g.owner the one signed in
    with; g.accounts all of them; g.card the ones its tab's card shows (accounts.on_card)."""
    g.mailbox, g.owner, g.accounts, g.account_gone, g.card = None, None, [], False, []
    if request.endpoint in ("static", "healthz"):
        return
    mailbox_id = session.get("mailbox_id")
    if mailbox_id is None:
        return
    database = get_db()
    opened, still = [], []   # the ones opened with a link: closed when gone, given a new password or disabled
    for opened_id, version in session.get("opened") or []:
        found = database.execute("SELECT * FROM mailboxes WHERE id = ?", (opened_id,)).fetchone()
        if found is not None and found["password_version"] == version and not found["disabled"]:
            opened.append(found)
            still.append([opened_id, version])
    if len(still) != len(session.get("opened") or []):
        session["opened"] = still
    row = database.execute("SELECT * FROM mailboxes WHERE id = ?", (mailbox_id,)).fetchone()
    if row is None or row["password_version"] != session.get("password_version") or row["disabled"]:
        if opened:   # the one signed in with is closed: the first opened beside it takes its place
            row = opened.pop(0)
            session["mailbox_id"], session["password_version"] = still[0]
            session["opened"] = still[1:]
        else:
            notice = row is not None and row["password_version"] == session.get("password_version")
            session.clear()   # deleted, or its password changed: log in again
            if notice:   # disabled since (disabling.py): signed out, and the login page says why
                session["notice"] = disabling.NOTICE
            return
    session.permanent = True   # (LOGIN_LASTS; a login from before it lasts from its next visit)
    g.owner = row
    # Each mailbox with its own list: the one signed in with, then each opened beside it with a link
    # (one on a list already isn't a card of its own). A tab's card is the one its mailbox heads, or is on.
    cards = [[row, *accounts.linked(row["id"])]]
    known = {one["id"] for one in cards[0]}
    for one in opened:
        if one["id"] not in known:
            cards.append([one, *accounts.linked(one["id"])])
            known.update(member["id"] for member in cards[-1])
    by_id = {}
    for card in cards:
        for one in card:
            by_id.setdefault(one["id"], one)
    g.accounts = list(by_id.values())
    asked = request.environ.get("someless.account")
    if asked is not None and asked not in by_id:
        g.account_gone = True   # (taken off the list, or its password changed, since the tab opened)
        return
    wanted = asked if asked is not None else session.get("current")
    g.mailbox = by_id.get(wanted, row)
    g.card = (next((card for card in cards if card[0]["id"] == g.mailbox["id"]), None)
              or next(card for card in cards if any(one["id"] == g.mailbox["id"] for one in card)))
    if asked is not None and request.method == "GET" and request.accept_mimetypes.best == "text/html":
        session["current"] = asked   # (a page opened on it: plain addresses open it next)


def _keep_account_in_address():
    """With more than one account, a page opened at a plain address (a bookmark, a new tab) goes
    to its account's own address, so the tab keeps it whatever the others switch to."""
    if (g.mailbox is None or len(g.accounts) < 2 or "someless.account" in request.environ or request.method != "GET"
            or request.endpoint in (None, "static", "healthz", "login", "logout", "enter", "sso")
            or (request.blueprint or "") in ("dav", "news")):
        return None
    query = request.query_string.decode("utf-8", "replace")
    return redirect(accounts.home(g.mailbox["id"]).rstrip("/") + request.path + (f"?{query}" if query else ""))


def login_required(view):
    @functools.wraps(view)
    def wrapped(**kwargs):
        if g.mailbox is None:
            # an account no longer on the list: to the webmail's own address, the account used last
            login = "/" if g.account_gone else url_for("login")
            if request.method != "GET" or request.accept_mimetypes.best == "application/json":
                return {"problem": "Log in again.", "login": login}, 401
            return redirect(login)
        return view(**kwargs)
    return wrapped


def _signed_in(row):
    from .settings import remember_login
    session.clear()
    session["mailbox_id"] = row["id"]
    session["password_version"] = row["password_version"]
    session.permanent = True   # until Log out (LOGIN_LASTS)
    remember_login(row["id"])   # (Settings > Security lists them)
    return redirect(url_for("mail.home"))


def _opened(row):
    """A mailbox opened with a link (the panel's Open webmail, an app's sign-in link): in its own
    address (/u/<id>/), beside the ones open in this browser already, never in their place, so
    each tab stays on its own. Kept for this browser only: never put on another mailbox's list, nor
    shown on another's card (accounts.on_card): its tab shows it with its own list.
    accounts.MOST_OPENED beside the one signed in with: past that, the one opened first closes."""
    from .settings import remember_login
    if g.owner is None:   # nobody's signed in here yet
        _signed_in(row)
        return redirect(accounts.home(row["id"]))
    if row["id"] not in {one["id"] for one in g.accounts}:
        opened = [*(session.get("opened") or []), [row["id"], row["password_version"]]]
        session["opened"] = opened[-accounts.MOST_OPENED:]
    remember_login(row["id"])
    return redirect(accounts.home(row["id"]))


def _added(row):
    """Add another account: the mailbox put on the list of the one in this tab (accounts.head: the
    one signed in with, or one opened with a link), at most accounts.MOST, and in sight, in its own
    address. One on the list already: in sight."""
    from .settings import remember_login
    card = accounts.on_card()
    if row["id"] not in {one["id"] for one in card}:
        if len(card) >= accounts.MOST:
            return render_template("webmail-login.html", email=row["email"], adding=True, problem=(
                f"You can keep up to {accounts.MOST} accounts here. Take one off the list first, in the account menu.")), 400
        accounts.add(accounts.head()["id"], row)
    remember_login(row["id"])
    session["current"] = row["id"]
    return redirect(accounts.home(row["id"]))


def login():
    adding = g.mailbox is not None and request.values.get("add") == "1"   # (Add another account)
    if g.mailbox is not None and not adding:
        return redirect(url_for("mail.home"))
    if request.method == "GET":   # a shared link can fill the address in; a new password says so
        return render_template("webmail-login.html", email=request.args.get("email", "").strip().lower()[:254],
                               notice=session.pop("notice", None), adding=adding)
    email = request.form.get("email", "").strip().lower()[:254]
    password = request.form.get("password", "")
    found, row = webmail_lock.check(email, password)   # (the same rules as the API's: api.py)
    if found == "locked":
        wait = webmail_lock.describe(webmail_lock.settings()[1])
        return render_template("webmail-login.html", email=email, adding=adding, problem=(
            f"Too many tries with a wrong password. Wait {wait}, then try again.")), 429
    if found == "wrong":
        return render_template("webmail-login.html", email=email, adding=adding, problem=WRONG), 400
    if found == "disabled":   # (said only to the right password)
        return render_template("webmail-login.html", email=email, adding=adding, problem=disabling.NOTICE), 403
    return _added(row) if adding else _signed_in(row)


def enter():
    """Opened from the panel's Mailboxes page: its one-time ticket signs the mailbox in, and the
    address bar loses the ticket at once."""
    mailbox_id = webmail_site.take_ticket(request.args.get("ticket", ""))
    row = mailbox_id and get_db().execute("SELECT * FROM mailboxes WHERE id = ?", (mailbox_id,)).fetchone()
    if not row:
        return render_template("webmail-login.html", email="", problem=(
            "This link to the webmail was used already, or is too old. Open the webmail from the Mailboxes page "
            "again, or log in with the mailbox's password.")), 400
    if row["disabled"]:
        return render_template("webmail-login.html", email=row["email"], problem=disabling.NOTICE), 403
    return _opened(row)


LINK_GONE = "This sign-in link has expired. Sign in with your password."


def sso(token):
    """Opened from an app (its sign-in link, api.py): signed in as the link's mailbox, then to the
    inbox, so the link leaves the address bar. A used, old or made-up link says only that it has
    expired: never whose it was."""
    taken = webmail_site.take(token)
    row = taken and get_db().execute("SELECT * FROM mailboxes WHERE id = ?", (taken["mailbox_id"],)).fetchone()
    if not row:
        return render_template("webmail-login.html", email="", problem=LINK_GONE), 400
    webmail_site.log_link("used", row["id"], row["email"], taken["api_key_id"], request.remote_addr)
    if row["disabled"]:
        return render_template("webmail-login.html", email="", problem=disabling.NOTICE), 403
    response = _opened(row)
    response.headers["Cache-Control"] = "no-store"
    return response


def logout():
    """Log out in a tab: its own mailbox. One opened beside others with a link closes alone, and so
    does the one signed in with while some are open beside it (the first of those takes its place,
    with its own list); otherwise the browser is signed out, as before."""
    opened = session.get("opened") or []
    here = g.mailbox
    if here is not None and opened:
        if any(opened_id == here["id"] for opened_id, _ in opened):
            session["opened"] = [pair for pair in opened if pair[0] != here["id"]]
            return redirect(accounts.home(g.owner["id"]))
        if here["id"] == g.owner["id"]:
            (first, version), rest = opened[0], opened[1:]
            session["mailbox_id"], session["password_version"], session["opened"] = first, version, rest
            session["current"] = first
            return redirect(accounts.home(first))
    session.clear()
    return redirect(accounts.plain(url_for("login")))


def healthz():
    return "ok"


def highlight(text, query):
    """The words searched for, in bold (the search panel, webmail-search.html)."""
    words = sorted({word for word in (query or "").split() if word}, key=len, reverse=True)
    if not words or not text:
        return text
    parts = re.split("(" + "|".join(re.escape(word) for word in words) + ")", str(text), flags=re.I)
    return Markup("".join(f"<b>{escape(part)}</b>" if index % 2 else str(escape(part)) for index, part in enumerate(parts)))


def page_left_open(error):
    """A form's token not taken (its sign-in's token lasts as long as the sign-in, however long a
    page stays open; it goes with a new sign-in): signing in asks again, on the webmail's own page;
    logging out just logs out; the mail's own scripts get a fresh token, and go again with it at
    once (webmail-core.js), so nobody is stopped."""
    if request.endpoint == "logout":
        return logout()
    if request.endpoint != "login":
        return {"problem": "This page was open for a long time. Reload it and try again.", "csrf": True,
                "token": generate_csrf()}, 400
    return render_template("webmail-login.html", email=request.form.get("email", "").strip().lower()[:254],
                           problem=LEFT_OPEN), 400


class Logins(SecureCookieSessionInterface):
    """The login's cookie, set again on every visit (LOGIN_LASTS), but never by a look for new mail
    (news.py): a page's own, in the background, answered late, it would put the login back as it was
    when it was asked (before Log out, or before another mailbox was opened beside it)."""

    def save_session(self, app, session, response):
        if request.endpoint != "news.look":
            super().save_session(app, session, response)


def create_webmail_app(test_config=None):
    # (the package's folder is webmail/; its templates and static files are the panel's)
    app = Flask(__name__, root_path=str(Path(__file__).resolve().parent.parent))
    app.config.from_mapping(
        DATA_DIR=os.environ.get("SOMELESS_DATA_DIR", "/data/someless"),
        SESSION_COOKIE_NAME="someless_webmail",
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=LOGIN_LASTS,
        SEND_FILE_MAX_AGE_DEFAULT=STATIC_CACHE_SECONDS,
        MAX_CONTENT_LENGTH=30 * 1024 * 1024,   # the biggest request: attachments on their way (compose)
        WTF_CSRF_TIME_LIMIT=None,   # a page's token lasts as long as the sign-in: left open for hours, it still sends
        ENGINE_ENABLED=os.environ.get("SOMELESS_ENGINE") == "1",   # (a new password goes to the engine)
    )
    if test_config:
        app.config.update(test_config)
    data_dir = Path(app.config["DATA_DIR"])
    data_dir.mkdir(parents=True, exist_ok=True)
    app.config["SECRET_KEY"] = _load_secret_key(data_dir)
    app.wsgi_app = accounts.AccountPaths(ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1))   # (/u/<id>/...)
    app.session_interface = Logins()
    csrf = CSRFProtect(app)
    db.init_app(app)
    fingerprint_static_links(app)

    from . import calendar, compose, contacts, dav, mail, news, settings
    app.before_request(_load_mailbox)
    app.before_request(_keep_account_in_address)
    app.jinja_env.globals["account_card"] = accounts.card   # (the account card's list: webmail-top.html)
    app.add_url_rule("/login", "login", login, methods=["GET", "POST"])
    app.add_url_rule("/logout", "logout", logout, methods=["POST"])
    app.add_url_rule("/enter", "enter", enter)
    app.add_url_rule("/sso/<token>", "sso", sso)
    app.add_url_rule("/healthz", "healthz", healthz)
    app.register_blueprint(mail.bp)
    app.register_blueprint(news.bp)
    app.jinja_env.globals["kept_mail"] = mail.kept_mail   # (Disable delete: the delete buttons go)
    app.register_blueprint(compose.bp)
    app.register_blueprint(settings.bp)
    app.jinja_env.globals["picture_of"] = settings.picture_url   # (a mailbox's picture: webmail-top.html)
    app.register_blueprint(contacts.bp)
    app.register_blueprint(calendar.bp)
    app.register_blueprint(dav.bp)
    app.register_blueprint(accounts.bp)
    csrf.exempt(dav.bp)   # (calendar and contacts apps sign in with a password, and have no page to carry a token)
    app.register_error_handler(CSRFError, page_left_open)
    app.add_template_filter(highlight, "highlight")

    @app.after_request
    def not_in_frames(response):
        # nobody wraps the webmail in their page; the reading pane's own frame is the page's
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response

    @app.context_processor
    def inject_globals():
        return {"version": VERSION, "theme": picked_theme(request.cookies), "float_icons": FLOAT_ICONS}

    return app
