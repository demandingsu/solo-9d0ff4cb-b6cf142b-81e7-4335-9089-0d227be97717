/* Yearbook picker front end: vanilla JS, canvas annotation + exact-cover UI.
 *
 * Roster identity is member-based: every face box points at a roster member
 * id (or null).  Same-name members differ by group; unassigned same-name face
 * boxes are "pending" and pause every crop that intersects them.
 */
(() => {
  "use strict";

  const $ = (sel) => document.querySelector(sel);
  const state = {
    payload: null, selectedImageId: null, imageEl: null, drawing: null,
    splitMemberId: null,
  };

  const els = {
    rosterInput: $("#roster-input"),
    rosterStatus: $("#roster-status"),
    memberTable: $("#member-table tbody"),
    fileInput: $("#file-input"),
    uploadStatus: $("#upload-status"),
    tabs: $("#image-tabs"),
    mode: $("#mode-select"),
    faceMember: $("#face-member"),
    canvas: $("#canvas"),
    canvasEmpty: $("#canvas-empty"),
    faceTable: $("#face-table tbody"),
    cropTable: $("#crop-table tbody"),
    cropCounter: $("#crop-counter"),
    pendingCounter: $("#pending-counter"),
    summary: $("#solver-summary"),
    panel: $("#solution-panel"),
    btnDownload: $("#btn-download"),
    downloadStatus: $("#download-status"),
    toast: $("#toast"),
    modal: $("#split-modal"),
    splitName: $("#split-name"),
    splitGroupA: $("#split-group-a"),
    splitGroupB: $("#split-group-b"),
  };
  const ctx = els.canvas.getContext("2d");

  // ------------------------------------------------------------------ //
  // API helpers
  // ------------------------------------------------------------------ //
  let toastTimer = null;
  function toast(msg, isError = false) {
    els.toast.textContent = msg;
    els.toast.classList.toggle("error", isError);
    els.toast.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 3500);
  }

  async function api(path, options = {}) {
    const headers = { "X-State-Token": state.payload?.token || "" };
    if (options.json !== undefined) headers["Content-Type"] = "application/json";
    const res = await fetch(path, {
      method: options.method || "GET",
      headers,
      body: options.body,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 410 || res.status === 409) {
        await refresh("当前页面状态已过期，已自动刷新。");
      }
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    if (data.token) {
      state.payload = data;
      render();
    }
    return data;
  }

  async function refresh(message) {
    const res = await fetch("/api/state");
    state.payload = await res.json();
    render();
    if (message) toast(message);
  }

  function escapeHtml(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }

  function memberLabel(m) {
    return m.group ? `${m.name}（${m.group}）` : m.name;
  }

  function rosterMembers() {
    return state.payload.state.roster || [];
  }

  function memberById(id) {
    return rosterMembers().find((m) => m.id === id) || null;
  }

  function sameNameMembers(name) {
    return rosterMembers().filter((m) => m.name === name);
  }

  function memberOptions(selectedId, includeExtraOption) {
    const extra = includeExtraOption
      ? `<option value=""${selectedId ? "" : " selected"}>非名单成员（额外人脸）</option>` : "";
    return extra + rosterMembers()
      .map((m) => `<option value="${escapeHtml(m.id)}"${m.id === selectedId ? " selected" : ""}>
        ${escapeHtml(memberLabel(m))}</option>`).join("");
  }

  // ------------------------------------------------------------------ //
  // rendering
  // ------------------------------------------------------------------ #
  function currentImage() {
    const images = state.payload.state.images;
    return images.find((im) => im.id === state.selectedImageId) || images[0] || null;
  }

  function render() {
    const { state: s, solver } = state.payload;
    renderMemberTable(s);
    renderMemberSelect(s);
    // bulk textarea: only overwrite when not focused to avoid caret jumps
    if (document.activeElement !== els.rosterInput) {
      els.rosterInput.value = s.roster
        .map((m) => (m.group ? `${m.name},${m.group}` : m.name)).join("\n");
    }

    renderTabs(s.images);
    const image = currentImage();
    state.selectedImageId = image ? image.id : null;
    renderCanvas(image);
    renderTables(image);
    renderSolver(s, solver);
  }

  function nameCounts() {
    const counts = new Map();
    for (const m of rosterMembers()) {
      counts.set(m.name, (counts.get(m.name) || 0) + 1);
    }
    return counts;
  }

  function renderMemberTable(s) {
    const counts = nameCounts();
    els.memberTable.innerHTML = s.roster.map((m) => {
      const duplicate = counts.get(m.name) > 1;
      return `<tr data-member="${escapeHtml(m.id)}">
        <td><input data-mfield="name" value="${escapeHtml(m.name)}"></td>
        <td><input data-mfield="group" value="${escapeHtml(m.group)}"
          placeholder="组别" ${duplicate ? 'style="border-color:#b45309"' : ""}></td>
        <td>${duplicate ? `<span class="badge dup">同名 ×${counts.get(m.name)}</span>` : "—"}</td>
        <td>
          <button type="button" class="ghost" data-split="${escapeHtml(m.id)}">拆成两位</button>
        </td>
      </tr>`;
    }).join("");
  }

  function renderMemberSelect(s) {
    const prev = els.faceMember.value;
    els.faceMember.innerHTML =
      `<option value="">非名单成员（额外人脸）</option>` +
      s.roster.map((m) =>
        `<option value="${escapeHtml(m.id)}">${escapeHtml(memberLabel(m))}</option>`).join("");
    if (s.roster.some((m) => m.id === prev)) els.faceMember.value = prev;
  }

  function renderTabs(images) {
    els.tabs.innerHTML = images
      .map((im) => {
        const active = im.id === state.selectedImageId ? "active" : "";
        return `<li class="${active}" data-id="${im.id}">
          <span class="tab-name">${escapeHtml(im.filename)}</span>
          <small>${im.width}×${im.height}</small>
          <button type="button" data-del="${im.id}" title="删除">×</button>
        </li>`;
      })
      .join("");
  }

  function renderCanvas(image) {
    if (!image) {
      els.canvas.style.display = "none";
      els.canvasEmpty.style.display = "flex";
      return;
    }
    els.canvas.style.display = "block";
    els.canvasEmpty.style.display = "none";

    if (!state.imageEl || state.imageEl.dataset.id !== image.id) {
      const img = new Image();
      img.dataset.id = image.id;
      img.onload = drawCanvas;
      img.src = `/api/raw/${image.id}`;
      state.imageEl = img;
    } else {
      drawCanvas();
    }
  }

  function canvasScale(image) {
    // fit the canvas width to the container; keep original-pixel coordinates
    const maxW = els.canvas.parentElement.clientWidth || 800;
    return Math.min(1, maxW / image.width);
  }

  function drawCanvas() {
    const image = currentImage();
    if (!image || !state.imageEl || state.imageEl.dataset.id !== image.id) return;
    const scale = canvasScale(image);
    els.canvas.width = Math.round(image.width * scale);
    els.canvas.height = Math.round(image.height * scale);
    ctx.drawImage(state.imageEl, 0, 0, els.canvas.width, els.canvas.height);

    for (const face of image.faces) {
      const pending = face.pending;
      drawRect(face, scale,
        pending ? "rgba(217,119,6,0.95)" : "rgba(37,99,235,0.9)",
        pending ? "rgba(217,119,6,0.2)" : "rgba(37,99,235,0.18)",
        face.label || face.name);
    }
    for (const crop of image.crops) {
      const bad = crop.status === "invalid";
      const paused = crop.status === "paused";
      const stroke = bad ? "rgba(185,28,28,0.95)"
        : paused ? "rgba(217,119,6,0.95)" : "rgba(21,128,61,0.95)";
      const fill = bad ? "rgba(185,28,28,0.15)"
        : paused ? "rgba(217,119,6,0.15)" : "rgba(21,128,61,0.15)";
      const tag = bad ? "✗" : paused ? "⏸" : "✓";
      const text = bad || paused ? crop.reason : crop.names.join(", ");
      drawRect(crop, scale, stroke, fill, `${tag} ${text}`);
    }
    if (state.drawing) {
      const d = state.drawing;
      ctx.strokeStyle = d.mode === "face" ? "#f59e0b" : "#10b981";
      ctx.setLineDash([6, 4]);
      ctx.lineWidth = 2;
      ctx.strokeRect(d.x * scale, d.y * scale, d.w * scale, d.h * scale);
      ctx.setLineDash([]);
    }
  }

  function drawRect(rect, scale, stroke, fill, label) {
    const x = rect.x * scale, y = rect.y * scale;
    const w = rect.w * scale, h = rect.h * scale;
    ctx.fillStyle = fill;
    ctx.fillRect(x, y, w, h);
    ctx.strokeStyle = stroke;
    ctx.lineWidth = 2;
    ctx.strokeRect(x, y, w, h);
    ctx.font = "12px sans-serif";
    const tw = ctx.measureText(label).width + 10;
    ctx.fillStyle = stroke;
    ctx.fillRect(x, Math.max(0, y - 17), tw, 17);
    ctx.fillStyle = "#fff";
    ctx.fillText(label, x + 5, Math.max(12, y - 5));
  }

  function renderTables(image) {
    if (!image) {
      els.faceTable.innerHTML = "";
      els.cropTable.innerHTML = "";
      els.cropCounter.textContent = "";
      els.pendingCounter.textContent = "";
      return;
    }
    els.faceTable.innerHTML = image.faces.map((f) => {
      const pending = f.pending;
      const options = memberOptions(f.member_id, true);
      const nameInput = pending
        ? `<input data-field="name" value="${escapeHtml(f.name)}"
             style="border-color:#b45309" title="待确认：请在右侧选择归属成员">`
        : `<input data-field="name" value="${escapeHtml(f.name)}">`;
      return `<tr data-face="${f.id}" class="${pending ? "row-pending" : ""}">
        <td>
          ${nameInput}
          <select data-field="member_id" class="member-pick ${pending ? "pick-pending" : ""}">
            ${options}
          </select>
          ${pending ? '<div class="hint warn-text">待确认：请选择具体成员</div>' : ""}
          ${f.valid === false ? '<div class="hint warn-text">坐标越界</div>' : ""}
        </td>
        ${["x", "y", "w", "h"].map((k) =>
          `<td><input data-field="${k}" type="number" value="${f[k]}"></td>`).join("")}
        <td><button type="button" class="danger" data-del-face="${f.id}">删</button></td>
      </tr>`;
    }).join("");

    const pendingTotal = state.payload.solver.counts.pending_faces;
    els.pendingCounter.textContent = pendingTotal ? `待确认人脸 ${pendingTotal} 个` : "";
    els.pendingCounter.style.display = pendingTotal ? "inline-block" : "none";

    els.cropCounter.textContent = `（${image.crops.length}/3）`;
    els.cropTable.innerHTML = image.crops.map((c) => {
      let badge;
      if (c.status === "invalid") {
        badge = `<span class="badge bad" title="${escapeHtml(c.reason)}">淘汰</span>`;
      } else if (c.status === "paused") {
        badge = `<span class="badge paused" title="${escapeHtml(c.reason)}">已暂停</span>`;
      } else {
        badge = `<span class="badge ok">可用</span>${c.extra_names.length
          ? ` <span class="badge extra" title="非名单成员">${escapeHtml(c.extra_names.join(","))}</span>` : ""}`;
      }
      return `<tr data-crop="${c.id}" class="${c.status === "paused" ? "row-paused" : ""}">
        ${["x", "y", "w", "h"].map((k) =>
          `<td><input data-field="${k}" type="number" value="${c[k]}"></td>`).join("")}
        <td>${badge}<div class="hint ${c.status === "ok" ? "" : "warn-text"}">
          ${c.status === "ok" ? escapeHtml(c.names.join(", ")) : escapeHtml(c.reason)}</div></td>
        <td><button type="button" class="danger" data-del-crop="${c.id}">删</button></td>
      </tr>`;
    }).join("");
  }

  function renderSolver(s, solver) {
    const c = solver.counts;
    els.summary.innerHTML = `
      <div>名单 <b>${c.roster}</b> 位成员 · 照片 <b>${c.images}</b> 张 ·
      候选裁切框 <b>${c.crops}</b> 个（含淘汰/暂停框）</div>`;
    if (c.pending_faces) {
      els.summary.innerHTML += `<div class="warn" style="margin-top:6px">
        还有 <b>${c.pending_faces}</b> 个同名人脸框待确认；
        与之相交的 <b>${c.paused_crops}</b> 个裁切框已暂停参与选片，其余框照常参与。</div>`;
    }

    if (!s.roster.length) {
      els.summary.innerHTML += `<div class="warn" style="margin-top:6px">请先录入并保存名单。</div>`;
      els.panel.innerHTML = "";
      els.btnDownload.disabled = true;
      els.downloadStatus.textContent = "";
      return;
    }
    if (solver.solvable) {
      const n = solver.solutions.length;
      els.summary.innerHTML += `<div class="ok" style="margin-top:6px">
        找到 ${n}${solver.truncated ? "+" : ""} 种满足名单的组合
        ${solver.truncated ? "（数量较多，仅展示前 " + n + " 种）" : ""}，
        当前展示第 1 种；每张原图均至多使用一个框，每位成员恰好露面一次。</div>`;
      els.panel.innerHTML = solutionHtml(s, solver.solutions[0]);
      els.btnDownload.disabled = false;
      els.downloadStatus.textContent = "下载内容为当前组合的全部裁图 + manifest.txt（含姓名与组别）";
    } else {
      els.summary.innerHTML += `<div class="bad" style="margin-top:6px">无解：${escapeHtml(solver.diagnosis)}</div>`;
      els.panel.innerHTML = "";
      els.btnDownload.disabled = true;
      els.downloadStatus.textContent = c.pending_faces
        ? "停用下载：请先完成待确认人脸框的归属" : "停用下载：请修改裁切框或补充照片";
    }
  }

  function solutionHtml(s, solution) {
    const token = state.payload.token;
    const images = Object.fromEntries(s.images.map((im) => [im.id, im]));
    return `<div class="solution-picker">当前组合（按名单顺序，标签含组别）：</div>
      <div class="solution-grid">${solution
        .map((entry) => {
          const im = images[entry.image_id];
          const crop = im.crops.find((c2) => c2.id === entry.crop_id);
          return `<div class="solution-item">
            <img src="/api/preview/${token}/${entry.image_id}/${entry.crop_id}"
              alt="${escapeHtml(entry.names.join(","))}">
            <div class="cap"><b>${escapeHtml(entry.names.join("、"))}</b>
              <small>${escapeHtml(im.filename)} · 框 (${crop.x},${crop.y},${crop.w},${crop.h})</small></div>
          </div>`;
        })
        .join("")}</div>`;
  }

  // ------------------------------------------------------------------ //
  // canvas drawing (original-pixel coordinates)
  // ------------------------------------------------------------------ //
  function pointerToImage(event) {
    const image = currentImage();
    const rect = els.canvas.getBoundingClientRect();
    const scale = canvasScale(image);
    return {
      x: Math.round((event.clientX - rect.left) / scale),
      y: Math.round((event.clientY - rect.top) / scale),
    };
  }

  els.canvas.addEventListener("pointerdown", (event) => {
    const image = currentImage();
    if (!image) return;
    if (els.mode.value === "crop" && image.crops.length >= 3) {
      toast("每张原图最多 3 个候选裁切框", true);
      return;
    }
    const p = pointerToImage(event);
    state.drawing = { mode: els.mode.value, x: p.x, y: p.y, w: 0, h: 0 };
    els.canvas.setPointerCapture(event.pointerId);
  });

  els.canvas.addEventListener("pointermove", (event) => {
    if (!state.drawing) return;
    const image = currentImage();
    const p = pointerToImage(event);
    const x = Math.max(0, Math.min(state.drawing.x, p.x));
    const y = Math.max(0, Math.min(state.drawing.y, p.y));
    state.drawing.w = Math.min(Math.abs(p.x - state.drawing.x), image.width - x);
    state.drawing.h = Math.min(Math.abs(p.y - state.drawing.y), image.height - y);
    state.drawing.x = x;
    state.drawing.y = y;
    drawCanvas();
  });

  els.canvas.addEventListener("pointerup", async () => {
    const d = state.drawing;
    state.drawing = null;
    if (!d || d.w < 4 || d.h < 4) { drawCanvas(); return; }
    const image = currentImage();
    try {
      if (d.mode === "face") {
        const member = memberById(els.faceMember.value);
        if (!member) {
          toast("请先在工具栏选择成员（同名成员必须选清是哪位）；非名单成员请选「额外人脸」", true);
          drawCanvas();
          return;
        }
        await api(`/api/images/${image.id}/faces`, {
          method: "POST", json: true,
          body: JSON.stringify({
            name: member.name, member_id: member.id,
            x: d.x, y: d.y, w: d.w, h: d.h,
          }),
        });
      } else {
        await api(`/api/images/${image.id}/crops`, {
          method: "POST", json: true,
          body: JSON.stringify({ x: d.x, y: d.y, w: d.w, h: d.h }),
        });
      }
    } catch (err) {
      toast(err.message, true);
      drawCanvas();
    }
  });

  // ------------------------------------------------------------------ //
  // roster / member events
  // ------------------------------------------------------------------ //
  $("#btn-roster-save").addEventListener("click", async () => {
    const members = els.rosterInput.value.split("\n").map((line) => line.trim())
      .filter(Boolean)
      .map((line) => {
        const [name, ...rest] = line.split(",");
        return { name: name.trim(), group: rest.join(",").trim() };
      });
    try {
      await api("/api/roster", {
        method: "POST", json: true, body: JSON.stringify({ members }),
      });
      els.rosterStatus.textContent = `已保存 ${state.payload.state.roster.length} 位成员`;
    } catch (err) { toast(err.message, true); }
  });

  // inline member rename / group edit
  els.memberTable.addEventListener("change", async (event) => {
    const input = event.target.closest("input[data-mfield]");
    if (!input) return;
    const row = event.target.closest("tr[data-member]");
    const id = row.dataset.member;
    const members = rosterMembers().map((m) => {
      if (m.id !== id) return { id: m.id, name: m.name, group: m.group };
      const rec = { id: m.id, name: m.name, group: m.group };
      rec[input.dataset.mfield] = input.value.trim();
      return rec;
    });
    try {
      await api("/api/roster", {
        method: "POST", json: true, body: JSON.stringify({ members }),
      });
    } catch (err) { toast(err.message, true); }
  });

  // split modal open / confirm / cancel
  els.memberTable.addEventListener("click", async (event) => {
    const splitId = event.target.dataset.split;
    if (!splitId) return;
    const member = memberById(splitId);
    if (!member) return;
    state.splitMemberId = splitId;
    els.splitName.textContent = memberLabel(member);
    els.splitGroupA.value = "";
    els.splitGroupB.value = "";
    els.modal.classList.remove("hidden");
    els.splitGroupA.focus();
  });

  function closeModal() {
    els.modal.classList.add("hidden");
    state.splitMemberId = null;
  }
  $("#split-cancel").addEventListener("click", closeModal);
  els.modal.addEventListener("click", (event) => {
    if (event.target === els.modal) closeModal();
  });
  $("#split-confirm").addEventListener("click", async () => {
    if (!state.splitMemberId) return;
    try {
      const data = await api("/api/members/split", {
        method: "POST", json: true,
        body: JSON.stringify({
          member_id: state.splitMemberId,
          group_a: els.splitGroupA.value.trim(),
          group_b: els.splitGroupB.value.trim(),
        }),
      });
      closeModal();
      toast(data.message || "已拆分");
    } catch (err) { toast(err.message, true); }
  });

  // ------------------------------------------------------------------ //
  // images / faces / crops events
  // ------------------------------------------------------------------ //
  els.fileInput.addEventListener("change", async () => {
    const files = Array.from(els.fileInput.files);
    if (!files.length) return;
    for (const file of files) {
      const form = new FormData();
      form.append("image", file);
      try {
        const data = await api("/api/images", { method: "POST", body: form });
        if (!state.selectedImageId) state.selectedImageId = data.state.images[0]?.id;
        els.uploadStatus.textContent = `已上传 ${file.name}`;
      } catch (err) { toast(err.message, true); }
    }
    els.fileInput.value = "";
  });

  els.tabs.addEventListener("click", async (event) => {
    const delId = event.target.dataset.del;
    if (delId) {
      if (!confirm("删除该照片及其所有人脸框、裁切框？")) return;
      try {
        await api(`/api/images/${delId}`, { method: "DELETE" });
        if (state.selectedImageId === delId) state.selectedImageId = null;
      } catch (err) { toast(err.message, true); }
      return;
    }
    const li = event.target.closest("li[data-id]");
    if (li) {
      state.selectedImageId = li.dataset.id;
      state.imageEl = null;
      render();
    }
  });

  els.faceTable.addEventListener("click", async (event) => {
    const id = event.target.dataset.delFace;
    if (!id) return;
    try { await api(`/api/faces/${id}`, { method: "DELETE" }); }
    catch (err) { toast(err.message, true); }
  });

  // member assignment via the per-face select (also covers pending boxes)
  els.faceTable.addEventListener("change", async (event) => {
    const select = event.target.closest('select[data-field="member_id"]');
    if (!select) return;
    const row = event.target.closest("tr[data-face]");
    try {
      await api(`/api/faces/${row.dataset.face}/assign`, {
        method: "POST", json: true,
        body: JSON.stringify({ member_id: select.value || null }),
      });
    } catch (err) { toast(err.message, true); }
  });

  els.cropTable.addEventListener("click", async (event) => {
    const id = event.target.dataset.delCrop;
    if (!id) return;
    try { await api(`/api/crops/${id}`, { method: "DELETE" }); }
    catch (err) { toast(err.message, true); }
  });

  // inline coordinate / name editing: PUT on change.  The member select has
  // its own handler above, so only inputs participate here.
  els.faceTable.addEventListener("change", async (event) => {
    const input = event.target.closest("input[data-field]");
    if (!input) return;
    const row = event.target.closest("tr");
    const id = row.dataset.face;
    const payload = {};
    row.querySelectorAll("input[data-field]").forEach((i) => {
      payload[i.dataset.field] = i.dataset.field === "name" ? i.value : Number(i.value);
    });
    const select = row.querySelector('select[data-field="member_id"]');
    if (input.dataset.field === "name") {
      // a renamed box re-resolves by the new name; an ambiguous name goes
      // pending until the editor picks a member explicitly
      payload.member_id = null;
    } else if (select) {
      payload.member_id = select.value || null;
    }
    try { await api(`/api/faces/${id}`, { method: "PUT", json: true, body: JSON.stringify(payload) }); }
    catch (err) { toast(err.message, true); }
  });

  els.cropTable.addEventListener("change", async (event) => {
    const input = event.target.closest("input[data-field]");
    if (!input) return;
    const row = event.target.closest("tr");
    const id = row.dataset.crop;
    const payload = {};
    row.querySelectorAll("input[data-field]").forEach((i) => {
      payload[i.dataset.field] = Number(i.value);
    });
    try { await api(`/api/crops/${id}`, { method: "PUT", json: true, body: JSON.stringify(payload) }); }
    catch (err) { toast(err.message, true); }
  });

  $("#btn-sample").addEventListener("click", async () => {
    if (!confirm("将用合成样例替换当前全部素材，继续？")) return;
    try {
      const data = await api("/api/sample", { method: "POST" });
      state.selectedImageId = data.state.images[0]?.id;
      state.imageEl = null;
      render();
    } catch (err) { toast(err.message, true); }
  });

  $("#btn-reset").addEventListener("click", async () => {
    if (!confirm("清空全部照片、框和名单？此操作不可恢复。")) return;
    try {
      await api("/api/reset", { method: "POST" });
      state.selectedImageId = null;
      state.imageEl = null;
    } catch (err) { toast(err.message, true); }
  });

  els.btnDownload.addEventListener("click", async () => {
    const token = state.payload.token;
    if (!token || els.btnDownload.disabled) return;
    try {
      const res = await fetch(`/api/download/${token}`, { headers: { "X-State-Token": token } });
      if (!res.ok) {
        const data = await res.json().catch(() => ({}));
        if (res.status === 410) await refresh("下载链接已失效，已刷新页面，请重新下载。");
        toast(data.description || data.error || "下载失败", true);
        return;
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `yearbook_${token.slice(0, 12)}.zip`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (err) { toast(err.message, true); }
  });

  window.addEventListener("resize", () => drawCanvas());

  refresh().catch((err) => toast(`初始化失败：${err.message}`, true));
})();
