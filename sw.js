// DJMix : l'appli s'ouvre même sans réseau (tunnel, parking, zone blanche).
// La page est toujours demandée au réseau d'abord (mises à jour), la copie gardée sert seulement en secours.
const C = 'djmix-app-v1';
const SHELL = ['./', 'manifest.webmanifest', 'icons/icon-180.png', 'icons/icon-192.png', 'icons/icon-512.png'];
self.addEventListener('install', e => { e.waitUntil(caches.open(C).then(c => c.addAll(SHELL)).catch(() => {})); self.skipWaiting(); });
self.addEventListener('activate', e => e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== C).map(k => caches.delete(k)))).then(() => self.clients.claim())));
self.addEventListener('fetch', e => {
  const r = e.request, u = new URL(r.url);
  if (r.method !== 'GET' || u.origin !== location.origin || u.pathname.endsWith('version.json') || u.pathname.endsWith('sw.js')) return;
  const page = r.mode === 'navigate' || u.pathname.endsWith('/') || u.pathname.endsWith('index.html');
  e.respondWith(page ? pageFirst(r) : caches.match(r, { ignoreSearch: true }).then(m => m || fetch(r).then(res => { if (res.ok) { const cp = res.clone(); caches.open(C).then(c => c.put(r, cp)); } return res; })));
});
async function pageFirst(r) {
  const c = await caches.open(C);
  const net = fetch(r.url, { cache: 'no-cache' }).then(res => { if (res.ok) c.put('./', res.clone()); return res; });
  try {
    // réseau trop lent (4G faible) : au bout de 6 s on ouvre la copie gardée, la nouvelle sera prise la fois suivante
    return await Promise.race([net, new Promise((_, ko) => setTimeout(() => ko(new Error('lent')), 6000))]);
  } catch (e) {
    const m = await c.match('./');
    if (m) return m;
    return net;
  }
}
