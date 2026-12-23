/* Minimal service worker: makes the app installable and shows a friendly
 * page when navigating while offline. Everything else goes to the network —
 * chat is live data, caching it would only serve stale rooms. */
self.addEventListener('install', function () { self.skipWaiting(); });
self.addEventListener('activate', function (e) { e.waitUntil(self.clients.claim()); });

self.addEventListener('fetch', function (e) {
    if (e.request.mode !== 'navigate') return;  // pass through
    e.respondWith(fetch(e.request).catch(function () {
        return new Response(
            '<!doctype html><html lang="ro"><meta charset="utf-8">' +
            '<meta name="viewport" content="width=device-width, initial-scale=1">' +
            '<title>Ești offline</title><style>body{font-family:system-ui;display:grid;place-content:center;justify-items:start;' +
            'min-height:100vh;margin:0;padding:24px;box-sizing:border-box;background:#2a1724;color:#f6ecf1}' +
            'h1{font-size:2.2rem;margin:0}p{margin:.6rem 0 1.4rem}button{min-height:48px;padding:0 24px;border:0;border-radius:10px;' +
            'background:#ffd23f;color:#2a1724;font:700 1rem system-ui}</style>' +
            '<h1>S-a luat curentul.</h1><p>Nu ai conexiune la internet.</p><form><button>Reîncearcă</button></form></html>',
            { headers: { 'Content-Type': 'text/html; charset=utf-8' } }
        );
    }));
});
