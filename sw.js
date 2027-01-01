var C = 'tadbira-v59';
var ASSETS = ['./', './index.html', './manifest.webmanifest', './icon.svg', './splash.jpg', './icon-192.png', './icon-512.png'];
self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(C).then(function (c) { return c.addAll(ASSETS); }).then(function () { return self.skipWaiting(); }));
});
self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (ks) {
    return Promise.all(ks.filter(function (k) { return k !== C; }).map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;
  /* never touch cross-origin API calls: prices must always come from the network */
  if (req.url.indexOf(self.location.origin) !== 0) return;
  if (req.mode === 'navigate') {
    var isDad = req.url.indexOf('dad.html') !== -1;
    var shell = isDad ? './dad.html' : './index.html';
    e.respondWith(fetch(req).then(function (r) {
      var cp = r.clone();
      caches.open(C).then(function (c) { c.put(shell, cp); });
      return r;
    }).catch(function () { return caches.match(shell); }));
    return;
  }
  if (req.url.indexOf('/data/') !== -1) {
    e.respondWith(fetch(req).then(function (r) {
      var cp = r.clone();
      caches.open(C).then(function (c) { c.put(req, cp); });
      return r;
    }).catch(function () { return caches.match(req); }));
    return;
  }
  e.respondWith(caches.match(req).then(function (r) {
    return r || fetch(req).then(function (resp) {
      var cp = resp.clone();
      caches.open(C).then(function (c) { c.put(req, cp); });
      return resp;
    });
  }));
});
