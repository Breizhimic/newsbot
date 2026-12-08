/* NewsBot — interface mobile. Aucune dependance. */
(function () {
  "use strict";

  // ------------------------------------------------------------------ outils

  var toastTimer = null;
  function toast(message, isError) {
    var el = document.getElementById("toast");
    if (!el) return;
    el.textContent = message;
    el.classList.toggle("error", !!isError);
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("show"); }, isError ? 4200 : 2200);
  }

  function api(path, body) {
    return fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-NewsBot": "1" },
      body: JSON.stringify(body || {}),
      credentials: "same-origin"
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok || data.ok === false) {
          throw new Error(data.error || ("Erreur " + res.status));
        }
        return data;
      });
    });
  }

  // ------------------------------------------------ filtre par categorie

  var chips = document.querySelectorAll(".chip[data-filter]");
  chips.forEach(function (chip) {
    chip.addEventListener("click", function () {
      var wanted = chip.getAttribute("data-filter");
      chips.forEach(function (c) { c.setAttribute("aria-pressed", String(c === chip)); });
      document.body.classList.toggle("filter-all", wanted === "all");
      document.querySelectorAll("[data-cat-section]").forEach(function (section) {
        var cat = section.getAttribute("data-cat-section");
        section.hidden = !(wanted === "all" || wanted === cat || (cat === "lead" && wanted === "all"));
      });
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });

  // ------------------------------------------------ taches en arriere-plan

  var jobBox = document.getElementById("job");
  var pollTimer = null;

  function renderJob(data) {
    if (!jobBox) return;
    if (!data.running && !data.finished) { jobBox.hidden = true; return; }
    jobBox.hidden = false;
    var line = jobBox.querySelector(".job-text");
    var log = jobBox.querySelector(".job-log");
    var spin = jobBox.querySelector(".spinner");
    spin.hidden = !data.running;
    if (data.running) {
      line.textContent = (data.label || "Tâche") + " en cours…";
    } else {
      line.textContent = (data.label || "Tâche") + (data.exit_code === 0 ? " terminée" : " en échec");
    }
    log.textContent = (data.lines || []).join("\n");
    document.querySelectorAll("[data-action]").forEach(function (b) { b.disabled = !!data.running; });
  }

  function poll(reloadOnDone) {
    fetch("/api/job", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        renderJob(data);
        if (data.running) {
          pollTimer = setTimeout(function () { poll(true); }, 2500);
        } else if (reloadOnDone && data.finished) {
          toast(data.exit_code === 0 ? (data.label + " terminée") : (data.label + " en échec"),
                data.exit_code !== 0);
          if (data.kind === "collect" && data.exit_code === 0 && document.body.dataset.page === "day") {
            setTimeout(function () { location.reload(); }, 1400);
          }
        }
      })
      .catch(function () { pollTimer = setTimeout(function () { poll(reloadOnDone); }, 5000); });
  }

  if (jobBox) poll(jobBox.getAttribute("data-running") === "1");

  document.querySelectorAll("[data-action]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var action = btn.getAttribute("data-action");
      var question = btn.getAttribute("data-confirm");
      if (question && !window.confirm(question)) return;
      btn.disabled = true;
      api("/api/actions/" + action)
        .then(function (data) {
          toast(data.message || "Lancé");
          clearTimeout(pollTimer);
          poll(true);
        })
        .catch(function (err) { btn.disabled = false; toast(err.message, true); });
    });
  });

  // ------------------------------------------------ sources

  document.querySelectorAll("input[data-source]").forEach(function (input) {
    input.addEventListener("change", function () {
      var id = input.getAttribute("data-source");
      var row = input.closest(".row");
      input.disabled = true;
      api("/api/sources/" + encodeURIComponent(id), { enabled: input.checked })
        .then(function () {
          if (row) row.classList.toggle("off", !input.checked);
          toast(input.checked ? "Source activée" : "Source désactivée");
        })
        .catch(function (err) { input.checked = !input.checked; toast(err.message, true); })
        .then(function () { input.disabled = false; });
    });
  });

  // ------------------------------------------------ reglages

  var form = document.getElementById("settings");
  if (!form) return;

  var saveBar = document.getElementById("savebar");
  var saveBtn = document.getElementById("save");

  function fmt(input) {
    var v = parseFloat(input.value);
    if (input.getAttribute("data-format") === "score") return v.toFixed(2).replace(".", ",");
    return String(Math.round(v));
  }

  function syncOutputs() {
    form.querySelectorAll("input[type=range]").forEach(function (r) {
      var out = document.getElementById(r.id + "_out");
      if (out) out.textContent = fmt(r);
    });
  }

  function frequency() {
    var checked = form.querySelector("input[name=frequency]:checked");
    return checked ? checked.value : "daily";
  }

  function syncVisibility() {
    var f = frequency();
    form.querySelectorAll("[data-show-for]").forEach(function (el) {
      el.hidden = el.getAttribute("data-show-for").split(" ").indexOf(f) === -1;
    });
    form.querySelectorAll("[data-hide-for]").forEach(function (el) {
      el.hidden = el.getAttribute("data-hide-for").split(" ").indexOf(f) !== -1;
    });
    form.querySelectorAll(".catcard").forEach(function (card) {
      var t = card.querySelector(".cat-enabled");
      card.classList.toggle("off", t && !t.checked);
    });
    var day = form.querySelector("#weekday");
    form.querySelectorAll("[data-weekday-label]").forEach(function (el) {
      el.textContent = day.options[day.selectedIndex].text.toLowerCase();
    });
  }

  function collect() {
    var cats = {};
    form.querySelectorAll(".catcard").forEach(function (card) {
      var id = card.getAttribute("data-cat");
      cats[id] = {
        enabled: card.querySelector(".cat-enabled").checked,
        max_items: parseInt(card.querySelector(".cat-max").value, 10),
        min_score: parseFloat(card.querySelector(".cat-score").value)
      };
    });
    return {
      delivery: {
        frequency: frequency(),
        hour: form.querySelector("#hour").value,
        weekday: form.querySelector("#weekday").value,
        weekly_recap: form.querySelector("#weekly_recap").checked
      },
      digest: {
        max_items_total: parseInt(form.querySelector("#total").value, 10),
        max_items_per_source: parseInt(form.querySelector("#per_source").value, 10)
      },
      weekly: {
        max_items_total: parseInt(form.querySelector("#weekly_total").value, 10)
      },
      categories: cats
    };
  }

  var snapshot = JSON.stringify(collect());

  function refreshDirty() {
    var dirty = JSON.stringify(collect()) !== snapshot;
    saveBar.hidden = !dirty;
  }

  form.addEventListener("input", function (ev) {
    if (ev.target.id === "cat_all") {
      form.querySelectorAll(".cat-max").forEach(function (r) { r.value = ev.target.value; });
    }
    syncOutputs();
    syncVisibility();
    refreshDirty();
  });
  form.addEventListener("change", function () { syncVisibility(); refreshDirty(); });

  saveBtn.addEventListener("click", function () {
    var payload = collect();
    var anyOn = Object.keys(payload.categories).some(function (k) { return payload.categories[k].enabled; });
    if (!anyOn) { toast("Garde au moins une catégorie active", true); return; }
    saveBtn.disabled = true;
    api("/api/settings", payload)
      .then(function (data) {
        snapshot = JSON.stringify(payload);
        refreshDirty();
        var next = document.getElementById("next-send");
        if (next && data.next_send) next.textContent = data.next_send;
        toast("Réglages enregistrés");
      })
      .catch(function (err) { toast(err.message, true); })
      .then(function () { saveBtn.disabled = false; });
  });

  var reset = document.getElementById("reset");
  if (reset) {
    reset.addEventListener("click", function () {
      if (!window.confirm("Revenir aux réglages par défaut des fichiers de configuration ?")) return;
      api("/api/settings/reset")
        .then(function () { location.reload(); })
        .catch(function (err) { toast(err.message, true); });
    });
  }

  syncOutputs();
  syncVisibility();
})();
