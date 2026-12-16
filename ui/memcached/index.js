// Memcached 控制台：只读概览与 KV 列表（写入走 11211 文本协议端口）。
import { api } from "../assets/api.js";
import { icon } from "../assets/icons.js";
import { esc, formatBytes, showError, spinner } from "../assets/ui.js";

const state = { root: null, ctx: null, prefix: "", items: [], overview: null };

export async function render(root, ctx) {
  state.root = root;
  state.ctx = ctx;
  root.innerHTML = spinner("读取 Memcached…");
  try {
    const [overview, listing] = await Promise.all([
      api.get("/api/memcached/overview"),
      api.get(`/api/memcached/items?limit=200${state.prefix ? `&prefix=${encodeURIComponent(state.prefix)}` : ""}`),
    ]);
    state.overview = overview;
    state.items = listing.items || [];
    draw(listing);
  } catch (error) {
    root.innerHTML = "";
    showError(error);
  }
  return {
    refresh: () => render(root, ctx),
    title: "Memcached",
    subtitle: "文本协议 · 只读 KV 列表",
  };
}

function numberText(value) {
  const number = Number(value) || 0;
  return number.toLocaleString("zh-CN");
}

function ttlText(ttl) {
  if (ttl < 0) return "永久";
  if (ttl < 60) return `${ttl}s`;
  if (ttl < 3600) return `${Math.floor(ttl / 60)}m`;
  return `${Math.floor(ttl / 3600)}h`;
}

function valuePreview(view) {
  if (!view) return "—";
  const text = view.text || "";
  if (view.binary) return `<span class="badge outline">binary</span> <span class="mono">${esc(view.base64.slice(0, 80))}</span>`;
  if (!text) return '<span class="muted">（空）</span>';
  return `<span class="mono">${esc(text.length > 120 ? `${text.slice(0, 120)}…` : text)}</span>`;
}

function draw(listing) {
  const root = state.root;
  const info = state.overview || {};
  root.innerHTML = `
    <div class="page-head">
      <div><h1 class="page-title">Memcached</h1>
        <p class="page-sub">文本协议（1.6 语义）· memcached.db 持久化 · 控制台只读</p></div>
      <div class="actions">
        <button class="btn" data-refresh>${icon("refresh-cw", 16)} 刷新</button>
      </div>
    </div>
    <div class="stat-grid">
      <div class="stat"><div class="stat-top"><span class="stat-label">Item 数</span><span class="stat-icon">${icon("database", 17)}</span></div>
        <div class="stat-value">${numberText(info.items)}</div><div class="stat-hint">未过期 key</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">Value 字节</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value">${formatBytes(info.bytes || 0)}</div><div class="stat-hint">仅 value 合计</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">Value 上限</span><span class="stat-icon">${icon("hard-drive", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(info.maxValueBytes || 0)}</div><div class="stat-hint">单条 value max_value_bytes</div></div>
      <div class="stat"><div class="stat-top"><span class="stat-label">数据文件</span><span class="stat-icon">${icon("layers", 17)}</span></div>
        <div class="stat-value" style="font-size:18px">${formatBytes(info.dataSize || 0)}</div><div class="stat-hint">${esc(info.dataFile || "memcached.db")} · WAL</div></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div><h2 class="card-title">KV 列表</h2>
          <p class="card-sub">只读预览 · 最多显示 ${listing.limit} 条 · 写入请用 set/add/incr 等协议命令（端口 ${info.port || 11211}）</p></div>
        <div class="actions">
          <input class="input" id="memcached-prefix" placeholder="按 key 前缀过滤" value="${esc(state.prefix)}" style="max-width:220px">
        </div>
      </div>
      <div class="card-body">
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>Key</th><th>Flags</th><th>Bytes</th><th>CAS</th><th>TTL</th><th>Value 预览</th></tr></thead>
            <tbody>
              ${state.items.map((item) => `
                <tr>
                  <td class="mono">${item.keyBinary ? `base64:${esc(item.keyBase64)}` : esc(item.key)}</td>
                  <td class="mono">${item.flags}</td>
                  <td class="mono">${numberText(item.bytes)}</td>
                  <td class="mono">${item.cas}</td>
                  <td class="mono">${ttlText(item.ttl)}</td>
                  <td>${valuePreview(item.value)}</td>
                </tr>`).join("") || `<tr><td colspan="6"><div class="empty">
                  <div class="empty-icon">${icon("database", 24)}</div>
                  <h3>还没有数据</h3>
                  <p>用 pymemcache 或 nc 执行 set key 0 0 N 写入第一条。</p></div></td></tr>`}
            </tbody>
          </table>
        </div>
        <p class="muted" style="font-size:12px;margin-top:10px">共 ${numberText(listing.total)} 条未过期 item，当前返回 ${listing.returned} 条。</p>
      </div>
    </div>`;
  root.querySelector("[data-refresh]").addEventListener("click", () => render(state.root, state.ctx));
  const input = root.querySelector("#memcached-prefix");
  if (input) {
    input.addEventListener("change", () => {
      state.prefix = input.value.trim();
      render(state.root, state.ctx);
    });
  }
}
