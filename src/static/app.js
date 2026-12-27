(function () {
  "use strict";

  var DRUG_REGEX = /^[a-z0-9][a-z0-9 /.-]{1,60}$/;
  var labUnitsByCode = Object.create(null);

  function $(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function createShieldIcon() {
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "22");
    svg.setAttribute("height", "22");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");

    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M12 3l7 3v5c0 4.8-3 8.8-7 10-4-1.2-7-5.2-7-10V6l7-3z");
    var lock = document.createElementNS(ns, "path");
    lock.setAttribute("d", "M9.5 11.5v-1.2a2.5 2.5 0 0 1 5 0v1.2M9 11.5h6v4H9z");
    svg.appendChild(path);
    svg.appendChild(lock);
    return svg;
  }

  function setLoading(button, isLoading, busyLabel, idleLabel) {
    button.disabled = isLoading;
    button.classList.toggle("is-loading", isLoading);
    var label = button.querySelector(".btn-label");
    if (label) label.textContent = isLoading ? busyLabel : idleLabel;
  }

  function renderCountResult(container, count, caption, summaryTags) {
    clearNode(container);
    container.className = container.classList.contains("qb-result")
      ? "result-box qb-result result-ok"
      : "result-box result-ok";

    container.appendChild(el("span", "count-kicker", "Aggregate patient count"));
    container.appendChild(el("div", "count-number", Number(count).toLocaleString()));
    container.appendChild(el("p", "count-caption", caption));

    if (summaryTags && summaryTags.length > 0) {
      var list = el("ul", "filter-summary");
      summaryTags.forEach(function (tag) {
        list.appendChild(el("li", "filter-chip", tag));
      });
      container.appendChild(list);
    }
  }

  // Uniform privacy refusal state — never reveals why the query was blocked.
  function renderRefusal(container) {
    clearNode(container);
    container.className = container.classList.contains("qb-result")
      ? "result-box qb-result result-refused"
      : "result-box result-refused";

    var wrap = el("div", "refusal-inner");
    var iconWrap = el("div", "refusal-icon");
    iconWrap.appendChild(createShieldIcon());
    wrap.appendChild(iconWrap);
    wrap.appendChild(el("p", "refusal-title", "Blocked to protect privacy"));
    wrap.appendChild(
      el("p", "refusal-text", "No count or further detail is returned for refused queries.")
    );
    container.appendChild(wrap);
  }

  function renderError(container, heading, message) {
    clearNode(container);
    container.className = container.classList.contains("qb-result")
      ? "result-box qb-result result-error"
      : "result-box result-error";
    container.appendChild(el("strong", "", heading));
    container.appendChild(el("p", "", message));
  }

  // Theme switcher
  function initTheme() {
    var toggle = $("theme-toggle");
    toggle.addEventListener("click", function () {
      var current = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      var next = current === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try {
        localStorage.setItem("cdp-theme", next);
      } catch (e) {
        // ignore storage errors
      }
    });
  }

  // Convert a catalog generic_drug_name to a valid API drug_name filter value without changing the API.
  function toSafeDrugValue(name, allNames) {
    var lower = String(name || "").trim().toLowerCase();
    if (DRUG_REGEX.test(lower)) return lower;
    if (lower.length > 61) {
      var cut = lower.slice(0, 61);
      var lastSpace = cut.lastIndexOf(" ");
      var candidate = (lastSpace > 10 ? cut.slice(0, lastSpace) : cut).trim();
      if (DRUG_REGEX.test(candidate)) {
        var matches = allNames.filter(function (n) {
          return String(n).toLowerCase().indexOf(candidate) !== -1;
        });
        if (matches.length === 1) return candidate;
      }
    }
    return null;
  }

  // Load ONLY filter metadata from /api/catalog (never executes any count query on page load).
  function loadCatalog() {
    var badge = $("catalog-status");
    var condSelect = $("condition-select");
    var drugSelect = $("drug-select");
    var labSelect = $("lab-select");

    fetch("/api/catalog")
      .then(function (resp) {
        if (!resp.ok) throw new Error("Catalog unavailable");
        return resp.json();
      })
      .then(function (data) {
        var conditions = Array.isArray(data.conditions) ? data.conditions : [];
        conditions
          .slice()
          .sort(function (a, b) {
            return String(a.description).localeCompare(String(b.description));
          })
          .forEach(function (item) {
            var opt = el("option", "", item.description + " (" + item.code + ")");
            opt.value = item.code;
            condSelect.appendChild(opt);
          });

        var drugs = Array.isArray(data.drugs) ? data.drugs : [];
        var allDrugNames = drugs.map(function (d) { return d.generic_drug_name; });
        var addedDrugs = 0;
        drugs.forEach(function (item) {
          var safeVal = toSafeDrugValue(item.generic_drug_name, allDrugNames);
          if (!safeVal) return;
          var opt = el("option", "", item.generic_drug_name);
          opt.value = safeVal;
          drugSelect.appendChild(opt);
          addedDrugs += 1;
        });

        var labs = Array.isArray(data.labs) ? data.labs : [];
        labs
          .slice()
          .sort(function (a, b) {
            return String(a.description).localeCompare(String(b.description));
          })
          .forEach(function (item) {
            labUnitsByCode[item.code] = item.unit || "";
            var label = item.description + " (" + item.code + (item.unit ? ", " + item.unit : "") + ")";
            var opt = el("option", "", label);
            opt.value = item.code;
            labSelect.appendChild(opt);
          });

        badge.textContent =
          conditions.length + " conditions \u00b7 " + addedDrugs + " drugs \u00b7 " + labs.length + " labs";
        badge.classList.add("is-ready");
      })
      .catch(function () {
        badge.textContent = "Catalog unavailable";
      });
  }

  function initResearchQuestion() {
    var btn = $("rq-btn");
    var resultBox = $("rq-result");

    btn.addEventListener("click", function () {
      setLoading(btn, true, "Running\u2026", "Show Answer");
      fetch("/api/research-question")
        .then(function (resp) {
          if (resp.status === 403) {
            renderRefusal(resultBox);
            return null;
          }
          if (!resp.ok) {
            return resp.json().catch(function () { return {}; }).then(function (err) {
              renderError(
                resultBox,
                "Unable to complete query",
                err.detail || "The research database is temporarily unavailable."
              );
              return null;
            });
          }
          return resp.json();
        })
        .then(function (data) {
          if (!data) return;
          renderCountResult(
            resultBox,
            data.count,
            "Matching adult patients (aggregate count only; individual records are never returned).",
            ["SNOMED 44054006", "metformin (age \u2265 18)", "HbA1c > 5.7% after start"]
          );
        })
        .catch(function () {
          renderError(resultBox, "Connection error", "Could not reach the API server.");
        })
        .finally(function () {
          setLoading(btn, false, "Running\u2026", "Show Answer");
        });
    });
  }

  function updateLabUnitChip() {
    var code = $("lab-select").value;
    var chip = $("lab-unit");
    var unit = labUnitsByCode[code] || "";
    if (code && unit) {
      chip.textContent = unit;
      chip.hidden = false;
    } else {
      chip.textContent = "";
      chip.hidden = true;
    }
  }

  function showFormError(msg) {
    var node = $("form-error");
    if (!msg) {
      node.textContent = "";
      node.hidden = true;
    } else {
      node.textContent = msg;
      node.hidden = false;
    }
  }

  function buildPayloadAndTags() {
    var payload = {};
    var tags = [];

    var conditionCode = $("condition-select").value;
    var drugName = $("drug-select").value;
    var labCode = $("lab-select").value;
    var labOp = $("lab-op").value;
    var labValRaw = $("lab-value").value.trim();
    var afterDrug = $("after-first-drug").checked;
    var minAgeRaw = $("min-age").value.trim();
    var maxAgeRaw = $("max-age").value.trim();
    var gender = $("gender-select").value;

    if (conditionCode) {
      payload.condition_code = conditionCode;
      tags.push("Condition " + conditionCode);
    }
    if (drugName) {
      payload.drug_name = drugName;
      tags.push(drugName.length > 26 ? drugName.slice(0, 26) + "\u2026" : drugName);
    }

    var anyLab = Boolean(labCode || labOp || labValRaw);
    if (anyLab) {
      if (!labCode || !labOp || !labValRaw) {
        return { error: "Select a lab measurement, an operator, and a numeric value together." };
      }
      var parsedLab = Number(labValRaw);
      if (!Number.isFinite(parsedLab)) {
        return { error: "Lab value must be a finite number." };
      }
      payload.lab_code = labCode;
      payload.lab_op = labOp;
      payload.lab_value = parsedLab;
      var opText = { gt: ">", gte: "\u2265", lt: "<", lte: "\u2264", eq: "=" }[labOp] || labOp;
      var unit = labUnitsByCode[labCode] ? " " + labUnitsByCode[labCode] : "";
      tags.push(labCode + " " + opText + " " + parsedLab + unit);
    }

    if (afterDrug) {
      if (!drugName || !labCode) {
        return { error: "Checking labs after first medication requires both a medication and a lab filter." };
      }
      payload.after_first_drug = true;
      tags.push("After first drug date");
    }

    if (minAgeRaw || maxAgeRaw) {
      if (!drugName) {
        return { error: "Age-at-first-drug filters require selecting a medication." };
      }
      if (minAgeRaw) {
        var minAge = Number(minAgeRaw);
        if (!Number.isInteger(minAge) || minAge < 0 || minAge > 120) {
          return { error: "Min age must be a whole number between 0 and 120." };
        }
        payload.min_age_at_first_drug = minAge;
        tags.push("Age \u2265 " + minAge);
      }
      if (maxAgeRaw) {
        var maxAge = Number(maxAgeRaw);
        if (!Number.isInteger(maxAge) || maxAge < 0 || maxAge > 120) {
          return { error: "Max age must be a whole number between 0 and 120." };
        }
        payload.max_age_at_first_drug = maxAge;
        tags.push("Age \u2264 " + maxAge);
      }
      if (payload.min_age_at_first_drug !== undefined && payload.max_age_at_first_drug !== undefined && payload.min_age_at_first_drug > payload.max_age_at_first_drug) {
        return { error: "Min age cannot be greater than max age." };
      }
    }

    if (gender) {
      payload.gender = gender;
      tags.push("Gender " + gender);
    }

    if (Object.keys(payload).length === 0) {
      return { error: "Choose at least one filter before running a count query." };
    }

    return { payload: payload, tags: tags };
  }

  function resetBuilder() {
    $("query-form").reset();
    showFormError("");
    updateLabUnitChip();
    var resultBox = $("qb-result");
    clearNode(resultBox);
    resultBox.className = "result-box qb-result result-idle";
    var placeholder = el("div", "result-placeholder");
    placeholder.appendChild(el("p", "placeholder-title", "No query run yet"));
    placeholder.appendChild(
      el("p", "", "Select one or more filters and click Run Count Query. Individual patient records are never returned.")
    );
    resultBox.appendChild(placeholder);
  }

  function initQueryBuilder() {
    var form = $("query-form");
    var btn = $("run-query-btn");
    var resultBox = $("qb-result");

    $("lab-select").addEventListener("change", updateLabUnitChip);
    $("reset-form-btn").addEventListener("click", resetBuilder);

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      showFormError("");

      var built = buildPayloadAndTags();
      if (built.error) {
        showFormError(built.error);
        return;
      }

      setLoading(btn, true, "Querying\u2026", "Run Count Query");
      fetch("/api/count", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(built.payload),
      })
        .then(function (resp) {
          if (resp.status === 403) {
            renderRefusal(resultBox);
            return null;
          }
          if (resp.status === 422) {
            return resp.json().catch(function () { return {}; }).then(function () {
              showFormError("Invalid filter combination. Please review your selections and try again.");
              return null;
            });
          }
          if (!resp.ok) {
            return resp.json().catch(function () { return {}; }).then(function (err) {
              renderError(
                resultBox,
                "Unable to complete query",
                err.detail || "The research database is temporarily unavailable."
              );
              return null;
            });
          }
          return resp.json();
        })
        .then(function (data) {
          if (!data) return;
          renderCountResult(
            resultBox,
            data.count,
            "Matching patients across the selected filters (aggregate count only).",
            built.tags
          );
        })
        .catch(function () {
          renderError(resultBox, "Connection error", "Could not reach the API server.");
        })
        .finally(function () {
          setLoading(btn, false, "Querying\u2026", "Run Count Query");
        });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTheme();
    loadCatalog();
    initResearchQuestion();
    initQueryBuilder();
  });
})();
