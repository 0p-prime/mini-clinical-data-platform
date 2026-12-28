(function () {
  "use strict";

  var DRUG_REGEX = /^[a-z0-9][a-z0-9 /.-]{1,60}$/;
  var labUnitsByCode = Object.create(null);
  var pipelineData = null;
  var activeStage = 0;
  var activeRuleFilter = "all";
  var activePrivFilter = "all";
  var lastRq = { status: "idle", count: null };
  var sessionHistory = [];

  function $(id) { return document.getElementById(id); }
  function clearNode(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function fmt(n) { return Number(n).toLocaleString("en-US"); }

  function animateNumber(node, target) {
    var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var val = Number(target);
    if (reduce || !Number.isFinite(val)) { node.textContent = fmt(val); return; }
    var start = performance.now();
    function frame(now) {
      var t = Math.min(1, (now - start) / 380);
      node.textContent = fmt(Math.round(val * (1 - Math.pow(1 - t, 3))));
      if (t < 1) window.requestAnimationFrame(frame);
      else node.textContent = fmt(val);
    }
    window.requestAnimationFrame(frame);
  }

  function setLoading(btn, loading, busy, idle) {
    btn.disabled = loading;
    btn.classList.toggle("is-loading", loading);
    btn.querySelector(".btn-label").textContent = loading ? busy : idle;
  }

  function initTheme() {
    $("theme-toggle").addEventListener("click", function () {
      var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("cdp-theme", next); } catch (e) {}
    });
  }

  function initScrollSpy() {
    if (!("IntersectionObserver" in window)) return;
    var links = document.querySelectorAll(".nav-link");
    var byId = Object.create(null);
    links.forEach(function (a) { byId[a.getAttribute("data-nav")] = a; });
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting || !byId[entry.target.id]) return;
        links.forEach(function (l) { l.classList.remove("is-active"); });
        byId[entry.target.id].classList.add("is-active");
      });
    }, { rootMargin: "-30% 0px -55% 0px" });
    ["overview", "pipeline", "privacy", "query-guard", "bad-inputs"].forEach(function (id) {
      if ($(id)) io.observe($(id));
    });
  }

  function initCopy() {
    var code = $("cmd-text");
    var orig = code.textContent;
    $("copy-cmd-btn").addEventListener("click", function () {
      if (!navigator.clipboard || !navigator.clipboard.writeText) return;
      navigator.clipboard.writeText(orig).then(function () {
        code.textContent = "Copied!";
        window.setTimeout(function () { code.textContent = orig; }, 1400);
      }).catch(function () {});
    });
  }

  function renderPrivacyChips() {
    var box = $("privacy-chips");
    clearNode(box);
    if (!pipelineData || !pipelineData.available) {
      box.appendChild(el("p", "idle-small", "Run the pipeline to load real field metadata."));
      return;
    }
    if (activePrivFilter === "all" || activePrivFilter === "pseudonym") {
      (pipelineData.pseudonymized_ids || []).forEach(function (name) {
        box.appendChild(el("span", "field-chip is-pseudo", name + " (hashed)"));
      });
    }
    if (activePrivFilter === "all" || activePrivFilter === "dropped") {
      (pipelineData.dropped_patient_fields || []).forEach(function (col) {
        box.appendChild(el("span", "field-chip", col.replace(/_/g, " ")));
      });
    }
  }

  function renderInspector() {
    var panel = $("inspector-panel");
    clearNode(panel);
    panel.setAttribute("aria-labelledby", "tab-stage-" + activeStage);

    if (!pipelineData || !pipelineData.available) {
      panel.appendChild(el("p", "idle-small", "Run python run.py --data <folder> to populate stage statistics."));
      return;
    }

    var grid = el("div", "ins-grid");

    if (activeStage === 0) {
      var h = el("div", "row-between");
      h.appendChild(el("h3", "", "Stage 01 — Source Tables Ingested"));
      h.appendChild(el("span", "meta-label", "Strict header, date, and numeric checks"));
      panel.appendChild(h);

      var tables = (pipelineData.ingest && pipelineData.ingest.tables) || {};
      var order = ["patients", "conditions", "medications", "observations"];
      var maxR = Math.max.apply(null, order.map(function (t) { return Number((tables[t] && tables[t].input_rows) || 0); }).concat([1]));
      order.forEach(function (t) {
        var info = tables[t] || {};
        var inp = Number(info.input_rows || 0);
        var rej = Number(info.rejected_rows || 0);
        var tile = el("div", "ins-tile");
        var top = el("div", "ins-top");
        top.appendChild(el("span", "", t + ".csv"));
        top.appendChild(el("strong", "", fmt(inp)));
        tile.appendChild(top);
        var track = el("div", "bar-track");
        var fill = el("div", "bar-fill");
        fill.style.width = Math.max(3, (inp / maxR) * 100).toFixed(1) + "%";
        track.appendChild(fill);
        tile.appendChild(track);
        tile.appendChild(el("p", "ins-desc", "Loaded " + fmt(info.loaded_rows || 0) + " rows, rejected " + fmt(rej) + "."));
        grid.appendChild(tile);
      });
      panel.appendChild(grid);
      return;
    }

    if (activeStage === 1) {
      var head = el("div", "row-between");
      var titleBox = el("div");
      titleBox.appendChild(el("h3", "", "Stage 02 — Cleaning & Normalisation Rules"));
      titleBox.appendChild(el("p", "card-sub", "Non-zero rules recorded in logs/cleaning_summary.json."));
      head.appendChild(titleBox);

      var pills = el("div", "pills");
      [["all", "All"], ["normalized", "Normalised"], ["removed", "Removed"], ["flagged", "Flagged"]].forEach(function (pair) {
        var b = el("button", pair[0] === activeRuleFilter ? "pill is-active" : "pill", pair[1]);
        b.type = "button";
        b.addEventListener("click", function () {
          activeRuleFilter = pair[0];
          renderInspector();
        });
        pills.appendChild(b);
      });
      head.appendChild(pills);
      panel.appendChild(head);

      var rules = (pipelineData.rules || []).filter(function (r) {
        if (activeRuleFilter === "all") return true;
        if (activeRuleFilter === "normalized") return r.action === "normalized" || r.action === "converted";
        if (activeRuleFilter === "flagged") return r.action === "flagged" || r.action === "nullified_stop";
        return r.action === activeRuleFilter;
      }).slice().sort(function (a, b) {
        return Number(b.rows_affected || 0) - Number(a.rows_affected || 0);
      });

      if (rules.length === 0) {
        panel.appendChild(el("p", "idle-small", "No rules match this filter."));
        return;
      }

      var maxRule = Number(rules[0].rows_affected || 1);
      rules.forEach(function (r) {
        var tile = el("div", "ins-tile");
        var top = el("div", "ins-top");
        top.appendChild(el("span", "", String(r.rule || "").replace(/_/g, " ")));
        top.appendChild(el("strong", "", fmt(r.rows_affected)));
        tile.appendChild(top);
        var track = el("div", "bar-track");
        var fill = el("div", r.action === "removed" ? "bar-fill is-red" : "bar-fill");
        fill.style.width = Math.max(3, (Number(r.rows_affected) / maxRule) * 100).toFixed(1) + "%";
        track.appendChild(fill);
        tile.appendChild(track);
        if (r.description) tile.appendChild(el("p", "ins-desc", r.description));
        grid.appendChild(tile);
      });
      panel.appendChild(grid);
      return;
    }

    if (activeStage === 2) {
      var sh = el("div", "row-between");
      sh.appendChild(el("h3", "", "Stage 03 — De-identification & Canary Audit"));
      sh.appendChild(el("span", "meta-label", "Direct identifiers and location fields are removed or pseudonymised. Gender, race, ethnicity and shifted birth and death dates remain."));
      panel.appendChild(sh);

      var scan = (pipelineData.privacy && pipelineData.privacy.canary_scan) || {};
      [
        ["Canary checks", scan.checks_run !== undefined ? fmt(scan.checks_run) : "—", "Schemas, string columns, and log files scanned."],
        ["Leaks found", scan.leak_count !== undefined ? fmt(scan.leak_count) : "—", scan.passed ? "Privacy canary check passed." : "Audit requires attention."],
        ["Shift invariant", pipelineData.privacy && pipelineData.privacy.date_shift_invariant ? "True" : "False", "Pre-shift ages preserve eligibility across leap years."],
      ].forEach(function (t) {
        var tile = el("div", "ins-tile");
        var top = el("div", "ins-top");
        top.appendChild(el("span", "", t[0]));
        top.appendChild(el("strong", "", t[1]));
        tile.appendChild(top);
        tile.appendChild(el("p", "ins-desc", t[2]));
        grid.appendChild(tile);
      });
      panel.appendChild(grid);
      return;
    }

    var qh = el("div", "row-between");
    qh.appendChild(el("h3", "", "Stage 04 — Query Verification & Guards"));
    qh.appendChild(el("span", "meta-label", "DuckDB checked against original CSVs in pandas"));
    panel.appendChild(qh);

    var meta = pipelineData.research_meta || {};
    var cohort = lastRq.status === "ok" ? fmt(lastRq.count) : lastRq.status === "blocked" ? "Blocked" : "Not run";
    [
      ["Primary", meta.primary_method || "duckdb:clean", "SQL executed on cleaned dataset."],
      ["Secondary", meta.secondary_method || "pandas:raw_csv", "Independent recount from raw CSVs."],
      ["Match", meta.methods_match ? "True" : "False", "Both methods returned the same count."],
      ["Live cohort", cohort, "Enforced by k = 10 and differencing guard."],
    ].forEach(function (t) {
      var tile = el("div", "ins-tile");
      var top = el("div", "ins-top");
      top.appendChild(el("span", "", t[0]));
      top.appendChild(el("strong", "", t[1]));
      tile.appendChild(top);
      tile.appendChild(el("p", "ins-desc", t[2]));
      grid.appendChild(tile);
    });
    panel.appendChild(grid);
  }

  function selectStage(idx) {
    activeStage = idx;
    document.querySelectorAll(".stage-card").forEach(function (c) {
      var on = Number(c.getAttribute("data-stage")) === idx;
      c.classList.toggle("is-active", on);
      c.setAttribute("aria-selected", on ? "true" : "false");
    });
    renderInspector();
  }

  function initTabs() {
    var tabs = Array.prototype.slice.call(document.querySelectorAll(".stage-card"));
    tabs.forEach(function (tab) {
      tab.addEventListener("click", function () { selectStage(Number(tab.getAttribute("data-stage"))); });
      tab.addEventListener("keydown", function (e) {
        if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
        e.preventDefault();
        var next = (activeStage + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        selectStage(next);
        tabs[next].focus();
      });
    });
    document.querySelectorAll("[data-jump]").forEach(function (b) {
      b.addEventListener("click", function () {
        selectStage(Number(b.getAttribute("data-jump")));
        $("pipeline").scrollIntoView({ behavior: "smooth" });
      });
    });
  }

  function loadSummary() {
    fetch("/api/pipeline-summary")
      .then(function (r) { if (!r.ok) throw new Error(); return r.json(); })
      .then(function (data) {
        pipelineData = data;
        if (!data || !data.available) {
          renderInspector();
          renderPrivacyChips();
          return;
        }
        var tables = (data.ingest && data.ingest.tables) || {};
        var names = ["patients", "conditions", "medications", "observations"];
        var totalIn = 0;
        var totalLoaded = 0;
        names.forEach(function (t) {
          totalIn += Number((tables[t] && tables[t].input_rows) || 0);
          totalLoaded += Number((tables[t] && tables[t].loaded_rows) || 0);
        });
        var ingestRej = Number((data.ingest && data.ingest.total_rejected) || 0);
        var cleanRej = Number((data.clean && data.clean.clean_rejected_rows) || 0);
        var cleanCounts = (data.clean && data.clean.clean_row_counts) || {};
        var totalClean = 0;
        names.forEach(function (t) { totalClean += Number(cleanCounts[t] || 0); });
        var patients = Number(
          (data.privacy && data.privacy.private_row_counts && data.privacy.private_row_counts.patients) ||
            cleanCounts.patients ||
            0
        );
        var scan = (data.privacy && data.privacy.canary_scan) || {};

        $("kpi-patients").textContent = fmt(patients);
        $("kpi-rows").textContent = fmt(totalIn);
        $("kpi-rejected").textContent = fmt(ingestRej + cleanRej);
        $("kpi-leaks").textContent = scan.leak_count !== undefined ? fmt(scan.leak_count) : "—";
        $("kpi-checks").textContent = scan.checks_run !== undefined ? fmt(scan.checks_run) + " canary checks passed" : "Privacy audit";

        $("s1-kept").textContent = fmt(totalLoaded);
        $("s1-rej").textContent = fmt(ingestRej) + " rejected";
        $("s1-rej").className = ingestRej > 0 ? "stat-muted val-red" : "stat-muted";

        $("s2-kept").textContent = fmt(totalClean);
        $("s2-rej").textContent = fmt(cleanRej) + " rejected";
        $("s2-rej").className = cleanRej > 0 ? "stat-muted val-red" : "stat-muted";

        $("s3-kept").textContent = fmt(totalClean);

        $("priv-patients").textContent = fmt(patients);
        $("priv-fields").textContent = fmt((data.dropped_patient_fields || []).length);
        $("priv-scan").textContent = scan.passed ? "Pass" : "Fail";
        $("priv-shift").textContent = data.privacy && data.privacy.date_shift_invariant ? "True" : "False";

        renderInspector();
        renderPrivacyChips();
      })
      .catch(function () {
        renderInspector();
        renderPrivacyChips();
      });
  }

  function toSafeDrugValue(name, allNames) {
    var lower = String(name || "").trim().toLowerCase();
    if (DRUG_REGEX.test(lower)) return lower;
    if (lower.length > 61) {
      var cut = lower.slice(0, 61);
      var sp = cut.lastIndexOf(" ");
      var cand = (sp > 10 ? cut.slice(0, sp) : cut).trim();
      if (DRUG_REGEX.test(cand)) {
        var hits = allNames.filter(function (n) { return String(n).toLowerCase().indexOf(cand) !== -1; });
        if (hits.length === 1) return cand;
      }
    }
    return null;
  }

  function loadCatalog() {
    fetch("/api/catalog")
      .then(function (r) { if (!r.ok) throw new Error(); return r.json(); })
      .then(function (data) {
        var c = data.conditions || [];
        c.slice().sort(function (a, b) {
          return String(a.description).localeCompare(String(b.description));
        }).forEach(function (it) {
          var o = el("option", "", it.description + " (" + it.code + ")");
          o.value = it.code;
          $("condition-select").appendChild(o);
        });
        var drugs = data.drugs || [];
        var names = drugs.map(function (d) { return d.generic_drug_name; });
        var added = 0;
        drugs.forEach(function (it) {
          var v = toSafeDrugValue(it.generic_drug_name, names);
          if (!v) return;
          var o = el("option", "", it.generic_drug_name);
          o.value = v;
          $("drug-select").appendChild(o);
          added += 1;
        });
        var labs = data.labs || [];
        labs.slice().sort(function (a, b) {
          return String(a.description).localeCompare(String(b.description));
        }).forEach(function (it) {
          labUnitsByCode[it.code] = it.unit || "";
          var o = el("option", "", it.description + (it.unit ? " (" + it.unit + ")" : ""));
          o.value = it.code;
          $("lab-select").appendChild(o);
        });
        $("catalog-status").textContent = c.length + " conditions \u00b7 " + added + " drugs \u00b7 " + labs.length + " labs";
      })
      .catch(function () {
        $("catalog-status").textContent = "Catalog unavailable";
      });
  }

  function pushLog(label, ok, count) {
    sessionHistory.unshift({ label: label, ok: ok, count: count });
    var box = $("session-log");
    clearNode(box);
    sessionHistory.slice(0, 5).forEach(function (item) {
      var row = el("div", "log-row");
      row.appendChild(el("span", "log-label", item.label));
      row.appendChild(el("span", item.ok ? "log-val" : "log-val is-blocked", item.ok ? fmt(item.count) : "Blocked"));
      box.appendChild(row);
    });
  }

  function initResearchQuestion() {
    var btn = $("rq-btn");
    var num = $("hero-number");
    var cap = $("hero-caption");
    var metric = $("hero-metric");
    var refusal = $("hero-refusal");

    btn.addEventListener("click", function () {
      setLoading(btn, true, "Running\u2026", "Show answer");
      refusal.hidden = true;
      metric.hidden = false;

      fetch("/api/research-question")
        .then(function (resp) {
          if (resp.status === 403) {
            lastRq = { status: "blocked", count: null };
            metric.hidden = true;
            refusal.hidden = false;
            $("s4-cohort").textContent = "Blocked";
            pushLog("Research question (HbA1c > 5.7%)", false, null);
            if (activeStage === 3) renderInspector();
            return null;
          }
          if (!resp.ok) throw new Error();
          return resp.json();
        })
        .then(function (data) {
          if (!data) return;
          lastRq = { status: "ok", count: Number(data.count) };
          num.classList.remove("is-idle");
          animateNumber(num, data.count);
          cap.textContent = "meet every criterion";
          $("s4-cohort").textContent = fmt(data.count);
          pushLog("Research question (HbA1c > 5.7%)", true, data.count);
          if (activeStage === 3) renderInspector();
        })
        .catch(function () {
          num.textContent = "\u2014";
          num.classList.add("is-idle");
          cap.textContent = "API unavailable";
        })
        .finally(function () {
          setLoading(btn, false, "Running\u2026", "Show answer");
        });
    });
  }

  function updateUnit() {
    var code = $("lab-select").value;
    var u = labUnitsByCode[code] || "";
    $("lab-unit").textContent = u;
    $("lab-unit").hidden = !u;
  }

  function selectDrug(keyword) {
    var sel = $("drug-select");
    for (var i = 0; i < sel.options.length; i += 1) {
      if (sel.options[i].value.indexOf(keyword) !== -1) { sel.selectedIndex = i; return; }
    }
  }

  function applyPreset(name) {
    $("query-form").reset();
    $("form-error").hidden = true;
    if (name === "diabetes") {
      $("condition-select").value = "44054006";
    } else if (name === "diab_met") {
      $("condition-select").value = "44054006";
      selectDrug("metformin");
    } else if (name === "hba1c_58") {
      $("condition-select").value = "44054006";
      selectDrug("metformin");
      $("lab-select").value = "4548-4";
      $("lab-op").value = "gt";
      $("lab-value").value = "5.8";
      $("min-age").value = "18";
      $("after-first-drug").checked = true;
    } else if (name === "glucose_40") {
      $("condition-select").value = "44054006";
      selectDrug("metformin");
      $("lab-select").value = "2339-0";
      $("lab-op").value = "gt";
      $("lab-value").value = "126";
      $("min-age").value = "40";
      $("after-first-drug").checked = true;
    }
    updateUnit();
  }

  function showRefusal(container) {
    clearNode(container);
    var box = el("div", "refusal-box");
    box.appendChild(el("span", "refusal-tag", "Blocked"));
    var p = el("p");
    p.appendChild(el("strong", "", "Blocked to protect privacy. "));
    p.appendChild(document.createTextNode("This query was refused. No count or reason is returned."));
    box.appendChild(p);
    container.appendChild(box);
  }

  function showCount(container, count) {
    clearNode(container);
    var box = el("div", "count-big");
    var numNode = document.createTextNode("0");
    box.appendChild(numNode);
    box.appendChild(el("span", "", "matching patients (aggregate count only)"));
    container.appendChild(box);
    animateNumber({ set textContent(v) { numNode.nodeValue = v; } }, count);
  }

  function showError(msg) {
    var n = $("form-error");
    n.textContent = msg || "";
    n.hidden = !msg;
  }

  function buildPayload() {
    var p = {};
    var parts = [];
    var cond = $("condition-select").value;
    var drug = $("drug-select").value;
    var lab = $("lab-select").value;
    var op = $("lab-op").value;
    var valRaw = $("lab-value").value.trim();
    var after = $("after-first-drug").checked;
    var minRaw = $("min-age").value.trim();
    var gender = $("gender-select").value;

    if (cond) { p.condition_code = cond; parts.push(cond); }
    if (drug) { p.drug_name = drug; parts.push(drug.split(" ").slice(0, 2).join(" ")); }
    if (lab || op || valRaw) {
      if (!lab || !op || !valRaw) return { error: "Select a lab, operator, and numeric value together." };
      var v = Number(valRaw);
      if (!Number.isFinite(v)) return { error: "Enter a valid number." };
      p.lab_code = lab; p.lab_op = op; p.lab_value = v;
      parts.push(lab + " " + ({ gt: ">", gte: "\u2265", lt: "<", lte: "\u2264", eq: "=" }[op]) + " " + v);
    }
    if (after) {
      if (!drug || !lab) return { error: "After-first-drug requires both a medication and lab filter." };
      p.after_first_drug = true;
    }
    if (minRaw) {
      if (!drug) return { error: "Select a medication when setting min age." };
      var age = Number(minRaw);
      if (!Number.isInteger(age) || age < 0 || age > 120) return { error: "Min age must be between 0 and 120." };
      p.min_age_at_first_drug = age;
    }
    if (gender) { p.gender = gender; parts.push("Gender " + gender); }
    if (Object.keys(p).length === 0) return { error: "Select at least one filter before running a count." };
    return { payload: p, label: parts.join(" \u00b7 ") };
  }

  function initBuilder() {
    var form = $("query-form");
    var btn = $("run-query-btn");
    var box = $("qb-result");

    $("lab-select").addEventListener("change", updateUnit);
    document.querySelectorAll("[data-preset]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        document.querySelectorAll("[data-preset]").forEach(function (c) { c.classList.remove("is-active"); });
        chip.classList.add("is-active");
        applyPreset(chip.getAttribute("data-preset"));
      });
    });

    $("reset-form-btn").addEventListener("click", function () {
      form.reset();
      showError("");
      updateUnit();
      document.querySelectorAll("[data-preset]").forEach(function (c) { c.classList.remove("is-active"); });
      clearNode(box);
      var idle = el("div", "idle-box");
      idle.appendChild(el("strong", "", "No query run yet"));
      idle.appendChild(el("p", "", "Select filters or a preset, then press Run count."));
      box.appendChild(idle);
    });

    $("clear-log-btn").addEventListener("click", function () {
      sessionHistory = [];
      clearNode($("session-log"));
      $("session-log").appendChild(el("p", "idle-small", "No queries run in this session yet."));
    });

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      showError("");
      var built = buildPayload();
      if (built.error) { showError(built.error); return; }

      setLoading(btn, true, "Running\u2026", "Run count");
      fetch("/api/count", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(built.payload),
      })
        .then(function (resp) {
          if (resp.status === 403) {
            showRefusal(box);
            pushLog(built.label, false, null);
            return null;
          }
          if (resp.status === 422) { showError("Invalid filter combination."); return null; }
          if (!resp.ok) throw new Error();
          return resp.json();
        })
        .then(function (data) {
          if (!data) return;
          showCount(box, data.count);
          pushLog(built.label, true, data.count);
        })
        .catch(function () { showError("API unavailable."); })
        .finally(function () { setLoading(btn, false, "Running\u2026", "Run count"); });
    });
  }

  function initPrivacyFilters() {
    document.querySelectorAll("[data-priv-filter]").forEach(function (pill) {
      pill.addEventListener("click", function () {
        activePrivFilter = pill.getAttribute("data-priv-filter");
        document.querySelectorAll("[data-priv-filter]").forEach(function (p) {
          p.classList.toggle("is-active", p === pill);
        });
        renderPrivacyChips();
      });
    });
  }

  function initBadCards() {
    document.querySelectorAll("[data-bad-card]").forEach(function (card) {
      card.addEventListener("click", function () {
        var open = card.getAttribute("aria-expanded") === "true";
        card.setAttribute("aria-expanded", open ? "false" : "true");
        card.querySelector(".bad-extra").hidden = open;
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    initScrollSpy();
    initCopy();
    initTabs();
    initPrivacyFilters();
    initBadCards();
    loadSummary();
    loadCatalog();
    initResearchQuestion();
    initBuilder();
  });
})();
