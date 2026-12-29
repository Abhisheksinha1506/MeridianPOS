"use strict";

// All server text is added with textContent, so it can never become markup.
// The session token lives in this variable only: a reload logs the user out.
let session = null;
let localization = null;
let paymentsByHand = false;  // Staff take card, UPI, and voucher payments elsewhere and enter the reference.
let expiredUser = "";  // Whose session ended by itself; that user gets the open order back.
let screen = "";
let refreshTimer = 0;

const APPROVER_ROLES = ["supervisor", "admin"];
const OPERATOR_ROLES = ["cashier", ...APPROVER_ROLES];
const KITCHEN_ROLES = [...OPERATOR_ROLES, "display"];
const TOUCH_ROLES = ["technician", "admin"];
const TENDERS = { cash: "Cash", card: "Card", upi: "UPI", meal_voucher: "Meal voucher" };
const CASH_OUT = ["safe_drop", "pickup", "paid_out"];  // These need a supervisor.
const MOVEMENTS = {
  float_in: "Float in", paid_in: "Paid in", safe_drop: "Safe drop", pickup: "Pickup", paid_out: "Paid out",
};
// Options for one device, for example /?kiosk=1&beep=1&screen=kitchen
const OPTIONS = new URLSearchParams(location.search);
const BEEP = { hertz: 800, seconds: 0.1, volume: 0.2 };
const MAX_PRESS_MS = 5000;
const FULLSCREEN_WAIT_MS = 3000;
const BUMP_LABELS = { queued: "Start", preparing: "Ready", ready: "Served" };

const byId = (id) => document.getElementById(id);
const isApprover = () => APPROVER_ROLES.includes(session.role);
const locProfile = () => (localization && localization.profile) || {
  code: "IN",
  name: "India",
  currency_code: "INR",
  currency_symbol: "₹",
  tax_system: "split_gst",
  tax_name: "GST",
  tax_components: ["CGST", "SGST"],
  fy_start_month: 4,
  default_language: "en-IN",
  tenders: ["cash", "card", "upi", "meal_voucher"],
};
const storeFields = () => (localization && localization.fields) || {};
const activeTenders = () => Object.fromEntries(
  Object.entries(TENDERS).filter(([key]) => locProfile().tenders.includes(key)
    && !(key === "upi" && paymentsByHand && !storeFields().upi_id))
);

// --- helpers -----------------------------------------------------------------

function h(tag, props, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(props || {})) {
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (name in element && name !== "list") element[name] = value;
    else element.setAttribute(name, value);
  }
  element.append(...children.flat(Infinity).filter((child) => child !== null && child !== undefined));
  return element;
}

function rupees(paise) {
  const { currency_symbol, default_language } = locProfile();
  const digits = String(Math.abs(paise)).padStart(3, "0");
  return `${paise < 0 ? "-" : ""}${currency_symbol}${Number(digits.slice(0, -2)).toLocaleString(default_language)}.${digits.slice(-2)}`;
}

function paise(text) {
  const match = /^(\d{1,8})(?:\.(\d{1,2}))?$/.exec(text.trim());
  if (!match) throw new Error("Enter an amount such as 120 or 120.50.");
  return Number(match[1]) * 100 + Number((match[2] || "").padEnd(2, "0"));
}

function plain(paiseAmount) {
  return `${Math.floor(paiseAmount / 100)}.${String(paiseAmount % 100).padStart(2, "0")}`;
}

function newKey() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function notify(text, isError = false) {
  const box = byId("notice");
  box.textContent = text;
  box.className = isError ? "error" : "";
  box.hidden = !text;
}

async function api(path, body) {
  const options = { headers: {} };
  if (session) options.headers.Authorization = `Bearer ${session.token}`;
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw Object.assign(new Error("No connection to the till server. Try again."), { offline: true });
  }
  const data = await response.json();
  if (response.ok) return data;
  if (response.status === 401 && session) {
    const ended = "Your session ended. Log in again.";
    expiredUser = session.username;
    logout(ended);
    throw Object.assign(new Error(ended), { expired: true });
  }
  throw Object.assign(new Error(data.error), { held: data.payment_held === true });
}

// Run an action from a button or form: block a second press and show any error.
async function run(control, action, errorBox) {
  if (control.disabled) return;
  control.disabled = true;
  if (errorBox) errorBox.textContent = "";
  try {
    await action();
  } catch (error) {
    if (errorBox && errorBox.isConnected) errorBox.textContent = error.message;
    else notify(error.message, true);
  } finally {
    control.disabled = false;
  }
}

function button(label, action, className = "") {
  return h("button", { type: "button", className, onclick: (event) => run(event.currentTarget, action) }, label);
}

function field(label, input) {
  return h("label", {}, h("span", {}, label), input);
}

function select(options, props = {}) {
  return h("select", props, Object.entries(options).map(([value, label]) => h("option", { value }, label)));
}

function moneyInput(value = "") {
  return h("input", { type: "text", inputMode: "decimal", autocomplete: "off", value, required: true });
}

function form(submitLabel, fields, action) {
  const error = h("p", { className: "error", role: "alert" });
  const submit = h("button", { type: "submit", className: "primary" }, submitLabel);
  return h("form", {
    onsubmit: (event) => { event.preventDefault(); run(submit, action, error); },
  }, fields, error, h("div", { className: "actions" }, submit));
}

function openDialog(title, ...content) {
  const dialog = byId("dialog");
  dialog.replaceChildren(
    h("div", { className: "dialog-head" },
      h("h2", { id: "dialog-title" }, title),
      h("button", { type: "button", "aria-label": "Close", onclick: closeDialog }, "✕")),
    ...content.flat(Infinity));
  dialog.setAttribute("aria-labelledby", "dialog-title");
  if (!dialog.open) dialog.showModal();
  // Start in the first field. Otherwise the browser picks the close button, and Enter closes the dialog.
  const first = dialog.querySelector("input, select");
  if (first) first.focus();
}

