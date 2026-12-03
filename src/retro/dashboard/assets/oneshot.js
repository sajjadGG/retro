/* Generated evals: one-shot tasksets (problem, grader, start commit per trace). */
(function (global) {
  "use strict";

  var C = global.RETRO.core;
  var el = C.el;
  var fmt = C.fmt;
  var views = global.RETRO.views;
  var REF = (C.manifest.oneshot || {}).index;
  var STATUS = {
    task: {label: "task", tone: "success", color: "var(--good)", text: "Accepted: problem, grader and start commit published"},
    ineligible: {label: "declined", tone: "abandoned", color: "var(--neutral)", text: "The agent judged the trace not gradable (NO)"},
    invalid: {label: "invalid", tone: "partial", color: "var(--warn)", text: "Accepted, but the files broke the task contract after retries"},
    failed: {label: "failed", tone: "failed", color: "var(--bad)", text: "The generator run itself failed"}
  };
  var ORDER = ["task", "ineligible", "invalid", "failed"];

  function list(value) { return Array.isArray(value) ? value : []; }
  function info(status) { return STATUS[status] || {label: status || "unknown", tone: "unknown", color: "var(--line)", text: ""}; }
  function statusPill(status) {
    var meta = info(status);
    return el("span", {class: "pill " + meta.tone, text: meta.label, title: meta.text});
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
  function taskHref(setId, taskId) { return C.buildHash("generated-task", encodeURIComponent(setId) + "/" + taskId, {}); }
  function setHref(setId, params) {
    var out = {set: setId};
    Object.keys(params || {}).forEach(function (key) { out[key] = params[key]; });
    return C.buildHash("generated", "", out);
  }
  function empty(host, text) { host.appendChild(el("p", {class: "empty", text: text})); }

  function loadIndex(host, done) {
    if (!REF) {
      empty(host, "This dashboard generation has no generated-eval data. Rebuild with `retro dashboard build`.");
      return;
    }
    C.loadShard(REF.name, REF.file, function (payload) {
      if (!payload) { empty(host, "Could not load " + REF.file + ". Rebuild the dashboard."); return; }
      done(payload);
    });
  }
  function loadSet(taskset, done) {
    C.loadShard(taskset.ref.name, taskset.ref.file, function (payload) { done(payload || {tasks: {}}); });
  }

  /* ---------- small renderers -------------------------------------------- */

  function funnel(counts, total) {
    var bar = el("div", {class: "bar oneshot-funnel", role: "img", "aria-label": "Per-trace decisions"});
    var legend = el("div", {class: "legend"});
    ORDER.forEach(function (status) {
      var value = counts[status] || 0;
      var meta = info(status);
      if (value) {
        bar.appendChild(el("span", {style: "width:" + (total ? value / total * 100 : 0) + "%;background:" + meta.color,
          title: meta.label + ": " + value}));
      }
      legend.appendChild(el("span", {title: meta.text}, [el("i", {style: "background:" + meta.color}), meta.label + " " + fmt.int(value)]));
    });
    return el("div", null, [bar, legend]);
  }

  function inline(text) {
    var nodes = [];
    var pattern = /(`[^`]+`|\*\*[^*]+\*\*)/g;
    var last = 0, match;
    while ((match = pattern.exec(text)) !== null) {
      if (match.index > last) { nodes.push(text.slice(last, match.index)); }
      var token = match[0];
      nodes.push(token[0] === "`" ? el("code", {text: token.slice(1, -1)}) : el("strong", {text: token.slice(2, -2)}));
      last = match.index + token.length;
    }
    if (last < text.length) { nodes.push(text.slice(last)); }
    return nodes;
  }

  /* A deliberately small Markdown subset, built as DOM nodes only. */
  function markdown(source) {
    var root = el("div", {class: "oneshot-md"});
    var lines = String(source || "").split("\n");
    var listNode = null, code = null, para = [];
    function flush() {
      if (para.length) { root.appendChild(el("p", null, inline(para.join(" ")))); para = []; }
    }
    lines.forEach(function (line) {
      if (code !== null) {
        if (/^```/.test(line)) { root.appendChild(el("pre", {class: "oneshot-code"}, [el("code", {text: code.join("\n")})])); code = null; }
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
    if (code !== null) { root.appendChild(el("pre", {class: "oneshot-code"}, [el("code", {text: code.join("\n")})])); }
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
    return el("pre", {class: "oneshot-code numbered"}, [body]);
  }

  function copyButton(text, label) {
    var button = el("button", {type: "button", class: "ghost", text: label || "copy"});
    button.addEventListener("click", function () {
      var done = function () { button.textContent = "copied"; setTimeout(function () { button.textContent = label || "copy"; }, 1200); };
      if (global.navigator && global.navigator.clipboard) { global.navigator.clipboard.writeText(text).then(done, function () {}); }
    });
    return button;
  }

  function kv(entries) {
    var children = [];
    entries.forEach(function (entry) {
      if (entry[1] === undefined) { return; }
      children.push(el("dt", {text: entry[0]}));
      children.push(el("dd", null, [entry[1] === null || entry[1] === "" ? "—" : entry[1]]));
    });
    return el("dl", {class: "kv"}, children);
  }

  /* ---------- list view: #/generated ------------------------------------- */

  views.generated = function (container, ctx) {
    container.appendChild(el("h1", {text: "Generated evals"}));
    container.appendChild(el("p", {class: "sub", text: "One-shot tasksets: for each trace an agent declined or wrote a problem, " +
      "a runnable grader and the commit to solve from. Review what was accepted, why the rest was declined, " +
      "and the session evidence behind every task."}));
    var host = el("div");
    container.appendChild(host);
    loadIndex(host, function (index) {
      var tasksets = list(index.tasksets);
      if (!tasksets.length) {
        empty(host, "No one-shot tasksets in this archive yet. Generate one with " +
          "retro.taskgen.generate(\"one-shot\", dataset, taskset_id=...) and rebuild the dashboard.");
        return;
      }
      var current = tasksets.filter(function (t) { return t.id === ctx.params.set; })[0] || tasksets[0];
      loadSet(current, function (detail) { renderSet(host, ctx, tasksets, current, detail.tasks || {}); });
    });
  };

  function renderSet(host, ctx, tasksets, taskset, details) {
    var params = ctx.params;
    var status = params.status || "";
    var project = params.project || "";
    var query = (params.q || "").toLowerCase();
    var counts = taskset.decision_counts || {};
    var total = taskset.trace_count || 0;
    var generator = taskset.generator || {};
    var failures = (counts.invalid || 0) + (counts.failed || 0);

    if (tasksets.length > 1) {
      host.appendChild(el("div", {class: "filters"}, [el("label", null, ["taskset ", el("select", {"aria-label": "taskset",
        onchange: function (event) { C.go("generated", "", {set: event.target.value}); }},
        tasksets.map(function (t) {
          return el("option", {value: t.id, selected: t.id === taskset.id ? "" : null,
            text: t.id + " · " + fmt.int(t.task_count) + "/" + fmt.int(t.trace_count) + " · " + (t.created_at || "")});
        }))])]));
    }

    host.appendChild(el("div", {class: "grid cards"}, [
      C.kpi("traces", fmt.int(total), null, "inputs to the generator"),
      C.kpi("tasks", fmt.int(taskset.task_count), null, total ? fmt.pct(taskset.task_count / total, 0) + " accepted" : ""),
      C.kpi("declined", fmt.int(counts.ineligible || 0), null, "agent answered NO"),
      C.kpi("invalid / failed", fmt.int(failures), null, failures ? "see reasons below" : "none"),
      C.kpi("generator", generator.model || "default", null, (generator.harness || "?") + " · ghostlab " + (generator.ghostlab_version || "?"))
    ]));

    var stageText = list(taskset.stages).map(function (stage) {
      return stage.name + ": " + fmt.int(stage.done) + " done" + (stage.cached ? " (" + fmt.int(stage.cached) + " cached)" : "") +
        (stage.failed ? ", " + fmt.int(stage.failed) + " failed" : "");
    }).join(" → ");
    host.appendChild(C.panel("Decisions", [
      funnel(counts, total),
      el("p", {class: "muted", text: "Taskset " + taskset.id + " · generated " + when(taskset.created_at) +
        (stageText ? " · pipeline " + stageText : "")}),
      el("p", {class: "mono muted", text: taskset.path})
    ]));

    var decisions = list(taskset.decisions);
    var projects = Object.keys(decisions.reduce(function (acc, row) { if (row.project) { acc[row.project] = 1; } return acc; }, {})).sort();
    var filtered = decisions.filter(function (row) {
      if (status && row.status !== status) { return false; }
      if (project && row.project !== project) { return false; }
      if (query) {
        var hay = [row.title, row.reason, row.trace_key, row.project, row.prompt].join(" ").toLowerCase();
        if (hay.indexOf(query) === -1) { return false; }
      }
      return true;
    });

    var search = el("input", {type: "search", placeholder: "search title, reason, prompt…", value: params.q || "",
      "aria-label": "Search generated tasks"});
    search.addEventListener("keydown", function (event) {
      if (event.key === "Enter") { C.go("generated", "", {set: taskset.id, status: status, project: project, q: search.value}); }
    });
    host.appendChild(el("div", {class: "filters"}, [
      el("div", {class: "chips", role: "group", "aria-label": "Filter by decision"}, [""].concat(ORDER).map(function (value) {
        var label = value ? info(value).label + " " + fmt.int(counts[value] || 0) : "all " + fmt.int(total);
        return el("button", {type: "button", "aria-pressed": value === status ? "true" : "false", text: label,
          onclick: function () { C.go("generated", "", {set: taskset.id, status: value, project: project, q: params.q || ""}); }});
      })),
      projects.length > 1 ? el("select", {"aria-label": "project", onchange: function (event) {
        C.go("generated", "", {set: taskset.id, status: status, project: event.target.value, q: params.q || ""});
      }}, [""].concat(projects).map(function (value) {
        return el("option", {value: value, selected: value === project ? "" : null, text: value || "all projects"});
      })) : null,
      search
    ]));

    var accepted = filtered.filter(function (row) { return row.status === "task"; });
    if (accepted.length) {
      host.appendChild(el("h2", {class: "oneshot-heading", text: "Accepted tasks (" + accepted.length + ")"}));
      host.appendChild(el("div", {class: "grid oneshot-cards"}, accepted.map(function (row) {
        var detail = details[row.task_id] || {};
        var excerpt = String(detail.problem || "").replace(/^#.*$/m, "").replace(/[`*#]/g, "").trim().slice(0, 320);
        return el("a", {class: "panel oneshot-card", href: taskHref(taskset.id, row.task_id)}, [
          el("div", {class: "oneshot-card-top"}, [statusPill(row.status),
            row.uses_model_judge ? el("span", {class: "pill partial", text: "model judge"}) : el("span", {class: "pill unknown", text: "script grader"}),
            el("span", {class: "muted mono", text: row.project || ""})]),
          el("h3", {class: "oneshot-card-title", text: row.title || row.task_id}),
          el("p", {class: "oneshot-excerpt", text: excerpt + (excerpt.length >= 320 ? "…" : "")}),
          el("div", {class: "muted oneshot-card-meta"}, [
            "start " , el("span", {class: "mono", text: short(row.start_commit)}),
            " · " + (row.start_commit_source || "?") + " · grader " + fmt.int(row.grader_lines || 0) + " lines · " +
              fmt.int(row.evidence_count || 0) + " evidence events"
          ])
        ]);
      })));
    }

    host.appendChild(el("h2", {class: "oneshot-heading", text: "Every trace (" + filtered.length + ")"}));
    if (!filtered.length) { empty(host, "No traces match these filters."); return; }
    host.appendChild(C.tableOf(["decision", "task or reason", "source session", "project", "start commit", "grader"],
      filtered.map(function (row) {
        var main = row.status === "task"
          ? el("a", {href: taskHref(taskset.id, row.task_id), text: row.title || row.task_id})
          : el("span", null, [el("span", {text: row.reason || "—"}),
            row.prompt ? el("div", {class: "muted oneshot-prompt", text: "Prompt: " + row.prompt}) : null]);
        return [statusPill(row.status), main,
          el("div", null, [sessionLink(row.trace_key, "", row.trace_key.split("/")[0] + " · " + (row.trace_key.split("/")[1] || "").slice(0, 8)),
            el("div", {class: "muted", text: row.started_at ? when(row.started_at) : ""})]),
          row.project || "—",
          el("span", {title: row.start_commit_source || ""}, [el("span", {class: "mono", text: short(row.start_commit)}),
            el("div", {class: "muted", text: row.start_commit_source || ""})]),
          row.status === "task" ? (fmt.int(row.grader_lines || 0) + " lines" + (row.uses_model_judge ? " · judge" : "")) : "—"];
      })));
  }

  /* ---------- detail view: #/generated-task/<set>/<task> ----------------- */

  views["generated-task"] = function (container, ctx) {
    var slash = ctx.id.lastIndexOf("/");
    var setId = decodeURIComponent(ctx.id.slice(0, slash));
    var taskId = ctx.id.slice(slash + 1);
    var host = el("div");
    container.appendChild(host);
    loadIndex(host, function (index) {
      var taskset = list(index.tasksets).filter(function (t) { return t.id === setId; })[0];
      if (!taskset) { empty(host, "Taskset " + setId + " is not in this dashboard."); return; }
      loadSet(taskset, function (detail) {
        var task = (detail.tasks || {})[taskId];
        if (!task) { empty(host, "Task " + taskId + " is not in taskset " + setId + "."); return; }
        renderTask(host, taskset, detail.tasks, task);
      });
    });
  };

  function renderTask(host, taskset, tasks, task) {
    var ids = list(taskset.decisions).filter(function (row) { return row.status === "task"; }).map(function (row) { return row.task_id; });
    var position = ids.indexOf(task.task_id);
    var prev = position > 0 ? ids[position - 1] : null;
    var next = position >= 0 && position < ids.length - 1 ? ids[position + 1] : null;
    host.appendChild(el("div", {class: "oneshot-nav"}, [
      el("a", {href: setHref(taskset.id), text: "← " + taskset.id}),
      el("span", {class: "muted", text: (position + 1) + " of " + ids.length}),
      prev ? el("a", {href: taskHref(taskset.id, prev), text: "‹ previous"}) : null,
      next ? el("a", {href: taskHref(taskset.id, next), text: "next ›"}) : null
    ]));
    host.appendChild(el("h1", {text: task.title || task.task_id}));
    host.appendChild(el("p", {class: "sub"}, [statusPill(task.status), " ",
      task.uses_model_judge ? el("span", {class: "pill partial", text: "model judge"}) : el("span", {class: "pill unknown", text: "script grader"}),
      " · " + (task.project || "unknown project") + " · ", el("span", {class: "mono", text: task.task_id})]));
    if (task.summary) { host.appendChild(el("p", {class: "oneshot-summary", text: task.summary})); }

    var generator = task.generator || {};
    var repo = task.repository || {};
    var worktree = "/tmp/" + task.task_id;
    var checkout = "git -C " + (repo.path || "<repo>") + " worktree add --detach " + worktree + " " + (task.start_commit || "<sha>");
    var grade = "python " + (task.files || {}).dir + "/grader.py --repo " + worktree;

    host.appendChild(el("div", {class: "grid two"}, [
      C.panel("Provenance", [kv([
        ["source session", sessionLink(task.trace_key)],
        ["session started", when(task.started_at)],
        ["original prompt", task.prompt ? el("span", {class: "oneshot-prompt", text: task.prompt}) : null],
        ["start commit", el("span", null, [el("span", {class: "mono", text: task.start_commit || "—"}), " ",
          task.start_commit ? copyButton(task.start_commit) : null])],
        ["commit source", el("span", null, [task.start_commit_source || "—",
          task.start_commit_event_id ? el("span", null, [" · ", sessionLink(task.trace_key, task.start_commit_event_id, "event")]) : null])],
        ["repository", repo.remote_url || repo.remote || "—"],
        ["local checkout", repo.path ? el("span", {class: "mono", text: repo.path}) : null],
        ["generator", (generator.harness || "?") + (generator.model ? " · " + generator.model : "")],
        ["generator answer", generator.answer || "—"]
      ])]),
      C.panel("Run it", [
        el("p", {class: "muted", text: "Check out the start commit, give the solver the problem, then grade its worktree. " +
          "The grader prints {score, passed, checks} as its last line."}),
        el("h3", {text: "1 · start state"}),
        el("div", {class: "oneshot-cmd"}, [el("code", {class: "mono", text: checkout}), copyButton(checkout)]),
        el("h3", {text: "2 · grade"}),
        el("div", {class: "oneshot-cmd"}, [el("code", {class: "mono", text: grade}), copyButton(grade)]),
        el("h3", {text: "files"}),
        kv([["task", el("span", {class: "mono", text: (task.files || {}).dir || "—"})],
          ["generator run", el("span", {class: "mono", text: (task.files || {}).agent_dir || "—"})]])
      ])
    ]));

    var problem = C.panel("Problem given to the solver", [
      el("div", {class: "oneshot-panel-actions"}, [copyButton(task.problem || "", "copy markdown")]),
      task.problem ? markdown(task.problem) : el("p", {class: "muted", text: "problem.md is missing"})
    ]);
    var grading = C.panel("How it is graded", [
      el("p", {text: task.grading || "No grading summary was written."}),
      el("details", {open: ""}, [
        el("summary", {text: "grader.py · " + fmt.int(task.grader_lines || 0) + " lines"}),
        el("div", {class: "oneshot-panel-actions"}, [copyButton(task.grader || "", "copy source")]),
        task.grader ? codeBlock(task.grader) : el("p", {class: "muted", text: "grader.py is missing"})
      ])
    ]);
    host.appendChild(el("div", {class: "grid oneshot-split"}, [problem, grading]));

    var evidence = list(task.evidence);
    host.appendChild(C.panel("Evidence from the trace (" + evidence.length + ")", [
      el("p", {class: "muted", text: "Events the generator cited as the work and its outcome. Open one to read it in the full transcript."}),
      el("ol", {class: "oneshot-evidence"}, evidence.map(function (event) {
        if (event.missing) {
          return el("li", null, [el("span", {class: "mono", text: event.event_id}), el("span", {class: "muted", text: " · not found in the normalized trace"})]);
        }
        return el("li", null, [
          el("div", {class: "oneshot-evidence-head"}, [
            sessionLink(task.trace_key, event.event_id, "#" + event.sequence + " " + event.actor + " · " + event.event_type),
            el("span", {class: "muted", text: event.timestamp ? " · " + when(event.timestamp) : ""})
          ]),
          event.text ? el("pre", {class: "oneshot-excerpt-pre", text: event.text}) : null
        ]);
      })),
      list(task.dropped_evidence).length ? el("p", {class: "muted",
        text: "Dropped (not in the trace): " + task.dropped_evidence.join(", ")}) : null
    ]));
  }
})(window);
