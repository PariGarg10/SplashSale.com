// SplashSale.com control room. Plain JS, no framework, no build step.
// One loop polls /api/dashboard every 2 s; each page renders from that data.
"use strict";

// ---------------------------------------------------------------- small helpers
const $ = (id) => document.getElementById(id);
const fmt = new Intl.NumberFormat("en");
const money = (minor) => (minor / 100).toLocaleString("en", { style: "currency", currency: "USD" });
const km = (n) => `${fmt.format(Math.round(n * 10) / 10)} km`;
const plural = (n, word) => `${fmt.format(n)} ${word}${n === 1 ? "" : "s"}`;
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const icon = (name) => `<svg class="i"><use href="#i-${name}"/></svg>`;
const time = (iso) => new Date(iso).toLocaleTimeString();

function ago(iso) {
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (s < 60) return `${Math.floor(s)}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

// "app2/412c73" -> "app2": the part before "/" names the replica.
const replicaOf = (owner) => String(owner || "").split("/")[0];
const pill = (owner, down = false) => {
  const r = replicaOf(owner);
  const tint = r === "app1" || r === "app2" ? `rp-${r}` : "";
  return `<span class="rpill ${tint} ${down ? "down" : ""}"><i></i>${esc(r)}</span>`;
};

// Every status gets an icon and a label, never colour alone.
const STATUS = {
  CONFIRMED:        { kind: "good", icon: "✓", label: "Confirmed" },
  PAYMENT_DECLINED: { kind: "bad",  icon: "✕", label: "Declined" },
  PAYMENT_FAILED:   { kind: "bad",  icon: "✕", label: "Payment failed" },
  REFUNDED:         { kind: "bad",  icon: "↺", label: "Refunded" },
  PAYMENT_UNKNOWN:  { kind: "wait", icon: "?", label: "Payment unknown" },
  REFUND_PENDING:   { kind: "wait", icon: "…", label: "Refund pending" },
  PENDING:          { kind: "info", icon: "•", label: "Pending" },
  PAID:             { kind: "info", icon: "•", label: "Paid" },
  HELD:             { kind: "info", icon: "•", label: "Held" },
};
const kindOf = (status) => (STATUS[status] || { kind: "info" }).kind;
const chip = (status) => {
  const s = STATUS[status] || { kind: "info", icon: "•", label: status };
  return `<span class="chip ${s.kind}">${s.icon} ${esc(s.label)}</span>`;
};
const FINAL = ["CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "REFUNDED"];

// Friendly words for the API's error codes.
const ERRORS = {
  OUT_OF_STOCK: "Sold out",
  RESERVATION_EXPIRED: "Your hold expired",
  RESERVATION_ALREADY_USED: "This hold was already paid for",
  ALLOCATION_FAILED: "Paid, but stock could not be allocated: refunded",
  IDEMPOTENCY_KEY_REUSED: "Same key, different request: refused",
  IDEMPOTENCY_KEY_REQUIRED: "Missing Idempotency-Key",
  REQUEST_IN_PROGRESS: "Still processing: retry in a moment",
  INVALID_REQUEST: "Check the request",
  NOT_FOUND: "Not found",
  BUSY: "Busy: retrying with the same key",
};
// Our words for codes we know; otherwise the backend's own message, never just "failed".
const errorText = (json, status) => ERRORS[json.error] || json.message || json.error || `HTTP ${status}`;

const state = {
  data: null,          // last /api/dashboard answer
  order: null,         // order shown on the Orders page: { id, status }
  last: null,          // last write we sent: { path, key, body, status, json }
  sent: [],            // the "Your requests" log
  hold: null,          // current reservation on the Shop page
  holdTimer: null,
};

// ---------------------------------------------------------------- pages (hash router)
const PAGES = ["overview", "shop", "orders", "allocation", "reliability"];

function showPage() {
  const page = PAGES.includes(location.hash.slice(1)) ? location.hash.slice(1) : "overview";
  document.querySelectorAll(".page").forEach((p) => { p.hidden = p.dataset.page !== page; });
  document.querySelectorAll(".tab").forEach((t) => {
    const on = t.dataset.page === page;
    t.classList.toggle("active", on);
    if (on) t.setAttribute("aria-current", "page"); else t.removeAttribute("aria-current");
  });
  if (page === "allocation") preview();
}
window.addEventListener("hashchange", showPage);

function openOrder(id) {
  state.order = { id, status: null };
  location.hash = "orders";
  inspect(id);
}

$("theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem("theme", next);
});

// ---------------------------------------------------------------- polling

async function refresh() {
  try {
    const res = await fetch("/api/dashboard");
    const d = await res.json();
    state.data = d;
    renderTopbar(d, res.headers.get("x-served-by"));
    renderKpis(d.totals, d.orders);
    renderStock();
    renderOrders(d.orders, d.recent);
    renderPicker(d.recent);
    renderReliability(d, res.headers.get("x-served-by"));
    fillSkuSelects();
    if (location.hash === "#allocation" && !$("alloc-result").dataset.ready) preview();
    $("outcome-field").hidden = !d.payment_hints;
    // An order still in flight (e.g. payment unknown) keeps updating by itself.
    if (state.order && !FINAL.includes(state.order.status)) inspect(state.order.id);
  } catch {
    $("invariant-badge").className = "chip bad";
    $("invariant-badge").textContent = "✕ API unreachable";
  }
}

function renderTopbar(d, servedBy) {
  $("replicas").innerHTML = d.replicas.map((r) => pill(r.id, !r.alive)).join("");
  const ok = d.invariants.ok;
  $("invariant-badge").className = `chip ${ok ? "good" : "bad"}`;
  $("invariant-badge").textContent = ok ? "✓ Invariants hold" : "✕ Invariant broken";
  $("served-by").innerHTML = pill(servedBy);
}

// ---------------------------------------------------------------- Overview

function renderKpis(t, orders) {
  const placed = Object.values(orders).reduce((a, b) => a + b, 0);
  $("kpi-available").textContent = fmt.format(t.available);
  $("kpi-available-sub").textContent = `${fmt.format(t.safety)} kept as safety stock`;
  $("kpi-reserved").textContent = fmt.format(t.reserved);
  $("kpi-reserved-sub").textContent = plural(t.open_holds, "open hold");
  $("kpi-sold").textContent = fmt.format(t.sold);
  $("kpi-sold-sub").textContent = `of ${fmt.format(t.on_hand)} on hand`;
  $("kpi-orders").textContent = fmt.format(orders.CONFIRMED || 0);
  $("kpi-orders-sub").textContent = `${fmt.format(placed)} placed in total`;
}

function renderStock() {
  if (!state.data) return;
  const q = $("sku-filter").value.trim().toLowerCase();
  const rows = state.data.skus.filter((s) =>
    !q || s.sku.toLowerCase().includes(q) || s.name.toLowerCase().includes(q));
  // Bars share one scale, so a longer bar really means more units.
  const max = Math.max(1, ...rows.map((s) => s.sold + s.reserved + s.available));
  const seg = (cls, n) => (n > 0 ? `<i class="${cls}" style="width:${(n / max) * 100}%"></i>` : "");
  $("stock-rows").innerHTML = rows.map((s) => `
    <tr>
      <td><div class="sku-id"><span class="mono">${esc(s.sku)}</span>
            ${s.buckets > 1 ? `<span class="hot" title="${s.buckets} stock buckets">${icon("flame")}HOT</span>` : ""}</div>
          <div class="sub">${esc(s.name)} · ${money(s.price_minor)} · ${plural(s.nodes, "node")}</div></td>
      <td><div class="bar" aria-label="${s.sold} sold, ${s.reserved} reserved, ${s.available} available">
            ${seg("sold", s.sold)}${seg("reserved", s.reserved)}${seg("available", s.available)}</div>
          <div class="sub">${fmt.format(s.sold)} sold · ${fmt.format(s.reserved)} reserved</div></td>
      <td class="num big">${fmt.format(s.available)}</td>
    </tr>`).join("") || `<tr><td colspan="3" class="empty">No SKU matches “${esc(q)}”.</td></tr>`;
}

function renderOrders(counts, recent) {
  const placed = Object.values(counts).reduce((a, b) => a + b, 0);
  $("orders-placed").textContent = `${fmt.format(placed)} placed`;
  const shown = Object.keys(STATUS).filter((s) => counts[s] || ["CONFIRMED", "PAYMENT_DECLINED"].includes(s));
  const max = Math.max(1, ...Object.values(counts));
  $("status-bars").innerHTML = shown.map((s) => `
    <div class="status-row">${chip(s)}
      <div class="track"><i class="${kindOf(s)}" style="width:${((counts[s] || 0) / max) * 100}%"></i></div>
      <span class="num">${fmt.format(counts[s] || 0)}</span></div>`).join("");

  $("order-rows").innerHTML = recent.map((o) => `
    <tr data-order="${esc(o.id)}" tabindex="0">
      <td class="mono">${esc(o.id.slice(0, 8))}…</td>
      <td>${chip(o.status)}</td>
      <td class="num big">${money(o.amount_minor)}</td>
      <td>${pill(o.last_replica)}</td>
      <td class="num sub">${o.status === "CONFIRMED" ? plural(o.shipments, "parcel") : "not shipped"} · ${ago(o.created_at)}</td>
    </tr>`).join("") || `<tr><td class="empty">No orders yet. Place one in <a href="#shop">Shop</a>.</td></tr>`;
}

// ---------------------------------------------------------------- cart lines (Shop + Allocation)

function addLine(containerId) {
  const box = $(containerId);
  if (box.children.length >= 4) return;
  const div = document.createElement("div");
  div.className = "line";
  div.innerHTML = `<select class="input" name="sku" aria-label="SKU"></select>
    <input class="input" name="qty" type="number" min="1" max="20" value="1" aria-label="Quantity">
    <button type="button" class="icon" aria-label="Remove line">✕</button>`;
  div.querySelector("button").addEventListener("click", () => {
    if (box.children.length > 1) { div.remove(); box.dispatchEvent(new Event("input", { bubbles: true })); }
  });
  box.appendChild(div);
  fillSkuSelects();
}

function fillSkuSelects() {
  if (!state.data) return;
  const skus = state.data.skus.filter((s) => s.sku.startsWith("SKU"));
  document.querySelectorAll("select[name=sku]").forEach((sel) => {
    if (sel.options.length) return;   // fill once; keep the user's choice
    sel.innerHTML = skus.map((s) =>
      `<option value="${esc(s.sku)}">${esc(s.sku)} · ${esc(s.name)} · ${money(s.price_minor)}</option>`).join("");
  });
}

function cartFrom(form, containerId) {
  const lines = [...$(containerId).querySelectorAll(".line")].map((l) => ({
    sku: l.querySelector("[name=sku]").value, qty: Number(l.querySelector("[name=qty]").value),
  }));
  return { lines, ship_to: { x_km: Number(form.x.value), y_km: Number(form.y.value) } };
}

document.querySelectorAll("[data-add-line]").forEach((btn) =>
  btn.addEventListener("click", () => { addLine(btn.dataset.addLine); btn.form?.dispatchEvent(new Event("input")); }));

// ---------------------------------------------------------------- Shop

// Compare two JSON answers ignoring key order (a replay comes back from the database,
// which may list keys in a different order).
const canon = (v) => JSON.stringify(v, (_, x) =>
  x && typeof x === "object" && !Array.isArray(x) ? Object.fromEntries(Object.entries(x).sort()) : x);

async function send(path, key, body) {
  let res;
  // 502 right after a crash, or 503 BUSY (lost every stock race): both are safe to retry
  // with the same key, so we do, waiting as long as Retry-After asks.
  for (let attempt = 1; attempt <= 5; attempt++) {
    res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": key },
      body: JSON.stringify(body),
    });
    if (res.status !== 502 && res.status !== 503) break;
    const wait = Number(res.headers.get("retry-after")) || 1;
    await new Promise((r) => setTimeout(r, wait * 1000));
  }
  const json = await res.json().catch(() => ({ error: `HTTP_${res.status}` }));
  const by = res.headers.get("x-served-by");
  const replayOf = state.last && state.last.key === key ? state.last : null;
  state.last = { path, key, body, status: res.status, json };
  $("resend").disabled = false;

  renderResult(path, res.status, json, by, replayOf);
  state.sent.unshift({ key, status: res.status, json, by });
  state.sent = state.sent.slice(0, 6);
  renderSent();
  if (path === "/reservations" && res.status === 201) startHold(json);
  refresh();
}

function renderResult(path, status, json, by, replayOf) {
  const what = json.status ? chip(json.status) : `<span class="chip bad">✕ ${esc(errorText(json, status))}</span>`;
  const rows = [["Endpoint", `<span class="mono">POST ${esc(path)}</span>`],
                ["Key", `<span class="mono">${esc(state.last.key)}</span>`]];
  if (json.order_id) rows.push(["Order", `<a href="#orders" data-open="${esc(json.order_id)}" class="mono">${esc(json.order_id.slice(0, 8))}… view →</a>`]);
  if (json.reservation_id && !json.order_id) rows.push(["Reservation", `<span class="mono">${esc(json.reservation_id.slice(0, 8))}…</span>`]);
  if (json.amount_minor != null) rows.push(["Amount", money(json.amount_minor)]);
  if (json.shipments?.length) rows.push(["Ships from", json.shipments.map((s) => `<b>${esc(s.node)}</b>`).join(", ")]);
  if (json.nodes) rows.push(["Held at", json.nodes.map((n) => `<b>${esc(n)}</b>`).join(", ")]);
  if (json.message) rows.push(["Message", esc(json.message)]);
  if (json.fields?.length > 1) rows.push(["Fields", json.fields.map((f) => `<span class="mono">${esc(f.field)}</span>: ${esc(f.problem)}`).join("<br>")]);
  if (status === 202) rows.push(["Next", "The provider didn't answer in time. We'll ask it again; the order page updates by itself."]);

  const same = replayOf
    ? (replayOf.status === status && canon(replayOf.json) === canon(json)
        ? `<div class="same ok">✓ Identical to the first answer: idempotent replay, no second order or charge</div>`
        : `<div class="same bad">✕ Different from the first answer</div>`)
    : "";
  $("result").innerHTML = `
    <div class="resp-head"><span class="code">HTTP ${status}</span>${what}<span class="sub">via</span>${pill(by)}</div>
    ${same}
    <dl class="kv">${rows.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

function renderSent() {
  $("sent").innerHTML = state.sent.map((s) => `
    <li><span class="mono">${esc(s.key.slice(0, 8))}…</span>
      <span><b>HTTP ${s.status}</b> ${s.json.status ? chip(s.json.status) : `<span class="sub">${esc(errorText(s.json, s.status))}</span>`}</span>
      ${pill(s.by)}</li>`).join("") || `<li class="empty">Nothing sent yet.</li>`;
}

function startHold(r) {
  state.hold = r;
  clearInterval(state.holdTimer);
  tickHold();
  state.holdTimer = setInterval(tickHold, 1000);
}

function tickHold() {
  const h = state.hold;
  const left = Math.max(0, Date.parse(h.expires_at) - Date.now());
  const mmss = `${Math.floor(left / 60000)}:${String(Math.floor(left / 1000) % 60).padStart(2, "0")}`;
  const box = $("hold");
  box.hidden = false;
  if (left === 0) {
    clearInterval(state.holdTimer);
    box.className = "hold expired";
    box.innerHTML = `<div><b>Hold expired.</b><div class="sub">The reaper gave the units back; nobody had to call the API.</div></div>`;
    return;
  }
  box.className = "hold";
  box.innerHTML = `
    <div><b>Held at ${h.nodes.map(esc).join(", ")}</b>
      <div class="sub">${plural(h.shipments, "shipment")} · expires in</div></div>
    <span class="countdown">${mmss}</span>
    <button type="button" class="btn primary small" id="pay">Pay now</button>`;
  $("pay").onclick = () => {
    clearInterval(state.holdTimer);
    $("hold").hidden = true;
    const outcome = $("shop-form").outcome.value;
    const body = { reservation_id: h.reservation_id, ...(outcome && { payment_outcome: outcome }) };
    send("/checkout", crypto.randomUUID(), body);
  };
}

$("shop-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const body = cartFrom(e.target, "shop-lines");
  if (e.target.outcome.value) body.payment_outcome = e.target.outcome.value;
  send("/checkout", crypto.randomUUID(), body);
});
$("reserve").addEventListener("click", () => {
  send("/reservations", crypto.randomUUID(), cartFrom($("shop-form"), "shop-lines"));
});
$("resend").addEventListener("click", () => {
  const l = state.last;
  if (l) send(l.path, l.key, l.body);
});

// ---------------------------------------------------------------- Orders

function renderPicker(recent) {
  const current = state.order?.id;
  const options = recent.map((o) =>
    `<option value="${esc(o.id)}">${esc(o.id.slice(0, 8))} · ${esc((STATUS[o.status] || {}).label || o.status)} · ${money(o.amount_minor)}</option>`);
  if (current && !recent.some((o) => o.id === current)) {
    options.unshift(`<option value="${esc(current)}">${esc(current.slice(0, 8))} · selected</option>`);
  }
  const html = `<option value="">Pick a recent order…</option>${options.join("")}`;
  const picker = $("order-picker");
  if (picker.dataset.html !== html) {   // don't rebuild while the user has it open
    picker.innerHTML = html;
    picker.dataset.html = html;
  }
  picker.value = current || "";
}

async function inspect(id) {
  const [order, why] = await Promise.all([
    fetch(`/orders/${id}`).then((r) => r.json()),
    fetch(`/orders/${id}/explain`).then((r) => r.json()),
  ]);
  if (!state.order || state.order.id !== id || !order.history) return;   // user moved on
  state.order.status = order.status;

  $("order-empty").hidden = true;
  $("order-view").hidden = false;
  $("unknown-banner").hidden = order.status !== "PAYMENT_UNKNOWN";

  const replicas = [...new Set(order.history.map((e) => replicaOf(e.replica)))];
  const ships = order.shipments.length
    ? order.shipments.map((s) => `${esc(s.node)} (${s.items.reduce((a, i) => a + i.qty, 0)})`).join(", ")
    : "not shipped";
  $("order-summary").innerHTML = [
    ["Order", `<span class="mono">${esc(id.slice(0, 13))}…</span><small class="sub">ships from ${ships}</small>`],
    ["Status", chip(order.status)],
    ["Amount", money(order.amount_minor)],
    ["Handled by", replicas.map((r) => pill(r)).join(" → ")],
  ].map(([k, v]) => `<article class="card stat"><span class="kpi-label">${k}</span><b>${v}</b></article>`).join("");

  $("timeline").innerHTML = order.history.map((e, i) => {
    const r = replicaOf(e.replica);
    const before = i ? replicaOf(order.history[i - 1].replica) : r;
    const handover = r !== before ? `<span class="handover">handover ${esc(before)} → ${esc(r)}</span>` : "";
    return `<li class="${kindOf(e.to_status)}">
      <div class="t-head"><b>${esc((STATUS[e.to_status] || {}).label || e.to_status)}</b>${pill(r)}
        <span class="sub">${time(e.at)}</span>${handover}</div>
      <div class="t-note">${esc(e.note)}</div></li>`;
  }).join("");

  $("explain").innerHTML = explainHtml(why);
}

$("order-picker").addEventListener("change", (e) => {
  if (e.target.value) openOrder(e.target.value);
});
$("order-rows").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-order]");
  if (tr) openOrder(tr.dataset.order);
});
$("order-rows").addEventListener("keydown", (e) => {
  const tr = e.target.closest("tr[data-order]");
  if (tr && e.key === "Enter") openOrder(tr.dataset.order);
});
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-open]");
  if (a) { e.preventDefault(); openOrder(a.dataset.open); }
});

