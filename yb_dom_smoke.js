/* jsdom smoke test: drives the real selection page against the live server.
 *
 * Covers the same-name split UI end to end: member table -> split modal ->
 * pending faces / paused crops -> per-box assignment -> exact-cover preview.
 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("/tmp/jstest/node_modules/jsdom");

const BASE = "http://127.0.0.1:8124";

function makeCtx() {
  const noop = () => {};
  return new Proxy({}, {
    get(t, prop) {
      if (prop === "measureText") return () => ({ width: 42 });
      if (prop === "setLineDash" || prop === "drawImage" || prop === "fillRect"
          || prop === "strokeRect" || prop === "fillText") return noop;
      if (prop === "canvas") return { width: 100, height: 100 };
      return t[prop] ?? (typeof prop === "string" ? "" : undefined);
    },
    set(t, prop, value) { t[prop] = value; return true; },
  });
}

async function waitFor(fn, label, timeout = 6000) {
  const start = Date.now();
  for (;;) {
    try { if (fn()) return; } catch { /* not ready */ }
    if (Date.now() - start > timeout) throw new Error(`timeout waiting: ${label}`);
    await new Promise((r) => setTimeout(r, 60));
  }
}

(async () => {
  // deterministic starting state
  let view = await (await fetch(BASE + "/api/state")).json();
  const post = async (p, body) => {
    const r = await fetch(BASE + p, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-State-Token": view.token },
      body: JSON.stringify(body || {}),
    });
    view = await r.json();
    if (!r.ok) throw new Error(`${p} -> ${r.status} ${JSON.stringify(view)}`);
    return view;
  };
  await post("/api/reset");
  await post("/api/sample");

  const html = await (await fetch(BASE + "/")).text();
  const dom = new JSDOM(html, {
    url: BASE + "/", runScripts: "outside-only", pretendToBeVisual: true,
  });
  const { window } = dom;

  window.HTMLCanvasElement.prototype.getContext = () => makeCtx();
  window.Image = class {
    constructor() { this.dataset = {}; }
    set src(v) { setTimeout(() => this.onload?.(), 0); }
  };
  window.fetch = (u, opts) => fetch(BASE + u.replace(/^https?:\/\/[^/]+/, ""), opts);
  window.confirm = () => true;

  window.eval(fs.readFileSync(
    path.join("/workspace/yearbook_picker/app/static/app.js"), "utf8"));
  const doc = window.document;

  const results = [];
  const check = (name, cond) => {
    results.push([name, !!cond]);
    if (!cond) throw new Error("FAILED: " + name);
  };
  const tabByName = (name) => [...doc.querySelectorAll("#image-tabs li[data-id]")]
    .find((li) => li.querySelector(".tab-name").textContent === name);

  await waitFor(() => doc.querySelectorAll("#member-table tbody tr").length >= 2,
    "member rows render");
  check("member table shows members with group inputs",
    doc.querySelectorAll("#member-table tbody tr").length >= 2);
  check("split buttons exist", doc.querySelectorAll("[data-split]").length >= 1);
  check("member select populated",
    doc.querySelectorAll("#face-member option").length >= 3);

  // open the split modal from the Bob row
  const bobRow = [...doc.querySelectorAll("#member-table tbody tr")]
    .find((tr) => tr.querySelector('input[data-mfield="name"]').value === "Bob");
  check("Bob row found", !!bobRow);
  bobRow.querySelector("[data-split]").click();
  await waitFor(() => !doc.querySelector("#split-modal").classList.contains("hidden"),
    "split modal opens");
  doc.querySelector("#split-group-a").value = "丁组";
  doc.querySelector("#split-group-b").value = "戊组";
  doc.querySelector("#split-confirm").click();
  await waitFor(() => doc.querySelector("#split-modal").classList.contains("hidden"),
    "split confirmed");

  await waitFor(() => {
    const badge = doc.querySelector("#pending-counter");
    return badge && badge.style.display !== "none" && /待确认/.test(badge.textContent);
  }, "pending counter shown");
  check("pending counter shows 3 boxes",
    /3/.test(doc.querySelector("#pending-counter").textContent));

  // pending face rows + paused crop rows with reasons
  check("pending face rows highlighted",
    doc.querySelectorAll("#face-table tr.row-pending").length >= 1);
  check("every face row has a member select",
    doc.querySelectorAll("#face-table select.member-pick").length >= 1);
  const pausedRows = [...doc.querySelectorAll("#crop-table tr.row-paused")];
  check("paused crop rows shown with reason", pausedRows.length >= 1);
  for (const row of pausedRows) check("paused reason mentions 待确认", /待确认/.test(row.textContent));

  // assign pending boxes across tabs: g1 Bob -> 丁组; g2 Bobs -> 丁/戊
  const memberOptions = [...doc.querySelectorAll("#face-member option")];
  const idDing = memberOptions.find((o) => o.textContent.includes("（丁组）")).value;
  const idWu = memberOptions.find((o) => o.textContent.includes("（戊组）")).value;
  check("both split members selectable", !!idDing && !!idWu);
  const planByImage = { "group1.png": [idDing], "group2.png": [idDing, idWu] };
  for (const filename of Object.keys(planByImage)) {
    const plan = planByImage[filename];
    // re-query each time: every render() replaces the tab/table nodes
    tabByName(filename).querySelector(".tab-name")
      .dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
    await waitFor(
      () => doc.querySelector("#image-tabs li.active .tab-name")?.textContent === filename,
      `tab ${filename} activated`);
    await waitFor(
      () => doc.querySelectorAll("#face-table tr.row-pending select").length === plan.length,
      `pending selects for ${filename}`);
    for (const memberId of plan) {
      // re-query every time: each assign call re-renders and replaces nodes
      const sel = doc.querySelector("#face-table tr.row-pending select");
      sel.value = memberId;
      sel.dispatchEvent(new window.Event("change", { bubbles: true }));
      await waitFor(
        () => !doc.querySelector("#face-table tr.row-pending select")
          || doc.querySelectorAll("#face-table tr.row-pending select").length
             === plan.length - plan.indexOf(memberId) - 1,
        `${filename} one box assigned`);
    }
    await waitFor(
      () => doc.querySelectorAll("#face-table tr.row-pending").length === 0,
      `${filename} pending cleared`);
  }
  check("no pending rows remain",
    doc.querySelectorAll("#face-table tr.row-pending").length === 0);
  check("no paused crops remain",
    doc.querySelectorAll("#crop-table tr.row-paused").length === 0);

  // exact-cover summary, download enabled, preview cards carry group labels
  await waitFor(() => /找到|无解/.test(doc.querySelector("#solver-summary").textContent),
    "solver summary rendered");
  check("summary shows a solvable exact cover",
    /找到/.test(doc.querySelector("#solver-summary").textContent));
  check("download enabled when solvable", !doc.querySelector("#btn-download").disabled);
  await waitFor(() => doc.querySelectorAll(".solution-item .cap b").length >= 1,
    "solution cards rendered");
  const cards = [...doc.querySelectorAll(".solution-item .cap b")].map((b) => b.textContent);
  check("solution cards show group labels",
    cards.some((t) => /（丁组）|（戊组）/.test(t)));
  check("a card contains both same-name members",
    cards.some((t) => t.includes("丁组") && t.includes("戊组")));

  console.log(results.map(([n, ok]) => `${ok ? "PASS" : "FAIL"}  ${n}`).join("\n"));
  console.log(`\n${results.filter((r) => r[1]).length}/${results.length} DOM checks passed`);
  process.exit(results.every((r) => r[1]) ? 0 : 1);
})().catch((e) => { console.error(e); process.exit(1); });
