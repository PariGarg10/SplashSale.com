// Holdfast dashboard: polls /api/dashboard every 2 s; no framework, no build step.
"use strict";

const $ = (id) => document.getElementById(id);
const fmt = new Intl.NumberFormat("en");
const money = (minor) => (minor / 100).toLocaleString("en", { style: "currency", currency: "USD" });
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const STATUS = {
  CONFIRMED:        { kind: "good", icon: "✓", label: "Confirmed" },
  PAYMENT_DECLINED: { kind: "bad",  icon: "✕", label: "Declined" },
  PAYMENT_FAILED:   { kind: "bad",  icon: "✕", label: "Payment failed" },
  REFUNDED:         { kind: "bad",  icon: "↺", label: "Refunded" },
  PAYMENT_UNKNOWN:  { kind: "wait", icon: "?", label: "Payment unknown" },
  PENDING:          { kind: "info", icon: "…", label: "Pending" },
  PAID:             { kind: "info", icon: "…", label: "Paid" },
  REFUND_PENDING:   { kind: "wait", icon: "…", label: "Refund pending" },
};
const chip = (status) => {
  const s = STATUS[status] || { kind: "info", icon: "•", label: status };
  return `<span class="chip ${s.kind}">${s.icon} ${esc(s.label)}</span>`;
};

let state = { skus: [], selected: null, lastRequest: null, sent: [] };

// ---------------------------------------------------------------- polling

async function refresh() {
  try {
    const res = await fetch("/api/dashboard");
    const data = await res.json();
    state.skus = data.skus;
    renderHeader(data, res.headers.get("x-served-by"));
    renderKpis(data.totals, data.orders);
    renderStock();
    renderOrders(data.orders, data.recent);
    renderChecks(data.invariants);
    renderRecovery(data.recovery);
    $("outcome-field").hidden = !data.payment_hints;
    if (!$("lines").children.length) addLine();
  } catch (err) {
    $("invariant-badge").textContent = "API unreachable";
    $("invariant-badge").className = "badge bad";
  }
}

function renderHeader(data, servedBy) {
  $("replicas").innerHTML = data.replicas.map((r) =>
    `<span class="pill ${r.alive ? "" : "down"}" title="last heartbeat ${r.seconds_ago}s ago">
       <i class="dot"></i>${esc(r.id)} ${r.alive ? "up" : "down"}</span>`).join("");
  const ok = data.invariants.ok;
  $("invariant-badge").textContent = ok ? "✓ Invariants hold" : "✕ Invariant broken";
  $("invariant-badge").className = `badge ${ok ? "ok" : "bad"}`;
  $("served-by").textContent = `served by ${servedBy}`;
}

function renderKpis(t, orders) {
  const confirmed = orders.CONFIRMED || 0;
  const total = Object.values(orders).reduce((a, b) => a + b, 0);
  $("kpi-available").textContent = fmt.format(t.available);
  $("kpi-available-sub").textContent = `${fmt.format(t.safety)} more kept as safety stock`;
  $("kpi-reserved").textContent = fmt.format(t.reserved);
  $("kpi-reserved-sub").textContent = `${fmt.format(t.open_holds)} open cart holds`;
  $("kpi-sold").textContent = fmt.format(t.sold);
  $("kpi-sold-sub").textContent = `of ${fmt.format(t.on_hand)} units on hand`;
  $("kpi-orders").textContent = fmt.format(confirmed);
  $("kpi-orders-sub").textContent = `${fmt.format(total)} orders placed`;
}

function renderStock() {
  const filter = $("sku-filter").value.trim().toLowerCase();
  const rows = state.skus.filter((s) =>
    !filter || s.sku.toLowerCase().includes(filter) || s.name.toLowerCase().includes(filter));
  const max = Math.max(1, ...rows.map((s) => s.sold + s.reserved + s.available));
  $("stock-rows").innerHTML = rows.map((s) => {
    const seg = (cls, n) => n > 0 ? `<i class="${cls}" style="width:${(n / max) * 100}%"></i>` : "";
    return `<tr data-sku="${esc(s.sku)}">
      <td>${esc(s.sku)}${s.buckets > 1 ? `<span class="hot" title="${s.buckets} stock buckets">HOT</span>` : ""}
          <span class="sku-name">${esc(s.name)}</span></td>
      <td class="bar-col"><div class="bar">${seg("b-sold", s.sold)}${seg("b-reserved", s.reserved)}${seg("b-available", s.available)}</div></td>
      <td class="num">${s.available}</td><td class="num">${s.reserved}</td><td class="num">${s.sold}</td>
    </tr>`;
  }).join("");
  fillSkuOptions();
}

