// civitai_db 管理面板（零构建，原生 ES module）
// 相对当前页面：/db/ 和旧的 /civitai-db/ 都能工作
const API_BASE = new URL("./", window.location.href).pathname;

const STATUS = {
  ok: ["已收录", "ok"],
  new: ["待查询", "new"],
  not_found: ["未找到", "not_found"],
  error: ["查询失败", "error"],
  no_air: ["无 AIR", "no_air"],
  pending: ["待哈希", "pending"],
  ignored: ["已忽略", "ignored"],
  invalid: ["异常", "error"],
};

const INJECT_STATUS = {
  ok: ["已写入", "ok"],
  "dry-run": ["预览", "new"],
  skip: ["跳过", "ignored"],
  error: ["失败", "error"],
};

const WORKFLOW_STATUS = {
  ok: ["完成", "ok"],
  skip: ["跳过", "ignored"],
  error: ["失败", "error"],
};

const VIDEO_STATUS = {
  ok: ["完成", "ok"],
  skip: ["跳过", "ignored"],
  error: ["失败", "error"],
  cancelled: ["已取消", "ignored"],
};

const S = {
  rows: [],
  stats: {},
  state: null,
  config: null,
  filters: { q: "", type: "", base: "", status: "", path: "", existing: false },
  sort: { key: "baseModel", dir: 1 },
  page: 1,
  pageSize: 50,
  selected: new Set(),
  jobId: null,
  job: null,
  pollTimer: null,
  polling: false,
  editKey: null,
  lastInject: null,
  lastVideo: null,
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function enc(value) {
  return encodeURIComponent(String(value ?? ""));
}

function fmtTime(value) {
  return value ? String(value) : "—";
}

function shortKey(key) {
  return String(key || "").startsWith("pending:") ? "待哈希" : String(key || "");
}

function statusOf(row) {
  return STATUS[row.status] || [row.status || "未知", ""];
}

function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = String(message);
  el.className = "toast" + (isError ? " err" : "");
  el.hidden = false;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { el.hidden = true; }, isError ? 8000 : 3800);
}

async function api(path, options = {}) {
  const response = await fetch(API_BASE + path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  let data;
  try {
    data = await response.json();
  } catch (error) {
    throw new Error(`HTTP ${response.status}`);
  }
  if (!response.ok || !data.ok) {
    throw new Error(data.error || `HTTP ${response.status}`);
  }
  return data;
}

// ---------------------------------------------------------------------------
// 加载与渲染
// ---------------------------------------------------------------------------
async function loadAll() {
  try {
    const [stateRes, entriesRes] = await Promise.all([
      api("state"), api("entries"),
    ]);
    S.state = stateRes.state;
    S.stats = entriesRes.stats || {};
    S.rows = entriesRes.rows || [];
    if (S.state && S.state.db_path) $("#db-path").textContent = S.state.db_path;
    if (S.state && S.state.corrupt) {
      toast("数据库损坏：" + (S.state.db_error || "无法读取"), true);
    }
    renderAll();
    if (S.state && S.state.job && ["queued", "running"].includes(S.state.job.state)) {
      S.job = S.state.job;
      S.jobId = S.state.job.id;
      showJob(S.state.job);
      pollJob();
    }
  } catch (error) {
    toast("加载失败：" + error.message, true);
  }
}

function renderAll() {
  renderStats();
  renderTable();
  renderSelection();
}

function renderStats() {
  const s = S.stats || {};
  const map = {
    "stat-total": s.total || 0,
    "stat-ok": s.ok || 0,
    "stat-new": s.new || 0,
    "stat-notfound": s.not_found || 0,
    "stat-error": (s.error || 0) + (s.no_air || 0),
    "stat-pending": s.pending || 0,
    "stat-ignored": s.ignored || 0,
  };
  for (const [id, value] of Object.entries(map)) {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  }
}

const UNKNOWN = "__missing__";

const FILTER_DELAY_MS = 150;
let filterTimer;

function bindFilterText(input, field) {
  let composing = false;
  function schedule() {
    clearTimeout(filterTimer);
    if (composing) return;
    S.filters[field] = input.value;
    S.page = 1;
    filterTimer = setTimeout(renderTable, FILTER_DELAY_MS);
  }
  input.addEventListener("compositionstart", () => { composing = true; });
  input.addEventListener("compositionend", () => { composing = false; schedule(); });
  input.addEventListener("input", schedule);
  input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !composing && !e.isComposing) renderTable();
  });
}

function renderFilters(facets) {
  for (const [id, field] of [["f-type","type"], ["f-base","base"]]) {
    const counts = facets[field];
    const current = S.filters[field];
    const total = [...counts.values()].reduce((sum,n) => sum + n, 0);
    // Keep a selected value visible even if another condition removes every match.
    if (current && !counts.has(current)) counts.set(current, 0);
    const keys = [...counts.keys()].sort((a,b) => Number(a === UNKNOWN) - Number(b === UNKNOWN) || a.localeCompare(b));
    const sel = $("#" + id);
    sel.innerHTML = `<option value="">全部 (${total})</option>` + keys.map(k =>
      `<option value="${esc(k)}">${esc(k === UNKNOWN ? "未知 / 未识别" : k === "Other" ? "其他 Other" : k)} (${counts.get(k)})</option>`).join("");
    sel.value = current;
  }
  const ready = S.state?.assetRevision >= 2;
  $("#assets-restart").hidden = ready;
  for (const id of ["metadata-online", "metadata-local"]) {
    $("#" + id).disabled = !ready;
    $("#" + id).title = ready ? "优先处理勾选项，无勾选时处理当前筛选结果" : "重启服务后可用";
  }
}

function bindFilters() {
  $("#reset-filters").onclick = () => {
    S.filters = {q:"", type:"", base:"", status:"", path:"", existing:false};
    for (const id of ["q","type","base","status","path"]) $("#f-" + id).value = "";
    $("#f-existing").checked = false;
    S.page = 1;
    renderTable();
  };
  function fill(online) {
    const scope = S.selected.size ? S.rows.filter(r => S.selected.has(r.key)) : filteredRows();
    const eligible = scope.filter(r => !online || r.needsMetadata);
    const limit = Math.max(0, Math.floor(Number($("#query-limit").value) || 0));
    const selected = eligible.map(r => r.key);
    if (!selected.length) return toast("当前范围没有待补全记录");
    const target = S.selected.size ? "全部勾选项（含其他页）" : "当前筛选结果（含其他页）";
    const message = online ? `向 ${S.config?.api_base || "配置的 API"} 查询模型 AutoV2，不上传作品和路径。`
      : "只读取模型旁的 .civitai.info 和 .json，不联网。";
    if (confirm(`范围：${target}，最多 ${limit ? Math.min(limit,selected.length) : selected.length} 条。\n${message}\n只填空缺的版本名和触发词，写入前备份。继续？`))
      startJob("assets", {mode:"metadata", online, selected, limit});
  }
  $("#metadata-local").onclick = () => fill(false);
  $("#metadata-online").onclick = () => fill(true);
}


function sortValue(row, key) {
  if (key === "AutoV2") return String(row.key || "").toLowerCase();
  if (key === "status") return statusOf(row)[0];
  const value = row[key];
  return String(value ?? "").toLowerCase();
}

