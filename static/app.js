/* 宝记 前端：响应式 SPA，hash 路由，移动端优先。 */
(function () {
  "use strict";

  const NAV = [
    { key: "overview", label: "概览", ico: "🏠" },
    { key: "photos", label: "照片", ico: "📷" },
    { key: "milestone", label: "事件", ico: "⭐" },
    { key: "feeding", label: "喂养", ico: "🍼" },
    { key: "sleep", label: "睡眠", ico: "😴" },
    { key: "diaper", label: "尿布", ico: "💧" },
    { key: "growth", label: "生长", ico: "📈" },
    { key: "health", label: "健康", ico: "🩺" },
    { key: "settings", label: "设置", ico: "⚙️" },
  ];
  const MOBILE_NAV_HIDE = new Set(["settings"]);   // 移动端底部导航隐藏项（设置走顶部 ⚙ 按钮）

  let token = localStorage.getItem("baoji_token") || "";
  let authRequired = true;
  let baby = null;            // 单宝宝对象
  let whoLms = null;          // WHO LMS 参考缓存
  let ROLE = "admin";         // 当前账号角色：admin / parent / nanny（免验证模式视为 admin）
  const LIST_CACHE = {};      // 各模块当前列表（供编辑弹窗取值）

  // 角色能力：admin 全开；parent 只读；nanny 可录入（除照片）但不可见照片墙与事件配图
  function canWrite() { return ROLE === "admin" || ROLE === "nanny"; }
  function isAdmin() { return ROLE === "admin" || ROLE === "noauth"; }
  // 版本号由 index.html 注入（__APPVER__ → 后端 /api/config 的同一真源），不再两边硬编码；
  // 直接打开 app.js 之类拿不到注入值时才用这里的兜底值。
  const BUILD_VER = window.__BJ_VER__ || "1.0.14";
  const ROLE_LABEL = { admin: "管理员", parent: "只读", nanny: "保姆" };
  async function loadRole() {
    if (!authRequired) { ROLE = "admin"; return; }
    try {
      const me = await api("GET", "/me");
      ROLE = me.role || "admin";
    } catch (e) { ROLE = null; }
    // 角色拿不到（旧 token / 未登录）时绝不能按"管理员"放行：直接退回登录页
    if (!ROLE) { logout(); throw new Error("会话失效，请重新登录"); }
  }
  // 角色徽标：任何页面都能一眼确认当前是以哪个身份登录的
  function roleBadge() {
    if (ROLE === "admin" || ROLE === "noauth") return `<span class="role-badge admin">管理员</span>`;
    if (!ROLE) return `<span class="role-badge unknown">未知</span>`;
    return `<span class="role-badge ${ROLE}">${ROLE_LABEL[ROLE] || ROLE}</span>`;
  }
  // 前端版本自愈：旧标签页里跑着旧 app.js 时，切回前台立刻强刷，避免"改了代码却不生效"
  async function guardStaleFrontend() {
    if (!navigator.onLine) return;
    try {
      const cfg = await (await fetch("/api/config", { cache: "no-store" })).json();
      if (cfg.version && cfg.version !== BUILD_VER) {
        // 每个版本只强刷一次：万一前后端版本本身没对齐（如忘了同步 VERSION 文件），
        // 不能反复 reload 把页面卡死在刷循环里。
        const key = "bj_stale_reload_" + cfg.version;
        if (sessionStorage.getItem(key)) {
          console.warn("[宝记] 前端版本 " + BUILD_VER + " 与后端 " + cfg.version + " 不一致，但已尝试刷新过，跳过");
          return;
        }
        sessionStorage.setItem(key, "1");
        location.reload(true);
      }
    } catch (e) { /* 离线忽略 */ }
  }

  // ---------- 工具 ----------
  function toast(msg) {
    const t = document.getElementById("toast");
    t.textContent = msg;
    t.classList.add("show");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => t.classList.remove("show"), 1800);
  }
  async function api(method, path, body, isForm) {
    const headers = { "X-Token": token };
    const opts = { method, headers };
    if (body) {
      if (isForm) opts.body = body;
      else { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    }
    const res = await fetch("/api" + path, opts);
    if (res.status === 401) { logout(); throw new Error("未授权"); }
    if (!res.ok) {
      const e = await res.json().catch(() => ({}));
      throw new Error(e.detail || "请求失败");
    }
    if (method !== "GET") invalidateLists();   // 任何写操作后立即失效列表缓存，下次渲染拉最新
    if (res.status === 204) return null;
    return res.json();
  }
  // 同 api()（仅 GET），但额外返回响应头里的 X-Total-Count（用于照片墙分页判断「还有更多」）
  async function apiCount(method, path) {
    const res = await fetch("/api" + path, { method, headers: { "X-Token": token } });
    if (res.status === 401) { logout(); throw new Error("未授权"); }
    if (!res.ok) {
      const e = await res.json().catch(() => ({}));
      throw new Error(e.detail || "请求失败");
    }
    const total = parseInt(res.headers.get("X-Total-Count") || "0", 10) || 0;
    const data = await res.json();
    return { data, total };
  }
  async function download(path, fname) {
    const res = await fetch("/api" + path, { headers: { "X-Token": token } });
    if (!res.ok) { toast("导出失败"); return; }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = fname; a.click();
    URL.revokeObjectURL(url);
    toast("已开始下载");
  }
  function nowLocal() {
    const d = new Date();
    d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
    return d.toISOString().slice(0, 16);
  }
  function toISO(v) { return !v ? null : (v.length === 16 ? v + ":00" : v); }
  function dtVal(v) { return v ? String(v).slice(0, 16) : ""; }   // datetime-local 回填

  // ---------- 自定义日期时间滚轮选择器（替代浏览器原生弹层） ----------
  // 所有 input[type=datetime-local] 转为隐藏值载体 + 一个触发按钮；点击弹出底部滚轮抽屉。
  // 滚轮用 CSS scroll-snap 实现，原生触感、无截断、跨设备外观统一。
  // 原始 input 仍保留 id 与 value → 现有 v(id)/.value 读取逻辑零改动。
  let _bjPickerBuilt = false, _bjPickerEl = null, _bjCurrent = null;
  const _bjYearFrom = 2018, _bjYearTo = (new Date().getFullYear() + 2);
  const _BJ_NARROW = window.matchMedia("(max-width: 768px)");   // 窄屏=移动端：点按钮弹滚轮；宽屏=桌面：可编辑文本框+图标弹滚轮
  function _bjDebounce(fn, ms) { let t; return function () { clearTimeout(t); t = setTimeout(() => fn.apply(null, arguments), ms); }; }
  function _bjFmtTrigger(v) { return v ? fmt(v.replace("T", " ")) : "选择日期时间"; }
  // 统一把值同步到触发元素（桌面端是 input→设 .value，移动端是 button→设 textContent）
  function _bjSyncTrig(trig, val) {
    const txt = _bjFmtTrigger(val);
    if (trig.tagName === "INPUT") trig.value = val ? txt : "";
    else trig.textContent = txt;
    if (val) delete trig.dataset.empty; else trig.dataset.empty = "1";
  }
  function _bjYears() { const a = []; for (let y = _bjYearFrom; y <= _bjYearTo; y++) a.push({ value: y, label: y + "年" }); return a; }
  function _bjMonths() { const a = []; for (let i = 1; i <= 12; i++) a.push({ value: i, label: i + "月" }); return a; }
  function _bjDays(y, m) { const n = new Date(y, m, 0).getDate(); const a = []; for (let i = 1; i <= n; i++) a.push({ value: i, label: i + "日" }); return a; }
  function _bjHours() { const a = []; for (let i = 0; i < 24; i++) a.push({ value: i, label: String(i).padStart(2, "0") }); return a; }
  function _bjMinutes() { const a = []; for (let i = 0; i < 60; i++) a.push({ value: i, label: String(i).padStart(2, "0") }); return a; }
  function _bjInstallOne(el) {
    if (el.dataset.bjdt) return;
    el.dataset.bjdt = "1";
    if (!_BJ_NARROW.matches) {
      // 桌面端：保留浏览器原生 datetime-local 控件。它自带「日期 + 时间」双选择面板，
      // 不需要手敲文字、也没有移动端弹层横向截断的问题，故不做任何替换，直接展示原生控件。
      return;
    }
    // 移动端：原生 datetime 弹层在手机上会被横向截断，故隐藏原生 input，改用按钮触发底部滚轮。
    el.style.display = "none";
    const trig = document.createElement("button");
    trig.type = "button";
    trig.className = "bj-dt-trigger";
    trig.textContent = _bjFmtTrigger(el.value);
    if (!el.value) trig.dataset.empty = "1";
    trig.addEventListener("click", (e) => { e.preventDefault(); _bjOpen(el, trig); });
    el.after(trig);
    el.addEventListener("input", () => _bjSyncTrig(trig, el.value));
  }
  function _bjScan() {
    document.querySelectorAll('input[type="datetime-local"]:not([data-bjdt])').forEach(_bjInstallOne);
  }
  function installCustomDatetime() {
    if (_bjPickerBuilt) return;
    _bjPickerBuilt = true;
    _bjScan();
    // 只观察主视图 #view 的「直接子节点」变动（即整页重渲染 view.innerHTML=... 时），
    // 不再监听 subtree。之前挂在 body+subtree 上，每次任何深层 DOM 变动（列表分页 innerHTML、
    // ECharts 画布重绘、spinner 文本）都会触发一次全文档 querySelectorAll 扫描，在图表/列表
    // 频繁重绘时造成可感知卡顿——这正是「近期记录变慢」的根因。编辑弹窗挂在 body 上，
    // 故在弹窗构建后再显式调一次 _bjScan()（见 openFormModal / openFeedingModal）。
    const view = document.getElementById("view");
    if (view) {
      let pending = false;
      const obs = new MutationObserver(() => { if (pending) return; pending = true;
        requestAnimationFrame(() => { pending = false; _bjScan(); }); });
      obs.observe(view, { childList: true });
    }
  }
  function _bjBuildSheet() {
    const mask = document.createElement("div");
    mask.className = "bj-wheel-mask";
    mask.innerHTML = `<div class="bj-wheel-sheet" role="dialog" aria-label="选择日期时间">
        <div class="bj-wheel-head">
          <button type="button" class="bj-wheel-cancel">取消</button>
          <div class="bj-wheel-title">选择日期时间</div>
          <button type="button" class="bj-wheel-ok">确定</button>
        </div>
        <div class="bj-wheel-cols">
          <div class="bj-wheel-col" data-k="Y"></div>
          <div class="bj-wheel-col" data-k="M"></div>
          <div class="bj-wheel-col" data-k="D"></div>
          <div class="bj-wheel-col" data-k="h"></div>
          <div class="bj-wheel-col" data-k="m"></div>
          <div class="bj-wheel-band"></div>
        </div>
      </div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (e) => { if (e.target === mask) _bjClose(); });
    mask.querySelector(".bj-wheel-cancel").addEventListener("click", _bjClose);
    mask.querySelector(".bj-wheel-ok").addEventListener("click", _bjConfirm);
    return mask;
  }
  function _bjFillCol(col, items, selVal) {
    const h = col.clientHeight || 220, ih = 40;
    const pad = Math.max(0, Math.floor(h / 2 - ih / 2));
    col.innerHTML = "";
    const pt = document.createElement("div"); pt.style.height = pad + "px"; col.appendChild(pt);
    items.forEach((it) => {
      const d = document.createElement("div");
      d.className = "bj-wheel-item"; d.textContent = it.label; d.dataset.val = it.value;
      col.appendChild(d);
    });
    const pb = document.createElement("div"); pb.style.height = pad + "px"; col.appendChild(pb);
    let sel = items.findIndex((it) => it.value === selVal);
    if (sel < 0) sel = 0;
    const target = col.children[1 + sel];
    if (target) col.scrollTop = target.offsetTop - col.clientHeight / 2 + ih / 2;
  }
  function _bjReadCol(col) {
    const center = col.scrollTop + col.clientHeight / 2;
    let best = null, bestDiff = Infinity;
    col.querySelectorAll(".bj-wheel-item").forEach((it) => {
      const c = it.offsetTop + it.offsetHeight / 2;
      const diff = Math.abs(c - center);
      if (diff < bestDiff) { bestDiff = diff; best = it.dataset.val; }
    });
    return best;
  }
  function _bjOpen(el, trig) {
    _bjCurrent = { el, trig };
    if (!_bjPickerEl) _bjPickerEl = _bjBuildSheet();
    _bjPickerEl.classList.add("show");
    document.body.style.overflow = "hidden";
    const v = el.value || nowLocal();
    const [dp, tp] = v.split("T");
    const [Y, M, D] = (dp || "").split("-").map(Number);
    const [h, m] = (tp || "00:00").split(":").map(Number);
    const cols = _bjPickerEl.querySelectorAll(".bj-wheel-col");
    const Yc = cols[0], Mc = cols[1], Dc = cols[2], hc = cols[3], mc = cols[4];
    _bjFillCol(Yc, _bjYears(), Y || new Date().getFullYear());
    _bjFillCol(Mc, _bjMonths(), M || 1);
    _bjFillCol(Dc, _bjDays(Y || new Date().getFullYear(), M || 1), D || 1);
    _bjFillCol(hc, _bjHours(), h || 0);
    _bjFillCol(mc, _bjMinutes(), m || 0);
    const rebuildDay = () => {
      const y = +_bjReadCol(Yc), mo = +_bjReadCol(Mc);
      const cur = +_bjReadCol(Dc) || 1;
      const max = _bjDays(y, mo).length;
      _bjFillCol(Dc, _bjDays(y, mo), Math.min(cur, max));
    };
    [Yc, Mc].forEach((c) => { c.removeEventListener("scroll", c._rd); c._rd = rebuildDay; c.addEventListener("scroll", _bjDebounce(rebuildDay, 120), { passive: true }); });
    Yc.scrollTop = Yc.scrollTop; // 触发一次 snap 复位
  }
  function _bjClose() {
    if (_bjPickerEl) _bjPickerEl.classList.remove("show");
    document.body.style.overflow = "";
    _bjCurrent = null;
  }
  function _bjConfirm() {
    if (!_bjCurrent) return _bjClose();
    const { el, trig } = _bjCurrent;
    const cols = _bjPickerEl.querySelectorAll(".bj-wheel-col");
    const Y = +_bjReadCol(cols[0]), M = +_bjReadCol(cols[1]), D = +_bjReadCol(cols[2]);
    const h = +_bjReadCol(cols[3]), m = +_bjReadCol(cols[4]);
    const val = `${Y}-${String(M).padStart(2, "0")}-${String(D).padStart(2, "0")}T${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
    el.value = val;
    _bjSyncTrig(trig, val);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    _bjClose();
  }

  function fmt(dt) { return !dt ? "—" : String(dt).replace("T", " ").slice(0, 16); }
  function fmtDate(d) { return d ? String(d).slice(0, 10) : "—"; }
  // 日期时间 → 仅 HH:MM（概览里的时间点展示，如上一顿喂奶/上一觉起止）
  function hhmm(dt) {
    if (!dt) return "—";
    const s = String(dt).replace("T", " ");
    const parts = s.slice(11, 16);
    return parts || "—";
  }
  function v(id) { const el = document.getElementById(id); return el ? el.value.trim() : ""; }
  function num(id) { const el = document.getElementById(id); if (!el) return null; const x = el.value; return x === "" ? null : parseFloat(x); }
  function emptyMsg() { return `<div class="empty">暂无记录</div>`; }
  function loadingHtml(msg) { return `<div class="loading"><span class="spin"></span>${msg || "加载中…"}</div>`; }
  /** 应种日天数 → 友好文案：负数不再显示"还有 -3 天" */
  function dueText(x) {
    if (x.days_left == null) return "";
    if (x.days_left > 0) return `还有 ${x.days_left} 天`;
    if (x.days_left === 0) return "就是今天";
    return `已过 ${-x.days_left} 天`;
  }
  function escapeHtml(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
  /** 防抖：连续输入只在停止 wait 毫秒后触发一次（用于搜索/筛选输入框）。 */
  function debounce(fn, wait) {
    let t;
    return function (...args) { clearTimeout(t); t = setTimeout(() => fn.apply(this, args), wait); };
  }
  // ECharts 按需懒加载（首屏不再加载 ~1MB；喂养/生长页用到时再拉，缓存只拉一次）
  let _echartsLoading = null;
  function ensureEcharts() {
    if (window.echarts) return Promise.resolve();
    if (_echartsLoading) return _echartsLoading;
    _echartsLoading = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = "/static/vendor/echarts.min.js";
      s.onload = () => resolve();
      s.onerror = () => reject(new Error("图表库加载失败"));
      document.head.appendChild(s);
    });
    return _echartsLoading;
  }
  // 列表 TTL 缓存：重复进同一页面 60s 内复用，避免远程每次全量重拉历史
  const LIST_TTL = 60000;
  function cachedList(key, fetcher) {
    const ts = LIST_CACHE["__ts_" + key];
    if (ts && Date.now() - ts < LIST_TTL && Array.isArray(LIST_CACHE[key])) return Promise.resolve(LIST_CACHE[key]);
    return fetcher().then((data) => { LIST_CACHE[key] = data; LIST_CACHE["__ts_" + key] = Date.now(); return data; });
  }
  function invalidateLists() { for (const k of Object.keys(LIST_CACHE)) if (k.startsWith("__ts_")) delete LIST_CACHE[k]; }
  function isVideo(fname) { return /\.(mp4|mov|m4v|webm|avi|3gp)$/i.test(String(fname || "")); }
  // 封面（服务端首帧）生成失败时回退成 <video> 抽帧：img 无法直接变成 video，用 replaceWith 换节点
  window.__posterFallback = function (img, src, cls) {
    const v = document.createElement("video");
    v.className = cls || "thumb";
    v.src = src + "#t=0.1";          // 定位到开头帧
    v.muted = true;
    v.preload = "metadata";          // 只拉头部，不整段加载
    v.playsInline = true;
    img.replaceWith(v);
  };
  /** <img>/<video> 无法带请求头 → token 附带在查询参数 tok（服务端据此判角色）。 */
  function tokQ() { return token ? "&tok=" + encodeURIComponent(token) : ""; }
  function mediaThumb(fname, cls) {
    const q = tokQ();
    const src = "/static/uploads/" + fname;
    const full = encodeURIComponent(fname);
    if (isVideo(fname)) {
      // 服务端抽好的首帧封面（320px）：不必为一张缩略图加载整段视频，省流量且秒开
      return `<img class="${cls || "thumb"}" src="/media-poster?f=${full}${q}" alt="" loading="lazy" decoding="async"
        onerror="this.onerror=null;window.__posterFallback(this,'${encodeURI(src)}${q}','${cls || "thumb"}')">`;
    }
    // 小图走服务端 320px 缩略图缓存（WebP）；生成失败（如 HEIC）回退原图
    return `<img class="${cls || "thumb"}" src="/media-thumb?f=${full}${q}" alt="" loading="lazy" decoding="async"
      onerror="this.onerror=null;this.src='${encodeURI(src)}'">`;
  }

  // ---------- 登录 / 启动 ----------
  async function doLogin() {
    const btn = document.getElementById("loginBtn");
    if (btn.classList.contains("busy")) return;   // 防连点：请求在途时忽略后续点击
    btn.classList.add("busy");
    btn.innerHTML = `<span class="spin"></span>登录中…`;
    let stage = "login";
    try {
      const fd = new URLSearchParams();
      fd.set("password", document.getElementById("pwd").value);
      const res = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: fd,
      });
      if (!res.ok) { toast("口令错误"); return; }
      const data = await res.json();
      token = data.token;
      localStorage.setItem("baoji_token", token);
      stage = "boot";
      showBootMask();          // 过渡反馈：登录成功 → 首屏渲染完成
      await enterApp();
    } catch (e) {
      if (stage === "boot") { hideBootMask(); toast("进入失败，请重试"); }
      else toast("网络异常，请稍后重试");
    } finally {
      btn.classList.remove("busy");
      btn.innerHTML = "进入";
    }
  }
  /** 进入应用的过渡遮罩：盖住登录页/应用骨架，撤下时 route() 已铺好「页面加载中」占位 */
  function showBootMask(text) {
    const m = document.getElementById("bootMask");
    if (!m) return;
    document.getElementById("bootTxt").textContent = text || "正在进入宝记…";
    m.style.display = "flex";
  }
  function hideBootMask() {
    const m = document.getElementById("bootMask");
    if (m) m.style.display = "none";
  }
  function logout() {
    token = "";
    localStorage.removeItem("baoji_token");
    hideBootMask();
    document.getElementById("app").style.display = "none";
    document.getElementById("login").style.display = "flex";
  }

  async function bootstrap() {
    try {
      const cfg = await (await fetch("/api/config")).json();
      authRequired = cfg.auth_required;
    } catch (e) { authRequired = true; }
    // PWA：离线外壳缓存（弱网/无网时可看已加载页面；接口不受影响）
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
    // 版本自愈：切回前台时若发现浏览器跑的是旧前端，自动强刷（解决"改了没生效"）
    document.addEventListener("visibilitychange", () => { if (!document.hidden) guardStaleFrontend(); });
    window.addEventListener("focus", guardStaleFrontend);
    if (!authRequired) {
      token = "noauth";
      localStorage.setItem("baoji_token", token);
      showBootMask();
      await enterApp();
    } else if (token) {
      showBootMask();
      api("GET", "/me").then(enterApp).catch(logout);
    } else {
      document.getElementById("login").style.display = "flex";
    }
  }

  async function enterApp() {
    document.getElementById("login").style.display = "none";
    document.getElementById("app").style.display = "block";
    installCustomDatetime();  // 自定义日期时间滚轮选择器（替代浏览器原生弹层）
    await loadRole();        // 拿到角色，决定导航与可写控件
    applyRoleUI();           // 挂 role-xxx 类；必须在 loadRole 之后
    const rt = document.getElementById("roleTag");
    if (rt) rt.innerHTML = roleBadge();
    renderNav();
    await loadBaby();
    await refreshAvatar();   // 拉取头像状态，供概览 banner 使用
    if (!location.hash) location.hash = "#overview";
    route();
    hideBootMask();   // route() 已同步铺「页面加载中…」占位，撤下过渡遮罩
  }
  async function loadBaby() {
    try { baby = await api("GET", "/baby"); } catch (e) { baby = null; }
    updateTags();
  }
  function updateTags() {
    document.getElementById("babyTag").textContent = baby ? baby.name : "";
    document.getElementById("dolTag").textContent = baby ? `出生后第 ${baby.dol} 天` : "";
  }

  // ---------- 导航 ----------
  function renderNav() {
    const nav = document.getElementById("nav");
    const bn = document.getElementById("bottomNav");
    nav.innerHTML = ""; bn.innerHTML = "";
    NAV.forEach((n) => {
      // 角色显隐：设置仅管理员；照片墙保姆不可见
      if (n.key === "settings" && !isAdmin()) return;
      if (n.key === "photos" && ROLE === "nanny") return;
      if (n.key === "milestone" && ROLE === "nanny") return;   // 保姆看不到事件页
      const a = document.createElement("div");
      a.className = "nav-item"; a.dataset.key = n.key;
      a.setAttribute("role", "button"); a.tabIndex = 0;
      a.innerHTML = `<span class="ico">${n.ico}</span><span>${n.label}</span>`;
      a.onclick = () => (location.hash = "#" + n.key);
      a.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); location.hash = "#" + n.key; } };
      nav.appendChild(a);
      if (MOBILE_NAV_HIDE.has(n.key)) return;   // 移动端隐藏（如设置）
      const b = document.createElement("div");
      b.className = "nav-item"; b.dataset.key = n.key;
      b.setAttribute("role", "button"); b.tabIndex = 0;
      b.innerHTML = `<span class="ico">${n.ico}</span><span class="txt">${n.label}</span>`;
      b.onclick = () => (location.hash = "#" + n.key);
      b.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); location.hash = "#" + n.key; } };
      bn.appendChild(b);
    });
    document.getElementById("logoutBtn").setAttribute("role", "button");
    document.getElementById("logoutBtn").tabIndex = 0;
    document.getElementById("logoutBtn").onclick = logout;
    const topBtn = document.getElementById("topSettings");
    if (topBtn) { topBtn.setAttribute("role", "button"); topBtn.tabIndex = 0; topBtn.onclick = () => (location.hash = "#settings"); }
  }
  function setActive(key) {
    document.querySelectorAll(".nav-item").forEach((el) => {
      el.classList.toggle("active", el.dataset.key === key);
    });
  }

  // ---------- 角色 UI 收敛（纯前端体验层；真实授权由后端按 token 角色执行） ----------
  // 实现：给 <html> 加 role-xxx 类，由 style.css 统一隐藏（规则见 CSS 注释）。
  // write-only → 父母(parent)只读，需隐藏；nanny 可录入，保留。
  // nanny-hide → 仅保姆(nanny)隐藏（事件配图：保姆不可见照片）。
  // 早期做法是「渲染后 JS remove() 控件」，有两个漏点：①列表「更多」动态追加的行；
  // ②挂在 document.body 上的编辑弹窗（不在 #view 里，MutationObserver 也看不到）。
  // 改成 CSS 驱动后，任何时刻插入的节点都自动生效，也不需要 MutationObserver。
  function applyRoleUI() {
    const root = document.documentElement;
    ["admin", "parent", "nanny", "noauth", "unknown"].forEach((r) => root.classList.remove("role-" + r));
    root.classList.add("role-" + (ROLE || "unknown"));
    // 非管理员不显示顶部设置入口（即便绕过，路由也会挡回概览）
    const topBtn = document.getElementById("topSettings");
    if (topBtn) topBtn.style.display = isAdmin() ? "" : "none";
    // 说明：不在页面上打「只读」提示条——家人看着像警告/功能缺失；顶栏已有角色徽标可辨身份。
  }

  // ---------- 路由 ----------
  const SCROLL = {};      // 页面 key -> 上次滚动位置（重渲染/返回时恢复，避免每次回顶部）
  let lastKey = "";
  function route() {
    let key = (location.hash || "#overview").slice(1);
    // 角色拦截：无权限页面重定向到概览
    if (key === "settings" && !isAdmin()) key = "overview";
    if (key === "photos" && ROLE === "nanny") key = "overview";
    if (key === "milestone" && ROLE === "nanny") key = "overview";   // 事件页对保姆隐藏
    const view = document.getElementById("view");
    if (lastKey) SCROLL[lastKey] = view.scrollTop;   // 含同页重渲染（编辑/删除后不再跳回顶部）
    lastKey = key;
    setActive(key);
    const map = {
      overview: renderOverview, feeding: renderFeeding, sleep: renderSleep,
      diaper: renderDiaper, growth: renderGrowth, health: renderHealth,
      milestone: renderMilestone, photos: renderPhotos, settings: renderSettings,
    };
    // 进入页面立即显示加载态，避免慢速远程下出现空白/旧内容（各页面绘制完会覆盖）
    view.innerHTML = loadingHtml("页面加载中…");
    Promise.resolve((map[key] || renderOverview)(view)).then(() => {
      applyRoleUI();   // 渲染完按角色收起写控件
      // 渲染完成后恢复滚动位置（首次进入该页 SCROLL[key] 为 undefined → 停在顶部）
      if (SCROLL[key] != null) view.scrollTop = SCROLL[key];
    });
  }
  window.addEventListener("hashchange", route);

  function needBaby(view) {
    if (!baby) { view.innerHTML = `<div class="empty">宝宝信息加载中，请稍候或到「设置」完善。</div>`; return false; }
    return true;
  }

  // ---------- 通用编辑弹窗 ----------
  const EDIT_SPECS = {
    sleeps: [
      { k: "start_time", label: "开始", type: "datetime-local" },
      { k: "end_time", label: "结束（可空）", type: "datetime-local" },
      { k: "note", label: "备注", type: "text" },
    ],
    diapers: [
      { k: "diaper_type", label: "类型", type: "select", options: [["wet", "尿"], ["poop", "便"]] },
      { k: "time", label: "更换时间", type: "datetime-local" },
      { k: "urine_nature", label: "尿性质", type: "select", options: [["清澈透明", "清澈透明"], ["淡黄", "淡黄"], ["偏黄", "偏黄"], ["深黄", "深黄"], ["偏红", "偏红"], ["浑浊", "浑浊"], ["其他", "其他"]] },
      { k: "stool_shape", label: "便形状", type: "select", options: [["软膏状", "软膏状"], ["软块状", "软块状"], ["蛋花状", "蛋花状"], ["水状", "水状"], ["其他", "其他"]] },
      { k: "has_milk_curd", label: "有无奶瓣", type: "checkbox" },
      { k: "stool_desc", label: "便便描述(颜色等)", type: "text" },
      { k: "note", label: "备注", type: "text" },
    ],
    temperatures: [
      { k: "value", label: "体温 ℃", type: "number", step: "0.1" },
      { k: "time", label: "时间", type: "datetime-local" },
      { k: "note", label: "备注", type: "text" },
    ],
    medications: [
      { k: "med_name", label: "药名", type: "text" },
      { k: "dose", label: "剂量", type: "text" },
      { k: "time", label: "本次时间", type: "datetime-local" },
      { k: "next_dose_at", label: "下次服药（提醒）", type: "datetime-local" },
      { k: "note", label: "备注", type: "text" },
    ],
    supplement: [
      { k: "name", label: "药剂/补剂名", type: "text" },
      { k: "dose", label: "剂量", type: "text" },
      { k: "time", label: "服用时间", type: "datetime-local" },
      { k: "note", label: "备注", type: "text" },
    ],
    vaccines: [
      { k: "name", label: "名称", type: "text" },
      { k: "date", label: "接种日期", type: "date" },
      { k: "due_date", label: "应接种日", type: "date" },
      { k: "done", label: "已接种", type: "checkbox" },
      { k: "note", label: "备注", type: "text" },
    ],
    growths: [
      { k: "record_date", label: "日期", type: "date" },
      { k: "weight_kg", label: "体重 kg", type: "number", step: "0.01" },
      { k: "height_cm", label: "身长 cm", type: "number", step: "0.1" },
      { k: "head_cm", label: "头围 cm", type: "number", step: "0.1" },
      { k: "note", label: "备注", type: "text" },
    ],
    milestones: [
      { k: "date", label: "日期", type: "date" },
      { k: "content", label: "内容", type: "textarea" },
    ],
  };

  function closeModal() {
    const m = document.getElementById("modalMask");
    if (m) m.remove();
  }
  /** 按钮忙碌态：执行期间禁用并显示进度文字，完成后恢复；防重复提交。setT 可中途更新文字 */
  async function withBusy(btn, text, fn) {
    if (!btn || btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";
    const old = btn.textContent;
    btn.disabled = true; btn.style.opacity = ".6"; btn.textContent = text;
    const setT = (t) => { btn.textContent = t; };
    try { await fn(setT); }
    finally { btn.dataset.busy = ""; btn.disabled = false; btn.style.opacity = ""; btn.textContent = old; }
  }

  /** 通用表单弹窗。fields: [{k,label,type,options,step,placeholder,flex}]；onSave(vals) 返回 Promise */
  function openFormModal(title, fields, initial, onSave) {
    closeModal();
    const mask = document.createElement("div");
    mask.className = "modal-mask"; mask.id = "modalMask";
    const body = fields.map((f) => {
      const val = initial ? initial[f.k] : "";
      const flex = f.flex ? `style="flex:1 1 100%;"` : "";
      if (f.type === "select") {
        // 若记录原值不在选项中（如历史 mixed 类型），保留原值作为一个选中项，避免编辑时被悄悄改掉
        const inOpts = f.options.some(([val2]) => String(val) === String(val2));
        let extra = "";
        if (val != null && String(val) !== "" && !inOpts) {
          const lbl = val === "mixed" ? "混合" : escapeHtml(val);
          extra = `<option value="${escapeHtml(val)}" selected>${lbl}</option>`;
        }
        const opts = f.options.map(([val2, lab]) =>
          `<option value="${val2}" ${String(val) === String(val2) ? "selected" : ""}>${lab}</option>`).join("");
        return `<div class="field" ${flex}><label>${f.label}</label><select data-k="${f.k}">${extra}${opts}</select></div>`;
      }
      if (f.type === "checkbox") {
        return `<div class="field" ${flex}><label>${f.label}</label>
          <div class="check-box"><input type="checkbox" data-k="${f.k}" ${val ? "checked" : ""}></div></div>`;
      }
      if (f.type === "textarea") {
        return `<div class="field" ${flex}><label>${f.label}</label><textarea data-k="${f.k}">${escapeHtml(val)}</textarea></div>`;
      }
      const dv = f.type === "datetime-local" ? dtVal(val) : (val == null ? "" : val);
      return `<div class="field" ${flex}><label>${f.label}</label>
        <input data-k="${f.k}" type="${f.type}" ${f.step ? `step="${f.step}"` : ""} value="${escapeHtml(dv)}" ${f.placeholder ? `placeholder="${f.placeholder}"` : ""}></div>`;
    }).join("");
    mask.innerHTML = `<div class="modal">
      <h3>${escapeHtml(title)}</h3>
      <div class="row">${body}</div>
      <div class="form-actions">
        <button class="btn sec" id="modalCancel" style="width:auto;">取消</button>
        <button class="btn write-only" id="modalSave" style="width:auto;">保存</button>
      </div></div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (e) => { if (e.target === mask) closeModal(); });
    document.getElementById("modalCancel").onclick = closeModal;
    document.getElementById("modalSave").onclick = async () => {
      const vals = {};
      mask.querySelectorAll("[data-k]").forEach((el) => {
        const k = el.dataset.k;
        if (el.type === "checkbox") vals[k] = el.checked;
        else if (el.type === "number") vals[k] = el.value === "" ? null : parseFloat(el.value);
        else if (el.type === "datetime-local") vals[k] = toISO(el.value);
        else vals[k] = el.value.trim();
      });
      try {
        await onSave(vals);
        closeModal();
      } catch (e) { toast(e.message); }
    };
    _bjScan();   // 编辑弹窗挂在 body 上，#view 观察器看不到，构建后显式扫描一次
  }

  window.editRec = function (kind, id) {
    let rec = (LIST_CACHE[kind] || []).find((x) => x.id === id);
    if (!rec) { toast("记录不存在"); return; }
    if (kind === "feedings") return openFeedingModal(rec);
    if (kind === "diapers" && !rec.time) rec = { ...rec, time: rec.created_at };  // 旧记录兜底
    const spec = EDIT_SPECS[kind];
    if (!spec) { toast("该类型暂不支持编辑"); return; }
    openFormModal("编辑记录", spec, rec, async (vals) => {
      await api("PUT", "/" + kind + "/" + id, vals);
      toast("已更新");
      route();
    });
  };

  // 喂养会话编辑（开始/结束/备注 + 多种奶量明细）
  function openFeedingModal(sess) {
    closeModal();
    const mask = document.createElement("div");
    mask.className = "modal-mask"; mask.id = "modalMask";
    mask.innerHTML = `<div class="modal"><h3>编辑喂养</h3>
      <div class="row">
        <div class="field"><label>开始时间</label><input id="ef_start" type="datetime-local" value="${dtVal(sess.start_time)}"></div>
      </div>
      <div class="meta" style="margin:8px 0 6px;">本次奶量明细</div>
      <div id="ef_lines"></div>
      <button class="btn sec write-only" id="ef_add" style="width:auto;padding:6px 12px;">＋ 添加一种奶</button>
      <div class="row" style="margin-top:10px;"><div class="field" style="flex:1 1 100%;">
        <label>备注</label><input id="ef_note" value="${escapeHtml(sess.note || "")}"></div></div>
      <div class="form-actions">
        <button class="btn sec write-only" id="ef_cancel" style="width:auto;">取消</button>
        <button class="btn write-only" id="ef_save" style="width:auto;">保存</button>
      </div></div>`;
    document.body.appendChild(mask);
    mask.addEventListener("click", (e) => { if (e.target === mask) closeModal(); });
    const lines = document.getElementById("ef_lines");
    function addLine(type, amt) {
      const div = document.createElement("div");
      div.className = "feed-line";
      div.innerHTML = `<select class="fl_type">
          <option value="breast">母乳</option><option value="formula">奶粉</option>
        </select>
        <input class="fl_amt" type="number" step="1" placeholder="奶量 ml" value="${amt == null ? "" : amt}">
        <button class="btn danger fl_del" style="width:auto;padding:8px 12px;">✕</button>`;
      div.querySelector(".fl_type").value = type || "formula";
      div.querySelector(".fl_del").onclick = () => div.remove();
      lines.appendChild(div);
    }
    (sess.logs && sess.logs.length ? sess.logs : [{ feed_type: "formula", amount_ml: null }])
      .forEach((l) => addLine(l.feed_type, l.amount_ml));
    document.getElementById("ef_add").onclick = () => addLine(oppositeFeedType(lastFeedType(lines)), null);
    document.getElementById("ef_cancel").onclick = closeModal;
    document.getElementById("ef_save").onclick = () => withBusy(document.getElementById("ef_save"), "保存中…", async () => {
      const logs = [...lines.querySelectorAll(".feed-line")].map((d) => ({
        feed_type: d.querySelector(".fl_type").value,
        amount_ml: d.querySelector(".fl_amt").value === "" ? null : parseFloat(d.querySelector(".fl_amt").value),
      }));
      if (!logs.length) { toast("至少保留一种奶"); return; }
      try {
        await api("PUT", "/feedings/" + sess.id, {
          baby_id: baby.id,
          start_time: toISO(document.getElementById("ef_start").value),
          end_time: null,
          note: document.getElementById("ef_note").value.trim(),
          logs,
        });
        toast("已更新"); closeModal(); route();
      } catch (e) { toast(e.message); }
    });
    _bjScan();   // 编辑弹窗挂在 body 上，#view 观察器看不到，构建后显式扫描一次
  }

  // ---------- 媒体查看器（抖音式：上下全屏、顶部信息、左右滑动切换） ----------
  let viewer = { items: [], idx: 0 };
  /** 退出查看器：silent=true 只做清理（打开新的查看器前用），否则把页面定位回刚看的那一张 */
  function closeViewer(silent) {
    const el = document.getElementById("mediaViewer");
    const key = viewer.listKey || "";
    const cur = viewer.items && viewer.items[viewer.idx];
    const pid = cur && cur.photoId;
    const len = viewer.listLen || 0;
    if (el) el.remove();
    viewer = { items: [], idx: 0 };
    if (silent || !pid) return;
    // 退出后回到刚看的位置：列表没展开到那一项就先展开，再滚进可视区
    const exists = !!document.querySelector(`[data-pid="${pid}"]`);
    if (!exists && key && len) {
      PAGE[key] = Math.max(PAGE[key] || 0, len);
      route();
    }
    setTimeout(() => {
      const t = document.querySelector(`[data-pid="${pid}"]`);
      if (t) t.scrollIntoView({ block: "center", inline: "center" });
    }, exists ? 0 : 90);
  }
  /** 预取相邻两张中等图，翻页时不再白屏等待 */
  function preloadAround(items, idx) {
    const n = items.length;
    if (n < 2) return;
    [idx + 1, idx - 1].forEach((j) => {
      const it = items[(j + n) % n];
      if (it && !it.video && it.mid) { const im = new Image(); im.src = it.mid; }
    });
  }
  function applyViewerTransform() {
    const vbody = document.querySelector("#mediaViewer .viewer-body");
    const media = vbody && vbody.querySelector("img, video");
    if (!media) return;
    const t = viewer.tf || (viewer.tf = { scale: 1, rot: 0, x: 0, y: 0 });
    media.style.transform = `translate(${t.x}px, ${t.y}px) rotate(${t.rot}deg) scale(${t.scale})`;
  }
  function viewerShow(i) {
    const items = viewer.items;
    if (!items.length) return;
    viewer.tf = { scale: 1, rot: 0, x: 0, y: 0 };
    viewer.idx = (i + items.length) % items.length;
    const it = items[viewer.idx];
    const body = document.querySelector("#mediaViewer .viewer-body");
    if (it.video) {
      // 视频不预加载：微信导出的原片动辄几百 MB，一点开就整段缓冲会卡死手机流量。
      // 先给一个播放按钮，用户点了才真正加载。
      body.innerHTML = `<div class="vplay">
          <div class="vplay-btn">▶</div>
          <div class="vplay-tip">点击播放视频<br><span>建议在 Wi-Fi 下观看</span></div>
        </div>`;
      body.querySelector(".vplay").onclick = () => {
        body.innerHTML = `<video src="${escapeHtml(it.src)}" controls autoplay playsinline></video>`;
        applyViewerTransform();
      };
    } else {
      body.innerHTML = `<div class="vloading">加载中…</div>
        <img src="${escapeHtml(it.mid || it.src)}" alt=""
          onload="var l=this.parentNode.querySelector('.vloading'); if(l) l.remove();"
          onerror="this.onerror=null; this.src='${escapeHtml(it.src)}'">`;
    }
    preloadAround(items, viewer.idx);
    const sub = document.querySelector("#mediaViewer .vsub");
    const ttl = document.querySelector("#mediaViewer .vtitle");
    if (ttl) ttl.textContent = it.title || "";
    if (sub) sub.textContent = (it.sub || "") + (items.length > 1 ? ` · ${viewer.idx + 1}/${items.length}` : "");
    applyViewerTransform();
    const cnt = document.querySelector("#mediaViewer .viewer-count");
    if (cnt) cnt.textContent = items.length > 1 ? `${viewer.idx + 1} / ${items.length}` : "";
    window._viewerPhotoId = it.photoId || null;
  }
  function openViewer(items, idx, listKey, listLen) {
    closeViewer(true);
    viewer = { items, idx: idx || 0, listKey: listKey || "", listLen: listLen || 0 };
    const mask = document.createElement("div");
    mask.className = "viewer"; mask.id = "mediaViewer";
    mask.innerHTML = `
      <div class="viewer-top">
        <div class="vmeta"><div class="vtitle"></div><div class="vsub"></div></div>
        <div id="viewerActions" style="display:flex;gap:8px;">
          <button class="viewer-btn" id="viewerRotate" title="旋转 90°">↻</button>
          <button class="viewer-btn" id="viewerReset" title="复位（缩放·旋转·平移归零）">⤢</button>
        </div>
        <button class="viewer-btn" id="viewerClose">✕</button>
      </div>
      <div class="viewer-body">
        <div class="viewer-nav prev" role="button" tabindex="0" aria-label="上一张" title="上一张（←）"><b>‹</b></div>
        <div class="viewer-nav next" role="button" tabindex="0" aria-label="下一张" title="下一张（→）"><b>›</b></div>
        <div class="viewer-count"></div>
      </div>`;
    document.body.appendChild(mask);
    document.getElementById("viewerClose").onclick = closeViewer;
    const _prevNav = () => viewerShow(viewer.idx - 1), _nextNav = () => viewerShow(viewer.idx + 1);
    const pEl = mask.querySelector(".viewer-nav.prev"), nEl = mask.querySelector(".viewer-nav.next");
    pEl.onclick = _prevNav; nEl.onclick = _nextNav;
    // a11y：翻页区是 div，补键盘 Enter/空格（方向键已全局可用）
    pEl.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); _prevNav(); } };
    nEl.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); _nextNav(); } };
    document.getElementById("viewerRotate").onclick = () => {
      viewer.tf.rot = (viewer.tf.rot + 90) % 360;
      applyViewerTransform();
    };
    document.getElementById("viewerReset").onclick = () => {
      viewer.tf = { scale: 1, rot: 0, x: 0, y: 0 };
      applyViewerTransform();
    };
    // 键盘
    viewer._key = (e) => {
      if (e.key === "Escape") closeViewer();
      else if (e.key === "ArrowLeft") viewerShow(viewer.idx - 1);
      else if (e.key === "ArrowRight") viewerShow(viewer.idx + 1);
    };
    document.addEventListener("keydown", viewer._key);
    // 触摸手势：双指捏合缩放、放大后单指平移/快甩翻页、未放大单指横滑翻页（带 fling）
    const vbody = mask.querySelector(".viewer-body");
    let z0 = null, one = null, mode = "", t0 = 0;
    const setTf = () => applyViewerTransform();
    const now = () => (window.performance && window.performance.now ? window.performance.now() : Date.now());
    mask.addEventListener("touchstart", (e) => {
      vbody.classList.remove("dragging");
      t0 = now();
      if (e.touches.length === 2) {
        mode = "zoom";
        const [a, b] = [e.touches[0], e.touches[1]];
        z0 = { dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY), scale: viewer.tf.scale };
        vbody.classList.add("dragging");
      } else if (e.touches.length === 1) {
        const t = e.touches[0];
        one = { sx: t.clientX, sy: t.clientY, x: viewer.tf.x, y: viewer.tf.y, dx: 0, dy: 0 };
        mode = viewer.tf.scale > 1 ? "pan" : "page";
        if (mode === "pan") vbody.classList.add("dragging");
      }
    }, { passive: true });
    mask.addEventListener("touchmove", (e) => {
      if (mode === "zoom" && e.touches.length === 2) {
        e.preventDefault();
        const [a, b] = [e.touches[0], e.touches[1]];
        const dist = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY);
        viewer.tf.scale = Math.max(1, Math.min(6, z0.scale * (dist / z0.dist)));
        setTf();
      } else if (mode === "pan" && e.touches.length === 1) {
        e.preventDefault();
        const t = e.touches[0];
        viewer.tf.x = one.x + (t.clientX - one.sx);
        viewer.tf.y = one.y + (t.clientY - one.sy);
        setTf();
      } else if (mode === "page" && e.touches.length === 1) {
        const t = e.touches[0];
        const dx = t.clientX - one.sx, dy = t.clientY - one.sy;
        one.dx = dx; one.dy = dy;
        if (Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy)) {
          e.preventDefault();   // 水平滑动由查看器接管，不再触发浏览器页面切换
          vbody.classList.add("dragging");
          const media = vbody.querySelector("img, video");
          if (media) media.style.transform = `translateX(${dx * 0.6}px)`;
        }
      }
    }, { passive: false });
    const endTouch = (e) => {
      vbody.classList.remove("dragging");
      const dt = Math.max(1, now() - t0);
      if (mode === "page") {
        const media = vbody.querySelector("img, video");
        const ddx = one ? one.dx : 0;
        const vx = ddx / dt;                       // px/ms，带方向
        const fling = Math.abs(vx) > 0.3 && Math.abs(ddx) > 12;
        if (Math.abs(ddx) > 50 || fling) {
          if (media) { media.style.transition = "none"; media.style.transform = "translateX(0)"; }
          viewerShow(viewer.idx + (ddx < 0 ? 1 : -1));   // 左滑下一张，右滑上一张
        } else if (media) {
          media.style.transform = "translateX(0)";        // 不足阈值，平滑回弹
        }
      } else if (mode === "pan") {
        // 放大态：快速甩动翻页（A），慢拖保留平移，中心轻点交给双击缩放
        const ddx = one ? one.dx : 0;
        const vx = ddx / dt;
        if (Math.abs(vx) > 0.45 && Math.abs(ddx) > 30) viewerShow(viewer.idx + (ddx < 0 ? 1 : -1));
      }
      mode = ""; one = null; z0 = null;
    };
    mask.addEventListener("touchend", endTouch, { passive: true });
    mask.addEventListener("touchcancel", endTouch, { passive: true });
    // 双击：未放大→定点放大到 2×；已放大→复位（C）。桌面用 dblclick，触屏用 300ms 双击检测。
    const toggleZoomAt = (cx, cy) => {
      const media = vbody.querySelector("img, video");
      if (!media) return;
      const r = vbody.getBoundingClientRect();
      if (viewer.tf.scale <= 1) {
        const px = cx - (r.left + r.width / 2);
        const py = cy - (r.top + r.height / 2);
        const s = 2;
        viewer.tf = { scale: s, rot: 0, x: px * (1 - 1 / s), y: py * (1 - 1 / s) };
      } else {
        viewer.tf = { scale: 1, rot: 0, x: 0, y: 0 };
      }
      setTf();
    };
    vbody.addEventListener("dblclick", (e) => { e.preventDefault(); toggleZoomAt(e.clientX, e.clientY); });
    let lastTap = 0;
    vbody.addEventListener("touchend", (e) => {
      const t = e.changedTouches && e.changedTouches[0];
      if (!t) return;
      const tt = now();
      if (tt - lastTap < 300) { e.preventDefault(); toggleZoomAt(t.clientX, t.clientY); lastTap = 0; }
      else lastTap = tt;
    }, { passive: false });
    viewerShow(viewer.idx);
    const obs = new MutationObserver(() => {
      if (!document.getElementById("mediaViewer")) {
        document.removeEventListener("keydown", viewer._key);
        obs.disconnect();
      }
    });
    obs.observe(document.body, { childList: true });
  }
  function photoItems(photos) {
    return photos.map((p) => ({
      src: "/static/uploads/" + p.filename + (token ? "?tok=" + encodeURIComponent(token) : ""),
      // 全屏查看走服务端中等图（长边 1280），手机不必直拉几 MB 原图
      mid: isVideo(p.filename) ? null : "/media-mid?f=" + encodeURIComponent(p.filename) + tokQ(),
      thumb: isVideo(p.filename) ? null : "/media-thumb?f=" + encodeURIComponent(p.filename) + tokQ(),
      video: isVideo(p.filename),
      title: p.caption || "",
      sub: fmtDate(p.uploaded_at),
      photoId: p.id,
    }));
  }

  // ---------- 头像（标签页 / PWA 图标 / 概览标记） ----------
  let AV_HAS = false, AV_VER = null;   // 全局头像状态：概览 banner 复用，避免重复请求
  function setFavicon(href) {
    let link = document.querySelector("link[rel~='icon']");
    if (!link) { link = document.createElement("link"); link.rel = "icon"; document.head.appendChild(link); }
    link.href = href;   // 必须换 URL 才能绕过浏览器对 favicon 的强缓存
  }
  async function refreshAvatar() {
    try {
      const st = await api("GET", "/avatar");
      AV_HAS = !!st.has;
      AV_VER = st.version || null;
    } catch (e) { AV_HAS = false; AV_VER = null; }
    return AV_HAS;
  }
  // 概览等处使用的「宝宝标记」：有头像用头像（圆形），否则用通用宝宝脸图标
  function brandMark() {
    const src = AV_HAS
      ? `/static/avatar.png?v=${AV_VER || Date.now()}`
      : "/static/icon-192.png";
    return `<img class="brand-mark" src="${src}" alt="宝宝头像">`;
  }
  async function loadAvatar() {
    const el = document.getElementById("av_preview");
    await refreshAvatar();
    if (!el) return;
    try {
      el.src = AV_HAS ? `/static/avatar.png?v=${AV_VER || Date.now()}` : "/apple-touch-icon?v=" + Date.now();
    } catch (e) { el.src = "/apple-touch-icon"; }
  }

  // ---------- 概览 ----------
  async function renderOverview(view) {
    if (!needBaby(view)) return;
    let sum = null, growths = [], rem = { vaccines: [], medications: [], events: [] };
    try { sum = await api("GET", "/summary?baby_id=" + baby.id); } catch (e) {}
    try { growths = await api("GET", "/growths?baby_id=" + baby.id + "&from_=2000-01-01&to_=2100-01-01"); } catch (e) {}
    try { rem = await api("GET", "/reminders?baby_id=" + baby.id); } catch (e) {}
    const b = baby;
    // 后端未重启时 /summary 仍是旧响应（缺新字段）→ 页面给出明确提示，不再显示 undefined
    const statsStale = !sum || sum.week_feed_ml_avg == null;

    // 最近生长（含 WHO 百分位）
    let growthHtml = `<div class="empty">暂无生长记录，去「生长」页开始记录</div>`;
    if (growths.length) {
      if (!whoLms) { try { whoLms = await (await fetch("/static/who_lms.json")).json(); } catch (e) {} }
      const g = growths[0];   // 列表按日期倒序，第一条为最新
      const parts = [];
      const items = [
        ["weight_kg", "weight", "体重", " kg"],
        ["height_cm", "length", "身长", " cm"],
        ["head_cm", "head", "头围", " cm"],
      ];
      for (const [key, meas, label, unit] of items) {
        if (g[key] == null) continue;
        const pct = whoLms ? pctFor(g[key], meas, g.record_date) : null;
        parts.push(`${label} <b>${g[key]}${unit}</b>${pct != null ? `（第 ${pct} 百分位）` : ""}`);
      }
      growthHtml = `<div class="title">${fmtDate(g.record_date)}</div><div class="meta" style="margin-top:4px;">${parts.join("　") || "—"}</div>`;
    }

    // 未来 14 天提醒（疫苗 + 服药 + 未来日期事件自动转提醒）
    const weekV = rem.vaccines
      .filter((x) => x.status !== "已完成" && x.days_left != null && x.days_left <= 14)
      .sort((a, b2) => a.days_left - b2.days_left);
    const weekE = (rem.events || []).filter((x) => x.days_left != null && x.days_left >= 0 && x.days_left <= 14);
    const nowMs = Date.now();
    const weekM = (rem.medications || []).filter((m) => {
      const t = new Date(m.next_dose_at).getTime();
      return t - nowMs <= 14 * 86400e3;    // 含逾期
    });
    let weekHtml = "";
    if (weekV.length || weekM.length || weekE.length) {
      weekHtml = weekE.map((x) => `
        <div class="item"><div><div class="title">⭐ ${escapeHtml(x.name)}</div>
          <div class="meta">${x.date} · ${dueText(x)}</div></div>
          <span class="tag">${x.status}</span></div>`).join("")
        + weekV.map((x) => `
        <div class="item"><div><div class="title">💉 ${escapeHtml(x.name)}</div>
          <div class="meta">应种 ${x.due_date} · ${dueText(x)}</div></div>
          <span class="tag wet">${x.status}</span></div>`).join("")
        + weekM.map((m) => `
        <div class="item"><div><div class="title">💊 ${escapeHtml(m.med_name)}${m.dose ? " · " + escapeHtml(m.dose) : ""}</div>
          <div class="meta">下次 ${fmt(m.next_dose_at)}</div></div>
          <span class="tag wet">${m.status}</span></div>`).join("");
    } else {
      weekHtml = `<div class="empty">未来两周没有到期提醒 🎉</div>`;
    }

    view.innerHTML = `
      <div class="dol-banner">
        <div>${brandMark()}${b ? b.name : ""} · 出生后第 <span class="big">${b ? b.dol : 0}</span> 天</div>
        <div style="opacity:.9;font-size:13px;margin-top:4px;">已满 ${b ? monthDayAgeText() : ""} · 今日概览（${fmtDate(sum ? sum.date : new Date())}）</div>
      </div>
      ${statsStale ? `<div class="card" style="margin-top:16px;border-color:#e6a23c;background:#fff8ec;">
        <div style="color:#b8860b;font-size:14px;">⚠️ 概览统计未更新：后端服务仍是旧版本。请重启 start.bat 后再硬刷新（Ctrl+F5）本页。</div>
      </div>` : ""}
      <div class="stat-grid" style="margin-top:16px;">
        ${stat(ov(sum, "week_feed_ml_avg") != null ? Math.round(ov(sum, "week_feed_ml_avg")) : "—", "前一周日均奶量(ml)")}
        ${stat(ov(sum, "week_sleep_min_avg") != null ? fmtHM(ov(sum, "week_sleep_min_avg")) : "—", "前一周日均睡眠")}
        ${stat(ov(sum, "last_feed_time") ? hhmm(ov(sum, "last_feed_time")) : "—", "上一顿喂奶")}
        ${stat(lastSleepText(sum), "上一觉起止", true)}
        ${stat(ov(sum, "yesterday_sleep_count") != null ? ov(sum, "yesterday_sleep_count") : "—", "昨日睡眠(次)")}
        ${stat(ov(sum, "yesterday_diaper_count") != null ? ov(sum, "yesterday_diaper_count") : "—", "昨日换尿布(次)")}
      </div>
      <div class="card" style="margin-top:16px;">
        <h2>🔔 未来 14 天提醒</h2>
        <div class="list">${weekHtml}</div>
        <p class="meta" style="margin:8px 0 0;">疫苗接种管理与登记在「健康 → 疫苗」；「事件」页里日期在未来的记录会自动出现在这里。</p>
      </div>
      <div class="card">
        <h2>📈 最近生长</h2>
        <div class="list">${growthHtml}</div>
        <div class="form-actions"><button class="btn sec write-only" style="width:auto;" onclick="location.hash='#growth'">📈 记生长</button></div>
      </div>`;
  }
  function stat(numVal, lbl, small) {
    return `<div class="stat"><div class="num${small ? " sm" : ""}">${numVal}</div><div class="lbl">${lbl}</div></div>`;
  }
  // 安全读概览字段：旧后端缺字段时返回 null（显示为 —），避免 undefined
  function ov(sum, key) { return sum && sum[key] != null ? sum[key] : null; }
  // 上一觉起止：两行显示（开始 / 结束），跨天结束带 "+1"，进行中显示"睡中"
  function lastSleepText(sum) {
    if (!sum || !sum.last_sleep_start) return "—";
    const s = hhmm(sum.last_sleep_start);
    if (!sum.last_sleep_end) return `${s}<br><span style="opacity:.65">睡中</span>`;
    const e = hhmm(sum.last_sleep_end);
    const cross = String(sum.last_sleep_end).slice(0, 10) !== String(sum.last_sleep_start).slice(0, 10);
    return `${s}<br><span style="opacity:.65">→${e}${cross ? "+1" : ""}</span>`;
  }
  // 分钟 → 时、分 readable：90 → "1时30分"，120 → "2时"，45 → "45分"，0 → "0分"
  function fmtHM(min) {
    min = Math.round(Number(min) || 0);
    const h = Math.floor(min / 60), m = min % 60;
    if (h > 0 && m > 0) return `${h}时${m}分`;
    if (h > 0) return `${h}时`;
    return `${m}分`;
  }

  // ---------- 列表分页（默认只显示最近 2 条，「更多」展开全部） ----------
  const PAGE = {};   // key -> 当前已显示条数
  function renderList(el, key, arr, htmlFn, after, step) {
    step = step || 2;
    if (!(key in PAGE)) PAGE[key] = step;
    const n = Math.min(PAGE[key], arr.length);
    let html = arr.slice(0, n).map(htmlFn).join("");
    if (arr.length > n) {
      html += `<div style="text-align:center;padding:8px 0 2px;">
        <button class="btn sec" style="width:auto;padding:6px 16px;" data-more="${key}">更多（还有 ${arr.length - n} 条）</button></div>`;
    }
    if (!arr.length) html = emptyMsg();
    el.innerHTML = html;
    const more = el.querySelector(`[data-more="${key}"]`);
    if (more) more.onclick = () => { PAGE[key] = Math.min(PAGE[key] + (step || 2), arr.length); renderList(el, key, arr, htmlFn, after, step); };
    if (after) after();
  }

  // ---------- 按日切换总览（各模块新增卡片上方） ----------
  const DAYSEL = {};   // key -> 'YYYY-MM-DD'，缺省今天
  function todayStr() { return fmtDate(nowLocal()); }
  function shiftDate(dstr, days) {
    const d = new Date(dstr + "T00:00:00");
    d.setDate(d.getDate() + days);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  function chip(txt) { return `<div class="dn-chip">${txt}</div>`; }
  /** 最近 N 天图表：days=标签数组，series=[{name,unit,data,type}]（type:"bar" 为条形；仅第一根 Y 轴显示网格虚线） */
  function chart7(el, days, series) {
    if (!window.echarts) return;   // 图表库未就绪（懒加载失败等）时静默跳过，避免整页 JS 中断
    // 轴分配：所有柱共享 0 轴（同 stack 才能堆叠）；无柱时每个序列独立轴（保留睡眠图旧语义）
    const hasBars = series.some((s) => s.type === "bar");
    let lineIdx = 0;
    const sDefs = series.map((s) => {
      if (s.type === "bar") return { s, axis: 0 };
      if (hasBars) { lineIdx += 1; return { s, axis: lineIdx }; }
      return { s, axis: lineIdx++ };
    });
    const axisCount = sDefs.reduce((m, d) => Math.max(m, d.axis), 0) + 1;
    const chart = echarts.init(el);
    chart.setOption({
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: { top: 0, itemGap: 10, textStyle: { fontSize: 10 } },
      grid: { left: 40, right: axisCount > 1 ? 46 : 18, top: 32, bottom: 24 },
      xAxis: { type: "category", data: days, axisLabel: { fontSize: 10 } },
      yAxis: Array.from({ length: axisCount }, (_, i) => {
        const def = sDefs.find((d) => d.axis === i) || {};
        const s = def.s || {};
        // 次数等整数序列强制整数刻度，避免出现 0.5 这种无意义刻度
        const minInterval = s.minInterval != null ? s.minInterval : (s.integer ? 1 : undefined);
        return {
          type: "value", name: s.unit || "", nameTextStyle: { fontSize: 10 },
          minInterval, interval: minInterval,
          axisLabel: { fontSize: 10 }, splitLine: { show: i === 0, lineStyle: { color: "#eef1f6" } },
        };
      }),
      series: sDefs.map(({ s, axis }) => {
        const isBar = s.type === "bar";
        const base = { name: s.name, type: isBar ? "bar" : "line", data: s.data, yAxisIndex: axis };
        if (isBar) {
          base.barWidth = "55%";
          base.itemStyle = { color: s.color || "#9fb4cf", borderRadius: [3, 3, 0, 0] };
          if (s.stack) base.stack = s.stack;   // 同 stack 的多个柱自动堆叠
        } else {
          base.smooth = true; base.symbolSize = 5; base.itemStyle = { color: s.color || "#4a90d9" };
        }
        return base;
      }),
    });
  }
  // 日期解析：兼容 "2026-10-02T08:30" / "2026-10-02 08:30"
  function _parseDt(s) { if (!s) return null; const d = new Date(s.indexOf("T") < 0 ? s.replace(" ", "T") : s); return isNaN(d.getTime()) ? null : d; }
  // 最近 n 天的日期键（升序，[最早…最新]）
  function _recentDays(n) {
    const out = [];
    const base = new Date(); base.setHours(0, 0, 0, 0);
    for (let i = n - 1; i >= 0; i--) {
      const d = new Date(base); d.setDate(base.getDate() - i);
      out.push(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`);
    }
    return out;
  }
  // 将「N 天前」换算为 YYYY-MM-DD（用于收窄列表拉取窗口，提速首次加载）。含当天，故 n=7 即覆盖最近 7 个自然日。
  function sinceDaysAgo(n) {
    const d = new Date(); d.setHours(0, 0, 0, 0); d.setDate(d.getDate() - n);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  // 睡眠「时长 + 节律」合一图：单张 echarts、单 grid、共享日期轴。
  //   左 y 轴（0–24 时，reversed：0 上 24 下）：每日睡眠条——原横向节律图转 90°：每天一列，用精确到分钟的
  //   时间段矩形（custom series）画出真实入睡区间，非整点分桶，位置与原横图一样准。
  //   右 y 轴（分）：每日睡眠时长折线（橙色）
  // 时长与节律都按「实际时钟落在哪一天」统计，跨午夜睡眠自动拆到对应两天，两图数据自洽。
  function renderSleepChart(el, list, feeds) {
    if (!el || !window.echarts) return;
    const { keys, labels } = lastDays(RANGE.sleep);
    const dkey = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const dur = keys.map(() => 0);                                     // 每日实际睡眠分钟（分钟精度）
    const cnt = keys.map(() => 0);                                     // 每日睡眠次数（按入睡日计，仅已完成记录）
    const segs = [];                                                   // {di, s, e} 当日睡眠段（分钟，含跨午夜拆分）
    for (const x of (list || [])) {
      const s = _parseDt(x.start_time); if (!s) continue;
      let e = _parseDt(x.end_time);
      if (!e && x.duration_min) e = new Date(s.getTime() + (+x.duration_min) * 60000);
      if (!e || e <= s) continue;                                      // 跳过进行中/无效
      const di0 = keys.indexOf(dkey(s)); if (di0 >= 0) cnt[di0] += 1;  // 次数按入睡那天计
      let t = new Date(s);
      while (t < e) {                                                  // 按午夜切分，跨午夜落到对应天
        const di = keys.indexOf(dkey(t));
        const next = new Date(t); next.setHours(24, 0, 0, 0);          // 次日 00:00
        const end = next < e ? next : e;
        if (di >= 0) {
          const dayStart = new Date(t); dayStart.setHours(0, 0, 0, 0);
          segs.push({ di, s: (t - dayStart) / 60000, e: (end - dayStart) / 60000 });   // 首尾相对当天 00:00，午夜端=1440
          dur[di] += (end - t) / 60000;
        }
        t = end;
      }
    }
    dur.forEach((v, i) => { dur[i] = Math.round(v); });
    // 喂养时间圆点：落在对应天的时刻纵轴（yAxis 0，0–1440 分钟=0–24 时）
    const feedDots = [];
    const feedCnt = keys.map(() => 0);
    for (const f of (feeds || [])) {
      const s = _parseDt(f.start_time); if (!s) continue;
      const di = keys.indexOf(dkey(s)); if (di < 0) continue;
      feedCnt[di] += 1;
      feedDots.push([labels[di], s.getHours() * 60 + s.getMinutes()]);   // x 用类目标签，稳妥映射到日期轴
    }
    const chart = echarts.init(el);
    // 节律：custom series，每段睡眠画成 [start,end] 精确矩形（左轴 0–1440 分钟 = 0–24 时，reversed：0 在上 24 在下）
    const renderItem = (params, api) => {
      const y0 = api.coord([api.value(0), api.value(1)]);
      const y1 = api.coord([api.value(0), api.value(2)]);
      const catW = api.size([1, 0])[0];
      const barW = Math.min(catW * 0.62, 30);
      return {
        type: "rect",
        shape: { x: y0[0] - barW / 2, y: Math.min(y0[1], y1[1]), width: barW, height: Math.max(2, Math.abs(y1[1] - y0[1])) },
        style: api.style({ fill: "#4a90d9", stroke: "#fff", lineWidth: 1 }),
      };
    };
    chart.setOption({
      tooltip: {
        trigger: "axis", axisPointer: { type: "shadow" },
        formatter: (ps) => {
          const idx = ps[0].dataIndex;
          const line = ps.find((p) => p.seriesType === "line");
          let s = `${labels[idx]}<br/>`;
          if (line) s += `时长 <b>${line.value}</b> 分<br/>`;
          s += cnt[idx] > 0 ? `睡眠 <b>${cnt[idx]}</b> 次` : "当日无睡眠";
          if (feedCnt[idx] > 0) s += `<br/>🍼 喂养 <b>${feedCnt[idx]}</b> 次`;
          return s;
        },
      },
      legend: { top: 0, itemGap: 10, textStyle: { fontSize: 10 }, data: ["时长", "睡眠", "喂养"] },
      // 单 grid：精确睡眠时段矩形（左轴·0–24 时，0 上 24 下）+ 时长折线（右轴·分）+ 喂养圆点（左轴时刻），共享日期轴
      grid: { left: 46, right: 48, top: 34, bottom: 30 },
      xAxis: { type: "category", data: labels, axisLabel: { fontSize: 12 }, axisTick: { show: false } },
      yAxis: [
        // 翻转使 0 时在上、24 时在下：本版 echarts(5.5.1) 只认 inverse；reversed 是文档里的新名，实测无效
        { type: "value", name: "时", min: 0, max: 1440, interval: 360, inverse: true, reversed: true, axisLabel: { fontSize: 12, formatter: (v) => v / 60 }, splitLine: { show: false }, axisLine: { show: false }, axisTick: { show: false } },
        { type: "value", name: "时长(分)", position: "right", nameTextStyle: { fontSize: 12 }, axisLabel: { fontSize: 12 }, splitLine: { lineStyle: { color: "#eef1f6" } } },
      ],
      series: [
        { name: "时长", type: "line", data: dur, yAxisIndex: 1, smooth: true, symbolSize: 5, z: 5, itemStyle: { color: "#e8843c" } },
        { name: "睡眠", type: "custom", yAxisIndex: 0, renderItem, data: segs.map((g) => [g.di, g.s, g.e]), z: 3, silent: false },
        { name: "喂养", type: "scatter", yAxisIndex: 0, data: feedDots, symbolSize: 11, z: 7, itemStyle: { color: "#f29bb4", borderColor: "#fff", borderWidth: 1.5 }, tooltip: { show: true } },
      ],
    });
  }

  /** 最近 n 天的日期键与短标签（默认 7 天） */
  function lastDays(n) {
    n = n || 7;
    const keys = [], labels = [];
    for (let i = n - 1; i >= 0; i--) {
      const d = new Date(); d.setDate(d.getDate() - i);
      const y = d.getFullYear(), m = String(d.getMonth() + 1).padStart(2, "0"), dd = String(d.getDate()).padStart(2, "0");
      keys.push(`${y}-${m}-${dd}`); labels.push(`${m}-${dd}`);
    }
    return { keys, labels };
  }
  // 图表天数范围（喂养/睡眠各自记忆，localStorage 持久化）；点击切换后重渲染当前页
  const RANGE = { feeding: 7, sleep: 7 };
  try { for (const k in RANGE) { const v = +localStorage.getItem("bj_range_" + k); if (v === 7 || v === 30) RANGE[k] = v; } } catch (e) { /* 忽略 */ }
  function rangeBar(key) {
    const cur = RANGE[key] || 7;
    return `<span class="range-bar">
      <button type="button" class="rb${cur === 7 ? " on" : ""}" onclick="setRange('${key}',7)">近7天</button>
      <button type="button" class="rb${cur === 30 ? " on" : ""}" onclick="setRange('${key}',30)">近30天</button>
    </span>`;
  }
  window.setRange = function (key, days) {
    RANGE[key] = +days;
    try { localStorage.setItem("bj_range_" + key, String(days)); } catch (e) { /* 忽略 */ }
    const v = document.getElementById("view");
    if (key === "feeding") renderFeeding(v); else renderSleep(v);
  };
  function dayNavHtml(key) {
    const d = DAYSEL[key] || todayStr();
    return `<div class="card day-nav">
      <div class="dn-row">
        <button class="btn sec" style="width:auto;padding:6px 12px;" data-dn="prev" data-key="${key}">‹</button>
        <input type="date" value="${d}" data-dn="date" data-key="${key}">
        <button class="btn sec" style="width:auto;padding:6px 12px;" data-dn="next" data-key="${key}">›</button>
        <button class="btn sec" style="width:auto;padding:6px 12px;" data-dn="today" data-key="${key}">今天</button>
      </div>
      <div class="dn-stats" id="dn_stats_${key}"></div>
    </div>`;
  }
  function bindDayNav(view, key, compute) {
    const statsEl = document.getElementById("dn_stats_" + key);
    if (!statsEl) return;
    const upd = () => {
      const d = DAYSEL[key] || todayStr();
      const html = compute(d);
      statsEl.innerHTML = html || `<div class="dn-chip">当日暂无记录</div>`;
    };
    view.querySelectorAll(`[data-dn][data-key="${key}"]`).forEach((el) => {
      const role = el.dataset.dn;
      if (role === "date") {
        el.onchange = () => { DAYSEL[key] = el.value || todayStr(); upd(); };
      } else {
        el.onclick = () => {
          const cur = DAYSEL[key] || todayStr();
          if (role === "prev") DAYSEL[key] = shiftDate(cur, -1);
          else if (role === "next") DAYSEL[key] = shiftDate(cur, 1);
          else DAYSEL[key] = todayStr();
          const inp = view.querySelector(`input[data-dn="date"][data-key="${key}"]`);
          if (inp) inp.value = DAYSEL[key];
          upd();
        };
      }
    });
    upd();
  }

  // ---------- 喂养（一场 = 开始/结束 + 多种奶量明细） ----------
  // 取容器内最后一种奶的类型；「添加一种奶」时默认带出相反类型（母乳↔奶粉），减少手动切换
  function lastFeedType(container) {
    const all = container.querySelectorAll(".feed-line .fl_type");
    return all.length ? all[all.length - 1].value : null;
  }
  function oppositeFeedType(t) {
    if (t === "breast") return "formula";
    if (t === "formula") return "breast";
    return "breast";
  }
  function feedLineHtml(defType) {
    const t = defType || "formula";
    const sel = (v) => (v === t ? " selected" : "");
    return `<div class="feed-line">
      <select class="fl_type">
        <option value="breast"${sel("breast")}>母乳</option><option value="formula"${sel("formula")}>奶粉</option>
      </select>
      <input class="fl_amt" type="number" step="1" placeholder="奶量 ml（可空）">
      <button class="btn danger fl_del" style="width:auto;padding:8px 12px;">✕</button>
    </div>`;
  }
  async function renderFeeding(view) {
    if (!needBaby(view)) return;
    try { await ensureEcharts(); } catch (e) { /* 图表不可用时不影响录入 */ }
    view.innerHTML = `
      <div class="card">
        <div class="card-head"><h2>🍼 近 ${RANGE.feeding} 天喂养</h2>${rangeBar("feeding")}</div>
        <div id="f_chart" class="chart chart-sm"></div>
      </div>
      <div class="card write-only">
        <h2>🍼 新增喂养</h2>
        <div class="row">
          <div class="field"><label>开始时间</label><input id="f_start" type="datetime-local" value="${nowLocal()}"></div>
        </div>
        <div class="meta" style="margin:10px 0 6px;">本场奶量明细（同一开始时间可记录不同类型、不同量）</div>
        <div id="f_lines">${feedLineHtml()}</div>
        <button class="btn sec write-only" id="f_add" style="width:auto;padding:6px 12px;">＋ 添加一种奶</button>
        <div class="row" style="margin-top:12px;">
          <div class="field" style="flex:1 1 100%;"><label>备注</label><input id="f_note" placeholder="可选"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="f_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="f_list">${loadingHtml("记录加载中…")}</div></div>
      <div class="card write-only"><h2>💊 新增补剂</h2>
        <div class="row">
          <div class="field"><label>服用时间</label><input id="sup_time" type="datetime-local" value="${nowLocal()}"></div>
          <div class="field"><label>药剂/补剂名</label><input id="sup_name" list="sup_name_list" placeholder="如 维生素D、益生菌（可下拉选择历史）"></div>
          <div class="field"><label>剂量</label><input id="sup_dose" placeholder="如 400IU、1袋"></div>
          <div class="field"><label>备注</label><input id="sup_note" placeholder="可选"></div>
        </div>
        <div class="chips" id="sup_hist" style="margin:2px 0 10px;"></div>
        <datalist id="sup_name_list"></datalist>
        <div class="form-actions"><button class="btn write-only" id="sup_save">保存</button></div>
      </div>
      <div class="card"><h2>💊 补剂记录</h2><div class="list" id="sup_list">${loadingHtml("记录加载中…")}</div></div>`;
    const lines = document.getElementById("f_lines");
    document.getElementById("f_add").onclick = () => {
      lines.insertAdjacentHTML("beforeend", feedLineHtml(oppositeFeedType(lastFeedType(lines))));
      bindLineDel();
    };
    function bindLineDel() {
      lines.querySelectorAll(".fl_del").forEach((b) => {
        b.onclick = () => {
          if (lines.querySelectorAll(".feed-line").length <= 1) { toast("至少保留一种奶"); return; }
          b.closest(".feed-line").remove();
        };
      });
    }
    bindLineDel();
    document.getElementById("f_save").onclick = () => withBusy(document.getElementById("f_save"), "保存中…", async () => {
      const logs = [...lines.querySelectorAll(".feed-line")].map((d) => ({
        feed_type: d.querySelector(".fl_type").value,
        amount_ml: d.querySelector(".fl_amt").value === "" ? null : parseFloat(d.querySelector(".fl_amt").value),
      }));
      try {
        const res = await api("POST", "/feedings", {
          baby_id: baby.id,
          start_time: toISO(v("f_start")),
          end_time: null,
          note: v("f_note"),
          logs,
        });
        toast(res && res.merged ? "已合并到该时间的喂养记录" : "已保存"); renderFeeding(view);
      } catch (e) { toast(e.message); }
    });
    // 喂养与补剂列表相互独立，并行拉取以压缩总等待时间（原先串行两次往返）
    const [list, sups] = await Promise.all([
      cachedList("feedings_" + RANGE.feeding, () => api("GET", "/feedings?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(RANGE.feeding) + "&to_=2100-01-01&limit=500")),
      cachedList("supplements", () => api("GET", "/supplements?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(7) + "&to_=2100-01-01&limit=500")),
    ]);
    LIST_CACHE.feedings = list;
    LIST_CACHE.supplements = sups;
    {
      const { keys, labels } = lastDays(RANGE.feeding);
      const cnt = keys.map(() => 0), mlBreast = keys.map(() => 0), mlOther = keys.map(() => 0);
      for (const x of list) {
        const i = keys.indexOf(String(x.start_time).slice(0, 10));
        if (i < 0) continue;
        cnt[i] += 1;
        for (const l of (x.logs || [])) {
          const amt = +(l.amount_ml || 0);
          if (l.feed_type === "breast") mlBreast[i] += amt;   // 母乳单独计
          else mlOther[i] += amt;                            // 奶粉（及历史 mixed）归为「奶粉」
        }
      }
      chart7(document.getElementById("f_chart"), labels, [
        { name: "母乳", unit: "ml", data: mlBreast.map((v) => +v.toFixed(1)), type: "bar", stack: "ml", color: "#f29bb4" },
        { name: "奶粉", unit: "ml", data: mlOther.map((v) => +v.toFixed(1)), type: "bar", stack: "ml", color: "#9fb4cf" },
        { name: "次数", unit: "次", data: cnt, integer: true },
      ]);
    }
    renderList(document.getElementById("f_list"), "feedings", list, (x) => {
      const desc = (x.logs || []).map((l) =>
        typeLabel(l.feed_type) + (l.amount_ml != null ? ` ${l.amount_ml}ml` : "")).join(" + ") || "—";
      const total = (x.logs || []).reduce((s, l) => s + (l.amount_ml || 0), 0);
      return `<div class="item">
        <div><div class="title">${escapeHtml(desc)}${total ? ` · 共 ${+total.toFixed(1)}ml` : ""}</div>
          <div class="meta">${fmt(x.start_time)}${x.end_time ? " → " + fmt(x.end_time) : ""}${x.duration_min != null ? " · " + x.duration_min + "分" : ""}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('feedings',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('feedings',${x.id})">删除</button>
        </div></div>`;
    });
    // 补剂：录入 + 列表（独立记录类型，挂在喂养页）
    document.getElementById("sup_save").onclick = () => withBusy(document.getElementById("sup_save"), "保存中…", async () => {
      try {
        await api("POST", "/supplements", {
          baby_id: baby.id, name: v("sup_name"), dose: v("sup_dose"),
          time: toISO(v("sup_time")), note: v("sup_note"),
        });
        toast("已保存"); renderFeeding(view);
      } catch (e) { toast(e.message); }
    });
    // 常用补剂快捷选择（历史去重，全设备共享真实录入记录）
    (function loadSupHistory() {
      const box = document.getElementById("sup_hist");
      const dl = document.getElementById("sup_name_list");
      if (!box || !dl) return;
      api("GET", "/supplements/history?baby_id=" + baby.id).then((hist) => {
        dl.innerHTML = (hist || []).map((h) => `<option value="${escapeHtml(h.name)}">${escapeHtml(h.dose || "")}</option>`).join("");
        if (hist && hist.length) {
          box.innerHTML = `<span class="chip-label">常用：</span>` + hist.slice(0, 8).map((h) =>
            `<button type="button" class="chip-btn" data-name="${escapeHtml(h.name)}" data-dose="${escapeHtml(h.dose || "")}">${escapeHtml(h.name)}</button>`
          ).join("");
          box.querySelectorAll(".chip-btn").forEach((b) => {
            b.onclick = () => {
              document.getElementById("sup_name").value = b.dataset.name;
              if (b.dataset.dose) document.getElementById("sup_dose").value = b.dataset.dose;
              toast("已选 " + b.dataset.name);
            };
          });
        } else {
          box.innerHTML = "";
        }
      }).catch(() => { box.innerHTML = ""; });
    })();
    renderList(document.getElementById("sup_list"), "supplements", sups, (x) => `
      <div class="item"><div><div class="title">${escapeHtml(x.name)}${x.dose ? " · " + escapeHtml(x.dose) : ""}</div>
        <div class="meta">${fmt(x.time)}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('supplement',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('supplement',${x.id})">删除</button>
        </div></div>`);
  }
  function typeLabel(t) { return { breast: "母乳", formula: "奶粉", mixed: "混合" }[t] || t; }

  // ---------- 睡眠 ----------
  async function renderSleep(view) {
    if (!needBaby(view)) return;
    try { await ensureEcharts(); } catch (e) { /* 图表库不可用时不影响录入与记录展示 */ }
    view.innerHTML = `
      <div class="card">
        <div class="card-head"><h2>😴 近 ${RANGE.sleep} 天睡眠与节律</h2>${rangeBar("sleep")}</div>
        <div id="s_chart" class="chart chart-tall"></div>
      </div>
      <div class="card write-only"><h2>😴 新增睡眠</h2>
        <div class="row">
          <div class="field"><label>开始</label><input id="s_start" type="datetime-local" value="${nowLocal()}"></div>
          <div class="field"><label>结束（可选）</label><input id="s_end" type="datetime-local" value="${fmtDate(nowLocal())}"></div>
          <div class="field"><label>备注</label><input id="s_note" placeholder="可选"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="s_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="s_list">${loadingHtml("记录加载中…")}</div></div>`;
    document.getElementById("s_save").onclick = () => withBusy(document.getElementById("s_save"), "保存中…", async () => {
      try {
        await api("POST", "/sleeps", { baby_id: baby.id, start_time: toISO(v("s_start")), end_time: toISO(v("s_end")), note: v("s_note") });
        toast("已保存"); renderSleep(view);
      } catch (e) { toast(e.message); }
    });
    const list = await cachedList("sleeps_" + RANGE.sleep, () => api("GET", "/sleeps?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(RANGE.sleep) + "&to_=2100-01-01&limit=500"));
    LIST_CACHE.sleeps = list;
    {
      // 取睡眠图时间窗内的喂养，叠加为圆点（时间过滤用日期边界，与全站一致：to_ 取末日+1 天，避免 SQLite 空格格式被 T 格式误判）
      const { keys } = lastDays(RANGE.sleep);
      const fromD = keys[0], toD = shiftDate(keys[keys.length - 1], 1);
      let feeds = [];
      try { feeds = await api("GET", "/feedings?baby_id=" + baby.id + "&from_=" + fromD + "&to_=" + toD + "&limit=1000"); }
      catch (e) { feeds = []; }
      renderSleepChart(document.getElementById("s_chart"), list, feeds);
    }
    renderList(document.getElementById("s_list"), "sleeps", list, (x) => `
      <div class="item"><div><div class="title">${fmt(x.start_time)} → ${fmt(x.end_time)}</div>
        <div class="meta">${x.duration_min != null ? x.duration_min + " 分钟" : "进行中"}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('sleeps',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('sleeps',${x.id})">删除</button>
        </div></div>`);
  }

  // ---------- 尿布（细分尿性质 / 便形状 / 奶瓣 + 拍照） ----------
  async function renderDiaper(view) {
    if (!needBaby(view)) return;
    view.innerHTML = `
      ${dayNavHtml("diaper")}
      <div class="card write-only"><h2>💧 新增尿布</h2>
        <div class="row">
          <div class="field"><label>更换时间</label><input id="d_time" type="datetime-local" value="${nowLocal()}"></div>
          <div class="field"><label>类型</label><select id="d_type">
            <option value="wet">尿</option><option value="poop">便</option></select></div>
          <div class="field" data-df="urine"><label>尿性质</label><select id="d_urine">
            <option value="清澈透明">清澈透明</option><option value="淡黄">淡黄</option><option value="偏黄">偏黄</option>
            <option value="深黄">深黄</option><option value="偏红">偏红</option><option value="浑浊">浑浊</option><option value="其他">其他</option></select></div>
          <div class="field" data-df="stool"><label>便形状</label><select id="d_shape">
            <option value="软膏状" selected>软膏状</option><option value="软块状">软块状</option>
            <option value="蛋花状">蛋花状</option><option value="水状">水状</option><option value="其他">其他</option></select></div>
          <div class="field" data-df="stool"><label>有无奶瓣</label>
            <div class="check-box"><input type="checkbox" id="d_curd"></div></div>
          <div class="field" data-df="stool"><label>便便描述（颜色等，可选）</label><input id="d_desc" placeholder="如 金黄、偏稀"></div>
          <div class="field"><label>备注</label><input id="d_note" placeholder="可选"></div>
          <div class="field"><label>📷 尿布照片（可选，拍照或从图库选）</label><input id="d_file" type="file" accept="image/*"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="d_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="d_list">${loadingHtml("记录加载中…")}</div></div>`;
    // 类型切换 → 联动显隐尿性质 / 便形状+奶瓣字段
    function syncDiaperFields() {
      const t = document.getElementById("d_type").value;
      const showUrine = (t === "wet");
      const showStool = (t === "poop");
      view.querySelectorAll('[data-df="urine"]').forEach((el) => { el.style.display = showUrine ? "" : "none"; });
      view.querySelectorAll('[data-df="stool"]').forEach((el) => { el.style.display = showStool ? "" : "none"; });
    }
    document.getElementById("d_type").onchange = syncDiaperFields;
    syncDiaperFields();
    document.getElementById("d_save").onclick = () => withBusy(document.getElementById("d_save"), "保存中…", async (setT) => {
      try {
        let photo = "";
        const file = document.getElementById("d_file").files[0];
        if (file) {
          setT(`上传照片中…${file.size > 1048576 ? "（照片较大，请稍候）" : ""}`);
          const fd = new FormData();
          fd.append("file", file);
          const up = await api("POST", "/upload", fd, true);
          photo = up.filename;
        }
        setT("保存中…");
        const t = v("d_type");
        await api("POST", "/diapers", {
          baby_id: baby.id, diaper_type: t, time: toISO(v("d_time")), stool_desc: v("d_desc"),
          photo_filename: photo, note: v("d_note"),
          urine_nature: t === "poop" ? "" : v("d_urine"),
          stool_shape: (t === "wet") ? null : (document.getElementById("d_shape").value || null),
          has_milk_curd: document.getElementById("d_curd").checked,
        });
        toast("已保存"); renderDiaper(view);
      } catch (e) { toast(e.message); }
    });
    const list = await cachedList("diapers", () => api("GET", "/diapers?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(7) + "&to_=2100-01-01&limit=500"));
    LIST_CACHE.diapers = list;
    bindDayNav(view, "diaper", (d) => {
      const ss = list.filter((x) => String(x.time || x.created_at).slice(0, 10) === d);
      if (!ss.length) return "";
      const wet = ss.filter((x) => x.diaper_type === "wet" || x.diaper_type === "mixed").length;
      const poop = ss.filter((x) => x.diaper_type === "poop" || x.diaper_type === "mixed").length;
      return chip(`尿 <b>${wet}</b> 次`) + chip(`便 <b>${poop}</b> 次`);
    });
    renderList(document.getElementById("d_list"), "diapers", list, (x, i) => {
      const tags = [];
      if (x.diaper_type === "wet" || x.diaper_type === "mixed")
        tags.push(`<span class="tag wet">${escapeHtml(x.urine_nature || "清澈透明")}</span>`);
      if (x.diaper_type === "poop" || x.diaper_type === "mixed") {
        tags.push(`<span class="tag poop">${diaperLabel(x.diaper_type)}</span>`);
        if (x.stool_shape) tags.push(`<span class="tag">${escapeHtml(x.stool_shape)}</span>`);
        if (x.has_milk_curd) tags.push(`<span class="tag curd">奶瓣</span>`);
      }
      return `<div class="item"><div style="display:flex;gap:10px;align-items:center;">
        ${x.photo_filename ? `<div class="thumb-wrap" data-i="${i}">${mediaThumb(x.photo_filename)}</div>` : ""}
        <div><div class="title">${tags.join(" ")}</div>
        <div class="meta">${fmt(x.time || x.created_at)}${x.stool_desc ? " · " + escapeHtml(x.stool_desc) : ""}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('diapers',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('diapers',${x.id})">删除</button>
        </div></div>`;
    }, bindDiaperThumbs);
    function bindDiaperThumbs() {
      view.querySelectorAll("#d_list .thumb-wrap").forEach((el) => {
        el.onclick = () => {
          const x = LIST_CACHE.diapers[+el.dataset.i];
          if (x && x.photo_filename) openViewer([{
            src: "/static/uploads/" + x.photo_filename, video: isVideo(x.photo_filename),
            title: (x.stool_desc || "") + (x.stool_shape ? " · " + x.stool_shape : ""), sub: fmt(x.time || x.created_at),
          }], 0);
        };
      });
    }
  }
  function diaperLabel(t) { return { wet: "尿", poop: "便", mixed: "混合" }[t] || t; }

  // ---------- 生长曲线（WHO 百分位 + 缩放 + 实际日期；标准跟随设置里的宝宝性别） ----------
  let growthMeas = "weight";
  function growthSexKey() {
    return baby && baby.gender === "女" ? "girls" : "boys";
  }
  async function renderGrowth(view) {
    if (!needBaby(view)) return;
    try { await ensureEcharts(); } catch (e) { /* 图表不可用时不影响录入 */ }
    if (!whoLms) {
      try { whoLms = await (await fetch("/static/who_lms.json")).json(); } catch (e) { whoLms = null; }
    }
    const measName = { weight: "体重(kg)", length: "身长(cm)", head: "头围(cm)" };
    const sk = growthSexKey();
    view.innerHTML = `
      <div class="card"><h2>生长曲线（WHO 参考）</h2>
        <div class="tabs" style="margin-bottom:10px;">
          <div class="tab ${growthMeas==="weight"?"active":""}" data-m="weight">体重</div>
          <div class="tab ${growthMeas==="length"?"active":""}" data-m="length">身长</div>
          <div class="tab ${growthMeas==="head"?"active":""}" data-m="head">头围</div>
        </div>
        <div id="growthInfo" class="meta" style="margin-bottom:8px;"></div>
        <div id="growthChart" class="chart"></div>
      </div>
      <div class="card write-only"><h2>📈 新增生长记录</h2>
        <div class="row">
          <div class="field"><label>日期</label><input id="g_date" type="date" value="${fmtDate(nowLocal())}"></div>
          <div class="field"><label>体重 kg</label><input id="g_w" type="number" step="0.01"></div>
          <div class="field"><label>身长 cm</label><input id="g_h" type="number" step="0.1"></div>
          <div class="field"><label>头围 cm</label><input id="g_head" type="number" step="0.1"></div>
          <div class="field"><label>备注</label><input id="g_note" placeholder="可选"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="g_save">保存</button></div>
      </div>
      <div class="card"><h2>历史记录</h2><div class="list" id="g_list">${loadingHtml("记录加载中…")}</div></div>`;
    view.querySelectorAll(".tab[data-m]").forEach((t) => t.onclick = () => { growthMeas = t.dataset.m; renderGrowth(view); });
    document.getElementById("g_save").onclick = () => withBusy(document.getElementById("g_save"), "保存中…", async () => {
      try {
        await api("POST", "/growths", { baby_id: baby.id, record_date: v("g_date"),
          weight_kg: num("g_w"), height_cm: num("g_h"), head_cm: num("g_head"), note: v("g_note") });
        toast("已保存"); renderGrowth(view);
      } catch (e) { toast(e.message); }
    });
    const list = await cachedList("growths", () => api("GET", "/growths?baby_id=" + baby.id + "&from_=2000-01-01&to_=2100-01-01&limit=500"));
    LIST_CACHE.growths = list;
    const asc = list.slice().reverse();   // 正序供绘图
    renderList(document.getElementById("g_list"), "growths", list, (x) => `
      <div class="item"><div><div class="title">${fmtDate(x.record_date)}</div>
        <div class="meta">${x.weight_kg != null ? "体重 " + x.weight_kg + "kg " : ""}${x.height_cm != null ? "身长 " + x.height_cm + "cm " : ""}${x.head_cm != null ? "头围 " + x.head_cm + "cm" : ""}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('growths',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('growths',${x.id})">删除</button>
        </div></div>`);
    drawGrowth(asc, measName[growthMeas]);
  }
  // 正态 CDF（erf 近似）
  function erf(x) {
    const t = 1 / (1 + 0.3275911 * Math.abs(x));
    const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x);
    return x >= 0 ? y : -y;
  }
  function normCdf(z) { return 0.5 * (1 + erf(z / Math.SQRT2)); }
  function lmsValue(L, M, S, z) {
    if (L === 0) return M * Math.exp(S * z);
    return M * Math.pow(1 + L * S * z, 1 / L);
  }
  function lmsZ(L, M, S, X) {
    if (X <= 0) return null;
    if (L === 0) return Math.log(X / M) / S;
    return (Math.pow(X / M, L) - 1) / (L * S);
  }
  function interpLMS(arr, month) {
    if (month <= arr[0].m) return arr[0];
    if (month >= arr[arr.length - 1].m) return arr[arr.length - 1];
    for (let i = 0; i < arr.length - 1; i++) {
      const a = arr[i], b = arr[i + 1];
      if (month >= a.m && month <= b.m) {
        const r = (month - a.m) / (b.m - a.m);
        return {
          L: a.L + (b.L - a.L) * r, M: a.M + (b.M - a.M) * r, S: a.S + (b.S - a.S) * r,
        };
      }
    }
    return arr[arr.length - 1];
  }
  /** 数值 → WHO 百分位字符串（需传记录日期） */
  function pctFor(value, meas, dateStr) {
    if (!whoLms || !baby || value == null) return null;
    const arr = (whoLms.data[meas] && whoLms.data[meas][growthSexKey()]) || null;
    if (!arr || !arr.length) return null;
    const mo = monthOf(dateStr);
    const lms = interpLMS(arr, mo);
    const z = lmsZ(lms.L, lms.M, lms.S, value);
    if (z == null) return null;
    return (normCdf(z) * 100).toFixed(1);
  }
  function monthOf(dateStr) {
    if (!baby || !baby.birthday) return 0;
    const b = new Date(baby.birthday + "T00:00:00");
    const d = new Date(dateStr + "T00:00:00");
    return (d - b) / (1000 * 60 * 60 * 24 * 30.4375);
  }
  /** 月龄 → 实际日期字符串 */
  function monthToDateStr(mo) {
    if (!baby || !baby.birthday) return "";
    const d = new Date(baby.birthday + "T00:00:00");
    d.setDate(d.getDate() + Math.round(mo * 30.4375));
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  /** 按生日算到今天的「X个月Y天」（用 Date 构造避免 setMonth 跨月溢出）*/
  function monthDayAge() {
    if (!baby || !baby.birthday) return null;
    const b = new Date(baby.birthday + "T00:00:00");
    const t = new Date(); t.setHours(0, 0, 0, 0);
    let months = (t.getFullYear() - b.getFullYear()) * 12 + (t.getMonth() - b.getMonth());
    let cand = new Date(b.getFullYear(), b.getMonth() + months, b.getDate());
    if (cand > t) { months -= 1; cand = new Date(b.getFullYear(), b.getMonth() + months, b.getDate()); }
    const days = Math.round((t - cand) / 86400000);
    return { months: Math.max(0, months), days: Math.max(0, days) };
  }
  function monthDayAgeText() {
    const r = monthDayAge();
    return r ? `${r.months}个月${r.days}天` : "";
  }
  function drawGrowth(data, measLabel) {
    if (!window.echarts) return;
    if (!whoLms || !baby) return;
    const sk = growthSexKey();
    const arr = (whoLms.data[growthMeas] && whoLms.data[growthMeas][sk]) || [];
    const zMap = { 3: -1.88079, 15: -1.03643, 50: 0, 85: 1.03643, 97: 1.88079 };
    const colors = { 3: "#e2607a", 15: "#f0a8b6", 50: "#4a90d9", 85: "#f0a8b6", 97: "#e2607a" };
    const key = growthMeas === "weight" ? "weight_kg" : growthMeas === "length" ? "height_cm" : "head_cm";
    const maxMonth = Math.max(24, ...data.filter((g) => g[key] != null)
      .map((g) => monthOf(g.record_date)));
    const refSeries = Object.keys(zMap).map((p) => {
      const pts = [];
      for (let mo = 0; mo <= maxMonth; mo += 0.5) {
        const lms = interpLMS(arr, mo);
        pts.push([mo, +lmsValue(lms.L, lms.M, lms.S, zMap[p]).toFixed(2)]);
      }
      return { name: p + "th", type: "line", showSymbol: false, data: pts, silent: true,
        lineStyle: { color: colors[p], width: p === "50" ? 2 : 1, type: p === "50" ? "solid" : "dashed" },
        itemStyle: { color: colors[p] } };
    });
    const babyPts = data.filter((g) => g[key] != null).map((g) => [+monthOf(g.record_date).toFixed(2), g[key]]);
    const babySeries = { name: "宝宝", type: "line", data: babyPts, connectNulls: false,
      symbolSize: 8, itemStyle: { color: "#2b2f36" }, lineStyle: { color: "#2b2f36", width: 2 } };
    const chart = echarts.getInstanceByDom(document.getElementById("growthChart")) || echarts.init(document.getElementById("growthChart"));
    chart.setOption({
      tooltip: {
        trigger: "axis",
        formatter: (params) => {
          const mo = params[0].axisValue;
          let html = `月龄 <b>${(+mo).toFixed(1)}</b> · ${monthToDateStr(mo)}`;
          params.forEach((p) => {
            const val = Array.isArray(p.value) ? p.value[1] : p.value;
            html += `<br/>${p.marker}${p.seriesName}: ${val == null ? "—" : val}`;
          });
          return html;
        },
      },
      legend: {
        data: [...Object.keys(zMap).map((p) => p + "th"), "宝宝"],
        top: 0, type: "scroll", itemWidth: 16, itemHeight: 8, itemGap: 6,
        textStyle: { fontSize: 10 }, pageIconSize: 10,
      },
      grid: { left: 44, right: 16, top: 48, bottom: 56 },
      dataZoom: [
        { type: "inside" },
        { type: "slider", height: 18, bottom: 8 },
      ],
      xAxis: { type: "value", name: "月龄", min: 0, max: maxMonth, axisLabel: { formatter: "{value}" } },
      yAxis: { type: "value", name: measLabel, scale: true },
      series: [...refSeries, babySeries],
    }, true);
    // 最新一次百分位
    const info = document.getElementById("growthInfo");
    const last = babyPts[babyPts.length - 1];
    if (last) {
      const lms = interpLMS(arr, last[0]);
      const z = lmsZ(lms.L, lms.M, lms.S, last[1]);
      const pct = z == null ? "—" : (normCdf(z) * 100).toFixed(1);
      const lastDate = data.filter((g) => g[key] != null).slice(-1)[0].record_date;
      info.textContent =
        `最近一次（${fmtDate(lastDate)}，${last[0].toFixed(1)} 月龄）${measLabel} = ${last[1]}，约第 ${pct} 百分位（Z=${z == null ? "—" : z.toFixed(2)}）`;
    } else info.textContent = "";
  }

  // ---------- 健康（体温 / 疫苗 / 用药） ----------
  let healthTab = "temperature";
  async function renderHealth(view) {
    if (!needBaby(view)) return;
    view.innerHTML = `
      <div class="tabs">
        <div class="tab ${healthTab==="temperature"?"active":""}" data-t="temperature">🌡️ 体温</div>
        <div class="tab ${healthTab==="vaccine"?"active":""}" data-t="vaccine">💉 疫苗</div>
        <div class="tab ${healthTab==="medication"?"active":""}" data-t="medication">💊 用药</div>
      </div>
      <div id="health_body"></div>`;
    view.querySelectorAll(".tab").forEach((t) => t.onclick = () => { healthTab = t.dataset.t; renderHealth(view); });
    const body = view.querySelector("#health_body");
    if (healthTab === "temperature") await healthTemp(body);
    else if (healthTab === "vaccine") await healthVaccine(body);
    else await healthMed(body);
  }
  async function healthTemp(body) {
    body.innerHTML = `
      ${dayNavHtml("health_temp")}
      <div class="card"><h2>🌡️ 体温曲线</h2><div id="tempChart" class="chart"></div></div>
      <div class="card write-only"><h2>🌡️ 新增体温</h2>
        <div class="row">
          <div class="field"><label>体温 ℃</label><input id="t_val" type="number" step="0.1" placeholder="36.5"></div>
          <div class="field"><label>时间</label><input id="t_time" type="datetime-local" value="${nowLocal()}"></div>
          <div class="field"><label>备注</label><input id="t_note"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="t_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="t_list">${loadingHtml("记录加载中…")}</div></div>`;
    document.getElementById("t_save").onclick = () => withBusy(document.getElementById("t_save"), "保存中…", async () => {
      try { await api("POST", "/temperatures", { baby_id: baby.id, value: num("t_val"), time: toISO(v("t_time")), note: v("t_note") });
        toast("已保存"); healthTemp(body); } catch (e) { toast(e.message); }
    });
    const list = await cachedList("temperatures", () => api("GET", "/temperatures?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(7) + "&to_=2100-01-01&limit=500"));
    LIST_CACHE.temperatures = list;
    bindDayNav(body, "health_temp", (d) => {
      const ss = list.filter((x) => String(x.time).slice(0, 10) === d);
      if (!ss.length) return "";
      const mx = Math.max(...ss.map((x) => x.value));
      return chip(`<b>${ss.length}</b> 次`) + chip(`最高 <b>${mx}</b> ℃`);
    });
    const asc = list.slice().reverse();
    drawTemp(asc);
    renderList(document.getElementById("t_list"), "temperatures", list, (x) => `
      <div class="item"><div><div class="title">${x.value} ℃ ${x.value>=37.5?'<span class="tag wet">发热</span>':''}</div>
        <div class="meta">${fmt(x.time)}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('temperatures',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('temperatures',${x.id})">删除</button>
        </div></div>`);
  }
  // 体温曲线：按标准体温计刻度 35–42℃ 固定纵轴（异常值超界才外扩），
  // 并用虚线 + 淡绿带标出婴幼儿腋温正常范围 36.0–37.2℃。
  const TEMP_NORMAL_LO = 36.0, TEMP_NORMAL_HI = 37.2;
  function drawTemp(data) {
    if (!window.echarts) return;
    const el = document.getElementById("tempChart");
    if (!el) return;
    const chart = echarts.getInstanceByDom(el) || echarts.init(el);
    const vals = (data || []).map((x) => Number(x.value)).filter((v) => isFinite(v));
    const yMin = Math.min(35, Math.floor(Math.min(...vals, 35)));
    const yMax = Math.max(42, Math.ceil(Math.max(...vals, 42)));
    chart.setOption({
      tooltip: { trigger: "axis", valueFormatter: (v) => v + " ℃" },
      grid: { left: 46, right: 16, top: 30, bottom: 30 },
      xAxis: { type: "category", data: data.map((x) => fmt(x.time)) },
      yAxis: {
        type: "value", min: yMin, max: yMax, interval: 1,
        axisLabel: { formatter: "{value}℃" },
        splitLine: { lineStyle: { color: "#eef1f6" } },
      },
      series: [{
        name: "体温", type: "line", smooth: true, data: data.map((x) => x.value),
        itemStyle: { color: "#e2607a" }, lineStyle: { color: "#e2607a" },
        markArea: {
          silent: true, itemStyle: { color: "rgba(76,175,120,0.10)" },
          data: [[{ yAxis: TEMP_NORMAL_LO, name: "正常 36.0–37.2℃" }, { yAxis: TEMP_NORMAL_HI }]],
        },
        markLine: {
          silent: true, symbol: "none",
          lineStyle: { type: "dashed", color: "#5aa172", width: 1 },
          label: { position: "end", fontSize: 10, color: "#4a8a63", formatter: (p) => p.name || "" },
          data: [
            { yAxis: TEMP_NORMAL_HI, name: "正常上限 37.2℃" },
            { yAxis: TEMP_NORMAL_LO, name: "正常下限 36.0℃" },
          ],
        },
      }],
    }, true);
  }
  // 疫苗：标准免疫程序（合并提醒功能）+ 自定义新增 + 记录管理
  async function healthVaccine(body) {
    body.innerHTML = `
      ${dayNavHtml("health_vax")}
      <div class="card"><h2>💉 免疫程序（按宝宝年龄自动生成）</h2>
        <p class="meta" style="margin:-6px 0 10px;">依据国家免疫规划 0–24 月参考程序；「✓ 登记」记录接种，「↩ 取消登记」删除对应记录。自定义疫苗在下方「接种记录」里可编辑/删除。</p>
        <div class="list" id="v_sched">${loadingHtml("免疫程序加载中…")}</div>
      </div>
      <div class="card write-only"><h2>➕ 新增/自定义疫苗</h2>
        <div class="row">
          <div class="field"><label>名称</label><input id="v_name"></div>
          <div class="field"><label>接种日期</label><input id="v_date" type="date"></div>
          <div class="field"><label>应接种日</label><input id="v_due" type="date"></div>
          <div class="field"><label>备注</label><input id="v_note"></div>
        </div>
        <div class="form-actions"><label style="display:flex;align-items:center;gap:6px;"><input type="checkbox" id="v_done"> 已接种</label><button class="btn write-only" id="v_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="v_list">${loadingHtml("记录加载中…")}</div></div>`;
    document.getElementById("v_save").onclick = async () => {
      try { await api("POST", "/vaccines", { baby_id: baby.id, name: v("v_name"), date: v("v_date") || null, due_date: v("v_due") || null, done: document.getElementById("v_done").checked, note: v("v_note") });
        toast("已保存"); healthVaccine(body); } catch (e) { toast(e.message); }
    };
    const [rem, list] = await Promise.all([
      api("GET", "/reminders?baby_id=" + baby.id),
      cachedList("vaccines", () => api("GET", "/vaccines?baby_id=" + baby.id + "&from_=2000-01-01&to_=2100-01-01")),
    ]);
    LIST_CACHE.vaccines = list;
    bindDayNav(body, "health_vax", (d) => {
      const ss = list.filter((x) => fmtDate(x.date) === d);
      if (!ss.length) return "";
      const done = ss.filter((x) => x.done).length;
      return chip(`接种 <b>${done}</b> 支`) + (ss.length - done ? chip(`待接 <b>${ss.length - done}</b> 支`) : "");
    });
    const statusCls = { "已完成": "", "已到/逾期": "wet", "即将到期": "wet", "未到": "", "自定义待办": "wet" };
    document.getElementById("v_sched").innerHTML = rem.vaccines.length ? rem.vaccines.map((x, i) => {
      const safeName = escapeHtml(x.name).replace(/'/g, "\\'");
      let actions;
      if (x.status === "已完成") {
        actions = `<div class="actions"><span class="tag">已完成</span>
          ${x.record_id ? `<button class="btn sec" style="width:auto;padding:6px 10px;" onclick="undoVaccine(${x.record_id})">↩ 取消登记</button>` : ""}</div>`;
      } else {
        actions = `<div class="actions"><span class="tag ${statusCls[x.status] || "wet"}">${x.status}</span>
          ${x.status === "自定义待办" && x.record_id
            ? `<button class="btn sec" style="width:auto;padding:6px 10px;" onclick="completeVaccine(${x.record_id})">✓ 完成</button>
               <button class="btn danger" style="width:auto;padding:6px 10px;" onclick="del('vaccines',${x.record_id})">🗑</button>`
            : `<button class="btn sec" style="width:auto;padding:6px 10px;" onclick="quickVaccine('${safeName}','${x.due_date || ""}')">✓ 登记</button>`}</div>`;
      }
      return `<div class="item"><div><div class="title">${escapeHtml(x.name)}</div>
        <div class="meta">应种 ${x.due_date || "—"}${x.days_left != null ? ` · ${dueText(x)}` : ""}</div></div>
        ${actions}</div>`;
    }).join("") : emptyMsg();
    renderList(document.getElementById("v_list"), "vaccines", list, (x) => `
      <div class="item"><div><div class="title">${escapeHtml(x.name)} ${x.done ? '<span class="tag">已接种</span>' : '<span class="tag wet">待接种</span>'}</div>
        <div class="meta">${x.date ? "接种 " + fmtDate(x.date) : ""}${x.due_date ? " 应种 " + fmtDate(x.due_date) : ""}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('vaccines',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('vaccines',${x.id})">删除</button>
        </div></div>`);
  }
  window.quickVaccine = async function (name, due) {
    if (LIST_CACHE.vaccines && LIST_CACHE.vaccines.some((x) => x.name === name && x.done)) {
      toast("该疫苗已登记过"); return;
    }
    try {
      await api("POST", "/vaccines", {
        baby_id: baby.id, name,
        date: fmtDate(nowLocal()), due_date: due || null, done: true, note: "",
      });
      toast("已登记接种"); route();
    } catch (e) { toast(e.message); }
  };
  /** 取消登记：删除该计划项对应的已接种记录 */
  window.undoVaccine = async function (recordId) {
    if (!confirm("取消登记将删除这条接种记录，确定？")) return;
    try { await api("DELETE", "/vaccines/" + recordId); toast("已取消登记"); route(); }
    catch (e) { toast(e.message); }
  };
  /** 自定义待办 → 一键标记完成（更新原记录，不新建） */
  window.completeVaccine = async function (recordId) {
    const rec = (LIST_CACHE.vaccines || []).find((x) => x.id === recordId);
    try {
      await api("PUT", "/vaccines/" + recordId, {
        name: rec ? rec.name : undefined,
        date: fmtDate(nowLocal()),
        due_date: rec ? (rec.due_date || null) : null,
        done: true,
        note: rec ? (rec.note || "") : "",
      });
      toast("已完成接种"); route();
    } catch (e) { toast(e.message); }
  };
  async function healthMed(body) {
    body.innerHTML = `
      ${dayNavHtml("health_med")}
      <div class="card write-only"><h2>💊 新增用药</h2>
        <div class="row">
          <div class="field"><label>药名</label><input id="m_name"></div>
          <div class="field"><label>剂量</label><input id="m_dose" placeholder="如 0.5ml"></div>
          <div class="field"><label>本次时间</label><input id="m_time" type="datetime-local" value="${nowLocal()}"></div>
          <div class="field"><label>下次服药（提醒）</label><input id="m_next" type="datetime-local"></div>
          <div class="field"><label>备注</label><input id="m_note"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="m_save">保存</button></div>
      </div>
      <div class="card"><h2>近期记录</h2><div class="list" id="m_list">${loadingHtml("记录加载中…")}</div></div>`;
    document.getElementById("m_save").onclick = () => withBusy(document.getElementById("m_save"), "保存中…", async () => {
      try { await api("POST", "/medications", { baby_id: baby.id, med_name: v("m_name"), dose: v("m_dose"), time: toISO(v("m_time")), next_dose_at: toISO(v("m_next")), note: v("m_note") });
        toast("已保存"); healthMed(body); } catch (e) { toast(e.message); }
    });
    const list = await cachedList("medications", () => api("GET", "/medications?baby_id=" + baby.id + "&from_=" + sinceDaysAgo(7) + "&to_=2100-01-01&limit=500"));
    LIST_CACHE.medications = list;
    bindDayNav(body, "health_med", (d) => {
      const ss = list.filter((x) => String(x.time).slice(0, 10) === d);
      if (!ss.length) return "";
      return chip(`<b>${ss.length}</b> 次用药`);
    });
    renderList(document.getElementById("m_list"), "medications", list, (x) => `
      <div class="item"><div><div class="title">${escapeHtml(x.med_name)} ${x.dose ? "· " + escapeHtml(x.dose) : ""}</div>
        <div class="meta">${fmt(x.time)}${x.next_dose_at ? " · 下次 " + fmt(x.next_dose_at) : ""}${x.note ? " · " + escapeHtml(x.note) : ""}</div></div>
        <div class="actions">
          <button class="btn sec" onclick="editRec('medications',${x.id})">编辑</button>
          <button class="btn danger" onclick="del('medications',${x.id})">删除</button>
        </div></div>`);
  }

  // ---------- 事件（时间轴） ----------
  async function renderMilestone(view) {
    if (!needBaby(view)) return;
    view.innerHTML = `
      <div class="card"><h2>🕰️ 事件时间轴</h2><div class="timeline" id="mi_list">${loadingHtml("事件加载中…")}</div></div>
      <div class="card write-only"><h2>⭐ 新增事件</h2>
        <div class="row">
          <div class="field"><label>日期</label><input id="mi_date" type="date" value="${fmtDate(nowLocal())}"></div>
          <div class="field" style="flex:1 1 100%;"><label>内容（标题 + 描述）</label><textarea id="mi_content" placeholder="如 第一次翻身，趴着能抬头坚持 5 秒"></textarea></div>
          <div class="field nanny-hide"><label>📷 配图 / 🎬 视频（可选，可多选）</label><input id="mi_file" type="file" accept="image/*,video/*" multiple></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="mi_save">保存</button></div>
      </div>`;
    document.getElementById("mi_save").onclick = () => withBusy(document.getElementById("mi_save"), "保存中…", async (setT) => {
      try {
        const ms = await api("POST", "/milestones", { baby_id: baby.id, date: v("mi_date"), content: v("mi_content") });
        // 保姆不可上传/查看照片：跳过配图上传（事件文字仍照常保存）
        let nMedia = 0;
        if (ROLE !== "nanny") {
          const files = [...document.getElementById("mi_file").files];
          nMedia = files.length;
          for (let i = 0; i < files.length; i++) {
            setT(files.length > 1 ? `上传中…（${i + 1}/${files.length}）` : "上传中…");
            const fd = new FormData();
            fd.append("baby_id", baby.id);
            fd.append("folder", ms.folder || "");
            fd.append("file", files[i]);
            await api("POST", "/photos", fd, true);
          }
        }
        toast(nMedia ? `已保存（${nMedia} 个媒体已入事件）` : "已保存");
        renderMilestone(view);
      } catch (e) { toast(e.message); }
    });
    const list = await cachedList("milestones", () => api("GET", "/milestones?baby_id=" + baby.id + "&from_=2000-01-01&to_=2100-01-01&limit=500"));
    let photos = [];
    if (ROLE !== "nanny") {
      // 保姆不可见事件照片（后端对 GET /photos 返回 403），其余角色正常拉取
      try { photos = await api("GET", "/photos?baby_id=" + baby.id); } catch (e) { photos = []; }
    }
    LIST_CACHE.milestones = list;
    LIST_CACHE.photos = photos;
    const phMap = {}; photos.forEach((p) => (phMap[p.id] = p));
    const items = photoItems(photos);
    const today = fmtDate(nowLocal());
    // 事件配图：默认最多展示 5 张，超出显示「+N」可点开/收起
    const TL_MEDIA_LIMIT = 5;
    const renderTlMedia = (evPics, showAll) => {
      const shown = showAll ? evPics : evPics.slice(0, TL_MEDIA_LIMIT);
      let html = shown.map((p) =>
        `<div class="thumb-wrap tl-thumb" data-pid="${p.id}">${mediaThumb(p.filename, "gallery-media")}${isVideo(p.filename) ? '<span class="play">▶</span>' : ""}</div>`).join("");
      if (evPics.length > TL_MEDIA_LIMIT) {
        html += showAll
          ? `<button class="tl-more" data-all="0" title="收起">收起</button>`
          : `<button class="tl-more" data-all="1" title="展开全部 ${evPics.length} 张">+${evPics.length - TL_MEDIA_LIMIT}</button>`;
      }
      return html;
    };
    renderList(document.getElementById("mi_list"), "milestones", list, (x) => {
      const future = new Date(x.date + "T00:00:00") > new Date(today + "T00:00:00");
      const [head, ...rest] = String(x.content || "").split("\n");
      const evPics = x.folder ? photos.filter((p) => p.event_key === x.folder) : [];
      return `<div class="tl-item">
        <div class="tl-side"><div class="tl-date">${x.date.slice(5)}</div><div class="tl-year">${x.date.slice(0, 4)}</div></div>
        <div class="tl-axis"><div class="tl-dot${future ? " future" : ""}"></div></div>
        <div class="tl-body">
          <div class="tl-head">${escapeHtml(head)}${future ? ' <span class="tag">⏰ 提醒</span>' : ""}</div>
          ${rest.length ? `<div class="tl-desc">${escapeHtml(rest.join("\n"))}</div>` : ""}
          ${evPics.length ? `<div class="tl-media" data-xid="${x.id}">${renderTlMedia(evPics, false)}</div>` : ""}
          <div class="tl-actions">
            <button class="btn sec" onclick="editRec('milestones',${x.id})">编辑</button>
            <button class="btn danger" onclick="del('milestones',${x.id})">删除</button>
          </div>
        </div>
      </div>`;
    }, () => {
      const mi = document.getElementById("mi_list");
      mi.onclick = (e) => {
        const more = e.target.closest(".tl-more");
        if (more) {
          e.stopPropagation();
          const xid = +more.closest(".tl-media").dataset.xid;
          const x = list.find((m) => m.id === xid);
          const pics = x && x.folder ? photos.filter((p) => p.event_key === x.folder) : [];
          const all = more.dataset.all === "1";
          more.closest(".tl-media").innerHTML = renderTlMedia(pics, all);
          return;
        }
        const th = e.target.closest(".tl-thumb");
        if (th) {
          const pid = +th.dataset.pid;
          const idx = photos.findIndex((p) => p.id === pid);
          openViewer(items, idx >= 0 ? idx : 0, "milestones", list.length);
        }
      };
    }, 5);
  }

  // ---------- 照片墙（独立页面） ----------
  async function renderPhotos(view) {
    if (!needBaby(view)) return;
    if (ROLE === "nanny") {
      view.innerHTML = `<div class="card"><h2>📷 照片墙</h2><div class="empty">当前账号不可查看照片</div></div>`;
      return;
    }
    view.innerHTML = `
      <div class="card">
        <h2>📷 照片墙 <span class="meta" id="ph_count"></span></h2>
        <p class="meta" style="margin:-4px 0 10px;">事件页保存的图片/视频都在这里；点击进入播放模式。默认加载最近 30 个，下拉或点「加载更多」可看更早的。</p>
        <div class="field" style="margin-bottom:10px;"><input id="ph_search" placeholder="🔍 按事件名/备注筛选"></div>
        <div class="gallery" id="ph_gallery">${loadingHtml("照片加载中…")}</div>
      </div>`;
    const PAGE = 30;                       // 照片墙单次拉取数量，其余懒加载
    const galleryEl = document.getElementById("ph_gallery");
    const countEl = document.getElementById("ph_count");
    const loaded = [];                     // 已加载照片（按上传时间倒序累加）
    let offset = 0, total = 0, loading = false, q = "";
    const phHtml = (p) => `
      <div class="ph" data-pid="${p.id}">
        ${mediaThumb(p.filename, "gallery-media")}${isVideo(p.filename) ? '<span class="play">▶</span>' : ""}
        <div class="cap">${p.event_key ? `<span class="tag">${escapeHtml(p.event_key === "Default" ? "无事件" : p.event_key)}</span> ` : ""}${escapeHtml(p.caption || "")}</div>
      </div>`;
    function bindClicks() {
      galleryEl.querySelectorAll(".ph").forEach((el) => {
        el.onclick = () => {
          const idx = loaded.findIndex((p) => p.id === +el.dataset.pid);
          openViewer(photoItems(loaded), idx >= 0 ? idx : 0, "photos_page", loaded.length);
        };
      });
    }
    function paint() {
      if (total) {
        countEl.textContent = `（共 ${total} 个${q ? `，筛选命中 ${loaded.length}` : `，已加载 ${loaded.length}`}）`;
      } else countEl.textContent = "";
      if (!loaded.length) { galleryEl.innerHTML = emptyMsg(); return; }
      let html = loaded.map(phHtml).join("");
      if (loaded.length < total) {   // 还有未加载的，显示「加载更多」
        html += `<div style="text-align:center;padding:12px 0 4px;">
          <button class="btn sec" style="width:auto;padding:8px 18px;" id="ph_more">加载更多（还有 ${total - loaded.length} 个）</button></div>`;
      }
      galleryEl.innerHTML = html;
      bindClicks();
      const more = document.getElementById("ph_more");
      if (more) more.onclick = loadMore;
    }
    async function loadMore() {
      if (loading) return;
      loading = true;
      const btn = document.getElementById("ph_more");
      if (btn) { btn.disabled = true; btn.textContent = "加载中…"; }
      try {
        const qs = q ? "&q=" + encodeURIComponent(q) : "";
        const r = await apiCount("GET", "/photos?baby_id=" + baby.id + "&limit=" + PAGE + "&offset=" + offset + qs);
        total = r.total; loaded.push(...r.data); offset += r.data.length;
        paint();
      } catch (e) { toast(e.message); }
      finally { loading = false; }
    }
    async function reload() {   // 首次加载 / 搜索变更：从首页重新拉
      const qs = q ? "&q=" + encodeURIComponent(q) : "";
      const r = await apiCount("GET", "/photos?baby_id=" + baby.id + "&limit=" + PAGE + "&offset=0" + qs);
      total = r.total; loaded.length = 0; loaded.push(...r.data); offset = r.data.length;
      paint();
    }
    try { await reload(); }
    catch (e) { galleryEl.innerHTML = `<div class="empty">加载失败：${escapeHtml(e.message)}</div>`; }
    const qEl = document.getElementById("ph_search");
    if (qEl) qEl.oninput = debounce(async () => {
      const nv = qEl.value.trim();
      if (nv === q) return;
      q = nv; galleryEl.innerHTML = loadingHtml("筛选中…");
      try { await reload(); } catch (e) { galleryEl.innerHTML = `<div class="empty">加载失败：${escapeHtml(e.message)}</div>`; }
    }, 300);
  }

  // ---------- 设置（单宝宝信息 + 导出） ----------
  async function renderSettings(view) {
    if (!needBaby(view)) return;
    view.innerHTML = `
      <div class="card"><h2>👶 宝宝信息</h2>
        <div class="row">
          <div class="field"><label>姓名</label><input id="b_name" value="${escapeHtml(baby.name||"")}"></div>
          <div class="field"><label>出生日期</label><input id="b_birth" type="date" value="${fmtDate(baby.birthday)}"></div>
          <div class="field"><label>性别</label><select id="b_gender">
            <option value="男" ${baby.gender==="男"?"selected":""}>男</option>
            <option value="女" ${baby.gender==="女"?"selected":""}>女</option>
            <option value="未知" ${baby.gender==="未知"?"selected":""}>未知</option></select></div>
          <div class="field" style="flex:1 1 100%;"><label>备注</label><input id="b_note" value="${escapeHtml(baby.note||"")}"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="b_save">保存</button></div>
      </div>
      <div class="card"><h2>🖼 头像与图标</h2>
        <p class="meta">设置宝宝头像后，它会变成浏览器标签页图标、手机「添加到主屏」的桌面图标（自动居中裁剪成正方形）。</p>
        <div class="row" style="align-items:center;">
          <img id="av_preview" class="avatar-preview" alt="当前头像">
          <div class="field" style="flex:1 1 100%;"><label>选择图片</label><input id="av_file" type="file" accept="image/*"></div>
        </div>
        <div class="form-actions">
          <button class="btn write-only" id="av_save">上传头像</button>
          <button class="btn sec write-only" id="av_reset">恢复默认图标</button>
        </div>
      </div>
      <div class="card"><h2>📤 数据导出</h2>
        <p class="meta">导出全部记录为离线文件，便于备份与打印。</p>
        <div class="row">
          <button class="btn sec write-only" id="exp_excel">导出 Excel</button>
          <button class="btn sec write-only" id="exp_pdf">导出 PDF</button>
        </div>
      </div>
      <div class="card"><h2>📥 数据导入</h2>
        <p class="meta">导入此前导出的 Excel：按内容<b>自动去重</b>后追加写入（忽略 ID、不覆盖现有数据），重复导入同一文件也安全，适合恢复、换机或补数据。照片/视频文件不随 Excel 走，需另行拷贝到 uploads 目录后用下方「媒体扫描」入库。</p>
        <div class="row">
          <div class="field" style="flex:1 1 100%;"><label>选择 Excel 文件（.xlsx）</label><input id="imp_file" type="file" accept=".xlsx"></div>
        </div>
        <div class="form-actions"><button class="btn write-only" id="imp_btn">开始导入</button></div>
      </div>
      <div class="card"><h2>🗂️ 媒体文件扫描</h2>
        <p class="meta" style="margin:-4px 0 10px;">
          扫描 <code>static/uploads/&lt;宝宝名&gt;/&lt;日期&gt;/event|diaper/</code>：<br>
          · 缺少 .json 说明文件的媒体 → 自动补建（已有则跳过）；<br>
          · 手动拷入 <code>event/</code> 的图片/视频 → 自动入照片库；<br>
          · 被手动删除/移动的文件 → 自动清理死链或按文件名重新挂接；<br>
          · 孤儿 .json（媒体已不在）→ 自动删除。
        </p>
        <div class="form-actions"><button class="btn write-only" id="scan_btn">开始扫描</button><span class="meta" id="scan_result"></span></div>
      </div>
      <div class="card"><h2>📸 事件源导入</h2>
        <p class="meta" style="margin:-4px 0 10px;">
          把事件源目录（.env 中的 BABYWEB_EVENT_SOURCE）下所有照片/视频重新压缩导入到宝宝事件库。<br>
          自动去重、后台执行（不影响当前操作）；适合某批照片导入不全、想强制重新拉取时使用。
        </p>
        <div class="form-actions"><button class="btn sec write-only" id="src_rescan_btn">重新导入事件源</button><span class="meta" id="src_rescan_result"></span></div>
      </div>
      <div class="card"><h2>💾 媒体与存储</h2>
        <p class="meta" id="st_summary">统计中…</p>
        <div id="large_list" class="large-list"></div>
        <p class="meta" style="margin-top:10px;">
          新上传的照片会自动压缩到长边 2000px、视频后台转码 720p（原图另存一份在归档目录），
          存量媒体可用 <code>tools/media_optimize.py</code> 批量处理。
        </p>
      </div>
      <div class="card"><h2>🔐 访问安全</h2>
        <p class="meta">当前访问口令由服务端 <code>.env</code> 的 <code>BABYWEB_PASSWORD</code> 控制（默认 <code>baby1234</code>）。可改用 <code>python main.py --no-auth</code> 关闭验证（仅限可信局域网）。手机访问请用电脑局域网 IP。</p>
      </div>`;
    document.getElementById("b_save").onclick = async () => {
      try {
        baby = await api("PUT", "/baby", { name: v("b_name") || "宝宝", birthday: v("b_birth"), gender: v("b_gender"), note: v("b_note") });
        updateTags();
        toast("已保存");
      } catch (e) { toast(e.message); }
    };
    // ---- 头像 ----
    loadAvatar();
    document.getElementById("av_save").onclick = () => withBusy(document.getElementById("av_save"), "上传中…", async () => {
      const f = document.getElementById("av_file");
      if (!f.files || !f.files[0]) { toast("请先选择一张图片"); return; }
      try {
        const fd = new FormData();
        fd.append("file", f.files[0]);
        const r = await api("POST", "/avatar", fd, true);
        setFavicon(`/favicon.ico?v=${r.version}`);
        f.value = "";
        await loadAvatar();
        toast("头像已更新，标签页图标已生效");
      } catch (e) { toast(e.message); }
    });
    document.getElementById("av_reset").onclick = async () => {
      if (!confirm("恢复为默认图标（蓝底白点）？")) return;
      try {
        await api("DELETE", "/avatar");
        setFavicon("/favicon.ico?v=" + Date.now());
        await loadAvatar();
        toast("已恢复默认图标");
      } catch (e) { toast(e.message); }
    };
    document.getElementById("exp_excel").onclick = () => download("/export/excel", "baoji_export.xlsx");
    document.getElementById("exp_pdf").onclick = () => download("/export/pdf", "baoji_export.pdf");
    document.getElementById("imp_btn").onclick = () => withBusy(document.getElementById("imp_btn"), "导入中…", async (setT) => {
      const file = document.getElementById("imp_file").files[0];
      if (!file) { toast("请先选择 Excel 文件"); return; }
      if (!confirm("导入会按内容去重后追加到现有数据（不覆盖），确定继续？")) return;
      setT("上传解析中…");
      const fd = new FormData();
      fd.append("file", file);
      try {
        const res = await api("POST", "/import/excel", fd, true);
        const parts = Object.entries(res.counts || {}).filter(([, n]) => n > 0)
          .map(([k, n]) => `${k} ${n} 条`);
        const sk = Object.entries(res.skipped || {}).filter(([, n]) => n > 0)
          .map(([k, n]) => `${k} 跳过 ${n}`);
        const all = [...parts, ...sk];
        toast("导入完成" + (all.length ? "：" + all.join("，") : "（无新增数据）"));
      } catch (e) { toast(e.message); }
    });
    document.getElementById("scan_btn").onclick = () => withBusy(document.getElementById("scan_btn"), "扫描中…", async () => {
      try {
        const res = await api("POST", "/media/scan");
        const lbl = { json_created: "补建JSON", json_removed: "清理孤儿JSON", photos_added: "新入库照片",
                      photos_removed: "清理死链", photos_remapped: "重挂接", diapers_fixed: "尿布修正" };
        const parts = Object.entries(res).filter(([, n]) => n > 0).map(([k, n]) => `${lbl[k]} ${n}`);
        document.getElementById("scan_result").textContent = parts.length ? parts.join(" · ") : "一切正常，无需处理";
        toast("扫描完成");
      } catch (e) { toast(e.message); }
    });
    document.getElementById("src_rescan_btn").onclick = () => withBusy(document.getElementById("src_rescan_btn"), "导入中…", async () => {
      try {
        const res = await api("POST", "/event-source/scan");
        document.getElementById("src_rescan_result").textContent = "已在后台重新导入，稍候查看事件库即可";
        toast(res.msg || "已触发事件源重新导入");
      } catch (e) { toast(e.message); }
    });
    loadLargeMedia();
  }

  // ---------- 大文件清单（定点清理用） ----------
  function fmtSize(n) {
    n = +n || 0;
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)}${u[i]}`;
  }
  async function loadLargeMedia() {
    const box = document.getElementById("large_list");
    const sum = document.getElementById("st_summary");
    if (!box) return;
    try {
      const r = await api("GET", "/media/large?limit=20");
      sum.textContent = `共 ${r.total_count} 个媒体文件，合计 ${fmtSize(r.total_size)}；`
        + `下面列出体积最大的 ${r.items.length} 个。`;
      box.innerHTML = r.items.map((it) => {
        const f = encodeURIComponent(it.filename);
        const pic = it.kind === "video" ? `/media-poster?f=${f}${tokQ()}` : `/media-thumb?f=${f}${tokQ()}`;
        return `<div class="large-item">
          <img src="${pic}" alt="" loading="lazy" decoding="async" onerror="this.style.visibility='hidden'">
          <div class="large-meta">
            <div class="large-name">${escapeHtml(it.filename.split("/").pop())}</div>
            <div class="meta">${escapeHtml(it.folder || "未归类")} · ${it.kind === "video" ? "视频" : "图片"} · ${fmtSize(it.size)}</div>
          </div>
          ${it.photo_id
            ? `<button class="btn danger" style="width:auto;padding:6px 10px;" data-pid="${it.photo_id}">删除</button>`
            : `<span class="meta">未入库</span>`}
        </div>`;
      }).join("");
      box.querySelectorAll("button[data-pid]").forEach((b) => {
        b.onclick = async () => {
          if (!confirm("删除该媒体文件？原图仍在归档目录中保留一份。")) return;
          try { await api("DELETE", "/photos/" + b.dataset.pid); toast("已删除"); loadLargeMedia(); }
          catch (e) { toast(e.message); }
        };
      });
    } catch (e) {
      if (sum) sum.textContent = "";
      box.innerHTML = `<p class="meta">加载失败：${escapeHtml(e.message)}</p>`;
    }
  }

  // ---------- 删除 ----------
  window.del = async function (kind, id) {
    const msg = kind === "milestones"
      ? "删除该事件？其配图/视频会保留并转为「无事件」，仍在照片墙展示。"
      : "确定删除该记录？";
    if (!confirm(msg)) return;
    try { await api("DELETE", "/" + kind + "/" + id); toast("已删除"); route(); }
    catch (e) { toast(e.message); }
  };

  // ---------- 启动 ----------
  // 屏幕旋转/窗口变化时图表自适应
  window.addEventListener("resize", () => {
    document.querySelectorAll(".chart, .chart-sm").forEach((el) => {
      const c = window.echarts && echarts.getInstanceByDom(el);
      if (c) c.resize();
    });
  });
  document.getElementById("loginBtn").onclick = doLogin;
  document.getElementById("pwd").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });
  bootstrap();
})();
