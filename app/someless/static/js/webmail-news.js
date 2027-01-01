// New mail without a reload (webmail/news.py): every few seconds the page asks whether anything in
// the mailbox changed, and only then brings its list, counts and folders up to date (new mail at the
// top, what's deleted or moved on another device gone). It asks at once when the tab is come back to,
// when the network is back, and with the Refresh button, then every 3 seconds for 2 minutes (someone
// waiting for a code); after that every 10 while it's in front, and every 30 out of sight. New mail rings (the new-mail sound, unless
// it's switched off in Settings) and shows the computer's own notification, when that's switched on
// and the webmail is out of sight.
//
// Tabs on the same mailbox in one browser share the asking (localStorage, a place per mailbox):
// whichever comes first asks, the others take its answer, and only the one that asked rings. Any tab
// can close: the next one's turn comes by itself. Without localStorage, each tab asks for itself.
(function () {
  var shell = document.querySelector("[data-wm-shell]");
  if (!shell || !window.fetch || !window.wm) return;
  var WAITING = 3000;         // between looks just after the page is opened, come back to or refreshed...
  var WAITS = 120000;         // ...for this long
  var IN_FRONT = 10000;       // then, while it's in front
  var EVERY = 30000;          // and out of sight
  var MOST = 240000;          // between tries while the webmail doesn't answer
  var LONGEST = 15000;        // a look not answered by then is given up
  var FORGOTTEN = 120000;     // nobody looked for this long: a page opened now starts afresh (no ring for old mail)
  var settings = shell.dataset;
  var place = "wm-news:" + settings.mailbox;
  var memory = {};            // what the place holds, when there's no localStorage
  var mine = null;            // where this page's list is
  var looks = 0;              // this page's, answered
  var fails = 0;
  var came = Date.now();      // when the page was opened, come back to or refreshed
  var asking = false;
  var over = false;           // logged out: the next request goes to the login
  var timer = null;
  var refreshTimer = null;
  var sound = null;

  function shared() {
    try {
      return JSON.parse(localStorage.getItem(place)) || {};
    } catch (error) {
      return memory;
    }
  }

  function share(changes) {
    var all = Object.assign({}, shared(), changes);
    memory = all;
    try { localStorage.setItem(place, JSON.stringify(all)); } catch (error) { /* (this tab alone, then) */ }
  }

  // how long ago a tab last asked (a clock set back counts as long ago)
  function age(known) {
    var since = Date.now() - (known.asked || 0);
    return since < 0 ? Infinity : since;
  }

  function ring() {
    if (settings.sound !== "1") return;
    try {
      if (!sound) {
        sound = new Audio(settings.soundUrl);
        sound.preload = "auto";
      }
      sound.currentTime = 0;
      var playing = sound.play();
      if (playing && playing.catch) playing.catch(function () {});   // (before the page was clicked: the browser says no)
    } catch (error) { /* (no sound: never mind) */ }
  }

  // --- whether the mailbox is in front of someone, in this tab or another ---
  function inFront() {
    return document.visibilityState === "visible" && document.hasFocus();
  }

  function sayFront() {
    try {
      if (inFront()) localStorage.setItem(place + ":front", String(Date.now()));
      else localStorage.removeItem(place + ":front");
    } catch (error) { /* (then this tab speaks for itself) */ }
  }

  function seenSomewhere() {
    if (inFront()) return true;
    try {
      return Math.abs(Date.now() - Number(localStorage.getItem(place + ":front") || 0)) < EVERY * 1.5;
    } catch (error) {
      return false;
    }
  }

  function notify(news) {
    if (settings.notify !== "1" || !window.Notification || Notification.permission !== "granted") return;
    if (seenSomewhere()) return;   // (a page shows it already)
    var first = news.messages[0];
    var title = news.count > 1 ? news.count + " new messages" : first.from;
    var body = news.count > 1 ? first.from + ": " + first.subject : first.subject + (first.preview ? "\n" + first.preview : "");
    try {
      var note = new Notification(title, { body: body, icon: settings.iconUrl, tag: "someless-new-mail" });
      note.onclick = function () {
        window.focus();
        var inbox = document.querySelector('[data-wm-folders] .wm-folder[data-folder="inbox"] .wm-folder-link');
        if (inbox && wm.go) wm.go(inbox.href.replace(/\/mail\/inbox$/, "/mail/inbox/" + encodeURIComponent(first.id)));
        note.close();
      };
    } catch (error) { /* (a browser without them) */ }
  }

  // --- the list brought to where the mailbox is ---
  function follow(state) {
    if (over || !state) return;
    looks += 1;
    if (mine === null) {
      mine = state;
      return;
    }
    // (the second look always does: mail that came while the page was still loading)
    if (mine === state && looks !== 2) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(function () {
      if (!wm.list) return;
      wm.list.refresh({ quiet: true }).then(function () {
        mine = state;
      }, function (error) {
        // the folder in sight deleted on another device: the Inbox, saying so
        if (error && error.status === 404) location.assign(wm.root + "/mail/inbox?gone=folder");
      });
    }, 150);
  }

  // --- the looks ---
  function pace() {
    if (!inFront()) return EVERY;
    return Date.now() - came < WAITS ? WAITING : IN_FRONT;
  }

  function next() {
    clearTimeout(timer);
    if (over) return;
    var gap = Math.min(MOST, pace() * Math.pow(2, fails));
    timer = setTimeout(look, Math.max(1000, gap - Math.min(gap, age(shared()))) + Math.random() * gap / 10);
  }

  // the Refresh button's arrows turn once, smoothly, with each look by itself (a click turns them
  // its own way: webmail-list.js)
  var button = document.querySelector("[data-wm-refresh]");
  function turn() {
    if (!button || wm.reduceMotion || document.visibilityState !== "visible" || button.classList.contains("is-turning")) return;
    button.classList.add("is-looking");
  }
  if (button) button.addEventListener("animationend", function (event) {
    if (event.animationName === "spin") button.classList.remove("is-looking");   // (not the click's own glow)
  });

  // fresh: an answer this recent (milliseconds) will do; else the webmail is asked
  function look(fresh) {
    if (over || asking) return;
    sayFront();
    var known = shared();
    if (age(known) < (fresh === undefined ? pace() * 0.8 : fresh)) {
      follow(known.state);
      next();
      return;
    }
    asking = true;
    turn();
    share({ asked: Date.now() });
    var stop = window.AbortController ? new AbortController() : null;
    var late = setTimeout(function () { if (stop) stop.abort(); }, LONGEST);
    var about = known.state ? "?state=" + encodeURIComponent(known.state) + "&since=" + encodeURIComponent(known.since || "") : "";
    fetch(settings.newsUrl + about, { credentials: "same-origin", headers: { Accept: "application/json" }, signal: stop ? stop.signal : undefined })
      .then(function (response) {
        if (response.status === 401) over = true;
        if (!response.ok) throw new Error(String(response.status));
        return response.json();
      })
      .then(function (answer) {
        fails = 0;
        var heard = answer.new && shared().rang === answer.since;   // (two tabs asking at the very same time)
        share({ asked: Date.now(), state: answer.state, since: answer.since, rang: answer.new ? answer.since : shared().rang });
        if (answer.new && !heard) {
          ring();
          notify(answer.new);
        }
        follow(answer.state);
      })
      .catch(function () { fails = Math.min(fails + 1, 6); })
      .then(function () {
        clearTimeout(late);
        asking = false;
        next();
      });
  }

  // another tab asked, and has the answer
  window.addEventListener("storage", function (event) {
    if (event.key !== place || asking) return;
    var known = shared();
    if (known.state && known.state !== mine) follow(known.state);
    next();
  });

  // back to the tab, or the network back: up to date at once
  function again() {
    fails = 0;
    came = Date.now();
    look(WAITING / 2);
  }
  document.addEventListener("visibilitychange", function () {
    sayFront();
    if (document.visibilityState === "visible") again();
  });
  window.addEventListener("online", again);
  window.addEventListener("focus", function () {
    sayFront();
    again();
  });
  window.addEventListener("blur", function () { setTimeout(sayFront, 0); });   // (the message's own frame keeps it in front)
  window.addEventListener("pagehide", function () {
    try { if (inFront()) localStorage.removeItem(place + ":front"); } catch (error) { /* (gone with the tab) */ }
  });

  // the Refresh button brings the list (webmail-list.js); new mail it finds rings as any
  if (button) button.addEventListener("click", function () {
    fails = 0;
    came = Date.now();
    look(0);
  });

  if (age(shared()) > FORGOTTEN) share({ state: null, since: null });
  look();
})();
