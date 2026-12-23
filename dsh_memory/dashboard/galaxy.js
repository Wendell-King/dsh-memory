/* Memory Galaxy — fine renderer for the production dashboard.
 * Layout: long-term/core memories near the core, weaker/short-term memories on
 * three logarithmic spiral arms. The forgetting slider re-evaluates retention
 * locally for up to ±365 days. */
(function () {
  "use strict";

  const DAY = 86400000;
  const ARM_COUNT = 3;
  const MAX_RADIUS = 1120;
  const KINDS = {
    core:      { label: "核心", color: "#ffd36e" },
    fact:      { label: "事实", color: "#6fe3ff" },
    decision:  { label: "决策", color: "#b48cff" },
    todo:      { label: "待办", color: "#ff7a8a" },
    procedure: { label: "经验", color: "#7dffb2" },
    episode:   { label: "会话", color: "#7aa8ff" },
    doc:       { label: "文档", color: "#c9d6ff" },
  };
  const KIND_KEYS = Object.keys(KINDS);
  const STATE_LABEL = { vivid: "清晰", faded: "模糊", trace: "影子", gone: "沉底" };

  function kindInfo(kind) {
    return KINDS[kind] || { label: kind || "其他", color: "#9fb3d9" };
  }
  function retentionAt(node, days, now) {
    const importance = Number(node.importance || 0.6);
    const hits = Number(node.use_count || 0);
    const base = Math.max(0.001, importance * 2.5 * (1 + 0.5 * Math.log1p(hits)));
    const t = now + days * DAY;
    const ageDays = Math.max(0, (t - Number(node.created_at || now)) / DAY);
    let heat;
    if (node.state === "scar") heat = Math.max(base, 3);
    else if (node.state === "pending") heat = base * (1 + 0.25 * ageDays);
    else if (node.state === "promise") {
      if (node.due_at && t > node.due_at) heat = base * (1 + 0.25 * (t - node.due_at) / DAY);
      else heat = base;
    } else {
      heat = base * Math.pow(0.5, ageDays / Math.max(1, Number(node.half_life_days || 30)));
    }
    return Math.max(0, Math.min(1.25, heat / base));
  }
  function stateOf(r) {
    if (r >= 0.6) return "vivid";
    if (r >= 0.3) return "faded";
    if (r >= 0.12) return "trace";
    return "gone";
  }
  function hash01(n) {
    let x = Math.imul((n | 0) ^ 0x9e3779b9, 0x85ebca6b);
    x ^= x >>> 13; x = Math.imul(x, 0xc2b2ae35); x ^= x >>> 16;
    return (x >>> 0) / 4294967296;
  }
  function gauss(n) {
    return (hash01(n * 7 + 3) + hash01(n * 13 + 5) + hash01(n * 29 + 11) - 1.5) / 1.5;
  }
  function hexToRgb(hex) {
    const h = (hex || "#9fb3d9").replace("#", "");
    const v = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
    return [parseInt(v.slice(0, 2), 16), parseInt(v.slice(2, 4), 16), parseInt(v.slice(4, 6), 16)];
  }
  function makeGlowSprite(rgb) {
    const size = 160;
    const c = document.createElement("canvas");
    c.width = c.height = size;
    const g = c.getContext("2d");
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, "rgba(255,255,255,1)");
    grad.addColorStop(0.055, "rgba(255,255,255,0.98)");
    grad.addColorStop(0.11, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.9)`);
    grad.addColorStop(0.2, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.34)`);
    grad.addColorStop(0.42, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.105)`);
    grad.addColorStop(0.72, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.03)`);
    grad.addColorStop(1, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0)`);
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    return c;
  }
  function makeCloudSprite(rgb) {
    const size = 192;
    const c = document.createElement("canvas");
    c.width = c.height = size;
    const g = c.getContext("2d");
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.26)`);
    grad.addColorStop(0.22, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.17)`);
    grad.addColorStop(0.52, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.055)`);
    grad.addColorStop(0.82, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.012)`);
    grad.addColorStop(1, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0)`);
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    return c;
  }

  function create(canvas, opts) {
    opts = opts || {};
    const ctx = canvas.getContext("2d", { alpha: false });
    const callbacks = {
      onSelect: opts.onSelect || function () {},
      onHover: opts.onHover || function () {},
      onTopViewChange: opts.onTopViewChange || function () {},
    };
    const sprites = new Map();
    const rgbCache = new Map();
    const cloudSprites = new Map();
    const CLOUD_COLORS = [[78, 126, 255], [132, 92, 242], [54, 164, 206]];
    const pos = new Map();
    const pointers = new Map();
    let nodes = [];
    let edges = [];
    let edgeMap = new Map();
    let W = 0, H = 0, DPR = 1;
    let now = Date.now();
    const DEFAULT_PITCH = -0.55;
    let idleMs = 10000;
    let yaw = 0.62, pitch = DEFAULT_PITCH, zoom = 1;
    let autoRotate = true, showLabels = true, topView = false;
    let query = "", kindFilter = new Set(KIND_KEYS);
    let daysAhead = 0, selectedId = null, hoverId = null;
    let dragging = false, moved = 0, lastX = 0, lastY = 0;
    let pinchStart = 0, pinchZoom = 1, pinching = false;
    let lastProjected = [];
    let bgCanvas = null;
    let dust = [];
    let spiralClouds = [];
    let lastFrame = 0, lastInteraction = performance.now();
    let frameMs = 16, lowQuality = false;
    let dirty = true;

    function spriteFor(color) {
      let s = sprites.get(color);
      if (!s) {
        let rgb = rgbCache.get(color);
        if (!rgb) { rgb = hexToRgb(color); rgbCache.set(color, rgb); }
        s = makeGlowSprite(rgb);
        sprites.set(color, s);
      }
      return s;
    }
    function cloudSpriteFor(index) {
      let s = cloudSprites.get(index);
      if (!s) {
        s = makeCloudSprite(CLOUD_COLORS[index % CLOUD_COLORS.length]);
        cloudSprites.set(index, s);
      }
      return s;
    }

    function resize() {
      W = canvas.clientWidth || window.innerWidth;
      H = canvas.clientHeight || window.innerHeight;
      lowQuality = W < 700;
      autoRotate = W >= 700;
      DPR = Math.min(window.devicePixelRatio || 1, W < 700 ? 1.0 : 2);
      canvas.width = Math.max(1, Math.round(W * DPR));
      canvas.height = Math.max(1, Math.round(H * DPR));
      ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
      buildBackground();
      buildDust();
      dirty = true;
    }

    function buildBackground() {
      bgCanvas = document.createElement("canvas");
      bgCanvas.width = Math.max(1, Math.round(W * DPR));
      bgCanvas.height = Math.max(1, Math.round(H * DPR));
      const g = bgCanvas.getContext("2d");
      g.setTransform(DPR, 0, 0, DPR, 0, 0);
      const base = g.createRadialGradient(W * 0.5, H * 0.5, 0, W * 0.5, H * 0.5, Math.max(W, H) * 0.8);
      base.addColorStop(0, "#101f48");
      base.addColorStop(0.28, "#09142f");
      base.addColorStop(0.62, "#040817");
      base.addColorStop(1, "#010208");
      g.fillStyle = base;
      g.fillRect(0, 0, W, H);
      for (let i = 0; i < (W < 700 ? 1250 : 1700); i++) {
        const x = hash01(i * 19 + 5) * W;
        const y = hash01(i * 23 + 7) * H;
        const a = 0.12 + hash01(i * 29 + 11) * 0.68;
        const r = hash01(i * 31 + 13) < 0.06 ? 1.25 : 0.35 + hash01(i * 37 + 17) * 0.7;
        const c = i % 11 === 0 ? "255,224,178" : i % 7 === 0 ? "174,208,255" : "215,228,255";
        g.fillStyle = `rgba(${c},${(a * 0.72).toFixed(3)})`;
        g.beginPath();
        g.arc(x, y, r, 0, Math.PI * 2);
        g.fill();
      }
    }

    function buildDust() {
      dust = [];
      for (let i = 0; i < (W < 700 ? 750 : 1150); i++) {
        const r = 620 + hash01(i * 3 + 1) * 1600;
        const th = hash01(i * 5 + 2) * Math.PI * 2;
        const ph = (hash01(i * 7 + 3) - 0.5) * Math.PI;
        dust.push({
          x: r * Math.cos(ph) * Math.cos(th),
          y: r * Math.sin(ph) * 0.48,
          z: r * Math.cos(ph) * Math.sin(th),
          a: 0.06 + hash01(i * 11 + 4) * 0.24,
          s: 0.35 + hash01(i * 13 + 5) * 0.95,
          tw: hash01(i * 17 + 6) * 6.28,
          hot: hash01(i * 19 + 8),
        });
      }
      spiralClouds = [];
      const perArm = W < 700 ? 18 : 34;
      for (let arm = 0; arm < ARM_COUNT; arm++) {
        for (let k = 0; k < perArm; k++) {
          const t = k / Math.max(1, perArm - 1);
          const baseR = 78 + Math.pow(t, 0.9) * (MAX_RADIUS * 1.05);
          const r = baseR * (0.92 + hash01(arm * 997 + k * 13 + 21) * 0.18);
          const theta = (arm / ARM_COUNT) * Math.PI * 2
            + 2.55 * Math.log(r / 55 + 1)
            + (hash01(arm * 911 + k * 17 + 5) - 0.5) * (0.12 + t * 0.32);
          const y = gauss(arm * 733 + k * 19 + 31) * (24 + r * 0.08);
          const size = (170 + hash01(arm * 811 + k * 11 + 7) * 150) * (0.62 + t * 0.78);
          spiralClouds.push({
            x: Math.cos(theta) * r, y, z: Math.sin(theta) * r,
            size, alpha: 0.08 + hash01(arm * 701 + k * 23 + 3) * 0.075,
            phase: hash01(arm * 617 + k * 29 + 2) * Math.PI * 2,
            arm,
          });
        }
      }
    }

    function layout() {
      now = Date.now();
      const sorted = nodes.slice().sort((a, b) => {
        const wa = Number(a.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(a.use_count || 0)) * (0.4 + 0.6 * retentionAt(a, 0, now));
        const wb = Number(b.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(b.use_count || 0)) * (0.4 + 0.6 * retentionAt(b, 0, now));
        return wb - wa;
      });
      pos.clear();
      const n = sorted.length;
      sorted.forEach((node, idx) => {
        const id = Number(node.id);
        const rank = n > 1 ? idx / (n - 1) : 0;
        const isCore = node.pinned || node.block === "core" || node.kind === "core";
        let r, y;
        if (isCore) {
          r = 18 + hash01(id * 3 + 7) * 108;
          y = gauss(id) * 30;
        } else {
          const maxR = Math.min(MAX_RADIUS, 170 + n * 21);
          r = 140 + Math.pow(rank, 0.78) * (maxR - 140) + (hash01(id * 19 + 2) - 0.5) * 72;
          y = gauss(id * 3 + 1) * (16 + r * 0.06);
        }
        const arm = id % ARM_COUNT;
        const jitter = (hash01(id * 23 + 9) - 0.5) * 0.72;
        const theta = (arm / ARM_COUNT) * Math.PI * 2 + 2.55 * Math.log(r / 55 + 1) + jitter;
        pos.set(id, { x: Math.cos(theta) * r, y, z: Math.sin(theta) * r, r });
      });
      edgeMap = new Map();
      for (const e of edges) {
        const a = Number(e.from_id), b = Number(e.to_id);
        if (!edgeMap.has(a)) edgeMap.set(a, []);
        if (!edgeMap.has(b)) edgeMap.set(b, []);
        edgeMap.get(a).push(b);
        edgeMap.get(b).push(a);
      }
      dirty = true;
    }

    function setData(newNodes, newEdges) {
      nodes = newNodes || [];
      edges = newEdges || [];
      if (!nodes.length) { selectedId = null; hoverId = null; }
      layout();
    }

    function project(x, y, z) {
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const x1 = x * cy - z * sy;
      const z1 = x * sy + z * cy;
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const y1 = y * cp - z1 * sp;
      const z2 = y * sp + z1 * cp;
      const focal = 1650;
      const baseScale = Math.min(W, H) / 3250;
      const s = (focal / (focal + z2 + 530)) * zoom * baseScale * 1.56;
      return { x: W / 2 + x1 * s, y: H / 2 - y1 * s, s, z: z2 };
    }
    function matchesQuery(node) {
      if (!query) return true;
      const hay = ((node.summary || "") + " " + (node.scope_label || "") + " " + (node.kind || "")).toLowerCase();
      return hay.includes(query);
    }
    function nodeAlpha(node, r) {
      let a = r >= 0.6 ? 1 : r >= 0.3 ? 0.64 : r >= 0.12 ? 0.31 : 0.07;
      if (!kindFilter.has(node.kind)) a *= 0.055;
      if (query && !matchesQuery(node)) a *= 0.08;
      return a;
    }

    function drawBackground() {
      if (bgCanvas) ctx.drawImage(bgCanvas, 0, 0, W, H);
    }
    function drawSpiralCloud(time) {
      if (!spiralClouds.length) return;
      const zoomFade = Math.max(
        0.18,
        Math.min(1.15, 1 / Math.pow(Math.max(0.35, zoom), 0.9))
      );
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      for (let i = 0; i < spiralClouds.length; i++) {
        const cloud = spiralClouds[i];
        const p = project(cloud.x, cloud.y, cloud.z);
        const size = cloud.size * p.s * 1.7;
        if (size < 4 || p.x < -size || p.y < -size || p.x > W + size || p.y > H + size) continue;
        const pulse = 0.86 + 0.14 * Math.sin(time * 0.00045 + cloud.phase);
        ctx.globalAlpha = Math.min(
          0.2,
          cloud.alpha * pulse * (lowQuality ? 0.85 : 1) * zoomFade
        );
        const sprite = cloudSpriteFor(cloud.arm);
        ctx.drawImage(sprite, p.x - size / 2, p.y - size / 2, size, size);
      }
      ctx.restore();
    }
    function drawDust(time) {
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      for (let di = 0; di < dust.length; di++) {
        if (lowQuality && (di % 2) === 1) continue;
        const d = dust[di];
        const p = project(d.x, d.y, d.z);
        if (p.x < -10 || p.y < -10 || p.x > W + 10 || p.y > H + 10) continue;
        const tw = 0.62 + 0.38 * Math.sin(time * 0.0011 + d.tw);
        const alpha = d.a * tw * Math.min(1, 0.35 + zoom * 0.55);
        const size = Math.max(0.35, d.s * Math.min(1.4, zoom) * (0.8 + p.s * 0.3));
        ctx.fillStyle = d.hot > 0.92
          ? `rgba(255,222,168,${alpha.toFixed(3)})`
          : `rgba(165,201,255,${alpha.toFixed(3)})`;
        ctx.fillRect(p.x, p.y, size, size);
      }
      ctx.restore();
    }

    function drawCore(time) {
      const core = project(0, 0, 0);
      const pulse = 1 + 0.035 * Math.sin(time * 0.0007);
      const radius = Math.min(W, H) * 0.31 * Math.min(1.55, zoom) * pulse;
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      const layers = [
        { stops: [[0, "255,244,210", 0.11], [0.18, "255,211,110", 0.07], [0.5, "255,170,72", 0.022], [1, "255,150,60", 0]], r: radius * 1.28 },
        { stops: [[0, "255,255,240", 0.2], [0.1, "255,225,145", 0.15], [0.28, "255,194,92", 0.06], [0.62, "255,160,66", 0.014], [1, "255,140,30", 0]], r: radius * 0.55 },
        { stops: [[0, "255,255,255", 0.62], [0.08, "255,244,208", 0.52], [0.17, "255,218,132", 0.18], [0.38, "255,196,90", 0.035], [1, "255,180,70", 0]], r: radius * 0.17 },
      ];
      for (const layer of layers) {
        const g = ctx.createRadialGradient(core.x, core.y, 0, core.x, core.y, layer.r);
        for (const [at, rgb, alpha] of layer.stops) {
          g.addColorStop(at, `rgba(${rgb},${alpha})`);
        }
        ctx.fillStyle = g;
        ctx.beginPath();
        ctx.arc(core.x, core.y, layer.r, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.restore();
    }

    function drawEdges(selected, projectedById) {
      if (!selected) return;
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      for (const e of edges) {
        const a = projectedById.get(Number(e.from_id));
        const b = projectedById.get(Number(e.to_id));
        if (!a || !b) continue;
        if (Number(e.from_id) !== selected.id && Number(e.to_id) !== selected.id) continue;
        const g = ctx.createLinearGradient(a.x, a.y, b.x, b.y);
        g.addColorStop(0, "rgba(163,212,255,0.62)");
        g.addColorStop(1, "rgba(172,143,255,0.22)");
        ctx.strokeStyle = g;
        ctx.lineWidth = 0.85;
        ctx.shadowColor = "rgba(107,168,255,0.55)";
        ctx.shadowBlur = 7;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }
      ctx.restore();
    }

    function draw(time) {
      if (!W || !H) return;
      now = Date.now();
      drawBackground();
      drawSpiralCloud(time);
      drawDust(time);
      drawCore(time);

      lastProjected = [];
      const projectedById = new Map();
      for (const node of nodes) {
        const p0 = pos.get(Number(node.id));
        if (!p0) continue;
        const p = project(p0.x, p0.y, p0.z);
        p.node = node;
        projectedById.set(Number(node.id), p);
        lastProjected.push(p);
      }
      const selected = nodes.find((n) => Number(n.id) === selectedId);
      drawEdges(selected, projectedById);

      const drawList = lastProjected
        .filter((p) => p.x > -40 && p.x < W + 40 && p.y > -40 && p.y < H + 40)
        .sort((a, b) => b.z - a.z);
      const labels = [];
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      const haloScale = Math.max(
        0.28,
        Math.min(1, Math.pow(Math.max(0.35, zoom), 0.85))
      );
      for (const p of drawList) {
        const node = p.node;
        const r = retentionAt(node, daysAhead, now);
        const alpha = nodeAlpha(node, r);
        if (alpha < 0.018) continue;
        const info = kindInfo(node.kind);
        const spr = spriteFor(info.color);
        const weight = Number(node.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(node.use_count || 0));
        let size = (0.85 + Math.sqrt(Math.max(0, weight)) * 0.58)
          * Math.min(2.25, Math.max(0.66, p.s * 940))
          * (0.48 + 0.62 * Math.min(1, r));
        if (node.pinned || node.block === "core" || node.kind === "core") size *= 1.24;
        size = Math.max(0.5, Math.min(7.4, size));
        const isSel = Number(node.id) === selectedId;
        const isHover = Number(node.id) === hoverId;
        const isMatch = query && matchesQuery(node);
        const depth = Math.max(0.55, Math.min(1.25, 1 - p.z / 2600));
        const a = Math.min(1, alpha * 0.96 * depth);
        ctx.globalAlpha = a;
        const halo = size * 7.8 * haloScale;
        ctx.drawImage(spr, p.x - halo / 2, p.y - halo / 2, halo, halo);
        if (isSel || isHover || (!lowQuality && (node.pinned || node.block === "core" || node.kind === "core"))) {
          ctx.globalAlpha = Math.min(1, a * 1.1);
          const mid = size * 2.65;
          ctx.drawImage(spr, p.x - mid / 2, p.y - mid / 2, mid, mid);
        }
        ctx.globalAlpha = Math.min(1, a * 0.92);
        ctx.fillStyle = "rgba(255,255,255,0.94)";
        ctx.beginPath();
        ctx.arc(p.x, p.y, Math.max(0.45, size * 0.32), 0, Math.PI * 2);
        ctx.fill();
        if (size > 2.1 && (node.pinned || node.block === "core" || node.kind === "core" || isSel || isHover)) {
          ctx.globalAlpha = Math.min(0.55, a * 0.38);
          ctx.strokeStyle = info.color;
          ctx.lineWidth = 0.55;
          ctx.beginPath();
          ctx.moveTo(p.x - size * 2.5, p.y); ctx.lineTo(p.x + size * 2.5, p.y);
          ctx.moveTo(p.x, p.y - size * 2.5); ctx.lineTo(p.x, p.y + size * 2.5);
          ctx.stroke();
        }
        if (isSel || isHover || isMatch) {
          ctx.globalAlpha = 1;
          ctx.strokeStyle = isSel ? "#ffffff" : (isMatch ? "#b6deff" : "rgba(220,236,255,.85)");
          ctx.lineWidth = isSel ? 1.4 : 0.9;
          ctx.shadowColor = isSel ? "rgba(255,255,255,0.8)" : "rgba(120,180,255,0.5)";
          ctx.shadowBlur = 8;
          ctx.beginPath();
          ctx.arc(p.x, p.y, size * 1.9 + 2.2, 0, Math.PI * 2);
          ctx.stroke();
          ctx.shadowBlur = 0;
          labels.push({ p, node, priority: isSel ? 100 : isHover ? 90 : isMatch ? 80 : 50 });
        } else if (showLabels && (node.pinned || node.block === "core" || node.kind === "core") && p.s > 0.1 && alpha > 0.24) {
          labels.push({ p, node, priority: 10 });
        }
      }
      ctx.restore();
      if (labels.length) drawLabels(labels);
      dirty = false;
    }

    function drawLabels(labels) {
      labels.sort((a, b) => b.priority - a.priority);
      const maxLabels = W < 700 ? 16 : 30;
      const placed = [];
      ctx.save();
      ctx.font = "11px system-ui, -apple-system, 'Noto Sans SC', 'PingFang SC', sans-serif";
      ctx.textBaseline = "middle";
      for (const l of labels.slice(0, maxLabels)) {
        const text = (l.node.kind === "core" || l.node.block === "core" ? "✦ " : "") + (l.node.summary || "").slice(0, 30);
        if (!text) continue;
        const tw = ctx.measureText(text).width;
        let lx = l.p.x + 10, ly = l.p.y - 10;
        if (lx + tw + 12 > W - 8) lx = l.p.x - tw - 22;
        if (ly < 20) ly = 20;
        const box = [lx - 6, ly - 10, lx + tw + 8, ly + 10];
        if (placed.some((b) => !(box[2] < b[0] || box[0] > b[2] || box[3] < b[1] || box[1] > b[3]))) continue;
        placed.push(box);
        const accent = kindInfo(l.node.kind).color;
        ctx.fillStyle = "rgba(5,10,27,0.82)";
        ctx.strokeStyle = "rgba(143,178,255,0.18)";
        ctx.lineWidth = 0.7;
        if (ctx.roundRect) {
          ctx.beginPath();
          ctx.roundRect(box[0], box[1], box[2] - box[0], box[3] - box[1], 7);
          ctx.fill();
          ctx.stroke();
        } else {
          ctx.fillRect(box[0], box[1], box[2] - box[0], box[3] - box[1]);
        }
        ctx.fillStyle = accent;
        ctx.globalAlpha = 0.85;
        ctx.fillRect(box[0] + 2, box[1] + 4, 1.5, box[3] - box[1] - 8);
        ctx.globalAlpha = 1;
        ctx.fillStyle = "#e9efff";
        ctx.fillText(text, lx, ly);
      }
      ctx.restore();
    }

    function frame(ts) {
      requestAnimationFrame(frame);
      if (!lastFrame) lastFrame = ts;
      const elapsed = ts - lastFrame;
      if (elapsed < (W < 700 ? 34 : 24)) return;
      if (document.hidden) return;
      const idle = ts - lastInteraction >= idleMs;
      if (!dirty && !(autoRotate && idle)) return;
      lastFrame = ts;
      if (autoRotate && !dragging && idle) {
        yaw += 0.000075 * Math.min(64, elapsed);
      }
      const targetPitch = topView ? -1.55 : DEFAULT_PITCH;
      if (Math.abs(pitch - targetPitch) > 0.002 && !dragging) pitch += (targetPitch - pitch) * 0.11;
      draw(ts);
      frameMs = frameMs * 0.9 + 16 * 0.1;
    }

    function pick(mx, my) {
      let best = null, bestD = 18 * 18;
      for (const p of lastProjected) {
        const dx = p.x - mx, dy = p.y - my;
        const d = dx * dx + dy * dy;
        if (d < bestD) { bestD = d; best = p.node; }
      }
      return best;
    }
    function localXY(ev) {
      const r = canvas.getBoundingClientRect();
      return { x: ev.clientX - r.left, y: ev.clientY - r.top };
    }
    function onPointerDown(ev) {
      lastInteraction = performance.now();
      canvas.setPointerCapture && canvas.setPointerCapture(ev.pointerId);
      pointers.set(ev.pointerId, localXY(ev));
      if (pointers.size === 1) {
        dragging = true; moved = 0; lastX = ev.clientX; lastY = ev.clientY;
        canvas.classList.add("dragging");
      } else if (pointers.size === 2) {
        dragging = false;
        pinching = true;
        canvas.classList.remove("dragging");
        const pts = [...pointers.values()];
        pinchStart = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        pinchZoom = zoom;
      }
    }
    function onPointerMove(ev) {
      if (pointers.has(ev.pointerId)) pointers.set(ev.pointerId, localXY(ev));
      if (pointers.size === 2 && pinchStart > 0) {
        const pts = [...pointers.values()];
        const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        zoom = Math.max(0.35, Math.min(9, pinchZoom * (dist / pinchStart)));
        dirty = true;
        return;
      }
      if (pinching) return;
      if (dragging) {
        const dx = ev.clientX - lastX, dy = ev.clientY - lastY;
        moved += Math.abs(dx) + Math.abs(dy);
        lastX = ev.clientX; lastY = ev.clientY;
        lastInteraction = performance.now();
        yaw += dx * 0.0052;
        if (topView && Math.abs(dy) > 1) {
          topView = false;
          callbacks.onTopViewChange(false);
        }
        pitch = Math.max(-1.55, Math.min(1.55, pitch - dy * 0.0048));
        dirty = true;
        return;
      }
      const pt = localXY(ev);
      const node = pick(pt.x, pt.y);
      if (node) {
        if (hoverId !== Number(node.id)) { hoverId = Number(node.id); dirty = true; }
        canvas.style.cursor = "pointer";
        callbacks.onHover(node, ev.clientX, ev.clientY);
      } else {
        if (hoverId !== null) { hoverId = null; dirty = true; }
        canvas.style.cursor = "grab";
        callbacks.onHover(null);
      }
    }
    function onPointerUp(ev) {
      pointers.delete(ev.pointerId);
      if (pointers.size < 2) { pinchStart = 0; pinching = false; }
      if (dragging && pointers.size === 0) {
        dragging = false;
        canvas.classList.remove("dragging");
        if (moved < 7) {
          const pt = localXY(ev);
          const node = pick(pt.x, pt.y);
          if (node) {
            selectedId = Number(node.id);
            callbacks.onSelect(node);
          } else {
            selectedId = null;
            callbacks.onHover(null);
          }
          dirty = true;
        }
      }
    }
    function onWheel(ev) {
      ev.preventDefault();
      lastInteraction = performance.now();
      zoom = Math.max(0.35, Math.min(9, zoom * Math.exp(-ev.deltaY * 0.0012)));
      dirty = true;
    }
    function onDoubleClick(ev) {
      lastInteraction = performance.now();
      const pt = localXY(ev);
      const node = pick(pt.x, pt.y);
      if (node) {
        selectedId = Number(node.id);
        callbacks.onSelect(node);
        dirty = true;
      }
    }

    canvas.addEventListener("pointerdown", onPointerDown);
    canvas.addEventListener("pointermove", onPointerMove);
    canvas.addEventListener("pointerup", onPointerUp);
    canvas.addEventListener("pointercancel", onPointerUp);
    canvas.addEventListener("pointerleave", () => { hoverId = null; callbacks.onHover(null); });
    canvas.addEventListener("wheel", onWheel, { passive: false });
    canvas.addEventListener("dblclick", onDoubleClick);
    window.addEventListener("resize", resize);
    window.addEventListener("pointerdown", () => { lastInteraction = performance.now(); }, { passive: true });
    window.addEventListener("keydown", () => { lastInteraction = performance.now(); });
    window.addEventListener("wheel", () => { lastInteraction = performance.now(); }, { passive: true });

    resize();
    requestAnimationFrame(frame);

    return {
      setData,
      setQuery(q) { query = (q || "").trim().toLowerCase(); lastInteraction = performance.now(); dirty = true; },
      setKindFilter(set) { kindFilter = set; lastInteraction = performance.now(); dirty = true; },
      setDays(d) { daysAhead = Number(d) || 0; lastInteraction = performance.now(); dirty = true; },
      setAutoRotate(v) { autoRotate = !!v; lastInteraction = performance.now(); dirty = true; },
      setShowLabels(v) { showLabels = !!v; dirty = true; },
      setTopView(v) { topView = !!v; lastInteraction = performance.now(); dirty = true; },
      setIdleDelay(ms) { idleMs = Math.max(0, Number(ms) || 0); lastInteraction = performance.now(); dirty = true; },
      noteActivity() { lastInteraction = performance.now(); },
      reset() { yaw = 0.62; pitch = DEFAULT_PITCH; zoom = 1; topView = false; lastInteraction = performance.now(); dirty = true; },
      select(id) { selectedId = id === null || id === undefined ? null : Number(id); dirty = true; },
      refreshLayout() { layout(); },
      resize,
      getNode() { return nodes.find((n) => Number(n.id) === selectedId); },
      getView() {
        return {
          yaw, pitch, zoom, topView, autoRotate, showLabels, idleMs,
          idleFor: performance.now() - lastInteraction,
        };
      },
    };
  }

  window.MemoryGalaxy = {
    KINDS, KIND_KEYS, STATE_LABEL, kindInfo, retentionAt, stateOf, create,
  };
})();
