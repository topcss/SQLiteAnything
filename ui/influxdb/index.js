// InfluxDB 控制台（只读）：库 → measurement → tag/field 键与原始点预览。
// 写入与 InfluxQL 走 HTTP 端口的 /write 与 /query，控制台不做写入。
import { api, qs } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import { esc, formatBytes, formatNumber, showError, spinner } from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  overview: null,
  db: "",
  measurements: [],
  measurement: "",
  detail: null,
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  const data = await api.get("/api/influxdb/overview");
  state.overview = data;
  const databases = data.databases || [];
  if (!state.db || !databases.some((item) => item.name === state.db)) {
    state.db = databases[0]?.name || "";
  }
  await loadMeasurements();
  drawFrame();
  return {
    refresh: () => render(root, ctx),
    title: "InfluxDB",
    subtitle: "时序库 · line protocol / InfluxQL 子集（只读浏览）",
  };
}

function numberText(value) {
  return formatNumber(Number(value) || 0);
}

function fieldText(value) {
  if (value === null || value === undefined) return "null";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

// ---------------------------------------------------------------- 数据

async function loadMeasurements() {
  if (!state.db) {
    state.measurements = [];
    state.measurement = "";
    state.detail = null;
    return;
  }
  const data = await api.get(`/api/influxdb/measurements${qs({ db: state.db })}`);
  state.measurements = data.measurements || [];
  if (!state.measurement
      || !state.measurements.some((item) => item.name === state.measurement)) {
    state.measurement = state.measurements[0]?.name || "";
  }
  await loadDetail();
}

async function loadDetail() {
  if (!state.db || !state.measurement) {
    state.detail = null;
    return;
  }
  try {
    state.detail = await api.get("/api/influxdb/points" + qs({
      db: state.db, measurement: state.measurement, limit: 100, offset: 0,
    }));
  } catch (error) {
    state.detail = null;
    showError(error);
  }
}

// ---------------------------------------------------------------- 骨架

function drawFrame() {
  const root = state.root;
  const data = state.overview || {};
  const databases = data.databases || [];
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">InfluxDB</h1>
        <p class="page-sub">时序库 · 只读浏览：库 / measurement / tag 与 field 键 / 原始点</p></div>
      <div class="actions">
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">数据库</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${numberText(databases.length)}</div><div class="stat-hint">写不存在的库会自动建库</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">Measurement</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${numberText(data.measurements)}</div><div class="stat-hint">全部库合计</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据点</span><span class="stat-icon">${icon("activity", 17)}</span></div>
        <div class="stat-value">${numberText(data.points)}</div><div class="stat-hint">measurement + tags + 纳秒时间戳</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(data.dataSize)}</div>
        <div class="stat-hint">${esc(data.dataFile || "influxdb.db")}</div></div>
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">数据库</h2>
        <p class="card-sub">点选切换要浏览的库</p></div>
        <span class="card-meta">${databases.length} 个</span></div>
      <div class="card-body">
        <div class="list">
          ${databases.map((item) => `
            <button class="list-item ${item.name === state.db ? "active" : ""}" data-db="${esc(item.name)}">
              <span class="icon">${icon("database", 16)}</span>
              <span class="list-label">${esc(item.name)}</span>
              <span class="list-badge">${numberText(item.points)} 点 · ${numberText(item.measurements)} measurement</span>
            </button>`).join("")
            || `<div class="list-empty">还没有数据库；用 <code>POST /write?db=xxx</code> 写一条 line protocol 就会自动建库。</div>`}
        </div>
      </div>
    </div>
    <div class="split">
      <div class="card"><div class="card-head"><h2 class="card-title" style="font-size:14px">Measurements</h2>
        <span class="card-meta">${state.measurements.length} 个</span></div>
        <div id="influxdb-measurement-list" class="list"></div></div>
      <div id="influxdb-detail">${spinner("读取 measurement…")}</div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  root.querySelectorAll("[data-db]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.db = node.dataset.db;
      state.measurement = "";
      await loadMeasurements();
      drawFrame();
    });
  });
  drawMeasurementList();
  drawDetail();
}

function drawMeasurementList() {
  const holder = document.getElementById("influxdb-measurement-list");
  if (!holder) return;
  holder.innerHTML = state.measurements.map((item) => `
    <button class="list-item ${item.name === state.measurement ? "active" : ""}" data-measurement="${esc(item.name)}">
      <span class="icon">${icon("activity", 16)}</span>
      <span class="list-label">${esc(item.name)}</span>
      <span class="list-badge">${numberText(item.points)}</span>
    </button>`).join("")
    || `<div class="list-empty">这个库还没有 measurement。</div>`;
  holder.querySelectorAll("[data-measurement]").forEach((node) => {
    node.addEventListener("click", async () => {
      state.measurement = node.dataset.measurement;
      await loadDetail();
      drawMeasurementList();
      drawDetail();
    });
  });
}

// ---------------------------------------------------------------- 详情

function drawDetail() {
  const holder = document.getElementById("influxdb-detail");
  if (!holder) return;
  const meta = state.measurements.find((item) => item.name === state.measurement);
  const detail = state.detail;
  if (!meta || !detail) {
    holder.innerHTML = `<div class="card"><div class="empty">
      <div class="empty-icon">${icon("activity", 24)}</div>
      <h3>还没有 measurement</h3>
      <p>写一条 line protocol 后这里会出现 measurement、tag 键、field 键与原始点。</p></div></div>`;
    return;
  }
  const points = detail.points || [];
  const tagKeys = meta.tagKeys || [];
  const fieldKeys = meta.fieldKeys || [];
  const tagChips = tagKeys.length
    ? tagKeys.map((key) => `<span class="badge outline" style="margin:0 4px 4px 0">${esc(key)}</span>`).join("")
    : '<span class="muted">无 tag</span>';
  const fieldChips = fieldKeys.length
    ? fieldKeys.map((item) => `<span class="badge outline" style="margin:0 4px 4px 0">${esc(item.name)} · ${esc(item.type)}</span>`).join("")
    : '<span class="muted">无 field</span>';
  holder.innerHTML = `
    <div class="card">
      <div class="card-head"><div><h2 class="card-title">${esc(meta.name)}</h2>
        <p class="card-sub">${numberText(meta.points)} 个点 · 显示 ${points.length} 个（时间升序）</p></div>
        <div class="actions"><span class="badge success">${icon("check", 13)} ${esc(state.db)}</span></div></div>
      <div class="card-body">
        <dl class="kv">
          <dt>Tag 键</dt><dd>${tagChips}</dd>
          <dt>Field 键</dt><dd>${fieldChips}</dd>
        </dl>
      </div>
    </div>
    <div class="card">
      <div class="card-head"><div><h2 class="card-title" style="font-size:14px">点预览</h2>
        <p class="card-sub">只读前 100 个点；完整查询用 <code>GET /query?db=...&amp;q=SELECT ...</code></p></div>
        <span class="muted" style="font-size:12px">${points.length} / ${numberText(detail.total)}</span></div>
      <div class="table-wrap"><table class="table">
        <thead><tr><th>time</th><th>tags</th><th>fields</th></tr></thead>
        <tbody>${points.map((point) => `
          <tr>
            <td class="mono">${esc(point.timeText)}</td>
            <td class="mono">${esc(Object.keys(point.tags || {}).length ? JSON.stringify(point.tags) : "{}")}</td>
            <td class="mono">${esc(JSON.stringify(point.fields || {}))}</td>
          </tr>`).join("")}</tbody></table></div>
    </div>`;
}
