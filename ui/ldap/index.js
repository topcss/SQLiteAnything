// LDAP 控制台：只读条目浏览（DN / 属性 / 更新时间），写操作走 389 端口 LDAP 协议。
import { api, qs } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import {
  emptyState, esc, formatBytes, formatDate, formatNumber, showError, spinner,
} from "../assets/ui.js";

const state = {
  root: null,
  ctx: null,
  overview: {},
  entries: [],
  total: 0,
  filter: "",
};

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  root.innerHTML = spinner("读取 LDAP 目录…");
  try {
    const [overview, listing] = await Promise.all([
      api.get("/api/ldap/overview"),
      api.get("/api/ldap/entries" + qs({ limit: 500 })),
    ]);
    state.overview = overview || {};
    state.entries = listing.entries || [];
    state.total = listing.total || 0;
    drawFrame();
  } catch (error) {
    root.innerHTML = "";
    showError(error);
  }
  return {
    refresh: () => render(root, ctx),
    title: "LDAP",
    subtitle: "LDAP v3 目录 · BER 协议 · 单文件",
  };
}

function drawFrame() {
  const root = state.root;
  const overview = state.overview;
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">LDAP</h1>
        <p class="page-sub">LDAP v3 子集 · Bind / Search / Add / Modify / Delete / Compare · 只读条目浏览</p></div>
      <div class="actions">
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">条目数</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.entries || 0)}</div>
        <div class="stat-hint">entries 表总行数</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">在线连接</span><span class="stat-icon">${icon("network", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.connections || 0)}</div>
        <div class="stat-hint">${overview.running ? "ldap 服务正在监听" : "服务未在本进程运行"}</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">请求累计</span><span class="stat-icon">${icon("activity", 17)}</span></div>
        <div class="stat-value">${formatNumber(overview.requests || 0)}</div>
        <div class="stat-hint">accept ${formatNumber(overview.accepted || 0)} 次连接</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span><span class="stat-icon">${icon("server", 17)}</span></div>
        <div class="stat-value" style="font-size:22px">${formatBytes(overview.dataSize || 0)}</div>
        <div class="stat-hint">端口 ${overview.port || "—"} · ${esc(overview.dataFile || "ldap.db")}</div></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div><h2 class="card-title" style="font-size:14px">条目浏览</h2>
          <p class="card-sub">只读视图 · 命名上下文 ${esc(overview.namingContexts || "")} · 写入请通过 LDAP 协议</p></div>
        <span class="muted" style="font-size:12px">${formatNumber(state.total || 0)} 条</span>
      </div>
      <div class="card-body">
        <div class="field"><label>按 DN 过滤</label>
          <input class="input" id="ldap-filter" placeholder="cn=alice,dc=example,dc=com" autocomplete="off" value="${esc(state.filter)}">
        </div>
      </div>
      <div id="ldap-entries-body">${drawEntries()}</div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  const filterInput = root.querySelector("#ldap-filter");
  if (filterInput) filterInput.addEventListener("input", () => {
    state.filter = filterInput.value.trim().toLowerCase();
    const holder = document.getElementById("ldap-entries-body");
    if (holder) holder.innerHTML = drawEntries();
  });
}

function drawEntries() {
  const rows = state.entries.filter((entry) => {
    if (!state.filter) return true;
    if (entry.dn.toLowerCase().includes(state.filter)) return true;
    return Object.entries(entry.attributes || {}).some(([key, values]) =>
      `${key}=${(values || []).join(",")}`.toLowerCase().includes(state.filter));
  });
  if (!rows.length) {
    return emptyState({
      iconName: "key-round",
      title: state.filter ? "没有匹配的条目" : "还没有条目",
      text: "用 ldap3 / ldapsearch 连上 LDAP 端口，add 一个条目后回来刷新。",
    });
  }
  const body = rows.map((entry) => `
    <tr>
      <td class="mono" style="word-break:break-all">${esc(entry.dn)}</td>
      <td class="mono" style="font-size:12px;word-break:break-all">${esc(JSON.stringify(entry.attributes || {}))}</td>
      <td style="white-space:nowrap">${esc(formatDate(entry.updated || 0))}</td>
    </tr>`).join("");
  return `
    <div class="table-wrap">
      <table class="table">
        <thead><tr><th>DN</th><th>属性</th><th>更新时间</th></tr></thead>
        <tbody>${body}</tbody>
      </table>
    </div>`;
}
