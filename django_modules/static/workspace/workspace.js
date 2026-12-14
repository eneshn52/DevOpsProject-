(/* Initialize workspace state and register interface controls. */ () => {
  "use strict";

  const STORAGE_KEY = "multiagent_state_v1";
  const PREFERENCES_KEY = "multiagent_preferences_v1";
  const MAX_MODELS = 5;
  const AGENT_STATUS_INTERVAL = 2000;
  const $ = /* Find a document element by its ID. */ (id) => document.getElementById(id);
  const uid = /* Generate a UUID for idempotent API operations. */ () => globalThis.crypto?.randomUUID?.() || "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, /* Replace this UUID token with a random hexadecimal digit. */ (character) => {
    const random = crypto.getRandomValues(new Uint8Array(1))[0] & 15;
    return (character === "x" ? random : (random & 3) | 8).toString(16);
  });
  const node = /* Create an element and assign safe text content. */ (tag, className = "", text = "") => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text) element.textContent = text;
    return element;
  };
  const icon = /* Create an icon from the local SVG sprite. */ (name) => {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.classList.add("icon");
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(svg.namespaceURI, "use");
    use.setAttribute("href", `${document.body.dataset.icons}#${name}`);
    svg.append(use);
    return svg;
  };
  document.querySelectorAll("[data-icon]").forEach(/* Apply this update to each matching element. */ (element) => element.replaceChildren(icon(element.dataset.icon)));

  /** Read a browser preference or legacy import without trusting malformed JSON. */

  function readBrowserValue(key) {
    try { const value = JSON.parse(localStorage.getItem(key) || "{}"); return value && typeof value === "object" && !Array.isArray(value) ? value : {}; }
    catch { return {}; }
  }
  const preferences = readBrowserValue(PREFERENCES_KEY);
  const state = { apis: [], models: [], chats: [], projects: [], master: null,
    projectId: preferences.projectId || null, database: "postgresql", nextOffset: null,
    theme: preferences.theme === "light" ? "light" : "dark",
    sidebarCollapsed: Boolean(preferences.sidebarCollapsed), agentsHidden: Boolean(preferences.agentsHidden),
    importId: preferences.importId || uid() };
  let currentChatId = preferences.activeChatId || null;
  let workspaceReady = false;
  let workspaceSequence = 0;
  let creatingChat = null;
  let preparingSend = false;
  let pollTimer;
  let agentStatusTimer;
  let agentStatusSequence = 0;
  const pending = new Map();
  const drafts = new Map();
  const dialogOrigins = new WeakMap();
  const mobile = matchMedia("(max-width: 760px)");
  const compact = matchMedia("(max-width: 1180px)");
  const workspace = $("workspace");
  let toastTimer;
  let storageWarningShown = false;

  /** Show a temporary notification with an optional recovery action. */

  function toast(message, action) {
    clearTimeout(toastTimer);
    $("toast").replaceChildren(document.createTextNode(message));
    if (action) {
      const button = node("button", "", action.label);
      button.onclick = /* Run the notification recovery action. */ () => { $("toast").hidden = true; Promise.resolve().then(action.run).catch(/* Display the asynchronous action error. */ (error) => toast(error.message)); };
      $("toast").append(button);
    }
    $("toast").hidden = false;
    toastTimer = setTimeout(/* Run the deferred UI update. */ () => { $("toast").hidden = true; }, action ? 8000 : 4500);
  }
  /** Save appearance and selection preferences; workspace records remain on the server. */
  function saveState() {
    const saved = { activeChatId: currentChatId, projectId: state.projectId, theme: state.theme,
      sidebarCollapsed: state.sidebarCollapsed, agentsHidden: state.agentsHidden, importId: state.importId };
    try { localStorage.setItem(PREFERENCES_KEY, JSON.stringify(saved)); return true; }
    catch {
      if (!storageWarningShown) {
        storageWarningShown = true;
        toast("Appearance preferences could not be saved in this browser. Workspace data is stored on the server.");
      }
      return false;
    }
  }
  const currentChat = /* Find the currently selected conversation. */ () => state.chats.find(/* Find the record matching this identifier. */ (chat) => chat.id === currentChatId);

  /** Read the current security token. Django replaces it when someone signs in, even in another tab,
   *  so the cookie is read at every request; the value written into the page at load time is only a fallback. */
  function csrfToken() {
    const cookie = document.cookie.split("; ").find(/* Find the token cookie. */ (item) => item.startsWith("csrftoken="));
    return cookie ? decodeURIComponent(cookie.slice("csrftoken=".length)) : document.querySelector('[name="csrfmiddlewaretoken"]').value;
  }
  /** Call a same-origin JSON API with CSRF protection and readable errors. */

  async function apiRequest(path, { method = "GET", body, signal } = {}) {
    const headers = { "Accept": "application/json" }, isForm = body instanceof FormData;  // FR-1: a file is sent as form data
    if (body !== undefined && !isForm) headers["Content-Type"] = "application/json";
    if (method !== "GET") headers["X-CSRFToken"] = csrfToken();
    let response;
    try { response = await fetch(path, { method, headers, signal, credentials: "same-origin", body: body === undefined ? undefined : isForm ? body : JSON.stringify(body) }); }
    catch (error) { if (signal?.aborted) throw error; throw new Error("Could not reach the workspace server. Check your connection."); }
    let result;
    try { result = await response.json(); } catch { throw new Error(`The server returned an unreadable response (${response.status}).`); }
    if (!response.ok) {
      const fields = result.fields ? Object.values(result.fields).flat().join(" ") : "";
      const error = new Error(fields || result.error || result.data?.error || `Request failed (${response.status}).`);
      error.code = result.code; error.data = result.data; throw error;
    }
    return result.data;
  }

  /** Display a persistent load error with a retry or sign-in action. */

  function showWorkspaceError(error) {
    $("workspaceError").hidden = false; $("workspaceErrorText").textContent = error.message;
    $("retryWorkspaceBtn").textContent = error.code === "ACCESS_DENIED" ? "Sign in" : "Retry";
    $("retryWorkspaceBtn").onclick = /* Retry workspace loading or open administrator sign-in. */ () => error.code === "ACCESS_DENIED" ? location.assign("/admin/login/?next=/") : refreshWorkspace();
  }

  /** Load the database workspace while discarding obsolete responses. */

  async function refreshWorkspace() {
    workspaceReady = false;
    updateSend();
    const sequence = ++workspaceSequence;
    try {
      const result = await apiRequest(`/api/workspace/${state.projectId ? `?projectId=${encodeURIComponent(state.projectId)}` : ""}`);
      if (sequence !== workspaceSequence) return;
      const oldChats = new Map(state.chats.map(/* Convert each item to the required shape. */ (chat) => [chat.id, chat]));
      Object.assign(state, { apis: result.apis, models: result.models, master: result.master, projects: result.projects,
        projectId: result.projectId, database: result.database, nextOffset: result.chats.nextOffset });
      state.chats = result.chats.items.map(/* Convert each item to the required shape. */ (chat) => ({ messages: [], loaded: false, ...oldChats.get(chat.id), ...chat }));
      if (!state.chats.some(/* Check whether a matching item exists. */ (chat) => chat.id === currentChatId)) currentChatId = state.chats[0]?.id || null;
      workspaceReady = true; $("workspaceError").hidden = true;
      renderProjects(); renderChats(); renderAgents(); renderMessages(); saveState();
      $("importNotice").hidden = !hasLegacyData();
      if (currentChatId) await loadConversation(currentChatId);
    } catch (error) { showWorkspaceError(error); }
    finally { updateSend(); }
  }

  /** Load saved messages, older history, and pending response status. */

  async function loadConversation(id, before = null) {
    const chat = state.chats.find(/* Find the record matching this identifier. */ (item) => item.id === id); if (!chat) return;
    const sequence = (chat.loadSequence || 0) + 1; chat.loadSequence = sequence;
    const data = await apiRequest(`/api/conversations/${encodeURIComponent(id)}/${before ? `?before=${encodeURIComponent(before)}` : ""}`);
    if (chat.loadSequence !== sequence || !state.chats.includes(chat)) return;
    const oldHeight = $("chat").scrollHeight, oldTop = $("chat").scrollTop;
    const messages = before ? [...data.messages, ...chat.messages] : data.messages;
    Object.assign(chat, data, { messages, loaded: true });
    renderChats();
    if (currentChatId === id) {
      renderMessages();
      if (before) $("chat").scrollTop = $("chat").scrollHeight - oldHeight + oldTop;
      clearTimeout(pollTimer);
      if (chat.pendingRequest && !pending.has(id)) pollTimer = setTimeout(/* Run the deferred UI update. */ () => loadConversation(id).catch(showWorkspaceError), 1800);
    }
  }

  /** Refresh project selection and the visible database labels. */

  function renderProjects() {
    $("projectPicker").replaceChildren();
    if (!state.projects.length) $("projectPicker").append(new Option("Create a project", ""));
    for (const project of state.projects) $("projectPicker").append(new Option(project.name, project.id));
    $("projectPicker").value = state.projectId || "";
    const name = state.projects.find(/* Find the record matching this identifier. */ (project) => project.id === state.projectId)?.name || "Workspace";
    document.querySelectorAll("[data-project-name]").forEach(/* Apply this update to each matching element. */ (element) => { element.textContent = name; element.title = name; });
    $("loadMoreChats").hidden = state.nextOffset === null;
    $("storageLabel").textContent = state.database === "postgresql" ? "Saved in PostgreSQL" : "SQLite development mode";
  }

  $("projectPicker").onchange = /* Load the selected project and its saved conversations. */ () => { saveDraft(); clearTimeout(pollTimer); state.projectId = $("projectPicker").value; currentChatId = null; $("input").value = ""; refreshWorkspace(); };
  $("newProjectBtn").onclick = /* Open an empty project creation form. */ () => { $("projectForm").reset(); $("projectFileNote").textContent = $("projectFileNote").dataset.default; openDialog("projectDialog"); $("projectName").focus(); };
  /** FR-1: read an uploaded .txt, .md or .pdf file into the Requirements box. */
  $("projectFile").onchange = async /* Send the chosen file to the server and show its text. */ () => {
    const file = $("projectFile").files[0], note = $("projectFileNote");
    if (!file) { note.textContent = note.dataset.default; return; }
    note.textContent = `Reading ${file.name}…`;
    try {
      const form = new FormData(); form.append("file", file);
      const data = await apiRequest("/api/documents/extract/", { method: "POST", body: form });
      $("projectRequirements").value = data.text;
      if (!$("projectName").value.trim()) $("projectName").value = data.name.replace(/\.[^.]+$/, "").slice(0, 200);
      const size = `${data.characters.toLocaleString("en-US")} characters${data.pages ? ` from ${data.pages} page${data.pages === 1 ? "" : "s"}` : ""}`;
      note.textContent = `${data.name}: ${size} read into the box above.${data.headingsMarked ? ` ${data.headingsMarked} section headings were marked with # so the document can be split by section.` : ""} Check the text, then create the project.`;
    } catch (error) { $("projectFile").value = ""; note.textContent = error.message; toast(error.message); }
  };
  $("projectForm").onsubmit = async /* Create a project in the database and select it. */ (event) => {
    event.preventDefault(); const button = $("projectForm").querySelector('[type="submit"]'); button.disabled = true;
    try {
      const project = await apiRequest("/api/projects/", { method: "POST", body: { name: $("projectName").value.trim(), requirements: $("projectRequirements").value.trim() } });
      state.projectId = project.id; currentChatId = null; $("projectDialog").close(); await refreshWorkspace(); toast("Project saved.");
    } catch (error) { toast(error.message); } finally { button.disabled = false; }
  };
  $("loadMoreChats").onclick = async /* Append the next page of saved conversations. */ () => {
    try {
      const data = await apiRequest(`/api/conversations/?projectId=${state.projectId}&offset=${state.nextOffset}`);
      state.chats.push(...data.items.filter(/* Keep records that match this condition. */ (item) => !state.chats.some(/* Check whether a matching item exists. */ (chat) => chat.id === item.id)).map(/* Convert each item to the required shape. */ (chat) => ({ ...chat, messages: [], loaded: false })));
      state.nextOffset = data.nextOffset; renderChats(); renderProjects();
    } catch (error) { toast(error.message); }
  };

  /** Check whether old browser records are available for import. */

  function hasLegacyData() {
    const legacy = readBrowserValue(STORAGE_KEY);
    return Boolean(legacy.master || [legacy.apis, legacy.models, legacy.chats].some(/* Check whether a matching item exists. */ (items) => Array.isArray(items) && items.length));
  }
  $("importBrowserBtn").onclick = async /* Import legacy browser data and retain it until the server confirms success. */ () => {
    $("importBrowserBtn").disabled = true;
    try {
      const legacy = readBrowserValue(STORAGE_KEY);
      const result = await apiRequest("/api/workspace/import/", { method: "POST", body: { id: state.importId, workspace: legacy, projectId: state.projectId } });
      if (JSON.stringify(readBrowserValue(STORAGE_KEY)) === JSON.stringify(legacy)) localStorage.removeItem(STORAGE_KEY);
      state.importId = uid(); saveState(); state.projectId = result.projectId || state.projectId;
      $("importNotice").hidden = true; await refreshWorkspace(); toast("Browser workspace imported. Data is now saved on the server.");
    } catch (error) { toast(error.message); } finally { $("importBrowserBtn").disabled = false; }
  };
  $("dismissImportBtn").onclick = /* Hide the import reminder without deleting browser data. */ () => { $("importNotice").hidden = true; };

  /** Apply the selected color theme and update the theme control. */

  function setTheme() {
    document.documentElement.dataset.theme = state.theme;
    $("themeBtn").replaceChildren(icon(state.theme === "dark" ? "sun" : "moon"));
    $("themeBtn").setAttribute("aria-label", `Switch to ${state.theme === "dark" ? "light" : "dark"} theme`);
  }
  $("themeBtn").onclick = /* Switch the color theme and save the appearance preference. */ () => { state.theme = state.theme === "dark" ? "light" : "dark"; setTheme(); saveState(); };

  /** Synchronize panel visibility, focus isolation, and accessibility attributes. */

  function syncPanels() {
    const sidebarOpen = mobile.matches && workspace.classList.contains("sidebar-open");
    const agentsOpen = compact.matches && workspace.classList.contains("agents-open");
    $("panelBackdrop").hidden = !(sidebarOpen || agentsOpen);
    document.querySelector(".workspace-body").inert = sidebarOpen;
    $("sidebar").inert = agentsOpen;
    document.querySelector(".conversation").inert = agentsOpen;
    document.querySelector(".topbar").inert = agentsOpen;
    document.querySelector(".statusbar").inert = agentsOpen;
    for (const [id, isModal] of [["sidebar", sidebarOpen], ["agentPanel", agentsOpen]]) {
      const panel = $(id);
      if (isModal) { panel.setAttribute("role", "dialog"); panel.setAttribute("aria-modal", "true"); }
      else { panel.removeAttribute("role"); panel.removeAttribute("aria-modal"); }
    }
    $("menuBtn").setAttribute("aria-expanded", String(mobile.matches ? sidebarOpen : !state.sidebarCollapsed));
    $("agentsBtn").setAttribute("aria-expanded", String(compact.matches ? agentsOpen : !state.agentsHidden));
    scheduleAgentStatus(true);
  }
  /** Close temporary navigation and agent overlays. */
  function closePanels() {
    workspace.classList.remove("sidebar-open", "agents-open");
    syncPanels();
  }
  /** Show or hide the agent panel for the current screen size. */
  function toggleAgents(force) {
    if (compact.matches) {
      const open = force ?? !workspace.classList.contains("agents-open");
      closePanels();
      workspace.classList.toggle("agents-open", open);
      syncPanels();
      if (open) $("closeAgents").focus();
    } else {
      state.agentsHidden = force === undefined ? !state.agentsHidden : !force;
      workspace.classList.toggle("agents-hidden", state.agentsHidden);
      syncPanels(); saveState();
    }
  }
  $("menuBtn").onclick = /* Reveal the sidebar in the current desktop or mobile layout. */ () => {
    if (mobile.matches) { closePanels(); workspace.classList.add("sidebar-open"); syncPanels(); $("collapseSidebar").focus(); }
    else { state.sidebarCollapsed = false; workspace.classList.remove("sidebar-collapsed"); syncPanels(); saveState(); }
  };
  $("collapseSidebar").onclick = /* Hide the sidebar and return focus to its toggle. */ () => {
    if (mobile.matches) closePanels();
    else { state.sidebarCollapsed = true; workspace.classList.add("sidebar-collapsed"); syncPanels(); saveState(); }
    $("menuBtn").focus();
  };
  $("agentsBtn").onclick = /* Toggle the agent team panel. */ () => toggleAgents();
  $("agentsNav").onclick = /* Open the agent team panel. */ () => toggleAgents(true);
  $("closeAgents").onclick = /* Close the agent panel and restore focus to its toggle. */ () => { toggleAgents(false); $("agentsBtn").focus(); };
  $("panelBackdrop").onclick = /* Dismiss temporary panels and focus the composer. */ () => { closePanels(); $("input").focus(); };
  mobile.addEventListener("change", closePanels);
  compact.addEventListener("change", /* Restart or stop status polling when the agent panel layout changes. */ () => scheduleAgentStatus(true));
  document.addEventListener("visibilitychange", /* Pause status polling while the browser tab is hidden. */ () => scheduleAgentStatus(true));
  compact.addEventListener("change", closePanels);

  /** Open a modal dialog and remember where to restore keyboard focus. */

  function openDialog(id) {
    const dialog = $(id);
    if (dialog.open) return;
    dialogOrigins.set(dialog, document.activeElement);
    closePanels();
    dialog.showModal();
  }
  document.querySelectorAll("[data-close-dialog]").forEach(/* Apply this update to each matching element. */ (button) => { button.onclick = /* Close the containing dialog. */ () => button.closest("dialog").close(); });
  document.querySelectorAll("dialog").forEach(/* Apply this update to each matching element. */ (dialog) => {
    dialog.addEventListener("click", /* Close the dialog when its backdrop is clicked. */ (event) => {
      const box = dialog.getBoundingClientRect();
      if (event.target === dialog && (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom)) dialog.close();
    });
    dialog.addEventListener("close", /* Restore focus after the dialog closes. */ () => {
      const origin = dialogOrigins.get(dialog);
      if (origin?.isConnected && origin.getClientRects().length) origin.focus();
      else $("input").focus();
    });
  });

  /* FR-27: compare specialists on correctness, quality and speed. */
  const dashboard = { data: null, sort: "overall", descending: true, open: new Set(), sequence: 0 };
  const DASHBOARD_COLUMNS = [["correctness", "Correctness"], ["quality", "Quality"], ["speed", "Speed"], ["overall", "Overall"]];

  /** Format a 0-1 rate as a whole percentage, or a dash when there is no data. */
  const percent = (rate) => rate === null || rate === undefined ? "—" : `${Math.round(rate * 100)}%`;
  /** Format a number with a unit, or a dash when there is no data. */
  const amount = (value, unit, digits = 1) => value === null || value === undefined ? "—" : `${Number(value).toFixed(digits)} ${unit}`;

  /** Explain how one agent's score in a dimension was reached; shown as the cell's tooltip and description. */
  function scoreBreakdown(row, dimension) {
    const c = row.correctness, q = row.quality, v = row.speed;
    if (dimension === "correctness") return `Accepted ${c.accepted}/${c.finished} attempts (${percent(c.acceptanceRate)}) · tests passed ${c.testsPassed}/${c.tests} (${percent(c.testPassRate)})`;
    if (dimension === "quality") return `Reviews approved ${q.reviewsApproved}/${q.reviewsApproved + q.reviewsRejected} (${percent(q.reviewApprovalRate)}) · accepted on first try ${percent(q.firstTryRate)} of ${q.firstTries}`;
    if (dimension === "speed") return `${amount(v.tokensPerSecond, "tokens/s")} median from ${v.speedSamples} results · median time ${amount(v.medianDurationS, "s")}`;
    return "Mean of the correctness, quality and speed scores that have data";
  }

  /** Build one score cell: the figure, a meter on a 0-100 track, and a "Best" tag. */
  function scoreCell(row, dimension) {
    const value = row.scores[dimension], cell = node("td", value === null ? "score-cell score-empty" : "score-cell");
    const breakdown = scoreBreakdown(row, dimension);
    cell.title = breakdown;
    cell.append(node("span", "score-figure", value === null ? "No data" : String(Math.round(value))));
    if (row.best.includes(dimension)) cell.append(node("span", "score-best", "Best"));
    if (value !== null) {
      const meter = node("span", "score-meter"), fill = node("span", "score-fill");
      fill.style.width = `${Math.max(2, Math.min(100, value))}%`;
      meter.setAttribute("aria-hidden", "true"); meter.append(fill); cell.append(meter);
    }
    return cell;
  }

  /** Show the detailed figures behind one agent's scores. */
  function detailRow(row) {
    const tr = node("tr", "dashboard-detail"), td = node("td"); td.colSpan = DASHBOARD_COLUMNS.length + 2;
    const grid = node("div", "dashboard-detail-grid"), c = row.correctness, q = row.quality, v = row.speed, b = row.benchmark;
    const group = /* Add one titled list of figures to the detail grid. */ (title, items) => {
      const section = node("div"), list = node("dl");
      section.append(node("h4", "", title));
      for (const [label, value] of items) { const item = node("div"); item.append(node("dt", "", label), node("dd", "", value)); list.append(item); }
      section.append(list); grid.append(section);
    };
    const decided = q.reviewsApproved + q.reviewsRejected;
    group("Correctness", [["Accepted attempts", `${c.accepted} of ${c.finished} (${percent(c.acceptanceRate)})`], ["Test cases passed", c.tests ? `${c.testsPassed} of ${c.tests} (${percent(c.testPassRate)})` : "No tested tasks"]]);
    group("Quality", [["Reviews approved", decided ? `${q.reviewsApproved} of ${decided} (${percent(q.reviewApprovalRate)})` : "No reviews"], ["Review errors", String(q.reviewErrors)], ["Issues per review", q.issuesPerReview === null ? "—" : String(q.issuesPerReview)], ["Accepted on first try", q.firstTries ? `${percent(q.firstTryRate)} of ${q.firstTries}` : "—"]]);
    group("Speed", [["Output speed (median)", amount(v.tokensPerSecond, "tokens/s")], ["Time per accepted attempt (median)", amount(v.medianDurationS, "s")], ["Results with a usable timing", String(v.speedSamples)]]);
    group("Benchmark (FR-9)", b ? [["Coding", String(Math.round(b.coding))], ["Reasoning", String(Math.round(b.reasoning))], ["Context", String(Math.round(b.context))], ["Speed", String(Math.round(b.speed))]] : [["Status", "Not benchmarked"]]);
    td.append(grid); tr.append(td);
    return tr;
  }

  /** Render the leader tiles, the sortable comparison table, and the method note. */
  function renderDashboard() {
    const data = dashboard.data;
    $("dashboardLeaders").replaceChildren(); $("dashboardHead").replaceChildren(); $("dashboardBody").replaceChildren();
    if (!data) return;
    const leaders = [["overall", "Best overall"], ["correctness", "Most correct"], ["quality", "Highest quality"], ["speed", "Fastest"]];
    for (const [dimension, label] of leaders) {
      const winners = data.agents.filter(/* Agents marked best in this dimension. */ (row) => row.best.includes(dimension));
      const tile = node("div", "dashboard-tile");
      tile.append(node("span", "dashboard-tile-label", label), node("strong", "", winners.length ? winners.map(/* Name each leader. */ (row) => row.name).join(", ") : "No data yet"));
      if (winners.length) tile.append(node("small", "", `Score ${Math.round(winners[0].scores[dimension])}`));
      $("dashboardLeaders").append(tile);
    }
    const head = $("dashboardHead");
    head.append(node("th", "", "Agent"));
    for (const [dimension, label] of DASHBOARD_COLUMNS) {
      const th = node("th"), button = node("button", "dashboard-sort", label);
      button.type = "button";
      th.setAttribute("aria-sort", dashboard.sort === dimension ? (dashboard.descending ? "descending" : "ascending") : "none");
      if (dashboard.sort === dimension) button.append(node("span", "", dashboard.descending ? " ↓" : " ↑"));
      button.onclick = /* Sort by this dimension; a second click reverses the order. */ () => {
        dashboard.descending = dashboard.sort === dimension ? !dashboard.descending : true;
        dashboard.sort = dimension; renderDashboard();
      };
      th.append(button); head.append(th);
    }
    head.append(node("th", "", "Attempts"));
    if (!data.agents.length) {
      const tr = node("tr"), td = node("td", "record-empty", "No specialists yet. Add them in Settings.");
      td.colSpan = DASHBOARD_COLUMNS.length + 2; tr.append(td); $("dashboardBody").append(tr);
    }
    const rows = [...data.agents].sort(/* Missing scores go last in either direction; ties keep the server's ranking. */ (a, b) => {
      const x = a.scores[dashboard.sort], y = b.scores[dashboard.sort];
      if (x === null || y === null) return (x === null) - (y === null);
      return dashboard.descending ? y - x : x - y;
    });
    for (const row of rows) {
      const tr = node("tr"), name = node("th", "dashboard-agent"); name.scope = "row";
      const toggle = node("button", "dashboard-toggle", row.name); toggle.type = "button";
      toggle.setAttribute("aria-expanded", String(dashboard.open.has(row.agentId)));
      toggle.onclick = /* Show or hide this agent's detailed figures. */ () => {
        if (dashboard.open.has(row.agentId)) dashboard.open.delete(row.agentId); else dashboard.open.add(row.agentId);
        renderDashboard();
      };
      name.append(toggle, node("small", "", `${row.modelName || "No model"} · ${row.role.toLowerCase()} · ${row.online ? "online" : "offline"}`));
      tr.append(name);
      for (const [dimension] of DASHBOARD_COLUMNS) tr.append(scoreCell(row, dimension));
      const attempts = node("td", "dashboard-attempts", String(row.correctness.finished));
      if (row.smallSample && row.correctness.finished) attempts.append(node("small", "", "few results"));
      tr.append(attempts);
      $("dashboardBody").append(tr);
      if (dashboard.open.has(row.agentId)) $("dashboardBody").append(detailRow(row));
    }
    const period = data.days ? `the last ${data.days} days` : "all time";
    $("dashboardNote").textContent = `Scores run from 0 to 100 and use real tasks from ${period}${data.type ? ` of type ${data.type}` : ""}; benchmark tasks are left out. `
      + "Correctness: accepted attempts and passed test cases. Quality: approved reviews and attempts accepted on the first try. "
      + `Speed: median output tokens per second, where ${data.speedTargetTokensPerSecond} tokens/s scores 100. Overall is the mean of the scores that have data. `
      + `"Best" needs at least ${data.minSample} attempts unless no agent has that many. Select an agent's name for its figures.`;
  }

  /** Fetch the comparison for the chosen period and task type, ignoring obsolete answers. */
  async function loadDashboard() {
    const sequence = ++dashboard.sequence, params = new URLSearchParams({ days: $("dashboardPeriod").value });
    if ($("dashboardType").value) params.set("type", $("dashboardType").value);
    $("dashboardError").hidden = true; $("dashboardTable").setAttribute("aria-busy", "true");
    try {
      const data = await apiRequest(`/api/agents/comparison/?${params}`);
      if (sequence !== dashboard.sequence) return;
      if ($("dashboardType").options.length === 1) for (const type of data.types) $("dashboardType").append(new Option(type.charAt(0) + type.slice(1).toLowerCase(), type));
      dashboard.data = data; renderDashboard();
    } catch (error) {
      if (sequence === dashboard.sequence) { $("dashboardError").textContent = error.message; $("dashboardError").hidden = false; }
    } finally { if (sequence === dashboard.sequence) $("dashboardTable").setAttribute("aria-busy", "false"); }
  }

  $("dashboardBtn").onclick = /* Open the agent comparison dashboard with fresh data. */ () => { openDialog("dashboardDialog"); loadDashboard(); };
  $("dashboardPeriod").onchange = /* Reload the comparison for the chosen period. */ () => loadDashboard();
  $("dashboardType").onchange = /* Reload the comparison for the chosen task type. */ () => loadDashboard();
  $("refreshDashboardBtn").onclick = /* Reload the comparison with the latest results. */ () => loadDashboard();

  const plans = { projectId: null, items: [], selectedId: null, selected: null, progress: null, nextOffset: null,
    sequence: 0, pollTimer: null, submission: null, sending: false, view: "tasks", runSequence: 0, runStatus: null };
  const RUN_LABELS = { PLANNING: "Planning", IN_PROGRESS: "Running", PAUSED: "Paused", COMPLETED: "Completed", FAILED: "Failed", CANCELLED: "Cancelled" };

  /** FR-3: say how the project's requirements document is split so that every section fits the smallest agent. */
  async function loadRequirementSections() {
    const projectId = plans.projectId, line = $("requirementSections");
    line.hidden = true; line.title = "";
    const data = await apiRequest(`/api/projects/${projectId}/sections/`);
    if (plans.projectId !== projectId || !data.sections.length) return;
    const count = `${data.sections.length} ${data.sections.length === 1 ? "section" : "sections"}`;
    const basis = data.limit.agent ? `smallest ${data.limit.basis} agent: ${data.limit.agent}, ${data.limit.contextWindow.toLocaleString()}-token context` : `default ${data.limit.contextWindow.toLocaleString()}-token context, no agent has one yet`;
    line.textContent = `Requirements document: ${count}, each within ${data.limit.tokens.toLocaleString()} tokens (${basis}).`;
    line.title = data.sections.map(/* One line per section for the tooltip. */ (section) => `${section.index}. ${section.title} · ${section.tokens.toLocaleString()} tokens`).join("\n");
    line.hidden = false;
  }

  /** FR-30: load the project's run state (status, task counts, audit log) into the plans dialog. */
  async function loadProjectRun() {
    const projectId = plans.projectId, sequence = ++plans.runSequence;
    const run = await apiRequest(`/api/projects/${projectId}/run/`);
    if (sequence !== plans.runSequence || plans.projectId !== projectId) return;
    const changed = plans.runStatus !== run.status;
    renderProjectRun(run);
    // The Docs tab may have been drawn before the status arrived; redraw it so its button matches.
    if (changed && plans.selected && plans.view === "docs") renderPlan(plans.selected);
  }

  /** Send pause, resume or cancel and show the new state. */
  async function controlProject(body, button) {
    const projectId = plans.projectId; button.disabled = true;
    try {
      const run = await apiRequest(`/api/projects/${projectId}/run/`, { method: "POST", body });
      if (plans.projectId === projectId) renderProjectRun(run);
      const project = state.projects.find(/* Keep the sidebar's project status current. */ (item) => item.id === projectId);
      if (project) project.status = run.status;
      toast(body.action === "pause" ? "Project paused. Running tasks will finish." : body.action === "resume" ? "Project resumed." :
        `Project cancelled (${run.event.tasksStopped} tasks stopped${run.event.tasksRunning ? `, ${run.event.tasksRunning} finishing` : ""}).`);
      if (plans.selected && plans.view === "docs") renderPlan(plans.selected);
    } catch (error) { showPlanError(error); button.disabled = false; }
  }

  /** One line of the audit log. */
  function eventText(event) {
    const when = new Date(event.createdAt).toLocaleString();
    const what = event.action === "CANCEL" ? `Cancelled (${event.mode.toLowerCase()})` : event.action === "PAUSE" ? "Paused" : "Resumed";
    const counts = event.action === "RESUME" ? "" : ` · ${event.tasksStopped} stopped${event.tasksRunning ? `, ${event.tasksRunning} left to finish` : ""}`;
    const tag = event.tag ? ` · tagged ${event.tag}` : "";
    return `${when} · ${what} by ${event.actor}${counts}${tag}${event.reason ? ` · "${event.reason}"` : ""}`;
  }

  /** Render the run controls: status, task counts, pause/resume/cancel and the history. */
  function renderProjectRun(run) {
    plans.runStatus = run.status;  // FR-29: the Docs tab hides "Write docs" while the project is stopped
    const section = $("projectRun"); section.replaceChildren(); section.hidden = false;
    const head = node("div", "project-run-head");
    head.append(node("h4", "", "Project run"), node("span", `run-status run-${run.status.toLowerCase().replace("_", "-")}`, RUN_LABELS[run.status] || run.status));
    section.append(head);
    const counts = Object.entries(run.tasks).filter(/* Only statuses that have tasks. */ ([, count]) => count)
      .map(/* "3 completed" */ ([status, count]) => `${count} ${status.toLowerCase().replace("_", " ")}`).join(" · ");
    section.append(node("small", "", counts || "No tasks yet."));
    const actions = node("div", "project-run-actions");
    if (run.canPause) {
      const pause = node("button", "button button-secondary", "Pause");
      pause.type = "button"; pause.title = "Running tasks finish; nothing new starts.";
      pause.onclick = /* Pause the project. */ () => controlProject({ action: "pause" }, pause);
      actions.append(pause);
    }
    if (run.canResume) {
      const resume = node("button", "button button-primary", "Resume");
      resume.type = "button";
      resume.onclick = /* Resume the project. */ () => controlProject({ action: "resume" }, resume);
      actions.append(resume);
    }
    if (run.canCancel) {
      const mode = node("select", "run-mode");
      mode.setAttribute("aria-label", "Cancel mode");
      mode.append(new Option("Graceful: let running tasks finish", "graceful"), new Option("Hard: stop running tasks now", "hard"));
      const cancel = node("button", "button button-secondary button-danger", "Cancel project");
      cancel.type = "button";
      cancel.onclick = /* Confirm, then cancel the project. Cancelling cannot be undone. */ () => {
        const hard = mode.value === "hard";
        const reason = window.prompt(`${hard ? "Hard cancel: running tasks are stopped and their results discarded." : "Graceful cancel: running tasks finish, everything else is cancelled."}\nThis cannot be undone. Reason (optional):`, "");
        if (reason === null) return;
        controlProject({ action: "cancel", mode: mode.value, reason: reason.slice(0, 500) }, cancel);
      };
      actions.append(mode, cancel);
    }
    if (actions.childElementCount) section.append(actions);
    if (run.events.length) {
      const log = node("ul", "project-run-log");
      for (const event of run.events.slice(0, 5)) log.append(node("li", event.tagError && event.action === "CANCEL" ? "run-log-warning" : "", eventText(event)));
      section.append(node("h4", "", "History"), log);
    }
  }

  /** FR-29: the documentation the agents wrote for this plan, with a model comparison. */
  async function renderDocs(plan, container) {
    const projectId = plans.projectId;
    container.replaceChildren(node("p", "record-empty", "Loading documentation..."));
    let data;
    try { data = await apiRequest(`/api/projects/${projectId}/docs/`); }
    catch (error) { container.replaceChildren(node("p", "plan-error", error.message)); return; }
    if (plans.selectedId !== plan.id || plans.view !== "docs") return;
    container.replaceChildren();
    const runs = data.runs.filter(/* This plan's runs plus the project's partial-build docs. */ (run) => run.planId === plan.id || run.kind === "PARTIAL");
    const actions = node("div", "plan-actions");
    // A paused or cancelled project cannot start docs (the server answers 409 PROJECT_STOPPED).
    if (plan.integration?.status === "COMPLETED" && plans.runStatus === "PAUSED") {
      actions.append(node("small", "", "Resume the project to write docs."));
    } else if (plan.integration?.status === "COMPLETED" && plans.runStatus !== "CANCELLED") {
      const again = node("button", "button button-secondary", runs.length ? "Write docs again" : "Write docs");
      again.type = "button";
      again.onclick = async /* Ask the agents for a new docs run from the latest integration. */ () => {
        again.disabled = true;
        try { await apiRequest(`/api/projects/${projectId}/plans/${plan.id}/docs/`, { method: "POST", body: {} }); toast("Docs tasks queued for the agents."); renderDocs(plan, container); }
        catch (error) { showPlanError(error); again.disabled = false; }
      };
      actions.append(again);
    }
    const refresh = node("button", "button button-secondary", "Refresh");
    refresh.type = "button"; refresh.onclick = /* Reload the docs runs. */ () => renderDocs(plan, container);
    actions.append(refresh);
    container.append(actions);
    if (!runs.length) container.append(node("p", "record-empty", plan.integration?.status === "COMPLETED" ? "No docs yet." : "The agents write the docs after the plan is integrated."));
    for (const run of runs) {
      const block = node("div", "docs-run");
      const done = run.tasks.filter(/* Pages written. */ (task) => task.status === "COMPLETED").length;
      block.append(node("h4", "", `${run.kind === "PARTIAL" ? "Partial build (after cancel)" : "Documentation"} · ${run.status.toLowerCase()} · ${done}/${run.tasks.length} pages`),
        node("small", "", new Date(run.createdAt).toLocaleString()));
      for (const task of run.tasks) {
        const details = node("details", "plan-task docs-page");
        const heading = node("summary", "", task.path);
        heading.append(node("small", "", `${task.status}${task.agentName ? ` · ${task.agentName}` : ""}${task.attempts > 1 ? ` · ${task.attempts} attempts` : ""}`));
        details.append(heading);
        if (!task.files.length) details.append(node("p", "", task.status === "COMPLETED" ? "No file was returned." : "Not written yet."));
        for (const file of task.files) { if (file.path !== task.path) details.append(node("h4", "", file.path)); details.append(node("pre", "docs-content", file.content)); }
        block.append(details);
      }
      container.append(block);
    }
    if (data.stats.length) {
      const table = node("table", "docs-stats"), head = node("tr");
      for (const label of ["Model", "Docs attempts", "Success", "Avg time", "Output tokens"]) head.append(node("th", "", label));
      table.append(head);
      for (const row of data.stats) {
        const line = node("tr");
        for (const value of [row.model, String(row.attempts), row.successRate === null ? "-" : `${Math.round(row.successRate * 100)}%`,
          row.avgDurationS === null ? "-" : `${row.avgDurationS}s`, String(row.outputTokens)]) line.append(node("td", "", value));
        table.append(line);
      }
      container.append(node("h4", "", "Models on documentation (all projects)"), table);
    }
  }

  /** Update planning controls to reflect generation and saved master configuration. */
  function syncPlanControls() {
    const generating = plans.sending || plans.items.some(/* Detect generation even while an older plan is selected. */ (plan) => plan.status === "GENERATING");
    $("generatePlanBtn").disabled = generating || !state.master;
    $("generatePlanBtn").textContent = generating ? "Generating plan..." : "Generate task plan";
    $("planGenerationStatus").textContent = generating ? "You can close this dialog; the saved attempt remains in history." : !state.master ? "Configure a master model in Settings first." : "";
    $("planResult").setAttribute("aria-busy", String(generating));
    $("morePlansBtn").hidden = plans.nextOffset === null;
  }

  /** Display a planning error without replacing other workspace state. */
  function showPlanError(error) {
    $("planError").textContent = error.message;
    $("planError").hidden = false;
  }

  /* FR-28: download the generated app as a .zip, or open its Git branch. */
  const repository = { projectId: null, data: null, loadedAt: 0, open: false, sequence: 0 };

  /** Fill the "Generated code" section from the server's latest answer about the project's branch. */
  function fillRepository(section, data) {
    section.replaceChildren(node("h4", "", "Generated code"));
    if (!data) { section.append(node("p", "", "Checking for generated files…")); return; }
    if (!data.available) { section.append(node("p", "", data.reason)); return; }
    const count = `${data.fileCount} ${data.fileCount === 1 ? "file" : "files"}`;
    section.append(node("p", "", `${data.branch} @ ${data.commit.slice(0, 10)} · ${count} · ${data.integrated ? "integrated project" : "task outputs so far, not integrated yet"}`));
    if (data.message) section.append(node("small", "", `Latest commit: ${data.message}`));
    const actions = node("div", "plan-code-actions"), download = node("a", "button button-secondary", "Download .zip");
    download.href = data.downloadUrl; download.download = data.downloadName;
    download.title = "Everything on this project's branch, from all of its plans";
    actions.append(download);
    if (data.url) {
      const link = node("a", "button button-secondary", "Open Git branch");
      link.href = data.url; link.target = "_blank"; link.rel = "noopener noreferrer";
      actions.append(link);
    }
    const toggle = node("button", "button button-secondary", data.url ? "Branch details" : "Open Git branch");
    toggle.type = "button"; toggle.setAttribute("aria-expanded", String(repository.open));
    toggle.onclick = /* Show or hide where the branch is and what it holds. */ () => { repository.open = !repository.open; fillRepository(section, data); };
    actions.append(toggle); section.append(actions);
    if (!repository.open) return;
    const details = node("div", "plan-code-details"), copy = node("button", "button button-secondary", "Copy command");
    details.append(node("small", "", "The generated-projects repository is a folder on the master's computer. Open this project's branch there with:"));
    details.append(node("code", "", data.checkoutCommand));
    copy.type = "button"; copy.onclick = /* Copy the checkout command. */ () => copyText(data.checkoutCommand);
    details.append(copy);
    details.append(node("small", "", `Files on the branch${data.files.length < data.fileCount ? ` (first ${data.files.length} of ${data.fileCount})` : ""}:`));
    const list = node("ul"); for (const file of data.files) list.append(node("li", "", file));
    details.append(list); section.append(details);
  }

  /** Build the "Generated code" section from what is known and refresh it from the server. */
  function renderRepository(projectId) {
    const section = node("div", "plan-integration plan-code"); section.id = "planCode";
    if (repository.projectId !== projectId) Object.assign(repository, { projectId, data: null, loadedAt: 0, open: false });
    fillRepository(section, repository.data);
    if (Date.now() - repository.loadedAt < 5000) return section;  // the dialog may re-render often; ask the server at most every 5 s
    const sequence = ++repository.sequence; repository.loadedAt = Date.now();
    const show = /* Keep the answer and update the section that is on the page now. */ (data) => {
      if (sequence !== repository.sequence || repository.projectId !== projectId) return;
      repository.data = data;
      if ($("planCode")) fillRepository($("planCode"), data);
    };
    apiRequest(`/api/projects/${projectId}/repository/`).then(show).catch(/* Show why the branch could not be read. */ (error) => show({ available: false, reason: error.message }));
    return section;
  }

  const planTools = { planId: null, text: "", url: null };

  /** Buttons that check and repair the whole project, start the generated app and run its tests on the master. */
  function renderPlanTools(plan) {
    if (planTools.planId !== plan.id) Object.assign(planTools, { planId: plan.id, text: "", url: null });
    const box = node("div", "plan-tools"), actions = node("div", "plan-code-actions"), output = node("pre", "plan-tools-output"), link = node("a", "", "");
    const show = /* Keep the last answer so that a re-render of the dialog does not lose it. */ (text, url) => {
      Object.assign(planTools, { text, url: url || null });
      output.textContent = text; output.hidden = !text;
      link.hidden = !planTools.url; link.href = planTools.url || "#"; link.textContent = planTools.url ? `Open the running app: ${planTools.url}` : "";
    };
    link.target = "_blank"; link.rel = "noopener noreferrer";
    const checkText = /* Describe one round of the final check. */ (data) => [data.message,
      ...data.requeued.map((title) => `Queued again: ${title}`),
      ...data.findings.map((item) => `${item.source === "master" ? "[master] " : item.source === "check" ? "[check] " : ""}${item.path}: ${item.problem}`),
      ...(data.repairs || []).map((item) => item.accepted ? `Repaired by the master (${item.key}): ${item.path}${item.changes ? `. ${item.changes}` : ""}` : `Master repair not used for ${item.path}: ${item.reason}`),
      ...data.created.map((task) => `New task ${task.key}: ${task.title}`),
      data.tests ? `Tests: ${data.tests.message}` : "", data.testsAfterRepair ? `Tests with the master's repairs: ${data.testsAfterRepair.message}` : "",
      data.round ? `Master review: ${data.review}` : ""].filter(Boolean).join("\n");
    const runText = /* Describe the generated app's state. */ (data) => [data.message, data.command ? `Started with: ${data.command}` : "", data.log].filter(Boolean).join("\n");
    const testText = /* Describe a test run. */ (data) => [data.message, data.output].filter(Boolean).join("\n");
    for (const [label, path, format] of [["Check and fix", "check/", checkText], ["Run app", "run/", runText], ["Stop app", "run/stop/", runText], ["Run tests", "run/tests/", testText]]) {
      const button = node("button", "button button-secondary", label);
      button.type = "button";
      button.onclick = async /* Ask the master and show its answer under the buttons. */ () => {
        const projectId = plans.projectId; button.disabled = true; show(`${label}…`);
        try {
          const data = await apiRequest(`/api/projects/${projectId}/plans/${plan.id}/${path}`, { method: "POST", body: {} });
          show(format(data), data.url);
          if (path === "check/" && data.created.length + data.requeued.length + (data.repairs || []).filter((item) => item.accepted).length && plans.selectedId === plan.id) $("refreshPlansBtn").click();
        } catch (error) { show(error.message); }
        button.disabled = false;
      };
      actions.append(button);
    }
    box.append(actions, link, output); show(planTools.text, planTools.url);
    return box;
  }

  /** Show the plan's FR-20 integration result and let the user merge completed task outputs. */
  function renderIntegration(plan, completed) {
    const section = node("div", "plan-integration"), result = plan.integration;
    section.append(node("h4", "", "Integration"));
    const ready = plan.taskCount > 0 && completed === plan.taskCount;
    if (!result) section.append(node("p", "", ready ? "All tasks are completed. Merge their outputs into one runnable project." : `Available once every task is completed (${completed}/${plan.taskCount}).`));
    else {
      const where = result.commit ? ` · ${result.branch} @ ${result.commit.slice(0, 10)}` : "";
      section.append(node("p", "", `${result.status === "COMPLETED" ? "Integrated" : result.status === "RUNNING" ? "Integrating" : "Integration failed"} · ${result.files.length} files${where}`));
      const issues = [...result.conflicts.map(/* Describe a file two independent tasks wrote differently. */ (item) => `Conflict: ${item.path} (${item.tasks.join(" vs ")})`), ...result.problems, ...(result.error ? [result.error] : [])];
      if (issues.length) { const list = node("ul", "plan-error"); for (const issue of issues) list.append(node("li", "", issue)); section.append(list); }
      for (const [label, commands] of [["Install", result.run.install || []], ["Start", result.run.start || []], ["Test", result.run.test || []]]) {
        if (commands.length) section.append(node("small", "", `${label}: ${commands.join(" && ")}`));
      }
      if (result.warnings.length) section.append(node("small", "", result.warnings.join(" ")));
      if (result.status === "COMPLETED" && result.commit) {
        // One project has one branch for all of its plans; this is only what this plan produced.
        const actions = node("div", "plan-code-actions"), download = node("a", "button button-secondary", "Download this plan (.zip)");
        download.href = `/api/projects/${plans.projectId}/download/?plan=${encodeURIComponent(plan.id)}`; download.download = "";
        actions.append(download); section.append(actions);
      }
    }
    section.append(renderPlanTools(plan));
    if (ready) {
      const button = node("button", "button button-secondary", result ? "Integrate again" : "Integrate project");
      button.type = "button";
      button.onclick = async /* Merge the plan's task outputs and show the recorded integration. */ () => {
        const projectId = plans.projectId; button.disabled = true;
        try {
          plan.integration = await apiRequest(`/api/projects/${projectId}/plans/${plan.id}/integration/`, { method: "POST", body: {} });
          repository.loadedAt = 0;  // FR-28: the integration added a commit, so read the branch again
          if (plans.selectedId === plan.id && plans.projectId === projectId) renderPlan(plan);
          toast(plan.integration.status === "COMPLETED" ? "Project integrated." : "Integration finished with problems.");
        } catch (error) { showPlanError(error); button.disabled = false; }
      };
      section.append(button);
    }
    return section;
  }

  function renderProjectProgress(progress) {
    const section = $("projectProgress");
    section.replaceChildren(node("h3", "", "Project progress"));
    if (!progress) {
      section.append(node("p", "project-progress-empty", "Loading project task status..."));
      return;
    }

    const summary = node("div", "project-progress-summary");
    summary.append(node("span", "", `${progress.completed} of ${progress.total} tasks completed`),
      node("strong", "", `${progress.percent}%`));
    const track = node("div", "project-progress-track");
    const fill = node("div", "project-progress-fill");
    fill.style.width = `${Math.max(0, Math.min(100, progress.percent))}%`;
    track.setAttribute("role", "progressbar");
    track.setAttribute("aria-label", "Completed project tasks");
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", "100");
    track.setAttribute("aria-valuenow", String(progress.percent));
    track.append(fill);
    section.append(summary, track);

    const labels = { PENDING: "Pending", BLOCKED: "Blocked", ASSIGNED: "Assigned", IN_PROGRESS: "In progress",
      COMPLETED: "Completed", FAILED: "Failed", CANCELLED: "Cancelled", OTHER: "Other" };
    const states = node("div", "project-progress-states");
    for (const [status, label] of Object.entries(labels)) {
      if ((status === "OTHER" || status === "CANCELLED" || status === "BLOCKED") && !progress.states[status]) continue;
      const card = node("div", `project-progress-state status-${status.toLowerCase()}`);
      card.append(node("strong", "", String(progress.states[status] || 0)), node("span", "", label));
      states.append(card);
    }
    section.append(states);
  }

  function renderTaskMetrics(taskId) {
    const panel = node("details", "task-metrics");
    panel.id = `task-metrics-${taskId}`;
    const body = node("div");
    body.setAttribute("aria-live", "polite");
    panel.append(node("summary", "", "Task metrics"), body);
    const duration = ms => ms == null ? "Unknown duration" : `${ms} ms`;
    const outcome = passed => passed == null ? "No verdict" : passed ? "Passed" : "Failed";
    panel.ontoggle = async () => {
      if (!panel.open) return;
      body.textContent = "Loading metrics...";
      try {
        const data = await apiRequest(`/api/tasks/${taskId}/metrics/`);
        if (!data.attempts.length) {
          body.textContent = "No attempts yet";
          return;
        }
        body.replaceChildren(node("p", "", `${outcome(data.passed)} | Attempts: ${data.attempts.length} | ${duration(data.duration_ms)} | Total tokens: ${data.total_tokens ?? "unknown"}`));
        for (const row of data.attempts) {
          body.append(node("h4", "", `Attempt ${row.attempt} | ${outcome(row.success)}`),
            node("p", "", `Agent: ${row.agent_name ?? "unknown"} | Model: ${row.model ?? "unknown"} | ${duration(row.duration_ms)} | Tokens: ${row.prompt_tokens ?? "unknown"} prompt, ${row.completion_tokens ?? "unknown"} output`));
        }
      } catch (error) {
        body.textContent = error.message;
      }
    };
    return panel;
  }

  function planTaskLabel(task) {
    return task.blocked && task.status === "PENDING" ? `Blocked by ${task.blockedBy.join(", ")}` : task.status;
  }

  function updateGraphNode(group, task) {
    const label = planTaskLabel(task);
    const status = task.blocked && task.status === "PENDING" ? "blocked" : task.status.toLowerCase();
    const display = status === "blocked" ? label : label.replace(/_/g, " ");
    const pinned = task.manualAgent ? `, pinned to ${task.manualAgent.name}` : "";
    group.setAttribute("class", `dependency-node status-${status}`);
    group.setAttribute("aria-label", `${task.title}, ${display}${pinned}. Open task details.`);
    group.querySelector("title").textContent = `${task.key} — ${task.title} · ${label}${pinned}`;
    group.querySelector(".dependency-node-pin").textContent = task.manualAgent ? "Pinned" : "";
    const state = group.querySelector(".dependency-node-state");
    state.textContent = display.length > 30 ? display.slice(0, 29) + "…" : display;
  }

  function renderDependencyGraph(plan) {
    const section = node("section", "task-graph-section");
    section.append(node("h4", "", "Task dependency graph"),
      node("p", "task-graph-help", "Arrows point from prerequisite tasks to the tasks that depend on them. Select a task to view its details."));
    const tasks = plan.tasks || [];
    if (!tasks.length) {
      section.append(node("p", "record-empty", "This plan has no tasks to display."));
      return section;
    }

    const keyOf = (task) => task.key || String(task.id);
    const taskByKey = new Map(tasks.map((task) => [keyOf(task), task]));
    const dependencies = (task) => (task.dependsOn || []).filter((key) => taskByKey.has(key));
    const levels = new Map(), pending = new Set(tasks);
    while (pending.size) {
      const ready = tasks.filter((task) => pending.has(task) &&
        dependencies(task).every((key) => levels.has(key)));
      const layer = ready.length ? ready : [...pending];
      for (const task of layer) {
        const parents = dependencies(task);
        levels.set(keyOf(task), parents.length
          ? Math.max(...parents.map((key) => levels.get(key) ?? -1)) + 1
          : 0);
        pending.delete(task);
      }
    }

    const columns = new Map();
    for (const task of tasks) {
      const level = levels.get(keyOf(task));
      if (!columns.has(level)) columns.set(level, []);
      columns.get(level).push(task);
    }
    const nodeWidth = 210, nodeHeight = 76, columnGap = 76, rowGap = 22;
    const positions = new Map();
    for (const [level, column] of columns) {
      column.forEach((task, row) => positions.set(keyOf(task), {
        x: 24 + level * (nodeWidth + columnGap),
        y: 20 + row * (nodeHeight + rowGap),
      }));
    }
    const width = 48 + (columns.size - 1) * (nodeWidth + columnGap) + nodeWidth;
    const rows = Math.max(...[...columns.values()].map((column) => column.length));
    const height = 40 + rows * nodeHeight + Math.max(0, rows - 1) * rowGap;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.classList.add("task-dependency-graph");
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    svg.setAttribute("role", "group");
    svg.setAttribute("aria-label", `Dependency graph for ${plan.title || "selected plan"}`);

    const defs = document.createElementNS(svg.namespaceURI, "defs");
    const marker = document.createElementNS(svg.namespaceURI, "marker");
    marker.setAttribute("id", "task-dependency-arrow");
    marker.setAttribute("markerWidth", "8");
    marker.setAttribute("markerHeight", "8");
    marker.setAttribute("refX", "7");
    marker.setAttribute("refY", "4");
    marker.setAttribute("orient", "auto");
    const arrow = document.createElementNS(svg.namespaceURI, "path");
    arrow.setAttribute("class", "dependency-arrow");
    arrow.setAttribute("d", "M0,0 L8,4 L0,8 Z");
    marker.append(arrow);
    defs.append(marker);
    svg.append(defs);

    for (const task of tasks) {
      const target = positions.get(keyOf(task));
      for (const dependency of dependencies(task)) {
        const source = positions.get(dependency);
        const startX = source.x + nodeWidth, startY = source.y + nodeHeight / 2;
        const endX = target.x, endY = target.y + nodeHeight / 2;
        const curve = (startX + endX) / 2;
        const edge = document.createElementNS(svg.namespaceURI, "path");
        edge.setAttribute("class", "dependency-edge");
        edge.setAttribute("d", `M ${startX} ${startY} C ${curve} ${startY}, ${curve} ${endY}, ${endX} ${endY}`);
        edge.setAttribute("marker-end", "url(#task-dependency-arrow)");
        const description = document.createElementNS(svg.namespaceURI, "title");
        description.textContent = `${taskByKey.get(dependency).title} is a prerequisite for ${task.title}`;
        edge.append(description);
        svg.append(edge);
      }
    }

    for (const task of tasks) {
      const position = positions.get(keyOf(task));
      const group = document.createElementNS(svg.namespaceURI, "g");
      group.id = `dependency-node-${task.id}`;
      group.setAttribute("transform", `translate(${position.x} ${position.y})`);
      group.setAttribute("role", "button");
      group.setAttribute("tabindex", "0");
      const title = document.createElementNS(svg.namespaceURI, "title");
      const rect = document.createElementNS(svg.namespaceURI, "rect");
      rect.setAttribute("width", String(nodeWidth));
      rect.setAttribute("height", String(nodeHeight));
      rect.setAttribute("rx", "8");
      const titleText = document.createElementNS(svg.namespaceURI, "text");
      titleText.classList.add("dependency-node-title");
      titleText.setAttribute("x", "12");
      titleText.setAttribute("y", "27");
      titleText.textContent = task.title.length > 27 ? `${task.title.slice(0, 27)}…` : task.title;
      const keyText = document.createElementNS(svg.namespaceURI, "text");
      keyText.classList.add("dependency-node-status");
      keyText.setAttribute("x", "12");
      keyText.setAttribute("y", "45");
      keyText.textContent = task.key;
      const pinText = document.createElementNS(svg.namespaceURI, "text");
      pinText.classList.add("dependency-node-pin");
      pinText.setAttribute("x", String(nodeWidth - 12));
      pinText.setAttribute("y", "45");
      pinText.setAttribute("text-anchor", "end");
      const statusText = document.createElementNS(svg.namespaceURI, "text");
      statusText.classList.add("dependency-node-status", "dependency-node-state");
      statusText.setAttribute("x", "12");
      statusText.setAttribute("y", "64");
      const openTaskDetails = () => {
        const details = $(`plan-task-${task.id}`);
        if (details) {
          details.open = true;
          details.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      };
      group.addEventListener("click", openTaskDetails);
      group.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openTaskDetails();
        }
      });
      group.append(title, rect, titleText, keyText, pinText, statusText);
      updateGraphNode(group, task);
      svg.append(group);
    }

    const scroll = node("div", "task-graph-scroll");
    scroll.setAttribute("role", "region");
    scroll.setAttribute("aria-label", "Scrollable task dependency graph");
    scroll.setAttribute("tabindex", "0");
    scroll.append(svg);
    section.append(scroll);
    const legend = node("ul", "task-graph-legend");
    for (const [label, className] of [["Pending", ""], ["Assigned", ""], ["In progress / Completed", "legend-progress"], ["Failed", "legend-failed"], ["Blocked", "legend-blocked"]]) {
      const item = node("li"), swatch = node("i", className);
      item.append(swatch, node("span", "", label));
      legend.append(item);
    }
    section.append(legend);
    return section;
  }

  function renderTaskAssignment(projectId, task, details) {
    const section = node("section", "task-assignment");
    section.append(node("h4", "", "Assignment"));
    const current = node("p", "assignment-current", "Loading assignment…");
    const recommendation = node("p", "assignment-recommendation");
    const selectLabel = node("label", "", "Assign to");
    const select = node("select", "assignment-select");
    selectLabel.append(select);
    const reasonLabel = node("label", "", "Reason (optional)");
    const reason = node("input", "assignment-reason");
    reason.type = "text";
    reason.maxLength = 500;
    reason.placeholder = "Why are you changing the assignment?";
    reasonLabel.append(reason);
    const save = node("button", "button button-primary assignment-save", "Save assignment");
    save.type = "button";
    select.disabled = reason.disabled = save.disabled = true;
    const message = node("p", "assignment-message");
    message.hidden = true;
    section.append(current, recommendation, selectLabel, reasonLabel, save, message);

    const renderData = (assignment) => {
      task.status = assignment.status;
      task.assignedAgent = assignment.assignedAgent;
      task.manualAgent = assignment.manualAgent;
      task.attempts = assignment.attempts;
      const graphNode = $(`dependency-node-${task.id}`);
      if (graphNode) updateGraphNode(graphNode, task);
      current.textContent = `Current agent: ${assignment.assignedAgent?.name || "Not assigned yet"} · ${
        assignment.manualAgent ? `Pinned to ${assignment.manualAgent.name}` : "Automatic assignment"} · ${
        assignment.attempts} attempt${assignment.attempts === 1 ? "" : "s"}`;
      const recommended = assignment.candidates.find((candidate) => candidate.agentId === assignment.recommendedAgentId);
      recommendation.textContent = recommended
        ? `Recommended agent: ${recommended.name} · score ${recommended.score === null ? "not benchmarked" : recommended.score.toFixed(1)}`
        : "Recommended agent: none currently eligible.";

      select.replaceChildren();
      const automatic = node("option", "", `Automatic (recommended: ${recommended?.name || "none"})`);
      automatic.value = "";
      select.append(automatic);
      for (const candidate of assignment.candidates) {
        const scoreLabel = candidate.score === null ? "not benchmarked" : `score ${candidate.score.toFixed(1)}`;
        const statusLabel = candidate.online ? "online" : "offline";
        const why = candidate.reason ? ` · ${candidate.reason}` : "";
        const option = node("option", "", `${candidate.name} · ${candidate.model || "no model"} · ${statusLabel} · ${scoreLabel}${why}`);
        option.value = candidate.agentId;
        option.disabled = !candidate.eligible;
        select.append(option);
      }
      select.value = assignment.manualAgent?.id || "";
      const locked = assignment.status === "IN_PROGRESS" ||
        ["COMPLETED", "FAILED", "CANCELLED"].includes(assignment.status);
      select.disabled = reason.disabled = save.disabled = locked;
      message.textContent = locked
        ? assignment.status === "IN_PROGRESS"
          ? "This task is running; assignment cannot be changed until it finishes or fails."
          : "This task is final; its assignment cannot be changed."
        : "";
      message.hidden = !locked;
      message.classList.toggle("is-error", locked);
      message.classList.toggle("is-warning", false);
    };
    const showMessage = (text, isError = false, isWarning = false) => {
      message.textContent = text;
      message.hidden = !text;
      message.classList.toggle("is-error", isError);
      message.classList.toggle("is-warning", isWarning);
    };
    const load = async () => {
      select.disabled = reason.disabled = save.disabled = true;
      try {
        const assignment = await apiRequest(`/api/projects/${projectId}/tasks/${task.id}/assignment/`);
        renderData(assignment);
      } catch (error) {
        current.textContent = "Assignment details could not be loaded.";
        showMessage(error.message, true);
      }
    };
    details.addEventListener("toggle", () => { if (details.open) load(); });
    save.onclick = async () => {
      save.disabled = true;
      showMessage("");
      try {
        const updated = await apiRequest(`/api/projects/${projectId}/tasks/${task.id}/assignment/`, {
          method: "PUT", body: { agentId: select.value || null, reason: reason.value.trim() },
        });
        renderData(updated);
        showMessage(updated.warning || "Assignment saved.", false, Boolean(updated.warning));
        reason.value = "";
      } catch (error) {
        showMessage(error.message, true);
        save.disabled = false;
      }
    };
    return section;
  }

  /** Render saved task instructions and dependencies using safe text elements. */
  function renderPlan(plan) {
    const content = document.querySelector(".plans-content");
    const contentScrollTop = content.scrollTop;
    const previousGraph = content.querySelector(".task-graph-scroll");
    const graphScrollLeft = previousGraph?.scrollLeft || 0;
    const openTaskIds = [...content.querySelectorAll(".plan-task[open], .task-metrics[open]")].map((details) => details.id);
    plans.selected = plan; plans.selectedId = plan?.id || null;
    $("planResult").replaceChildren(); $("planError").hidden = true;
    renderProjectProgress(plans.progress);
    clearTimeout(plans.pollTimer);
    if (!plan) {
      $("planResult").append(node("p", "record-empty", "Generate a plan to see its tasks and dependencies."));
    } else {
      const summary = node("div", "plan-summary");
      summary.append(node("h3", "", plan.title || "Plan request"), node("p", "", plan.summary || plan.request));
      const completed = (plan.tasks || []).filter(/* Count tasks whose results were accepted. */ (task) => task.status === "COMPLETED").length;
      summary.append(node("small", "", `${plan.modelName} · ${plan.status === "READY" ? `${plan.taskCount} saved tasks · ${completed ? `${completed} completed` : "Execution not started"}` : plan.status === "GENERATING" ? "Generating" : "Generation failed"}`));
      $("planResult").append(summary);
      if (plan.error) showPlanError(new Error(plan.error));
      if (plan.status === "READY") {
        const tabs = node("div", "plan-tabs");
        tabs.setAttribute("role", "tablist");
        for (const [view, label] of [["tasks", "Tasks"], ["docs", "Docs"]]) {
          const tab = node("button", `plan-tab${plans.view === view ? " active" : ""}`, label);
          tab.type = "button"; tab.setAttribute("role", "tab"); tab.setAttribute("aria-selected", String(plans.view === view));
          tab.onclick = /* Switch between the task list and the agent-written docs. */ () => { plans.view = view; renderPlan(plan); };
          tabs.append(tab);
        }
        $("planResult").append(tabs);
      }
      if (plan.status === "READY" && plans.view === "docs") {
        const docs = node("div", "plan-docs");
        $("planResult").append(docs);
        renderDocs(plan, docs);
        syncPlanControls();
        return;
      }
      if (plan.status === "READY") $("planResult").append(renderIntegration(plan, completed), renderRepository(plans.projectId));
      $("planResult").append(renderDependencyGraph(plan));
      for (const task of plan.tasks || []) {
        const details = node("details", "plan-task"), heading = node("summary", "", `${task.key} — ${task.title}`);
        details.id = `plan-task-${task.id}`;
        heading.append(node("small", "", `${task.type} · ${planTaskLabel(task)}`)); details.append(heading);
        details.append(node("p", "", task.instructions));
        if (task.workerContext) details.append(node("h4", "", "Task-specific worker context"), node("p", "", task.workerContext));
        details.append(node("h4", "", "Dependencies"), node("p", "", task.dependsOn.length ? task.dependsOn.join(", ") : "None — can start when execution is available."));
        details.append(renderTaskAssignment(plans.projectId, task, details), renderTaskMetrics(task.id));
        details.append(node("h4", "", "Required capabilities"), node("p", "", task.requiredCapabilities.join(", ")));
        if (task.capabilityWeights) details.append(node("h4", "", "Capability weights"), node("p", "", Object.entries(task.capabilityWeights).map(/* Format each stored capability weight as a percentage. */ ([name, weight]) => `${name}: ${Math.round(weight * 100)}%`).join(", ")));
        details.append(node("h4", "", "Expected output"), node("p", "", task.expectedOutput));
        const criteria = node("ul");
        for (const criterion of task.acceptanceCriteria) criteria.append(node("li", "", criterion));
        details.append(node("h4", "", "Acceptance criteria"), criteria);
        $("planResult").append(details);
      }
      for (const id of openTaskIds) {
        const details = $(id);
        if (details) details.open = true;
      }
      const currentGraph = content.querySelector(".task-graph-scroll");
      if (currentGraph) currentGraph.scrollLeft = graphScrollLeft;
      content.scrollTop = contentScrollTop;
      const generating = plans.items.some((item) => item.status === "GENERATING");
      const projectExecuting = plans.progress?.states?.ASSIGNED > 0 || plans.progress?.states?.IN_PROGRESS > 0;
      const executing = projectExecuting || (plan.tasks || []).some((task) => ["ASSIGNED", "IN_PROGRESS"].includes(task.status));
      if ((generating || executing) && $("plansDialog").open) {
        plans.pollTimer = setTimeout(() => loadPlanHistory(false, plan.id).catch(showPlanError), generating ? 1800 : 3000);
      }
    }
    if (!plan) content.scrollTop = contentScrollTop;
    syncPlanControls();
  }

  /** Fetch project plan history and its selection while discarding obsolete responses. */
  async function loadPlanHistory(append = false, selectedId = plans.selectedId) {
    const sequence = ++plans.sequence, projectId = plans.projectId;
    clearTimeout(plans.pollTimer);
    const offset = append && plans.nextOffset !== null ? plans.nextOffset : 0;
    const data = await apiRequest(`/api/projects/${projectId}/plans/?offset=${offset}`);
    if (sequence !== plans.sequence || !$("plansDialog").open) return;
    plans.items = append ? [...plans.items, ...data.items] : data.items;
    plans.progress = data.progress;
    plans.nextOffset = data.nextOffset;
    $("planPicker").replaceChildren();
    for (const plan of plans.items) $("planPicker").append(new Option(`${plan.title || plan.request.slice(0, 60)} · ${plan.status === "READY" ? "Saved" : plan.status === "FAILED" ? "Failed" : "Generating"}`, plan.id));
    if (!plans.items.length) $("planPicker").append(new Option("No saved plans", ""));
    const id = plans.items.some(/* Preserve the selected plan if it is present in this history page. */ (plan) => plan.id === selectedId) ? selectedId : plans.items[0]?.id;
    $("planPicker").value = id || "";
    const plan = id ? await apiRequest(`/api/projects/${projectId}/plans/${id}/`) : null;
    if (sequence === plans.sequence && $("plansDialog").open) renderPlan(plan);
  }

  $("taskPlansBtn").onclick = async /* Open saved planning for the currently selected project. */ () => {
    if (!workspaceReady) { toast("Wait for the workspace to connect."); return; }
    if (!state.projectId) { $("newProjectBtn").click(); return; }
    if (plans.projectId !== state.projectId) {
      plans.projectId = state.projectId; plans.items = []; plans.selectedId = null; plans.selected = null; plans.progress = null; plans.runStatus = null;
      $("planRequest").value = $("input").value.slice(0, 8000);
      $("planPicker").replaceChildren(new Option("Loading saved plans...", ""));
      renderPlan(null);
    }
    const project = state.projects.find(/* Find the name of the project whose plan history is opening. */ (item) => item.id === plans.projectId);
    $("planProjectName").textContent = project?.name || "Current project";
    openDialog("plansDialog"); syncPlanControls();
    loadProjectRun().catch(showPlanError);
    loadRequirementSections().catch(showPlanError);
    try { await loadPlanHistory(); } catch (error) { showPlanError(error); }
  };
  $("planPicker").onchange = async /* Load the selected saved plan and its dependency details. */ () => {
    const id = $("planPicker").value, sequence = ++plans.sequence, projectId = plans.projectId;
    clearTimeout(plans.pollTimer);
    if (!id) return;
    try {
      const plan = await apiRequest(`/api/projects/${projectId}/plans/${id}/`);
      if (sequence === plans.sequence && $("plansDialog").open) renderPlan(plan);
    } catch (error) { if (sequence === plans.sequence) showPlanError(error); }
  };
  $("refreshPlansBtn").onclick = /* Refresh persisted plan history and recover interrupted requests. */ () => { loadProjectRun().catch(showPlanError); loadPlanHistory().catch(showPlanError); };
  $("morePlansBtn").onclick = /* Append an older page of saved plans. */ () => loadPlanHistory(true).catch(showPlanError);
  $("plansDialog").addEventListener("close", /* Stop browser polling while server generation continues independently. */ () => { ++plans.sequence; clearTimeout(plans.pollTimer); });
  $("planForm").onsubmit = async /* Generate a validated plan, preserving the request ID across uncertain network retries. */ (event) => {
    event.preventDefault();
    if (plans.sending || plans.items.some(/* Prevent another submission while this project has a generating plan. */ (plan) => plan.status === "GENERATING")) return;
    const projectId = plans.projectId, request = $("planRequest").value.trim();
    if (!request) return;
    if (!plans.submission || plans.submission.projectId !== projectId || plans.submission.request !== request) plans.submission = { id: uid(), projectId, request };
    const submission = plans.submission;
    plans.sending = true; $("planError").hidden = true; syncPlanControls();
    try {
      const plan = await apiRequest(`/api/projects/${projectId}/plans/`, { method: "POST", body: { id: submission.id, request } });
      plans.submission = null;
      if ($("plansDialog").open && plans.projectId === projectId) await loadPlanHistory(false, plan.id);
      toast(plan.status === "READY" ? "Task plan saved. Execution has not started." : "Plan generation is still in progress.");
    } catch (error) {
      if (error.data?.id) plans.submission = null;
      if ($("plansDialog").open && plans.projectId === projectId) {
        if (error.data?.id) {
          try { await loadPlanHistory(false, error.data.id); } catch (loadError) { showPlanError(loadError); }
        }
        showPlanError(error);
      } else toast(error.message);
    } finally { plans.sending = false; syncPlanControls(); }
  };

  /** Keep the current unsent message in memory for this conversation. */

  function saveDraft() { drafts.set(currentChatId || "new", $("input").value); }
  /** Select a conversation, restore its draft, and load its saved messages. */
  async function selectChat(id) {
    saveDraft(); currentChatId = id;
    $("input").value = drafts.get(id || "new") || "";
    closePanels(); saveState(); renderChats(); renderMessages(); resizeComposer();
    $("input").focus();
    clearTimeout(pollTimer);
    if (id) { try { await loadConversation(id); } catch (error) { showWorkspaceError(error); } }
  }
  /** Create a server conversation or reuse the current empty one. */
  async function createChat() {
    if (!workspaceReady) return null;
    if (!state.projectId) { $("newProjectBtn").click(); return null; }
    if (creatingChat) return creatingChat;
    saveDraft();
    const existing = currentChat();
    if (existing?.loaded && !existing.messages.length && !pending.has(existing.id)) { closePanels(); $("input").focus(); return existing; }
    creatingChat = (async /* Run this callback for the current interface operation. */ () => {
      const projectId = state.projectId;
      const saved = await apiRequest("/api/conversations/", { method: "POST", body: { id: uid(), projectId, title: "New chat" } });
      if (state.projectId !== projectId) return null;
      const chat = { ...saved, messages: [], loaded: true }; state.chats.unshift(chat); await selectChat(chat.id); return chat;
    })();
    try { return await creatingChat; } catch (error) { toast(error.message); return null; }
    finally { creatingChat = null; }
  }
  /** Soft-delete a saved conversation and offer a server-backed undo. */
  async function deleteChat(chat) {
    try {
      await apiRequest(`/api/conversations/${chat.id}/`, { method: "DELETE" });
      pending.get(chat.id)?.controller.abort();
      state.chats = state.chats.filter(/* Keep records that match this condition. */ (item) => item.id !== chat.id);
      if (currentChatId === chat.id) await selectChat(state.chats[0]?.id || null);
      saveState(); renderChats(); renderMessages(); resizeComposer();
      toast("Chat deleted.", { label: "Undo", run: async /* Run this callback for the current interface operation. */ () => {
        await apiRequest(`/api/conversations/${chat.id}/`, { method: "PATCH", body: { deleted: false } });
        if (!state.chats.some(/* Check whether a matching item exists. */ (item) => item.id === chat.id)) state.chats.unshift(chat);
        await selectChat(chat.id);
      } });
    } catch (error) { toast(error.message); }
  }
  /** Render conversation navigation and the selected chat title. */
  function renderChats() {
    const list = $("chatList"); list.replaceChildren();
    $("chatCount").textContent = String(state.chats.length);
    $("chatTitle").textContent = currentChat()?.title || "New chat";
    document.title = `${currentChat()?.title || "New chat"} · Multi-Agent`;
    if (!state.chats.length) list.append(node("p", "history-empty", workspaceReady ? "Your conversations will appear here." : "Loading workspace..."));
    for (const chat of state.chats) {
      const row = node("div", `chat-item${chat.id === currentChatId ? " active" : ""}${pending.has(chat.id) ? " pending" : ""}`);
      const select = node("button", "chat-select", chat.title);
      select.title = chat.title;
      if (chat.id === currentChatId) select.setAttribute("aria-current", "page");
      select.onclick = /* Open this saved conversation. */ () => selectChat(chat.id);
      const remove = node("button", "icon-button"); remove.append(icon("trash"));
      remove.setAttribute("aria-label", `Delete chat: ${chat.title}`); remove.title = "Delete chat";
      remove.onclick = /* Delete this conversation with an undo option. */ () => deleteChat(chat);
      row.append(select, remove); list.append(row);
    }
  }

  /** Render basic inline formatting without executing model-provided HTML. */

  function inlineText(container, text) {
    const parts = text.split(/(`[^`\n]+`|\*\*[^*\n]+\*\*)/g);
    for (const part of parts) {
      if (part.startsWith("`") && part.endsWith("`")) container.append(node("code", "", part.slice(1, -1)));
      else if (part.startsWith("**") && part.endsWith("**")) container.append(node("strong", "", part.slice(2, -2)));
      else container.append(document.createTextNode(part));
    }
  }
  /** Copy text and report whether clipboard access succeeded. */
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); toast("Copied to clipboard."); }
    catch { toast("Clipboard access is unavailable. Select the text to copy it."); }
  }
  /** Render safe headings, lists, paragraphs, and fenced code blocks. */
  function renderMarkdown(container, text) {
    const lines = text.replace(/\r\n/g, "\n").split("\n");
    let paragraph = [], list = null;
    const flush = /* Append buffered paragraph text and reset list state. */ () => {
      if (paragraph.length) { const p = node("p"); inlineText(p, paragraph.join("\n")); container.append(p); paragraph = []; }
      list = null;
    };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (/^\s*```/.test(line)) {
        flush();
        const language = line.replace(/^\s*```/, "").trim() || "code";
        const codeLines = [];
        while (++i < lines.length && !/^\s*```/.test(lines[i])) codeLines.push(lines[i]);
        const block = node("div", "code-block"), heading = node("div", "code-heading"), copy = node("button", "", "Copy");
        copy.type = "button"; copy.prepend(icon("copy")); copy.onclick = /* Copy the displayed code block. */ () => copyText(codeLines.join("\n"));
        heading.append(node("span", "", language), copy);
        const pre = node("pre"); pre.append(node("code", "", codeLines.join("\n")));
        block.append(heading, pre); container.append(block);
      } else if (/^#{1,6}\s/.test(line)) {
        flush(); const level = Math.max(3, Math.min(line.match(/^#+/)[0].length, 5));
        const heading = node(`h${level}`); inlineText(heading, line.replace(/^#+\s+/, "")); container.append(heading);
      } else if (/^\s*(?:[-*]|\d+\.)\s+/.test(line)) {
        if (paragraph.length) flush();
        const tag = /^\s*\d+\./.test(line) ? "ol" : "ul";
        if (!list || list.tagName.toLowerCase() !== tag) { list = node(tag); container.append(list); }
        const item = node("li"); inlineText(item, line.replace(/^\s*(?:[-*]|\d+\.)\s+/, "")); list.append(item);
      } else if (!line.trim()) flush();
      else { list = null; paragraph.push(line); }
    }
    flush();
  }
  /** Build an assistant message with attribution and copy controls. */
  function agentMessage(message, isPending = false) {
    const article = node("article", `message agent${message.error ? " error" : ""}`);
    const header = node("div", "message-header"), avatar = node("span", "message-avatar");
    avatar.append(icon("command"));
    header.append(avatar, node("strong", "", message.agentName || "Master"), node("span", "model-label", message.category || ""));
    if (!isPending) {
      const copy = node("button", "icon-button"); copy.append(icon("copy")); copy.setAttribute("aria-label", "Copy response");
      copy.onclick = /* Copy this assistant response. */ () => copyText(message.text); header.append(copy);
    }
    const body = node("div", "message-body");
    if (isPending) body.append(node("div", "pending-copy", "Thinking through your request..."));
    else renderMarkdown(body, message.text);
    article.append(header, body); return article;
  }
  /** Render the active conversation and its loading or pending state. */
  function renderMessages() {
    const chat = currentChat(), messages = $("messages"); messages.replaceChildren();
    $("empty").hidden = Boolean(chat?.messages.length || pending.has(chat?.id) || chat?.pendingRequest || (chat && !chat.loaded));
    $("olderMessagesBtn").hidden = !chat?.olderCursor;
    if (chat && !chat.loaded) messages.append(node("p", "pending-copy", "Loading conversation..."));
    for (const message of chat?.messages || []) {
      if (message.role === "user") messages.append(node("article", "message user", message.text));
      else messages.append(agentMessage(message));
    }
    const request = pending.get(chat?.id);
    if (request) messages.append(agentMessage({ agentName: request.master.name, category: request.master.modelName }, true));
    else if (chat?.pendingRequest) messages.append(agentMessage({ agentName: chat.pendingRequest.agentName, category: chat.pendingRequest.modelName }, true));
    $("chat").scrollTop = $("chat").scrollHeight;
    updateSend();
  }
  /** Enable sending or stopping only when the workspace state permits it. */
  function updateSend() {
    const isPending = pending.has(currentChatId);
    $("send").disabled = !isPending && (!workspaceReady || !state.master || !state.projectId || currentChat()?.pendingRequest || !$("input").value.trim());
    $("send").classList.toggle("stopping", isPending);
    $("send").setAttribute("aria-label", isPending ? "Stop receiving response" : "Send message");
    $("send").title = isPending ? "Stop receiving response" : "Send message";
    $("send").replaceChildren(icon(isPending ? "square" : "arrow-up"));
  }
  $("olderMessagesBtn").onclick = async /* Prepend the previous page of saved messages. */ () => {
    const chat = currentChat(); if (!chat?.olderCursor) return;
    try { await loadConversation(chat.id, chat.olderCursor); } catch (error) { toast(error.message); }
  };
  /** Grow the composer to fit its text within the height limit. */
  function resizeComposer() {
    $("input").style.height = "auto";
    $("input").style.height = `${Math.min($("input").scrollHeight, 190)}px`;
    updateSend();
  }
  $("newChatBtn").onclick = createChat;
  $("input").addEventListener("input", /* Keep the draft and resize the composer. */ () => { saveDraft(); resizeComposer(); });
  document.querySelectorAll("[data-prompt]").forEach(/* Apply this update to each matching element. */ (button) => {
    button.onclick = /* Insert this prompt starter into the composer. */ () => { $("input").value = button.dataset.prompt; saveDraft(); resizeComposer(); $("input").focus(); };
  });
  $("input").addEventListener("keydown", /* Send on Enter while preserving newlines and composition. */ (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (!pending.has(currentChatId) && $("input").value.trim()) $("form").requestSubmit();
    }
  });
  $("form").addEventListener("submit", async /* Send a persisted message or stop receiving its response. */ (event) => {
    event.preventDefault();
    if (pending.has(currentChatId)) { pending.get(currentChatId).controller.abort(); return; }
    const prompt = $("input").value.trim(); if (!prompt) return;
    if (!workspaceReady || !state.master) { toast("Configure the master model before sending a message."); return; }
    if (preparingSend) return;
    preparingSend = true;
    const chat = currentChat() || await createChat();
    preparingSend = false;
    if (!chat) return;
    const master = { ...state.master };
    const request = { controller: new AbortController(), master, timedOut: false };
    const timer = setTimeout(/* Run the deferred UI update. */ () => { request.timedOut = true; request.controller.abort(); }, 190000);
    chat.messages.push({ id: uid(), role: "user", text: prompt });
    if (chat.title === "New chat") chat.title = prompt.slice(0, 45);
    pending.set(chat.id, request); drafts.set(chat.id, ""); $("input").value = "";
    saveState(); renderChats(); renderMessages(); resizeComposer();
    try {
      await apiRequest("/api/chat/", { method: "POST", signal: request.controller.signal,
        body: { prompt, conversationId: chat.id, requestId: uid() } });
    } catch (error) {
      if (state.chats.includes(chat)) {
        const text = request.controller.signal.aborted
          ? request.timedOut ? "The response timed out. Reload the conversation to check its saved status." : "Stopped receiving. The server will save the response when generation finishes."
          : error.message || "Could not reach the server. Check the connection and try again.";
        toast(text);
      }
    } finally {
      clearTimeout(timer); pending.delete(chat.id); saveState(); renderChats();
      try { if (state.chats.includes(chat)) await loadConversation(chat.id); } catch (error) { showWorkspaceError(error); }
      if (currentChatId === chat.id) { renderMessages(); $("input").focus(); }
    }
  });

  const roleNames = { GENERAL: "General", FRONTEND: "Frontend", BACKEND: "Backend", DATABASE: "Database", TESTING: "Testing", REVIEW: "Code review", INTEGRATION: "Integration" };
  /** Build a model summary without claiming live connectivity. */
  function agentContents(model, isMaster = false) {
    const configured = Boolean(model);
    model = model || { name: "Choose a master model", modelName: "Not configured" };
    const content = document.createDocumentFragment(), identity = node("div", "agent-identity"), avatar = node("span", "agent-avatar"), details = node("div");
    avatar.append(icon(isMaster ? "command" : "code"));
    const nameRow = node("div", "agent-name-row");
    nameRow.append(node("span", "agent-name", model.name || "Unnamed specialist"));
    if (!isMaster) nameRow.append(agentStatus(model));
    details.append(nameRow, node("span", "agent-model", model.modelName || "Choose a model"));
    if (!isMaster && configured) { const track = node("span", "agent-track", trackRecordText(model.profile)); track.dataset.agentTrack = model.id || ""; details.append(track); }
    if (!isMaster && configured) {
      const task = node("span", "agent-track agent-task"), queue = node("span", "agent-track");
      task.dataset.agentTask = model.id || ""; queue.dataset.agentQueue = model.id || "";
      applyAgentWork(task, queue, model); details.append(task, queue);
    }
    identity.append(avatar, details);
    const meta = node("div", "agent-meta"), api = state.apis.find(/* Find the record matching this identifier. */ (item) => item.id === model.apiId);
    meta.append(node("span", "role-label", isMaster ? "Master" : roleNames[model.role] || "General"), node("span", "", !configured ? "Setup required" : api?.name || (isMaster ? "Local endpoint" : "No connection")));
    content.append(identity, meta); return content;
  }
  /** Describe an age in seconds, as reported by the server, in the largest whole unit. */
  function agoText(seconds) {
    const [value, unit] = seconds < 60 ? [seconds, "second"] : seconds < 3600 ? [Math.floor(seconds / 60), "minute"] : seconds < 86400 ? [Math.floor(seconds / 3600), "hour"] : [Math.floor(seconds / 86400), "day"];
    return `${value} ${unit}${value === 1 ? "" : "s"} ago`;
  }
  /** Describe the time since an agent's last heartbeat as reported by the server. */
  function lastSeenText(seconds) {
    if (seconds === null || seconds === undefined) return "Last seen: Never";
    return `Last seen: ${agoText(seconds)}`;
  }
  /** FR-7: name the task a specialist is working on. */
  function currentTaskText(model) {
    return model.currentTask ? `Working on: ${model.currentTask.title}` : "No current task";
  }
  /** FR-7: describe a specialist's queue and the last result it sent back. */
  function queueText(model) {
    const last = model.lastResponse, queue = `Queue: ${model.queueLength || 0}`;
    if (!last) return `${queue} · No response yet`;
    const took = last.durationS < 60 ? `${last.durationS.toFixed(1)} s` : `${(last.durationS / 60).toFixed(1)} min`;
    return `${queue} · Last response: ${agoText(last.secondsAgo)} (${took}${last.status === "FAILED" ? ", failed" : ""})`;
  }
  /** FR-7: write a specialist's current task, queue length and last response into its two status lines. */
  function applyAgentWork(task, queue, model) {
    if (task) { task.textContent = currentTaskText(model); task.title = task.textContent; task.classList.toggle("working", Boolean(model.currentTask)); }
    if (queue) { queue.textContent = queueText(model); queue.title = queue.textContent; }
  }
  /** FR-10: summarize a specialist's results on real tasks, as profiled by the server. */
  function trackRecordText(profile) {
    const total = profile ? profile.tasksCompleted + profile.tasksFailed : 0;
    if (!total) return "No tasks yet";
    const parts = [`${profile.tasksCompleted}/${total} tasks succeeded`];
    if (profile.successRate !== null) parts.push(`${Math.round(profile.successRate * 100)}% recent`);
    if (profile.avgDurationS !== null) parts.push(`avg ${profile.avgDurationS < 60 ? `${profile.avgDurationS.toFixed(1)} s` : `${(profile.avgDurationS / 60).toFixed(1)} min`}`);
    return parts.join(" · ");
  }
  /** Show the server's heartbeat verdict on a status indicator; the label never relies on color alone. */
  function applyAgentStatus(element, model) {
    element.classList.toggle("online", Boolean(model.online));
    element.title = `${lastSeenText(model.lastSeenSeconds)}\n${currentTaskText(model)}\n${queueText(model)}\n${trackRecordText(model.profile)}`;
    element.querySelector(".agent-status-label").textContent = model.online ? "Online" : "Offline";
  }
  /** Build a specialist's heartbeat indicator with a decorative dot and a text label. */
  function agentStatus(model) {
    const element = node("span", "agent-status"); element.dataset.agentStatus = model.id || "";
    const dot = node("span", "agent-status-dot"); dot.setAttribute("aria-hidden", "true");
    element.append(dot, node("span", "agent-status-label"));
    applyAgentStatus(element, model); return element;
  }
  /** Summarize live status polling in the agent panel footer. */
  function renderLiveStatus(mode = "live") {
    const online = state.models.filter(/* Keep specialists the server reports online. */ (model) => model.online).length;
    const time = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    $("liveStatusDot").className = `status-dot${mode === "live" ? " live" : mode === "failed" ? " failed" : ""}`;
    $("liveStatusText").textContent = mode === "failed" ? `Live status unavailable · retrying every ${AGENT_STATUS_INTERVAL / 1000}s`
      : mode === "paused" ? "Live status paused while hidden"
      : `Live · ${online} of ${state.models.length} specialist${state.models.length === 1 ? "" : "s"} online · updated ${time}`;
  }
  /** Report whether the agent panel is currently visible to the user. */
  function agentsVisible() {
    return document.visibilityState === "visible" && (compact.matches ? workspace.classList.contains("agents-open") : !state.agentsHidden);
  }
  /** Poll specialist status while the agent panel is visible, and stop polling otherwise. */
  function scheduleAgentStatus(immediate = false) {
    clearTimeout(agentStatusTimer);
    if (!workspaceReady || !agentsVisible()) { agentStatusSequence++; if (workspaceReady) renderLiveStatus("paused"); return; }
    agentStatusTimer = setTimeout(refreshAgentStatus, immediate ? 0 : AGENT_STATUS_INTERVAL);
  }
  /** Fetch current specialist status and update the indicators without rebuilding the panel. */
  async function refreshAgentStatus() {
    const sequence = ++agentStatusSequence;
    try {
      const agents = await apiRequest("/api/agents/");
      if (sequence !== agentStatusSequence) return;
      const latest = new Map(agents.map(/* Index each specialist by its identifier. */ (agent) => [agent.id, agent]));
      for (const model of state.models) {
        const fresh = latest.get(model.id);
        if (fresh) Object.assign(model, { status: fresh.status, online: fresh.online, lastSeenSeconds: fresh.lastSeenSeconds, lastHeartbeat: fresh.lastHeartbeat, profile: fresh.profile, currentTask: fresh.currentTask, queueLength: fresh.queueLength, lastResponse: fresh.lastResponse });
      }
      $("specialistList").querySelectorAll("[data-agent-track]").forEach(/* FR-10: refresh each track record line. */ (element) => {
        const model = state.models.find(/* Find the record matching this identifier. */ (item) => item.id === element.dataset.agentTrack);
        if (model) element.textContent = trackRecordText(model.profile);
      });
      $("specialistList").querySelectorAll("[data-agent-task]").forEach(/* FR-7: refresh each current task, queue and last response. */ (element) => {
        const model = state.models.find(/* Find the record matching this identifier. */ (item) => item.id === element.dataset.agentTask);
        if (model) applyAgentWork(element, element.parentElement.querySelector("[data-agent-queue]"), model);
      });
      $("specialistList").querySelectorAll("[data-agent-status]").forEach(/* Update this indicator from the latest status. */ (element) => {
        const model = state.models.find(/* Find the record matching this identifier. */ (item) => item.id === element.dataset.agentStatus);
        if (model) applyAgentStatus(element, model);
      });
      renderLiveStatus();
    } catch { if (sequence === agentStatusSequence) renderLiveStatus("failed"); }
    finally { if (sequence === agentStatusSequence) scheduleAgentStatus(); }
  }
  /** Refresh the master, specialists, and saved connection counts. */
  function renderAgents() {
    $("masterAgent").replaceChildren(agentContents(state.master, true));
    $("masterAgent").setAttribute("aria-label", `Configure master model: ${state.master?.name || "Not configured"}`);
    $("composerModel").textContent = state.master?.modelName || "Configure a model";
    $("composerModel").title = state.master?.modelName || "Open master model settings";
    $("teamSummary").textContent = `${state.master ? "1 master" : "No master configured"} · ${state.models.length} specialist${state.models.length === 1 ? "" : "s"}`;
    $("specialistCount").textContent = `${state.models.length} / ${MAX_MODELS}`;
    $("navAgentCount").textContent = String(state.models.length + (state.master ? 1 : 0));
    $("connectionStatus").textContent = `${state.database === "postgresql" ? "PostgreSQL" : "SQLite"} · ${state.apis.filter(/* Keep records that match this condition. */ (api) => !api.isDraft).length} API connections`;
    $("specialistList").replaceChildren();
    if (!state.models.length) {
      const empty = node("div", "specialist-empty");
      empty.append(node("strong", "", "A place for every specialty."), document.createTextNode("Add frontend, backend, database, or testing models to your team."));
      $("specialistList").append(empty);
    }
    for (const model of state.models) {
      const button = node("button", "specialist-agent"); button.append(agentContents(model));
      button.onclick = /* Open this specialist configuration. */ () => { model.collapsed = false; openSettings("models"); };
      $("specialistList").append(button);
    }
    $("addSpecialistBtn").disabled = state.models.length >= MAX_MODELS;
    if (workspaceReady) renderLiveStatus();
    updateSend(); scheduleAgentStatus();
  }
  /** Populate a connection selector with saved endpoints only. */
  function connectionOptions(select, selected, local = false) {
    select.replaceChildren(new Option(local ? "Default local endpoint" : "Choose an API connection", ""));
    for (const api of state.apis.filter(/* Keep records that match this condition. */ (item) => !item.isDraft)) select.append(new Option(api.name || "Unnamed connection", api.id));
    select.value = selected || "";
  }
  /** Load the persisted master configuration into its form. */
  function renderMasterForm() {
    $("masterName").value = state.master?.name || "Master";
    $("masterIdentifier").value = state.master?.modelName || "";
    connectionOptions($("masterConnection"), state.master?.apiId, true);
    $("removeMasterBtn").hidden = !state.master;
  }
  /** Select a settings section and update keyboard tab behavior. */
  function setSettingsTab(name, focus = false) {
    document.querySelectorAll("[data-settings-tab]").forEach(/* Apply this update to each matching element. */ (tab) => {
      const active = tab.dataset.settingsTab === name;
      tab.setAttribute("aria-selected", String(active)); tab.tabIndex = active ? 0 : -1;
      $(`settings-${tab.dataset.settingsTab}`).hidden = !active;
      if (active && focus) tab.focus();
    });
  }
  /** Refresh configuration forms and open the requested settings section. */
  function openSettings(tab = "master") {
    renderMasterForm(); renderRecords("apis"); renderRecords("models");
    setSettingsTab(tab); openDialog("settingsDialog");
  }
  $("settingsBtn").onclick = /* Open master model settings. */ () => openSettings();
  $("masterPicker").onclick = /* Open configuration for the selected master. */ () => openSettings();
  $("masterAgent").onclick = /* Open configuration for the master agent card. */ () => openSettings();
  $("addSpecialistBtn").onclick = /* Create a specialist draft and open its settings. */ () => { addRecord("models"); openSettings("models"); };
  document.querySelectorAll("[data-settings-tab]").forEach(/* Apply this update to each matching element. */ (tab) => {
    tab.onclick = /* Select this settings section. */ () => setSettingsTab(tab.dataset.settingsTab);
    tab.addEventListener("keydown", /* Move keyboard focus between settings tabs. */ (event) => {
      const tabs = [...document.querySelectorAll("[data-settings-tab]")], index = tabs.indexOf(tab);
      const next = event.key === "ArrowRight" ? (index + 1) % tabs.length : event.key === "ArrowLeft" ? (index - 1 + tabs.length) % tabs.length : event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : -1;
      if (next >= 0) { event.preventDefault(); setSettingsTab(tabs[next].dataset.settingsTab, true); }
    });
  });
  $("masterForm").onsubmit = async /* Save the master model through the workspace API. */ (event) => {
    event.preventDefault();
    if (!$("masterName").value.trim() || !$("masterIdentifier").value.trim()) { toast("Enter a name and model identifier."); return; }
    const button = $("masterForm").querySelector('[type="submit"]'); button.disabled = true;
    try {
      state.master = await apiRequest("/api/master/", { method: "PUT", body: { name: $("masterName").value.trim(), modelName: $("masterIdentifier").value.trim(), apiId: $("masterConnection").value } });
      toast("Master model saved to the database."); renderAgents(); renderMasterForm();
    } catch (error) { toast(error.message); } finally { button.disabled = false; }
  };
  $("removeMasterBtn").onclick = async /* Remove the saved master configuration. */ () => {
    try { await apiRequest("/api/master/", { method: "DELETE" }); state.master = null; renderAgents(); renderMasterForm(); toast("Master configuration removed."); }
    catch (error) { toast(error.message); }
  };
  /** Create a labelled configuration input with its validation attributes. */
  function addField(form, label, name, value, options = {}) {
    const id = `${form.id}-${name}`, caption = node("label", "", label);
    caption.htmlFor = id;
    const field = node(options.select ? "select" : "input");
    field.id = id; field.name = name;
    if (!options.select) {
      field.type = options.type || "text"; field.placeholder = options.placeholder || "";
      if (options.type === "number") { field.min = options.min ?? 1; field.max = options.max ?? 1048576; field.step = 1; field.inputMode = "numeric"; }
      else field.maxLength = options.type === "password" ? 4096 : name === "url" ? 500 : 100;
    }
    field.required = Boolean(options.required);
    if (name === "key") field.autocomplete = "off";
    field.value = value || ""; form.append(caption, field); return field;
  }
  /** FR-4: describe the computer a worker reported when it registered; empty when it reported nothing. */
  function hardwareText(hardware) {
    if (!hardware) return "";
    const parts = [hardware.os, hardware.cpu && hardware.cpuCount ? `${hardware.cpu} (${hardware.cpuCount} threads)` : hardware.cpu];
    if (hardware.ramGb) parts.push(`${hardware.ramGb} GB RAM`);
    if (hardware.gpu) parts.push(hardware.vramGb ? `${hardware.gpu} (${hardware.vramGb} GB)` : hardware.gpu);
    return parts.filter(Boolean).join(" · ");
  }
  /** FR-4: one line with a specialist's context window and reported hardware for the settings list. */
  function specialistSummary(record) {
    const window = record.contextWindow ? `${Number(record.contextWindow).toLocaleString("en-US")}-token window` : "No context window: receives no tasks";
    return [window, hardwareText(record.hardware)].filter(Boolean).join(" · ");
  }
  /** Render editable endpoint or specialist records and their save actions. */
  function renderRecords(kind) {
    const isApi = kind === "apis", container = $(isApi ? "apiList" : "modelList");
    container.replaceChildren();
    if (!state[kind].length) container.append(node("p", "record-empty", isApi ? "No API connections yet. The master uses the default local endpoint." : "No specialists yet. Add a model to get started."));
    for (const record of state[kind]) {
      const card = node("div", "record");
      const collapsed = record.collapsed ?? Boolean(record.name || record.url || record.modelName);
      if (collapsed) {
        const summary = node("div", "record-summary"), details = node("div");
        details.append(node("strong", "", record.name || (isApi ? "Unnamed connection" : "Unnamed specialist")), node("small", "", (isApi ? record.url : record.modelName) || "Needs setup"));
        if (!isApi) details.append(node("small", "", specialistSummary(record)));
        const edit = node("button", "icon-button"), remove = node("button", "icon-button");
        edit.append(icon("pencil")); remove.append(icon("trash"));
        edit.setAttribute("aria-label", `Edit ${record.name || (isApi ? "connection" : "specialist")}`);
        remove.setAttribute("aria-label", `Delete ${record.name || (isApi ? "connection" : "specialist")}`);
        edit.onclick = /* Expand this configuration for editing. */ () => { record.collapsed = false; renderRecords(kind); container.querySelector("input")?.focus(); };
        remove.onclick = /* Delete this saved configuration or discard its draft. */ () => deleteRecord(kind, record);
        summary.append(icon(isApi ? "network" : "robot"), details, edit, remove); card.append(summary);
      } else {
        const form = node("form", "settings-form"); form.id = `record-${record.id}`;
        addField(form, "Display name", "name", record.name, { required: true, placeholder: isApi ? "Office workstation" : "Backend specialist" });
        if (isApi) {
          addField(form, "Endpoint URL", "url", record.url, { type: "url", required: true, placeholder: "http://192.168.1.20:11434" });
          addField(form, "API key (optional)", "key", record.key, { type: "password", placeholder: record.hasKey ? "Saved key: leave blank to keep" : "Auth token" });
          if (record.hasKey) {
            const label = node("label", "checkbox-field"), clear = node("input"); clear.type = "checkbox"; clear.name = "clearKey"; clear.checked = Boolean(record.clearKey);
            label.append(clear, document.createTextNode("Remove saved API key")); form.append(label);
          }
        } else {
          addField(form, "Model identifier", "modelName", record.modelName, { required: true, placeholder: "qwen2.5-coder:7b" });
          // FR-4: a specialist that registered itself has no connection and may stay without one.
          const connection = addField(form, "API connection", "apiId", record.apiId, { select: true, required: Boolean(record.isDraft || record.apiId) });
          connectionOptions(connection, record.apiId);
          addField(form, "Context window (tokens)", "contextWindow", record.contextWindow, { type: "number", required: true, min: 1024, placeholder: "16384" });
          form.append(node("p", "field-hint", "The number of tokens the worker's model is run with. An agent without it receives no tasks."));
          const role = addField(form, "Specialty", "role", record.role, { select: true });
          for (const [value, label] of Object.entries(roleNames)) role.append(new Option(label, value));
          role.value = record.role || "GENERAL";
          if (!state.apis.length && (record.isDraft || record.apiId)) form.append(node("p", "field-hint", "Add an API connection in the API connections tab first."));
          if (hardwareText(record.hardware)) form.append(node("p", "field-hint", `Hardware reported by the worker: ${hardwareText(record.hardware)}`));
        }
        // Preserve partially edited records when another card is opened or added.
        const preserveDraft = /* Keep unsaved form edits in memory when cards are redrawn. */ () => { Object.assign(record, Object.fromEntries(new FormData(form))); if (isApi) record.clearKey = Boolean(form.elements.clearKey?.checked); };
        form.addEventListener("input", preserveDraft);
        form.addEventListener("change", preserveDraft);
        const actions = node("div", "record-actions"), remove = node("button", "button button-danger", "Delete"), save = node("button", "button button-primary", "Save changes");
        remove.type = "button"; remove.onclick = /* Delete this saved configuration or discard its draft. */ () => deleteRecord(kind, record); save.type = "submit";
        actions.append(remove, save); form.append(actions);
        form.onsubmit = async /* Validate and save this endpoint or specialist through the API. */ (event) => {
          event.preventDefault(); const data = Object.fromEntries(new FormData(form));
          if (!data.name.trim() || (!isApi && !data.modelName.trim())) { toast("Complete the required fields."); return; }
          const contextWindow = isApi ? null : Number(data.contextWindow);
          if (!isApi && (!Number.isInteger(contextWindow) || contextWindow < 1024 || contextWindow > 1048576)) { toast("Enter the context window as a whole number of tokens (1,024 or more)."); return; }
          if (isApi) {
            try { const url = new URL(data.url); if (!["http:", "https:"].includes(url.protocol)) throw new Error("Invalid scheme"); }
            catch { toast("Enter a valid HTTP or HTTPS endpoint URL."); return; }
          }
          save.disabled = true;
          try {
            const body = isApi ? { name: data.name.trim(), url: data.url.trim(), key: data.key || "", clearKey: Boolean(form.elements.clearKey?.checked) }
              : { name: data.name.trim(), modelName: data.modelName.trim(), apiId: data.apiId, role: data.role, contextWindow };
            const base = isApi ? "/api/connections/" : "/api/agents/";
            const saved = await apiRequest(record.isDraft ? base : `${base}${record.id}/`, { method: record.isDraft ? "POST" : "PATCH", body });
            Object.assign(record, saved, { isDraft: false, collapsed: true, key: "", clearKey: false });
            toast(isApi ? "API connection saved to the database." : "Specialist saved to the database.");
            renderRecords(kind); renderAgents();
            if (isApi) { renderMasterForm(); renderRecords("models"); }
          } catch (error) { toast(error.message); } finally { save.disabled = false; }
        };
        card.append(form);
      }
      container.append(card);
    }
    $("addModelBtn").disabled = state.models.length >= MAX_MODELS;
    $("modelLimitNote").textContent = `${state.models.length} of ${MAX_MODELS}`;
  }
  /** Delete a saved configuration or discard an unsaved draft. */
  async function deleteRecord(kind, record) {
    if (!record.isDraft) {
      try { await apiRequest(`/api/${kind === "apis" ? "connections" : "agents"}/${record.id}/`, { method: "DELETE" }); }
      catch (error) { toast(error.message); return; }
    }
    state[kind] = state[kind].filter(/* Keep records that match this condition. */ (item) => item.id !== record.id);
    if (kind === "apis") {
      state.models.forEach(/* Apply this update to each matching element. */ (model) => { if (model.apiId === record.id) model.apiId = ""; });
      if (state.master?.apiId === record.id) state.master.apiId = "";
      renderMasterForm(); renderRecords("models");
    }
    saveState(); renderRecords(kind); renderAgents();
  }
  /** Add an in-memory configuration draft within the specialist limit. */
  function addRecord(kind) {
    if (kind === "models" && state.models.length >= MAX_MODELS) return;
    state[kind].push(kind === "apis"
      ? { id: uid(), name: "", url: "", key: "", collapsed: false, isDraft: true }
      : { id: uid(), name: "", apiId: "", modelName: "", role: "GENERAL", contextWindow: "", collapsed: false, isDraft: true });
    saveState(); renderRecords(kind); renderAgents();
  }
  $("addApiBtn").onclick = /* Create and focus a new endpoint configuration draft. */ () => { addRecord("apis"); $("apiList").lastElementChild.querySelector("input")?.focus(); };
  $("addModelBtn").onclick = /* Create and focus a new specialist configuration draft. */ () => { addRecord("models"); $("modelList").lastElementChild.querySelector("input")?.focus(); };

  let searchSequence = 0, searchTimer;
  /** Search database conversations and ignore stale search responses. */
  async function renderSearch() {
    const sequence = ++searchSequence, query = $("searchInput").value.trim(), results = $("searchResults");
    results.replaceChildren(node("p", "search-empty", "Searching conversations..."));
    try {
      const data = await apiRequest(`/api/conversations/?limit=50&search=${encodeURIComponent(query)}${state.projectId ? `&projectId=${state.projectId}` : ""}`);
      if (sequence !== searchSequence) return;
      results.replaceChildren();
      for (const chat of data.items) {
        const button = node("button", "search-result");
        button.append(node("strong", "", chat.title), node("small", "", "Saved conversation"));
        button.onclick = /* Open the selected search result. */ () => { if (!state.chats.some(/* Check whether a matching item exists. */ (item) => item.id === chat.id)) state.chats.unshift({ ...chat, messages: [], loaded: false }); $("searchDialog").close(); selectChat(chat.id); };
        results.append(button);
      }
      if (!data.items.length) results.append(node("p", "search-empty", query ? "No matching conversations." : "Your conversations will appear here."));
    } catch (error) { if (sequence === searchSequence) results.replaceChildren(node("p", "search-empty", error.message)); }
  }
  /** Open conversation search with an empty query. */
  function openSearch() { $("searchInput").value = ""; renderSearch(); openDialog("searchDialog"); $("searchInput").focus(); }
  $("searchBtn").onclick = openSearch;
  $("searchInput").oninput = /* Debounce conversation searches and invalidate older results. */ () => { clearTimeout(searchTimer); searchSequence++; searchTimer = setTimeout(renderSearch, 200); };
  $("shortcutsBtn").onclick = /* Open the keyboard shortcuts dialog. */ () => openDialog("shortcutsDialog");
  document.addEventListener("keydown", /* Handle workspace shortcuts and contain panel focus. */ (event) => {
    const dialogOpen = document.querySelector("dialog[open]");
    if ((event.ctrlKey || event.metaKey) && !event.altKey && ["j", "k"].includes(event.key.toLowerCase())) {
      event.preventDefault(); if (dialogOpen) return;
      if (event.key.toLowerCase() === "j") createChat(); else openSearch();
    }
    if (event.key === "Escape" && !dialogOpen) { closePanels(); $("input").focus(); }
    if (event.key === "Tab" && !dialogOpen) {
      const panel = workspace.classList.contains("sidebar-open") && mobile.matches ? $("sidebar") : workspace.classList.contains("agents-open") && compact.matches ? $("agentPanel") : null;
      if (!panel) return;
      const focusable = [...panel.querySelectorAll("button:not(:disabled), a[href], input, select")].filter(/* Keep records that match this condition. */ (item) => item.getClientRects().length);
      const first = focusable[0], last = focusable.at(-1);
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
    }
  });

  workspace.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
  workspace.classList.toggle("agents-hidden", state.agentsHidden);
  setTheme(); syncPanels(); renderChats(); renderMessages(); renderAgents(); resizeComposer();
  refreshWorkspace();
})();
