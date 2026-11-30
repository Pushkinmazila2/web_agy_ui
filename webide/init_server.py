#!/usr/bin/env python3
"""
Lightweight initialization stub server for web_agy_ui.
Serves a progress page while entrypoint.sh prepares the container.
Zero external dependencies (uses standard library http.server).
"""
import http.server
import json
import os
import sys
from pathlib import Path

PORT = int(os.environ.get("PORT", 7681))
HOST = os.environ.get("HOST", "0.0.0.0")
STATUS_FILE = Path("/tmp/init_status.json")

HTML_TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Запуск agy webide...</title>
<link rel="icon" href="/favicon.ico">
<style>
  :root {
    --bg: #1e1e1e;
    --panel: #252526;
    --line: #333;
    --fg: #ccc;
    --dim: #888;
    --accent: #0e639c;
    --accent-hover: #1177bb;
    --success: #7ee787;
    --warn: #d29922;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 100vh;
    padding: 20px;
  }
  .card {
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 32px;
    width: 100%;
    max-width: 520px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45);
  }
  .header {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 24px;
  }
  .spinner {
    width: 28px;
    height: 28px;
    border: 3px solid rgba(255,255,255,0.15);
    border-top-color: var(--accent);
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
    flex-shrink: 0;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  h1 { font-size: 19px; font-weight: 600; color: #fff; }
  .subtitle { font-size: 13px; color: var(--dim); margin-top: 3px; }
  
  .progress-bar-wrap {
    background: #161b22;
    border: 1px solid var(--line);
    border-radius: 8px;
    height: 12px;
    overflow: hidden;
    margin-bottom: 12px;
    position: relative;
  }
  .progress-bar-fill {
    height: 100%;
    background: linear-gradient(90deg, var(--accent), #1f8ad2);
    width: 0%;
    transition: width 0.4s ease;
    border-radius: 6px;
  }
  .progress-info {
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    color: var(--dim);
    margin-bottom: 20px;
  }
  .current-step {
    color: #58a6ff;
    font-weight: 500;
  }
  .steps-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-bottom: 20px;
  }
  .step-item {
    display: flex;
    align-items: center;
    gap: 10px;
    font-size: 13px;
    padding: 8px 12px;
    border-radius: 6px;
    background: rgba(255,255,255,0.02);
    border: 1px solid transparent;
  }
  .step-item.active {
    background: rgba(14, 99, 156, 0.15);
    border-color: rgba(14, 99, 156, 0.4);
    color: #fff;
  }
  .step-item.done {
    color: var(--dim);
  }
  .step-icon {
    font-size: 14px;
    width: 18px;
    text-align: center;
  }
  .step-item.done .step-icon { color: var(--success); }
  .step-item.active .step-icon { color: #58a6ff; }
  .step-item.pending .step-icon { color: #555; }
  .log-box {
    font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
    font-size: 11px;
    background: #111;
    border: 1px solid var(--line);
    border-radius: 6px;
    padding: 8px 12px;
    color: #8b949e;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }
</style>
</head>
<body>
<div class="card">
  <div class="header">
    <div class="spinner"></div>
    <div>
      <h1>Подготовка контейнера</h1>
      <div class="subtitle">Пожалуйста, подождите, идёт запуск agy webide...</div>
    </div>
  </div>

  <div class="progress-bar-wrap">
    <div id="pbar" class="progress-bar-fill"></div>
  </div>

  <div class="progress-info">
    <span id="step-label" class="current-step">Инициализация...</span>
    <span id="pct-label">0%</span>
  </div>

  <div id="steps-box" class="steps-list"></div>

  <div id="log-text" class="log-box">Ожидание статуса запуска...</div>
</div>

<script>
let lastPercent = 0;
async function poll() {
  try {
    const res = await fetch('/init-status?t=' + Date.now());
    if (res.status === 404) {
      document.getElementById('step-label').textContent = 'Запуск завершён! Открываем webide...';
      document.getElementById('pbar').style.width = '100%';
      document.getElementById('pct-label').textContent = '100%';
      setTimeout(() => location.reload(), 1000);
      return;
    }
    if (res.ok) {
      const data = await res.json();
      if (data.ready) {
        document.getElementById('step-label').textContent = 'Готово! Перенаправление...';
        document.getElementById('pbar').style.width = '100%';
        document.getElementById('pct-label').textContent = '100%';
        setTimeout(() => location.reload(), 800);
        return;
      }

      const pct = Math.max(lastPercent, Math.min(100, data.percent || 0));
      lastPercent = pct;
      document.getElementById('pbar').style.width = pct + '%';
      document.getElementById('pct-label').textContent = pct + '%';

      if (data.label) document.getElementById('step-label').textContent = data.label;
      if (data.detail) document.getElementById('log-text').textContent = data.detail;

      if (Array.isArray(data.steps)) {
        const box = document.getElementById('steps-box');
        box.innerHTML = '';
        data.steps.forEach(s => {
          const row = document.createElement('div');
          row.className = 'step-item ' + (s.done ? 'done' : (s.active ? 'active' : 'pending'));
          const icon = document.createElement('span');
          icon.className = 'step-icon';
          icon.textContent = s.done ? '✓' : (s.active ? '⏳' : '○');
          const title = document.createElement('span');
          title.textContent = s.title;
          row.append(icon, title);
          box.append(row);
        });
      }
    }
  } catch (err) {
    setTimeout(() => location.reload(), 1500);
    return;
  }
  setTimeout(poll, 750);
}
poll();
</script>
</body>
</html>
"""

class StubHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/init-status"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if STATUS_FILE.is_file():
                try:
                    data = STATUS_FILE.read_text(encoding="utf-8")
                    self.wfile.write(data.encode("utf-8"))
                    return
                except Exception:
                    pass
            self.wfile.write(b'{"percent": 5, "label": "\xd0\x97\xd0\xb0\xd0\xbf\xd1\x83\xd1\x81\xd0\xba...", "detail": "\xd0\x98\xd0\xbd\xd0\xb8\xd1\x86\xd0\xb8\xd0\xb0\xd0\xbb\xd0\xb8\xd0\xb7\xd0\xb0\xd1\x86\xd0\xb8\xd1\x8f..."}')
            return

        if self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        body = HTML_TEMPLATE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass

def run():
    server = http.server.ThreadingHTTPServer((HOST, PORT), StubHandler)
    server.serve_forever()

if __name__ == "__main__":
    try:
        run()
    except Exception:
        pass
