"use strict";

const $ = selector => document.querySelector(selector);
const target = $('[name="target"]');
const action = $('[name="action"]');
const review = $('[name="review"]');
const dialog = $('dialog[aria-labelledby="repoTitle"]');
const demo = $("#demo");
let session, repos, settings, runs;
let refreshTimer, reviewVersion = 0;
const admin = () => session?.role === "admin";

function node(tag, text, className = "") {
  const el = document.createElement(tag);
  el.className = className;
  el.textContent = text;
  return el;
}

function button(text, click, className) {
  const el = node("button", text, className);
  el.onclick = () => perform(click);
  return el;
}

function message(text) {
  const el = dialog.open ? $("#problem") : $("#message");
  el.textContent = text;
  if (text && !dialog.open) {
    el.append(button("Dismiss", () => message("")));
  }
}

async function perform(task) {
  if (document.body.inert) return;
  document.body.inert = true;
  dialog.inert = true;
  message("");
  $("#notice").textContent = "";
  try {
    await task();
  } catch (error) {
    message(error.message);
    if ($("#shell").hidden && $("#gate").hidden) {
      $("#loading").replaceChildren(button("Reconnect", connect));
    }
  } finally {
    document.body.inert = false;
    dialog.inert = false;
    if (dialog.open) dialog.querySelector("input").focus();
  }
}

async function request(path, method = "GET", data) {
  const headers = {};
  if (data) headers["Content-Type"] = "application/json";
  if (session?.csrf && method !== "GET") headers["X-CSRF-Token"] = session.csrf;
  let response, result;
  try {
    response = await fetch("/api/" + path, {
      method, headers, body: JSON.stringify(data), signal: AbortSignal.timeout(20000),
    });
    result = await response.json();
  } catch {
    throw new Error("Portal unavailable. Check your connection and refresh before retrying.");
  }
  if (response.status === 401 && session?.username) {
    showGate({...session, username: null, role: null, csrf: null});
    throw new Error("Your session expired. Sign in again.");
  }
  if (!response.ok) throw new Error(result.detail || "Request failed. Refresh and try again.");
  return result;
}

function showGate(state) {
  session = state;
  clearTimeout(refreshTimer);
  reviewVersion++;
  dialog.close();
  demo.close();
  $("#setup").open = false;
  $("#gatewayResult").textContent = $("#bedrockResult").textContent = "";
  $("#shell").hidden = $("#loading").hidden = true;
  $("#gate").hidden = false;
  const form = $("#auth");
  form.reset();
  $("#candidate").replaceChildren();
  $("#expenses").replaceChildren();
  $("#events").replaceChildren();
  form.hidden = !state.local;
  $("#oidc").hidden = !state.oidc;
  $("#bootstrap").hidden = form.elements.secret.disabled = !state.bootstrap;
  form.elements.secret.required = state.bootstrap;
  form.elements.password.autocomplete = state.bootstrap ? "new-password" : "current-password";
  $("#welcome").textContent = state.bootstrap ? "Create administrator" : "Sign in";
  form.querySelector("button").textContent = state.bootstrap ? "Create account" : "Sign in";
}

$("#auth").onsubmit = event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  perform(async () => {
    const state = await request(session.bootstrap ? "bootstrap" : "login", "POST", data);
    event.target.reset();
    await connect(state);
  });
};

$("#logout").onclick = () => perform(async () => {
  showGate(await request("logout", "POST"));
  location.replace("/");
});

async function connect(state) {
  clearTimeout(refreshTimer);
  session = state || await request("session");
  if (!session.username) return showGate(session);
  $("#gate").hidden = true;
  $("#loading").hidden = !$("#shell").hidden;
  // Reconcile cluster completions before reading state and publication status.
  runs = await request("runs");
  [repos, settings] = await Promise.all([request("repos"), request("settings")]);
  $("#loading").hidden = true;
  $("#shell").hidden = false;
  $("#user").textContent = session.username;
  $("#role").textContent = admin() ? "Administrator" : "Reader · view only";
  $('nav a[href="#audit"]').hidden = !admin();
  $("#events").replaceChildren();
  renderRepos();
  renderSettings();
  renderRuns();
  void showCost();
  await navigate();
}

