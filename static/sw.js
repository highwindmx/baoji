// 宝记 Service Worker：缓存外壳与静态资源，弱网/离线可看已加载页面；接口永远走网络。
const CACHE = "baoji-shell-v3";   // 改前端版本时同步改这里，activate 会自动清掉旧缓存
const SHELL = [
  "/static/style.css",
  "/static/app.js",
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/manifest.json",
  "/favicon.ico",
];

self.addEventListener("install", (e) => {
  e.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(SHELL).catch(() => {})).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;     // 跨域不处理
  if (url.pathname.startsWith("/api") || url.pathname.startsWith("/media")) return;  // 接口/媒体走网络
  if (e.request.method !== "GET") return;

  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    if (e.request.mode === "navigate") {
      try {
        const res = await fetch(e.request);
        cache.put("/", res.clone());
        return res;
      } catch (err) {
        return (await cache.match("/")) || new Response("离线，且本地无缓存", { status: 503 });
      }
    }
    const cached = await cache.match(e.request);
    const networked = fetch(e.request)
      .then((res) => { if (res && res.ok) cache.put(e.request, res.clone()); return res; })
      .catch(() => cached);
    return cached || networked;
  })());
});
