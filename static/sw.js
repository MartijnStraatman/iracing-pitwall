// teamdash's service worker: only for web push (the dashboard works without it). The hub sends
// {title, body, tag, url}, encrypted for this browser; a click opens the dashboard at url.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {body: e.data ? e.data.text() : ""}; }
  // Safari ends the subscription of a site that gets a push and shows nothing: always show one
  e.waitUntil(self.registration.showNotification(d.title || "teamdash", {
    body: d.body || "", tag: d.tag || undefined, renotify: !!d.tag,
    icon: "/icon-192.png", data: {url: d.url || "/"},
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "/", self.location.origin).href;
  e.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const c of list) {
      if (new URL(c.url).origin === self.location.origin && "focus" in c) {
        return c.focus().then(w => (w && "navigate" in w ? w.navigate(url) : w)).catch(() => undefined);   // focused is enough
      }
    }
    return self.clients.openWindow(url);
  }));
});