// The "why these nodes" block, shared by Orders and Allocation.
function explainHtml(why) {
  if (!why?.chosen) return `<p class="empty">${esc(errorText(why || {}, "?"))}</p>`;   // an error answer
  const g = why.greedy;   // may be null: then there is no greedy plan to compare with
  const nodes = [
    ...why.chosen.map((c) => ({ node: c.node, distance_km: c.distance_km, chosen: true,
      text: `ships ${c.ships.map((s) => `${s.qty}× ${s.sku}`).join(", ")}` })),
    ...why.rejected.slice(0, 6).map((r) => ({ node: r.node, distance_km: r.distance_km, text: r.reason })),
  ];
  const max = Math.max(1, ...nodes.map((n) => n.distance_km));
  return `
    <div class="compare">
      <div class="cmp ${why.beats_greedy ? "win" : ""}"><span>Our plan</span>
        <b>${plural(why.shipments, "shipment")} · ${km(why.distance_km)}</b>
        ${why.beats_greedy ? `<span class="chip good">✓ Beats greedy</span>` : ""}</div>
      <div class="cmp"><span>Greedy (nearest per item)</span>
        <b>${g ? `${plural(g.shipments, "shipment")} · ${km(g.distance_km)}` : "No greedy plan"}</b></div>
    </div>
    <ul class="nodes">${nodes.map((n) => `
      <li class="${n.chosen ? "chosen" : ""}"><span class="mono">${esc(n.node)}</span>
        <div class="dist"><i style="width:${(n.distance_km / max) * 100}%"></i></div>
        <span class="num sub">${km(n.distance_km)}</span>
        <p>${n.chosen ? "<b>chosen</b>: " : ""}${esc(n.text)}</p></li>`).join("")}</ul>
    <p class="foot">Searched ${plural(why.search.evaluated, "node set")} (budget ${fmt.format(why.search.budget)})${
      why.search.budget_hit ? " · budget reached, best plan found so far kept" : ""}.</p>`;
}

