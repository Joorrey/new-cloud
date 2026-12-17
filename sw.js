/* 网络优先、离线兜底 */
const C='jiumen-cloud-v22-fundrefresh';
const CORE=['./','./index.html','./ext.html','./manifest.webmanifest','./data/bundle.json','./data/ext_market.json'];
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(CORE).catch(()=>{})));});
self.addEventListener('activate',e=>{e.waitUntil(caches.keys().then(ks=>Promise.all(ks.filter(k=>k!==C).map(k=>caches.delete(k)))).then(()=>self.clients.claim()));});
self.addEventListener('fetch',e=>{
  if(e.request.method!=='GET'||new URL(e.request.url).origin!==location.origin)return;
  e.respondWith(fetch(e.request).then(r=>{
    const cp=r.clone(); caches.open(C).then(c=>c.put(e.request,cp)).catch(()=>{}); return r;
  }).catch(()=>caches.match(e.request).then(r=>r||caches.match('./index.html'))));
});
