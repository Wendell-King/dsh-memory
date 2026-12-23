/* Memory Galaxy — a dependency-free Canvas 2D star map for the local memory store.
 * Layout: long-term/core memories near the core, weaker/short-term memories on
 * three logarithmic spiral arms. The forgetting slider re-evaluates retention
 * locally for up to ±365 days. */
(function () {
  "use strict";

  const DAY = 86400000;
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

  const STATE_LABEL = { vivid: "清晰", faded: "模糊", trace: "影子", gone: "沉底" };

  function hash01(n) {
    let x = Math.imul((n | 0) ^ 0x9e3779b9, 0x85ebca6b);
    x ^= x >>> 13; x = Math.imul(x, 0xc2b2ae35); x ^= x >>> 16;
    return (x >>> 0) / 4294967296;
  }
  function gauss(n) {
    return (hash01(n * 7 + 3) + hash01(n * 13 + 5) + hash01(n * 29 + 11) - 1.5) / 1.5;
  }

  function hexToRgb(hex) {
    const h = hex.replace("#", "");
    const v = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
    return [parseInt(v.slice(0, 2), 16), parseInt(v.slice(2, 4), 16), parseInt(v.slice(4, 6), 16)];
  }

  function makeGlowSprite(rgb) {
    const size = 64;
    const c = document.createElement("canvas");
    c.width = c.height = size;
    const g = c.getContext("2d");
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, "rgba(255,255,255,0.85)");
    grad.addColorStop(0.12, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.85)`);
    grad.addColorStop(0.3, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.28)`);
    grad.addColorStop(0.62, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},0.07)`);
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

    let nodes = [];
    let edges = [];
    let edgeMap = new Map();
    let pos = new Map();
    let now = Date.now();
    let W = 0, H = 0, DPR = 1;
    const DEFAULT_PITCH = -0.55;
    let idleMs = 10000;
    let lastInteraction = performance.now();
    let yaw = 0.62, pitch = DEFAULT_PITCH, zoom = 1, autoRotate = true, showLabels = true;
    let topView = false, query = "", kindFilter = new Set(KIND_KEYS);
    let daysAhead = 0, selectedId = null, hoverId = null, tempPinId = null;
    let dragging = false, moved = 0, lastX = 0, lastY = 0;
    const pointers = new Map();
    let pinchStart = 0, pinchZoom = 1;
    let lastProjected = [];
    let lastFrame = 0, frameMs = 16, lowQuality = false;
    let dirty = true, raf = 0;
    let dust = [];
    const sprites = new Map();
    const rgbCache = new Map();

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

    function resize() {
      DPR = Math.min(window.devicePixelRatio || 1, 2);
      W = canvas.clientWidth || window.innerWidth;
      H = canvas.clientHeight || window.innerHeight;
      canvas.width = Math.max(1, Math.round(W * DPR));
      canvas.height = Math.max(1, Math.round(H * DPR));
      ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
      dirty = true;
    }

    function buildDust() {
      dust = [];
      for (let i = 0; i < 1100; i++) {
        const r = 900 + hash01(i * 3 + 1) * 1700;
        const th = hash01(i * 5 + 2) * Math.PI * 2;
        const ph = (hash01(i * 7 + 3) - 0.5) * Math.PI;
        dust.push({
          x: r * Math.cos(ph) * Math.cos(th),
          y: r * Math.sin(ph) * 0.55,
          z: r * Math.cos(ph) * Math.sin(th),
          a: 0.12 + hash01(i * 11 + 4) * 0.4,
          s: 0.6 + hash01(i * 13 + 5) * 1.2,
          tw: hash01(i * 17 + 6) * 6.28,
        });
      }
    }

    function layout() {
      now = Date.now();
      const sorted = nodes.slice().sort((a, b) => {
        const wa = Number(a.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(a.use_count || 0)) * (0.4 + 0.6 * retentionAt(a, 0, now));
        const wb = Number(b.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(b.use_count || 0)) * (0.4 + 0.6 * retentionAt(b, 0, now));
        return wb - wa;
      });
      pos = new Map();
      const n = sorted.length;
      sorted.forEach((node, idx) => {
        const id = Number(node.id);
        const rank = n > 1 ? idx / (n - 1) : 0;
        const isCore = node.pinned || node.block === "core" || node.kind === "core";
        let r, y;
        if (isCore) {
          r = 18 + hash01(id * 3 + 7) * 105;
          y = gauss(id) * 26;
        } else {
          const maxR = Math.min(1350, 180 + n * 24);
          r = 140 + Math.pow(rank, 0.78) * (maxR - 140) + (hash01(id * 19 + 2) - 0.5) * 55;
          y = gauss(id * 3 + 1) * (14 + r * 0.055);
        }
        const arm = id % 3;
        const jitter = (hash01(id * 23 + 9) - 0.5) * 0.7;
        const theta = (arm / 3) * Math.PI * 2 + 2.55 * Math.log(r / 55 + 1) + jitter;
        pos.set(id, {
          x: Math.cos(theta) * r,
          y,
          z: Math.sin(theta) * r,
          r,
        });
      });
      edgeMap = new Map();
      for (const e of edges) {
        const a = Number(e.from_id), b = Number(e.to_id);
        if (!edgeMap.has(a)) edgeMap.set(a, []);
        edgeMap.get(a).push(b);
        if (!edgeMap.has(b)) edgeMap.set(b, []);
        edgeMap.get(b).push(a);
      }
      dirty = true;
    }

    function setData(newNodes, newEdges) {
      nodes = newNodes || [];
      edges = newEdges || [];
      if (!nodes.length) { selectedId = null; tempPinId = null; }
      layout();
    }

    function project(x, y, z) {
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const x1 = x * cy - z * sy;
      const z1 = x * sy + z * cy;
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const y1 = y * cp - z1 * sp;
      const z2 = y * sp + z1 * cp;
      const focal = 1600;
      const baseScale = Math.min(W, H) / 3300;
      const s = (focal / (focal + z2 + 520)) * zoom * baseScale * 1.55;
      return { x: W / 2 + x1 * s, y: H / 2 - y1 * s, s, z: z2 };
    }

    function matchesQuery(node) {
      if (!query) return true;
      const hay = ((node.summary || "") + " " + (node.scope_label || "") + " " + (node.kind || "")).toLowerCase();
      return hay.includes(query);
    }

    function nodeAlpha(node, r) {
      let a = r >= 0.6 ? 1 : r >= 0.3 ? 0.62 : r >= 0.12 ? 0.3 : 0.075;
      if (!kindFilter.has(node.kind)) a *= 0.07;
      if (query && !matchesQuery(node)) a *= 0.1;
      return a;
    }

    function drawBackground() {
      const bg = ctx.createRadialGradient(W * 0.5, H * 0.46, 0, W * 0.5, H * 0.46, Math.max(W, H) * 0.75);
      bg.addColorStop(0, "#0c193d");
      bg.addColorStop(0.42, "#070d22");
      bg.addColorStop(1, "#02030a");
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, W, H);
    }

    function drawDust(time) {
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      for (const d of dust) {
        const p = project(d.x, d.y, d.z);
        if (p.x < -10 || p.y < -10 || p.x > W + 10 || p.y > H + 10) continue;
        const tw = 0.7 + 0.3 * Math.sin(time * 0.0012 + d.tw);
        ctx.fillStyle = `rgba(170,200,255,${(d.a * tw * Math.min(1, zoom * 0.8)).toFixed(3)})`;
        const s = Math.max(0.5, d.s * zoom * 0.9);
        ctx.fillRect(p.x, p.y, s, s);
      }
      ctx.restore();
    }

    function drawEdges(selected, projectedById) {
      if (!edges.length) return;
      if (!selected) return;
      ctx.save();
      ctx.lineWidth = 0.6;
      const neighbors = selected ? new Set(edgeMap.get(selected.id) || []) : null;
      let drawn = 0;
      for (const e of edges) {
        const a = projectedById.get(Number(e.from_id));
        const b = projectedById.get(Number(e.to_id));
        if (!a || !b) continue;
        const isSel = selected && (Number(e.from_id) === selected.id || Number(e.to_id) === selected.id);
        if (!isSel) continue;
        ctx.strokeStyle = "rgba(160,200,255,0.38)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }
      ctx.restore();
    }

    function draw(time) {
      if (!W || !H) return;
      drawBackground();
      drawDust(time);

      // core glow
      const core = project(0, 0, 0);
      const coreSprite = spriteFor(KINDS.core.color);
      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      const gs = Math.min(W, H) * (0.26 + 0.05 * Math.sin(time * 0.0008)) * Math.min(1.6, zoom);
      ctx.globalAlpha = 0.13;
      ctx.drawImage(coreSprite, core.x - gs / 2, core.y - gs / 2, gs, gs);
      ctx.restore();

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

      drawEdges(nodes.find((n) => Number(n.id) === selectedId), projectedById);

      const selected = nodes.find((n) => Number(n.id) === selectedId);
      const drawList = lastProjected
        .filter((p) => p.x > -40 && p.x < W + 40 && p.y > -40 && p.y < H + 40)
        .sort((a, b) => b.z - a.z); // far first, near last

      ctx.save();
      ctx.globalCompositeOperation = "lighter";
      let labels = [];
      for (const p of drawList) {
        const node = p.node;
        const r = retentionAt(node, daysAhead, now);
        let alpha = nodeAlpha(node, r);
        if (lowQuality && alpha < 0.12 && Number(node.id) !== selectedId) continue;
        if (alpha < 0.02) continue;
        const info = kindInfo(node.kind);
        const spr = spriteFor(info.color);
        const weight = Number(node.importance || 0.5) * 2.5 * (1 + 0.5 * Math.log1p(node.use_count || 0));
        let size = (0.95 + Math.sqrt(Math.max(0, weight)) * 0.62) * Math.min(2.1, Math.max(0.7, p.s * 900)) * (0.5 + 0.6 * Math.min(1, r));
        if (node.pinned || node.block === "core" || node.kind === "core") size *= 1.3;
        size = Math.max(0.9, Math.min(7, size));
        ctx.globalAlpha = Math.min(1, alpha * 0.92);
        const d = size * 4.0;
        ctx.drawImage(spr, p.x - d / 2, p.y - d / 2, d, d);

        const isSel = Number(node.id) === selectedId;
        const isHover = Number(node.id) === hoverId;
        const isTemp = Number(node.id) === tempPinId;
        const isMatch = query && matchesQuery(node);
        if (isSel || isHover || isTemp || isMatch) {
          ctx.globalAlpha = 1;
          ctx.strokeStyle = isSel ? "#ffffff" : (isMatch ? "#9fd4ff" : "rgba(255,255,255,.7)");
          ctx.lineWidth = isSel ? 1.6 : 1;
          ctx.beginPath();
          ctx.arc(p.x, p.y, size * 1.7 + 2, 0, Math.PI * 2);
          ctx.stroke();
          labels.push({ p, node, priority: isSel ? 100 : isHover ? 90 : isMatch ? 80 : 50 });
        } else if (showLabels && (node.pinned || node.block === "core" || node.kind === "core") && p.s > 0.18 && alpha > 0.3) {
          labels.push({ p, node, priority: 10 });
        }
      }
      ctx.restore();

      // labels
      if (labels.length) {
        labels.sort((a, b) => b.priority - a.priority);
        const maxLabels = W < 700 ? 14 : 28;
        const placed = [];
        ctx.save();
        ctx.font = "11px system-ui, -apple-system, 'Noto Sans SC', sans-serif";
        ctx.textBaseline = "middle";
        for (const l of labels.slice(0, maxLabels)) {
          const text = (l.node.kind === "core" || l.node.block === "core" ? "★ " : "") + (l.node.summary || "").slice(0, 26);
          if (!text) continue;
          const tw = ctx.measureText(text).width;
          let lx = l.p.x + 9, ly = l.p.y - 9;
          if (lx + tw > W - 8) lx = l.p.x - tw - 9;
          if (ly < 18) ly = 18;
          const box = [lx - 3, ly - 8, lx + tw + 3, ly + 8];
          if (placed.some((b) => !(box[2] < b[0] || box[0] > b[2] || box[3] < b[1] || box[1] > b[3]))) continue;
          placed.push(box);
          ctx.fillStyle = "rgba(5,8,22,0.72)";
          ctx.fillRect(box[0], box[1], box[2] - box[0], box[3] - box[1]);
          ctx.fillStyle = "#e8eeff";
          ctx.fillText(text, lx, ly);
        }
        ctx.restore();
      }
      dirty = false;
    }

    function frame(ts) {
      raf = requestAnimationFrame(frame);
      if (!lastFrame) lastFrame = ts;
      const elapsed = ts - lastFrame;
      if (elapsed < 31 && !dirty) return;
      lastFrame = ts;
      const idle = ts - lastInteraction >= idleMs;
      if (autoRotate && !dragging && idle) yaw += 0.0000875 * Math.min(64, elapsed);
      const targetPitch = topView ? -1.55 : DEFAULT_PITCH;
      if (Math.abs(pitch - targetPitch) > 0.002 && !dragging) pitch += (targetPitch - pitch) * 0.12;
      const t0 = performance.now();
      draw(ts);
      frameMs = frameMs * 0.9 + (performance.now() - t0) * 0.1;
      lowQuality = frameMs > 26 && nodes.length > 1200;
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
      if (pointers.size < 2) pinchStart = 0;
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
            dirty = true;
          }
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
        tempPinId = Number(node.id);
        selectedId = tempPinId;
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
    buildDust();
    raf = requestAnimationFrame(frame);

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