// ---------------------------------------------------------------- Allocation

let previewTimer = null;
async function preview() {
  if (!$("alloc-lines").children.length) addLine("alloc-lines");
  const body = cartFrom($("alloc-form"), "alloc-lines");
  if (body.lines.some((l) => !l.sku)) return;   // SKU list not loaded yet
  const res = await fetch("/allocation/preview", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const json = await res.json().catch(() => ({}));
  $("alloc-result").dataset.ready = "yes";
  $("alloc-result").innerHTML = res.ok
    ? explainHtml(json)
    : `<p class="empty">${res.status === 409 ? "Not enough stock anywhere to cover this cart." : esc(errorText(json, res.status))}</p>`;
}
$("alloc-form").addEventListener("input", () => {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(preview, 400);   // wait until the user pauses typing
});

// ---------------------------------------------------------------- Reliability

function renderReliability(d, servedBy) {
  $("replica-cards").innerHTML = d.replicas.map((r) => `
    <article class="card replica">
      <span class="ico">${icon("server")}</span>
      <div class="who"><div>${pill(r.id)} ${r.id === servedBy ? `<span class="sub">serving this view</span>` : ""}</div>
        <span class="sub">last heartbeat ${r.seconds_ago}s ago</span></div>
      <span class="chip ${r.alive ? "good" : "bad"}">● ${r.alive ? "Up" : "Down"}</span>
    </article>`).join("");

  $("checks").innerHTML = d.invariants.checks.map((c) => `
    <li><span class="mono">${esc(c.name)}</span>
      <span class="chip ${c.violations ? "bad" : "good"}">${c.violations ? `✕ ${c.violations} broken` : "✓ Holds"}</span>
      <span>${esc(c.rule)}</span></li>`).join("");

  const rec = d.recovery;
  $("rec-rescued").textContent = fmt.format(rec.rescued);
  $("rec-expired").textContent = fmt.format(rec.expired);
  $("rec-reconciled").textContent = fmt.format(rec.reconciled);
  $("rec-stuck").textContent = fmt.format(rec.stuck);
  $("rec-stuck-tile").classList.toggle("alert", rec.stuck > 0);
  $("takeovers").innerHTML = rec.recent.map((t) => `
    <li><a href="#orders" data-open="${esc(t.order_id)}" class="mono">${esc(t.order_id.slice(0, 8))}</a>
      <span>${esc(t.from_status)} → <b>${esc(t.to_status)}</b>: started on ${esc(t.started_on)}, finished by <b>${esc(t.by_replica)}</b></span>
      <span class="sub">${ago(t.at)}</span></li>`).join("")
    || `<li class="empty">No takeovers yet. Run <span class="mono">make crash-demo</span>, or kill a replica during load.</li>`;
}

// ---------------------------------------------------------------- start

$("sku-filter").addEventListener("input", renderStock);
addLine("shop-lines");
renderSent();
showPage();
refresh();
setInterval(refresh, 2000);
