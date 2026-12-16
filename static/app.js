(() => {
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const authScreen = $("#auth-screen");
  const appShell = $("#app-shell");
  const toast = $("#toast");
  const transactionDialog = $("#transaction-dialog");
  const budgetDialog = $("#budget-dialog");
  const palette = ["#76a584", "#e7a274", "#8298b0", "#b19cce", "#d0b767", "#74aeb0", "#d17c77", "#92a27b"];
  let authMode = "login";
  let transactions = [];
  let toastTimer;
  let latestCategoryTotals = {};
  let hasSavedTheme = false;
  let currentPlan = null;
  const systemTheme = window.matchMedia("(prefers-color-scheme: dark)");

  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
  const money = (value, compact = false) => new Intl.NumberFormat("en-PH", {
    style: "currency", currency: "PHP", maximumFractionDigits: compact ? 0 : 2,
  }).format(Number(value) || 0);
  const today = () => new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Manila" });
  const currentPeriod = () => today().slice(0, 7);
  const prettyDate = (value) => new Date(`${value}T00:00:00`).toLocaleDateString("en-PH", {
    month: "short", day: "numeric", year: "numeric",
  });

  async function api(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
    });
    if (response.status === 204) return null;
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || "Something went wrong. Please try again.");
    return payload;
  }

  function notify(message, isError = false) {
    toast.textContent = message;
    toast.classList.toggle("error", isError);
    toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("show"), 3200);
  }

  function readSavedTheme() {
    try {
      const theme = window.localStorage.getItem("daybook-theme");
      return theme === "light" || theme === "dark" ? theme : null;
    } catch (error) {
      console.warn("Theme preference could not be read.", error);
      return null;
    }
  }

  function applyTheme(theme) {
    const isDark = theme === "dark";
    document.documentElement.dataset.theme = theme;
    $$("[data-theme-toggle]").forEach((button) => {
      const label = isDark ? "Switch to light mode" : "Switch to dark mode";
      button.setAttribute("aria-label", label);
      button.setAttribute("title", label);
      button.setAttribute("aria-pressed", String(isDark));
      button.innerHTML = `<span aria-hidden="true">${isDark ? "☀" : "☾"}</span>`;
    });
    $("#theme-color-meta").content = isDark ? "#111914" : "#f5f7f2";
    drawChart(latestCategoryTotals);
  }

  function initializeTheme() {
    const savedTheme = readSavedTheme();
    hasSavedTheme = Boolean(savedTheme);
    applyTheme(savedTheme || (systemTheme.matches ? "dark" : "light"));

    $$("[data-theme-toggle]").forEach((button) => button.addEventListener("click", () => {
      const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      hasSavedTheme = true;
      applyTheme(theme);
      try {
        window.localStorage.setItem("daybook-theme", theme);
      } catch (error) {
        console.warn("Theme preference could not be saved.", error);
        notify("Theme changed, but your preference could not be saved.", true);
      }
    }));

    systemTheme.addEventListener("change", (event) => {
      if (!hasSavedTheme) applyTheme(event.matches ? "dark" : "light");
    });
  }

  async function loadSession() {
    try {
      const state = await api("/api/session");
      if (state.authenticated) showApp(state.user);
      else showAuth();
    } catch {
      showAuth();
    }
  }

  function showAuth() {
    appShell.classList.add("hidden");
    authScreen.classList.remove("hidden");
    $("#auth-error").textContent = "";
  }

  function showApp(user) {
    authScreen.classList.add("hidden");
    appShell.classList.remove("hidden");
    $("#user-name").textContent = user.name;
    $("#user-avatar").textContent = (user.name || "D").trim().charAt(0).toUpperCase();
    const month = new Date().toLocaleDateString("en-PH", { month: "long", year: "numeric" });
    $("#current-month").textContent = month;
    $("#chart-period").textContent = month;
    $("#budget-month-label").textContent = month;
    refresh();
  }

  async function refresh() {
    try {
      const [summary, transactionData, budgetData] = await Promise.all([
        api(`/api/summary?period=${currentPeriod()}`),
        api("/api/transactions"),
        api(`/api/budgets?period=${currentPeriod()}`),
      ]);
      transactions = transactionData.transactions;
      renderSummary(summary);
      renderTransactions(transactions);
      renderBudgets(budgetData.budgets);
      renderReports(summary);
      loadPipeline();
    } catch (error) {
      notify(error.message, true);
    }
  }

  function renderSummary(summary) {
    $("#stat-balance").textContent = money(summary.balance);
    $(".balance-card .stat-foot").textContent = summary.balance < 0 ? "Monthly deficit" :
      summary.balance > 0 ? "Monthly surplus" : "Income equals expenses";
    $("#stat-income").textContent = money(summary.income);
    $("#stat-spent").textContent = money(summary.expenses);
    $("#stat-savings").textContent = `${summary.savings_rate}%`;
    $("#donut-total").textContent = money(summary.expenses, true);
    drawChart(summary.category_totals);
  }

  function drawChart(categoryTotals) {
    latestCategoryTotals = categoryTotals;
    const canvas = $("#spending-chart");
    const bounds = canvas.getBoundingClientRect();
    if (!bounds.width || !bounds.height) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = bounds.width * ratio;
    canvas.height = bounds.height * ratio;
    const context = canvas.getContext("2d");
    context.scale(ratio, ratio);
    const centerX = bounds.width / 2;
    const centerY = bounds.height / 2;
    const radius = Math.min(centerX, centerY) - 5;
    const entries = Object.entries(categoryTotals).filter(([, amount]) => amount > 0)
      .sort((a, b) => b[1] - a[1]);
    const total = entries.reduce((sum, [, amount]) => sum + amount, 0);
    context.lineWidth = 19;
    context.lineCap = "round";
    context.strokeStyle = document.documentElement.dataset.theme === "dark"
      ? "#34443a" : "#edf1eb";
    context.beginPath();
    context.arc(centerX, centerY, radius, 0, Math.PI * 2);
    context.stroke();
    if (total) {
      let angle = -Math.PI / 2;
      entries.forEach(([, amount], index) => {
        const nextAngle = angle + (amount / total) * Math.PI * 2;
        context.beginPath();
        context.strokeStyle = palette[index % palette.length];
        context.arc(centerX, centerY, radius, angle + 0.025, nextAngle - 0.025);
        context.stroke();
        angle = nextAngle;
      });
    }
    const legend = $("#category-legend");
    legend.innerHTML = entries.length ? entries.slice(0, 5).map(([name, amount], index) => `
      <div class="legend-item"><span class="legend-dot" style="background:${palette[index % palette.length]}"></span>
      <span class="legend-name">${escapeHtml(name)}</span><span class="legend-amount">${money(amount, true)}</span></div>
    `).join("") : '<p class="table-empty">No expenses just yet.</p>';
  }

  function transactionRow(item, withActions = false) {
    const symbol = item.type === "income" ? "↙" : "↗";
    const actions = withActions ? `<td><div class="row-actions">
      <button class="row-action" data-edit-transaction="${item.id}" aria-label="Edit ${escapeHtml(item.description)}" title="Edit">✎</button>
      <button class="row-action delete" data-delete-transaction="${item.id}" aria-label="Delete ${escapeHtml(item.description)}" title="Delete">×</button>
    </div></td>` : "";
    const recurringLabel = item.recurrence_frequency
      ? ` ↻ ${escapeHtml(item.recurrence_frequency)}`
      : item.recurring ? " ↻" : "";
    return `<tr><td><span class="transaction-name"><span class="transaction-symbol ${item.type}">${symbol}</span>${escapeHtml(item.description)}${recurringLabel}</span></td>
      <td class="transaction-category">${escapeHtml(item.category)}</td><td>${prettyDate(item.date)}</td>
      <td><span class="type-tag ${item.type}">${escapeHtml(item.type)}</span></td>
      <td class="amount-col">${item.type === "expense" ? "−" : "+"}${money(item.amount)}</td>${actions}</tr>`;
  }

  function renderTransactions(items) {
    const recent = [...items].slice(0, 5);
    $("#recent-transactions").innerHTML = recent.length
      ? recent.map((item) => transactionRow(item)).join("")
      : '<tr><td colspan="5" class="table-empty">Nothing here yet. Add a transaction to get started.</td></tr>';
    renderAllTransactions();
  }

  function renderAllTransactions() {
    const filter = $("#type-filter").value;
    const filtered = transactions.filter((item) => !filter || item.type === filter);
    $("#all-transactions").innerHTML = filtered.length
      ? filtered.map((item) => transactionRow(item, true)).join("")
      : '<tr><td colspan="6" class="table-empty">No transactions match this view.</td></tr>';
  }

  async function loadBudgets() {
    const result = await api(`/api/budgets?period=${currentPeriod()}`);
    renderBudgets(result.budgets);
  }

  function renderBudgets(items) {
    const preview = $("#budget-preview");
    const cards = $("#all-budgets");
    if (!items.length) {
      preview.innerHTML = `<div class="empty-state compact-empty"><span class="empty-illustration">◎</span><p>Your budget starts here.</p><button class="link-button" data-action="add-budget">Set your first budget →</button></div>`;
      cards.innerHTML = `<div class="panel empty-state budget-empty"><span class="empty-illustration">◎</span><p>No budgets for ${new Date().toLocaleDateString("en-PH", { month: "long" })} yet.</p><button class="button button-primary" data-action="add-budget">Set a monthly budget <span>→</span></button></div>`;
      return;
    }
    const sorted = [...items].sort((a, b) => (b.spent / b.amount) - (a.spent / a.amount));
    const rowMarkup = (item) => {
      const percent = Math.min(100, Math.round(item.spent / item.amount * 100));
      const over = item.spent > item.amount;
      return `<div class="budget-row"><div class="budget-row-top"><b>${escapeHtml(item.category)}</b><span>${money(item.spent, true)} / ${money(item.amount, true)}</span></div><div class="progress-track"><div class="progress-fill ${over ? "over" : ""}" style="width:${percent}%"></div></div></div>`;
    };
    preview.innerHTML = sorted.slice(0, 3).map(rowMarkup).join("");
    cards.innerHTML = sorted.map((item, index) => {
      const percent = Math.round(item.spent / item.amount * 100);
      const over = item.spent > item.amount;
      return `<article class="budget-card"><div class="budget-card-heading"><span class="budget-category"><span class="transaction-symbol">${["◌", "⌂", "✳", "↗", "◇"][index % 5]}</span>${escapeHtml(item.category)}</span><div class="row-actions"><button class="row-action" data-edit-budget="${item.id}" aria-label="Edit ${escapeHtml(item.category)} budget">✎</button><button class="row-action delete" data-delete-budget="${item.id}" aria-label="Delete ${escapeHtml(item.category)} budget">×</button></div></div><strong class="budget-amount">${money(item.amount)}</strong><span class="budget-caption">monthly spending limit</span><div class="progress-track budget-progress"><div class="progress-fill ${over ? "over" : ""}" style="width:${Math.min(100, percent)}%"></div></div><div class="budget-progress-copy"><span>${money(item.spent)} spent${over ? " · over budget" : ""}</span><b>${percent}%</b></div></article>`;
    }).join("");
  }

  function renderReports(summary) {
    $("#report-income").textContent = money(summary.income);
    $("#report-expenses").textContent = money(summary.expenses);
    $("#report-balance").textContent = money(summary.balance);
    const entries = Object.entries(summary.category_totals).sort((a, b) => b[1] - a[1]);
    $("#report-categories").innerHTML = entries.length ? entries.map(([name, amount], index) => {
      const percent = summary.expenses ? Math.round(amount / summary.expenses * 100) : 0;
      return `<div class="report-category-item"><span>${escapeHtml(name)}</span><div class="report-bar"><span style="width:${percent}%;background:${palette[index % palette.length]}"></span></div><b>${money(amount)}</b></div>`;
    }).join("") : '<p class="table-empty">Your category summary will show up here.</p>';
  }

  async function loadPipeline() {
    try {
      const result = await api("/api/pipeline/runs");
      const host = $("#pipeline-runs");
      if (!result.runs.length) {
        host.innerHTML = '<p class="table-empty">Add a transaction to see its processing run.</p>';
        return;
      }
      host.innerHTML = result.runs.map((run) => `<div class="run-summary"><span>${prettyDate(run.started_at.slice(0, 10))} · ${run.records_in} record${run.records_in === 1 ? "" : "s"}</span><b>${run.status === "done" ? "✓ Complete" : "Needs attention"}</b></div><div class="run-stages">${run.stages.map((stage) => `<span class="run-stage ${stage.status === "failed" ? "failed" : ""}">${escapeHtml(stage.stage_name)} · ${stage.records_out} out · ${Number(stage.duration_ms).toFixed(1)} ms</span>`).join("")}</div>`).join("");
    } catch {
      $("#pipeline-runs").innerHTML = '<p class="table-empty">Pipeline run history is temporarily unavailable.</p>';
    }
  }

  function navigate(page) {
    const target = $(`#page-${page}`);
    if (!target) return;
    $$(".page-section").forEach((section) => section.classList.toggle("active", section === target));
    $$(".nav-link").forEach((link) => link.classList.toggle("active", link.dataset.page === page));
    const active = $(`.nav-link[data-page="${page}"]`);
    $("#page-breadcrumb").textContent = active ? active.textContent.trim() : "Overview";
    $("#sidebar").classList.remove("open");
    if (page === "budgets") loadBudgets().catch((error) => notify(error.message, true));
    if (page === "transactions") renderAllTransactions();
    if (page === "pipeline") loadPipeline();
    if (page === "planning") {
      if (!$("#plan-period").value) configurePlanPeriod();
    }
    if (page === "reports") {
      api(`/api/summary?period=${currentPeriod()}`).then(renderReports).catch((error) => notify(error.message, true));
    }
    if (page === "overview") drawChartFromSummary();
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function drawChartFromSummary() {
    try {
      const summary = await api(`/api/summary?period=${currentPeriod()}`);
      drawChart(summary.category_totals);
    } catch { /* The next dashboard refresh will report an API error. */ }
  }

  function openTransaction(item = null) {
    $("#transaction-form").reset();
    $("#transaction-error").textContent = "";
    $("#transaction-id").value = item ? item.id : "";
    $("#transaction-dialog-title").textContent = item ? "Edit transaction" : "Add a transaction";
    $("#transaction-description").value = item ? item.description : "";
    $("#transaction-amount").value = item ? item.amount : "";
    $("#transaction-date").value = item ? item.date : today();
    $("#transaction-category").value = item ? item.category : "Food & dining";
    $("#transaction-type").value = item ? item.type : "expense";
    $("#transaction-recurring").checked = item ? Boolean(item.recurring) : false;
    const generatedOccurrence = Boolean(item && item.recurrence_parent_id);
    $("#transaction-recurring").disabled = generatedOccurrence;
    $("#transaction-recurring").title = generatedOccurrence
      ? "This entry was created by its recurring schedule." : "";
    $("#transaction-frequency").value = item?.recurrence_frequency || "monthly";
    const hasSchedule = Boolean(item && item.recurrence_frequency);
    $("#recurrence-frequency-field").classList.toggle(
      "hidden", !$("#transaction-recurring").checked || (!hasSchedule && Boolean(item)),
    );
    $("#transaction-frequency").required = $("#recurrence-frequency-field").classList.contains("hidden")
      ? false : $("#transaction-recurring").checked;
    transactionDialog.showModal();
  }

  function openBudget(item = null) {
    $("#budget-form").reset();
    $("#budget-error").textContent = "";
    $("#budget-id").value = item ? item.id : "";
    $("#budget-dialog-title").textContent = item ? "Edit your budget" : "Set a monthly budget";
    $("#budget-category").value = item ? item.category : "Food & dining";
    $("#budget-amount").value = item ? item.amount : "";
    $("#budget-period").value = item ? item.period : currentPeriod();
    budgetDialog.showModal();
  }

  function configurePlanPeriod() {
    const type = $("#plan-type").value;
    const periodInput = $("#plan-period");
    const label = $("#plan-period-label");
    if (type === "yearly") {
      periodInput.type = "number";
      periodInput.min = "2000";
      periodInput.max = "2100";
      periodInput.step = "1";
      periodInput.value = String(new Date().getFullYear());
      label.childNodes[0].textContent = "Selected year ";
    } else if (type === "daily") {
      periodInput.type = "date";
      periodInput.value = today();
      label.childNodes[0].textContent = "Selected date ";
    } else {
      periodInput.type = "month";
      periodInput.value = currentPeriod();
      label.childNodes[0].textContent = "Selected month ";
    }
  }

  const fields = {income: "expected_income", expenses: "variable_expenses", savings: "savings_goal",
    budget: "budget", fixed: "fixed", obligations: "obligations", emergency: "emergency", goal: "goal"};
  function draft() {
    const data = {plan_type: $("#plan-type").value, period: $("#plan-period").value};
    for (const [id, key] of Object.entries(fields)) data[key] = $("#plan-" + id).value;
    return data;
  }

  function fillPlan(plan) {
    const data = {variable_expenses: plan.expenses, ...plan, ...plan.details};
    if (plan.id && plan.details?.spending_limit == null) data.budget = plan.expected_income;
    for (const [id, key] of Object.entries(fields)) $("#plan-" + id).value = data[key] ?? "";
  }

  let appliedGoals = [];
  let revision = 0;
  function invalidate() {
    revision++;
    $("#save-plan").disabled = true;
    $("#plan-error").textContent = currentPlan ? "Generate again to review changes before saving." : "";
    $("#plan-result").hidden = Boolean(currentPlan);
    $("#chat-messages").querySelectorAll("button").forEach(button => button.remove());
  }
  $(".planning-controls").addEventListener("input", invalidate);

  function renderPlan(plan) {
    currentPlan = plan;
    $("#plan-result").hidden = false;
    $("#plan-error").textContent = "";
    $("#save-plan").textContent = plan.id ? "Update plan" : "Save plan";
    $("#save-plan").disabled = plan.details?.spending_limit == null;
    const allocations = Object.entries(plan.allocations || {}).map(([name, amount]) => `
      <div class="allocation-row"><span>${escapeHtml(name)}</span><strong>${money(amount)}</strong></div>`).join("");
    const recommendations = (plan.recommendations || []).map((item) => `<li>${escapeHtml(item)}</li>`).join("");
    $("#plan-result").innerHTML = `
      <div class="panel-heading"><div><p class="eyebrow">PROJECTED PLAN · NOT A TRANSACTION</p><h2>${escapeHtml(plan.title)}</h2></div><span class="period-label">${escapeHtml(plan.period)}</span></div>
      <div class="plan-summary">
        <div class="plan-metric"><span>Expected income</span><strong>${money(plan.expected_income)}</strong></div>
        <div class="plan-metric"><span>Estimated expenses</span><strong>${money(plan.expenses)}</strong></div>
        <div class="plan-metric"><span>${plan.remaining < 0 ? "Shortfall" : "Remaining balance"}</span><strong>${money(plan.remaining)}</strong></div>
      </div>
      ${plan.details?.spending_limit != null ? `
        <p class="chat-disclosure">Recorded balance for this period at generation · ${money(plan.details.recorded_balance)}</p>
        <p class="plan-breakdown">${escapeHtml(plan.details.goal)} · Budget ${money(plan.budget)} · Spending limit ${money(plan.details.spending_limit)} · Savings ${money(plan.savings_goal)} · Emergency fund ${money(plan.details.emergency)} · Fixed ${money(plan.details.fixed)} · Due ${money(plan.details.obligations)} · Variable ${money(plan.details.variable_expenses)}</p>` : ""}
      <div class="plan-section"><h3>${plan.plan_type === "yearly" ? "Monthly spending limits" : "Variable expenses by category"}</h3>${allocations}</div>
      ${plan.chatbot_suggestions?.length ? `<p class="plan-breakdown">Applied savings suggestions · ${plan.chatbot_suggestions.map(value => money(value)).join(", ")}</p>` : ""}
      <div class="plan-section"><h3>Spending recommendations</h3><ul>${recommendations}</ul></div>
      <div class="planning-actions"><button class="button button-quiet" type="button" id="edit-generated-plan">Edit plan</button></div>`;
  }

  async function generatePlan() {
    if (!$$(".planning-controls input").every(input => input.reportValidity())) return;
    const button = $("#generate-plan");
    if (button.disabled) return;
    button.disabled = true;
    button.textContent = "Generating…";
    const version = revision;
    try {
      const data = draft();
      data.chatbot_suggestions = appliedGoals;
      if (currentPlan?.id && currentPlan.plan_type === data.plan_type) data.title = currentPlan.title;
      const result = await api("/api/plans/generate", {method: "POST", body: JSON.stringify(data)});
      if (version !== revision) return;
      renderPlan({...result.plan, id: currentPlan?.id});
      notify("Financial plan generated.");
    } catch (error) {
      $("#plan-error").textContent = error.message;
    } finally {
      button.disabled = false;
      button.textContent = "Generate plan";
    }
  }

  async function savePlan() {
    const button = $("#save-plan");
    if (!currentPlan || button.disabled) return;
    button.disabled = true;
    const plan = currentPlan;
    $("#generate-plan").disabled = true;
    const version = revision;
    try {
      const result = await api(plan.id ? "/api/plans/" + plan.id : "/api/plans", {
        method: plan.id ? "PUT" : "POST", body: JSON.stringify(plan),
      });
      plan.id = result.plan.id;
      if (version === revision) {
        renderPlan(result.plan);
        button.disabled = true;
      }
      notify("Financial plan saved.");
      loadSavedPlans(false);
    } catch (error) {
      $("#plan-error").textContent = error.message;
      button.disabled = version !== revision;
    } finally {
      $("#generate-plan").disabled = false;
    }
  }

  async function loadSavedPlans(show = true) {
    try {
      const result = await api("/api/plans");
      const host = $("#saved-plans-list");
      host.innerHTML = result.plans.length ? result.plans.map((plan) => `
        <div class="saved-plan-row">
          <div><b>${escapeHtml(plan.title)}</b><small>${escapeHtml(plan.plan_type)} · ${escapeHtml(plan.period)} · Remaining ${money(plan.remaining)}</small></div>
          <button class="link-button" type="button" data-load-plan="${plan.id}">Open</button>
          <button class="row-action delete" type="button" data-delete-plan="${plan.id}" aria-label="Delete plan">×</button>
        </div>`).join("") : '<p class="table-empty">No saved plans yet.</p>';
      if (show) $("#saved-plans").classList.remove("hidden");
    } catch (error) {
      notify(error.message, true);
    }
  }

  $("#plan-type").addEventListener("change", configurePlanPeriod);
  $("#generate-plan").addEventListener("click", generatePlan);
  $("#save-plan").addEventListener("click", savePlan);
  $("#clear-plan").addEventListener("click", () => {
    currentPlan = null;
    $("#save-plan").disabled = true;
    invalidate();
    appliedGoals = [];
    fillPlan({});
    $("#save-plan").textContent = "Save plan";
    configurePlanPeriod();
    $("#plan-result").innerHTML = '<div class="empty-state"><span class="empty-illustration">✦</span><p>No plan generated yet. Choose a period and generate a plan.</p></div>';
  });
  $("#planning-view-saved").addEventListener("click", () => loadSavedPlans());
  $("#saved-plans-close").addEventListener("click", () => $("#saved-plans").classList.add("hidden"));

  let chatting = false;
  async function sendChat(message, retry = false) {
    const input = $("#chat-input");
    const text = (message || input.value).trim();
    if (!text || chatting || !$$(".planning-controls input").every(el => el.reportValidity())) return;
    chatting = true;
    const version = revision;
    const controls = $$(".planning-chat button");
    controls.forEach(button => button.disabled = true);
    const host = $("#chat-messages");
    if (!retry) host.insertAdjacentHTML("beforeend", `<div class="chat-message user">${escapeHtml(text)}</div>`);
    const bubble = document.createElement("div");
    bubble.className = "chat-message assistant";
    bubble.textContent = "Thinking…";
    host.append(bubble);
    host.scrollTop = host.scrollHeight;
    if (!message) input.value = "";
    function action(label, handler) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button button-quiet";
      button.textContent = label;
      button.onclick = handler;
      bubble.append(button);
    }
    try {
      const result = await api("/api/plans/chat", {
        method: "POST", body: JSON.stringify({...draft(), message: text}),
      });
      bubble.textContent = result.reply;
      if (version === revision && result.savings_goal != null) {
        action("Apply savings goal · " + money(result.savings_goal), () => {
          appliedGoals = [...appliedGoals, result.savings_goal].slice(-20);
          $("#plan-savings").value = result.savings_goal;
          invalidate();
          generatePlan();
        });
      }
    } catch (error) {
      bubble.textContent = error.message;
      if (version === revision) action("Retry", () => { bubble.remove(); sendChat(text, true); });
    } finally {
      chatting = false;
      controls.forEach(button => button.disabled = false);
      host.scrollTop = host.scrollHeight;
    }
  }

  $("#chat-form").addEventListener("submit", (event) => {
    event.preventDefault();
    sendChat();
  });
  $$("[data-chat-question]").forEach((button) => button.addEventListener("click", () => sendChat(button.dataset.chatQuestion)));
  $("#chat-clear").addEventListener("click", () => {
    $("#chat-messages").innerHTML = '<div class="chat-message assistant">Planning conversation cleared. Ask a financial planning question.</div>';
  });

  $("#auth-toggle").addEventListener("click", () => {
    authMode = authMode === "login" ? "register" : "login";
    const registering = authMode === "register";
    $("#auth-title").innerHTML = registering ? "Make room for<br>what matters." : "A calmer way<br>to manage money.";
    $("#name-field").classList.toggle("hidden", !registering);
    $("#auth-password").autocomplete = registering ? "new-password" : "current-password";
    $("#auth-submit").innerHTML = registering ? "Create your account <span>→</span>" : "Sign in <span>→</span>";
    $("#auth-switch-label").textContent = registering ? "Already have an account?" : "New to Daybook?";
    $("#auth-toggle").textContent = registering ? "Sign in" : "Create an account";
    $("#auth-error").textContent = "";
  });

  $("#auth-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const endpoint = authMode === "register" ? "/api/register" : "/api/login";
    const body = { email: $("#auth-email").value, password: $("#auth-password").value };
    if (authMode === "register") body.name = $("#auth-name").value;
    $("#auth-error").textContent = "";
    try {
      const result = await api(endpoint, { method: "POST", body: JSON.stringify(body) });
      showApp(result.user);
    } catch (error) {
      $("#auth-error").textContent = error.message;
    }
  });

  $("#logout-button").addEventListener("click", async () => {
    await api("/api/logout", { method: "POST" });
    window.location.reload();
  });

  $("#transaction-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const id = $("#transaction-id").value;
    const body = {
      description: $("#transaction-description").value,
      amount: Number($("#transaction-amount").value),
      date: $("#transaction-date").value,
      category: $("#transaction-category").value,
      type: $("#transaction-type").value,
      recurring: $("#transaction-recurring").checked,
      recurrence_frequency: $("#transaction-recurring").checked
        && !$("#recurrence-frequency-field").classList.contains("hidden")
        ? $("#transaction-frequency").value : null,
    };
    try {
      await api(id ? `/api/transactions/${id}` : "/api/transactions", {
        method: id ? "PUT" : "POST", body: JSON.stringify(body),
      });
      transactionDialog.close();
      await refresh();
      notify(id ? "Transaction updated." : "Transaction saved.");
    } catch (error) {
      $("#transaction-error").textContent = error.message;
    }
  });

  $("#transaction-recurring").addEventListener("change", (event) => {
    const enabled = event.target.checked;
    $("#recurrence-frequency-field").classList.toggle("hidden", !enabled);
    $("#transaction-frequency").required = enabled;
  });

  $("#budget-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const id = $("#budget-id").value;
    const body = {
      category: $("#budget-category").value,
      amount: Number($("#budget-amount").value),
      period: $("#budget-period").value,
    };
    try {
      await api(id ? `/api/budgets/${id}` : "/api/budgets", {
        method: id ? "PUT" : "POST", body: JSON.stringify(body),
      });
      budgetDialog.close();
      await refresh();
      notify(id ? "Budget updated." : "Budget saved.");
    } catch (error) {
      $("#budget-error").textContent = error.message;
    }
  });

  $("#exchange-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const result = $("#exchange-result");
    const message = $("#exchange-message");
    result.textContent = "…";
    message.textContent = "Checking today's exchange rate…";
    try {
      const data = await api(`/api/exchange-rate?amount=${encodeURIComponent($("#exchange-amount").value)}`);
      result.textContent = money(data.converted);
      message.textContent = data.notice || `1 USD = ${Number(data.rate).toFixed(4)} PHP · ${data.cached ? "daily cached rate" : "updated today"}`;
    } catch (error) {
      result.textContent = "—";
      message.textContent = error.message;
    }
  });

  $("#type-filter").addEventListener("change", renderAllTransactions);
  $("#csv-import").addEventListener("change", async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    const formData = new FormData();
    formData.append("file", file);
    try {
      const response = await fetch("/api/transactions/import", { method: "POST", body: formData });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || "Could not import this file.");
      await refresh();
      notify(result.message);
    } catch (error) {
      notify(error.message, true);
    } finally {
      event.target.value = "";
    }
  });
  $("#menu-button").addEventListener("click", () => $("#sidebar").classList.toggle("open"));
  $("#top-add-button").addEventListener("click", () => openTransaction());
  $("#transactions-add").addEventListener("click", () => openTransaction());
  $("#budget-add").addEventListener("click", () => openBudget());
  $$("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => button.closest("dialog").close()));
  $$(".app-dialog").forEach((dialog) => dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  }));
  window.addEventListener("resize", () => {
    if ($("#page-overview").classList.contains("active")) drawChartFromSummary();
  });
  document.addEventListener("click", async (event) => {
    const pageLink = event.target.closest("[data-page]");
    if (pageLink) {
      event.preventDefault();
      navigate(pageLink.dataset.page);
      return;
    }
    if (event.target.closest('[data-action="add-budget"]')) {
      openBudget();
      return;
    }
    const editTransaction = event.target.closest("[data-edit-transaction]");
    if (editTransaction) {
      const item = transactions.find((transaction) => transaction.id === Number(editTransaction.dataset.editTransaction));
      if (item) openTransaction(item);
      return;
    }
    const deleteTransaction = event.target.closest("[data-delete-transaction]");
    if (deleteTransaction && window.confirm("Delete this transaction? This can't be undone.")) {
      try {
        await api(`/api/transactions/${deleteTransaction.dataset.deleteTransaction}`, { method: "DELETE" });
        await refresh();
        notify("Transaction deleted.");
      } catch (error) { notify(error.message, true); }
      return;
    }
    const editBudget = event.target.closest("[data-edit-budget]");
    if (editBudget) {
      try {
        const result = await api(`/api/budgets?period=${currentPeriod()}`);
        const item = result.budgets.find((budget) => budget.id === Number(editBudget.dataset.editBudget));
        if (item) openBudget(item);
      } catch (error) { notify(error.message, true); }
      return;
    }
    const deleteBudget = event.target.closest("[data-delete-budget]");
    if (deleteBudget && window.confirm("Delete this monthly budget?")) {
      try {
        await api(`/api/budgets/${deleteBudget.dataset.deleteBudget}`, { method: "DELETE" });
        await refresh();
        notify("Budget deleted.");
      } catch (error) { notify(error.message, true); }
      return;
    }
    const loadPlan = event.target.closest("[data-load-plan]");
    if (loadPlan) {
      try {
        const result = await api(`/api/plans/${loadPlan.dataset.loadPlan}`);
        $("#plan-type").value = result.plan.plan_type;
        configurePlanPeriod();
        $("#plan-period").value = result.plan.period;
        invalidate();
        appliedGoals = result.plan.chatbot_suggestions;
        fillPlan(result.plan);
        renderPlan(result.plan);
        $("#save-plan").disabled = true;
        $("#saved-plans").classList.add("hidden");
      } catch (error) { notify(error.message, true); }
      return;
    }
    const deletePlan = event.target.closest("[data-delete-plan]");
    if (deletePlan && window.confirm("Delete this saved financial plan?")) {
      try {
        await api(`/api/plans/${deletePlan.dataset.deletePlan}`, { method: "DELETE" });
        if (String(currentPlan?.id) === deletePlan.dataset.deletePlan) $("#clear-plan").click();
        await loadSavedPlans(true);
        notify("Financial plan deleted.");
      } catch (error) { notify(error.message, true); }
      return;
    }
    if (event.target.closest("#edit-generated-plan") && currentPlan) {
      fillPlan(currentPlan);
      invalidate();
      $("#plan-income").focus();
      $("#plan-error").textContent = "Review and adjust the values, then generate again.";
      return;
    }
    if (event.target.closest('[data-action="export"]')) {
      window.location.assign("/api/reports/export");
    }
  });

  initializeTheme();
  loadSession();
})();