function closeDialog() {
  byId("dialog").close();
}

function table(headings, rows, emptyText) {
  if (!rows.length) return h("p", { className: "muted" }, emptyText);
  return h("div", { className: "scroll" }, h("table", {},
    h("thead", {}, h("tr", {}, headings.map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((cell) => h("td", {}, cell)))))));
}

// Supervisor login fields for cashiers. value() returns null when no approval is needed.
function approval() {
  if (isApprover()) return { fields: [], value: () => null };
  const username = h("input", { type: "text", autocomplete: "off", required: true });
  const password = h("input", { type: "password", autocomplete: "off", required: true });
  return {
    fields: [h("fieldset", {}, h("legend", {}, "Supervisor approval"),
      field("Supervisor", username), field("Password", password))],
    value: () => ({ username: username.value, password: password.value }),
  };
}

// Draw a QR code from rows of "1" and "0", with the light border that scanners need.
function qrCode(rows, label) {
  const border = 4;
  const size = rows.length + 2 * border;
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  svg.setAttribute("viewBox", `0 0 ${size} ${size}`);
  svg.setAttribute("class", "qr");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label);
  const path = document.createElementNS(namespace, "path");
  path.setAttribute("d", rows.flatMap((row, y) => Array.from(row, (module, x) =>
    (module === "1" ? `M${x + border} ${y + border}h1v1h-1z` : ""))).join(""));
  svg.append(path);
  return svg;
}

// --- kiosk and touch ---------------------------------------------------------

const pressed = new Set();

function watchPresses() {
  document.addEventListener("pointerdown", (event) => pressed.add(event.pointerId), true);
  // The click follows the release, so wait a moment before the screen may change.
  const release = (event) => setTimeout(() => pressed.delete(event.pointerId), 100);
  document.addEventListener("pointerup", release, true);
  document.addEventListener("pointercancel", release, true);
}

// Wait until no finger is down, so that a redraw cannot remove the button under it.
async function untilReleased() {
  const limit = Date.now() + MAX_PRESS_MS;
  while (pressed.size && Date.now() < limit) await new Promise((resolve) => setTimeout(resolve, 50));
}

function enableBeep() {
  let audio = null;
  // Browsers allow sound only after a first complete tap, so that tap is silent.
  document.addEventListener("pointerup", () => {
    audio = audio || new AudioContext();
    if (audio.state === "suspended") audio.resume().catch(() => {});
  }, true);
  document.addEventListener("pointerdown", () => {
    if (!audio || audio.state !== "running") return;
    const tone = new OscillatorNode(audio, { frequency: BEEP.hertz });
    tone.connect(new GainNode(audio, { gain: BEEP.volume })).connect(audio.destination);
    tone.start();
    tone.stop(audio.currentTime + BEEP.seconds);
  }, true);
}

// --- session -----------------------------------------------------------------

function showLogin() {
  const username = h("input", { type: "text", autocomplete: "username", autocapitalize: "none", required: true });
  const password = h("input", { type: "password", autocomplete: "current-password", required: true });
  byId("main").replaceChildren(h("section", { className: "login" },
    h("h1", {}, "Log in to the till"),
    form("Log in", [field("User name", username), field("Password", password)], async () => {
      session = await api("/api/login", { username: username.value, password: password.value });
      notify("");
      // A payment with an unknown result must be repeated with its own key, whoever logs in.
      if (!ticket || !(ticket.sent || expiredUser === session.username)) resetTicket();
      expiredUser = "";
      start();
    })));
  username.focus();
}

function logout(message = "") {
  session = null;
  clearInterval(refreshTimer);
  byId("bar").hidden = true;
  byId("simulated").hidden = true;
  if (byId("dialog").open) closeDialog();
  showLogin();
  notify(message, Boolean(message));
}

const SCREENS = {
  till: { label: "Till", roles: OPERATOR_ROLES, show: showTill },
  kitchen: { label: "Kitchen", roles: KITCHEN_ROLES, show: () => showKitchen("KVS"), refreshMs: 4000 },
  board: { label: "Ready board", roles: null, show: () => showKitchen("ORB"), refreshMs: 4000 },
  manager: { label: "Manager", roles: APPROVER_ROLES, show: showManager },
  touch: { label: "Touch", roles: TOUCH_ROLES, show: showTouch },
};

async function start() {
  byId("bar").hidden = false;
  byId("who").textContent = `${session.username} (${session.role})`;
  try {
    const me = await api("/api/me");
    if (me.localization) localization = me.localization;
    paymentsByHand = me.payment_mode === "manual";
    byId("simulated").hidden = !me.payments_simulated;
  } catch { /* fallback to default profile */ }
  const allowed = Object.keys(SCREENS).filter((name) => !SCREENS[name].roles || SCREENS[name].roles.includes(session.role));
  byId("tabs").replaceChildren(...allowed.map((name) =>
    h("button", { type: "button", id: `tab-${name}`, onclick: () => go(name) }, SCREENS[name].label)));
  const wanted = OPTIONS.get("screen");
  go(allowed.includes(wanted) ? wanted : allowed[0]);
}