async function showCost() {
  $("#cost").textContent = "Loading…";
  try {
    const {estimated_usd: cost} = await request("costs");
    $("#cost").textContent = cost == null ? "Unavailable" :
      cost > 0 && cost < 0.01 ? "< $0.01" : "$" + cost.toFixed(2);
  } catch (error) {
    $("#cost").textContent = "Unavailable";
    message(error.message);
  }
}

async function navigate() {
  if ($("#shell").hidden) return;
  const links = [...document.querySelectorAll("nav a")];
  const chapters = [...document.querySelectorAll("#chapters a")];
  const chapter = chapters.find(link => link.hash === location.hash);
  const route = chapter ? "#help" : location.hash;
  const current = links.find(link => !link.hidden && link.hash === route) || links[0];
  if (current.hash === "#help") {
    for (const link of chapters) {
      const selected = link === (chapter || chapters[0]);
      $(link.hash).hidden = !selected;
      if (selected) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
  }
  for (const link of links) {
    $(link.hash).hidden = link !== current;
    if (link === current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  $("#title").textContent = current.textContent;
  $("#add").hidden = !admin() || !["#overview", "#repositories"].includes(current.hash);
  window.scrollTo(0, 0);
  if (current.hash === "#rules") await showRules();
  if (current.hash === "#runs") await showRecords();
  if (current.hash === "#audit") await showEvents();
  if (current.hash === "#costs") await showExpenses();
  if (current.hash === "#repositories") {
    const rows = await request("repos?details=true");
    for (const item of document.querySelectorAll("#list [data-repo]")) {
      const row = rows.find(entry => entry.repo === item.dataset.repo);
      const latest = run => run ? run.status + (run.started_at ? " · " + new Date(run.started_at).toLocaleString() : "") : "No runs";
      if (row) item.replaceChildren(
        node("small", row.pr_count + " PRs · Rules " + row.rules),
        node("small", "Collection · " + latest(row.collection)),
        node("small", "Mining · " + latest(row.mining))
      );
    }
  }
}

$("#skip").onclick = event => {
  event.preventDefault();
  $("#title").focus();
};

$("#tryDemo").onclick = () => {
  clearTimeout(refreshTimer);
  $("#simulate").hidden = false;
  $("#checklist").hidden = true;
  $("#checklist input").checked = false;
  demo.showModal();
};
$("#simulate").onclick = () => {
  $("#simulate").hidden = true;
  $("#checklist").hidden = false;
  $("#checklist input").focus();
};
$("#exitDemo").onclick = () => demo.close();
demo.onclose = () => {
  if (session?.username && runs.some(run => run.status === "running")) renderRuns();
};

window.onhashchange = () => navigate().catch(error => message(error.message));
$("#reload").onclick = () => perform(() => connect());

function edit(repo) {
  $("#repoTitle").textContent = repo ? "Edit repository" : "Add repository";
  const {mine, repo: name} = $("#repository").elements;
  $("#repository").reset();
  mine.checked = !!repo?.mine;
  name.value = repo?.repo || "";
  name.readOnly = !!repo;
  $("#problem").textContent = "";
  dialog.showModal();
}

$("#add").onclick = () => edit();
$("#cancel").onclick = () => dialog.close();
$("#repository").onsubmit = event => {
  event.preventDefault();
  const {repo, mine, verify, backfill} = event.target.elements;
  perform(async () => {
    const name = repo.value.trim().toLowerCase().replace(/\.git$/, "");
    if (!repo.readOnly && repos.some(item => item.repo === name)) {
      throw new Error("Already configured. Use Edit to change mining.");
    }
    await saveRepo({repo: name, mine: mine.checked, verify: verify.checked, backfill: backfill.checked});
  });
};

async function saveRepo(repo) {
  const result = await request("repos", "POST", {...repo, selected: true});
  dialog.close();
  await connect();
  if (result.run) location.hash = "runs";
  $("#notice").textContent = "Selected " + repo.repo + (result.run ? " · Started backfill #" + result.run.id : "");
}

function renderRepos() {
  const warning = $("#publication");
  warning.hidden = settings.registry !== "stale";
  warning.textContent = "Shared registry may be outdated. Removed repositories may still be accessible. ";
  if (admin()) warning.append(button("Retry publication", async () => {
    await request("registry/publish", "POST");
    await connect();
  }));
  const selected = repos.find(item => item.selected) || repos[0];
  $("#count").textContent = repos.length;
  $("#mining").textContent = repos.filter(item => item.mine).length + " enabled for mining";
  for (const select of [target, review]) {
    select.replaceChildren(...repos.map(({repo}) => new Option(repo, repo)));
    if (selected) select.value = selected.repo;
    else select.add(new Option("No repositories", ""));
    select.disabled = !selected;
  }
  if (selected) review.add(new Option("All repositories", "*"));
  const list = $("#list");
  list.replaceChildren();
  if (!selected) list.append(node("p", "No repositories configured.", "empty"));
  for (const repo of repos) {
    const row = node("div", "", "row item");
    const name = node("div", repo.repo, "name");
    name.append(node("small", repo.state === "active" ? "Active" : "Pending backfill"));
    name.append(node("small", repo.mine ? "Mining enabled" : "Mining off"));
    const count = node("small", "PR count unavailable");
    count.dataset.repo = repo.repo;
    row.append(name, count);
    if (repo.selected) row.append(node("span", "Selected", "badge succeeded"));
    else if (admin()) row.append(button("Select", () => saveRepo({repo: repo.repo, mine: repo.mine})));
    if (admin()) row.append(
      button("Edit", () => edit(repo)),
      button("Remove", async () => {
        if (!confirm("Remove " + repo.repo + " from the portal? History and in-flight jobs will remain.")) return;
        await request("repos/" + repo.repo, "DELETE");
        await connect();
      }, "danger")
    );
    list.append(row);
  }
}

const actions = {
  collect: ["Collect", "Update pull request history for the selected repository."],
  backfill: ["Backfill", "Scan all merged pull requests. Backfill ignores the history window and may increase embedding costs."],
  mine: ["Mine rules", "Generate proposed rules from reviews using the configured AI model."],
  "retry-mine": ["Retry mining", "Retry failed mining work."],
  init: ["Initialize schema", "Set up the shared pgvector schema."],
  index: ["Index", "Generate embeddings and update the vector index."],
  "retry-index": ["Retry indexing", "Retry failed indexing work."],
};
for (const [key, [label]] of Object.entries(actions)) action.add(new Option(label, key));

function readiness() {
  const repo = repos.find(item => item.repo === target.value);
  const missing = settings.missing[action.value];
  const reason = !admin() ? "Only administrators can start runs." :
    !repo ? "Add a repository to start your first run." :
    runs.some(run => run.status === "running") ? "Wait for the active run to finish." :
    repo.state === "pending_backfill" && action.value !== "backfill" ? "Choose Backfill to retry this repository." :
    action.value.endsWith("mine") && !repo.mine ? "Enable mining in Repositories." :
    missing.length ? "Check provider settings: " + missing.join(", ") : "";
  $("#actionHint").textContent = actions[action.value][1];
  $("#blocked").textContent = reason;
  $("#start").disabled = !!reason;
}
target.onchange = action.onchange = readiness;
$("#start").onclick = () => perform(async () => {
  const body = {repo: target.value, action: action.value};
  if (body.action.endsWith("mine")) {
    body.confirm_repo = prompt("Mining sends review data to the configured model and may incur charges. Type " +
      body.repo + " to confirm.");
    if (body.confirm_repo === null) return;
    if (body.confirm_repo !== body.repo) throw new Error("Repository name did not match. No run started.");
  }
  const run = await request("runs", "POST", body);
  runs.unshift(run);
  renderRuns();
  location.hash = "runs";
});

const date = seconds => new Date(seconds * 1000).toLocaleString();
function runMessage(run) {
  return run.message || {
    running: "Run in progress.",
    succeeded: "Run completed successfully.",
    failed: "Run failed. Check provider settings and repository locks.",
  }[run.status];
}

function runSummary(rows) {
  if (!rows.length) return "No runs yet";
  if (rows.length === 1) return rows[0].status === "running" ? "First run in progress" : "Last run " + rows[0].status;
  const succeeded = rows.filter(run => run.status === "succeeded").length;
  return succeeded + " of " + rows.length + " recent runs succeeded";
}

function runRow(run) {
  const details = node("details", "");
  const summary = node("summary", "", "row");
  summary.append(node("strong", "#" + run.id + " · " + actions[run.action][0]),
    node("span", run.repo, "name"), node("time", date(run.started)),
    node("span", run.status, "badge " + run.status));
  details.append(summary, node("p", runMessage(run)),
    node("small", "Started " + date(run.started) + (run.finished ? " · Finished " + date(run.finished) : "")));
  if (run.progress) {
    const {scanned, saved, total, elapsed, eta} = run.progress;
    const count = total == null ? scanned : scanned + " of " + total;
    const remaining = eta == null ? "ETA unavailable" : "about " + eta + "s remaining";
    summary.querySelector(".name").append(node("small", count + " checked · " + saved + " saved"));
    details.append(node("p", elapsed + "s elapsed · " + remaining));
  }
  return details;
}

function renderRuns() {
  clearTimeout(refreshTimer);
  const active = runs.filter(run => run.status === "running").length;
  $("#active").textContent = active;
  $("#completed").textContent = runSummary(runs);
  for (const [el, rows] of [[$("#recent"), runs.slice(0, 5)], [$("#history"), runs]]) {
    const expanded = [...el.querySelectorAll("details[open]")].map(item => item.dataset.id);
    el.replaceChildren(...rows.map(run => {
      const row = runRow(run);
      row.dataset.id = run.id;
      row.open = expanded.includes(row.dataset.id);
      return row;
    }));
    if (!rows.length) el.append(node("p", "Run details will appear here after your first job.", "empty"));
  }
  readiness();
  if (active && !demo.open) refreshTimer = setTimeout(refreshRuns, 4000);
}

async function refreshRuns() {
  const owner = session;
  try {
    const latest = await request("runs");
    if (session !== owner) return;
    runs = latest;
    renderRuns();
    if (!runs.some(run => run.status === "running")) {
      const refreshed = await Promise.all([request("repos"), request("settings")]);
      if (session !== owner) return;
      [repos, settings] = refreshed;
      renderRepos();
      readiness();
      await showCost();
      if (location.hash === "#repositories") await navigate();
      if (location.hash === "#runs") await showRecords();
      if (location.hash === "#costs") await showExpenses();
    }
  } catch (error) {
    message(error.message + " Use Refresh to resume updates.");
  }
}

const usd = value => value == null ? "Unavailable" : "$" + value.toFixed(6);

async function report(selector, path, render) {
  const container = $(selector);
  const owner = session;
  container.textContent = "Loading…";
  try {
    const data = await request(path);
    if (owner !== session) return;
    container.replaceChildren();
    render(container, data);
    if (!container.childElementCount) container.textContent = "No records yet.";
  } catch (error) {
    container.textContent = "Unavailable. Refresh to retry.";
    throw error;
  }
}

function showRecords(offset = 0) {
  return report("#records", "stored-runs?limit=101&offset=" + offset, (container, rows) => {
    for (const run of rows.slice(0, 100)) {
      const item = node("details", "");
      const summary = node("summary", "", "row");
      summary.append(node("strong", run.kind), node("span", run.repos.join(", "), "name"),
        node("time", run.started_at || "Unknown start"), node("span", run.status, "badge"));
      item.append(summary, node("p", run.run_id),
        node("small", "Trigger " + (run.trigger || "unknown") + " · Job " + (run.job_name || "unknown")),
        node("small", "Ended " + (run.ended_at || "—") +
          (run.started_at && run.ended_at ? " · " + Math.round((Date.parse(run.ended_at) - Date.parse(run.started_at)) / 1000) + "s" : "")),
        node("small", "Tokens in " + (run.input_tokens ?? "—") + " · out " + (run.output_tokens ?? "—")),
        node("small", "Estimate " + usd(run.est_cost_usd) + " · " + (run.cost_basis || "No pricing basis")));
      for (const [key, value] of Object.entries(run.counts)) item.append(node("small", key + " · " + value));
      container.append(item);
    }
    if (offset > 0 || rows.length > 100) {
      const pager = node("div", "", "row");
      if (offset > 0) pager.append(button("Newer runs", () => showRecords(offset - 100)));
      pager.append(node("small", "Page " + (offset / 100 + 1)));
      if (rows.length > 100) pager.append(button("Older runs", () => showRecords(offset + 100)));
      container.append(pager);
    }
  });
}

function showExpenses() {
  return report("#expenses", "costs?breakdown=true", (container, data) => {
    if (admin() && data.account_reporting) {
      const rows = node("div", "");
      const show = async () => {
        if (!confirm("Query AWS Cost Explorer for the whole account? AWS may charge for this request.")) return;
        const owner = session;
        const records = await request("account-costs");
        if (session !== owner) return;
        rows.textContent = records.length ? "" : "No matching service charges.";
        for (const item of records) {
          rows.append(node("p", item.month + " · " + item.service + " · " + usd(item.usd)));
        }
      };
      container.append(button("View account charges · last 3 months", show), rows);
    }
    container.append(node("strong", usd(data.total)), node("small", data.unpriced_runs + " runs without estimates"));
    for (const [key, title] of Object.entries({by_month: "Month (UTC)", by_repo: "Repository",
      by_kind: "Action", by_basis: "Pricing basis"})) {
      const entries = Object.entries(data[key]);
      if (entries.length) container.append(node("h3", title, "item"));
      for (const [name, value] of entries.sort()) {
        const row = node("div", "", "row");
        row.append(node("span", name), node("code", usd(value)));
        container.append(row);
      }
    }
  });
}

function showEvents() {
  return report("#events", "audit", (container, events) => {
    for (const event of events) {
      const item = node("div", "", "item");
      item.append(node("strong", [event.action, event.repo].filter(Boolean).join(" · ")),
        node("small", [event.actor, event.source, date(event.at)].join(" · ")), node("small", event.details));
      container.append(item);
    }
  });
}

review.onchange = $("#approved").onchange = () => perform(showRules);
async function showRules() {
  const version = ++reviewVersion;
  const container = $("#candidate");
  if (!review.value) {
    container.textContent = "Configure a repository to review rules.";
    return;
  }
  const query = new URLSearchParams({approved_only: $("#approved").checked});
  if (review.value !== "*") query.set("repo", review.value);
  container.textContent = "Loading rules…";
  let docs;
  try {
    docs = await request("rules?" + query);
  } catch (error) {
    container.textContent = "Rules unavailable. Refresh to try again.";
    throw error;
  }
  if (version !== reviewVersion) return;
  container.replaceChildren();
  if (!docs.length) container.textContent = "No verified rules match this selection.";
  if (docs.length) renderQuality(container, docs);
  for (const doc of docs) renderCandidate(container, doc);
}

function renderQuality(container, docs) {
  const counts = new Map([["high", 0], ["medium", 0], ["low", 0]]);
  const evidence = new Set();
  let support = 0;
  for (const doc of docs) {
    for (const rule of doc.rules) {
      counts.set(rule.confidence, (counts.get(rule.confidence) || 0) + 1);
      support += rule.support;
      for (const n of rule.evidence_prs) evidence.add(doc.repo + "#" + n);
    }
  }
  const summary = node("div", "", "intro");
  summary.id = "quality";
  const bands = node("div", "", "row");
  for (const [level, count] of counts) {
    bands.append(node("span", level[0].toUpperCase() + level.slice(1) + " " + count, "badge running"));
  }
  summary.append(node("h2", "Rule quality"), node("small", "Rules by confidence"), bands,
    node("p", support + " total support · " + evidence.size + " distinct evidence PRs"),
    node("small", "Support counts a PR once per rule. Evidence counts it once per repository across the selection."));
  container.append(summary);
}

function renderCandidate(container, doc) {
  const path = "repos/" + doc.repo + "/rules";
  container.append(node("h2", doc.repo + (doc.approved ? " · Approved rules" : " · Pending review"), "item"),
    node("small", "Generated " + doc.generated_at + " · Hash " + doc.rules_hash));
  for (const rule of doc.rules) {
    const item = node("div", "", "item");
    item.append(node("strong", rule.id + " · " + rule.category), node("p", rule.rule),
      node("small", "Confidence " + rule.confidence + " · Support " + rule.support),
      node("small", "Evidence: " + rule.evidence_prs.map(n => "#" + n).join(", ")));
    container.append(item);
  }
  if (doc.approved) {
    const downloads = node("div", "", "exports");
    const links = node("div", "", "row");
    for (const [format, file] of Object.entries({agents: "AGENTS.md", claude: "CLAUDE.md", cursor: ".cursor/rules/review.mdc"})) {
      const link = node("a", file, "button");
      link.href = "/api/" + path + "/export/" + format + "?" + new URLSearchParams({rules_hash: doc.rules_hash});
      link.download = file.split("/").pop();
      links.append(link);
    }
    downloads.append(node("strong", "Download approved guidance"),
      node("p", "Inspect each file for sensitive or unsafe instructions. Merge it carefully with existing guidance."), links);
    container.append(downloads);
  }
  if (!doc.approved && admin()) container.append(button("Approve rules", async () => {
    if (!confirm("Approve all reviewed rules for " + doc.repo + "?")) return;
    await request(path + "/approve", "POST", {rules_hash: doc.rules_hash});
    await showRules();
  }, "primary"));
}

const fieldNames = {
  GITHUB_APP_ID: "App ID", GITHUB_INSTALLATION_ID: "Installation ID", SINCE_MONTHS: "History window (months)",
  AI_PROVIDER: "AI provider", AI_MODEL: "Model", AI_BUDGET_USD: "AI budget (USD)",
  AI_INPUT_USD_PER_MILLION: "Input (USD per million tokens)",
  AI_OUTPUT_USD_PER_MILLION: "Output (USD per million tokens)",
  EMBEDDING_PROVIDER: "Embedding provider", EMBEDDING_MODEL: "Embedding model",
  EMBEDDING_DIMENSIONS: "Dimensions", EMBEDDING_BUDGET_USD: "Embedding budget (USD)",
  EMBEDDING_INPUT_USD_PER_MILLION: "Input (USD per million tokens)", VECTOR_PROVIDER: "Vector store",
};

$("#guide").onclick = () => { $("#setup").open = true; };
$("#enterIds").onclick = () => $('[name="GITHUB_APP_ID"]').focus();
$("#verifyRepo").onclick = () => {
  edit();
  $("#repository").elements.verify.checked = true;
};
for (const control of document.querySelectorAll("[data-probe]")) {
  const provider = control.dataset.probe;
  const status = $("#" + provider + "Result");
  control.onclick = () => perform(async () => {
    status.textContent = "Checking model access…";
    try {
      const result = await request("probes/" + provider, "POST");
      status.textContent = result.message;
    } catch (error) {
      status.textContent = "Check failed. " + error.message;
    }
  });
}

function renderSettings() {
  $("#tools").hidden = $("#guide").hidden = !admin();
  $("#ready").textContent = settings.missing.collect.length ?
    "Before collection, configure " + settings.missing.collect.join(", ") + "." :
    "Collection settings are present. Verify access with GitHub before collecting.";
  const {values, choices, secrets, storage, ingestion} = settings;
  const env = $("#environment");
  env.replaceChildren();
  for (const [key, value] of Object.entries({Storage: storage, Ingestion: ingestion, ...secrets})) {
    const row = node("div", "", "row");
    row.append(node("code", key), node("span", typeof value === "boolean" ? value ? "Present" : "Unset" : value));
    env.append(row);
  }
  const groups = $("#groups");
  groups.replaceChildren();
  for (const [title, prefixes] of [["GitHub", ["GITHUB", "SINCE"]], ["Rule mining", ["AI"]],
    ["Embeddings & vector store", ["EMBEDDING", "VECTOR"]]]) {
    const card = node("article", "");
    const grid = node("div", "", "grid");
    card.append(node("h2", title), grid);
    groups.append(card);
    for (const key of new Set([...Object.keys(fieldNames), ...Object.keys(values)])) {
      if (!(key in values)) continue;
      const value = values[key];
      if (!prefixes.includes(key.split("_")[0])) continue;
      const label = node("label", fieldNames[key] || key);
      const field = document.createElement(choices[key] ? "select" : "input");
      if (choices[key]) {
        for (const option of new Set([...choices[key], value])) field.add(new Option(option, option));
      }
      field.name = key;
      field.value = value;
      field.disabled = !admin();
      label.append(field, node("small", key));
      grid.append(label);
    }
  }
  $("#options button").hidden = !admin();
}

$("#options").onsubmit = event => {
  event.preventDefault();
  const updates = Object.fromEntries([...new FormData(event.target)].filter(([key, value]) => settings.values[key] !== value));
  perform(async () => {
    settings = await request("settings", "PUT", updates);
    renderSettings();
    readiness();
    $("#notice").textContent = "Settings saved for future jobs.";
    window.scrollTo(0, 0);
  });
};

perform(() => connect());
