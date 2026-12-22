{% load static %}
const CACHE = 'moneymanager-shell-v1';
const SHELL = new URL('{% url "pwa_offline" %}', self.location.origin).href;
const ASSETS = new Map([
    [SHELL, 'text/html'],
    [new URL('{% static "pwa/offline.css" %}', self.location.origin).href, 'text/css'],
    [new URL('{% static "pwa/icon-192.png" %}', self.location.origin).href, 'image/png'],
]);

self.addEventListener('install', event => {
    event.waitUntil((async () => {
        const assets = await Promise.all([...ASSETS].map(async ([url, type]) => {
            const response = await fetch(url, {credentials: 'omit', redirect: 'error', cache: 'reload'});
            if (!response.ok || !response.headers.get('Content-Type')?.startsWith(type)) {
                throw new Error('离线壳资源未就绪');
            }
            return [url, response];
        }));
        const cache = await caches.open(CACHE);
        await Promise.all(assets.map(([url, response]) => cache.put(url, response)));
        await self.skipWaiting();
    })());
});

self.addEventListener('activate', event => {
    event.waitUntil((async () => {
        const names = await caches.keys();
        await Promise.all(names.filter(name => name.startsWith('moneymanager-shell-') && name !== CACHE)
            .map(name => caches.delete(name)));
        await self.clients.claim();
    })());
});

self.addEventListener('fetch', event => {
    const request = event.request;
    if (new URL(request.url).origin !== self.location.origin) return;
    if (request.mode === 'navigate') {
        // Network only for application HTML. The fallback is a fixed public page with no session context.
        event.respondWith((async () => {
            try {
                return await fetch(request, {cache: 'no-store'});
            } catch (_) {
                const cached = await (await caches.open(CACHE)).match(SHELL);
                return new Response(cached ? cached.body : '当前离线，数据将在联网后更新', {
                    status: 503, headers: {'Content-Type': cached ? 'text/html; charset=utf-8' : 'text/plain; charset=utf-8',
                                           'Cache-Control': 'no-store'},
                });
            }
        })());
    } else if (request.method === 'GET' && ASSETS.has(request.url)) {
        event.respondWith((async () => (await (await caches.open(CACHE)).match(request.url)) || fetch(request))());
    }
    // API requests and other subresources bypass Cache Storage. No offline write queue.
});