async function go(name) {
  clearInterval(refreshTimer);
  screen = name;
  notify("");
  for (const tab of byId("tabs").children) {
    if (tab.id === `tab-${name}`) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  byId("main").replaceChildren(h("p", { className: "muted" }, "Loading…"));
  const { show, refreshMs } = SCREENS[name];
  const refresh = () => show().catch((error) => { if (session) notify(error.message, true); });
  await refresh();
  if (refreshMs && screen === name && session) refreshTimer = setInterval(refresh, refreshMs);
}

// Draw a screen only if the user has not moved on while its data was loading.
function draw(name, ...content) {
  if (session && screen === name) byId("main").replaceChildren(...content);
}

// --- till --------------------------------------------------------------------

let ticket;
let heldTickets = [];
let tillCatalog = [];
let scanBuffer = "";
let scanTimer = 0;

function saveTicketState() {
  try {
    sessionStorage.setItem("meridian_ticket", JSON.stringify(ticket));
    sessionStorage.setItem("meridian_held", JSON.stringify(heldTickets));
  } catch { /* ignore storage quota errors */ }
}

function restoreTicketState() {
  try {
    const saved = sessionStorage.getItem("meridian_ticket");
    if (saved) ticket = JSON.parse(saved);
    const held = sessionStorage.getItem("meridian_held");
    if (held) heldTickets = JSON.parse(held);
  } catch { /* ignore corrupt storage */ }
}

function resetTicket() {
  // sent holds the exact payment request while its result is unknown; it blocks changes to the ticket.
  ticket = { lines: [], discount: null, key: newKey(), priced: null, sent: null };
  saveTicketState();
}

function holdTicket() {
  assertEditable();
  if (!ticket.lines.length) throw new Error("Cart is empty.");
  heldTickets.push(ticket);
  resetTicket();
}

function recallTicket(index) {
  assertEditable();
  if (ticket.lines.length) heldTickets.push(ticket);
  ticket = heldTickets.splice(index, 1)[0];
  saveTicketState();
}

restoreTicketState();

document.addEventListener("keydown", (event) => {
  if (!session || screen !== "till" || byId("dialog").open) return;
  const tag = (event.target && event.target.tagName) || "";
  if (event.key === "F2") {
    event.preventDefault();
    const box = byId("sku-search");
    if (box) { box.focus(); box.select(); }
    return;
  }
  if (event.key === "F4") {
    event.preventDefault();
    if (ticket.lines.length && !ticket.sent) showDiscount();
    return;
  }
  if (event.key === "F8") {
    event.preventDefault();
    if (ticket.lines.length && !ticket.sent) { holdTicket(); refreshTicket(); }
    return;
  }
  if (event.key === "F9" || (event.ctrlKey && event.key === "Enter")) {
    event.preventDefault();
    if (ticket && ticket.priced) { if (ticket.sent) sendPayment(); else showPayment(); }
    return;
  }
  // Global HID keyboard-wedge barcode scanner listener when focus is not in an input field.
  if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA") return;
  if (event.key === "Enter" && scanBuffer.length >= 2) {
    const code = scanBuffer.trim().toUpperCase();
    scanBuffer = "";
    clearTimeout(scanTimer);
    const match = tillCatalog.find((p) => p.sku.toUpperCase() === code);
    if (match) pick(match);
    else notify(`Unknown barcode/SKU: ${code}`, true);
    return;
  }
  if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
    scanBuffer += event.key;
    clearTimeout(scanTimer);
    scanTimer = setTimeout(() => { scanBuffer = ""; }, 120);
  }
});

async function showTill() {
  const { shift, business_date: businessDate } = await api("/api/shift");
  if (!shift) {
    showOpenShift(businessDate);
    return;
  }
  const { products } = await api("/api/catalog");
  tillCatalog = products;
  const grid = h("section", { className: "products", "aria-label": "Products" });
  const renderProducts = (query = "") => {
    const q = query.trim().toLowerCase();
    const list = q ? products.filter((p) => p.name.toLowerCase().includes(q) || p.sku.toLowerCase().includes(q)) : products;
    grid.replaceChildren(...(list.length ? list.map(productButton) : [h("p", { className: "muted" }, "No matching products.")]));
  };
  const search = h("input", {
    id: "sku-search", type: "search", placeholder: "Search SKU / name or scan (F2)…", autocomplete: "off",
    oninput: (e) => renderProducts(e.target.value),
    onkeydown: (e) => {
      if (e.key === "Enter") {
        const q = e.target.value.trim().toUpperCase();
        const exact = products.find((p) => p.sku.toUpperCase() === q);
        if (exact) { e.preventDefault(); e.target.value = ""; renderProducts(""); pick(exact); }
      }
    },
  });
  renderProducts();
  draw("till",
    h("div", { className: "toolbar" },
      h("span", {}, `Shift open: ${shift.operator}, ${shift.business_date}`),
      search,
      button("Return or void", showFindSale),
      button("Cash in or out", showCashMovement),
      button("Close shift", showCloseShift)),
    h("div", { className: "till" },
      grid,
      h("section", { id: "ticket", "aria-label": "Current order" })));
  await refreshTicket();
}

function showOpenShift(businessDate) {
  const date = h("input", { type: "date", value: businessDate, required: true });
  const float = moneyInput("0");
  draw("till", h("section", { className: "narrow" }, h("h1", {}, "Open a shift"),
    form("Open shift", [field("Business date", date), field(`Cash in drawer (${locProfile().currency_symbol})`, float)], async () => {
      await api("/api/shift/open", { business_date: date.value, opening_float_paise: paise(float.value) });
      await showTill();
    })));
}

function productButton(product) {
  return h("button", { type: "button", className: "product", onclick: (event) => run(event.currentTarget, () => pick(product)) },
    h("span", {}, product.name), h("small", {}, `${rupees(product.unit_price_paise)} ${product.tax_inclusive ? "incl." : "+"} ${locProfile().tax_name}`));
}

async function pick(product) {
  if (!product.modifiers.length) {
    await addLine(product, []);
    return;
  }
  const boxes = product.modifiers.map((modifier) => ({ modifier, box: h("input", { type: "checkbox" }) }));
  openDialog(product.name, form("Add to order", boxes.map(({ modifier, box }) =>
    h("label", { className: "check" }, box, `${modifier.name} (${rupees(modifier.price_delta_paise)})`)), async () => {
    await addLine(product, boxes.filter(({ box }) => box.checked).map(({ modifier }) => modifier.modifier_id));
    closeDialog();
  }));
}

async function addLine(product, modifiers) {
  assertEditable();
  const same = ticket.lines.find((line) => line.sku === product.sku && line.modifiers.join() === modifiers.join());
  if (same) same.quantity += 1;
  else ticket.lines.push({ sku: product.sku, modifiers, quantity: 1 });
  saveTicketState();
  await refreshTicket();
}