function pathMatches(path, directory) {
  if (!directory) return true;
  const norm = (value) => String(value).replace(/\//g, "\\")
    .replace(/\\+$/, "").toLowerCase();
  const candidate = norm(path);
  const root = norm(directory);
  if (!root) return true;
  return candidate === root || candidate.startsWith(root + "\\");
}

function filteredRows(facets = null) {
  const f = S.filters;
  const q = f.q.trim().toLowerCase();
  const pathQuery = f.path.trim();
  let rows = S.rows.filter((row) => {
    if (f.status === "missing_path") {
      if (row.pathExists) return false;
    } else if (f.status && row.status !== f.status) {
      return false;
    }
    if (f.existing && !row.pathExists) return false;
    if (pathQuery) {
      const hit = (row.paths || []).some((p) => pathMatches(p, pathQuery));
      if (!hit) return false;
    }
    if (q) {
      const hay = [row.modelName, row.file, row.AIR, row.key,
        ...(row.files || []), ...(row.paths || [])].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    const type = row.type || UNKNOWN;
    const base = row.baseModel || UNKNOWN;
    const matchesType = !f.type || type === f.type;
    const matchesBase = !f.base || base === f.base;
    // Each dropdown counts the result of changing only its own selection.
    if (facets) {
      if (matchesBase) facets.type.set(type, (facets.type.get(type) || 0) + 1);
      if (matchesType) facets.base.set(base, (facets.base.get(base) || 0) + 1);
    }
    return matchesType && matchesBase;
  });
  const key = S.sort.key;
  const dir = S.sort.dir;
  rows.sort((a, b) => {
    const va = sortValue(a, key);
    const vb = sortValue(b, key);
    if (va < vb) return -1 * dir;
    if (va > vb) return 1 * dir;
    return 0;
  });
  return rows;
}

function rowHtml(row) {
  const st = statusOf(row);
  const key = esc(row.key);
  const selected = S.selected.has(row.key);
  const files = row.files || [];
  const paths = row.paths || [];
  const pathText = paths[0] || "—";
  const extraFiles = files.length > 1 ? ` <span class="sub">+${files.length - 1}</span>` : "";
  const air = row.AIR || "";
  const airShort = air.length > 42 ? air.slice(0, 42) + "…" : air;
  const urlButton = row.url
    ? `<button class="icon-btn" data-act="url" title="打开 Civitai 网页">🔗</button>`
    : "";
  return `<tr data-key="${key}" class="${selected ? "selected" : ""}">
    <td><input type="checkbox" data-select="${key}" ${selected ? "checked" : ""}></td>
    <td><span class="status ${st[1]}">${esc(st[0])}</span></td>
    <td><span class="ellipsis" title="${esc(row.file)}">${esc(row.file)}</span>${extraFiles}</td>
    <td class="mono">${esc(shortKey(row.key))}</td>
    <td><span class="ellipsis" title="${esc(row.modelName)}">${esc(row.modelName || "—")}</span></td>
    <td class="mono"><span class="ellipsis" title="${esc(air)}">${esc(airShort || "—")}</span></td>
    <td>${esc(row.type || "—")}</td>
    <td>${esc(row.baseModel || "—")}</td>
    <td><span class="ellipsis" title="${esc(paths.join("\n"))}">${esc(pathText)}</span></td>
    <td><div class="row-actions">
      ${urlButton}
      <button class="icon-btn" data-act="menu" title="更多操作">⋯</button>
      <button class="icon-btn" data-act="edit" title="编辑">✎</button>
    </div></td>
  </tr>`;
}

function renderTable() {
  clearTimeout(filterTimer);
  const facets = {type: new Map(), base: new Map()};
  const rows = filteredRows(facets);
  renderFilters(facets);
  const totalPages = Math.max(1, Math.ceil(rows.length / S.pageSize));
  S.page = Math.min(Math.max(1, S.page), totalPages);
  const start = (S.page - 1) * S.pageSize;
  const pageRows = rows.slice(start, start + S.pageSize);
  $("#rows").innerHTML = pageRows.map(rowHtml).join("");
  $("#filter-count").textContent = `显示 ${rows.length} / ${S.rows.length} 条`;
  $("#pager-info").textContent = `共 ${rows.length} 条 · 第 ${S.page}/${totalPages} 页`;
  $("#page-now").textContent = String(S.page);
  $("#page-prev").disabled = S.page <= 1;
  $("#page-next").disabled = S.page >= totalPages;
  $$("#tab-models thead th[data-sort]").forEach((th) => {
    const base = th.textContent.replace(/[▲▼]\s*$/, "").trim();
    th.innerHTML = esc(base) + (th.dataset.sort === S.sort.key
      ? ` <span class="arrow">${S.sort.dir > 0 ? "▲" : "▼"}</span>` : "");
  });
  const allPageKeys = pageRows.map((r) => r.key);
  const allChecked = allPageKeys.length > 0 && allPageKeys.every((k) => S.selected.has(k));
  $("#check-all").checked = allChecked;
}

function renderSelection() {
  const count = S.selected.size;
  $("#sel-count").textContent = count ? `已选 ${count}` : "";
  $("#btn-bulk-query").disabled = count === 0;
  $("#btn-bulk-delete").disabled = count === 0;
}

function byKey(key) {
  return S.rows.find((row) => row.key === key);
}

function pageKeys() {
  const rows = filteredRows();
  const start = (S.page - 1) * S.pageSize;
  return rows.slice(start, start + S.pageSize).map((r) => r.key);
}

function toggleSelect(key, checked) {
  if (checked) S.selected.add(key);
  else S.selected.delete(key);
  renderTable();
  renderSelection();
}

// ---------------------------------------------------------------------------
// 任务
// ---------------------------------------------------------------------------
async function startJob(action, params = {}) {
  if (S.jobId) {
    toast("已有任务在运行，请等待或取消。", true);
    return false;
  }
  try {
    const data = await api("jobs", {
      method: "POST",
      body: JSON.stringify({ action, params }),
    });
    S.jobId = data.job_id;
    S.job = null;
    showJob({ state: "queued", total: 0, current: 0, detail: "已提交", logs: [] });
    pollJob();
    return true;
  } catch (error) {
    toast("启动任务失败：" + error.message, true);
    return false;
  }
}

async function pollJob() {
  if (S.polling) return;
  S.polling = true;
  const tick = async () => {
    if (!S.jobId) {
      S.polling = false;
      return;
    }
    try {
      const data = await api("jobs/" + enc(S.jobId));
      S.job = data.job;
      showJob(data.job);
      if (["done", "error", "cancelled"].includes(data.job.state)) {
        clearInterval(S.pollTimer);
        S.pollTimer = null;
        S.jobId = null;
        S.polling = false;
        await loadAll();
        if (data.job.action === "assets" && data.job.result && data.job.state === "done") {
          renderAssets(data.job.result);
        }
        if (data.job.action === "inject" && data.job.result) {
          renderInjectResult(data.job.result);
        }
        if (["workflow_strip", "workflow_swap"].includes(data.job.action)
            && data.job.result) {
          renderWorkflowResult(data.job.result);
        }
        if (data.job.action === "video_to_png" && data.job.result) {
          renderVideoResult(data.job.result);
        }
        if (data.job.state === "error") toast(data.job.message || "任务失败", true);
        else if (data.job.state === "cancelled") toast("任务已取消");
        else toast("任务完成");
      }
    } catch (error) {
      clearInterval(S.pollTimer);
      S.pollTimer = null;
      S.jobId = null;
      S.polling = false;
      toast("读取任务状态失败：" + error.message, true);
    }
  };
  await tick();
  if (S.jobId) S.pollTimer = setInterval(tick, 700);
}

function showJob(job) {
  const panel = $("#job-panel");
  panel.hidden = false;
  const labels = {
    queued: "排队中", running: "运行中", done: "完成",
    error: "失败", cancelled: "已取消",
  };
  $("#job-state").textContent = labels[job.state] || job.state || "空闲";
  const total = Number(job.total || 0);
  const current = Number(job.current || 0);
  const detail = job.detail || job.message || "";
  $("#job-detail").textContent = total
    ? `${current}/${total}  ${detail}`
    : detail;
  const percent = total ? Math.min(100, Math.round(current * 100 / total)) : 0;
  $("#job-progress").style.width = percent + "%";
  $("#job-log").textContent = (job.logs || []).join("\n");
  $("#job-cancel").disabled = !["queued", "running"].includes(job.state);
  if (job.logs && job.logs.length) {
    const log = $("#job-log");
    log.scrollTop = log.scrollHeight;
  }
}

// ---------------------------------------------------------------------------
// 右键菜单
// ---------------------------------------------------------------------------
let ctxElement = null;

function hideContextMenu() {
  if (ctxElement) {
    ctxElement.remove();
    ctxElement = null;
  }
}

function showContextMenu(x, y, row) {
  hideContextMenu();
  const menu = document.createElement("div");
  menu.className = "ctx";
  menu.setAttribute("role", "menu");
  const item = (label, fn, disabled = false) => {
    const button = document.createElement("button");
    button.textContent = label;
    button.disabled = Boolean(disabled);
    button.addEventListener("click", () => {
      hideContextMenu();
      Promise.resolve(fn()).catch((error) => toast(error.message, true));
    });
    menu.appendChild(button);
  };
  const separator = () => menu.appendChild(document.createElement("hr"));

  item("版本与使用记录", () => openAsset(row.key));
  item("编辑", () => openEditor(row.key));
  item("删除", () => deleteEntry(row.key), false);
  separator();
  item("复制模型名", () => copyText(row.modelName || row.file || ""), !row.modelName && !row.file);
  item("复制 AutoV2", () => copyText(shortKey(row.key)), row.key.startsWith("pending:"));
  item("复制 AIR", () => copyText(row.AIR), !row.AIR);
  item("复制路径", () => copyText((row.paths || []).join("\n")), !(row.paths || []).length);
  separator();
  item("打开 Civitai 网页", () => window.open(row.url, "_blank", "noopener"), !row.url);
  item("在资源管理器中打开", () => reveal(row), !(row.paths || []).length);
  separator();
  item("重新查询此条", () => startJob("query_selected", { selected: [row.key], limit: 1 }),
    row.key.startsWith("pending:"));
  item(row.ignored ? "取消忽略" : "标记忽略", () => toggleIgnore(row));
  document.body.appendChild(menu);
  const rect = menu.getBoundingClientRect();
  menu.style.left = Math.max(4, Math.min(x, window.innerWidth - rect.width - 6)) + "px";
  menu.style.top = Math.max(4, Math.min(y, window.innerHeight - rect.height - 6)) + "px";
  ctxElement = menu;
}

async function copyText(text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制");
  } catch (error) {
    toast("复制失败：" + error.message, true);
  }
}

async function reveal(row) {
  const path = (row.paths || []).find(Boolean);
  if (!path) return;
  await api("reveal", { method: "POST", body: JSON.stringify({ path }) });
}

async function deleteEntry(key) {
  const row = byKey(key);
  if (!row) return;
  if (!confirm(`确定删除这条记录吗？\n\n${row.modelName || row.file || key}`)) return;
  await api("entry/" + enc(key), { method: "DELETE" });
  S.selected.delete(key);
  await loadAll();
  toast("已删除");
}

async function toggleIgnore(row) {
  const data = await api("entry/" + enc(row.key));
  const entry = data.entry;
  entry.ignored = !entry.ignored;
  await api("entry/" + enc(row.key), {
    method: "PUT", body: JSON.stringify({ entry }),
  });
  await loadAll();
  toast(entry.ignored ? "已标记忽略" : "已取消忽略");
}

// ---------------------------------------------------------------------------
// 编辑弹窗
// ---------------------------------------------------------------------------
function openModal(html, onMount) {
  const root = $("#modal-root");
  root.innerHTML = `<div class="modal-backdrop"><div class="modal">${html}</div></div>`;
  const backdrop = root.firstElementChild;
  backdrop.addEventListener("pointerdown", (event) => {
    if (event.target === backdrop) closeModal();
  });
  root.querySelectorAll("[data-close]").forEach((button) => {
    button.addEventListener("click", closeModal);
  });
  if (onMount) onMount(backdrop.querySelector(".modal"));
  return backdrop.querySelector(".modal");
}

function closeModal() {
  $("#modal-root").innerHTML = "";
}

function splitLines(text) {
  return String(text || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
}

function numberOrNull(value) {
  const text = String(value ?? "").trim();
  if (!text) return null;
  const number = Number(text);
  return Number.isFinite(number) ? number : null;
}

async function openEditor(key) {
  try {
    const data = await api("entry/" + enc(key));
    const entry = data.entry;
    const kind = entry.failedKind || "";
    const html = `
      <h3>编辑记录 · ${esc(shortKey(key))}</h3>
      <div class="grid2">
        <label class="field"><span>文件名（每行一个）</span>
          <textarea data-f="file" rows="3">${esc((entry.file || []).join("\n"))}</textarea></label>
        <label class="field"><span>本地路径（每行一个）</span>
          <textarea data-f="paths" rows="3">${esc((entry.paths || []).join("\n"))}</textarea></label>
        <label class="field"><span>版本名称</span><input data-f="versionName" value="${esc(entry.versionName)}"></label>
        <label class="field"><span>触发词（每行一个）</span><textarea data-f="trainedWords">${esc((entry.trainedWords || []).join("\n"))}</textarea></label>
        <label class="field"><span>模型名</span><input data-f="modelName" type="text" value="${esc(entry.modelName || "")}"></label>
        <label class="field"><span>AIR</span><input data-f="AIR" type="text" value="${esc(entry.AIR || "")}"></label>
        <label class="field"><span>modelId</span><input data-f="modelId" type="number" value="${esc(entry.modelId ?? "")}"></label>
        <label class="field"><span>modelVersionId</span><input data-f="modelVersionId" type="number" value="${esc(entry.modelVersionId ?? "")}"></label>
        <label class="field"><span>URL</span><input data-f="url" type="text" value="${esc(entry.url || "")}"></label>
        <label class="field"><span>类型</span><input data-f="type" type="text" value="${esc(entry.type || "")}"></label>
        <label class="field"><span>baseModel</span><input data-f="baseModel" type="text" value="${esc(entry.baseModel || "")}"></label>
        <label class="field"><span>baseModelType</span><input data-f="baseModelType" type="text" value="${esc(entry.baseModelType || "")}"></label>
        <label class="field"><span>失败类型</span>
          <select data-f="failedKind">
            <option value="" ${kind ? "" : "selected"}>无</option>
            <option value="not_found" ${kind === "not_found" ? "selected" : ""}>未找到（404）</option>
            <option value="error" ${kind === "error" ? "selected" : ""}>查询失败（网络/限流）</option>
            <option value="no_air" ${kind === "no_air" ? "selected" : ""}>无 AIR</option>
          </select></label>
        <label class="field"><span>查询时间</span><input data-f="queriedAt" type="text" value="${esc(entry.queriedAt || "")}"></label>
        <label class="field"><span>最后尝试</span><input data-f="lastTriedAt" type="text" value="${esc(entry.lastTriedAt || "")}"></label>
        <label class="field"><span>错误信息</span><input data-f="error" type="text" value="${esc(entry.error || "")}"></label>
      </div>
      <div class="checkrow" style="margin-top:10px">
        <label><input data-f="failed" type="checkbox" ${entry.failed ? "checked" : ""}> failed</label>
        <label><input data-f="ignored" type="checkbox" ${entry.ignored ? "checked" : ""}> 忽略</label>
        <span class="hint">AutoV2：${esc(shortKey(key))}</span>
      </div>
      <details>
        <summary>原始 JSON</summary>
        <textarea class="json-box" data-json>${esc(JSON.stringify(entry, null, 2))}</textarea>
        <div class="actions">
          <button data-apply-json>从 JSON 应用到表单</button>
          <button data-copy-json>复制 JSON</button>
        </div>
      </details>
      <div class="modal-actions">
        <button data-close>取消</button>
        <button class="primary" data-save>保存</button>
      </div>`;
    const modal = openModal(html);
    const field = (name) => modal.querySelector(`[data-f="${name}"]`);
    const fill = (value) => {
      field("file").value = (value.file || []).join("\n");
      field("trainedWords").value = (value.trainedWords || []).join("\n");
      field("paths").value = (value.paths || []).join("\n");
      for (const name of ["versionName", "modelName", "AIR", "url", "type", "baseModel",
        "baseModelType", "queriedAt", "lastTriedAt", "error"]) {
        field(name).value = value[name] ?? "";
      }
      field("modelId").value = value.modelId ?? "";
      field("modelVersionId").value = value.modelVersionId ?? "";
      field("failedKind").value = value.failedKind || "";
      field("failed").checked = Boolean(value.failed);
      field("ignored").checked = Boolean(value.ignored);
      modal.querySelector("[data-json]").value = JSON.stringify(value, null, 2);
    };
    modal.querySelector("[data-apply-json]").addEventListener("click", () => {
      try {
        fill(JSON.parse(modal.querySelector("[data-json]").value));
        toast("已应用到表单");
      } catch (error) {
        toast("JSON 格式错误：" + error.message, true);
      }
    });
    modal.querySelector("[data-copy-json]").addEventListener("click", () => {
      copyText(modal.querySelector("[data-json]").value);
    });
    modal.querySelector("[data-save]").addEventListener("click", async () => {
      const updated = JSON.parse(JSON.stringify(entry));
      updated.file = splitLines(field("file").value);
      updated.trainedWords = [...new Set(splitLines(field("trainedWords").value))];
      if (JSON.stringify(updated.trainedWords) !== JSON.stringify(entry.trainedWords || [])) {
        updated.wordsSource = updated.trainedWords.length ? "手动填写" : "";
      }
      updated.paths = splitLines(field("paths").value);
      for (const name of ["versionName", "modelName", "AIR", "url", "type", "baseModel",
        "baseModelType", "error"]) {
        updated[name] = field(name).value.trim() || null;
      }
      updated.modelId = numberOrNull(field("modelId").value);
      updated.modelVersionId = numberOrNull(field("modelVersionId").value);
      updated.queriedAt = field("queriedAt").value.trim() || null;
      updated.lastTriedAt = field("lastTriedAt").value.trim() || null;
      updated.failedKind = field("failedKind").value || null;
      updated.failed = field("failed").checked;
      updated.ignored = field("ignored").checked;
      try {
        await api("entry/" + enc(key), {
          method: "PUT", body: JSON.stringify({ entry: updated }),
        });
        closeModal();
        await loadAll();
        if (!$("#tab-assets").hidden) openAsset(key);
        toast("已保存");
      } catch (error) {
        toast("保存失败：" + error.message, true);
      }
    });
  } catch (error) {
    toast("读取记录失败：" + error.message, true);
  }
}

// ---------------------------------------------------------------------------
// 扫描弹窗
// ---------------------------------------------------------------------------
function openScanModal() {
  const scan = (S.config && S.config.scan) || {};
  const extensions = (scan.extensions || []).join(",");
  const html = `
    <h3>扫描登记</h3>
    <div class="grid2">
      <label class="field"><span>目录（留空 = 使用设置的模型类别目录）</span>
        <input id="scan-folder" type="text" placeholder="留空则扫描 ComfyUI 注册的 diffusion_models / checkpoints / loras"></label>
      <label class="field"><span>后缀（逗号分隔，留空用设置）</span>
        <input id="scan-ext" type="text" value="${esc(extensions)}"></label>
    </div>
    <div class="checkrow" style="margin-top:10px">
      <label><input id="scan-recursive" type="checkbox" checked> 递归子目录</label>
      <span class="hint">只登记路径和文件名，不计算哈希。</span>
    </div>
    <div class="modal-actions">
      <button data-close>取消</button>
      <button class="primary" id="scan-start">开始扫描</button>
    </div>`;
  const modal = openModal(html);
  $("#scan-start", modal).addEventListener("click", async () => {
    const folder = $("#scan-folder", modal).value.trim();
    const extensions = $("#scan-ext", modal).value.trim();
    const recursive = $("#scan-recursive", modal).checked;
    closeModal();
    await startJob("scan", { folder, extensions, recursive });
  });
}

// ---------------------------------------------------------------------------
// PNG 注入
// ---------------------------------------------------------------------------
function injectParams(dryRun) {
  return {
    input: $("#inj-input").value.trim(),
    output: $("#inj-output").value.trim(),
    suffix: $("#inj-suffix").value.trim() || "_comfy",
    kinds: $("#inj-kinds").value.trim() || "model,lora",
    dry_run: dryRun,
    overwrite: $("#inj-overwrite").checked,
    include_disabled: $("#inj-disabled").checked,
    allow_api: $("#inj-api").checked,
    fix_prompt: $("#inj-fix-prompt").checked,
    fix_values: $("#inj-fix-values").checked,
  };
}

async function startInject(dryRun) {
  const params = injectParams(dryRun);
  if (!params.input) {
    toast("请先填写输入目录", true);
    return;
  }
  S.lastInject = params;
  await startJob("inject", params);
}

function renderInjectResult(result) {
  const summary = [
    `总计 ${result.total ?? 0}`,
    `成功 ${result.ok ?? 0}`,
    `跳过 ${result.skipped ?? 0}`,
    `失败 ${result.errors ?? 0}`,
    `提示词修复 ${result.prompt_fixed ?? 0}`,
  ].join(" · ");
  const mode = S.lastInject && S.lastInject.dry_run
    ? "预览（未写文件）" : "执行（已写输出）";
  $("#inj-summary").textContent = `${mode} · ${summary}`;
  const rows = (result.results || []).map((item) => {
    const st = INJECT_STATUS[item.status] || [item.status, ""];
    const pf = item.prompt_fix || {};
    const prompt = pf.repaired ? "已修复" : (pf.inlined ? `内联 ${pf.inlined}` : "—");
    const delta = (item.size_before && item.size_after)
      ? `${item.size_after - item.size_before >= 0 ? "+" : ""}${item.size_after - item.size_before} B`
      : "—";
    const reason = item.reason
      || (item.unresolved && item.unresolved.length
        ? item.unresolved.map((u) => `${u[0]} → ${u[1]}`).join("；")
        : "");
    return `<tr>
      <td><span class="ellipsis" title="${esc(item.file)}">${esc(item.file)}</span></td>
      <td><span class="status ${st[1]}">${esc(st[0])}</span></td>
      <td>${(item.airs || []).length}</td>
      <td>${esc(prompt)}</td>
      <td class="mono">${esc(delta)}</td>
      <td><span class="ellipsis" title="${esc(reason)}">${esc(reason)}</span></td>
    </tr>`;
  });
  $("#inj-rows").innerHTML = rows.join("") ||
    `<tr><td colspan="6" class="hint">没有结果</td></tr>`;
}

// ---------------------------------------------------------------------------
// 工作流整备
// ---------------------------------------------------------------------------
async function startWorkflowStrip() {
  const input = $("#wf-strip-input").value.trim();
  if (!input) {
    toast("请先填写要清洗的图片或目录", true);
    return;
  }
  await startJob("workflow_strip", {
    input,
    output: $("#wf-strip-output").value.trim(),
    in_place: $("#wf-strip-inplace").checked,
    overwrite: $("#wf-strip-overwrite").checked || $("#wf-strip-inplace").checked,
    recursive: $("#wf-strip-recursive").checked,
  });
}

async function startWorkflowSwap() {
  const source = $("#wf-swap-source").value.trim();
  const target = $("#wf-swap-target").value.trim();
  if (!source || !target) {
    toast("请填写源图和目标图", true);
    return;
  }
  if (source === target) {
    toast("源图和目标图不能相同", true);
    return;
  }
  await startJob("workflow_swap", {
    source,
    target,
    output: $("#wf-swap-output").value.trim(),
    in_place: $("#wf-swap-inplace").checked,
    overwrite: $("#wf-swap-overwrite").checked || $("#wf-swap-inplace").checked,
  });
}

function renderWorkflowResult(result) {
  const rows = result.results || [];
  const summary = [
    `总计 ${result.total ?? rows.length}`,
    `完成 ${result.ok ?? 0}`,
    `跳过 ${result.skipped ?? 0}`,
    `失败 ${result.errors ?? 0}`,
  ].join(" · ");
  const label = result.kind === "swap" ? "工作流调换" : "工作流清洗";
  $("#wf-summary").textContent = `${label} · ${summary}`;
  $("#wf-rows").innerHTML = rows.map((item) => {
    const st = WORKFLOW_STATUS[item.status] || [item.status, ""];
    const delta = (item.size_before && item.size_after)
      ? `${item.size_after - item.size_before >= 0 ? "+" : ""}${item.size_after - item.size_before} B`
      : "—";
    const title = item.source ? `源图：${item.source}\n目标：${item.file}` : item.file;
    return `<tr>
      <td><span class="ellipsis" title="${esc(title)}">${esc(item.file)}</span></td>
      <td><span class="ellipsis" title="${esc(item.output || "")}">${esc(item.output || "—")}</span></td>
      <td><span class="status ${st[1]}">${esc(st[0])}</span></td>
      <td class="mono">${esc(delta)}</td>
      <td><span class="ellipsis" title="${esc(item.reason || "")}">${esc(item.reason || "")}</span></td>
    </tr>`;
  }).join("") || `<tr><td colspan="5" class="hint">没有结果</td></tr>`;
}

// ---------------------------------------------------------------------------
// 视频转 PNG
// ---------------------------------------------------------------------------
function videoMode() {
  const el = document.querySelector('input[name="vid-mode"]:checked');
  return el ? el.value : "copy";
}

async function startVideoConvert(dryRun) {
  const input = $("#vid-input").value.trim();
  if (!input) {
    toast("请先填写视频文件或目录", true);
    return;
  }
  const params = {
    input,
    output: $("#vid-output").value.trim(),
    mode: videoMode(),
    frame_seconds: Number($("#vid-seconds").value) || 0,
    max_edge: Number($("#vid-max-edge").value) || 0,
    overwrite: $("#vid-overwrite").checked,
    dry_run: dryRun,
  };
  S.lastVideo = params;
  await startJob("video_to_png", params);
}

function renderVideoResult(result) {
  const rows = result.results || [];
  const modeLabel = { none: "只转换", inplace: "就地注入", copy: "另存注入版" };
  const summary = [
    modeLabel[result.mode] || result.mode || "",
    `总计 ${result.total ?? rows.length}`,
    `完成 ${result.ok ?? 0}`,
    `跳过 ${result.skipped ?? 0}`,
    `失败 ${result.errors ?? 0}`,
  ].filter(Boolean).join(" · ");
  const dry = Boolean(result.dry_run ?? (S.lastVideo && S.lastVideo.dry_run));
  $("#vid-summary").textContent =
    `${dry ? "预览（未写文件）" : "执行（已写输出）"} · ${summary}`;
  $("#vid-rows").innerHTML = rows.map((item) => {
    const st = VIDEO_STATUS[item.status] || [item.status, ""];
    const outs = (item.outputs && item.outputs.length)
      ? item.outputs : [item.output || "—"];
    const names = outs.map((path) => String(path).split(/[\\/]/).pop());
    const reason = item.reason || (item.unresolved && item.unresolved.length
      ? item.unresolved.map((u) => `${u[0]} → ${u[1]}`).join("；") : "");
    return `<tr>
      <td><span class="ellipsis" title="${esc(item.file)}">${esc(item.file)}</span></td>
      <td><span class="ellipsis" title="${esc(outs.join("\n"))}">${esc(names.join(" + "))}</span></td>
      <td><span class="status ${st[1]}">${esc(st[0])}</span></td>
      <td>${item.workflow_nodes ?? 0}</td>
      <td>${item.width ? `${item.width}×${item.height}` : "—"}</td>
      <td>${(item.airs || []).length}</td>
      <td><span class="ellipsis" title="${esc(reason)}">${esc(reason)}</span></td>
    </tr>`;
  }).join("") || `<tr><td colspan="7" class="hint">没有结果</td></tr>`;
}

// ---------------------------------------------------------------------------
// 目录选择
// ---------------------------------------------------------------------------
async function openBrowse(inputId, accept = "dir") {
  const input = document.getElementById(inputId);
  let current = (input && input.value.trim()) || "";
  if (/\.(png|jpe?g|webp|mp4|webm|mkv|mov|m4v|avi)$/i.test(current)) {
    current = current.replace(/[\\/][^\\/]+$/, "");
  }
  const render = async (path) => {
    const query = accept === "dir" ? "" : `&files=1&accept=${encodeURIComponent(accept)}`;
    const data = await api("browse?path=" + enc(path) + query);
    const dirs = data.dirs || [];
    const images = data.files || [];
    const icon = accept === "video" ? "🎬" : "🖼";
    const html = `
      <h3>选择${accept === "dir" ? "目录" : "文件或目录"}</h3>
      <div class="mono hint">${esc(data.path)}</div>
      <div class="dir-list">
        ${data.parent ? `<button data-go="${esc(data.parent)}">⬆ 上一级</button>` : ""}
        ${images.map((name) => `<button data-file="${esc(name)}">${icon} ${esc(name)}</button>`).join("")}
        ${dirs.map((name) => {
          const next = data.path.replace(/[\\/]+$/, "") +
            (data.path.includes("\\") ? "\\" : "/") + name;
          return `<button data-go="${esc(next)}">📁 ${esc(name)}</button>`;
        }).join("")}
      </div>
      <div class="modal-actions">
        <button data-close>取消</button>
        <button class="primary" data-pick>选择当前目录</button>
      </div>`;
    const modal = openModal(html);
    modal.querySelectorAll("[data-go]").forEach((button) => {
      button.addEventListener("click", () => render(button.dataset.go));
    });
    modal.querySelectorAll("[data-file]").forEach((button) => {
      button.addEventListener("click", () => {
        if (input) {
          input.value = joinPath(data.path, button.dataset.file);
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        closeModal();
      });
    });
    modal.querySelector("[data-pick]").addEventListener("click", () => {
      if (input) {
        input.value = data.path;
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
      closeModal();
    });
  };
  try {
    await render(current);
  } catch (error) {
    toast("浏览目录失败：" + error.message, true);
  }
}

// ---------------------------------------------------------------------------
// 设置
// ---------------------------------------------------------------------------
const CATEGORY_LABELS = {
  diffusion_models: "diffusion_models",
  checkpoints: "checkpoints",
  loras: "loras",
  vae: "vae",
  text_encoders: "text_encoders",
  controlnet: "controlnet",
  upscale_models: "upscale_models",
};

const EXTENSION_OPTIONS = [".safetensors", ".ckpt", ".pt", ".pth", ".bin",
  ".gguf", ".sft", ".onnx", ".pkl"];

function joinPath(root, child) {
  if (!root) return "";
  return String(root).replace(/[\\/]+$/, "")
    + (String(root).includes("\\") ? "\\" : "/") + child;
}

function updateModelsPreview() {
  const root = $("#cfg-comfyui-root") ? $("#cfg-comfyui-root").value.trim() : "";
  const models = root ? joinPath(root, "models") : "";
  if ($("#cfg-models-root")) $("#cfg-models-root").value = models;
}

async function loadConfig() {
  try {
    const data = await api("config");
    S.config = data.config;
    renderConfig();
  } catch (error) {
    toast("读取设置失败：" + error.message, true);
  }
}

function renderConfig() {
  if (!S.config) return;
  const cfg = S.config;
  $("#cfg-db").value = cfg.db_path || "";
  $("#cfg-api").value = cfg.api_base || "";
  $("#cfg-comfyui-root").value = cfg.comfyui_root || "";
  updateModelsPreview();
  $("#cfg-timeout").value = cfg.request_timeout ?? 20;
  $("#cfg-retries").value = cfg.query_retries ?? 3;
  $("#cfg-delay").value = cfg.query_delay ?? 1;
  $("#cfg-429").value = cfg.max_consecutive_429 ?? 3;
  $("#cfg-hash-cache").value = cfg.hash_cache || "";
  $("#cfg-seed-cache").value = cfg.seed_hash_cache_from || "";
  $("#cfg-backup-keep").value = cfg.backup_keep ?? 10;
  $("#cfg-output-subdir").value = (cfg.inject && cfg.inject.output_subdir) || "add_data";
  $("#cfg-suffix").value = (cfg.inject && cfg.inject.suffix) || "_comfy";
  $("#cfg-kinds").value = (cfg.inject && cfg.inject.kinds) || "model,lora";
  $("#cfg-allow-remote").checked = Boolean(cfg.allow_remote);

  const scan = cfg.scan || {};
  const cats = new Set(scan.categories || []);
  $("#cfg-categories").innerHTML = Object.entries(CATEGORY_LABELS)
    .map(([value, label]) => `<label><input type="checkbox" data-cat="${value}" ${cats.has(value) ? "checked" : ""}> ${label}</label>`)
    .join("");

  const exts = new Set(scan.extensions || []);
  $("#cfg-extensions").innerHTML = EXTENSION_OPTIONS
    .map((value) => `<label><input type="checkbox" data-ext="${value}" ${exts.has(value) ? "checked" : ""}> ${value}</label>`)
    .join("");
  const custom = [...exts].filter((value) => !EXTENSION_OPTIONS.includes(value));
  $("#cfg-ext-custom").value = custom.join(",");
  $("#cfg-extra-folders").value = (scan.extra_folders || []).join("\n");
}

async function saveConfig() {
  if (!S.config) return;
  const cfg = JSON.parse(JSON.stringify(S.config));
  const oldDb = cfg.db_path;
  cfg.db_path = $("#cfg-db").value.trim();
  if (oldDb !== cfg.db_path && !confirm("数据库路径已改变，保存后会立即加载新库。继续？")) return;
  cfg.api_base = $("#cfg-api").value.trim() || "https://civitai.red";
  cfg.comfyui_root = $("#cfg-comfyui-root").value.trim();
  cfg.request_timeout = Number($("#cfg-timeout").value) || 20;
  cfg.query_retries = Number($("#cfg-retries").value) || 0;
  cfg.query_delay = Number($("#cfg-delay").value) || 0;
  cfg.max_consecutive_429 = Number($("#cfg-429").value) || 3;
  cfg.hash_cache = $("#cfg-hash-cache").value.trim();
  cfg.seed_hash_cache_from = $("#cfg-seed-cache").value.trim();
  cfg.backup_keep = Number($("#cfg-backup-keep").value) || 0;
  cfg.allow_remote = $("#cfg-allow-remote").checked;
  cfg.inject = cfg.inject || {};
  cfg.inject.output_subdir = $("#cfg-output-subdir").value.trim() || "add_data";
  cfg.inject.suffix = $("#cfg-suffix").value.trim() || "_comfy";
  cfg.inject.kinds = $("#cfg-kinds").value.trim() || "model,lora";
  cfg.scan = cfg.scan || {};
  cfg.scan.categories = $$("#cfg-categories [data-cat]")
    .filter((el) => el.checked).map((el) => el.dataset.cat);
  const exts = $$("#cfg-extensions [data-ext]")
    .filter((el) => el.checked).map((el) => el.dataset.ext);
  for (const value of $("#cfg-ext-custom").value.split(",")) {
    const text = value.trim().toLowerCase();
    if (text && !exts.includes(text)) exts.push(text);
  }
  cfg.scan.extensions = exts;
  cfg.scan.extra_folders = splitLines($("#cfg-extra-folders").value);
  try {
    const data = await api("config", {
      method: "PUT", body: JSON.stringify({ config: cfg }),
    });
    S.config = data.config;
    renderConfig();
    await loadAll();
    toast("设置已保存");
  } catch (error) {
    toast("保存设置失败：" + error.message, true);
  }
}

// ---------------------------------------------------------------------------
// 体检
// ---------------------------------------------------------------------------
async function openHealth() {
  try {
    const data = await api("health");
    const issues = data.issues || [];
    const counts = issues.reduce((acc, issue) => {
      acc[issue.severity] = (acc[issue.severity] || 0) + 1;
      return acc;
    }, {});
    const html = `
      <h3>数据库体检</h3>
      <div class="hint">错误 ${counts.error || 0} · 警告 ${counts.warn || 0} · 提示 ${counts.info || 0}</div>
      <div style="margin-top:10px;max-height:55vh;overflow:auto;border:1px solid var(--border);border-radius:6px">
        ${issues.length ? issues.map((issue) => `<div class="issue">
          <span class="sev ${esc(issue.severity)}">[${esc(issue.severity)}]</span>
          <b>${esc(shortKey(issue.key))}</b> ${esc(issue.message)}
          <div class="hint">${esc(issue.suggestion || "")}</div>
        </div>`).join("") : `<div class="issue hint">没有发现问题。</div>`}
      </div>
      <div class="modal-actions"><button data-close>关闭</button></div>`;
    openModal(html);
  } catch (error) {
    toast("体检失败：" + error.message, true);
  }
}

// ---------------------------------------------------------------------------
// 事件绑定
// ---------------------------------------------------------------------------
let assetRows = [], assetLimit = 200, assetView = "work", expandGroups = null;
const roles = {checkpoint:"主模型", diffusionmodel:"扩散模型", lora:"LoRA", textencoder:"文本编码器", vae:"VAE", controlnet:"ControlNet", upscaler:"放大模型"};
const basename = path => String(path || "").split(/[\\/]/).pop();
const sizeText = n => (n / 1048576).toFixed(1) + " MiB";
const pathButton = p => `<button data-locate="${esc(p)}">打开目录</button> <button data-copy-path="${esc(p)}">复制路径</button>`;

function showReferences() {
  const query = $("#asset-search").value.toLowerCase().trim();
  const state = $("#asset-filter").value;
  const main = $("#asset-main").checked;
  const rows = assetRows.filter(r => (!state || r.state === state) &&
    (!main || ["checkpoint","diffusionmodel","lora"].includes(r.kind)) &&
    [r.source, r.model, r.key, byKey(r.key)?.modelName].some(v => String(v || "").toLowerCase().includes(query)));
  $("#asset-total").textContent = `${rows.length} 条引用 · ${new Set(rows.map(r => r.source)).size} 个文件`;
  const flat = assetView === "list", work = assetView === "work";
  for (const b of $$("[data-view]")) b.setAttribute("aria-pressed", String(b.dataset.view === assetView));
  for (const id of ["expand-all","collapse-all","asset-groups"]) $("#" + id).hidden = flat;
  $("#asset-list").hidden = !flat;
  const groups = new Map();
  if (!flat) for (const row of rows) {
    const key = work ? row.source : row.key || row.model;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(row);
  }
  const count = flat ? rows.length : groups.size;
  $("#asset-more").hidden = count <= assetLimit;
  $("#asset-more").textContent = `显示更多（剩余 ${Math.max(0,count - assetLimit)}）`;
  $("#asset-rows").innerHTML = flat ? rows.slice(0, assetLimit).map(r =>
    `<tr><td>${esc(r.state)}</td><td>${esc(r.model)}</td><td>${esc(r.key)}</td><td>${esc(r.source)}</td></tr>`).join("") : "";
  const container = $("#asset-groups");
  container.innerHTML = "";
  if (flat) return;
  const root = $("#asset-folder").value;
  for (const [,items] of [...groups].slice(0,assetLimit)) {
    const first = items[0], title = work ? first.source : first.model;
    const label = work ? title : byKey(first.key)?.modelName || title;
    const total = work ? items.length : new Set(items.map(r => r.source)).size;
    const details = document.createElement("details");
    const problem = items.filter(r => r.state !== "已匹配").length;
    details.innerHTML = `<summary><b>${esc(work && root && label.startsWith(root) ? label.slice(root.length).replace(/^[\\/]/,"") : label)}</b>
      ${work ? "" : esc(first.key)} · ${total} ${work ? "条引用" : "个文件"} ${problem ? `<em>${problem} 条待核对</em>` : ""}</summary>`;
    details.ontoggle = () => {
      if (!details.open || details.children.length > 1) return;
      const body = document.createElement("div");
      body.innerHTML = (work ? pathButton(title) : "") + items.map(r =>
        `<div class="ref-line"><strong>${esc(roles[r.kind] || r.kind)}</strong>
        <span>${esc(work ? r.model : r.source)}</span>
        <span>${esc(r.state)} · ${esc(r.key)}</span>${work ? "" : pathButton(r.source)}</div>`).join("");
      details.append(body);
    };
    container.append(details);
    details.open = expandGroups ?? (work && count <= 200);
  }
}

function openAsset(key) {
  $('nav.tabs button[data-tab="assets"]').click();
  startJob("assets", {mode: "detail", key});
}

function renderVersion(data, info) {
  const versions = data.versions.map(v => ({file: byKey(v.key)?.file, exists: byKey(v.key)?.pathExists, ...v}));
  const current = versions.find(v => v.key === data.key);
  const words = data.words || [];
  const uses = new Set((data.history?.rows || []).filter(r => r.key === data.key).map(r => r.source)).size;
  const label = v => v.name || (v.file || "").replace(/\.[^.]+$/, "") || v.id || v.key;
  $("#asset-status").textContent = data.history ? "引用快照 " + data.history.time : "尚未扫描作品";
  info.innerHTML = `<div class="version-panel">
    <div>${data.image ? '<img alt="本地模型预览" src="data:image/jpeg;base64,' + data.image + '">' : "暂无本地预览"}</div>
    <div><h2>${esc(data.name || current.file || data.key)}</h2>
    <p>${esc(data.modelType || "未知类型")} · ${esc(data.base || "未知基座")} · 当前快照 ${uses} 个作品</p>
    <h3>模型版本</h3>${versions.map(v =>
      `<button data-version="${esc(v.key)}" class="${v.key === data.key ? "primary" : ""}" title="${esc(v.file)}">${esc(label(v))}${v.exists ? "" : " · 路径失效"}</button>`).join(" ")}
    <p>${esc(current.path || current.file || "无路径")}</p>
    <p>版本 ID ${esc(current.id || "—")} · AutoV2 ${esc(data.key)}</p>
    <h3>触发词 ${words.length ? "· " + esc(data.source || "已有记录") : ""}</h3>
    ${words.map(w => `<button data-word="${esc(w)}" title="点击复制">${esc(w)}</button>`).join(" ") ||
       (data.checked ? "已查询，无触发词" : "暂无，可在模型库补全或手动填写")}
    <p><button id="asset-edit">编辑当前版本</button> ${current.exists && current.path ? pathButton(current.path) : ""}
    ${data.url && /^https?:\/\//i.test(data.url) ? `<a href="${esc(data.url)}" target="_blank" rel="noopener noreferrer">Civitai ↗</a>` : ""}</p></div></div>`;
  $$("[data-version]", info).forEach(b => b.onclick = () => openAsset(b.dataset.version));
  $$("[data-word]", info).forEach(b => b.onclick = () => copyText(b.dataset.word));
  $("#asset-edit").onclick = () => openEditor(data.key);
}

function renderAssets(data) {
  if (data.metadata) {
    const report = $("#metadata-report");
    report.hidden = false;
    report.open = !!data.errors.length;
    $("summary",report).textContent = `检查 ${data.checked} / ${data.total} · 补全 ${data.filled} 条 · 失败 ${data.errors.length} 条`;
    $("pre",report).textContent = data.errors.join("\n") || "未覆盖已有版本名或触发词。";
    return;
  }
  const info = $("#asset-info"), link = $("#asset-link");
  link.hidden = true;
  $("#asset-errors").textContent = (data.errors || data.history?.errors || []).join("\n");
  if (data.rows || data.versions) {
    const history = data.rows ? data : data.history;
    info.hidden = !data.versions;
    if (data.versions) renderVersion(data, info);
    else $("#asset-status").textContent = `${data.time} · 已扫描 ${data.count} 个文件，读取失败 ${data.errors.length} 个`;
    assetRows = history?.rows || [];
    $("#asset-folder").value = history?.folder || "";
    $("#asset-search").value = data.key || "";
    $("#asset-filter").value = "";
    $("#asset-main").checked = false;
    assetLimit = 200;
    expandGroups = null;
    showReferences();
    return;
  }
  const links = Object.entries(data.links);
  $("#asset-status").textContent = `检查 ${data.count} 个模型 · 重复 ${data.duplicates.length} 组 · ${data.linked ? "已补登记" : "可补登记"} ${links.length} 个` +
    (data.extra ? " · 重复副本约 " + sizeText(data.extra) : "");
  const groups = data.groups || data.duplicates.map(paths => ({paths}));
  info.innerHTML = links.map(([key, path]) => {
    const move = data.moves?.[key];
    return `<article><strong>${esc(move?.name || basename(path))}</strong> · AutoV2 ${esc(key)}
      <p>原路径　${esc(move?.old?.join(" / ") || "未记录")}</p><p>新路径　${esc(path)} ${pathButton(path)}</p></article>`;
  }).join("") + groups.map((g,i) =>
    `<details><summary>重复组 ${i+1} · ${g.paths.length} 条路径 ${g.sha256 ? `· 每份 ${sizeText(g.size)} · 独立文件 ${g.copies} 个 · 重复副本约 ${sizeText(g.extra)}` : ""}</summary>
    ${g.sha256 ? `<p class="mono">SHA256　${esc(g.sha256)}</p>` : ""}
    ${g.paths.map(p => `<p>${esc(p)} ${pathButton(p)}</p>`).join("")}</details>`).join("");
  info.hidden = !info.innerHTML;
  link.hidden = !links.length || data.linked;
  link.onclick = () => {
    if (confirm(`为以上 ${links.length} 个 AutoV2 记录添加新路径？将备份数据库并保留旧路径。`))
      startJob("assets", {mode: "link", links: data.links});
  };
}

function bindAssets() {
  const pref = "horizontalSight.assetView";
  try {
    const saved = localStorage.getItem(pref);
    if (["work","model","list"].includes(saved)) assetView = saved;
  } catch {}
  for (const b of $$("[data-view]")) b.onclick = () => {
    assetView = b.dataset.view;
    try { localStorage.setItem(pref,assetView); } catch {}
    expandGroups = null;
    assetLimit = 200;
    showReferences();
  };
  for (const id of ["expand-all","collapse-all"]) $("#" + id).onclick = () => {
    expandGroups = id === "expand-all";
    for (const d of $$("#asset-groups details")) d.open = expandGroups;
  };
  $("#tab-assets").addEventListener("click", e => {
    const b = e.target.closest("button");
    if (b?.dataset.locate) reveal({paths:[b.dataset.locate]}).catch(err => toast(err.message,true));
    if (b?.dataset.copyPath) copyText(b.dataset.copyPath);
  });
  $("#asset-audit").onclick = () => startJob("assets", {mode: "audit"});
  $("#asset-scan").onclick = () => {
    const folder = $("#asset-folder").value.trim();
    if (!folder) return toast("请选择作品目录", true);
    startJob("assets", {mode: "usage", folder});
  };
  $("#asset-history").onclick = () => startJob("assets", {mode: "history"});
  $("#asset-more").onclick = () => { assetLimit += 200; showReferences(); };
  $("#asset-main").onchange = $("#asset-filter").onchange = $("#asset-search").oninput = () => { assetLimit = 200; showReferences(); };
  showReferences();
}


function bind() {
  bindAssets();
  bindFilters();
  $$("nav.tabs button").forEach((button) => {
    button.addEventListener("click", () => {
      $$("nav.tabs button").forEach((b) => b.classList.toggle("active", b === button));
      for (const section of $$("main > section")) {
        section.hidden = section.id !== "tab-" + button.dataset.tab;
      }
    });
  });
  if (location.hash === "#inject") {
    const button = $('nav.tabs button[data-tab="inject"]');
    if (button) button.click();
  }
  if (location.hash === "#workflow") {
    const button = $('nav.tabs button[data-tab="workflow"]');
    if (button) button.click();
  }
  if (location.hash === "#video") {
    const button = $('nav.tabs button[data-tab="video"]');
    if (button) button.click();
  }

  $("#btn-refresh").addEventListener("click", loadAll);
  $("#btn-health").addEventListener("click", openHealth);

  bindFilterText($("#f-q"), "q");
  $("#f-type").addEventListener("change", (event) => {
    S.filters.type = event.target.value; S.page = 1; renderTable();
  });
  $("#f-base").addEventListener("change", (event) => {
    S.filters.base = event.target.value; S.page = 1; renderTable();
  });
  $("#f-status").addEventListener("change", (event) => {
    S.filters.status = event.target.value; S.page = 1; renderTable();
  });
  bindFilterText($("#f-path"), "path");
  $("#btn-path-browse").addEventListener("click", () => openBrowse("f-path"));
  $("#btn-path-clear").addEventListener("click", () => {
    S.filters.path = "";
    $("#f-path").value = "";
    S.page = 1;
    renderTable();
  });
  $("#f-existing").addEventListener("change", (event) => {
    S.filters.existing = event.target.checked; S.page = 1; renderTable();
  });

  $$("#tab-models thead th[data-sort]").forEach((th) => {
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      if (S.sort.key === key) S.sort.dir *= -1;
      else { S.sort.key = key; S.sort.dir = 1; }
      renderTable();
    });
  });

  $("#rows").addEventListener("click", (event) => {
    const checkbox = event.target.closest("input[data-select]");
    if (checkbox) {
      toggleSelect(checkbox.dataset.select, checkbox.checked);
      return;
    }
    const button = event.target.closest("button[data-act]");
    if (!button) return;
    const tr = button.closest("tr[data-key]");
    const row = tr && byKey(tr.dataset.key);
    if (!row) return;
    if (button.dataset.act === "edit") openEditor(row.key);
    else if (button.dataset.act === "url") window.open(row.url, "_blank", "noopener");
    else if (button.dataset.act === "menu") {
      const rect = button.getBoundingClientRect();
      showContextMenu(rect.left, rect.bottom, row);
    }
  });

  $("#rows").addEventListener("contextmenu", (event) => {
    const tr = event.target.closest("tr[data-key]");
    if (!tr) return;
    event.preventDefault();
    const row = byKey(tr.dataset.key);
    if (row) showContextMenu(event.clientX, event.clientY, row);
  });

  document.addEventListener("pointerdown", (event) => {
    if (!event.target.closest(".ctx")) hideContextMenu();
  });
  document.addEventListener("scroll", hideContextMenu, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      hideContextMenu();
      closeModal();
    }
  });

  $("#check-all").addEventListener("change", (event) => {
    for (const key of pageKeys()) toggleSelect(key, event.target.checked);
  });
  $("#page-prev").addEventListener("click", () => { S.page -= 1; renderTable(); });
  $("#page-next").addEventListener("click", () => { S.page += 1; renderTable(); });
  $("#page-size").addEventListener("change", (event) => {
    S.pageSize = Number(event.target.value) || 50; S.page = 1; renderTable();
  });

  $("#btn-scan").addEventListener("click", openScanModal);
  $("#btn-verify").addEventListener("click", () => startJob("verify"));
  $("#btn-hash-inc").addEventListener("click", () => startJob("hash_inc"));
  $("#btn-hash-full").addEventListener("click", () => {
    if (!confirm("全量校验会遍历所有有路径的记录；命中缓存时不会重读文件。继续？")) return;
    startJob("hash_full");
  });
  const queryLimit = () => Number($("#query-limit").value) || 0;
  $("#btn-query-new").addEventListener("click", () => startJob("query_new", { limit: queryLimit() }));
  $("#btn-query-nf").addEventListener("click", () => startJob("query_not_found", { limit: queryLimit() }));
  $("#btn-query-fail").addEventListener("click", () => startJob("query_failed", { limit: queryLimit() }));

  $("#btn-bulk-query").addEventListener("click", () => {
    const selected = [...S.selected];
    if (!selected.length) return;
    startJob("query_selected", { selected, limit: selected.length });
  });
  $("#btn-bulk-delete").addEventListener("click", async () => {
    const selected = [...S.selected];
    if (!selected.length) return;
    if (!confirm(`确定删除选中的 ${selected.length} 条记录吗？`)) return;
    for (const key of selected) {
      try { await api("entry/" + enc(key), { method: "DELETE" }); }
      catch (error) { toast(`删除 ${shortKey(key)} 失败：${error.message}`, true); }
    }
    S.selected.clear();
    await loadAll();
  });

  $("#job-cancel").addEventListener("click", async () => {
    if (!S.jobId) return;
    try { await api("jobs/" + enc(S.jobId) + "/cancel", { method: "POST" }); }
    catch (error) { toast(error.message, true); }
  });
  $("#job-hide").addEventListener("click", () => { $("#job-panel").hidden = true; });

  $("#inj-preview").addEventListener("click", () => startInject(true));
  $("#inj-run").addEventListener("click", () => startInject(false));
  $("#vid-preview").addEventListener("click", () => startVideoConvert(true));
  $("#vid-run").addEventListener("click", () => startVideoConvert(false));
  $("#wf-strip-run").addEventListener("click", startWorkflowStrip);
  $("#wf-swap-run").addEventListener("click", startWorkflowSwap);
  $$("[data-browse]").forEach((button) => {
    button.addEventListener("click", () => openBrowse(
      button.dataset.browse,
      button.dataset.files === "1" ? (button.dataset.accept || "png") : "dir"));
  });

  $("#btn-save-config").addEventListener("click", saveConfig);
  $("#btn-reload-config").addEventListener("click", loadConfig);
  $("#cfg-comfyui-root").addEventListener("input", updateModelsPreview);
  $("#btn-detect-comfyui").addEventListener("click", () => {
    const detected = (S.state && S.state.comfyui_root)
      || (S.config && S.config.comfyui_root) || "";
    $("#cfg-comfyui-root").value = detected;
    updateModelsPreview();
    toast(detected ? "已填入从插件安装位置推断的根目录" : "没有推断出 ComfyUI 根目录，请手动填写");
  });
}

async function init() {
  bind();
  await loadAll();
  await loadConfig();
}

document.addEventListener("DOMContentLoaded", init);