function renderOrders(counts, recent) {
  const order = ["CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_FAILED", "PAYMENT_UNKNOWN", "REFUNDED", "PENDING", "PAID"];
  const max = Math.max(1, ...Object.values(counts));
  $("status-bars").innerHTML = order.filter((s) => counts[s] || ["CONFIRMED", "PAYMENT_DECLINED", "PAYMENT_UNKNOWN"].includes(s))
    .map((s) => `<div class="status-row">${chip(s)}
      <div class="status-track"><div class="status-fill" style="width:${((counts[s] || 0) / max) * 100}%"></div></div>
      <span class="num">${fmt.format(counts[s] || 0)}</span></div>`).join("");

  $("order-rows").innerHTML = recent.map((o) => `
    <tr class="clickable ${o.id === state.selected ? "selected" : ""}" data-order="${esc(o.id)}">
      <td class="mono">${esc(o.id.slice(0, 8))}</td><td>${chip(o.status)}</td>
      <td class="num">${money(o.amount_minor)}</td><td class="num">${o.shipments}</td>
      <td>${esc(o.last_replica || "")}</td></tr>`).join("")
    || `<tr><td colspan="5" class="muted">No orders yet.</td></tr>`;
}

function renderChecks(inv) {
  $("checks").innerHTML = inv.checks.map((c) => `
    <li class="${c.violations ? "bad" : "ok"}">
      <span class="state">${c.violations ? `✕ ${c.violations} violation(s)` : "✓ Holds"}</span>
      <span>${esc(c.rule)}</span></li>`).join("");
}

function renderRecovery(rec) {
  $("rec-rescued").textContent = fmt.format(rec.rescued);
  $("rec-expired").textContent = fmt.format(rec.expired);
  $("rec-reconciled").textContent = fmt.format(rec.reconciled);
  $("rec-stuck").textContent = fmt.format(rec.stuck);
  $("rec-stuck-tile").classList.toggle("alert", rec.stuck > 0);
  $("takeovers").innerHTML = rec.recent.map((t) => `
    <li><span class="mono">${esc(t.order_id.slice(0, 8))}</span>
      <span>${esc(t.from_status)} → <b>${esc(t.to_status)}</b>:
        started on ${esc(t.started_on)}, finished by <b>${esc(t.by_replica)}</b></span>
      <span class="muted">${new Date(t.at).toLocaleTimeString()}</span></li>`).join("")
    || `<li class="muted">No takeovers yet. Run <span class="mono">make crash-demo</span> or kill a replica during load.</li>`;
}

// ---------------------------------------------------------------- order inspector

async function inspect(orderId) {
  state.selected = orderId;
  $("explain-order").textContent = orderId.slice(0, 8);
  const [why, order] = await Promise.all([
    fetch(`/orders/${orderId}/explain`).then((r) => r.json()),
    fetch(`/orders/${orderId}`).then((r) => r.json()),
  ]);
  const g = why.greedy;
  $("explain").innerHTML = `
    <div class="compare">
      <div class="${why.beats_greedy ? "win" : ""}"><span class="muted small">Our plan</span>
        <b>${why.shipments} shipment${why.shipments > 1 ? "s" : ""} · ${why.distance_km} km</b></div>
      <div><span class="muted small">Greedy (nearest per line)</span>
        <b>${g ? `${g.shipments} shipment${g.shipments > 1 ? "s" : ""} · ${g.distance_km} km` : "–"}</b></div>
    </div>
    <ul class="node-list">
      ${why.chosen.map((c) => `<li><b>${esc(c.node)}</b><span>${c.distance_km} km</span>
        <span>ships ${c.ships.map((s) => `${s.qty}× ${esc(s.sku)}`).join(", ")}</span></li>`).join("")}
      ${why.rejected.slice(0, 5).map((r) => `<li><span class="muted">${esc(r.node)}</span><span class="muted">${r.distance_km} km</span>
        <span class="why">${esc(r.reason)}</span></li>`).join("")}
    </ul>
    <p class="muted small">Searched ${fmt.format(why.search.evaluated)} node sets (budget ${fmt.format(why.search.budget)}).</p>`;
  $("timeline").innerHTML = order.history.map((e) => `
    <li><b>${esc(e.to_status)}</b> <span class="meta">· ${esc(e.replica.split("/")[0])} · ${new Date(e.at).toLocaleTimeString()}</span>
      <div class="meta">${esc(e.note)}</div></li>`).join("");
  document.querySelectorAll("#order-rows tr").forEach((tr) =>
    tr.classList.toggle("selected", tr.dataset.order === orderId));
}

