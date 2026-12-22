/* Community Resource Finder — search + filters + Leaflet map + list.
   All resource data comes from the Flask JSON API (/api/resources).
   No accounts: "saved" favorites live only in this browser's localStorage. */
(function () {
  "use strict";

  var $ = function (sel) { return document.querySelector(sel); };
  var $$ = function (sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); };

  var form = $("#searchForm");
  var resultsList = $("#resultsList");
  var resultCount = $("#resultCount");
  var resultContext = $("#resultContext");
  var searchStatus = $("#searchStatus");
  var searchError = $("#searchError");
  var locateHint = $("#locateHint");
  var dialog = $("#detailDialog");
  var dialogBody = $("#dialogBody");

  var selectedCategories = new Set();
  var userLocation = null; // {lat, lon}
  var savedOnly = false;
  var lastResources = [];
  var seenResourceKeys = new Set();
  var firstLoadDone = false;
  var preserveScrollOnNextLoad = false;
  var preserveScrollY = 0;
  var map = null;
  var markerLayer = null;

  /* ---------------- favorites (localStorage, no account) ---------------- */
  var FAV_KEY = "crf-favorites";
  function loadFavs() {
    try { return new Set(JSON.parse(localStorage.getItem(FAV_KEY) || "[]")); }
    catch (e) { return new Set(); }
  }
  function saveFavs(set) {
    try { localStorage.setItem(FAV_KEY, JSON.stringify(Array.from(set))); } catch (e) { /* private mode */ }
  }
  var favorites = loadFavs();

  /* ---------------- map ---------------- */
  function initMap() {
    var mapEl = $("#map");
    if (typeof L === "undefined") {
      mapEl.innerHTML = '<p class="map-fallback">🗺️ The interactive map could not load ' +
        '(it needs an internet connection to OpenStreetMap).<br>All resources are still listed on the left.</p>';
      return;
    }
    map = L.map(mapEl).setView([34.05, -118.25], 4); // US overview, re-centered on search
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors"
    }).addTo(map);
    markerLayer = L.layerGroup().addTo(map);
  }

  function updateMap(resources, center) {
    if (!map || !markerLayer) return;
    markerLayer.clearLayers();
    var points = [];
    resources.forEach(function (r) {
      if (r.latitude == null || r.longitude == null) return;
      var latlon = [parseFloat(r.latitude), parseFloat(r.longitude)];
      points.push(latlon);
      var markerOptions = {};
      if (r.category_icon && typeof L.divIcon === "function") {
        markerOptions.icon = L.divIcon({
          className: "cat-marker cat-" + r.category,
          html: "<span>" + r.category_icon + "</span>",
          iconSize: [30, 30],
          iconAnchor: [15, 15]
        });
      }
      var marker = L.marker(latlon, markerOptions).addTo(markerLayer);
      marker.bindPopup(
        "<strong></strong>" // replaced below via DOM-safe text
      );
      var popupHtml = document.createElement("div");
      var title = document.createElement("strong");
      title.textContent = r.name;
      popupHtml.appendChild(title);
      popupHtml.appendChild(document.createElement("br"));
      var addr = document.createElement("span");
      addr.textContent = [r.address, r.city, r.state, r.zip_code].filter(Boolean).join(", ");
      popupHtml.appendChild(addr);
      popupHtml.appendChild(document.createElement("br"));
      if (r.id != null) {
        var link = document.createElement("a");
        link.href = "/resource/" + r.id;
        link.textContent = "View details →";
        popupHtml.appendChild(link);
      } else {
        var note = document.createElement("em");
        note.textContent = "🌐 Live result — call to confirm";
        popupHtml.appendChild(note);
      }
      marker.bindPopup(popupHtml);
    });
    if (points.length > 1) {
      map.fitBounds(L.latLngBounds(points).pad(0.12));
    } else if (points.length === 1) {
      map.setView(points[0], 12);
    } else if (center) {
      map.setView([center.lat, center.lon], 10);
    }
    // Invalidate size when the mobile map gets toggled visible.
    setTimeout(function () { map.invalidateSize(); }, 60);
  }

  /* ---------------- rendering ---------------- */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function ensureHttp(url) {
    if (!url) return url;
    return /^https?:\/\//i.test(url) ? url : "https://" + url;
  }

  // Open in a new tab when the browser allows it (standalone deployment).
  // Sandboxed preview frames / popup blockers make window.open return null —
  // then fall back to navigating the current tab, so a click NEVER looks dead.
  function openExternal(url) {
    var w = null;
    try { w = window.open(url, "_blank"); } catch (e) { w = null; }
    if (!w) { window.location.href = url; }
  }

  function attachExternal(link, url) {
    link.addEventListener("click", function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return; // let modified clicks behave natively
      ev.preventDefault();
      openExternal(ensureHttp(url));
    });
  }

  function copyText(text) {
    function fallback() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta); ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (e) { /* clipboard unavailable — tel: link still works on mobile */ }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch(fallback);
    } else { fallback(); }
  }

  // Phone: still attempts tel: (mobile dialer), and copies the number with
  // visible feedback — on desktop/preview frames where tel: does nothing,
  // the user can paste the number into their own phone/dialer.
  function attachPhoneCopy(link, phone) {
    var original = link.textContent;
    link.addEventListener("click", function (ev) {
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      copyText(phone);
      link.textContent = "📋 Copied: " + phone;
      setTimeout(function () { link.textContent = original; }, 2000);
    });
  }

  function directionsUrl(r) {
    if (r.latitude != null && r.longitude != null) {
      return "https://www.google.com/maps/search/?api=1&query=" +
        encodeURIComponent(r.latitude + "," + r.longitude);
    }
    var q = [r.name, r.address, r.city, r.state, r.zip_code].filter(Boolean).join(", ");
    return "https://www.google.com/maps/search/?api=1&query=" + encodeURIComponent(q);
  }

  function favKey(r) { return r.id != null ? r.id : r.live_id; }

  function renderCard(r, isNew) {
    var card = el("article", "resource-card" + (isNew ? " is-new" : ""));

    var top = el("div", "card-top");
    top.appendChild(el("span", "card-icon", r.category_icon || "📍"));
    var headingWrap = el("div");
    var h3 = el("h3", "card-title");
    if (r.id != null) {
      var titleLink = el("a", null, r.name);
      titleLink.href = "/resource/" + r.id;
      h3.appendChild(titleLink);
    } else {
      h3.appendChild(el("span", null, r.name));
    }
    headingWrap.appendChild(h3);
    if (r.organization) headingWrap.appendChild(el("p", "card-org", r.organization));
    top.appendChild(headingWrap);

    var key = favKey(r);
    var saveBtn = el("button", "save-btn", favorites.has(key) ? "❤️" : "🤍");
    saveBtn.type = "button";
    saveBtn.setAttribute("aria-pressed", favorites.has(key) ? "true" : "false");
    saveBtn.setAttribute("aria-label", (favorites.has(key) ? "Remove " : "Save ") + r.name);
    saveBtn.title = "Save to this device (no account needed)";
    saveBtn.addEventListener("click", function () {
      if (favorites.has(key)) { favorites.delete(key); saveBtn.textContent = "🤍"; saveBtn.setAttribute("aria-pressed", "false"); }
      else { favorites.add(key); saveBtn.textContent = "❤️"; saveBtn.setAttribute("aria-pressed", "true"); }
      saveFavs(favorites);
      if (savedOnly) loadResources();
    });
    top.appendChild(saveBtn);
    card.appendChild(top);

    var badges = el("div");
    if (r.open_now === true) badges.appendChild(el("span", "badge badge-open", "● Open now"));
    else if (r.open_now === false) badges.appendChild(el("span", "badge badge-closed", "● Closed now"));
    if (r.distance_mi != null) badges.appendChild(el("span", "badge badge-distance", "📍 " + r.distance_mi + " mi away"));
    if (r.service_type && r.service_type !== "in-person") badges.appendChild(el("span", "badge badge-type", r.service_type));
    if (r.source_type === "osm-live") badges.appendChild(el("span", "badge badge-live", "🌐 Live nationwide — call to confirm"));
    else if (r.source_type === "curated") badges.appendChild(el("span", "badge badge-verified", "✓ Verified listing"));
    if (isNew) badges.appendChild(el("span", "badge badge-new", "🆕 New"));
    if (badges.children.length) card.appendChild(badges);

    if (r.description) card.appendChild(el("p", "card-desc", r.description));

    var addressLine = [r.address, r.city, r.state, r.zip_code].filter(Boolean).join(", ");
    if (addressLine) {
      var p = el("p", "card-meta");
      p.appendChild(el("span", "meta-label", "Address: "));
      p.appendChild(document.createTextNode(addressLine));
      card.appendChild(p);
    }
    if (r.hours_text) {
      var h = el("p", "card-meta");
      h.appendChild(el("span", "meta-label", "Hours: "));
      h.appendChild(document.createTextNode(r.hours_text));
      card.appendChild(h);
    }
    if (r.cost) {
      var c = el("p", "card-meta");
      c.appendChild(el("span", "meta-label", "Cost: "));
      c.appendChild(document.createTextNode(r.cost));
      card.appendChild(c);
    }

    if (r.tags_list && r.tags_list.length) {
      var ul = el("ul", "tag-list");
      r.tags_list.slice(0, 6).forEach(function (t) { ul.appendChild(el("li", null, t)); });
      card.appendChild(ul);
    }

    var actions = el("div", "card-actions");
    var detailsBtn = el("button", "btn btn-primary btn-sm", "Details");
    detailsBtn.type = "button";
    detailsBtn.addEventListener("click", function () { openDetails(r); });
    actions.appendChild(detailsBtn);

    if (r.phone) {
      var call = el("a", "btn btn-ghost btn-sm card-phone", "📞 " + r.phone);
      call.href = "tel:" + r.phone.replace(/[^0-9+]/g, "");
      attachPhoneCopy(call, r.phone);
      actions.appendChild(call);
    }
    if (r.website) {
      var web = el("a", "btn btn-ghost btn-sm", "🌐 Website");
      web.href = ensureHttp(r.website);
      attachExternal(web, r.website);
      actions.appendChild(web);
    }
    var dir = el("a", "btn btn-ghost btn-sm", "🧭 Directions");
    dir.href = directionsUrl(r); attachExternal(dir, directionsUrl(r));
    actions.appendChild(dir);
    card.appendChild(actions);

    return card;
  }

  function renderResources(resources, newKeys) {
    resultsList.innerHTML = "";
    if (!resources.length) {
      var empty = el("div", "empty-state");
      var h = el("h3", null, "No resources match — yet.");
      empty.appendChild(h);
      var p = el("p");
      p.appendChild(document.createTextNode("Try a wider radius, a different ZIP, or clear the category filters. For immediate help anywhere in the US, dial "));
      var strong = el("strong", null, "2-1-1");
      p.appendChild(strong);
      p.appendChild(document.createTextNode(" — free, confidential, 24/7."));
      empty.appendChild(p);
      resultsList.appendChild(empty);
      return;
    }
    resources.forEach(function (r) {
      resultsList.appendChild(renderCard(r, !!(newKeys && newKeys.has(favKey(r)))));
    });
  }

  /* ---------------- details dialog ---------------- */
  function openDetails(resource) {
    dialogBody.innerHTML = "<p>Loading…</p>";
    if (typeof dialog.showModal === "function") dialog.showModal();
    // Live nationwide results have no detail page — render what we already have.
    if (resource && typeof resource === "object" && resource.id == null) {
      renderDetails(resource);
      return;
    }
    var id = (resource && typeof resource === "object") ? resource.id : resource;
    fetch("/api/resources/" + id).then(function (resp) {
      if (!resp.ok) throw new Error("not found");
      return resp.json();
    }).then(function (r) {
      renderDetails(r);
    }).catch(function () {
      dialogBody.innerHTML = "<p>Sorry — we couldn't load these details. Please try the full page.</p>";
    });
  }

  function renderDetails(r) {
      dialogBody.innerHTML = "";
      dialogBody.appendChild(el("h2", null, (r.category_icon || "") + " " + r.name));
      if (r.organization) dialogBody.appendChild(el("p", "card-org", r.organization));
      if (r.description) dialogBody.appendChild(el("p", "detail-desc", r.description));
      function line(label, value) {
        if (!value) return;
        var p = el("p", "card-meta");
        p.appendChild(el("span", "meta-label", label + ": "));
        p.appendChild(document.createTextNode(value));
        dialogBody.appendChild(p);
      }
      line("Category", r.category_label);
      line("Address", [r.address, r.city, r.state, r.zip_code].filter(Boolean).join(", "));
      line("Phone", r.phone);
      line("Hours", r.hours_text);
      line("Cost", r.cost);
      line("Who can use this", r.eligibility);
      line("Languages", (r.languages_list || []).join(", "));

      var actions = el("div", "card-actions");
      if (r.id != null) {
        var full = el("a", "btn btn-primary btn-sm", "Full details page →");
        full.href = "/resource/" + r.id;
        actions.appendChild(full);
      } else if (r.source_url) {
        var osmLink = el("a", "btn btn-primary btn-sm", "View on OpenStreetMap →");
        osmLink.href = ensureHttp(r.source_url);
        attachExternal(osmLink, r.source_url);
        actions.appendChild(osmLink);
      }
      if (r.phone) {
        var call = el("a", "btn btn-ghost btn-sm", "📞 Call");
        call.href = "tel:" + r.phone.replace(/[^0-9+]/g, "");
        attachPhoneCopy(call, r.phone);
        actions.appendChild(call);
      }
      var dir = el("a", "btn btn-ghost btn-sm", "🧭 Directions");
      dir.href = directionsUrl(r); attachExternal(dir, directionsUrl(r));
      actions.appendChild(dir);
      dialogBody.appendChild(actions);
  }

  $("#dialogClose").addEventListener("click", function () { dialog.close(); });
  dialog.addEventListener("click", function (evt) {
    if (evt.target === dialog) dialog.close();
  });

  /* ---------------- searching ---------------- */
  function currentParams() {
    var params = new URLSearchParams();
    var q = $("#q").value.trim();
    var zip = $("#zip").value.trim();
    var state = $("#state").value;
    var radius = $("#radius").value;
    if (q) params.set("q", q);
    if ($("#open_now").checked) params.set("open_now", "1");
    var includeLiveEl = $("#include_live");
    if (includeLiveEl && includeLiveEl.checked && (zip || userLocation)) {
      params.set("include_live", "1");
    }
    if (selectedCategories.size) params.set("category", Array.from(selectedCategories).join(","));
    if (zip) {
      params.set("zip", zip);
      params.set("radius", radius);
    } else if (userLocation) {
      params.set("lat", userLocation.lat);
      params.set("lon", userLocation.lon);
      params.set("radius", radius);
    } else if (state) {
      params.set("state", state);
    }
    params.set("limit", "80");
    return params;
  }

  function describeSearch() {
    var bits = [];
    var zip = $("#zip").value.trim();
    if (zip) bits.push("near ZIP " + zip + " (within " + $("#radius").value + " mi)");
    else if (userLocation) bits.push("near your location (within " + $("#radius").value + " mi)");
    else if ($("#state").value) bits.push("in " + $("#state").value + " — enter a ZIP for distance sorting");
    if (selectedCategories.size) bits.push("· " + selectedCategories.size + " categor" + (selectedCategories.size > 1 ? "ies" : "y") + " selected");
    if ($("#open_now").checked) bits.push("· open now only");
    if (savedOnly) bits.push("· ❤️ saved on this device only");
    resultContext.textContent = bits.join(" ");
  }

  function loadResources() {
    searchError.hidden = true;
    var liveEl = $("#include_live");
    searchStatus.textContent = (liveEl && liveEl.checked && ($("#zip").value.trim() || userLocation))
      ? "Searching verified listings + live nationwide sources… (first live search in an area can take a few seconds)"
      : "Searching…";
    describeSearch();
    return fetch("/api/resources?" + currentParams().toString())
      .then(function (resp) {
        return resp.json().then(function (data) {
          if (!resp.ok) throw new Error(data.error || "Search failed. Please try again.");
          return data;
        });
      })
      .then(function (data) {
        lastResources = data.resources || [];
        var shown = lastResources;
        if (savedOnly) shown = shown.filter(function (r) { return favorites.has(favKey(r)); });
        resultCount.textContent = shown.length;
        var liveNote = "";
        if (data.nationwide_live) {
          if (data.nationwide_live.live_count) {
            liveNote = " Includes " + data.nationwide_live.live_count +
              " live nationwide result(s) via " + (data.nationwide_live.provider || "OpenStreetMap") +
              " (🌐 labeled — call to confirm).";
          } else if (data.nationwide_live.error) {
            liveNote = " Live nationwide search is busy right now — showing verified listings.";
          }
        }
        searchStatus.textContent = savedOnly && favorites.size === 0
          ? "Tap the 🤍 on any result to save it on this device (no account needed)."
          : "Showing " + shown.length + " result" + (shown.length === 1 ? "" : "s") +
            (data.center && data.center.label ? " around " + data.center.label : "") + "." + liveNote;
        var newKeys = null;
        if (firstLoadDone) {
          newKeys = new Set();
          shown.forEach(function (r) {
            var k = favKey(r);
            if (k != null && !seenResourceKeys.has(k)) newKeys.add(k);
          });
        }
        shown.forEach(function (r) { seenResourceKeys.add(favKey(r)); });
        firstLoadDone = true;
        renderResources(shown, newKeys);
        var noteEl = $("#autoUpdateNote");
        if (noteEl && data.harvester && data.harvester.last_run_at) {
          noteEl.textContent = "🤖 Constantly harvesting every category, nationwide: " +
            "last sweep " + (data.harvester.last_location || "—") + " · " +
            data.harvester.last_run_at + " UTC · " +
            (data.harvester.total_harvested || 0) + " auto-found listings added" +
            " · this page auto-refreshes every 45s";
          noteEl.hidden = false;
        }
        if (preserveScrollOnNextLoad) {
          window.scrollTo(0, preserveScrollY);
          preserveScrollOnNextLoad = false;
        }
        updateMap(shown, data.center);
      })
      .catch(function (err) {
        resultCount.textContent = "0";
        searchStatus.textContent = "";
        searchError.textContent = "⚠️ " + err.message;
        searchError.hidden = false;
        renderResources([]);
        updateMap([], null);
      });
  }

  /* ---------------- category counts ---------------- */
  function loadCounts() {
    fetch("/api/categories").then(function (r) { return r.json(); }).then(function (cats) {
      Object.keys(cats).forEach(function (key) {
        var slot = document.querySelector('[data-count-for="' + key + '"]');
        if (slot) slot.textContent = cats[key].count + " listed";
      });
    }).catch(function () { /* counts are a nice-to-have */ });
  }

  /* ---------------- events ---------------- */
  form.addEventListener("submit", function (evt) {
    evt.preventDefault();
    loadResources();
  });

  var debounceTimer = null;
  $("#q").addEventListener("input", function () {
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(loadResources, 450);
  });
  $("#open_now").addEventListener("change", loadResources);
  var includeLiveCheckbox = $("#include_live");
  if (includeLiveCheckbox) includeLiveCheckbox.addEventListener("change", loadResources);
  $("#state").addEventListener("change", function () {
    if (!$("#zip").value.trim() && !userLocation) loadResources();
  });
  $("#radius").addEventListener("change", loadResources);
  $("#zip").addEventListener("input", function () {
    if ($("#zip").value.trim()) { userLocation = null; locateHint.textContent = ""; }
  });

  $$(".category-card").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var key = btn.dataset.category;
      if (selectedCategories.has(key)) {
        selectedCategories.delete(key);
        btn.setAttribute("aria-pressed", "false");
      } else {
        selectedCategories.add(key);
        btn.setAttribute("aria-pressed", "true");
      }
      loadResources();
    });
  });

  $$(".quick-link").forEach(function (btn) {
    btn.addEventListener("click", function () {
      $("#q").value = btn.dataset.q;
      loadResources();
      resultsList.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });

  $("#locateBtn").addEventListener("click", function () {
    if (!navigator.geolocation) {
      locateHint.textContent = "Browser location isn't available — enter a ZIP instead.";
      return;
    }
    locateHint.textContent = "Locating… (allow location access in your browser)";
    navigator.geolocation.getCurrentPosition(
      function (pos) {
        userLocation = { lat: pos.coords.latitude, lon: pos.coords.longitude };
        $("#zip").value = "";
        locateHint.textContent = "📍 Location set — showing nearest results first.";
      
        locateHint.textContent = "Couldn't get your location — enter a ZIP code instead.";
      },
      { timeout: 8000 }
    );
  });

  // Saved-only toggle (device-local favorites, no account)
  var savedToggle = el("button", "btn btn-ghost saved-toggle", "🤍 Saved only");
  savedToggle.type = "button";
  savedToggle.setAttribute("aria-pressed", "false");
  savedToggle.addEventListener("click", function () {
    savedOnly = !savedOnly;
    savedToggle.setAttribute("aria-pressed", savedOnly ? "true" : "false");
    savedToggle.textContent = savedOnly ? "❤️ Saved only" : "🤍 Saved only";
    loadResources();
  });
  var resultsHead = document.querySelector(".results-head");
  if (resultsHead) resultsHead.appendChild(savedToggle);

  // Map is always visible at the top of the results (see .results-layout) — no toggle needed.

  // Constantly refresh: pick up newly harvested resources without a manual
  // search, preserving scroll position and pausing while a dialog is open.
  setInterval(function () {
    if (document.hidden || (dialog && dialog.open)) return;
    preserveScrollY = window.scrollY;
    preserveScrollOnNextLoad = true;
    loadResources();
  }, 45000);

  /* ---------------- init ---------------- */
  initMap();
  loadCounts();
  loadResources();
})();
