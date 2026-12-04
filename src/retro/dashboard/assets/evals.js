/* Evals: named lists of tasks picked from taskgen runs. */
(function (global) {
  "use strict";

  var C = global.RETRO.core;
  var T = global.RETRO.taskgen;
  var el = C.el;
  var fmt = C.fmt;
  var views = global.RETRO.views;

  function list(value) { return Array.isArray(value) ? value : []; }
  function projectsOf(item) {
    var counts = {};
    item.tasks.forEach(function (task) { var key = task.project || "unknown"; counts[key] = (counts[key] || 0) + 1; });
    return counts;
  }
  function failure(host) {
    return function (error) {
      var old = host.querySelector(".form-error");
      if (old) { old.remove(); }
      host.appendChild(el("p", {class: "form-error", role: "alert", text: error.message}));
    };
  }

  function createForm(onCreated) {
    var form = el("form", {class: "panel eval-create"});
    var name = el("input", {type: "text", required: "", placeholder: "Name, e.g. retro dashboard fixes", "aria-label": "Eval name"});
    var description = el("input", {type: "text", placeholder: "What should this eval measure? (optional)", "aria-label": "Eval description"});
    var button = el("button", {type: "submit", class: "primary", text: "Create eval"});
    form.appendChild(el("h2", {text: "New eval"}));
    form.appendChild(el("div", {class: "eval-create-row"}, [name, description, button]));
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      button.disabled = true;
      T.api("evals", "POST", {name: name.value, description: description.value}).then(onCreated, function (error) {
        button.disabled = false;
        failure(form)(error);
      });
    });
    return form;
  }

  /* ---------- #/evals ----------------------------------------------------- */

  views.evals = function (container) {
    container.appendChild(el("h1", {text: "Evals"}));
    container.appendChild(el("p", {class: "sub", text: "An eval is a named list of tasks you picked from taskgen runs. " +
      "Add tasks from the Tasks page; export an eval to run it."}));
    var host = el("div");
    container.appendChild(host);
    T.loadIndex(host, function (index) {
      T.loadEvals(index, function (evals, editable) {
        if (editable) {
          host.appendChild(createForm(function (item) { C.go("eval", item.id, {}); }));
        } else {
          host.appendChild(el("div", {class: "panel"}, [
            el("p", {class: "muted", text: "This is a static build, so evals are read-only here. Run `retro dashboard serve` to create and edit them " +
              "in the browser, or use the CLI:"}),
            T.command("retro eval create 'my eval' --task <run_id>/<task_id>")
          ]));
        }
        if (!evals.length) {
          T.empty(host, "No evals yet. Create one, then add tasks from the Tasks page.");
          return;
        }
        host.appendChild(el("h2", {class: "taskgen-heading", text: "Your evals (" + evals.length + ")"}));
        host.appendChild(el("div", {class: "grid taskgen-runs"}, evals.map(function (item) {
          var missing = item.tasks.filter(function (task) { return task.missing; }).length;
          var runs = {};
          item.tasks.forEach(function (task) { runs[task.run_id] = 1; });
          return el("a", {class: "panel taskgen-run", href: T.evalHref(item.id)}, [
            el("div", {class: "taskgen-run-head"}, [el("strong", {text: item.name}), el("span", {class: "muted mono", text: item.id})]),
            el("div", {class: "taskgen-run-count"}, [el("span", {class: "value", text: fmt.int(item.tasks.length)}),
              el("span", {class: "muted", text: " tasks from " + Object.keys(runs).length + " run(s)"})]),
            item.description ? el("p", {class: "taskgen-excerpt", text: item.description}) : null,
            item.tasks.length ? C.mixBar(projectsOf(item), {label: "tasks by project"}) : null,
            el("div", {class: "muted taskgen-run-meta", text: "updated " + T.when(item.updated_at) +
              (missing ? " · " + missing + " missing task(s)" : "")})
          ]);
        })));
      });
    });
  };

  /* ---------- #/eval/<id> ------------------------------------------------- */

  views["eval"] = function (container, ctx) {
    var host = el("div");
    container.appendChild(host);
    T.loadIndex(host, function (index) {
      T.loadEvals(index, function (evals, editable) {
        var item = evals.filter(function (candidate) { return candidate.id === ctx.id; })[0];
        if (!item) { T.empty(host, "Eval " + ctx.id + " does not exist" + (editable ? "." : " in this build.")); return; }
        renderEval(host, item, editable);
      });
    });
  };

  function resultCell(result, best) {
    if (!result) { return el("span", {class: "muted", text: "—"}); }
    if (result.status !== "graded") {
      return el("span", {class: "pill partial", title: result.error || "", text: String(result.status).replace(/_/g, " ")});
    }
    var score = Number(result.score || 0);
    return el("div", {class: "eval-cell" + (best ? " best" : "")}, [
      el("span", {class: "pill " + (result.passed ? "success" : "failed"), text: result.passed ? "pass" : "fail"}),
      el("strong", {text: " " + score.toFixed(2)}),
      el("span", {class: "bar eval-score"}, [el("span", {style: "width:" + score * 100 + "%;background:" + (result.passed ? "var(--good)" : score >= 0.5 ? "var(--warn)" : "var(--bad)")})]),
      el("div", {class: "muted", text: result.checks_passed + "/" + result.checks + " checks · " +
        (result.agent_seconds !== null && result.agent_seconds !== undefined ? Math.round(result.agent_seconds) + "s" : "—") +
        " · " + fmt.int(result.patch_lines || 0) + " diff lines"})
    ]);
  }

  function renderRuns(host, item, tasks) {
    var runs = list(item.runs);
    host.appendChild(el("h2", {class: "taskgen-heading", text: "Agent runs (" + runs.length + ")"}));
    if (!runs.length) {
      host.appendChild(el("div", {class: "panel"}, [
        el("p", {class: "muted", text: "No agent has run this eval yet. Each task is solved from its start commit and graded by its grader."}),
        T.command("retro eval run " + item.id + " --harness copilot --model <model>")
      ]));
      return;
    }
    var top = Math.max.apply(null, runs.map(function (run) { return Number(run.summary.mean_score || 0); }));
    host.appendChild(el("div", {class: "grid cards"}, runs.map(function (run) {
      var s = run.summary || {};
      var lead = runs.length > 1 && Number(s.mean_score || 0) === top;
      return el("div", {class: "panel eval-run" + (lead ? " lead" : "")}, [
        el("div", {class: "taskgen-run-head"}, [el("strong", {text: run.agent.model || run.label}), el("span", {class: "muted", text: run.agent.harness || ""})]),
        el("div", {class: "taskgen-run-count"}, [el("span", {class: "value", text: fmt.int(s.passed || 0) + "/" + fmt.int(s.tasks || 0)}),
          el("span", {class: "muted", text: " passed · mean score " + Number(s.mean_score || 0).toFixed(2)})]),
        el("span", {class: "bar eval-score"}, [el("span", {style: "width:" + Number(s.mean_score || 0) * 100 + "%;background:var(--accent)"})]),
        el("div", {class: "muted taskgen-run-meta", text: (s.errors ? s.errors + " not graded · " : "") +
          (s.mean_agent_seconds ? "mean " + Math.round(s.mean_agent_seconds) + "s per task · " : "") + T.when(run.created_at)})
      ]);
    })));
    host.appendChild(C.tableOf(["task"].concat(runs.map(function (run) { return run.agent.model || run.label; })), tasks.map(function (task) {
      var results = runs.map(function (run) { return run.results[task.ref]; });
      var scores = results.map(function (r) { return r && r.status === "graded" ? Number(r.score || 0) : -1; });
      var best = Math.max.apply(null, scores);
      var unique = scores.filter(function (v) { return v === best; }).length === 1 && best >= 0;
      return [el("a", {href: T.taskHref(task.run_id, task.task_id), text: task.title || task.ref})].concat(results.map(function (r, i) {
        return resultCell(r, unique && scores[i] === best);
      }));
    })));
  }

  function renderEval(host, item, editable) {
    var tasks = list(item.tasks);
    var runs = {}, judges = 0, missing = 0;
    tasks.forEach(function (task) { runs[task.run_id] = 1; judges += task.uses_model_judge ? 1 : 0; missing += task.missing ? 1 : 0; });
    var projects = projectsOf(item);

    host.appendChild(el("div", {class: "taskgen-nav"}, [el("a", {href: C.buildHash("evals", "", {}), text: "← evals"})]));
    var title = el("h1", {text: item.name});
    host.appendChild(title);
    host.appendChild(el("p", {class: "sub"}, [el("span", {class: "mono", text: item.id}), " · created " + T.when(item.created_at) +
      " · updated " + T.when(item.updated_at)]));
    if (item.description) { host.appendChild(el("p", {class: "taskgen-summary", text: item.description})); }

    host.appendChild(el("div", {class: "grid cards"}, [
      C.kpi("tasks", fmt.int(tasks.length), null, missing ? missing + " missing" : "all resolvable"),
      C.kpi("runs", fmt.int(Object.keys(runs).length), null, "tasks drawn from"),
      C.kpi("projects", fmt.int(Object.keys(projects).length), null, Object.keys(projects).slice(0, 2).join(", ")),
      C.kpi("model-judged", fmt.int(judges), null, fmt.int(tasks.length - judges) + " script-graded")
    ]));

    var exportCmd = "retro eval export " + item.id + " ./" + item.id;
    var actions = [
      el("h3", {text: "export to run it"}), T.command(exportCmd),
      el("p", {class: "muted", text: "Writes eval.json plus each task's problem.md, grader.py and task.json into one folder."}),
      el("a", {href: C.buildHash("tasks", "", {}), text: "＋ add more tasks from Tasks"})
    ];
    if (editable) {
      var del = el("button", {type: "button", class: "ghost danger", text: "Delete eval"});
      var armed = false;
      del.addEventListener("click", function () {
        if (!armed) { armed = true; del.textContent = "Click again to delete " + item.name; return; }
        T.api("evals/" + encodeURIComponent(item.id) + "/delete", "POST", {}).then(function () { C.go("evals", "", {}); }, failure(panel));
      });
      var rename = el("input", {type: "text", value: item.name, "aria-label": "Eval name"});
      var about = el("input", {type: "text", value: item.description || "", placeholder: "description", "aria-label": "Eval description"});
      var save = el("button", {type: "button", text: "Save"});
      save.addEventListener("click", function () {
        T.api("evals/" + encodeURIComponent(item.id), "POST", {name: rename.value, description: about.value}).then(function () {
          global.location.reload();
        }, failure(panel));
      });
      actions.push(el("h3", {text: "edit"}), el("div", {class: "eval-create-row"}, [rename, about, save]), el("div", {class: "eval-danger"}, [del]));
    }
    var panel = C.panel("Use this eval", actions);
    host.appendChild(el("div", {class: "grid two taskgen-split"}, [
      C.panel("Tasks by project", [tasks.length ? C.mixBar(projects, {label: "tasks by project"}) : el("p", {class: "muted", text: "No tasks yet."})]),
      panel
    ]));

    renderRuns(host, item, tasks);

    host.appendChild(el("h2", {class: "taskgen-heading", text: "Tasks (" + tasks.length + ")"}));
    if (!tasks.length) {
      T.empty(host, "This eval has no tasks yet. Open Tasks, select some, and add them to " + item.name + ".");
      return;
    }
    host.appendChild(C.tableOf(["#", "task", "run", "project", "start commit", "grader", ""], tasks.map(function (task, index) {
      var title = task.missing
        ? el("span", {class: "form-error", text: task.ref + " — missing from its run"})
        : el("a", {href: T.taskHref(task.run_id, task.task_id), text: task.title || task.task_id});
      var remove = editable ? el("button", {type: "button", class: "ghost", text: "remove", onclick: function () {
        T.api("evals/" + encodeURIComponent(item.id) + "/tasks", "POST", {remove: [task.ref]}).then(function () {
          global.location.reload();
        }, failure(panel));
      }}) : el("span", {class: "muted mono", text: ""});
      return [String(index + 1), title, el("a", {href: C.buildHash("tasks", "", {run: task.run_id}), class: "mono", text: task.run_id}),
        task.project || "—", el("span", {class: "mono", text: T.short(task.start_commit)}),
        T.graderPill(task.uses_model_judge), remove];
    })));
  }
})(window);