function assertEditable() {
  if (ticket.sent) throw new Error("Finish the payment first: press Pay to check it again.");
}

async function changeQuantity(index, change) {
  assertEditable();
  ticket.lines[index].quantity += change;
  if (ticket.lines[index].quantity < 1) ticket.lines.splice(index, 1);
  if (!ticket.lines.length) ticket.discount = null;
  saveTicketState();
  await refreshTicket();
}

async function refreshTicket() {
  const current = ticket;
  if (current.lines.length) {
    const body = { lines: current.lines };
    if (current.discount) body.discount = current.discount;
    const priced = await api("/api/cart/price", body);
    if (current !== ticket) return;
    current.priced = priced;
  } else {
    current.priced = null;
  }
  const box = byId("ticket");
  if (!box) return;
  const { priced } = current;
  const heldBar = heldTickets.length
    ? h("div", { className: "actions" }, heldTickets.map((_, i) =>
      button(`Recall #${i + 1}`, async () => { recallTicket(i); await refreshTicket(); })))
    : "";  // replaceChildren would show null as text.
  if (!priced) {
    box.replaceChildren(h("h2", {}, "Order"), heldBar, h("p", { className: "muted" }, "Choose a product to start."));
    return;
  }
  box.replaceChildren(h("h2", {}, "Order"), heldBar,
    h("ul", {}, priced.lines.map((line, index) => h("li", {},
      h("div", {}, h("strong", {}, line.name),
        line.modifiers.map((modifier) => h("small", {}, modifier.name)),
        h("span", {}, rupees(line.total_paise))),
      h("div", { className: "stepper" },
        h("button", { type: "button", "aria-label": `Remove one ${line.name}`, onclick: (e) => run(e.currentTarget, () => changeQuantity(index, -1)) }, "−"),
        h("span", {}, String(line.qty)),
        h("button", { type: "button", "aria-label": `Add one ${line.name}`, onclick: (e) => run(e.currentTarget, () => changeQuantity(index, 1)) }, "+"))))),
    h("dl", {},
      priced.discount_paise ? [h("dt", {}, "Discount"), h("dd", {}, rupees(-priced.discount_paise))] : null,
      h("dt", {}, `Before ${locProfile().tax_name}`), h("dd", {}, rupees(priced.subtotal_paise)),
      h("dt", {}, locProfile().tax_name), h("dd", {}, rupees(priced.tax_paise)),
      priced.round_off_paise ? [h("dt", {}, "Round off"), h("dd", {}, rupees(priced.round_off_paise))] : null,
      h("dt", { className: "total" }, "Total"), h("dd", { className: "total" }, rupees(priced.total_paise))),
    h("div", { className: "actions" },
      button("Clear", async () => { assertEditable(); resetTicket(); await refreshTicket(); }),
      button("Hold (F8)", async () => { holdTicket(); await refreshTicket(); }),
      button("Discount (F4)", async () => { assertEditable(); showDiscount(); }),
      button(`Pay ${rupees(priced.total_paise)} (F9)`, async () => { if (ticket.sent) await sendPayment(); else showPayment(); }, "primary")));
}

function showDiscount() {
  const kind = select({ percent: "Percent", amount: `Amount (${locProfile().currency_symbol})` });
  const value = moneyInput();
  openDialog("Order discount", form("Apply", [field("Type", kind), field("Value", value)], async () => {
    const number = paise(value.value); // For a percentage, two decimals are basis points.
    if (number === 0) ticket.discount = null;
    else ticket.discount = kind.value === "percent" ? { percent_bps: number } : { paise: number };
    try {
      await refreshTicket();
    } catch (error) {
      ticket.discount = null;
      throw error;
    }
    closeDialog();
  }), h("p", { className: "muted" }, "Enter 0 to remove the discount. A supervisor approves it at payment."));
}

function showPayment() {
  const total = ticket.priced.total_paise;
  const rows = h("div", {});
  const inputs = [];
  const addRow = (type, amount) => {
    const row = tenderRow(type, amount);
    inputs.push(row);
    rows.append(row.element);
  };
  addRow("cash", plain(total));
  const approver = ticket.priced.discount_paise ? approval() : { fields: [], value: () => null };
  const add = h("button", { type: "button", onclick: () => addRow("card", "0") }, "Split payment");
  openDialog(`Pay ${rupees(total)}`, form("Take payment", [rows, add, ...approver.fields], async () => {
    if (ticket.sent) { // The result of the first try is unknown, so repeat exactly that request.
      await sendPayment();
      return;
    }
    const body = {
      lines: ticket.lines,
      tenders: inputs.map((row) => row.tender()).filter((tender) => tender.amount_paise > 0),
      expected_total_paise: total,
      idempotency_key: ticket.key,
    };
    if (ticket.discount) body.discount = ticket.discount;
    const approvedBy = approver.value();
    if (approvedBy) body.approver = approvedBy;
    ticket.sent = body;
    await sendPayment();
  }));
}

