// Service Worker for web_agy_ui notifications and actions
self.addEventListener('install', event => {
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const action = event.action;
  const data = event.notification.data || {};
  const projectId = data.projectId;
  const targetUrl = data.url || '/';

  const sendKey = (key) => {
    if (!projectId) return Promise.resolve();
    return fetch('/api/agent/key', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project: projectId, key: key })
    }).catch(err => console.error('[SW] sendKey error:', err));
  };

  const sendText = (text) => {
    if (!projectId) return Promise.resolve();
    return fetch('/api/agent/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project: projectId, text: text, enter: true })
    }).catch(err => console.error('[SW] sendText error:', err));
  };

  let actionPromise = Promise.resolve();
  if (action === 'allow' || action === 'yes') {
    // Send Enter (default positive confirmation for agy prompts)
    actionPromise = sendKey('enter');
  } else if (action === 'deny' || action === 'no') {
    // Send 'n' to decline
    actionPromise = sendText('n');
  }

  const focusPromise = self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clients => {
    for (const client of clients) {
      if ('focus' in client) {
        if (action) {
          client.postMessage({ type: 'notification-action', action, projectId });
        }
        return client.focus();
      }
    }
    if (self.clients.openWindow) {
      return self.clients.openWindow(targetUrl);
    }
  });

  event.waitUntil(Promise.all([actionPromise, focusPromise]));
});
