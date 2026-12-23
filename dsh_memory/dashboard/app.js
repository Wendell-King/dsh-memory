/* dsh 记忆库 dashboard — vanilla JS, no external dependencies. */
(function () {
  "use strict";
  const $ = (s, root) => (root || document).querySelector(s);
  const $$ = (s, root) => Array.from((root || document).querySelectorAll(s));
  const G = window.MemoryGalaxy;
  const KINDS = G.KINDS, KIND_KEYS = G.KIND_KEYS;
  const BLOCK_LABEL = { core: "核心块", working: "工作块", episodic: "情节块", reference: "参考块" };
  const BLOCK_KEYS = Object.keys(BLOCK_LABEL);
  const LAYER_LABEL = {
    self: "自我层", user: "用户层", episodic: "情景层", procedural: "程序层",
    working: "工作层", relationship: "关系层", reference: "参考层",
  };
  const LAYER_KEYS = ["self", "user", "episodic", "procedural", "working", "relationship", "reference"];

  const state = {
    view: "galaxy",
    stats: null,
    graph: null,
    galaxy: null,
    days: 0,
    kindFilter: new Set(KIND_KEYS),
    memPage: 0, memLimit: 40, memTotal: 0,
    sessions: [],
    currentSession: null,
    refreshTimer: null,
    settings: null,
    agent: null,
    labKind: "",
  };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));
  }
  function fmtTime(ms) {
    if (!ms) return "—";
    const d = new Date(ms);
    const p = (n) => String(n).padStart(2, "0");
    return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  function fmtBytes(n) {
    if (!n) return "0 B";
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
  }
  function toast(msg) {
    const t = $("#toast");
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => t.classList.remove("show"), 2400);
  }
  async function api(path, opts) {
    const res = await fetch(path, opts);
    if (res.status === 401) { location.href = "/"; throw new Error("unauthorized"); }
    if (!res.ok) {
      let msg = res.status + " " + res.statusText;
      try { const j = await res.json(); msg = j.error || msg; } catch (e) {}
      throw new Error(msg);
    }
    return res.json();
  }
  function postJSON(path, body) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
  }
  function kindDot(kind) {
    const c = G.kindInfo(kind).color;
    return `<span class="mem-dot" style="background:${c};color:${c}"></span>`;
  }
  function kindOptions(includeAll) {
    return (includeAll ? `<option value="">全部类别</option>` : "") +
      KIND_KEYS.map((k) => `<option value="${k}">${KINDS[k].label} · ${k}</option>`).join("");
  }
  function blockLabel(b) { return BLOCK_LABEL[b] || b || "工作块"; }
  function blockOptions(includeAll) {
    return (includeAll ? `<option value="">全部记忆块</option>` : "") +
      BLOCK_KEYS.map((b) => `<option value="${b}">${BLOCK_LABEL[b]} · ${b}</option>`).join("");
  }

  // ------------------------------------------------------------ top stats
  async function loadStats() {
    try {
      const st = await api("/api/stats");
      state.stats = st;
      $("#topStats").innerHTML = [
        `<span class="pill">记忆<b>${st.total}</b></span>`,
        `<span class="pill">活跃<b>${st.active}</b></span>`,
        `<span class="pill">向量<b>${st.with_vector}</b></span>`,
        `<span class="pill">质量<b>${Number(st.quality_avg || 0).toFixed(2)}</b></span>`,
        `<span class="pill">替代<b>${st.superseded || 0}</b></span>`,
        `<span class="pill">注入 token<b>${st.inject_tokens || 0}</b></span>`,
      ].join("");
      return st;
    } catch (e) { console.warn(e); }
  }

  // ------------------------------------------------------------ navigation
  function switchView(name) {
    state.view = name;
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + name));
    $$("#nav button, #bottomNav button").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
    if (name === "galaxy") { ensureGalaxy(); loadGraph(); }
    else if (name === "agent") loadAgent();
    else if (name === "memories") loadMem(0);
    else if (name === "sessions") loadSessions();
    else if (name === "search") initLab();
    else if (name === "audit") loadAudit();
    else if (name === "settings") loadSettings();
    closeDrawer();
  }

  // ------------------------------------------------------------ galaxy
  function ensureGalaxy() {
    if (state.galaxy) { state.galaxy.resize(); return; }
    state.galaxy = G.create($("#galaxyCanvas"), {
      onSelect: (node) => openDetail(node.id),
      onTopViewChange: (on) => {
        const b = $("#toggleTop");
        if (b) b.classList.toggle("active", !!on);
      },
      onHover: (node, x, y) => {
        const tip = $("#galaxyTip");
        if (!node) { tip.style.display = "none"; return; }
        const info = G.kindInfo(node.kind);
        tip.innerHTML = `<b style="color:${info.color}">${esc(info.label)} · ${esc(node.scope_label || node.scope || "")}</b>` +
          esc((node.summary || "").slice(0, 120));
        tip.style.display = "block";
        tip.style.position = "fixed";
        tip.style.left = Math.min(window.innerWidth - 270, x + 14) + "px";
        tip.style.top = Math.min(window.innerHeight - 80, y + 14) + "px";
      },
    });
    window.__dshMemoryGalaxy = state.galaxy;
    renderKindChips();
    bindGalaxyControls();
  }
  function renderKindChips() {
    const box = $("#kindChips");
    if (!box) return;
    box.innerHTML = KIND_KEYS.map((k) =>
      `<button class="chip ${state.kindFilter.has(k) ? "on" : "off"}" data-kind="${k}">` +
      `<i style="background:${KINDS[k].color}"></i>${KINDS[k].label}</button>`
    ).join("");
    $$(".chip", box).forEach((b) => b.addEventListener("click", () => {
      const k = b.dataset.kind;
      if (state.kindFilter.has(k)) state.kindFilter.delete(k); else state.kindFilter.add(k);
      if (!state.kindFilter.size) KIND_KEYS.forEach((x) => state.kindFilter.add(x));
      b.classList.toggle("on", state.kindFilter.has(k));
      b.classList.toggle("off", !state.kindFilter.has(k));
      state.galaxy && state.galaxy.setKindFilter(state.kindFilter);
      renderGalaxyMeta();
    }));
  }
  function bindGalaxyControls() {
    const left = $("#galaxyLeft");
    const toggle = $("#galaxyPanelToggle");
    left.classList.add("collapsed");
    toggle.addEventListener("click", () => left.classList.toggle("collapsed"));
    $("#galaxySearch").addEventListener("input", (e) => {
      state.galaxy.setQuery(e.target.value);
    });
    $("#forgetSlider").addEventListener("input", (e) => {
      state.days = Number(e.target.value) || 0;
      const lbl = state.days === 0 ? "今天" : (state.days > 0 ? `+${state.days} 天后` : `${state.days} 天前`);
      $("#simLabel").textContent = lbl;
      state.galaxy.setDays(state.days);
      renderGalaxyMeta();
    });
    $("#toggleLabels").addEventListener("click", (e) => {
      const on = !e.currentTarget.classList.contains("active");
      e.currentTarget.classList.toggle("active", on);
      state.galaxy.setShowLabels(on);
    });
    $("#toggleTop").addEventListener("click", (e) => {
      const on = !e.currentTarget.classList.contains("active");
      e.currentTarget.classList.toggle("active", on);
      state.galaxy.setTopView(on);
    });
    $("#resetView").addEventListener("click", () => {
      state.galaxy.reset();
      $("#toggleTop").classList.remove("active");
      state.galaxy.setTopView(false);
    });
    $("#toggleLabels").classList.add("active");
  }
  async function loadGraph() {
    try {
      const data = await api("/api/graph?limit=6000");
      state.graph = data;
      if (!state.galaxy) ensureGalaxy();
      state.galaxy.setData(data.nodes, data.edges);
      state.galaxy.setDays(state.days);
      state.galaxy.setKindFilter(state.kindFilter);
      renderGalaxyMeta();
    } catch (e) { toast("加载星图失败：" + e.message); }
  }
  function renderGalaxyMeta() {
    const data = state.graph;
    if (!data) return;
    const nodes = data.nodes || [];
    const now = data.now || Date.now();
    const byKind = {}, byState = { vivid: 0, faded: 0, trace: 0, gone: 0 }, byScope = {}, byBlock = {};
    for (const n of nodes) {
      byKind[n.kind] = (byKind[n.kind] || 0) + 1;
      byBlock[n.block || "working"] = (byBlock[n.block || "working"] || 0) + 1;
      byState[G.stateOf(G.retentionAt(n, state.days, now))]++;
      const sc = n.scope_label || n.scope || "global";
      byScope[sc] = (byScope[sc] || 0) + 1;
    }
    const active = nodes.filter((n) => state.kindFilter.has(n.kind)).length;
    $("#galaxyStats").innerHTML = [
      ["星点", nodes.length], ["命中", active],
      ["核心", nodes.filter((n) => n.pinned || n.block === "core" || n.kind === "core").length],
      ["清晰", byState.vivid],
    ].map(([a, b]) => `<div class="gstat"><b>${b}</b><span>${a}</span></div>`).join("");
    $("#kindDist").innerHTML = KIND_KEYS.map((k) =>
      `<div class="kind-row"><i style="background:${KINDS[k].color}"></i>${KINDS[k].label}` +
      `<span class="n">${byKind[k] || 0}</span></div>`
    ).join("");
    $("#stateDist").innerHTML = Object.entries(byState).map(([k, v]) =>
      `<div><span>${G.STATE_LABEL[k]}</span><b>${v}</b></div>`
    ).join("");
    $("#blockDist").innerHTML = BLOCK_KEYS.map((b) =>
      `<div><span>${BLOCK_LABEL[b]}</span><b>${byBlock[b] || 0}</b></div>`
    ).join("");
    const scopes = Object.entries(byScope).sort((a, b) => b[1] - a[1]).slice(0, 8);
    $("#scopeDist").innerHTML = scopes.map(([s, n]) =>
      `<div class="srow"><span>${esc(s)}</span><span>${n}</span></div>`
    ).join("") || `<div class="empty">暂无数据</div>`;
    const st = state.stats || {};
    $("#galaxySource").innerHTML =
      `数据库 <b>${esc(st.home || "~/.dsh/memory")}</b><br>` +
      `嵌入 <b>${esc(st.embed_model || "lexical-only")}</b> · ${st.with_vector || 0} 条向量<br>` +
      `实体 <b>${st.entities || 0}</b> · 关联 <b>${st.links || 0}</b><br>` +
      `本地 LLM <b>${st.llm_model_exists ? "已就绪" : "未下载"}</b>`;
    $("#galaxyQuick").innerHTML =
      `<button class="btn small" id="gqRefresh">刷新</button>` +
      `<button class="btn small" id="gqHouse">整理</button>` +
      `<button class="btn small" id="gqSearch">检索</button>`;
    $("#gqRefresh").onclick = () => { loadStats(); loadGraph(); };
    $("#gqHouse").onclick = async () => {
      try { await postJSON("/api/housekeeping", {}); toast("已执行归档整理"); loadGraph(); }
      catch (e) { toast("整理失败：" + e.message); }
    };
    $("#gqSearch").onclick = () => switchView("search");
    const sub = $("#galaxySub");
    if (sub) sub.textContent = state.days === 0
      ? "核心长期记忆在银心，短期记忆沿旋臂向外延伸"
      : `正在推演 ${state.days > 0 ? "+" : ""}${state.days} 天后的留存情况`;
  }

  // ------------------------------------------------------------ memories
  function populateKindSelect(sel, withAll) {
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = kindOptions(withAll);
    sel.value = cur;
  }
  function populateBlockSelect(sel, withAll) {
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = blockOptions(withAll);
    sel.value = cur;
  }
  async function loadMem(page) {
    state.memPage = page;
    populateKindSelect($("#memKind"), true);
    populateBlockSelect($("#memBlock"), true);
    const q = encodeURIComponent($("#memSearch").value.trim());
    const owner = $("#memOwner").value;
    const kind = $("#memKind").value;
    const block = $("#memBlock").value;
    const st = $("#memState").value;
    const arch = $("#memArchived").checked ? "1" : "0";
    const data = await api(`/api/memories?limit=${state.memLimit}&offset=${page * state.memLimit}` +
      `&q=${q}&owner_type=${encodeURIComponent(owner)}` +
      `&kind=${encodeURIComponent(kind)}&block=${encodeURIComponent(block)}` +
      `&state=${encodeURIComponent(st)}&archived=${arch}`);
    state.memTotal = data.total;
    renderMemList(data.items);
    renderMemPager();
  }
  function renderMemList(items) {
    const box = $("#memList");
    if (!items.length) { box.innerHTML = `<div class="empty">没有符合条件的记忆</div>`; return; }
    box.innerHTML = items.map((m) => {
      const info = G.kindInfo(m.kind);
      const tags = (m.tags || []).slice(0, 6).map((t) => `<span class="tag">#${esc(t)}</span>`).join("");
      return `<div class="mem-card" data-id="${m.id}">
        ${kindDot(m.kind)}
        <div class="mem-main" data-open="${m.id}">
          <div class="mem-content">${esc(m.summary || m.content)}</div>
          <div class="mem-meta">
            <span>#${m.id}</span>
            <span style="color:${info.color}">${info.label}</span>
            <span>${esc(blockLabel(m.block))}</span>
            <span>${esc(m.scope_label || m.scope)}</span>
            <span>热度 ${m.heat}</span>
            <span>${m.state === "pending" ? "未闭环" : m.state === "scar" ? "疤痕" : m.state === "promise" ? "承诺" : "普通"}</span>
            ${m.pinned ? "<span>📌 已钉住</span>" : ""}
            ${m.archived ? "<span>已归档</span>" : ""}
            <span>${fmtTime(m.created_at)}</span>
            ${tags}
          </div>
        </div>
        <div class="mem-actions">
          <button data-pin="${m.id}" title="钉住/取消">📌</button>
          <button data-del="${m.id}" title="忘记">🗑</button>
        </div>
      </div>`;
    }).join("");
    $$("[data-open]", box).forEach((el) => el.addEventListener("click", () => openDetail(Number(el.dataset.open))));
    $$("[data-pin]", box).forEach((el) => el.addEventListener("click", async () => {
      const id = Number(el.dataset.pin);
      const row = items.find((x) => x.id === id);
      await postJSON(`/api/memory/${id}`, { pinned: !row.pinned });
      toast(row.pinned ? "已取消钉住" : "已钉住"); loadMem(state.memPage);
    }));
    $$("[data-del]", box).forEach((el) => el.addEventListener("click", async () => {
      const id = Number(el.dataset.del);
      if (!confirm(`忘记记忆 #${id}？（软删除，可在数据库中恢复）`)) return;
      await api(`/api/memory/${id}`, { method: "DELETE" });
      toast("已忘记"); loadMem(state.memPage);
    }));
  }
  function renderMemPager() {
    const pages = Math.max(1, Math.ceil(state.memTotal / state.memLimit));
    $("#memPager").innerHTML =
      `<button class="btn small" id="memPrev" ${state.memPage <= 0 ? "disabled" : ""}>上一页</button>` +
      `<span>第 ${state.memPage + 1} / ${pages} 页 · 共 ${state.memTotal} 条</span>` +
      `<button class="btn small" id="memNext" ${state.memPage + 1 >= pages ? "disabled" : ""}>下一页</button>`;
    $("#memPrev").onclick = () => loadMem(Math.max(0, state.memPage - 1));
    $("#memNext").onclick = () => loadMem(Math.min(pages - 1, state.memPage + 1));
  }

  // ------------------------------------------------------------ sessions
  async function loadSessions() {
    const data = await api("/api/sessions?limit=100");
    state.sessions = data.sessions || [];
    const box = $("#sessionList");
    if (!state.sessions.length) { box.innerHTML = `<div class="empty">还没有会话记录</div>`; return; }
    box.innerHTML = state.sessions.map((s) =>
      `<div class="sess ${s.session_id === state.currentSession ? "active" : ""}" data-sid="${esc(s.session_id)}">` +
      `<div class="t">${esc(s.title || s.session_id)}</div>` +
      `<div class="m"><span>${s.turns || 0} 轮</span><span>${esc(s.scope_label || s.scope || "global")}</span>` +
      `<span>${fmtTime(s.updated_at)}</span></div></div>`
    ).join("");
    $$(".sess", box).forEach((el) => el.addEventListener("click", () => loadSession(el.dataset.sid)));
  }
  async function loadSession(sid) {
    state.currentSession = sid;
    $$(".sess").forEach((el) => el.classList.toggle("active", el.dataset.sid === sid));
    const data = await api("/api/session/" + encodeURIComponent(sid));
    const s = data.session || {};
    const turns = data.turns || [];
    const inj = data.injections || [];
    const box = $("#sessionDetail");
    box.innerHTML = `<div class="drawer-head"><h3>${esc(s.title || sid)}</h3></div>` +
      `<div class="kv">${esc(s.summary || "（尚无摘要）")}<br>作用域 ${esc(s.scope || "")} · 路径 ${esc(s.cwd || "")} · ${turns.length} 轮</div>` +
      `<div class="mt">${turns.map((t) =>
        `<div class="turn"><div class="role">用户 · 第 ${t.turn} 轮</div><div class="txt user">${esc((t.user_text || "").slice(0, 1200))}</div>` +
        (t.assistant_text ? `<details><summary class="role" style="cursor:pointer">助手</summary><div class="txt">${esc(t.assistant_text.slice(0, 1600))}</div></details>` : "") +
        `</div>`
      ).join("") || `<div class="empty">没有轮次</div>`}</div>` +
      `<div class="panel-title mt">本会话注入记录</div>` +
      (inj.length ? `<table><tr><th>时间</th><th>turn/step</th><th>tokens</th><th>记忆 id</th></tr>` +
        inj.map((i) => `<tr><td>${fmtTime(i.created_at)}</td><td>${i.turn}/${i.step}</td><td class="num">${i.tokens}</td>` +
          `<td>${esc(JSON.stringify(i.memory_ids))}</td></tr>`).join("") + `</table>` : `<div class="empty">暂无注入记录</div>`);
  }

  // ------------------------------------------------------------ search lab
  function initLab() {
    populateKindSelect($("#labKind"), true);
    populateBlockSelect($("#labBlock"), true);
    if (initLab._bound) return;
    initLab._bound = true;
    $("#labGo").addEventListener("click", labSearch);
    $("#labContext").addEventListener("click", labContext);
    $("#labQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") labSearch(); });
  }
  async function labSearch() {
    const q = $("#labQuery").value.trim();
    if (!q) { toast("先输入检索内容"); return; }
    const top = Number($("#labTop").value) || 8;
    const kinds = $("#labKind").value;
    const block = $("#labBlock").value;
    const scope = $("#labScope").value.trim();
    const data = await api(`/api/search?q=${encodeURIComponent(q)}&top_k=${top}&kinds=${encodeURIComponent(kinds)}` +
      `&block=${encodeURIComponent(block)}` +
      `&scope=${encodeURIComponent(scope)}&current_scope=${encodeURIComponent(scope)}`);
    const box = $("#labResults");
    const results = data.results || [];
    if (!results.length) { box.innerHTML = `<div class="empty">没有结果</div>`; return; }
    box.innerHTML = results.map((r) => {
      const info = G.kindInfo(r.kind);
      const pct = Math.min(100, Math.round((r.score || 0) * 70));
      return `<div class="result-card" data-id="${r.id}">
        <div class="row gap"><span class="mem-dot" style="background:${info.color};color:${info.color}"></span>
          <b style="color:${info.color}">${info.label}</b><span class="hint">${esc(r.scope_label || r.scope)}</span>
          <span class="hint">${esc(blockLabel(r.block))}</span>
          <span class="hint" style="margin-left:auto">#${r.id}</span></div>
        <div class="mem-content" style="margin-top:6px">${esc(r.summary || r.content)}</div>
        <div class="score-row">
          <span class="score-bar"><i style="width:${pct}%"></i></span>
          <span>score ${Number(r.score).toFixed(3)}</span>
          <span>向量 ${Number(r.dense_sim).toFixed(3)}</span>
          <span>BM25 ${r.lex_rank ? "rank " + r.lex_rank : "—"}</span>
          <span>覆盖 ${Number(r.lexical_coverage || 0).toFixed(2)}</span>
          <span>实体 ${Number(r.entity_overlap || 0).toFixed(2)}</span>
          <span>质量 ${Number(r.quality || 0).toFixed(2)}</span>
          <span>热度 ${r.heat}</span>
          <span>${r.state}</span>
        </div>
      </div>`;
    }).join("");
    $$(".result-card", box).forEach((el) => el.addEventListener("click", () => openDetail(Number(el.dataset.id))));
  }
  async function labContext() {
    const q = $("#labQuery").value.trim();
    if (!q) { toast("先输入检索内容"); return; }
    const budget = Number($("#labBudget").value) || 450;
    const scope = $("#labScope").value.trim();
    const data = await api(`/api/context?q=${encodeURIComponent(q)}&budget=${budget}&top_k=${$("#labTop").value || 5}` +
      `&current_scope=${encodeURIComponent(scope)}`);
    const box = $("#labContextBox");
    if (!data.text) { box.innerHTML = `<div class="empty">没有达到阈值的记忆，本轮不会注入</div>`; return; }
    box.innerHTML = `<div class="panel-title">实际注入内容</div><pre>${esc(data.text)}</pre>` +
      `<div class="context-meta">约 ${data.tokens} tokens / 预算 ${data.budget} · 命中 ${data.memories.length} 条</div>`;
  }

  // ------------------------------------------------------------ audit
  async function loadAudit() {
    const [inj, jobs, act] = await Promise.all([
      api("/api/injections"), api("/api/jobs"), api("/api/activity"),
    ]);
    $("#injectLog").innerHTML = (inj.injections || []).length ? `<table>
      <tr><th>时间</th><th>会话</th><th>turn/step</th><th>tokens</th><th>比例</th><th>记忆</th></tr>` +
      inj.injections.map((i) => `<tr><td>${fmtTime(i.created_at)}</td><td>${esc((i.session_id || "").slice(0, 16))}</td>` +
        `<td>${i.turn}/${i.step}</td><td class="num">${i.tokens}</td><td class="num">${i.ratio == null ? "—" : (i.ratio * 100).toFixed(1) + "%"}</td>` +
        `<td>${esc(JSON.stringify(i.memory_ids))}</td></tr>`).join("") + `</table>` : `<div class="empty">暂无注入记录</div>`;
    $("#jobLog").innerHTML = (jobs.jobs || []).length ? `<table>
      <tr><th>#</th><th>类型</th><th>状态</th><th>尝试</th><th>更新时间</th><th>错误</th></tr>` +
      jobs.jobs.map((j) => `<tr><td>${j.id}</td><td>${esc(j.kind)}</td><td class="status-${esc(j.status)}">${esc(j.status)}</td>` +
        `<td class="num">${j.attempts}</td><td>${fmtTime(j.updated_at)}</td><td>${esc((j.last_error || "").slice(0, 120))}</td></tr>`).join("") + `</table>` : `<div class="empty">队列为空</div>`;
    $("#activityLog").innerHTML = (act.activity || []).length ? `<table>
      <tr><th>时间</th><th>类型</th><th>详情</th></tr>` +
      act.activity.map((a) => `<tr><td>${fmtTime(a.created_at)}</td><td>${esc(a.kind)}</td><td>${esc(JSON.stringify(a.detail).slice(0, 240))}</td></tr>`).join("") + `</table>` : `<div class="empty">暂无活动</div>`;
  }

  // ------------------------------------------------------------ agent self
  async function loadAgent() {
    const [data, res] = await Promise.all([api("/api/agent"), api("/api/resources")]);
    state.agent = data;
    const p = data.profile || {};
    $("#agentName").value = p.name || "";
    $("#agentRole").value = p.role || "";
    $("#agentPersona").value = p.persona || "";
    $("#agentVersion").textContent =
      `版本 v${p.version || 1} · ${p.persona_source === "manual" ? "手动" : "自动"} · 更新 ${fmtTime(p.updated_at)}`;
    const versions = (data.versions || []).slice(0, 5);
    $("#agentHistory").textContent = versions.length
      ? "历史版本：" + versions.map((v) => `v${v.version} ${fmtTime(v.created_at)}`).join(" · ")
      : "历史版本：暂无（首次保存后开始记录）";
    const layers = data.by_layer || {};
    $("#agentLayers").innerHTML = LAYER_KEYS.map((k) =>
      `<div><span>${LAYER_LABEL[k]}</span><b>${layers[k] || 0}</b></div>`
    ).join("");
    const m = res.metrics || {}, t = res.thresholds || {};
    $("#agentResources").textContent =
      `LLM 整理调度：CPU ${m.cpu_percent == null ? "—" : Number(m.cpu_percent).toFixed(0) + "%"} · ` +
      `可用内存 ${m.memory_available_mb == null ? "—" : (Number(m.memory_available_mb) / 1024).toFixed(1) + "GB"} · ` +
      `阈值 CPU≤${t.llm_cpu_max_percent}% / 内存≥${t.llm_mem_min_available_mb}MB · ` +
      `每 ${t.llm_trigger_turns} 轮触发 · ${res.ok ? "当前可运行" : "当前等待：" + res.reason}`;
    await Promise.all([loadAgentMem(), loadVoice()]);
  }
  async function loadAgentMem() {
    const layer = $("#agentLayer").value;
    const data = await api(`/api/memories?limit=50&owner_type=agent&owner_id=main&layer=${encodeURIComponent(layer)}`);
    const box = $("#agentMemList");
    const items = data.items || [];
    if (!items.length) {
      box.innerHTML = `<div class="empty">这一层还没有自动提取的记忆；继续对话或等后台整理后会生成</div>`;
      return;
    }
    box.innerHTML = items.map((m) => {
      const info = G.kindInfo(m.kind);
      return `<div class="mem-card" data-agent-open="${m.id}">
        ${kindDot(m.kind)}
        <div class="mem-main">
          <div class="mem-content">${esc(m.summary || m.content)}</div>
          <div class="mem-meta">
            <span>#${m.id}</span><span style="color:${info.color}">${info.label}</span>
            <span>${esc(LAYER_LABEL[m.layer] || m.layer || "")}</span>
            <span>质量 ${Number(m.quality || 0).toFixed(2)}</span>
            <span>${m.pinned ? "📌" : ""}</span>
            <span>${fmtTime(m.created_at)}</span>
          </div>
        </div>
      </div>`;
    }).join("");
    $$("[data-agent-open]", box).forEach((el) =>
      el.addEventListener("click", () => openDetail(Number(el.dataset.agentOpen))));
  }

  async function loadVoice() {
    const data = await api("/api/voice");
    const p = data.profile || {};
    $("#voiceMeta").textContent =
      `版本 v${data.version || 1} · ${data.source === "manual" ? "手动" : "自动"} · ` +
      `更新 ${fmtTime(data.updated_at)} · 离线规则学习，不调用外部模型`;
    const rules = p.rules || [];
    const f = p.features || {};
    $("#voiceRules").textContent = rules.length
      ? `当前规则：${rules.join("；")}` +
        (f.samples ? ` · 样本 ${f.samples} 条，平均 ${f.avg_chars} 字` : "")
      : "当前规则：暂无。直接说“太 AI 了”“短一点”“别列点”，下一轮就会生效。";
    const ex = (data.examples || []).filter((e) => e.active).slice(0, 8);
    const exBox = $("#voiceExamples");
    exBox.innerHTML = ex.length
      ? ex.map((e) => `<div class="mem-card voice-card">
          <div class="mem-main">
            <div class="mem-content">${esc(e.text)}</div>
            <div class="mem-meta">
              <span>#${e.id}</span><span>${esc(e.session_id || "")}</span>
              <span>权重 ${Number(e.weight || 0).toFixed(1)}</span>
              <button class="btn small" data-voice-disable="${e.id}">停用</button>
              <button class="btn small" data-voice-delete="${e.id}">删除</button>
            </div>
          </div>
        </div>`).join("")
      : `<div class="empty">还没有表达样本；继续对话后会自动积累</div>`;
    const versions = (data.versions || []).slice(0, 5);
    $("#voiceHistory").innerHTML = versions.length
      ? "版本历史：" + versions.map((v) =>
          `<span>v${v.version} ${fmtTime(v.created_at)} ${esc(v.reason || "")}
           <button class="btn small" data-voice-rollback="${v.version}">回滚</button></span>`
        ).join(" · ")
      : "版本历史：暂无";
    const fb = (data.feedback || []).slice(0, 5);
    $("#voiceFeedbackLog").textContent = fb.length
      ? "最近反馈：" + fb.map((x) => `${x.kind}：${String(x.text || "").slice(0, 30)}`).join(" · ")
      : "最近反馈：暂无";
  }

  // ------------------------------------------------------------ settings
  async function loadSettings() {
    const data = await api("/api/settings");
    state.settings = data;
    const st = state.stats || {};
    const url = data.dashboard_url || st.lan_url || "";
    const s = data.settings || {};
    $("#settingsGrid").innerHTML = `
      <div class="panel">
        <div class="panel-title">运行状态</div>
        <dl class="meta-grid">
          <dt>数据目录</dt><dd>${esc(data.home)}</dd>
          <dt>数据库</dt><dd>${esc(data.db)}</dd>
          <dt>嵌入模型</dt><dd>${esc(data.embed_model || "未加载")}</dd>
          <dt>本地 LLM</dt><dd>${data.llm_model_exists ? "已下载" : "未下载"} · ${esc(data.llm_model)}</dd>
          <dt>数据库大小</dt><dd>${fmtBytes(st.db_bytes || 0)}</dd>
          <dt>注入调用</dt><dd>${st.inject_calls || 0} 次 / ${st.inject_tokens || 0} tokens</dd>
        </dl>
        <div class="field"><span>局域网地址（手机 / 平板 / 电脑）</span>
          <div class="url-box" id="lanUrl">${esc(url)}</div></div>
        <button class="btn small" id="copyUrl">复制地址</button>
      </div>
      <div class="panel">
        <div class="panel-title">注入预算（Token 增幅 5–10% 控制）</div>
        <label class="field">单轮注入上限（tokens）<input class="input" data-key="inject_budget_tokens" value="${esc(s.inject_budget_tokens || "450")}"></label>
        <label class="field">硬上限（tokens）<input class="input" data-key="inject_max_tokens" value="${esc(s.inject_max_tokens || "600")}"></label>
        <label class="field">占上下文比例目标<input class="input" data-key="inject_ratio" value="${esc(s.inject_ratio || "0.08")}"></label>
        <label class="field">最多注入条数<input class="input" data-key="inject_top_k" value="${esc(s.inject_top_k || "5")}"></label>
        <label class="field">最低相关分数<input class="input" data-key="inject_min_score" value="${esc(s.inject_min_score || "0.35")}"></label>
        <label class="field">最低向量相似度<input class="input" data-key="inject_min_sim" value="${esc(s.inject_min_sim || "0.5")}"></label>
        <label class="field">检索最低重排分数<input class="input" data-key="search_min_relevance" value="${esc(s.search_min_relevance || "0.28")}"></label>
        <label class="field">语义最低相似度<input class="input" data-key="search_min_semantic" value="${esc(s.search_min_semantic || "0.45")}"></label>
        <label class="field">本地 LLM 蒸馏（Qwen）
          <select class="input" data-key="llm_enabled">
            <option value="1" ${String(s.llm_enabled ?? "1") === "1" ? "selected" : ""}>开启（后台整理，较慢）</option>
            <option value="0" ${String(s.llm_enabled ?? "1") === "0" ? "selected" : ""}>关闭（仅规则抽取）</option>
          </select></label>
        <label class="field">LLM 触发间隔（轮）<input class="input" data-key="llm_trigger_turns" value="${esc(s.llm_trigger_turns || "8")}"></label>
        <label class="field">LLM 最高 CPU 占用（%）<input class="input" data-key="llm_cpu_max_percent" value="${esc(s.llm_cpu_max_percent || "60")}"></label>
        <label class="field">LLM 最低可用内存（MB）<input class="input" data-key="llm_mem_min_available_mb" value="${esc(s.llm_mem_min_available_mb || "1200")}"></label>
        <label class="field">LLM 检查间隔（秒）<input class="input" data-key="llm_check_interval_seconds" value="${esc(s.llm_check_interval_seconds || "5")}"></label>
        <label class="field">最长等待后强制整理（秒）<input class="input" data-key="llm_max_defer_seconds" value="${esc(s.llm_max_defer_seconds || "600")}"></label>
        <label class="field">注入声音风格
          <select class="input" data-key="inject_voice_enabled">
            <option value="1" ${String(s.inject_voice_enabled ?? "1") === "1" ? "selected" : ""}>开启（离线学习用户表达）</option>
            <option value="0" ${String(s.inject_voice_enabled ?? "1") === "0" ? "selected" : ""}>关闭</option>
          </select></label>
        <label class="field">声音层 token 上限<input class="input" data-key="inject_voice_budget_tokens" value="${esc(s.inject_voice_budget_tokens || "160")}"></label>
        <label class="field">最多注入示例条数<input class="input" data-key="inject_voice_examples" value="${esc(s.inject_voice_examples || "3")}"></label>
        <button class="btn primary small" id="saveBudget">保存预算</button>
      </div>
      <div class="panel">
        <div class="panel-title">记忆生命周期</div>
        <label class="field">默认半衰期（天）<input class="input" data-key="retention_half_life_days" value="${esc(s.retention_half_life_days || "30")}"></label>
        <label class="field">归档判定天数<input class="input" data-key="archive_after_days" value="${esc(s.archive_after_days || "14")}"></label>
        <label class="field">归档热度阈值<input class="input" data-key="archive_below_heat" value="${esc(s.archive_below_heat || "0.6")}"></label>
        <button class="btn small" id="saveLife">保存生命周期</button>
        <div class="hint" style="margin-top:8px">未闭环（pending）记忆热度随天数上涨；疤痕（scar）不衰减；承诺（promise）到期后升温。</div>
      </div>
      <div class="panel">
        <div class="panel-title">维护</div>
        <div class="row gap wrap">
          <button class="btn small" id="btnReindex">重建索引</button>
          <button class="btn small" id="btnHouse">手动整理</button>
          <button class="btn small" id="btnBackup">备份数据库</button>
          <a class="btn small" href="/api/export" download="dsh-memory-export.json">导出 JSON</a>
        </div>
        <div class="hint" style="margin-top:10px">备份写入 ~/.dsh/memory/backups/。进程随 dsh 内核启动，崩溃后由插件重启。</div>
      </div>`;
    $("#copyUrl").onclick = async () => {
      try { await navigator.clipboard.writeText(url); toast("已复制局域网地址"); }
      catch (e) { toast("复制失败，请手动选择地址"); }
    };
    const save = async (btnSel, keys) => {
      const payload = {};
      $$(`[data-key]`, $(btnSel).closest(".panel")).forEach((inp) => { payload[inp.dataset.key] = inp.value; });
      await postJSON("/api/settings", payload);
      toast("设置已保存");
      loadSettings();
    };
    $("#saveBudget").onclick = () => save("#saveBudget");
    $("#saveLife").onclick = () => save("#saveLife");
    $("#btnReindex").onclick = async () => { await postJSON("/api/reindex", {}); toast("已排入重建索引任务"); };
    $("#btnHouse").onclick = async () => { await postJSON("/api/housekeeping", {}); toast("已执行整理"); };
    $("#btnBackup").onclick = async () => {
      try { const r = await postJSON("/api/backup", {}); toast("已备份：" + r.path); }
      catch (e) { toast("备份失败：" + e.message); }
    };
  }

  // ------------------------------------------------------------ drawer
  function closeDrawer() { $("#drawer").classList.remove("open"); }
  async function openDetail(id) {
    try {
      const m = await api("/api/memory/" + id);
      const info = G.kindInfo(m.kind);
      const tags = (m.tags || []).map((t) => `<span class="tag">#${esc(t)}</span>`).join(" ");
      const entities = (m.entities || []).slice(0, 20).map((e) =>
        `<span class="tag">${esc(e.kind)}:${esc(e.name)}</span>`
      ).join(" ");
      const links = (m.links || []).map((l) =>
        `<div><a href="#" data-link="${l.id}">#${l.id}</a> · ${esc(l.relation)} · ${esc((l.summary || "").slice(0, 60))}</div>`
      ).join("") || "无";
      $("#drawerPanel").innerHTML = `
        <div class="drawer-head">
          <div><div class="eyebrow">MEMORY #${m.id}</div><h3 style="color:${info.color}">${info.label} · ${esc(m.scope_label || m.scope)}</h3></div>
          <button class="icon-btn" id="drawerClose">✕</button>
        </div>
        <textarea id="editContent" class="input" style="width:100%;min-height:150px;resize:vertical">${esc(m.content)}</textarea>
        <div class="row gap wrap mt">
          <select id="editKind" class="input">${kindOptions(false)}</select>
          <select id="editBlock" class="input">${blockOptions(false)}</select>
          <select id="editState" class="input">
            <option value="normal">普通</option><option value="pending">未闭环</option>
            <option value="scar">疤痕</option><option value="promise">承诺</option>
          </select>
          <input id="editImp" class="input small-input" type="number" min="0" max="1" step="0.05" value="${m.importance}" title="重要度">
        </div>
        <dl class="meta-grid">
          <dt>状态</dt><dd>${m.pinned ? "📌 已钉住" : "未钉住"} · 热度 ${m.heat} · 使用 ${m.use_count} 次</dd>
          <dt>记忆块</dt><dd>${esc(blockLabel(m.block))} · 质量 ${Number(m.quality || 0).toFixed(2)} · 置信 ${Number(m.confidence || 0).toFixed(2)}</dd>
          <dt>失效</dt><dd>${m.superseded_by ? `已被 <a href="#" data-link="${m.superseded_by}">#${m.superseded_by}</a> 替代` : (m.valid_until ? `有效期至 ${fmtTime(m.valid_until)}` : "有效")}</dd>
          <dt>创建</dt><dd>${fmtTime(m.created_at)}</dd>
          <dt>标签</dt><dd>${tags || "—"}</dd>
          <dt>实体</dt><dd>${entities || "—"}</dd>
          <dt>来源</dt><dd>${esc(JSON.stringify(m.source || {}))}</dd>
          <dt>关联</dt><dd>${links}</dd>
        </dl>
        <div class="drawer-actions">
          <button class="btn primary small" id="saveMem">保存修改</button>
          <button class="btn small" id="pinMem">${m.pinned ? "取消钉住" : "钉住"}</button>
          <button class="btn danger small" id="delMem">忘记</button>
        </div>`;
      $("#drawer").classList.add("open");
      $("#drawerClose").onclick = closeDrawer;
      $("#editKind").value = m.kind;
      $("#editBlock").value = m.block || "working";
      $("#editState").value = m.state;
      $("#saveMem").onclick = async () => {
        await postJSON(`/api/memory/${m.id}`, {
          content: $("#editContent").value,
          kind: $("#editKind").value,
          block: $("#editBlock").value,
          state: $("#editState").value,
          importance: Number($("#editImp").value) || 0.6,
        });
        toast("已保存");
        closeDrawer();
        refreshCurrent();
      };
      $("#pinMem").onclick = async () => {
        await postJSON(`/api/memory/${m.id}`, { pinned: !m.pinned });
        toast(m.pinned ? "已取消钉住" : "已钉住");
        openDetail(m.id);
        refreshCurrent();
      };
      $("#delMem").onclick = async () => {
        if (!confirm(`忘记记忆 #${m.id}？`)) return;
        await api(`/api/memory/${m.id}`, { method: "DELETE" });
        toast("已忘记");
        closeDrawer();
        refreshCurrent();
      };
      $$("[data-link]", $("#drawerPanel")).forEach((a) => a.addEventListener("click", (e) => {
        e.preventDefault(); openDetail(Number(a.dataset.link));
      }));
    } catch (e) { toast("读取记忆失败：" + e.message); }
  }

  // ------------------------------------------------------------ add memory
  function openAdd(defaults) {
    defaults = defaults || {};
    $("#drawerPanel").innerHTML = `
      <div class="drawer-head"><div><div class="eyebrow">NEW MEMORY</div><h3>新增记忆</h3></div>
        <button class="icon-btn" id="drawerClose">✕</button></div>
      <label class="field">内容<textarea id="newContent" class="input" style="width:100%;min-height:150px" placeholder="例如：用户偏好简洁直接的回复"></textarea></label>
      <input id="newOwner" type="hidden" value="${esc(defaults.ownerType || "user")}">
      <input id="newLayer" type="hidden" value="${esc(defaults.layer || "")}">
      <div class="row gap wrap">
        <select id="newKind" class="input">${kindOptions(false)}</select>
        <select id="newBlock" class="input"><option value="">按类别推断</option>${blockOptions(false)}</select>
        <input id="newScope" class="input grow" value="global" placeholder="global 或 project:<id>">
      </div>
      <div class="row gap wrap mt">
        <input id="newTags" class="input grow" placeholder="标签，逗号分隔">
        <input id="newImp" class="input small-input" type="number" min="0" max="1" step="0.05" value="0.75" title="重要度">
      </div>
      <div class="drawer-actions">
        <button class="btn primary small" id="createMem">保存</button>
        <button class="btn small" id="cancelMem">取消</button>
      </div>`;
    $("#drawer").classList.add("open");
    $("#drawerClose").onclick = closeDrawer;
    $("#cancelMem").onclick = closeDrawer;
    $("#createMem").onclick = async () => {
      const content = $("#newContent").value.trim();
      if (!content) { toast("内容不能为空"); return; }
      try {
        await postJSON("/api/add", {
          content, kind: $("#newKind").value, scope: $("#newScope").value.trim() || "global",
          block: $("#newBlock").value || null,
          owner_type: $("#newOwner").value,
          owner_id: $("#newOwner").value === "agent" ? "main" : undefined,
          layer: $("#newLayer").value || null,
          tags: $("#newTags").value.split(",").map((x) => x.trim()).filter(Boolean),
          importance: Number($("#newImp").value) || 0.7,
        });
        toast("已保存");
        closeDrawer();
        refreshCurrent();
      } catch (e) { toast("保存失败：" + e.message); }
    };
  }

  // ------------------------------------------------------------ refresh
  function refreshCurrent() {
    loadStats();
    if (state.view === "galaxy") loadGraph();
    else if (state.view === "agent") loadAgent();
    else if (state.view === "memories") loadMem(state.memPage);
    else if (state.view === "sessions") {
      loadSessions();
      if (state.currentSession) loadSession(state.currentSession);
    } else if (state.view === "audit") loadAudit();
    else if (state.view === "settings") loadSettings();
  }
  function scheduleRefresh() {
    clearTimeout(state.refreshTimer);
    state.refreshTimer = setTimeout(() => { if (state.view !== "search") refreshCurrent(); }, 1200);
  }

  // ------------------------------------------------------------ boot
  function bind() {
    $$("#nav button, #bottomNav button").forEach((b) =>
      b.addEventListener("click", () => switchView(b.dataset.view)));
    $("#refreshBtn").addEventListener("click", refreshCurrent);
    $("#drawerBackdrop").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
    $("#addMemoryBtn").addEventListener("click", openAdd);
    $("#addAgentMemory").addEventListener("click", () =>
      openAdd({ ownerType: "agent", layer: $("#agentLayer").value || "self" }));
    ["memSearch", "memOwner", "memKind", "memBlock", "memState", "memArchived"].forEach((id) =>
      $("#" + id).addEventListener("input", () => loadMem(0)));
    $("#auditRefresh").addEventListener("click", loadAudit);
    $("#agentRefresh").addEventListener("click", loadAgent);
    $("#agentLayer").addEventListener("change", loadAgentMem);
    $("#voiceRefresh").addEventListener("click", loadVoice);
    $("#voiceFeedbackBtn").addEventListener("click", async () => {
      const input = $("#voiceFeedbackInput");
      const text = input.value.trim();
      if (!text) { toast("先写一句风格反馈"); return; }
      try {
        await postJSON("/api/voice/feedback", { text });
        input.value = "";
        toast("风格纠正已生效");
        loadVoice();
      } catch (e) { toast("提交失败：" + e.message); }
    });
    $("#voiceExamples").addEventListener("click", async (ev) => {
      const target = ev.target.closest("button");
      if (!target) return;
      try {
        if (target.dataset.voiceDisable) {
          await postJSON(`/api/voice/example/${target.dataset.voiceDisable}/active`, { active: false });
        } else if (target.dataset.voiceDelete) {
          await postJSON(`/api/voice/example/${target.dataset.voiceDelete}`, {});
        }
        loadVoice();
      } catch (e) { toast("操作失败：" + e.message); }
    });
    $("#voiceHistory").addEventListener("click", async (ev) => {
      const target = ev.target.closest("[data-voice-rollback]");
      if (!target) return;
      try {
        await postJSON("/api/voice/rollback", { version: Number(target.dataset.voiceRollback) });
        toast("已回滚声音版本");
        loadVoice();
      } catch (e) { toast("回滚失败：" + e.message); }
    });
    $("#saveAgent").addEventListener("click", async () => {
      try {
        await postJSON("/api/agent/profile", {
          name: $("#agentName").value,
          role: $("#agentRole").value,
          persona: $("#agentPersona").value,
          reason: "dashboard",
        });
        toast("人格档案已保存");
        loadAgent();
      } catch (e) { toast("保存人格失败：" + e.message); }
    });
    $("#resetAgentPersona").addEventListener("click", async () => {
      try {
        await postJSON("/api/agent/persona/reset", {});
        toast("已恢复内置人格核心");
        loadAgent();
      } catch (e) { toast("恢复失败：" + e.message); }
    });
    populateKindSelect($("#memKind"), true);
    populateKindSelect($("#labKind"), true);
    try {
      const es = new EventSource("/api/events");
      es.addEventListener("change", scheduleRefresh);
      es.onerror = () => {};
    } catch (e) { /* polling fallback: manual refresh */ }
    setInterval(() => { if (state.view === "audit") loadAudit(); }, 10000);
  }

  async function boot() {
    bind();
    await loadStats();
    ensureGalaxy();
    switchView("galaxy");
  }
  boot().catch((e) => { console.error(e); toast("初始化失败：" + e.message); });
})();