// One payment of a sale. Without a payment terminal, staff take it elsewhere and enter its reference.
function tenderRow(type, amount) {
  const kind = select(activeTenders(), { "aria-label": "Payment type" });
  kind.value = type;
  const value = moneyInput(amount);
  value.setAttribute("aria-label", `Amount in ${locProfile().currency_code}`);
  const reference = h("input", {
    type: "text", autocomplete: "off", autocapitalize: "characters", maxLength: 35, minLength: 4, required: true,
  });
  const details = h("div", { className: "by-hand" });
  const lock = (locked) => { kind.disabled = locked; value.disabled = locked; };

  const render = (qr) => {
    lock(Boolean(qr));  // The customer pays the amount in the code, so it must not change any more.
    details.replaceChildren();
    if (!paymentsByHand || kind.value === "cash") return;
    if (kind.value !== "upi") {
      details.append(h("p", { className: "muted" }, "Take this payment on your own device first."),
        field("Approval code or reference (never the card number)", reference));
      return;
    }
    if (!qr) {
      details.append(button("Show UPI QR code", async () => {
        render(await api("/api/payments/upi-qr", { amount_paise: paise(value.value), idempotency_key: ticket.key }));
        reference.focus();
      }));
      return;
    }
    details.append(qrCode(qr.rows, `UPI QR code for ${value.value} to ${qr.upi_id}`),
      h("p", {}, `${rupees(paise(value.value))} to ${qr.upi_id}. Check on your phone or bank app that the money arrived.`),
      field("UPI reference (UTR)", reference),
      button("Change payment", async () => { reference.value = ""; render(null); }));
  };
  kind.addEventListener("change", () => { reference.value = ""; render(null); });
  render(null);

  return {
    element: h("div", { className: "tender-row" }, h("div", { className: "tender" }, kind, value), details),
    tender: () => {
      const tender = { type: kind.value, amount_paise: paise(value.value) };
      if (paymentsByHand && tender.type !== "cash" && tender.amount_paise > 0) {
        if (!reference.isConnected) throw new Error("Show the UPI QR code and take the payment first.");
        tender.reference = reference.value;
      }
      return tender;
    },
  };
}

async function sendPayment() {
  let receipt;
  try {
    receipt = await api("/api/sales", ticket.sent);
  } catch (error) {
    // Any other answer means that nothing was sold, unless the customer has paid already.
    // An ended session says nothing about an earlier try.
    if (!error.offline && !error.expired && !error.held) ticket.sent = null;
    throw error;
  }
  resetTicket();
  await refreshTicket();
  const warnings = [];
  if (receipt.device_warning) warnings.push(`The sale is saved, but ${receipt.device_warning}.`);
  if (receipt.low_stock.length) warnings.push(`Low stock: ${receipt.low_stock.join(", ")}`);
  showDocument(`Change ${rupees(receipt.change_paise)}`, receipt.receipt_text, warnings);
}

function showDocument(title, text, warnings) {
  openDialog(title, warnings.map((warning) => h("p", { className: "error" }, warning)), h("pre", {}, text),
    h("div", { className: "actions" }, h("button", { type: "button", className: "primary", onclick: closeDialog }, "Done")));
}

async function showFindSale() {
  const { returns: waiting } = await api("/api/returns/pending");
  const invoice = h("input", { type: "text", autocomplete: "off", placeholder: "FY26-27/000001", required: true });
  openDialog("Return or void", form("Find sale", [field("Invoice number", invoice)], async () => {
    showReturn(await api(`/api/sales?invoice=${encodeURIComponent(invoice.value.trim())}`));
  }), waiting.length ? [h("h3", {}, "Waiting for a refund"), h("div", { className: "actions" }, waiting.map((item) =>
    button(`${item.invoice_no}, ${rupees(item.total_paise)}`, async () => showRefunds(item))))] : []);
}

// The money goes back outside this app, so staff confirm each refund before the credit note is issued.
function showRefunds(pending) {
  const inputs = pending.refunds_due.map((due) => ({
    due, input: h("input", { type: "text", autocomplete: "off", maxLength: 35, minLength: 4, required: true }),
  }));
  openDialog(`Refund ${rupees(pending.total_paise)}`,
    h("p", {}, "Make each refund on your own device, then enter its reference. The credit note prints after that."),
    form("Refunds are done", inputs.map(({ due, input }) =>
      field(`${TENDERS[due.tender_type]} ${rupees(due.amount_paise)}, paid with ${due.paid_reference}`, input)), async () => {
      showCreditNote(await api("/api/returns/confirm", {
        return_id: pending.return_id,
        references: Object.fromEntries(inputs.map(({ due, input }) => [due.refund_id, input.value])),
      }));
    }),
    h("div", { className: "actions" }, h("button", { type: "button", onclick: () => showCancelReturn(pending) }, "Cancel this return")));
}

function showCancelReturn(pending) {
  const approver = approval();
  openDialog("Cancel this return", h("p", {}, "Only if no money was given back yet. The sale stays as it was."),
    form("Cancel return", approver.fields, async () => {
      const body = { return_id: pending.return_id };
      const approvedBy = approver.value();
      if (approvedBy) body.approver = approvedBy;
      await api("/api/returns/cancel", body);
      closeDialog();
      notify("The return was cancelled.");
    }));
}

function showCreditNote(note) {
  showDocument(`Give back ${rupees(note.cash_refund_paise)} in cash`, note.receipt_text,
    note.device_warning ? [`The credit note is saved, but ${note.device_warning}.`] : []);
}

function showReturn(sale) {
  const inputs = sale.lines.filter((line) => line.returnable > 0).map((line) => ({
    line, input: h("input", { type: "number", min: 0, max: line.returnable, step: 1, value: "0" }),
  }));
  if (!inputs.length) {
    openDialog(sale.invoice_no, h("p", {}, "Every item of this sale was already returned."));
    return;
  }
  const key = newKey();
  const reason = h("input", { type: "text", autocomplete: "off", maxLength: 200, required: true });
  const whole = h("input", { type: "checkbox" });
  whole.addEventListener("change", () => inputs.forEach(({ input }) => { input.disabled = whole.checked; }));
  const approver = approval();
  openDialog(`${sale.invoice_no}, ${rupees(sale.total_paise)}`, form("Refund", [
    h("label", { className: "check" }, whole, "Void the whole sale (today's sales only)"),
    inputs.map(({ line, input }) => field(`${[line.name, ...line.modifiers].join(", ")}: up to ${line.returnable}`, input)),
    field("Reason", reason), ...approver.fields], async () => {
    const body = { invoice_no: sale.invoice_no, reason: reason.value, idempotency_key: key };
    const approvedBy = approver.value();
    if (approvedBy) body.approver = approvedBy;
    if (!whole.checked) {
      body.quantities = Object.fromEntries(inputs.filter(({ input }) => Number(input.value) > 0)
        .map(({ line, input }) => [line.line_id, Number(input.value)]));
    }
    const note = await api(whole.checked ? "/api/voids" : "/api/returns", body);
    if (note.refunds_due.length) showRefunds(note);
    else showCreditNote(note);
  }));
}

