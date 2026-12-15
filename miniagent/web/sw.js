/* The installed app's shell, cached so the icon opens instantly and still
   shows the composer when the server is not running.

   Only these files are intercepted. Everything else — /events (SSE), /turn,
   /upload, /transcript, /history, /status, /image/<id>, /file/<id> — goes to
   the network
   untouched: a cached answer there is a wrong answer, and an EventSource that
   a worker answers from disk never reconnects to the conversation. */

const CACHE = "miniagent-shell-v33";
const SHELL = [
  "/",
  // "/view/<id>" is templated per document, so it is never precached; the
  // page itself is listed here so an installed app can fall back to it.
  "/view.html",
  "/app.js",
  "/markdown.js",
  "/view.js",
  "/docview.js",
  "/chatlist.js",
  "/manifest.webmanifest",
  "/icons/icon-192.png",
  "/icons/icon-512.png",
  "/apple-touch-icon.png",
  "/favicon.ico",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  // Share target: the OS posts a shared image (e.g. a screenshot) to the
  // installed app at /?share=1. Read the form, stash the file in a cache the
  // page reads on load, then redirect to a clean URL.
  if (request.method === "POST" && new URL(request.url).searchParams.get("share") === "1") {
    event.respondWith((async () => {
      try {
        const form = await request.formData();
        const file = form.get("file");
        if (file instanceof File) {
          const cache = await caches.open("miniagent-shared");
          await cache.put("/__shared_file", new Response(file));
        }
      } catch (err) {
        // A malformed share is dropped silently.
      }
      return Response.redirect("/?shared=1", 303);
    })());
    return;
  }
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (!SHELL.includes(url.pathname)) return;

  // Network first: editing index.html or app.js shows up on the next reload,
  // and the cache is only the fallback for when the server is unreachable.
  event.respondWith(
    fetch(request)
      .then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches
            .open(CACHE)
            .then((cache) => cache.put(request, copy))
            .catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(request).then((hit) => hit || Response.error()))
  );
});