// ---------------------------------------------------------------- order form

function fillSkuOptions() {
  document.querySelectorAll("select[name=sku]").forEach((sel) => {
    if (sel.options.length) return;
    sel.innerHTML = state.skus.filter((s) => s.sku.startsWith("SKU"))
      .map((s) => `<option value="${esc(s.sku)}">${esc(s.sku)} · ${esc(s.name)}</option>`).join("");
  });
}

function addLine() {
  if ($("lines").children.length >= 4) return;
  const div = document.createElement("div");
  div.className = "line";
  div.innerHTML = `<select class="input" name="sku" aria-label="SKU"></select>
    <input class="input" name="qty" type="number" min="1" max="10" value="1" aria-label="Quantity">
    <button type="button" class="icon" aria-label="Remove line">✕</button>`;
  div.querySelector("button").onclick = () => $("lines").children.length > 1 && div.remove();
  $("lines").appendChild(div);
  fillSkuOptions();
}

async function send(request) {
  const res = await fetch("/checkout", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": request.key },
    body: JSON.stringify(request.body),
  });
  const body = await res.json();
  const box = $("result");
  box.className = "result show";
  box.innerHTML = `<span><span class="code">HTTP ${res.status}</span> ${body.status ? chip(body.status) : esc(body.error)}
      <span class="muted small">via ${esc(res.headers.get("x-served-by"))}</span></span>
    <span class="muted small mono">key ${esc(request.key.slice(0, 13))} · ${body.order_id ? `order ${esc(body.order_id.slice(0, 8))}` : esc(body.message || "")}</span>`;
  state.sent.unshift({ key: request.key, status: res.status, order: body.order_id || body.error,
                      replica: res.headers.get("x-served-by") });
  state.sent = state.sent.slice(0, 6);
  $("sent").innerHTML = state.sent.map((s) => `<li>
      <span class="mono">${esc(s.key.slice(0, 8))}…</span><b>HTTP ${s.status}</b>
      <span class="mono">${esc(String(s.order).slice(0, 8))}</span><span class="muted">${esc(s.replica)}</span></li>`).join("");
  if (body.order_id) inspect(body.order_id);
  refresh();
}

$("order-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target;
  const lines = [...document.querySelectorAll("#lines .line")].map((l) => ({
    sku: l.querySelector("[name=sku]").value, qty: Number(l.querySelector("[name=qty]").value),
  }));
  const body = { lines, ship_to: { x_km: Number(f.x.value), y_km: Number(f.y.value) } };
  if (f.outcome.value) body.payment_outcome = f.outcome.value;
  state.lastRequest = { key: crypto.randomUUID(), body };
  $("resend").disabled = false;
  send(state.lastRequest);
});
$("resend").addEventListener("click", () => state.lastRequest && send(state.lastRequest));
$("add-line").addEventListener("click", addLine);
$("sku-filter").addEventListener("input", renderStock);
$("order-rows").addEventListener("click", (e) => {
  const tr = e.target.closest("tr[data-order]");
  if (tr) inspect(tr.dataset.order);
});

// stock bar tooltip
const tip = $("tooltip");
$("stock-rows").addEventListener("mousemove", (e) => {
  const tr = e.target.closest("tr[data-sku]");
  const s = tr && state.skus.find((x) => x.sku === tr.dataset.sku);
  if (!s) { tip.hidden = true; return; }
  tip.innerHTML = `<b>${esc(s.sku)}</b> · ${esc(s.name)}<br>${s.available} available · ${s.reserved} reserved · ${s.sold} sold<br>
    ${s.nodes} node(s) · ${money(s.price_minor)}${s.buckets > 1 ? ` · ${s.buckets} buckets` : ""}`;
  tip.hidden = false;
  tip.style.left = `${e.clientX + 14}px`;
  tip.style.top = `${e.clientY + 14}px`;
});
$("stock-rows").addEventListener("mouseleave", () => { tip.hidden = true; });

refresh();
setInterval(refresh, 2000);