async function showCashMovement() {
  const key = newKey();
  const kind = select(MOVEMENTS);
  const amount = moneyInput();
  const reason = h("input", { type: "text", autocomplete: "off", maxLength: 200, required: true });
  const approver = approval();
  const showApproval = () => approver.fields.forEach((fieldset) => {
    fieldset.hidden = !CASH_OUT.includes(kind.value);
    fieldset.disabled = fieldset.hidden;
  });
  kind.addEventListener("change", showApproval);
  showApproval();
  openDialog("Cash in or out", form("Record", [field("Type", kind), field(`Amount (${locProfile().currency_symbol})`, amount),
    field("Reason", reason), ...approver.fields],
    async () => {
      const body = { type: kind.value, amount_paise: paise(amount.value), reason: reason.value, idempotency_key: key };
      const approvedBy = CASH_OUT.includes(kind.value) ? approver.value() : null;
      if (approvedBy) body.approver = approvedBy;
      await api("/api/cash", body);
      closeDialog();
      notify(`${MOVEMENTS[kind.value]} of ${rupees(paise(amount.value))} recorded.`);
    }));
}

async function showCloseShift() {
  if (ticket.lines.length) throw new Error("Finish or clear the current order first.");
  const counted = moneyInput();
  openDialog("Close shift", h("p", {}, "Count all cash in the drawer. The expected amount shows after you confirm."),
    form("Close shift", [field(`Counted cash (${locProfile().currency_symbol})`, counted)], async () => {
      const report = await api("/api/shift/close", { counted_cash_paise: paise(counted.value) });
      openDialog("Shift closed", table(["", "Amount"], [
        [`Sales (${report.sale_count})`, rupees(report.sales_paise)],
        ["Returns and voids", rupees(report.returns_paise)],
        ["Expected cash", rupees(report.expected_cash_paise)],
        ["Counted cash", rupees(report.counted_cash_paise)],
        ["Difference", rupees(report.variance_paise)]], ""));
      await showTill();
    }));
}

// --- kitchen -----------------------------------------------------------------

let kitchenRequest = 0;

async function showKitchen(kind) {
  const name = kind === "KVS" ? "kitchen" : "board";
  const request = ++kitchenRequest;
  const { orders } = await api(`/api/kitchen?screen=${kind}`);
  await untilReleased();
  if (request !== kitchenRequest) return;  // A newer answer is already on its way.
  if (kind === "ORB") {
    const column = (title, status) => h("section", { className: status }, h("h2", {}, title),
      orders.filter((order) => order.status === status).map((order) => h("p", {}, order.order_no)));
    draw(name, h("h1", { className: "visually-hidden" }, "Ready board"),
      h("div", { className: "board" }, column("Preparing", "preparing"), column("Ready", "ready")));
    return;
  }
  const focused = document.activeElement && document.activeElement.dataset.order;
  draw(name, h("h1", { className: "visually-hidden" }, "Kitchen orders"), orders.length
    ? h("div", { className: "orders" }, orders.map(orderCard)) : h("p", { className: "muted" }, "No open orders."));
  const again = focused && document.querySelector(`[data-order="${CSS.escape(focused)}"]`);
  if (again) again.focus();
}

function orderCard(order) {
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(order.created_at)) / 60000));
  const bump = button(BUMP_LABELS[order.status], async () => {
    await api("/api/workflows/execute", {
      workflow: "BumpOrder", params: { order_id: order.order_id, from_status: order.status },
    });
    await showKitchen("KVS");
  }, "primary");
  bump.dataset.order = order.order_id;
  bump.setAttribute("aria-label", `Order ${order.order_no}: ${BUMP_LABELS[order.status]}`);
  return h("article", { className: `order ${order.status}` },
    h("h2", {}, order.order_no, h("small", {}, `${order.status}, ${minutes} min`)),
    h("ul", {}, order.items.map((item) => h("li", {}, `${item.quantity} × ${item.name}`,
      item.modifiers.map((modifier) => h("small", {}, modifier))))),
    bump);
}

// --- manager -----------------------------------------------------------------

async function workflow(name, params = {}) {
  return api("/api/workflows/execute", { workflow: name, params });
}

async function showManager() {
  const calls = [api("/api/me"), workflow("GetNodeStatusList"), api("/api/stock")];
  if (session.role === "admin") calls.push(api("/api/localization"));
  const [me, status, stock, locData] = await Promise.all(calls);
  if (me.localization) localization = me.localization;
  const date = h("input", { type: "date", value: me.business_date, required: true });
  const report = h("div", { "aria-live": "polite" });
  const audit = h("div", {});
  const level = select({ "": "All levels", INFO: "Info", WARNING: "Warning", ERROR: "Error" }, { "aria-label": "Audit level" });
  const loadAudit = async () => {
    const { logs } = await workflow("FilterAuditLogs", level.value ? { level: level.value } : {});
    audit.replaceChildren(table(["Time", "User", "Action", "Level", "Detail"],
      logs.map((log) => [new Date(log.created_at).toLocaleString(), log.actor, log.action, log.level, log.detail]),
      "No events."));
  };
  level.addEventListener("change", () => loadAudit().catch((error) => notify(error.message, true)));

  draw("manager",
    h("h1", {}, `Business date ${me.business_date}`),
    h("section", { className: "panel" }, h("h2", {}, "Reports and business day"),
      h("div", { className: "toolbar" },
        field("Date", date),
        button("X-report (open shift)", async () => showXReport(report, await api("/api/reports/x"))),
        button("Z-report", async () => showZReport(report, await api(`/api/reports/z?date=${encodeURIComponent(date.value)}`))),
        button("Set business date", async () => {
          await workflow("OpenBusinessDay", { business_date: date.value });
          await showManager();
        }),
        button("Close business day", async () => confirmCloseDay(date.value, report)),
        button("Switch automatic date", async () => {
          const result = await workflow("ToggleAutoBusinessDay");
          notify(`Automatic business date is ${result.auto_business_day ? "on" : "off"}.`);
        })), report),
    h("section", { className: "panel" }, h("h2", {}, "Terminals"),
      table(["Terminal", "Role", "Address", "Status", "Last seen"], status.nodes.map((node) => [
        node.terminal_id, node.role, node.ip_address, h("span", { className: `state ${node.status === "online" ? "online" : "offline"}` }, node.status),
        new Date(node.last_heartbeat).toLocaleString()]), "No terminals.")),
    h("section", { className: "panel" }, h("h2", {}, "Stock"),
      table(["Product", "On hand", ""], stock.items.map((item) => [item.name, String(item.on_hand), item.low ? "Low" : ""]),
        "No product is tracked."),
      button("Adjust stock", showStockAdjust)),
    locData ? countrySetupPanel(locData) : null,
    h("section", { className: "panel" }, h("h2", {}, "Audit log"), level, audit));
  await loadAudit();
}

