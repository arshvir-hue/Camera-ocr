/* Gate Recognition front end. Plain JavaScript, no external libraries. Times shown in Eastern (America/Toronto). */
(function () {
  "use strict";
  var TZ = "America/Toronto";
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  var fmtTime = new Intl.DateTimeFormat("en-US", { timeZone: TZ, hour: "numeric", minute: "2-digit", second: "2-digit" });
  var fmtDate = new Intl.DateTimeFormat("en-US", { timeZone: TZ, month: "short", day: "numeric" });
  var fmtYmd = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });
  function tET(iso) { return iso ? fmtTime.format(new Date(iso)) + " ET" : ""; }
  function dET(iso) { return iso ? fmtDate.format(new Date(iso)) : ""; }
  function todayET() { return fmtYmd.format(new Date()); }
  function ago(iso) {
    if (!iso) return "never";
    var s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 60) return "just now"; if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago"; return dET(iso);
  }
  function icon(name, cls) { return '<span class="ops-icon' + (cls ? " " + cls : "") + '" aria-hidden="true">' + name + "</span>"; }
  function api(url) {
    return fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" }).then(function (r) {
      if (r.status === 401) { location.href = "/login"; throw new Error("Sign in first."); }
      return r.json().then(function (j) { if (!r.ok) throw new Error(j.error || "The server did not answer. Try again."); return j; });
    });
  }
  function toast(msg) { var t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(toast._t); toast._t = setTimeout(function () { t.hidden = true; }, 2600); }
  function copyText(txt) {
    var done = function () { toast("Copied " + txt); };
    if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(txt).then(done, fallback); } else fallback();
    function fallback() { var ta = document.createElement("textarea"); ta.value = txt; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0"; document.body.appendChild(ta); ta.select(); try { document.execCommand("copy"); done(); } catch (e) { toast("Could not copy. Select the text instead."); } ta.remove(); }
  }
  var TYPE_CHIP = { "Truck + trailer": ["chip--trailer", "local_shipping"], "Truck": ["chip--trailer", "local_shipping"], "Bobtail": ["chip--bobtail", "local_shipping"], "Car": ["chip--car", "directions_car"], "Van": ["chip--car", "airport_shuttle"], "Pickup": ["chip--car", "directions_car"], "Bus": ["chip--car", "airport_shuttle"], "Unknown": ["chip--neutral", "help"] };
  function typeChip(t) { var c = TYPE_CHIP[t] || TYPE_CHIP.Unknown; return '<span class="ops-chip ' + c[0] + '">' + icon(c[1]) + esc(t) + "</span>"; }
  function dirChip(d) { return d === "Inbound" ? '<span class="ops-chip chip--in">' + icon("arrow_downward") + "In</span>" : '<span class="ops-chip chip--out">' + icon("arrow_upward") + "Out</span>"; }
  function confChip(c, short) {
    if (!c || c.value == null) return '<span class="ops-chip chip--neutral">' + icon("help") + (short ? "" : "Not sure") + "</span>";
    var p = Math.round(c.value * 100) + "%";
    if (c.level === "high") return '<span class="ops-chip chip--high" title="High confidence">' + icon("check_circle") + (short ? p : "High " + p) + "</span>";
    if (c.level === "medium") return '<span class="ops-chip chip--medium" title="Medium confidence">' + icon("warning") + (short ? p : "Check " + p) + "</span>";
    return '<span class="ops-chip chip--low" title="Low confidence - needs review">' + icon("error") + (short ? p : "Low " + p) + "</span>";
  }
  function statusChip(s) { var cls = s === "Online" ? "chip--high" : (s === "Offline" ? "chip--low" : "chip--medium"); var d = s === "Online" ? "dot--on" : (s === "Offline" ? "dot--off" : "dot--part"); return '<span class="ops-chip ' + cls + '"><span class="dot ' + d + '"></span>' + esc(s) + "</span>"; }
  function v(x) { return x ? '<span class="val">' + esc(x) + "</span>" : '<span class="val val--empty">-</span>'; }
  function stateHtml(kind, title, body, retry) {
    var ic = kind === "error" ? "error" : (kind === "empty" ? "search" : "info");
    return '<div class="state state--' + kind + '">' + icon(ic) + "<h3>" + esc(title) + "</h3><p>" + esc(body || "") + "</p>" + (retry ? '<button class="ops-button ops-button--compact" type="button" data-retry>Try again</button>' : "") + "</div>";
  }

  // ------------------------------------------------------------------ routing
  var timers = [];
  function clearTimers() { timers.forEach(function (t) { clearInterval(t); }); timers = []; }
  function parseHash() {
    var h = location.hash.replace(/^#\/?/, ""); var parts = h.split("?"); var page = parts[0] || "captures";
    var p = new URLSearchParams(parts[1] || ""); return { page: page, params: p };
  }
  function setHash(page, params, replace) {
    var s = params.toString(); var h = "#/" + page + (s ? "?" + s : "");
    if (replace) history.replaceState(null, "", h); else location.hash = h;
  }
  var current = null;
  function route() {
    var r = parseHash();
    $$(".rail__item").forEach(function (a) { if (a.getAttribute("data-nav") === r.page) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
    var titles = { captures: "Truck and Trailer List", live: "Live gates", yards: "Yards and lanes", system: "System" };
    $("#page-title").textContent = titles[r.page] || titles.captures;
    document.title = (titles[r.page] || "Gate Recognition") + " - Gate Recognition";
    $("#search-form").style.visibility = r.page === "captures" ? "visible" : "hidden";
    $("#export").style.display = r.page === "captures" ? "" : "none";
    if (current !== r.page) { clearTimers(); current = r.page; ({ live: Live, yards: Yards, system: System }[r.page] || Captures).mount(r.params); }
    else if (r.page === "captures") Captures.update(r.params);
  }
  window.addEventListener("hashchange", route);
  var refreshHandler = function () {};
  $("#refresh").addEventListener("click", function () { refreshHandler(); });
  function setUpdated(iso, stale) { var u = $("#updated"); u.textContent = "Updated " + (iso ? tET(iso) : "-"); u.classList.toggle("is-stale", !!stale); u.title = stale ? "The newest data is old. Check the System page." : ""; }

  // ------------------------------------------------------------------ Captures
  var Captures = (function () {
    var st = { items: [], total: 0, offset: 0, loading: false, params: null, firstId: null, lastLoad: 0 };
    var FILTER_KEYS = ["q", "from", "to", "lane", "direction", "type", "review", "yard"];
    function qsFrom(p, offset) {
      var q = new URLSearchParams();
      FILTER_KEYS.forEach(function (k) { if (p.get(k)) q.set(k, p.get(k)); });
      if (!p.has("from") && !p.has("to")) { q.set("from", todayET()); q.set("to", todayET()); }
      if (!q.get("yard")) q.set("yard", "Main yard"); q.set("offset", offset || 0); q.set("limit", 50); return q;
    }
    function filtersHtml(p) {
      var t = todayET(); var from = p.has("from") ? p.get("from") : t; var to = p.has("to") ? p.get("to") : t;
      var lane = p.get("lane") || ""; var type = p.get("type") || "";
      var seg = function (val, label, ic) { return '<button type="button" data-type="' + esc(val) + '" aria-pressed="' + (type === val) + '">' + (ic ? icon(ic) : "") + esc(label) + "</button>"; };
      return '<form class="filters" id="filters" aria-label="Filters">' +
        '<div class="field field--date"><label for="f-from">From</label><input class="ops-control" type="date" id="f-from" value="' + esc(from) + '"></div>' +
        '<div class="field field--date"><label for="f-to">To</label><input class="ops-control" type="date" id="f-to" value="' + esc(to) + '"></div>' +
        '<div class="field"><label for="f-lane">Lane</label><select class="ops-control" id="f-lane"><option value="">All lanes</option><option value="entry"' + (lane === "entry" ? " selected" : "") + '>Entry</option><option value="exit"' + (lane === "exit" ? " selected" : "") + ">Exit</option></select></div>" +
        '<div class="field"><label for="f-dir">Direction</label><select class="ops-control" id="f-dir"><option value="">In and out</option><option value="inbound"' + (p.get("direction") === "inbound" ? " selected" : "") + '>In</option><option value="outbound"' + (p.get("direction") === "outbound" ? " selected" : "") + ">Out</option></select></div>" +
        '<div class="field"><span class="field__label" id="f-type-l">Vehicle type</span><div class="seg" role="group" aria-labelledby="f-type-l">' + seg("", "All") + seg("Trucks", "Trucks", "local_shipping") + seg("Truck + trailer", "With trailer") + seg("Bobtail", "Bobtail") + seg("Cars & vans", "Cars & vans", "directions_car") + "</div></div>" +
        '<label class="switch"><input type="checkbox" id="f-review"' + (p.get("review") ? " checked" : "") + ">Needs review</label>" +
        '<div class="filters__end"><span class="count" id="count"></span><button type="button" class="ops-button ops-button--compact ops-button--text" id="f-clear">Clear filters</button></div></form>';
    }
    function tableHtml() {
      return '<section class="ops-card table-card" aria-label="Vehicles"><div class="table-scroll" id="tscroll"><table class="ops-table"><thead><tr>' +
        '<th class="col-thumb"><span class="sr-only">Picture</span></th><th>Time</th><th class="col-hide-sm">Lane</th><th>Direction</th><th>Type</th><th>Truck plate</th><th class="col-hide-md">Truck unit #</th><th>Trailer plate</th><th class="col-hide-md">Trailer unit #</th><th class="col-hide-md">Company</th><th>Confidence</th>' +
        '</tr></thead><tbody id="rows"></tbody></table><div class="table-foot" id="tfoot"></div></div></section>';
    }
    function skeleton() { var s = ""; for (var i = 0; i < 8; i++) { s += '<tr class="sk-row">'; for (var j = 0; j < 11; j++) s += '<td><div class="ops-skeleton sk" style="width:' + (j === 0 ? 84 : 60) + 'px;height:' + (j === 0 ? 44 : 14) + 'px"></div></td>'; s += "</tr>"; } return s; }
    function rowHtml(r, isNew) {
      return '<tr tabindex="0" data-id="' + esc(r.id) + '"' + (isNew ? ' class="is-new"' : "") + ' aria-label="' + esc((r.truck_plate || r.truck_unit || "Vehicle") + " at " + tET(r.time)) + '">' +
        '<td class="col-thumb">' + (r.thumbnail ? '<img class="thumb" loading="lazy" src="' + esc(r.thumbnail) + '" alt="">' : '<div class="thumb thumb--empty">' + icon("image") + "</div>") + "</td>" +
        '<td class="time">' + esc(tET(r.time).replace(" ET", "")) + "<small>" + esc(dET(r.time)) + " ET</small></td>" +
        '<td class="col-hide-sm">' + esc(r.lane) + "</td><td>" + dirChip(r.direction) + "</td><td>" + typeChip(r.type) + "</td>" +
        "<td>" + v(r.truck_plate) + (r.truck_plate_2 ? '<br><span class="mono" title="Second plate' + (r.truck_plate_2_region ? " (" + esc(r.truck_plate_2_region) + ")" : "") + '">' + esc(r.truck_plate_2) + "</span>" : "") + '</td><td class="col-hide-md">' + v(r.truck_unit) + "</td><td>" + v(r.trailer_plate) + '</td><td class="col-hide-md">' + v(r.trailer_unit) + "</td>" +
        '<td class="col-hide-md company">' + (r.company ? esc(r.company) : '<span class="val--empty">-</span>') + "</td><td>" + confChip(r.confidence) + "</td></tr>";
    }
    function foot() {
      var f = $("#tfoot"); if (!f) return;
      if (st.loading && st.items.length) { f.innerHTML = '<span class="count">Loading more...</span>'; return; }
      if (st.items.length < st.total) f.innerHTML = '<button type="button" class="ops-button ops-button--compact" id="more">Show more</button><span class="count">' + st.items.length + " of " + st.total + "</span>";
      else f.innerHTML = st.total ? '<span class="count">All ' + st.total + " vehicles shown</span>" : "";
      $("#count").textContent = st.total + (st.total === 1 ? " vehicle" : " vehicles");
    }
    function load(append) {
      if (st.loading) return; st.loading = true;
      var off = append ? st.items.length : 0; var tb = $("#rows");
      if (!append && !st.items.length) tb.innerHTML = skeleton();
      foot();
      var t0 = performance.now();
      api("/api/captures?" + qsFrom(st.params, off).toString()).then(function (d) {
        st.loading = false; st.total = d.total; st.lastLoad = Date.now();
        var stale = d.updated && (Date.now() - new Date(d.updated).getTime() > 10 * 60 * 1000);
        setUpdated(d.updated, stale);
        if (append) { st.items = st.items.concat(d.items); tb.insertAdjacentHTML("beforeend", d.items.map(function (r) { return rowHtml(r); }).join("")); }
        else {
          var known = {}; st.items.forEach(function (r) { known[r.id] = 1; }); var had = st.items.length > 0;
          st.items = d.items;
          tb.innerHTML = d.items.length ? d.items.map(function (r) { return rowHtml(r, had && !known[r.id]); }).join("") : '<tr><td colspan="11">' + stateHtml("empty", "No vehicles match", "Try another date or clear the filters.") + "</td></tr>";
        }
        foot(); window.__lastListMs = Math.round(performance.now() - t0);
      }).catch(function (e) {
        st.loading = false;
        if (!st.items.length) tb.innerHTML = '<tr><td colspan="11">' + stateHtml("error", "Could not load vehicles", e.message, true) + "</td></tr>";
        else toast("Could not refresh: " + e.message);
        foot();
      });
    }
    function readFilters() {
      var p = new URLSearchParams(); var q = $("#q").value.trim(); if (q) p.set("q", q);
      p.set("from", $("#f-from").value); p.set("to", $("#f-to").value);
      if ($("#f-lane").value) p.set("lane", $("#f-lane").value);
      if ($("#f-dir").value) p.set("direction", $("#f-dir").value);
      var t = $(".seg button[aria-pressed=true]"); if (t && t.getAttribute("data-type")) p.set("type", t.getAttribute("data-type"));
      if ($("#f-review").checked) p.set("review", "1");
      var id = parseHash().params.get("id"); if (id) p.set("id", id);
      var ys = $("#yard"); if (ys && ys.value) p.set("yard", ys.value);
      return p;
    }
    function mount(params) {
      var main = $("#main"); main.className = "content content--fixed";
      main.innerHTML = filtersHtml(params) + tableHtml();
      $("#q").value = params.get("q") || "";
      st.items = []; st.params = params;
      var f = $("#filters");
      f.addEventListener("change", function () { setHash("captures", readFilters(), true); update(readFilters()); });
      f.addEventListener("submit", function (e) { e.preventDefault(); });
      $$(".seg button", f).forEach(function (b) { b.addEventListener("click", function () { $$(".seg button", f).forEach(function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); }); setHash("captures", readFilters(), true); update(readFilters()); }); });
      $("#f-clear").addEventListener("click", function () { $("#q").value = ""; var p = new URLSearchParams(); setHash("captures", p, true); mount(p); });
      var tb = $("#rows");
      tb.addEventListener("click", function (e) { var tr = e.target.closest("tr[data-id]"); if (tr) openViewer(tr.getAttribute("data-id")); });
      tb.addEventListener("keydown", function (e) {
        var tr = e.target.closest("tr[data-id]"); if (!tr) return;
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openViewer(tr.getAttribute("data-id")); }
        if (e.key === "ArrowDown" && tr.nextElementSibling) { e.preventDefault(); tr.nextElementSibling.focus(); }
        if (e.key === "ArrowUp" && tr.previousElementSibling) { e.preventDefault(); tr.previousElementSibling.focus(); }
      });
      $("#main").addEventListener("click", function (e) { if (e.target.id === "more") load(true); if (e.target.hasAttribute && e.target.hasAttribute("data-retry")) load(false); });
      var sc = $("#tscroll");
      sc.addEventListener("scroll", function () { if (sc.scrollTop + sc.clientHeight > sc.scrollHeight - 300 && st.items.length < st.total) load(true); });
      refreshHandler = function () { load(false); };
      $("#export").onclick = function () { this.href = "/api/captures.csv?" + qsFrom(st.params, 0).toString(); };
      load(false);
      timers.push(setInterval(function () { if (!document.hidden && $("#sheet").hidden && sc.scrollTop < 40 && !st.loading) load(false); }, 10000));
      if (params.get("id")) openViewer(params.get("id"), true);
    }
    function update(params) {
      var key = function (p) { return FILTER_KEYS.map(function (k) { return p.get(k) || ""; }).join("|"); };
      var changed = key(params) !== key(st.params || new URLSearchParams());
      st.params = params;
      if (changed) { st.items = []; $("#tscroll").scrollTop = 0; load(false); }
      if (params.get("id") && $("#sheet").hidden) openViewer(params.get("id"), true);
      if (!params.get("id") && !$("#sheet").hidden) closeViewer(true);
    }
    var qTimer;
    $("#q").addEventListener("input", function () { clearTimeout(qTimer); qTimer = setTimeout(function () { if (current !== "captures") return; var p = readFilters(); setHash("captures", p, true); update(p); }, 250); });
    $("#search-form").addEventListener("submit", function (e) { e.preventDefault(); });
    return { mount: mount, update: update };
  })();

  // ------------------------------------------------------------------ Vehicle viewer
  var viewer = { id: null, data: null, pic: 0, trigger: null, z: 1, x: 0, y: 0, tab: "pictures", clip: 0, raf: 0, dets: null };
  function openViewer(id, fromHash) {
    viewer.trigger = document.activeElement; viewer.id = id; viewer.pic = 0; viewer.clip = 0; viewer.tab = "pictures";
    var sh = $("#sheet"); sh.hidden = false; $("#scrim").hidden = false;
    sh.innerHTML = '<div class="sheet__head"><h2 class="sheet__title ops-display" id="sheet-title">Loading vehicle...</h2><span class="spacer"></span><button class="ops-icon-button ops-state" type="button" data-close aria-label="Close">' + icon("close") + '</button></div><div class="state"><div class="ops-skeleton" style="width:60%;height:280px"></div></div>';
    $("[data-close]", sh).focus();
    if (!fromHash) { var p = parseHash().params; p.set("id", id); setHash("captures", p, true); }
    api("/api/captures/" + encodeURIComponent(id)).then(function (d) { if (viewer.id !== id) return; viewer.data = d; renderViewer(); })
      .catch(function (e) { if (viewer.id !== id) return; var st = sh.querySelector(".state"); var html = stateHtml("error", "Could not open this vehicle", e.message); if (st) st.outerHTML = html; else sh.insertAdjacentHTML("beforeend", html); if (window.console) console.error("vehicle viewer", e); });
  }
  function closeViewer(fromHash) {
    stopVideo(); var sh = $("#sheet"); sh.hidden = true; sh.innerHTML = ""; $("#scrim").hidden = true; viewer.id = null;
    if (!fromHash) { var p = parseHash().params; p.delete("id"); p.delete("tab"); setHash("captures", p, true); }
    if (viewer.trigger && viewer.trigger.focus) viewer.trigger.focus();
  }
  $("#scrim").addEventListener("click", function () { closeViewer(); });
  function renderViewer() {
    var d = viewer.data; var sh = $("#sheet");
    ["pictures", "clips", "fields", "other_text"].forEach(function (k) { if (!Array.isArray(d[k])) d[k] = []; });
    d.fields.forEach(function (f) { if (f && !Array.isArray(f.pictures)) f.pictures = []; if (f && !Array.isArray(f.cameras)) f.cameras = []; });
    var title = d.truck_plate || d.truck_unit || d.trailer_plate || d.trailer_unit || "Vehicle";
    sh.innerHTML = '<div class="sheet__head"><div><h2 class="sheet__title ops-display" id="sheet-title"><span class="mono">' + esc(title) + '</span></h2><div class="sheet__meta">' + esc(tET(d.time)) + " &middot; " + esc(dET(d.time)) + " &middot; " + esc(d.yard) + " " + esc(d.lane) + " gate " + dirChip(d.direction) + typeChip(d.type) + confChip(d.confidence) + "</div></div>" +
      '<span class="spacer"></span><a class="ops-button ops-button--compact ops-button--primary" href="' + esc(d.zip) + '" download>' + icon("folder_zip") + "Download all (zip)</a>" +
      '<button class="ops-icon-button ops-state" type="button" data-close aria-label="Close">' + icon("close") + "</button></div>" +
      '<div class="sheet__body"><section class="media" aria-label="Pictures and video"><div class="tabs" role="tablist">' +
      '<button class="tab" role="tab" id="tab-pictures" aria-controls="panel-media" data-tab="pictures">' + icon("photo_library") + 'Pictures <span class="badge">' + d.pictures.length + "</span></button>" +
      '<button class="tab" role="tab" id="tab-video" aria-controls="panel-media" data-tab="video">' + icon("videocam") + 'Video <span class="badge">' + d.clips.length + "</span></button></div>" +
      '<div class="panel" id="panel-media" role="tabpanel"></div></section>' +
      '<section class="facts" aria-label="What we read">' + factsHtml(d) + "</section></div>";
    $$(".tab", sh).forEach(function (b) { b.addEventListener("click", function () { showTab(b.getAttribute("data-tab")); }); });
    sh.addEventListener("click", function (e) {
      var c = e.target.closest("[data-copy]"); if (c) copyText(c.getAttribute("data-copy"));
      if (e.target.closest("[data-close]")) closeViewer();
      var pj = e.target.closest("[data-pic]"); if (pj) { showTab("pictures"); setPic(+pj.getAttribute("data-pic")); }
    });
    var wantTab = parseHash().params.get("tab");
    showTab(wantTab === "video" || wantTab === "pictures" ? wantTab : (d.pictures.length || !d.clips.length ? "pictures" : "video"));
    $("[data-close]", sh).focus();
  }
  function factsHtml(d) {
    var s = '<div class="facts__section"><h3 class="ops-display">What we read</h3>';
    d.fields.forEach(function (f) {
      var firstPic = -1;
      if (f.pictures.length) { for (var i = 0; i < d.pictures.length; i++) if (d.pictures[i].url === f.pictures[0].url) { firstPic = i; break; } }
      s += '<div class="fact"><span class="fact__label">' + esc(f.label) + '</span><span class="fact__value">' + (f.value ? '<span class="val' + (f.key === "company" || f.key === "vehicle_type" ? " val--text" : "") + '">' + esc(f.value) + "</span>" : '<span class="val val--empty">Not read</span>') +
        (f.value && f.copy ? '<button class="ops-icon-button copy" type="button" data-copy="' + esc(f.value) + '" aria-label="Copy ' + esc(f.label) + '" title="Copy">' + icon("content_copy") + "</button>" : "") + "</span>" +
        "<span>" + (f.value && f.key !== "vehicle_type" ? confChip(f.confidence) : "") + "</span>" +
        (f.value && f.cameras.length ? '<span class="fact__from">Seen by ' + esc(f.cameras.join(", ")) + (firstPic >= 0 ? ' &middot; <a href="#" data-pic="' + firstPic + '" onclick="return false">Show picture</a>' : "") + "</span>" : "") + "</div>";
    });
    s += "</div>";
    s += '<div class="facts__section"><h3 class="ops-display">Other text read</h3>';
    if (d.other_text.length) s += '<ul class="other">' + d.other_text.map(function (o) { return '<li><span class="mono">' + esc(o.text) + "</span><small>" + esc(o.field) + " &middot; " + esc(o.where) + "</small></li>"; }).join("") + "</ul>";
    else s += '<p class="ops-section__helper">No other text was read for this vehicle.</p>';
    s += '</div><div class="facts__section"><h3 class="ops-display">Details</h3><dl class="kv"><dt>Capture ID</dt><dd class="mono">' + esc(d.id) + "</dd><dt>Cameras that saw it</dt><dd>" + esc(d.cameras) + "</dd><dt>Status</dt><dd>" + (d.final ? "Finished" : "Still reading") + "</dd></dl></div>";
    return s;
  }
  function showTab(t) {
    stopVideo(); viewer.tab = t;
    var hp = parseHash(); if (hp.page === "captures" && hp.params.get("id")) { if (t === "video") hp.params.set("tab", "video"); else hp.params.delete("tab"); setHash("captures", hp.params, true); }
    $$("#sheet .tab").forEach(function (b) { b.setAttribute("aria-selected", b.getAttribute("data-tab") === t ? "true" : "false"); });
    var p = $("#panel-media"); p.setAttribute("aria-labelledby", "tab-" + t);
    if (t === "pictures") renderPictures(p); else renderVideo(p);
  }
  // ---- pictures with zoom / pan / arrow keys
  function renderPictures(p) {
    var d = viewer.data;
    if (!d.pictures.length) { p.innerHTML = stateHtml("empty", "No pictures saved", "The cameras did not save a picture for this vehicle."); return; }
    p.innerHTML = '<div class="stage" id="stage" tabindex="0" aria-label="Picture. Use arrow keys for next and previous, plus and minus to zoom."><div class="stage__inner" id="sinner"><img id="simg" alt=""><div class="stage__box" id="sbox" hidden></div></div>' +
      '<div class="stage__tools"><button class="ops-icon-button" type="button" id="zin" aria-label="Zoom in">' + icon("zoom_in") + '</button><button class="ops-icon-button" type="button" id="zout" aria-label="Zoom out">' + icon("zoom_out") + '</button><button class="ops-icon-button" type="button" id="zfit" aria-label="Fit to screen">' + icon("fit_screen") + "</button></div>" +
      '<button class="ops-icon-button stage__nav stage__nav--prev" type="button" id="pprev" aria-label="Previous picture">' + icon("chevron_left") + '</button><button class="ops-icon-button stage__nav stage__nav--next" type="button" id="pnext" aria-label="Next picture">' + icon("chevron_right") + "</button>" +
      '<div class="stage__caption" id="scap"></div><div class="stage__count" id="scount"></div></div>' +
      '<div class="filmstrip" role="list">' + d.pictures.map(function (x, i) { return '<button class="film" type="button" role="listitem" data-film="' + i + '"><img loading="lazy" src="' + esc(x.thumb) + '" alt=""><span>' + esc(x.title) + "</span></button>"; }).join("") + "</div>";
    var stage = $("#stage");
    $("#pprev").onclick = function () { setPic(viewer.pic - 1); }; $("#pnext").onclick = function () { setPic(viewer.pic + 1); };
    $("#zin").onclick = function () { zoomAt(1.4); }; $("#zout").onclick = function () { zoomAt(1 / 1.4); }; $("#zfit").onclick = fit;
    $$(".film", p).forEach(function (b) { b.onclick = function () { setPic(+b.getAttribute("data-film")); }; });
    stage.addEventListener("wheel", function (e) { e.preventDefault(); var r = stage.getBoundingClientRect(); zoomAt(e.deltaY < 0 ? 1.2 : 1 / 1.2, e.clientX - r.left, e.clientY - r.top); }, { passive: false });
    var drag = null;
    stage.addEventListener("pointerdown", function (e) { if (e.target.closest("button")) return; drag = { x: e.clientX, y: e.clientY, ox: viewer.x, oy: viewer.y }; stage.setPointerCapture(e.pointerId); stage.classList.add("is-dragging"); });
    stage.addEventListener("pointermove", function (e) { if (!drag) return; viewer.x = drag.ox + e.clientX - drag.x; viewer.y = drag.oy + e.clientY - drag.y; apply(); });
    stage.addEventListener("pointerup", function () { drag = null; stage.classList.remove("is-dragging"); });
    stage.addEventListener("dblclick", function (e) { var r = stage.getBoundingClientRect(); zoomAt(2, e.clientX - r.left, e.clientY - r.top); });
    $("#simg").addEventListener("load", fit);
    setPic(viewer.pic || 0);
    stage.focus();
  }
  function setPic(i) {
    var d = viewer.data; if (!d || !d.pictures.length || !$("#simg")) return;
    viewer.pic = (i + d.pictures.length) % d.pictures.length; var x = d.pictures[viewer.pic];
    $("#simg").src = x.url; $("#scap").textContent = x.title + (x.kind === "read" ? " - " + x.camera : "");
    $("#scount").textContent = (viewer.pic + 1) + " / " + d.pictures.length;
    var b = $("#sbox"); if (x.box) { b.hidden = false; b.style.left = x.box[0] * 100 + "%"; b.style.top = x.box[1] * 100 + "%"; b.style.width = (x.box[2] - x.box[0]) * 100 + "%"; b.style.height = (x.box[3] - x.box[1]) * 100 + "%"; } else b.hidden = true;
    $$(".film").forEach(function (f) { f.setAttribute("aria-current", +f.getAttribute("data-film") === viewer.pic ? "true" : "false"); });
    var cur = $('.film[data-film="' + viewer.pic + '"]'); if (cur) cur.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  function fit() {
    var st = $("#stage"), img = $("#simg"); if (!st || !img || !img.naturalWidth) return;
    var sw = st.clientWidth, sh = st.clientHeight, iw = img.naturalWidth, ih = img.naturalHeight;
    img.style.width = iw + "px"; img.style.height = ih + "px";
    viewer.z = Math.min(sw / iw, sh / ih); viewer.x = (sw - iw * viewer.z) / 2; viewer.y = (sh - ih * viewer.z) / 2; apply();
    var x = viewer.data.pictures[viewer.pic];
    if (x && x.box && x.kind === "read") { var bw = (x.box[2] - x.box[0]) * iw, bh = (x.box[3] - x.box[1]) * ih; if (bw * viewer.z < 60) { var z = Math.min(4 * viewer.z, Math.min(sw / iw, sh / ih) * 3); var cx = (x.box[0] + x.box[2]) / 2 * iw, cy = (x.box[1] + x.box[3]) / 2 * ih; viewer.z = z; viewer.x = sw / 2 - cx * z; viewer.y = sh / 2 - cy * z; apply(); } }
  }
  function zoomAt(f, cx, cy) {
    var st = $("#stage"); if (!st) return; if (cx == null) { cx = st.clientWidth / 2; cy = st.clientHeight / 2; }
    var nz = Math.max(0.05, Math.min(12, viewer.z * f)); var k = nz / viewer.z;
    viewer.x = cx - (cx - viewer.x) * k; viewer.y = cy - (cy - viewer.y) * k; viewer.z = nz; apply();
  }
  function apply() { var el = $("#sinner"); if (el) el.style.transform = "translate(" + viewer.x + "px," + viewer.y + "px) scale(" + viewer.z + ")"; var b = $("#sbox"); if (b) b.style.borderWidth = Math.max(1, 3 / viewer.z) + "px"; }
  // ---- video with boxes drawn on a canvas, synced to currentTime
  function renderVideo(p) {
    var d = viewer.data;
    if (!d.clips.length) { p.innerHTML = stateHtml("empty", "No video yet", "Video is saved about a minute after the vehicle passes. Check again shortly."); return; }
    p.innerHTML = '<div class="filmstrip" role="list" aria-label="Clips">' + d.clips.map(function (c, i) { return '<button class="film" type="button" role="listitem" data-clip="' + i + '"><img loading="lazy" src="' + esc(c.poster) + '" alt=""><span>' + esc(c.camera) + " &middot; " + esc(c.field) + "</span></button>"; }).join("") + "</div>" +
      '<div class="player" id="player"><video id="vid" playsinline preload="metadata" aria-label="Vehicle video"></video><canvas id="vcan"></canvas></div>' +
      '<div class="controls"><button class="ops-icon-button" type="button" id="vstepb" aria-label="Back one picture" title="Back one picture">' + icon("skip_previous") + '</button>' +
      '<button class="ops-icon-button" type="button" id="vplay" aria-label="Play">' + icon("play_arrow") + '</button>' +
      '<button class="ops-icon-button" type="button" id="vstepf" aria-label="Forward one picture" title="Forward one picture">' + icon("skip_next") + "</button>" +
      '<span class="time-read" id="vtime">0:00 / 0:00</span><label for="vseek" class="sr-only">Position</label><input type="range" id="vseek" min="0" max="1000" value="0">' +
      '<label for="vspeed" class="sr-only">Speed</label><select class="ops-control" id="vspeed"><option value="0.25">0.25x</option><option value="0.5">0.5x</option><option value="1" selected>1x</option><option value="1.5">1.5x</option><option value="2">2x</option></select>' +
      '<label class="switch"><input type="checkbox" id="vboxes" checked>Show boxes</label>' +
      '<a class="ops-button ops-button--compact ops-button--neutral" id="vdl" download>' + icon("download") + "Download clip</a></div>" +
      '<div class="helper" id="vnote"></div>';
    $$("[data-clip]", p).forEach(function (b) { b.onclick = function () { setClip(+b.getAttribute("data-clip")); }; });
    var hc = +(parseHash().params.get("clip") || 0); if (hc && hc < d.clips.length) viewer.clip = hc;
    var vid = $("#vid");
    $("#vplay").onclick = function () { if (vid.paused) vid.play(); else vid.pause(); };
    vid.addEventListener("play", function () { $("#vplay").innerHTML = icon("pause"); $("#vplay").setAttribute("aria-label", "Pause"); loop(); });
    vid.addEventListener("pause", function () { $("#vplay").innerHTML = icon("play_arrow"); $("#vplay").setAttribute("aria-label", "Play"); draw(); });
    vid.addEventListener("timeupdate", function () { tick(); if (vid.paused) draw(); });
    vid.addEventListener("seeked", draw);
    vid.addEventListener("loadedmetadata", function () { vid.playbackRate = +$("#vspeed").value; var hp = parseHash().params; if (hp.get("at") && !viewer.atDone) { viewer.atDone = true; vid.currentTime = +hp.get("at") || 0; } sizeCanvas(); tick(); draw(); });
    $("#vspeed").onchange = function () { vid.playbackRate = +this.value; };
    $("#vseek").oninput = function () { if (vid.duration) vid.currentTime = this.value / 1000 * vid.duration; };
    var step = function (dir) { vid.pause(); var c = d.clips[viewer.clip]; var fps = (c && c.fps) || 2; vid.currentTime = Math.max(0, Math.min(vid.duration || 0, vid.currentTime + dir / fps)); };
    $("#vstepb").onclick = function () { step(-1); }; $("#vstepf").onclick = function () { step(1); };
    $("#vboxes").onchange = draw;
    window.addEventListener("resize", sizeCanvas);
    setClip(viewer.clip || 0);
  }
  function fmtS(s) { s = Math.max(0, s || 0); return Math.floor(s / 60) + ":" + ("0" + Math.floor(s % 60)).slice(-2) + "." + Math.floor((s % 1) * 10); }
  function tick() { var vid = $("#vid"); if (!vid) return; $("#vtime").textContent = fmtS(vid.currentTime) + " / " + fmtS(vid.duration); if (vid.duration) $("#vseek").value = Math.round(vid.currentTime / vid.duration * 1000); }
  function setClip(i) {
    var d = viewer.data; viewer.clip = i; var c = d.clips[i]; var vid = $("#vid");
    $$("[data-clip]").forEach(function (b) { b.setAttribute("aria-current", +b.getAttribute("data-clip") === i ? "true" : "false"); });
    vid.src = c.url; vid.poster = c.poster; $("#vdl").href = c.url;
    viewer.dets = null; var note = $("#vnote");
    note.textContent = c.camera + " - " + c.field + (c.value ? ": " + c.value : "") + ". The read is also printed in the video.";
    api(c.detections).then(function (dd) {
      if (viewer.clip !== i) return; viewer.dets = dd; draw();
      if (!dd.frames || !dd.frames.length) note.textContent += " Moving boxes are not available for this clip.";
      else if (dd.source === "read box only") note.textContent += " Only the read box is drawn for this clip.";
    }).catch(function () { note.textContent += " Moving boxes could not be loaded."; });
  }
  function sizeCanvas() {
    var vid = $("#vid"), cv = $("#vcan"), pl = $("#player"); if (!vid || !cv || !vid.videoWidth) return;
    var ew = vid.clientWidth, eh = vid.clientHeight, s = Math.min(ew / vid.videoWidth, eh / vid.videoHeight);
    var w = vid.videoWidth * s, h = vid.videoHeight * s;
    cv.style.left = (ew - w) / 2 + "px"; cv.style.top = (eh - h) / 2 + "px"; cv.style.width = w + "px"; cv.style.height = h + "px";
    cv.width = Math.round(w * devicePixelRatio); cv.height = Math.round(h * devicePixelRatio); draw();
  }
  function cssVar(n) { return getComputedStyle(document.documentElement).getPropertyValue(n).trim(); }
  function drawBoxes(ctx, w, h, boxes) {
    var col = { Read: cssVar("--gr-box-read"), Plate: cssVar("--gr-box-plate"), Vehicle: cssVar("--gr-box-vehicle") };
    ctx.lineWidth = Math.max(2, w / 400); ctx.font = "500 " + Math.max(12, Math.round(w / 55)) + "px Roboto, Arial, sans-serif"; ctx.textBaseline = "bottom";
    boxes.forEach(function (b) {
      var x = b.box[0] * w, y = b.box[1] * h, bw = (b.box[2] - b.box[0]) * w, bh = (b.box[3] - b.box[1]) * h; var c = col[b.kind] || col.Read;
      ctx.strokeStyle = c; ctx.strokeRect(x, y, bw, bh);
      if (b.label) { var tw = ctx.measureText(b.label).width + 8, th = Math.max(16, Math.round(w / 45)); var ty = y > th ? y : y + bh + th; ctx.fillStyle = c; ctx.fillRect(x, ty - th, tw, th); ctx.fillStyle = cssVar("--ops-grey-900"); ctx.fillText(b.label, x + 4, ty - 2); }
    });
  }
  function draw() {
    var vid = $("#vid"), cv = $("#vcan"); if (!vid || !cv) return; var ctx = cv.getContext("2d"); ctx.clearRect(0, 0, cv.width, cv.height);
    if (!$("#vboxes").checked || !viewer.dets || !viewer.dets.frames) return;
    var t = vid.currentTime, fr = viewer.dets.frames, best = null, bd = 1e9, reads = [];
    for (var i = 0; i < fr.length; i++) { var dd = Math.abs(fr[i].t - t); if (fr[i].read) { if (dd <= 0.15) reads = fr[i].boxes; continue; } if (dd < bd) { bd = dd; best = fr[i]; } }
    var boxes = (best && bd < 0.6 ? best.boxes : []).concat(reads);
    drawBoxes(ctx, cv.width, cv.height, boxes);
  }
  function loop() { cancelAnimationFrame(viewer.raf); var vid = $("#vid"); if (!vid || vid.paused) return; draw(); viewer.raf = requestAnimationFrame(loop); }
  function stopVideo() { cancelAnimationFrame(viewer.raf); var vid = $("#vid"); if (vid) { vid.pause(); vid.removeAttribute("src"); vid.load(); } window.removeEventListener("resize", sizeCanvas); }
  document.addEventListener("keydown", function (e) {
    var sh = $("#sheet"); if (sh.hidden) return;
    if (e.key === "Escape") { e.preventDefault(); closeViewer(); return; }
    if (e.key === "Tab") { var f = $$('button, a[href], input, select, [tabindex="0"]', sh).filter(function (x) { return x.offsetParent !== null; }); if (f.length) { var a = f[0], z = f[f.length - 1]; if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); } else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); } } return; }
    var tag = (e.target.tagName || "").toLowerCase(); if (tag === "input" || tag === "select") return;
    if (viewer.tab === "pictures") {
      if (e.key === "ArrowRight") { e.preventDefault(); setPic(viewer.pic + 1); } else if (e.key === "ArrowLeft") { e.preventDefault(); setPic(viewer.pic - 1); }
      else if (e.key === "+" || e.key === "=") zoomAt(1.4); else if (e.key === "-") zoomAt(1 / 1.4); else if (e.key === "0") fit();
    } else {
      var vid = $("#vid"); if (!vid) return;
      if (e.key === " " || e.key === "k") { e.preventDefault(); if (vid.paused) vid.play(); else vid.pause(); }
      else if (e.key === "ArrowRight" || e.key === ".") { e.preventDefault(); $("#vstepf").click(); } else if (e.key === "ArrowLeft" || e.key === ",") { e.preventDefault(); $("#vstepb").click(); }
    }
  });

  // ------------------------------------------------------------------ Live
  var Live = { mount: function () {
    var main = $("#main"); main.className = "content";
    main.innerHTML = '<div class="stack"><div class="page-head"><h2 class="ops-display">Main yard</h2><p>Pictures refresh every 2 seconds.</p></div><div class="lane-grid" id="lanes">' + [0, 1].map(function () { return '<section class="ops-card"><div class="ops-card__header"><div class="ops-skeleton sk" style="width:120px"></div></div><div class="ops-skeleton" style="aspect-ratio:16/9;border-radius:0"></div></section>'; }).join("") + "</div></div>";
    var built = false;
    function build(d) {
      $("#lanes").innerHTML = d.lanes.map(function (l) {
        return '<section class="ops-card lane" data-lane="' + l.id + '"><div class="ops-card__header"><h2 class="ops-display">' + esc(l.name) + " gate</h2>" + dirChip(l.direction) + '<span class="spacer" style="flex:1"></span><span data-status>' + statusChip(l.status) + "</span></div>" +
          '<div class="live-view"><img data-main alt="' + esc(l.name) + ' gate live picture"><canvas data-can></canvas><div class="stage__caption" data-cap></div></div>' +
          '<div class="cam-strip">' + l.cameras.filter(function (c) { return c.ip !== l.main_camera; }).map(function (c) { return '<div class="cam-mini" data-cam="' + esc(c.ip) + '"><img alt="' + esc(c.name) + '"><span><i class="dot ' + (c.online ? "dot--on" : "dot--off") + '"></i>' + esc(c.short) + (c.online ? "" : " - Offline") + "</span></div>"; }).join("") + "</div>" +
          '<button class="last" type="button" data-last></button></section>';
      }).join("");
      $$("[data-last]").forEach(function (b) { b.onclick = function () { var id = b.getAttribute("data-id"); if (id) { location.hash = "#/captures?id=" + encodeURIComponent(id); } }; });
      built = true;
    }
    function lastHtml(r) {
      if (!r) return '<span class="last__meta">No vehicles yet today.</span>';
      return (r.thumbnail ? '<img class="thumb" src="' + esc(r.thumbnail) + '" alt="">' : "") + '<span><span class="last__meta">Last vehicle &middot; ' + esc(tET(r.time)) + " (" + esc(ago(r.time)) + ')</span><br><span class="last__plate">' + esc((r.truck_plate ? r.truck_plate + (r.truck_plate_2 ? " / " + r.truck_plate_2 : "") : "") || r.truck_unit || "No plate read") + '</span><br><span class="last__meta">' + esc([r.type, r.company, r.trailer_unit ? "Trailer " + r.trailer_unit : ""].filter(Boolean).join(" &middot; ").replace(/&middot;/g, "\u00b7")) + "</span></span>";
    }
    function refresh() {
      if (document.hidden) return;
      ["entry", "exit"].forEach(function (lane) {
        api("/api/live/" + lane).then(function (l) {
          if (!built) return; var card = $('[data-lane="' + lane + '"]'); if (!card) return;
          $("[data-status]", card).innerHTML = statusChip(l.status);
          var main = l.cameras.filter(function (c) { return c.ip === l.main_camera; })[0];
          var img = $("[data-main]", card); var ts = Date.now();
          img.onload = function () { var cv = $("[data-can]", card); var r = img.getBoundingClientRect(); cv.width = r.width; cv.height = r.height; var ctx = cv.getContext("2d"); ctx.clearRect(0, 0, cv.width, cv.height);
            var iw = img.naturalWidth, ih = img.naturalHeight, s = Math.min(r.width / iw, r.height / ih), ox = (r.width - iw * s) / 2, oy = (r.height - ih * s) / 2; ctx.save(); ctx.translate(ox, oy); drawBoxes(ctx, iw * s, ih * s, l.boxes || []); ctx.restore(); };
          img.src = main.snapshot + "?t=" + ts;
          $("[data-cap]", card).textContent = main.short + (main.online ? "" : " - Offline");
          l.cameras.forEach(function (c) { var m = $('[data-cam="' + c.ip + '"]', card); if (m) { $("img", m).src = c.snapshot + "?t=" + ts; $("span", m).innerHTML = '<i class="dot ' + (c.online ? "dot--on" : "dot--off") + '"></i>' + esc(c.short) + (c.online ? "" : " - Offline"); } });
          var b = $("[data-last]", card); b.innerHTML = lastHtml(l.last_vehicle); if (l.last_vehicle) { b.setAttribute("data-id", l.last_vehicle.id); b.setAttribute("aria-label", "Open last vehicle"); }
          setUpdated(l.now);
        }).catch(function (e) { toast("Live view: " + e.message); });
      });
    }
    api("/api/live").then(function (d) { build(d); refresh(); }).catch(function (e) { $("#lanes").innerHTML = stateHtml("error", "Could not load the gates", e.message); });
    refreshHandler = refresh; timers.push(setInterval(refresh, 2000));
  } };

  // ------------------------------------------------------------------ Yards & lanes
  var Yards = { mount: function () {
    var main = $("#main"); main.className = "content";
    function load() {
      api("/api/yards").then(function (d) {
        setUpdated(d.now);
        main.innerHTML = '<div class="stack">' + d.yards.map(function (y) {
          return '<section class="ops-card"><div class="ops-card__header"><h2 class="ops-section__title">' + esc(y.name) + " yard</h2>" + statusChip(y.status === "Online" ? "Online" : "Partly online") + '<span style="flex:1"></span><span class="count">' + y.today_count + " vehicles today</span></div>" +
            '<table class="ops-table"><thead><tr><th>Lane</th><th>Direction</th><th>Status</th><th class="r">Vehicles today</th><th>Last vehicle</th><th>Last plate</th></tr></thead><tbody>' +
            y.lanes.map(function (l) { var lv = l.last_vehicle; return "<tr><td>" + esc(l.name) + " gate</td><td>" + dirChip(l.direction) + "</td><td>" + statusChip(l.status) + '</td><td class="r num">' + l.today_count + "</td><td>" + (lv ? esc(tET(lv.time)) + ' <span class="count">(' + esc(ago(lv.time)) + ")</span>" : "-") + "</td><td>" + v(lv && (lv.truck_plate || lv.truck_unit)) + "</td></tr>"; }).join("") +
            '</tbody></table></section>';
        }).join("") + '<p class="ops-section__helper">This list is read-only. Ask IT to add a yard or lane.</p></div>';
      }).catch(function (e) { main.innerHTML = stateHtml("error", "Could not load yards", e.message, true); });
    }
    main.innerHTML = '<div class="ops-card"><div class="ops-card__body"><div class="ops-skeleton sk" style="width:40%"></div></div></div>';
    refreshHandler = load; load(); timers.push(setInterval(function () { if (!document.hidden) load(); }, 15000));
  } };

  // ------------------------------------------------------------------ System (the only page with technical words)
  var System = { mount: function () {
    var main = $("#main"); main.className = "content";
    function mb(b) { return b >= 1e9 ? (b / 1e9).toFixed(1) + " GB" : Math.round(b / 1e6) + " MB"; }
    function load() {
      api("/api/system").then(function (d) {
        setUpdated(d.now);
        var g = d.gpu && d.gpu[0];
        var strip = '<div class="ops-metric-strip">' +
          cell("CPU", d.cpu_pct != null ? Math.round(d.cpu_pct) + "%" : "-", d.ui_process ? "This app: " + d.ui_process.cpu_pct.toFixed(1) + "%" : "") +
          cell("RAM", d.ram ? d.ram.pct + "%" : "-", d.ram ? d.ram.used_gb + " of " + d.ram.total_gb + " GB" : "") +
          cell("GPU load", g ? g.load_pct + "%" : "-", g ? g.name + " \u00b7 " + Math.round(g.mem_used_mb / 1024 * 10) / 10 + " of " + Math.round(g.mem_total_mb / 1024) + " GB" : "Not reported") +
          cell("Disk free", d.disk ? d.disk.free_gb + " GB" : "-", d.disk ? d.disk.pct + "% used of " + d.disk.total_gb + " GB" : "") +
          cell("Clip storage", mb(d.storage.bytes), d.storage.passes_with_clips + " passes with clips") +
          cell("Oldest clip", d.storage.oldest ? tET(d.storage.oldest).replace(" ET", "") : "-", d.storage.oldest ? dET(d.storage.oldest) + " ET" : "") + "</div>";
        var cams = '<section class="ops-card"><div class="ops-card__header"><h2 class="ops-section__title">Cameras and processing</h2></div><div class="table-scroll"><table class="ops-table"><thead><tr><th>Camera</th><th>Lane</th><th>Status</th><th class="r">Hi-res fps</th><th class="r">Low-res fps</th><th class="r">Last frame age</th><th class="r">Plate det+OCR (ms)</th><th class="r">YOLO (ms)</th><th class="r">Slow path (ms)</th><th class="r">Queue</th><th class="r">Dropped frames</th></tr></thead><tbody>' +
          d.cameras.map(function (c) { var p = c.processing_ms || {}; return "<tr><td>" + esc(c.name) + ' <span class="count mono">' + esc(c.ip) + "</span></td><td>" + esc(c.lane) + "</td><td>" + statusChip(c.online ? "Online" : "Offline") + '</td><td class="r num">' + (c.fps != null ? c.fps : "-") + '</td><td class="r num">' + (c.fps_low != null ? c.fps_low : "-") + '</td><td class="r num">' + (c.last_frame_age_s != null ? c.last_frame_age_s + " s" : "-") + '</td><td class="r num">' + (p["plates_det+ocr_hires"] != null ? Math.round(p["plates_det+ocr_hires"]) : "-") + '</td><td class="r num">' + (p.yolo_lowres != null ? Math.round(p.yolo_lowres) : "-") + '</td><td class="r num">' + (p.slow_path_total != null ? Math.round(p.slow_path_total) : "-") + '</td><td class="r num">' + (c.waiting != null ? c.waiting : "-") + '</td><td class="r num">' + (c.dropped_frames != null ? c.dropped_frames : "not tracked") + "</td></tr>"; }).join("") + "</tbody></table></div></section>";
        var delay = '<section class="ops-card"><div class="ops-card__header"><h2 class="ops-section__title">Processing delay (last hour)</h2></div><div class="ops-card__body"><dl class="kv">' + Object.keys(d.delay).map(function (k) { var x = d.delay[k]; return "<dt>" + esc(k === "entry" ? "Entry" : "Exit") + " - first seen to plate</dt><dd>" + (x.plate_median_s != null ? "median " + x.plate_median_s + " s over " + x.passes + " passes" : "no passes") + "</dd>"; }).join("") +
          "<dt>Retention (clips)</dt><dd>" + esc(d.retention.clips_days) + " days</dd><dt>Retention (pictures)</dt><dd>" + esc(d.retention.pictures_days) + "</dd><dt></dt><dd class=\"ops-section__helper\">" + esc(d.retention.note) + "</dd><dt>Login required</dt><dd>" + (d.app.login_required ? "Yes" : "No (company network only)") + "</dd></dl></div></section>";
        var svc = '<section class="ops-card"><div class="ops-card__header"><h2 class="ops-section__title">Services</h2></div><table class="ops-table"><thead><tr><th>Service</th><th>State</th><th>Start</th></tr></thead><tbody>' + (d.services || []).map(function (s) { return '<tr><td class="mono">' + esc(s.name) + "</td><td>" + statusChip(s.status === "running" ? "Online" : "Offline").replace(/Online|Offline/, esc(s.status)) + "</td><td>" + esc(s.start) + "</td></tr>"; }).join("") + "</tbody></table></section>";
        var mdl = '<section class="ops-card"><div class="ops-card__header"><h2 class="ops-section__title">Models and libraries</h2></div><div class="ops-card__body"><dl class="kv">' + Object.keys(d.models.libraries || {}).map(function (k) { return "<dt>" + esc(k) + '</dt><dd class="mono">' + esc(d.models.libraries[k]) + "</dd>"; }).join("") + '</dl></div><div class="table-scroll"><table class="ops-table"><thead><tr><th>In use (setting)</th><th>Model</th><th>Set in</th></tr></thead><tbody>' + (d.models.in_use || []).map(function (m) { return '<tr><td class="mono">' + esc(m.setting) + '</td><td class="mono">' + esc(m.value) + '</td><td class="count">' + esc(m.file) + "</td></tr>"; }).join("") + '</tbody></table></div><div class="table-scroll" style="max-height:320px"><table class="ops-table"><thead><tr><th>Model file</th><th>Folder</th><th class="r">Size</th><th>Date</th></tr></thead><tbody>' +
          d.models.files.map(function (m) { return '<tr><td class="mono">' + esc(m.file) + '</td><td class="count">' + esc(m.folder) + '</td><td class="r num">' + m.mb + " MB</td><td>" + esc(dET(m.date)) + "</td></tr>"; }).join("") + "</tbody></table></div></section>";
        main.innerHTML = '<div class="stack">' + strip + cams + '<div class="grid-2">' + delay + svc + "</div>" + mdl + "</div>";
      }).catch(function (e) { main.innerHTML = stateHtml("error", "Could not load system status", e.message, true); });
    }
    function cell(l, val, sub) { return '<div class="ops-metric-strip__cell"><div class="ops-metric-strip__label">' + esc(l) + '</div><div class="ops-metric-strip__value">' + esc(val) + '</div><div class="metric-sub">' + esc(sub || "") + "</div></div>"; }
    main.innerHTML = '<div class="ops-metric-strip">' + [1, 2, 3, 4].map(function () { return '<div class="ops-metric-strip__cell"><div class="ops-skeleton sk" style="width:60%"></div></div>'; }).join("") + "</div>";
    refreshHandler = load; load(); timers.push(setInterval(function () { if (!document.hidden) load(); }, 10000));
  } };

  document.addEventListener("click", function (e) { if (e.target.hasAttribute && e.target.hasAttribute("data-retry")) refreshHandler(); });
  var yardSel = $("#yard");
  function syncYard() { var r = parseHash(); if (yardSel) yardSel.value = r.params.get("yard") || "Main yard"; }
  if (yardSel) yardSel.addEventListener("change", function () {
    var r = parseHash(); var p = r.params; p.set("yard", yardSel.value);
    if (r.page === "captures" || !r.page) setHash("captures", p, true); else setHash(r.page, p, true);
  });
  window.addEventListener("hashchange", syncYard);
  syncYard();
  if (!location.hash) history.replaceState(null, "", "#/captures");
  route();
})();
