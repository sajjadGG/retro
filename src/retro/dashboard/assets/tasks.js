/* Tasks: taskgen runs (each a set of tasks) and task pages, plus shared eval plumbing. */
(function (global) {
  "use strict";

  var C = global.RETRO.core;
  var el = C.el;
  var fmt = C.fmt;
  var views = global.RETRO.views;
  var REF = (C.manifest.taskgen || {}).index;
  var STATUS = {
    task: {label: "task", tone: "success", color: "var(--good)", text: "Accepted: problem, grader and start commit published"},
    ineligible: {label: "declined", tone: "abandoned", color: "var(--neutral)", text: "The generator judged the trace not gradable"},
    filtered: {label: "filtered", tone: "partial", color: "var(--accent-2, #8a6d3b)", text: "Generated, then dropped by the baseline check, the reviewer or the near-duplicate filter"},
    invalid: {label: "invalid", tone: "partial", color: "var(--warn)", text: "Accepted, but the files broke the task contract after retries"},
    failed: {label: "failed", tone: "failed", color: "var(--bad)", text: "The generator run itself failed"}
  };
  var ORDER = ["task", "filtered", "ineligible", "invalid", "failed"];
  var selection = {run: null, refs: {}};

  function list(value) { return Array.isArray(value) ? value : []; }
  function info(status) { return STATUS[status] || {label: status || "unknown", tone: "unknown", color: "var(--line)", text: ""}; }
  function statusPill(status) {
    var meta = info(status);
    return el("span", {class: "pill " + meta.tone, text: meta.label, title: meta.text});
  }
  function graderPill(judge) {
    return judge ? el("span", {class: "pill partial", text: "model judge"}) : el("span", {class: "pill unknown", text: "script grader"});
  }
  function short(sha) { return sha ? String(sha).slice(0, 10) : "—"; }
  function epoch(value) { var parsed = Date.parse(value || ""); return isNaN(parsed) ? null : parsed / 1000; }
  function when(value) {
    var e = epoch(value);
    if (!e) { return value || "—"; }
    var ago = fmt.ago(e);
    return /ago|now/.test(ago) ? fmt.dateTime(e) + " (" + ago + ")" : fmt.dateTime(e);
  }
  function sessionLink(key, eventId, label) {
    if (!key) { return el("span", {class: "muted", text: "—"}); }
    return el("a", {class: "mono", href: C.buildHash("session", key, {event: eventId || "", range: "all", inc: "1"}),
      text: label || key, title: eventId ? "Open the source session at this event" : "Open the source session"});
  }
  function taskHref(runId, taskId) { return C.buildHash("task", encodeURIComponent(runId) + "/" + taskId, {}); }
  function evalHref(id) { return C.buildHash("eval", id, {}); }
  function empty(host, text) { host.appendChild(el("p", {class: "empty", text: text})); }
  function notice(host, text, failed) {
    host.appendChild(el("p", {class: failed ? "form-error" : "muted", role: failed ? "alert" : "status", text: text}));
  }

  /* ---------- data --------------------------------------------------------- */

  function loadIndex(host, done) {
    if (!REF) { empty(host, "This dashboard generation has no task data. Rebuild with `retro dashboard build`."); return; }
    C.loadShard(REF.name, REF.file, function (payload) {
      if (!payload) { empty(host, "Could not load " + REF.file + ". Rebuild the dashboard."); return; }
      done(payload);
    });
  }
  function loadRun(run, done) {
    C.loadShard(run.ref.name, run.ref.file, function (payload) { done(payload || {tasks: {}}); });
  }

  /* ---------- local eval API (retro dashboard serve) ----------------------- */

  var token = null;
  function local() {
    return global.location.protocol === "http:" &&
      ["127.0.0.1", "localhost", "[::1]"].indexOf(global.location.hostname) !== -1;
  }
  function request(path, method, payload, auth) {
    var options = {method: method || "GET", credentials: "same-origin", cache: "no-store", headers: {"Accept": "application/json"}};
    if (auth) { options.headers["X-Retro-Control-Token"] = auth; }
    if (payload !== undefined) { options.headers["Content-Type"] = "application/json"; options.body = JSON.stringify(payload); }
    return global.fetch("/api/" + path, options).then(function (response) {
      return response.text().then(function (text) {
        var body;
        try { body = JSON.parse(text); } catch (error) { throw new Error("The local dashboard server is unavailable (HTTP " + response.status + ")."); }
        if (!response.ok) { throw new Error(body.error || "Request failed: HTTP " + response.status); }
        return body;
      });
    });
  }
  function api(path, method, payload) {
    if (!local()) { return Promise.reject(new Error("Editing evals needs `retro dashboard serve`.")); }
    var ready = token ? Promise.resolve(token) : request("context").then(function (data) { token = data.control_token; return token; });
    return ready.then(function (auth) { return request(path, method, payload, auth); });
  }
  /* Evals come live from the server when served, else from the build-time shard. */
  function loadEvals(index, done) {
    if (!local()) { done(list(index.evals), false); return; }
    api("evals").then(function (data) { done(list(data.evals), true); }, function () { done(list(index.evals), false); });
  }
  function cliRefs(refs) { return refs.map(function (ref) { return "'" + ref + "'"; }).join(" "); }

  /* ---------- small renderers --------------------------------------------- */

  function funnel(counts, total) {
    var bar = el("div", {class: "bar taskgen-funnel", role: "img", "aria-label": "Per-trace decisions"});
    var legend = el("div", {class: "legend"});
    ORDER.forEach(function (status) {
      var value = counts[status] || 0;
      var meta = info(status);
      if (value) {
        bar.appendChild(el("span", {style: "width:" + (total ? value / total * 100 : 0) + "%;background:" + meta.color, title: meta.label + ": " + value}));
      }
      legend.appendChild(el("span", {title: meta.text}, [el("i", {style: "background:" + meta.color}), meta.label + " " + fmt.int(value)]));
    });
    return el("div", null, [bar, legend]);
  }
  function inline(text) {
    var nodes = [], pattern = /(`[^`]+`|\*\*[^*]+\*\*)/g, last = 0, match;
    while ((match = pattern.exec(text)) !== null) {
      if (match.index > last) { nodes.push(text.slice(last, match.index)); }
      var token = match[0];
      nodes.push(token[0] === "`" ? el("code", {text: token.slice(1, -1)}) : el("strong", {text: token.slice(2, -2)}));
      last = match.index + token.length;
    }
    if (last < text.length) { nodes.push(text.slice(last)); }
    return nodes;
  }
  /* A small Markdown subset, built as DOM nodes only. */
  function markdown(source) {
    var root = el("div", {class: "taskgen-md"});
    var listNode = null, code = null, para = [];
    function flush() { if (para.length) { root.appendChild(el("p", null, inline(para.join(" ")))); para = []; } }
    String(source || "").split("\n").forEach(function (line) {
      if (code !== null) {
        if (/^```/.test(line)) { root.appendChild(el("pre", {class: "taskgen-code"}, [el("code", {text: code.join("\n")})])); code = null; }
        else { code.push(line); }
        return;
      }
      if (/^```/.test(line)) { flush(); listNode = null; code = []; return; }
      var heading = /^(#{1,4})\s+(.*)$/.exec(line);
      var bullet = /^\s*(?:[-*]|\d+[.)])\s+(.*)$/.exec(line);
      if (heading) { flush(); listNode = null; root.appendChild(el("h" + Math.min(heading[1].length + 2, 5), null, inline(heading[2]))); }
      else if (bullet) {
        flush();
        if (!listNode) { listNode = el(/^\s*\d/.test(line) ? "ol" : "ul"); root.appendChild(listNode); }
        listNode.appendChild(el("li", null, inline(bullet[1])));
      } else if (!line.trim()) { flush(); listNode = null; }
      else if (listNode && /^\s{2,}/.test(line)) { listNode.lastChild.appendChild(document.createTextNode(" " + line.trim())); }
      else { listNode = null; para.push(line.trim()); }
    });
    if (code !== null) { root.appendChild(el("pre", {class: "taskgen-code"}, [el("code", {text: code.join("\n")})])); }
    flush();
    return root;
  }
  function codeBlock(source) {
    var lines = String(source || "").replace(/\n$/, "").split("\n");
    var width = String(lines.length).length;
    var body = el("code");
    lines.forEach(function (line, index) {
      var number = String(index + 1);
      body.appendChild(el("span", {class: "ln", "aria-hidden": "true", text: new Array(width - number.length + 1).join(" ") + number}));
      body.appendChild(document.createTextNode(line + "\n"));
    });
    return el("pre", {class: "taskgen-code numbered"}, [body]);
  }
  function copyButton(text, label) {
    var button = el("button", {type: "button", class: "ghost", text: label || "copy"});
    button.addEventListener("click", function () {
      var reset = function () { button.textContent = label || "copy"; };
      if (global.navigator && global.navigator.clipboard) {
        global.navigator.clipboard.writeText(text).then(function () { button.textContent = "copied"; setTimeout(reset, 1200); }, function () {});
      }
    });
    return button;
  }
  function command(text) { return el("div", {class: "taskgen-cmd"}, [el("code", {class: "mono", text: text}), copyButton(text)]); }
  function kv(entries) {
    var children = [];
    entries.forEach(function (entry) {
      if (entry[1] === undefined) { return; }
      children.push(el("dt", {text: entry[0]}));
      children.push(el("dd", null, [entry[1] === null || entry[1] === "" ? "—" : entry[1]]));
    });
    return el("dl", {class: "kv"}, children);
  }

  /* An "add to eval" control: pick an eval (or name a new one) and add refs. */
  function addToEval(refs, evals, editable, onDone) {
    var box = el("div", {class: "taskgen-add"});
    if (!refs().length) {
      box.appendChild(el("span", {class: "muted", text: "Select tasks to add them to an eval."}));
      return box;
    }
    if (!editable) {
      var target = evals.length ? evals[0].id : "my-eval";
      box.appendChild(el("span", {class: "muted", text: "To edit evals here, run `retro dashboard serve`. Or from a shell:"}));
      box.appendChild(command("retro eval " + (evals.length ? "add " + target : "create '" + target + "' --task") + " " +
        (evals.length ? cliRefs(refs()) : refs().map(function (ref) { return "'" + ref + "'"; }).join(" --task "))));
      return box;
    }
    var choice = el("select", {"aria-label": "eval"}, evals.map(function (item) {
      return el("option", {value: item.id, text: item.name + " (" + item.tasks.length + ")"});
    }).concat([el("option", {value: "__new__", text: "+ new eval…"})]));
    var name = el("input", {type: "text", placeholder: "new eval name", "aria-label": "new eval name", hidden: evals.length ? "" : null});
    choice.addEventListener("change", function () { name.hidden = choice.value !== "__new__"; if (!name.hidden) { name.focus(); } });
    if (!evals.length) { choice.value = "__new__"; }
    var status = el("span", {class: "muted", role: "status"});
    var button = el("button", {type: "button", class: "primary", text: "Add " + refs().length + " to eval"});
    button.addEventListener("click", function () {
      button.disabled = true;
      status.textContent = "saving…";
      var creating = choice.value === "__new__";
      var call = creating
        ? api("evals", "POST", {name: name.value, add: refs()})
        : api("evals/" + encodeURIComponent(choice.value) + "/tasks", "POST", {add: refs()});
      call.then(function (item) {
        status.textContent = "";
        onDone(item);
      }, function (error) {
        button.disabled = false;
        status.textContent = error.message;
        status.className = "form-error";
      });
    });
    box.appendChild(el("span", {class: "muted", text: refs().length + " selected →"}));
    box.appendChild(choice);
    box.appendChild(name);
    box.appendChild(button);
    box.appendChild(status);
    return box;
  }

  /* ---------- #/tasks: runs and their tasks -------------------------------- */

  views.tasks = function (container, ctx) {
    container.appendChild(el("h1", {text: "Tasks"}));
    container.appendChild(el("p", {class: "sub", text: "Each taskgen run turns traces into tasks: a problem, a runnable grader and the commit " +
      "to solve from. Select tasks to collect them into an eval."}));
    var host = el("div");
    container.appendChild(host);
    loadIndex(host, function (index) {
      var runs = list(index.runs);
      if (!runs.length) {
        empty(host, "No taskgen runs yet. Generate one with `retro taskgen generate <run-id>` and rebuild the dashboard.");
        return;
      }
      var run = runs.filter(function (r) { return r.id === ctx.params.run; })[0] || runs[0];
      if (selection.run !== run.id) { selection = {run: run.id, refs: {}}; }
      loadRun(run, function (detail) {
        loadEvals(index, function (evals, editable) {
          renderRuns(host, ctx, runs, run, detail.tasks || {}, evals, editable);
        });
      });
    });
  };

  function runCard(run, current) {
    var counts = run.decision_counts || {};
    var generator = run.generator || {};
    return el("a", {class: "panel taskgen-run" + (current ? " current" : ""), href: C.buildHash("tasks", "", {run: run.id}),
      "aria-current": current ? "true" : null}, [
      el("div", {class: "taskgen-run-head"}, [el("strong", {text: run.id}), el("span", {class: "muted", text: run.method})]),
      el("div", {class: "taskgen-run-count"}, [el("span", {class: "value", text: fmt.int(run.task_count)}),
        el("span", {class: "muted", text: " tasks from " + fmt.int(run.trace_count) + " traces"})]),
      funnel(counts, run.trace_count || 0),
      el("div", {class: "muted taskgen-run-meta", text: (generator.model || "default model") + " · " + (generator.harness || "?") +
        " · " + when(run.created_at)})
    ]);
  }

  function renderRuns(host, ctx, runs, run, details, evals, editable) {
    var params = ctx.params;
    var status = params.status || "";
    var project = params.project || "";
    var query = (params.q || "").toLowerCase();
    var counts = run.decision_counts || {};
    var memberships = {};
    evals.forEach(function (item) { item.tasks.forEach(function (task) { (memberships[task.ref] = memberships[task.ref] || []).push(item); }); });

    host.appendChild(el("h2", {class: "taskgen-heading", text: "Runs (" + runs.length + ")"}));
    host.appendChild(el("div", {class: "grid taskgen-runs"}, runs.map(function (item) { return runCard(item, item.id === run.id); })));

    var stageText = list(run.stages).map(function (stage) {
      return stage.name + " " + fmt.int(stage.done) + (stage.cached ? " (" + fmt.int(stage.cached) + " cached)" : "") +
        (stage.failed ? ", " + fmt.int(stage.failed) + " failed" : "");
    }).join(" → ");
    host.appendChild(el("h2", {class: "taskgen-heading", text: "Run " + run.id}));
    host.appendChild(el("p", {class: "muted", text: "generated " + when(run.created_at) + (stageText ? " · pipeline " + stageText : "") + " · " + run.path}));
    var facts = [];
    if (run.reviewer) { facts.push("reviewed by " + (run.reviewer.model || "default model") + " · " + (run.reviewer.harness || "?")); }
    if (run.sampling && list(run.sampling.projects).length) {
      facts.push("sampled " + list(run.sampling.projects).map(function (p) {
        return p.project.replace(/^github\.com\//, "") + " " + p.selected + "/" + p.available;
      }).join(", "));
    }
    if (run.kind_counts) {
      facts.push("kinds " + Object.keys(run.kind_counts).map(function (k) { return k + " " + run.kind_counts[k]; }).join(", "));
    }
    if (facts.length) { host.appendChild(el("p", {class: "muted", text: facts.join(" · ")})); }

    var decisions = list(run.decisions);
    var projects = Object.keys(decisions.reduce(function (acc, row) { if (row.project) { acc[row.project] = 1; } return acc; }, {})).sort();
    var filtered = decisions.filter(function (row) {
      if (status && row.status !== status) { return false; }
      if (project && row.project !== project) { return false; }
      if (query && [row.title, row.reason, row.trace_key, row.project, row.prompt].join(" ").toLowerCase().indexOf(query) === -1) { return false; }
      return true;
    });
    function go(changes) {
      var next = {run: run.id, status: status, project: project, q: params.q || ""};
      Object.keys(changes).forEach(function (key) { next[key] = changes[key]; });
      C.go("tasks", "", next);
    }
    var search = el("input", {type: "search", placeholder: "search title, reason, prompt…", value: params.q || "", "aria-label": "Search tasks"});
    search.addEventListener("keydown", function (event) { if (event.key === "Enter") { go({q: search.value}); } });
    host.appendChild(el("div", {class: "filters"}, [
      el("div", {class: "chips", role: "group", "aria-label": "Filter by decision"}, [""].concat(ORDER).map(function (value) {
        var label = value ? info(value).label + " " + fmt.int(counts[value] || 0) : "all " + fmt.int(run.trace_count);
        return el("button", {type: "button", "aria-pressed": value === status ? "true" : "false", text: label, onclick: function () { go({status: value}); }});
      })),
      projects.length > 1 ? el("select", {"aria-label": "project", onchange: function (event) { go({project: event.target.value}); }},
        [""].concat(projects).map(function (value) {
          return el("option", {value: value, selected: value === project ? "" : null, text: value || "all projects"});
        })) : null,
      search
    ]));

    var accepted = filtered.filter(function (row) { return row.status === "task"; });
    function selectedRefs() { return Object.keys(selection.refs).filter(function (ref) { return selection.refs[ref]; }); }
    var toolbar = el("div", {class: "panel taskgen-toolbar"});
    function renderToolbar() {
      C.clear(toolbar);
      var all = accepted.length && accepted.every(function (row) { return selection.refs[row.ref]; });
      toolbar.appendChild(el("label", {class: "taskgen-check"}, [el("input", {type: "checkbox", checked: all ? "" : null,
        "aria-label": "Select every visible task", onchange: function (event) {
          accepted.forEach(function (row) { selection.refs[row.ref] = event.target.checked; });
          syncChecks(); renderToolbar();
        }}), " all " + accepted.length]));
      toolbar.appendChild(addToEval(selectedRefs, evals, editable, function (item) {
        selection.refs = {};
        C.go("eval", item.id, {});
      }));
    }
    var checks = [];
    function syncChecks() { checks.forEach(function (box) { box.checked = !!selection.refs[box.getAttribute("data-ref")]; }); }

    if (accepted.length) {
      host.appendChild(el("h2", {class: "taskgen-heading", text: "Tasks (" + accepted.length + ")"}));
      renderToolbar();
      host.appendChild(toolbar);
      host.appendChild(el("div", {class: "grid taskgen-cards"}, accepted.map(function (row) {
        var detail = details[row.task_id] || {};
        var excerpt = String(detail.problem || "").replace(/^#.*$/m, "").replace(/[`*#]/g, "").trim().slice(0, 300);
        var box = el("input", {type: "checkbox", "data-ref": row.ref, "aria-label": "Select " + (row.title || row.task_id),
          checked: selection.refs[row.ref] ? "" : null, onchange: function (event) { selection.refs[row.ref] = event.target.checked; renderToolbar(); }});
        checks.push(box);
        var inEvals = memberships[row.ref] || [];
        return el("div", {class: "panel taskgen-card" + (selection.refs[row.ref] ? " picked" : "")}, [
          el("div", {class: "taskgen-card-top"}, [box, statusPill(row.status), graderPill(row.uses_model_judge),
            row.kind ? el("span", {class: "pill unknown", text: row.kind}) : null,
            row.review_total ? el("span", {class: "pill success", title: "Reviewer score out of 25", text: row.review_total + "/25"}) : null,
            el("span", {class: "muted mono", text: row.project || ""})]),
          el("a", {class: "taskgen-card-title", href: taskHref(run.id, row.task_id), text: row.title || row.task_id}),
          el("p", {class: "taskgen-excerpt", text: excerpt + (excerpt.length >= 300 ? "…" : "")}),
          el("div", {class: "muted taskgen-card-meta"}, [
            "start ", el("span", {class: "mono", text: short(row.start_commit)}),
            " · grader " + fmt.int(row.grader_lines || 0) + " lines · " + fmt.int(row.evidence_count || 0) + " evidence"
          ]),
          inEvals.length ? el("div", {class: "taskgen-in-evals"}, ["in "].concat(inEvals.map(function (item) {
            return el("a", {class: "tag", href: evalHref(item.id), text: item.name});
          }))) : null
        ]);
      })));
    }

    host.appendChild(el("h2", {class: "taskgen-heading", text: "Every trace in this run (" + filtered.length + ")"}));
    if (!filtered.length) { empty(host, "No traces match these filters."); return; }
    host.appendChild(C.tableOf(["decision", "task or reason", "source session", "project", "start commit", "grader"],
      filtered.map(function (row) {
        var main = row.status === "task"
          ? el("a", {href: taskHref(run.id, row.task_id), text: row.title || row.task_id})
          : el("span", null, [
            row.title ? (row.has_detail ? el("a", {href: taskHref(run.id, row.task_id), text: row.title}) : el("strong", {text: row.title})) : null,
            el("div", {text: (row.filter_stage ? row.filter_stage + ": " : "") + (row.reason || "—")}),
            row.prompt ? el("div", {class: "muted taskgen-prompt", text: "Prompt: " + row.prompt}) : null]);
        var parts = String(row.trace_key || "").split("/");
        return [statusPill(row.status), main,
          el("div", null, [sessionLink(row.trace_key, "", parts[0] + " · " + (parts[1] || "").slice(0, 8)),
            el("div", {class: "muted", text: row.started_at ? when(row.started_at) : ""})]),
          row.project || "—",
          el("span", null, [el("span", {class: "mono", text: short(row.start_commit)}), el("div", {class: "muted", text: row.start_commit_source || ""})]),
          row.status === "task" ? fmt.int(row.grader_lines || 0) + " lines" + (row.uses_model_judge ? " · judge" : "") : "—"];
      })));
  }

  function reviewPanel(review, baseline) {
    var children = [];
    if (review) {
      var scores = review.scores || {};
      children.push(el("p", null, [statusPill(review.verdict === "keep" ? "task" : "filtered"), " ",
        el("strong", {text: (review.kind || "?") + " · " + (review.difficulty || "?") + " · " + (review.total || 0) + "/25"}),
        el("span", {class: "muted", text: " reviewed by " + (review.model || "?")})]));
      children.push(el("div", {class: "taskgen-scores"}, Object.keys(scores).map(function (name) {
        return el("div", {class: "taskgen-score", title: name + ": " + scores[name] + "/5"}, [
          el("span", {class: "muted", text: name.replace(/_/g, " ")}),
          el("span", {class: "bar"}, [el("span", {style: "width:" + scores[name] * 20 + "%;background:" + (scores[name] >= 3 ? "var(--good)" : "var(--bad)")})]),
          el("strong", {text: String(scores[name])})]);
      })));
      if (review.reason) { children.push(el("p", {text: review.reason})); }
      if (list(review.issues).length) { children.push(el("ul", null, review.issues.map(function (issue) { return el("li", {text: issue}); }))); }
    }
    if (baseline) {
      var verdict = baseline.status === "graded"
        ? (baseline.passed ? "passed (task already solved at start)" : "failed as expected, score " + baseline.score)
        : baseline.status + (baseline.reason ? ": " + baseline.reason : (baseline.exit_code !== undefined && baseline.exit_code !== null ? " (exit " + baseline.exit_code + ")" : ""));
      children.push(el("h3", {text: "grader on the start commit"}));
      children.push(el("p", {text: verdict}));
      var output = [baseline.stdout_tail, baseline.stderr_tail].filter(Boolean).join("\n");
      if (output) { children.push(el("details", null, [el("summary", {text: "grader output"}), el("pre", {class: "taskgen-excerpt-pre", text: output})])); }
    }
    return C.panel("Review", children);
  }

  /* ---------- #/task/<run>/<task> ----------------------------------------- */

  views.task = function (container, ctx) {
    var slash = ctx.id.lastIndexOf("/");
    var runId = decodeURIComponent(ctx.id.slice(0, slash));
    var taskId = ctx.id.slice(slash + 1);
    var host = el("div");
    container.appendChild(host);
    loadIndex(host, function (index) {
      var run = list(index.runs).filter(function (r) { return r.id === runId; })[0];
      if (!run) { empty(host, "Run " + runId + " is not in this dashboard."); return; }
      loadRun(run, function (detail) {
        var task = (detail.tasks || {})[taskId];
        if (!task) { empty(host, "Task " + taskId + " is not in run " + runId + "."); return; }
        loadEvals(index, function (evals, editable) { renderTask(host, run, task, evals, editable); });
      });
    });
  };

  function renderTask(host, run, task, evals, editable) {
    var ids = list(run.decisions).filter(function (row) { return row.has_detail && row.status === task.status; }).map(function (row) { return row.task_id; });
    var position = ids.indexOf(task.task_id);
    var prev = position > 0 ? ids[position - 1] : null;
    var next = position >= 0 && position < ids.length - 1 ? ids[position + 1] : null;
    host.appendChild(el("div", {class: "taskgen-nav"}, [
      el("a", {href: C.buildHash("tasks", "", {run: run.id}), text: "← run " + run.id}),
      el("span", {class: "muted", text: (position + 1) + " of " + ids.length}),
      prev ? el("a", {href: taskHref(run.id, prev), text: "‹ previous"}) : null,
      next ? el("a", {href: taskHref(run.id, next), text: "next ›"}) : null
    ]));
    host.appendChild(el("h1", {text: task.title || task.task_id}));
    host.appendChild(el("p", {class: "sub"}, [statusPill(task.status), " ", graderPill(task.uses_model_judge),
      " · " + (task.project || "unknown project") + " · ", el("span", {class: "mono", text: task.ref})]));
    if (task.summary) { host.appendChild(el("p", {class: "taskgen-summary", text: task.summary})); }

    var inEvals = evals.filter(function (item) { return item.tasks.some(function (t) { return t.ref === task.ref; }); });
    var others = evals.filter(function (item) { return inEvals.indexOf(item) === -1; });
    var evalPanel = C.panel("Evals", [
      inEvals.length ? el("div", {class: "taskgen-in-evals"}, inEvals.map(function (item) {
        var remove = editable ? el("button", {type: "button", class: "ghost", text: "remove", title: "Remove from " + item.name, onclick: function () {
          api("evals/" + encodeURIComponent(item.id) + "/tasks", "POST", {remove: [task.ref]}).then(function () { global.location.reload(); },
            function (error) { evalPanel.appendChild(el("p", {class: "form-error", text: error.message})); });
        }}) : null;
        return el("span", {class: "taskgen-eval-chip"}, [el("a", {class: "tag", href: evalHref(item.id), text: item.name}), remove]);
      })) : el("p", {class: "muted", text: "Not in any eval yet."}),
      addToEval(function () { return [task.ref]; }, others, editable, function (item) { C.go("eval", item.id, {}); })
    ]);
    host.appendChild(evalPanel);

    if (task.review || task.baseline) { host.appendChild(reviewPanel(task.review, task.baseline)); }
    var generator = task.generator || {};
    var repo = task.repository || {};
    var worktree = "/tmp/" + task.task_id;
    var checkout = "git -C " + (repo.path || "<repo>") + " worktree add --detach " + worktree + " " + (task.start_commit || "<sha>");
    var grade = "python " + (task.files || {}).dir + "/grader.py --repo " + worktree;
    host.appendChild(el("div", {class: "grid two taskgen-split"}, [
      C.panel("Provenance", [kv([
        ["source session", sessionLink(task.trace_key)],
        ["session started", when(task.started_at)],
        ["original prompt", task.prompt ? el("span", {class: "taskgen-prompt", text: task.prompt}) : null],
        ["start commit", el("span", null, [el("span", {class: "mono", text: task.start_commit || "—"}), " ", task.start_commit ? copyButton(task.start_commit) : null])],
        ["commit source", el("span", null, [task.start_commit_source || "—",
          task.start_commit_event_id ? el("span", null, [" · ", sessionLink(task.trace_key, task.start_commit_event_id, "event")]) : null])],
        ["repository", repo.remote_url || repo.remote || "—"],
        ["local checkout", repo.path ? el("span", {class: "mono", text: repo.path}) : null],
        ["generator", (generator.harness || "?") + (generator.model ? " · " + generator.model : "")],
        ["generator answer", generator.answer || "—"]
      ])]),
      C.panel("Run it", [
        el("p", {class: "muted", text: "Check out the start commit, give the solver the problem, then grade its worktree. The grader prints {score, passed, checks} as its last line."}),
        el("h3", {text: "1 · start state"}), command(checkout),
        el("h3", {text: "2 · grade"}), command(grade),
        el("h3", {text: "files"}),
        kv([["task", el("span", {class: "mono", text: (task.files || {}).dir || "—"})],
          ["generator run", el("span", {class: "mono", text: (task.files || {}).agent_dir || "—"})]])
      ])
    ]));

    host.appendChild(el("div", {class: "grid taskgen-split"}, [
      C.panel("Problem given to the solver", [
        el("div", {class: "taskgen-panel-actions"}, [copyButton(task.problem || "", "copy markdown")]),
        task.problem ? markdown(task.problem) : el("p", {class: "muted", text: "problem.md is missing"})
      ]),
      C.panel("How it is graded", [
        el("p", {text: task.grading || "No grading summary was written."}),
        el("details", {open: ""}, [
          el("summary", {text: "grader.py · " + fmt.int(task.grader_lines || 0) + " lines"}),
          el("div", {class: "taskgen-panel-actions"}, [copyButton(task.grader || "", "copy source")]),
          task.grader ? codeBlock(task.grader) : el("p", {class: "muted", text: "grader.py is missing"})
        ])
      ])
    ]));

    var evidence = list(task.evidence);
    host.appendChild(C.panel("Evidence from the trace (" + evidence.length + ")", [
      el("p", {class: "muted", text: "Events the generator cited as the work and its outcome. Open one to read it in the full transcript."}),
      el("ol", {class: "taskgen-evidence"}, evidence.map(function (event) {
        if (event.missing) {
          return el("li", null, [el("span", {class: "mono", text: event.event_id}), el("span", {class: "muted", text: " · not found in the normalized trace"})]);
        }
        return el("li", null, [
          el("div", {class: "taskgen-evidence-head"}, [
            sessionLink(task.trace_key, event.event_id, "#" + event.sequence + " " + event.actor + " · " + event.event_type),
            el("span", {class: "muted", text: event.timestamp ? " · " + when(event.timestamp) : ""})
          ]),
          event.text ? el("pre", {class: "taskgen-excerpt-pre", text: event.text}) : null
        ]);
      })),
      list(task.dropped_evidence).length ? el("p", {class: "muted", text: "Dropped (not in the trace): " + task.dropped_evidence.join(", ")}) : null
    ]));
  }

  global.RETRO.taskgen = {
    loadIndex: loadIndex, loadEvals: loadEvals, api: api, local: local, empty: empty, notice: notice,
    statusPill: statusPill, graderPill: graderPill, short: short, when: when, sessionLink: sessionLink,
    taskHref: taskHref, evalHref: evalHref, command: command, copyButton: copyButton, cliRefs: cliRefs
  };
})(window);