function countrySetupPanel(locData) {
  const countries = locData.countries || {};
  const countrySelect = select(
    Object.fromEntries(Object.entries(countries).map(([code, p]) => [code, `${p.name} (${p.currency_code}, ${p.tax_name})`])),
    { "aria-label": "Country" }
  );
  countrySelect.value = locData.country;
  const summary = h("p", { className: "muted" });
  const dynamicFields = h("div", {});
  let fieldInputs = {};

  const renderFields = () => {
    const profile = countries[countrySelect.value];
    if (!profile) return;
    const fyLabel = profile.fy_start_month === 1 ? "Jan–Dec" : "Apr–Mar";
    summary.textContent = `Currency: ${profile.currency_code} (${profile.currency_symbol}) · Tax: ${profile.tax_components.join(" + ")} · FY: ${fyLabel} · Tenders: ${profile.tenders.map((t) => TENDERS[t] || t).join(", ")}`;
    fieldInputs = {};
    const currentValues = countrySelect.value === locData.country ? (locData.fields || {}) : {};
    dynamicFields.replaceChildren(...profile.fields.map((spec) => {
      const input = spec.choices.length ? select(Object.fromEntries(spec.choices)) : h("input", {
        type: "text",
        placeholder: spec.placeholder || "",
        maxLength: spec.max_length || 120,
        required: Boolean(spec.required),
        autocomplete: "off",
      });
      input.value = currentValues[spec.key] || "";
      fieldInputs[spec.key] = input;
      return field(`${spec.label}${spec.required ? " *" : ""}`, input);
    }));
  };

  countrySelect.addEventListener("change", renderFields);
  renderFields();

  return h("section", { className: "panel" },
    h("h2", {}, "Store & Country Setup"),
    form("Save country settings", [field("Country", countrySelect), summary, dynamicFields], async () => {
      const fields = Object.fromEntries(Object.entries(fieldInputs).map(([k, input]) => [k, input.value.trim()]));
      const res = await api("/api/localization", { country: countrySelect.value, fields });
      localization = res.localization;
      notify(`Store configured for ${localization.profile.name} (${localization.profile.currency_code}).`);
      await showManager();
    }));
}

function confirmCloseDay(businessDate, target) {
  openDialog("Close business day", h("p", {},
    `This issues the Z-report for ${businessDate}. No more shifts or sales are possible for that date.`),
  form("Issue Z-report", [], async () => {
    const result = await workflow("CloseBusinessDay", { business_date: businessDate });
    closeDialog();
    showZReport(target, result.report);
  }));
}

async function showStockAdjust() {
  const { products } = await api("/api/catalog");
  const single = products.filter((product) => !product.components.length);
  const sku = select(Object.fromEntries(single.map((product) => [product.sku, product.name])));
  const change = h("input", { type: "number", step: 1, required: true });
  const reason = h("input", { type: "text", autocomplete: "off", maxLength: 200, required: true });
  openDialog("Adjust stock", form("Save", [field("Product", sku), field("Change (for example 10 or -2)", change), field("Reason", reason)],
    async () => {
      await api("/api/stock/adjust", { sku: sku.value, change: Number(change.value), reason: reason.value });
      closeDialog();
      await showManager();
    }));
}

function roundOffRow(amount) {
  return amount ? [["Round off in net", rupees(amount)]] : [];
}

function showXReport(target, report) {
  target.replaceChildren(h("h3", {}, `X-report, ${report.business_date}`), table(["", "Amount"], [
    [`Sales (${report.sales.count})`, rupees(report.sales.total_paise)],
    ["Returns and voids", rupees(report.returns.total_paise)],
    ["Net", rupees(report.net.total_paise)],
    ...roundOffRow(report.sales.round_off_paise - report.returns.round_off_paise),
    [`${locProfile().tax_name} in net`, rupees(report.net.tax_paise)],
    ...Object.entries(report.tenders).map(([kind, amounts]) => [TENDERS[kind], rupees(amounts.net_paise)]),
    ["Expected cash", rupees(report.expected_cash_paise)]], ""));
}

function showZReport(target, report) {
  // Reports issued before returns were supported have no net values.
  const net = report.NetCents ?? report.GrossCents;
  target.replaceChildren(h("h3", {}, `Z-report, ${report.BusinessDate}`), table(["", "Amount"], [
    [`Sales (${report.ReceiptCount})`, rupees(report.GrossCents)],
    ["Returns and voids", rupees(report.ReturnCents ?? 0)],
    ["Net", rupees(net)],
    ...roundOffRow((report.RoundOffCents ?? 0) - (report.ReturnRoundOffCents ?? 0)),
    [`${locProfile().tax_name} in net`, rupees(report.NetTaxCents ?? report.TaxCents)],
    ...(report.Tenders || []).map((tender) => [TENDERS[tender.type], rupees(tender.net_cents)]),
    ["Total sales to date", rupees(report.CumulativeGrossCents)]], ""));
}

