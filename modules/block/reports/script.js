Rapport.module("reports", {
  mount: function (el) {
    var served = Rapport.data.report && Rapport.data.report.served;
    var input = el.querySelector(".rp-reports-filter");
    var count = el.querySelector(".rp-reports-count");
    var rows = el.querySelectorAll(".rp-reports-row");
    var groups = el.querySelectorAll(".rp-reports-group");
    var FILTER = "rp-reports-filter", OPEN = "rp-reports-open", VIEWS = "rp-reports-views", STARS = "rp-reports-stars";
    var pending = 0, filtering = false;

    function load(key) {
      try { return sessionStorage.getItem(key); } catch (e) { return null; }
    }
    function save(key, value) {
      try { sessionStorage.setItem(key, value); } catch (e) { /* private mode */ }
    }

    // which groups the reader opened or closed: kept across the reloads that follow a rebuild
    var opened = {};
    try { opened = JSON.parse(load(OPEN) || "{}") || {}; } catch (e) { opened = {}; }
    function restoreGroups() {
      for (var i = 0; i < groups.length; i++) {
        var id = groups[i].getAttribute("data-group");
        groups[i].hidden = false;
        groups[i].open = groups[i].hasAttribute("data-pinned") ||
          (id in opened ? opened[id] : groups[i].getAttribute("data-open") === "1");
      }
    }

    function apply() {
      var words = input.value.toLowerCase().split(/\s+/).filter(Boolean);
      var shown = 0, i;
      filtering = words.length > 0;
      for (i = 0; i < rows.length; i++) {
        var text = rows[i].getAttribute("data-search") || "";
        var ok = words.every(function (w) { return text.indexOf(w) !== -1; });
        rows[i].hidden = !ok;
        if (ok) shown++;
      }
      if (filtering) {         // every match in view: open the groups that have one, hide the others
        for (i = 0; i < groups.length; i++) {
          var any = groups[i].querySelector(".rp-reports-row:not([hidden])");
          groups[i].hidden = !any;
          groups[i].open = !!any;
        }
      } else {
        restoreGroups();
      }
      count.textContent = (filtering ? shown + " of " : "") + rows.length + (rows.length === 1 ? " report" : " reports");
      save(FILTER, input.value);
    }

    function fail(row, err) {
      var box = row.querySelector(".rp-reports-error");
      if (!box) {
        box = document.createElement("div");
        box.className = "rp-reports-error";
        row.appendChild(box);
      }
      box.textContent = err.message || String(err);
    }

    // One tab per report, found again by its name: a report already open in a tab this page
    // opened comes to the front instead of opening twice. window.open("", name) returns that tab
    // without reloading it, or a new blank one. The tab must keep its opener, or the browser
    // won't find it by name; it is a local rapport page, and an opener lets it navigate this
    // page, not read it.
    //
    // A tab shows either the report's served page or its static copy (the server hands that out
    // in a sandbox, so this page can't look inside it, nor read its address). So the page notes
    // what it put in each tab (VIEWS, kept across the reloads that follow a rebuild). A static
    // copy is only read, so a later click or Serve may replace it. A served page is replaced only
    // by the static copy of a report that has stopped serving (its server is gone, the tab shows
    // the last page): a click on that report must show it. Otherwise it is only brought to the
    // front, as it may hold a comment being typed, and reconnects by itself when its server is back.
    function tabName(dir) {
      var h = 5381;
      for (var i = 0; i < dir.length; i++) h = ((h << 5) + h + dir.charCodeAt(i)) | 0;
      return "rapport-" + (h >>> 0).toString(36);
    }
    var views = {};
    try { views = JSON.parse(load(VIEWS) || "{}") || {}; } catch (e) { views = {}; }
    function setView(dir, kind) {
      views[dir] = kind;
      save(VIEWS, JSON.stringify(views));
    }
    function reportTab(row, wanted) {      // wanted: "served" or "static"
      // → {tab, fresh, dir, replace}: fresh is a blank tab still to be pointed at the report
      var dir = row.getAttribute("data-dir") || "";
      var tab = window.open("", tabName(dir));
      if (!tab) return null;       // a popup blocker: the caller falls back
      var fresh;
      try { fresh = tab.location.href === "about:blank"; } catch (e) { fresh = false; }   // another origin: the report
      if (!fresh) tab.focus();
      // the tab this page may point somewhere else: a blank one, a static copy, or the dead served page
      // of a report that isn't serving now, when it is the static copy that is wanted
      return { tab: tab, fresh: fresh, dir: dir,
               replace: fresh || views[dir] === "static" || (wanted === "static" && views[dir] === "served") };
    }

    function act(btn) {
      var what = btn.getAttribute("data-act");
      var row = btn.closest(".rp-reports-row");
      if (what === "star") return star(btn, row);
      // in the click itself: later it'd be a blocked popup. An open tab of a stopped report
      // reconnects by itself once the server is back on its port.
      var open = what === "serve" && row ? reportTab(row, "served") : null;
      var tab = open && open.replace ? open.tab : null;
      btn.disabled = true;
      pending++;
      Rapport.api("reports", "/" + what, { body: row ? { dir: row.getAttribute("data-dir") } : {} }).then(function (res) {
        pending--;
        btn.disabled = false;
        if (tab && res.url) {
          tab.location.href = res.url;
          setView(open.dir, "served");
        } else if (tab && open.fresh) {
          tab.close();
        }
      }, function (err) {
        pending--;
        btn.disabled = false;
        if (tab && open.fresh) tab.close();      // a static copy stays: it is still the report
        if (row) fail(row, err); else window.alert(err.message);
      });
    }

    // Stars: the button changes at once, the request follows, and the rebuild it causes moves the
    // card into (or out of) the Starred group. A change that has been sent but isn't in the page
    // yet is kept (STARS), so a reload from a build that began earlier doesn't show the old state.
    var marks = {};
    try { marks = JSON.parse(load(STARS) || "{}") || {}; } catch (e) { marks = {}; }
    function showStar(row, on) {
      var btn = row.querySelector(".rp-reports-star");
      row.classList.toggle("is-starred", on);
      if (!btn) return;
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.title = on ? "Remove the star" : "Star: keep it at the top";
    }
    function settleStars() {
      var now = Date.now(), i, dir;
      for (dir in marks) if (now - marks[dir].at > 15000) delete marks[dir];
      for (i = 0; i < rows.length; i++) {
        dir = rows[i].getAttribute("data-dir");
        if (!(dir in marks)) continue;
        if (rows[i].classList.contains("is-starred") === marks[dir].on) delete marks[dir];
        else showStar(rows[i], marks[dir].on);
      }
      save(STARS, JSON.stringify(marks));
    }
    function star(btn, row) {
      if (!row || btn.hasAttribute("data-busy")) return;
      var dir = row.getAttribute("data-dir"), on = btn.getAttribute("aria-pressed") !== "true";
      btn.setAttribute("data-busy", "");
      pending++;
      showStar(row, on);
      marks[dir] = { on: on, at: Date.now() };
      save(STARS, JSON.stringify(marks));
      Rapport.api("reports", "/star", { body: { dir: dir, starred: on } }).then(function () {
        pending--;
        btn.removeAttribute("data-busy");
      }, function (err) {
        pending--;
        btn.removeAttribute("data-busy");
        delete marks[dir];
        save(STARS, JSON.stringify(marks));
        showStar(row, !on);
        fail(row, err);
      });
    }

    // A title or picture: the report's tab, if open, else a new one. A report that is serving has its
    // served page brought forward; one that isn't gets its static copy, in that tab. Modifier clicks and
    // middle clicks keep the browser's own.
    el.addEventListener("click", function (ev) {
      var link = ev.target.closest("a.rp-reports-title, a.rp-reports-thumb");
      if (!link || !el.contains(link) || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      var row = link.closest(".rp-reports-row");
      var wanted = row.classList.contains("is-serving") ? "served" : "static";
      var open = reportTab(row, wanted);
      if (!open) return;           // blocked: the link opens a new tab as before
      ev.preventDefault();
      if (open.replace) {
        open.tab.location.href = link.href;
        setView(open.dir, wanted);
      }
    });

    // the hub's "how to keep it" hint: in a browser tab only (an installed app window has done it), until dismissed
    var keep = el.querySelector(".rp-reports-keep"), KEEP = "rp-reports-keep";
    function inApp() {
      return !!window.matchMedia && !window.matchMedia("(display-mode: browser)").matches;
    }
    function dismissed() {
      try { return localStorage.getItem(KEEP) === "dismissed"; } catch (e) { return false; }
    }
    if (keep && served && !inApp() && !dismissed()) keep.hidden = false;
    if (keep) {
      keep.querySelector(".rp-reports-keep-close").addEventListener("click", function () {
        keep.hidden = true;
        try { localStorage.setItem(KEEP, "dismissed"); } catch (e) { /* this view only */ }
      });
    }

    if (served) el.classList.add("is-live");

    // the thumbnails of groups that start closed aren't in the served page: fetched once one opens
    var later = el.querySelectorAll("img[data-later]"), fetched = false;
    function fill() {
      if (fetched || !served || !later.length) return;
      var wanted = false;
      for (var i = 0; i < later.length && !wanted; i++) {
        var group = later[i].closest(".rp-reports-group");
        wanted = !!group && group.open && !group.hidden;
      }
      if (!wanted) return;
      fetched = true;
      Rapport.api("reports", "/thumbs").then(function (res) {
        for (var j = 0; j < later.length; j++) {
          var src = res && res[later[j].closest(".rp-reports-row").getAttribute("data-dir")];
          if (src) {
            later[j].src = src;
            later[j].removeAttribute("data-later");
          }
        }
      }, function () { fetched = false; });      // the next opening asks again
    }
    el.addEventListener("toggle", fill, true);    // toggle doesn't bubble: caught on the way down
    Rapport.busy(function () { return pending > 0; });
    input.value = load(FILTER) || "";
    input.addEventListener("input", apply);
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") { input.value = ""; apply(); }
    });
    el.addEventListener("click", function (ev) {      // the reader's own toggles, not the filter's
      var summary = ev.target.closest(".rp-reports-group > summary");
      if (!summary || filtering) return;
      var group = summary.parentNode;
      if (group.hasAttribute("data-pinned")) { ev.preventDefault(); return; }
      opened[group.getAttribute("data-group")] = !group.open;      // the click toggles it right after
      save(OPEN, JSON.stringify(opened));
    });
    el.addEventListener("click", function (ev) {
      var t = ev.target.closest("[data-act], [data-filter]");
      if (!t || !el.contains(t)) return;
      if (t.hasAttribute("data-filter")) {
        input.value = t.getAttribute("data-filter");
        apply();
        return;
      }
      if (served) act(t);
    });
    settleStars();
    apply();
    fill();
  }
});