// --- touch calibration -------------------------------------------------------

function applyMatrix([a, b, c, d, e, f], [x, y]) {
  return [a * x + b * y + c, d * x + e * y + f];
}

async function showTouch() {
  const { targets } = await api("/api/touch/calibration");
  const device = h("input", { type: "text", autocomplete: "off", maxLength: 100, required: true });
  const result = h("div", { "aria-live": "polite" });
  draw("touch", h("section", { className: "panel" }, h("h1", {}, "Touch calibration"),
    h("p", {}, "Use this on the touch screen that needs it. PCAP panels usually need only the display mapping of the device profile."),
    h("ol", {},
      h("li", {}, "On that machine, find the name with: xinput list --name-only"),
      h("li", {}, "Reset it with: meridian-pos touch-calibrate --device \"<name>\" --reset --apply-os"),
      h("li", {}, "Press Start and touch the three targets."),
      h("li", {}, "Run the command that this page then shows.")),
    form("Start", [field("Touch device name", device)], async () => {
      result.replaceChildren();
      const command = await calibrate(device.value.trim(), targets);
      if (command) {
        result.replaceChildren(h("h2", {}, "Run this command on the machine with the touch screen"), h("pre", {}, command),
          h("p", { className: "muted" }, "Nothing has changed yet. The command needs root."));
      }
    }), result));
}

// Show the targets in full screen. Returns the command, or null if the technician leaves full screen.
async function calibrate(device, targets) {
  const text = h("p", { role: "status" });
  const mark = h("span", { className: "target", "aria-hidden": "true" });
  const hit = h("span", { className: "hit", "aria-hidden": "true", hidden: true });
  const choices = h("div", { className: "actions", hidden: true });
  const overlay = h("section", { className: "calibration", "aria-label": "Touch calibration" }, text, mark, hit, choices);
  document.body.append(overlay);
  const place = (element, [x, y]) => {
    element.style.left = `${x * 100}%`;
    element.style.top = `${y * 100}%`;
  };
  const closed = new Promise((resolve) => overlay.addEventListener("fullscreenchange", () => {
    if (document.fullscreenElement !== overlay) resolve(null);
  }));
  // The position of the next touch as fractions of the screen, or null after leaving full screen.
  const touch = () => Promise.race([closed, new Promise((resolve) => overlay.addEventListener("pointerdown", (event) => {
    const box = overlay.getBoundingClientRect();
    resolve([(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height]);
  }, { once: true }))]);

  try {
    // Some browsers never answer the request, for example inside another page.
    await Promise.race([overlay.requestFullscreen(), new Promise((resolve, reject) => setTimeout(
      () => reject(new Error("This browser did not open full screen. Calibrate in a normal browser window.")), FULLSCREEN_WAIT_MS))]);
    for (;;) {
      const points = [];
      choices.hidden = hit.hidden = true;
      mark.hidden = false;
      for (const [index, target] of targets.entries()) {
        text.textContent = `Touch the center of target ${index + 1} of ${targets.length}. Press Esc to stop.`;
        place(mark, target);
        const point = await touch();
        if (!point) return null;
        points.push(point);
      }
      let matrix = null;
      let problem = "";
      try {
        ({ matrix } = await api("/api/touch/calibration", { device, points }));
      } catch (error) {
        if (!session) return null;
        problem = error.message;
      }
      if (matrix) {
        const test = [0.3, 0.65];
        text.textContent = "Test: touch the target once more.";
        place(mark, test);
        const point = await touch();
        if (!point) return null;
        const corrected = applyMatrix(matrix, point);
        place(hit, corrected);
        hit.hidden = false;
        const box = overlay.getBoundingClientRect();
        const distance = Math.hypot((corrected[0] - test[0]) * box.width, (corrected[1] - test[1]) * box.height);
        text.textContent = `The corrected touch is ${Math.round(distance)} pixels from the target.`;
      } else {
        text.textContent = problem;
        mark.hidden = true;
      }
      const accepted = await Promise.race([closed, choose(overlay, choices, matrix)]);
      if (accepted === null) return null;
      if (accepted) return (await api("/api/touch/calibration", { device, points, accept: true })).command;
    }
  } finally {
    if (document.fullscreenElement === overlay) await document.exitFullscreen();
    overlay.remove();
  }
}

// Wait for Accept (true) or Retry (false). A finger is corrected with the new matrix, because the panel is not yet.
function choose(overlay, choices, matrix) {
  return new Promise((resolve) => {
    const listeners = new AbortController();
    const finish = (value) => { listeners.abort(); resolve(value); };
    const retry = h("button", { type: "button", onclick: () => finish(false) }, "Retry");
    const accept = matrix && h("button", { type: "button", className: "primary", onclick: () => finish(true) }, "Accept");
    choices.replaceChildren(...[accept, retry].filter(Boolean));
    choices.hidden = false;
    if (!matrix) return;
    overlay.addEventListener("click", (event) => {
      if (event.pointerType !== "touch") return;
      event.preventDefault();
      event.stopPropagation();
      const box = overlay.getBoundingClientRect();
      const [x, y] = applyMatrix(matrix, [(event.clientX - box.left) / box.width, (event.clientY - box.top) / box.height]);
      const target = document.elementFromPoint(box.left + x * box.width, box.top + y * box.height);
      if (target === accept || target === retry) finish(target === accept);
    }, { capture: true, signal: listeners.signal });
  });
}

byId("logout").addEventListener("click", () => logout());
watchPresses();
if (OPTIONS.get("kiosk") === "1") document.documentElement.classList.add("kiosk");
if (OPTIONS.get("beep") === "1") enableBeep();
showLogin();
