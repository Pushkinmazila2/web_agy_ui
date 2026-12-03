#!/usr/bin/env python3
"""webide: минимальная веб-IDE для agy. Запускается ВНУТРИ контейнера с agy.

Дерево файлов + поиск + Monaco-редактор + терминал с agy (pty, сессии
переживают перезагрузку страницы). Зависимость одна: aiohttp.
"""
import asyncio
import base64
import fcntl
import hmac
import json
import os
import pty
import re
import secrets
import shutil
import signal
import struct
import sys
import termios
import time
import mimetypes
import sqlite3
import tarfile
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

try:  # виртуальный терминал для «снимков экрана» (Telegram / API); без него режем ANSI регуляркой
    import pyte
except ImportError:
    pyte = None

BASE = Path(__file__).resolve().parent
WORKSPACE = Path(os.environ.get("WORKSPACE", "/workspace")).resolve()
PROJECTS_FILE = Path(os.environ.get("PROJECTS_FILE", BASE / "projects.json"))
import shlex

def get_secret(name: str, default: str = "") -> str:
    secret_path = f"/run/secrets/{name}"
    if os.path.exists(secret_path):
        with open(secret_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    return os.environ.get(name.upper(), default)
    
# {AGY_FLAGS} заменяется флагами проекта из окна «Настройки агента». agy-run умеет «продолжить диалог» (-c).
DEFAULT_CMD = os.environ.get("AGY_CMD", f"bash {shlex.quote(str(Path(__file__).resolve().parent / 'agy-run'))} {{AGY_FLAGS}}; exec bash -l")
SETTINGS_PATH = Path(os.environ.get("AGY_SETTINGS", Path.home() / ".gemini" / "antigravity-cli" / "settings.json"))
STATE_PATH = Path(os.environ.get("WEBIDE_STATE", Path(__file__).resolve().parent / "webide-state.json"))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))
AUTH_USER = os.environ.get("AUTH_USER", "agy")
AUTH_PASS = get_secret("auth_pass")
GENERATED_PASS = not AUTH_PASS
if GENERATED_PASS:
    AUTH_PASS = secrets.token_urlsafe(12)

VENDOR = Path(os.environ.get("VENDOR_DIR", BASE / "vendor"))
MAX_FILE = 5 * 1024 * 1024
SCROLLBACK = 256 * 1024
SEARCH_LIMIT = 500
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", "dist", "build"}

sessions = {}  # project id -> Session


# ───────────────────────── проекты ─────────────────────────

def load_projects():
    items = {}
    if WORKSPACE.is_dir():
        for p in sorted(WORKSPACE.iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                items[p.name] = {"id": p.name, "name": p.name, "path": str(p), "cmd": DEFAULT_CMD}
    try:
        cfg = json.loads(PROJECTS_FILE.read_text())
    except FileNotFoundError:
        cfg = []
    except ValueError as e:
        print(f"[webide] projects.json: {e}", flush=True)
        cfg = []
    for c in cfg:
        try:
            path = Path(c["path"])
            if not path.is_absolute():
                path = WORKSPACE / path
            pid = str(c.get("id") or c.get("name") or path.name)
            items[pid] = {
                "id": pid,
                "name": c.get("name", pid),
                "path": str(path),
                "cmd": c.get("cmd", DEFAULT_CMD),
            }
        except (KeyError, TypeError):
            print(f"[webide] пропущен некорректный пресет: {c!r}", flush=True)
    if WORKSPACE.is_dir():
        items.setdefault("_root", {"id": "_root", "name": "(весь workspace)", "path": str(WORKSPACE), "cmd": DEFAULT_CMD})
    return [p for p in items.values() if Path(p["path"]).is_dir()]


def get_project(pid):
    for p in load_projects():
        if p["id"] == pid:
            return p
    raise web.HTTPNotFound(text="unknown project")


def resolve(proj, rel):
    root = Path(proj["path"]).resolve()
    p = (root / (rel or "").lstrip("/")).resolve()
    if p != root and root not in p.parents:
        raise web.HTTPForbidden(text="path outside project")
    return root, p


def mtime_of(p):
    return p.stat().st_mtime_ns // 1000


# ───────────────────────── авторизация ─────────────────────────

@web.middleware
async def guard(request, handler):
    ok = False
    h = request.headers.get("Authorization", "")
    if h.startswith("Basic "):
        try:
            u, _, p = base64.b64decode(h[6:]).decode().partition(":")
            ok = hmac.compare_digest(u.encode(), AUTH_USER.encode()) & hmac.compare_digest(p.encode(), AUTH_PASS.encode())
        except Exception:
            ok = False
    if not ok:
        raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="agy webide"'})
    origin = request.headers.get("Origin")
    if origin and (request.method != "GET" or request.path.startswith("/ws/")):
        if urlsplit(origin).netloc != request.headers.get("Host"):
            raise web.HTTPForbidden(text="bad origin")
    return await handler(request)


# ───────────────────────── файлы ─────────────────────────

async def api_projects(request):
    return web.json_response([{"id": p["id"], "name": p["name"], "path": p["path"]} for p in load_projects()])


async def api_tree(request):
    proj = get_project(request.query.get("project"))
    _, d = resolve(proj, request.query.get("path", ""))
    if not d.is_dir():
        raise web.HTTPNotFound(text="not a directory")
    out = []
    with os.scandir(d) as it:
        for e in it:
            if e.name == ".git":
                continue
            out.append({"name": e.name, "dir": e.is_dir()})
    out.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    return web.json_response(out)


async def api_file_get(request):
    proj = get_project(request.query.get("project"))
    _, p = resolve(proj, request.query.get("path", ""))
    if not p.is_file():
        raise web.HTTPNotFound(text="file not found")
    size = p.stat().st_size
    if size > MAX_FILE:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_FILE, actual_size=size, text="файл больше 5 МБ")
    data = p.read_bytes()
    if b"\0" in data[:8192]:
        raise web.HTTPUnsupportedMediaType(text="бинарный файл")
    return web.json_response({"content": data.decode("utf-8", "replace"), "mtime": mtime_of(p)})


async def api_file_put(request):
    body = await request.json()
    proj = get_project(body.get("project"))
    _, p = resolve(proj, body.get("path", ""))
    if p.exists():
        if not p.is_file():
            raise web.HTTPBadRequest(text="not a file")
        if not body.get("force") and body.get("mtime") != mtime_of(p):
            return web.json_response({"error": "changed"}, status=409)
    elif not p.parent.is_dir():
        raise web.HTTPBadRequest(text="parent directory missing")
    p.write_bytes(body.get("content", "").encode("utf-8"))
    return web.json_response({"mtime": mtime_of(p)})


async def api_file_raw(request):
    proj = get_project(request.query.get("project"))
    _, p = resolve(proj, request.query.get("path", ""))
    if not p.is_file():
        raise web.HTTPNotFound(text="file not found")
    content_type, _ = mimetypes.guess_type(str(p))
    content_type = content_type or "application/octet-stream"
    return web.FileResponse(p, headers={"Content-Type": content_type, "Cache-Control": "no-cache"})


async def api_stat(request):
    proj = get_project(request.query.get("project"))
    out = {}
    for rel in request.query.getall("path", []):
        try:
            _, p = resolve(proj, rel)
            out[rel] = mtime_of(p) if p.is_file() else None
        except (web.HTTPException, OSError):
            out[rel] = None
    return web.json_response(out)


# ───────────────────────── поиск ─────────────────────────

def do_search(root, q, regex, case):
    try:
        rx = re.compile(q if regex else re.escape(q), 0 if case else re.I)
    except re.error as e:
        return {"error": str(e)}
    ql = q.lower()
    files, matches = [], []
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in sorted(fns):
            fp = os.path.join(dp, fn)
            rel = os.path.relpath(fp, root)
            if ql in fn.lower() and len(files) < 50:
                files.append(rel)
            try:
                if os.path.islink(fp) or os.path.getsize(fp) > 1_000_000:
                    continue
                with open(fp, "rb") as fh:
                    data = fh.read()
            except OSError:
                continue
            if b"\0" in data[:4096]:
                continue
            for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                if rx.search(line):
                    matches.append({"path": rel, "line": i, "text": line.strip()[:300]})
                    if len(matches) >= SEARCH_LIMIT:
                        return {"files": files, "matches": matches, "truncated": True}
    return {"files": files, "matches": matches, "truncated": False}


async def api_search(request):
    proj = get_project(request.query.get("project"))
    root, _ = resolve(proj, "")
    q = request.query.get("q", "")
    if len(q) < 2:
        return web.json_response({"files": [], "matches": [], "truncated": False})
    res = await asyncio.get_running_loop().run_in_executor(
        None, do_search, root, q, request.query.get("regex") == "1", request.query.get("case") == "1"
    )
    return web.json_response(res)


def do_replace(root, q, rep, regex, case):
    try:
        python_rep = rep
        if regex:
            python_rep = re.sub(r'(?<!\$)\$(\d+)', r'\\\1', rep).replace('$$', '$')
            rx = re.compile(q, 0 if case else re.I)
        else:
            rx = re.compile(re.escape(q), 0 if case else re.I)
    except re.error as e:
        return {"error": str(e)}

    total_replacements = 0
    modified_files = []

    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in SKIP_DIRS)
        for fn in sorted(fns):
            fp = os.path.join(dp, fn)
            try:
                if os.path.islink(fp) or os.path.getsize(fp) > 1_000_000:
                    continue
                with open(fp, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if b"\0" in raw[:4096]:
                continue
            text = raw.decode("utf-8", "replace")
            new_text, n = rx.subn(python_rep if regex else lambda m: rep, text)
            if n > 0:
                try:
                    with open(fp, "wb") as fh:
                        fh.write(new_text.encode("utf-8"))
                    total_replacements += n
                    modified_files.append(os.path.relpath(fp, root))
                except OSError:
                    pass
    return {"count": total_replacements, "replacements": total_replacements, "files": len(modified_files), "files_changed": len(modified_files), "modified": modified_files}


async def api_search_replace(request):
    body = await request.json()
    proj = get_project(body.get("project"))
    root, _ = resolve(proj, "")
    q = body.get("q", "")
    rep = body.get("replace", "")
    if not q:
        return web.json_response({"error": "Empty search query"}, status=400)
    res = await asyncio.get_running_loop().run_in_executor(
        None, do_replace, root, q, rep, bool(body.get("regex")), bool(body.get("case"))
    )
    if "error" in res:
        return web.json_response(res, status=400)
    return web.json_response(res)


# ───────────────────────── SQLite базы данных ─────────────────────────

def _sqlite_connect(p):
    path_url = urllib.request.pathname2url(str(p.resolve()))
    return sqlite3.connect(f"file:{path_url}?mode=ro", uri=True, timeout=5)


def do_db_schema(p):
    conn = _sqlite_connect(p)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        cur.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY type, name")
        tables = []
        for row in cur.fetchall():
            t_type, t_name, t_sql = row["type"], row["name"], row["sql"] or ""
            cur.execute(f'PRAGMA table_info("{t_name}")')
            cols = [{"cid": c["cid"], "name": c["name"], "type": c["type"], "notnull": c["notnull"], "pk": c["pk"]} for c in cur.fetchall()]
            count = 0
            try:
                cur.execute(f'SELECT count(*) as cnt FROM "{t_name}"')
                count = cur.fetchone()["cnt"]
            except Exception:
                pass
            tables.append({
                "type": t_type,
                "name": t_name,
                "sql": t_sql,
                "columns": cols,
                "count": count
            })
        return {"tables": tables, "size": p.stat().st_size}
    finally:
        conn.close()


async def api_db_schema(request):
    proj = get_project(request.query.get("project"))
    _, p = resolve(proj, request.query.get("path", ""))
    if not p.is_file():
        raise web.HTTPNotFound(text="file not found")
    try:
        res = await asyncio.get_running_loop().run_in_executor(None, do_db_schema, p)
        return web.json_response(res)
    except sqlite3.DatabaseError as e:
        return web.json_response({"error": f"Ошибка базы данных: {e}"}, status=400)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


def do_db_query(p, table, custom_query, limit, offset, sort, direction):
    conn = _sqlite_connect(p)
    cur = conn.cursor()
    t0 = time.monotonic()
    try:
        if custom_query:
            sql = custom_query.strip()
            cur.execute(sql)
            cols = [desc[0] for desc in cur.description] if cur.description else []
            rows = cur.fetchmany(limit)
            rows_list = [[col if col is not None else None for col in r] for r in rows]
            elapsed = round((time.monotonic() - t0) * 1000, 2)
            return {"columns": cols, "rows": rows_list, "elapsed_ms": elapsed, "has_more": len(rows) == limit}
        elif table:
            order_clause = f' ORDER BY "{sort}" {direction}' if sort else ""
            sql = f'SELECT * FROM "{table}"{order_clause} LIMIT ? OFFSET ?'
            cur.execute(sql, (limit, offset))
            cols = [desc[0] for desc in cur.description] if cur.description else []
            rows = cur.fetchall()
            rows_list = [[col if col is not None else None for col in r] for r in rows]
            total = 0
            try:
                cur.execute(f'SELECT count(*) FROM "{table}"')
                total = cur.fetchone()[0]
            except Exception:
                total = len(rows_list)
            elapsed = round((time.monotonic() - t0) * 1000, 2)
            return {"columns": cols, "rows": rows_list, "total": total, "elapsed_ms": elapsed, "limit": limit, "offset": offset}
        else:
            return {"error": "Missing table or query"}
    finally:
        conn.close()


async def api_db_query(request):
    body = await request.json()
    proj = get_project(body.get("project"))
    _, p = resolve(proj, body.get("path", ""))
    if not p.is_file():
        raise web.HTTPNotFound(text="file not found")
    table = body.get("table")
    custom_query = body.get("query")
    limit = max(1, min(int(body.get("limit", 50)), 500))
    offset = max(0, int(body.get("offset", 0)))
    sort = body.get("sort")
    direction = "DESC" if str(body.get("dir", "")).upper() == "DESC" else "ASC"
    try:
        res = await asyncio.get_running_loop().run_in_executor(
            None, do_db_query, p, table, custom_query, limit, offset, sort, direction
        )
        return web.json_response(res)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)


# ───────────────────────── терминал ─────────────────────────

def _reap(pid):
    for _ in range(30):
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
        except ChildProcessError:
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        os.waitpid(pid, 0)
    except ChildProcessError:
        pass


class Session:
    """Процесс в pty. Живёт независимо от браузера: можно закрыть вкладку и вернуться."""

    def __init__(self, key, cwd, cmd, cols, rows, extra_env=None):
        self.key = key
        self.clients = set()  # asyncio.Queue подключённых браузеров
        self.buf = bytearray()
        self.out = bytearray()
        self.alive = True
        self.done = asyncio.Event()
        self.cols, self.rows = cols, rows
        self.last_out = time.monotonic()
        self.screen = self.stream = None
        if pyte:
            self.screen = pyte.Screen(cols, rows)
            self.stream = pyte.ByteStream(self.screen)
        env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", **(extra_env or {}))
        shell = shutil.which("bash") or "/bin/sh"
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.chdir(cwd)
                os.execvpe(shell, [shell, "-ic", cmd], env)
            except BaseException:
                pass
            os._exit(127)
        os.set_blocking(self.fd, False)
        self.resize(cols, rows)
        asyncio.get_running_loop().add_reader(self.fd, self._read)

    def _read(self):
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._close()
            return
        self.buf += data
        self.last_out = time.monotonic()
        if self.stream:
            try:
                self.stream.feed(data)
            except Exception:
                pass
        if len(self.buf) > SCROLLBACK:
            del self.buf[: len(self.buf) - SCROLLBACK]
        for q in self.clients:
            q.put_nowait(data)

    def write(self, data):
        if self.alive:
            self.out += data
            self._flush()

    def _flush(self):
        if not self.alive:
            return
        loop = asyncio.get_running_loop()
        while self.out:
            try:
                n = os.write(self.fd, self.out)
            except BlockingIOError:
                loop.add_writer(self.fd, self._flush)
                return
            except OSError:
                self.out.clear()
                break
            del self.out[:n]
        try:
            loop.remove_writer(self.fd)
        except Exception:
            pass

    def resize(self, cols, rows):
        if self.alive and cols > 0 and rows > 0:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            if self.screen and (cols, rows) != (self.cols, self.rows):
                self.screen.resize(rows, cols)
            self.cols, self.rows = cols, rows

    def _close(self):
        if not self.alive:
            return
        self.alive = False
        loop = asyncio.get_running_loop()
        for fn in (loop.remove_reader, loop.remove_writer):
            try:
                fn(self.fd)
            except Exception:
                pass
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.killpg(self.pid, signal.SIGHUP)
        except OSError:
            pass
        loop.run_in_executor(None, _reap, self.pid)
        if sessions.get(self.key) is self:
            del sessions[self.key]
        for q in self.clients:
            q.put_nowait(None)
        self.done.set()

    async def kill(self):
        try:
            os.killpg(self.pid, signal.SIGHUP)
        except OSError:
            pass
        try:
            await asyncio.wait_for(self.done.wait(), 3)
        except asyncio.TimeoutError:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except OSError:
                pass
            self._close()


def _int(v, default):
    try:
        return max(1, min(int(v), 1000))
    except (TypeError, ValueError):
        return default


def ensure_session(proj, cols=120, rows=40, cont=False):
    """Возвращает живую сессию проекта, при необходимости запускает (cmd пресета, cwd = папка проекта).
    cont=True: agy-run сначала попробует продолжить последний диалог (-c)."""
    s = sessions.get(proj["id"])
    if not s or not s.alive:
        s = Session(proj["id"], proj["path"], build_cmd(proj), cols, rows, {"AGY_CONTINUE": "1"} if cont else None)
        sessions[proj["id"]] = s
    return s


# ───────────────────────── настройки агента ─────────────────────────
# Схема взята из документации agy (settings.json). Значения по умолчанию agy в файл не пишет, мы тоже.

_SEL = lambda key, label, opts, default, group, help="": dict(key=key, label=label, type="select", options=opts, default=default, group=group, help=help)
_BOOL = lambda key, label, default, group, help="": dict(key=key, label=label, type="bool", default=default, group=group, help=help)
SCHEMA = [
    _SEL("agentMode", "Режим агента", ["default", "auto", "accept-edits", "plan"], "default", "Поведение", "auto недоступен для business/enterprise-аккаунтов"),
    _SEL("toolPermission", "Подтверждение инструментов", ["request-review", "proceed-in-sandbox", "strict", "always-proceed"], "request-review", "Поведение"),
    _SEL("artifactReviewPolicy", "Ревью артефактов", ["asks-for-review", "agent-decides", "always-proceed"], "asks-for-review", "Поведение"),
    _BOOL("enableTerminalSandbox", "Песочница терминала", False, "Поведение"),
    _BOOL("allowNonWorkspaceAccess", "Доступ вне рабочей папки", False, "Поведение"),
    dict(key="model", label="Модель", type="text", default="", group="Поведение", help="название как в /model; пусто = по умолчанию"),
    dict(key="modelProvider", label="Провайдер модели", type="text", default="", group="Поведение", help='"gemini" = напрямую через GEMINI_API_KEY'),
    _SEL("queuedMessages", "Сообщения во время работы", ["queue", "send-immediately"], "queue", "Поведение"),
    dict(key="trustedWorkspaces", label="Доверенные папки", type="lines", default=None, group="Поведение", help="по одной в строке"),
    _SEL("colorScheme", "Цветовая схема", ["terminal", "light", "solarized light", "colorblind-friendly light", "dark", "solarized dark", "colorblind-friendly dark", "tokyo night"], "terminal", "Интерфейс"),
    _SEL("verbosity", "Подробность вывода", ["high", "medium", "low"], "medium", "Интерфейс"),
    _SEL("runningLightSpeed", "Анимация «работает»", ["fast", "medium", "slow", "off"], "medium", "Интерфейс"),
    _SEL("altScreenMode", "Alt-screen", ["default", "always", "never"], "default", "Интерфейс", "never = история остаётся в буфере терминала"),
    _SEL("pickerGrouping", "Группировка в пикерах", ["none", "grouped"], "none", "Интерфейс"),
    _BOOL("hideActiveItems", "Скрывать активные элементы", False, "Интерфейс"),
    _BOOL("copyOnSelect", "Копировать при выделении", True, "Интерфейс"),
    _BOOL("useTerminalCursor", "Курсор терминала", False, "Интерфейс"),
    _BOOL("clearScrollbackOnResize", "Очищать историю при смене размера", True, "Интерфейс"),
    _BOOL("showTips", "Подсказки", True, "Интерфейс"),
    _BOOL("showFeedbackSurvey", "Опрос об отзывах", True, "Интерфейс"),
    _BOOL("notifications", "Уведомления", False, "Интерфейс"),
    dict(key="editor", label="Редактор", type="text", default="auto", group="Ввод", help="auto, vim, emacs или своя команда"),
    _SEL("editorMode", "Режим ввода", ["default", "vim"], "default", "Ввод"),
    _BOOL("vimInsertFirst", "Vim: начинать в insert", False, "Ввод"),
    dict(key="historySize", label="Размер истории ввода", type="int", default=2000, group="Ввод", help="-1 = хранить всё, 0 = очищать"),
    _BOOL("disableSlashCommands", "Отключить слэш-команды", False, "Ввод"),
    _BOOL("useG1Credits", "Использовать G1-кредиты", False, "Прочее"),
] + [dict(key=k, label=k, type="json", default=None, group="Расширенные (JSON-объекты)", help=h)
     for k, h in [("permissions", '{"allow": [], "ask": [], "deny": []}'), ("statusLine", "command, type, enabled, padding, stack_with_default"),
                  ("title", "command, type, enabled"), ("sandboxProxy", "http: address, certFile, учётные данные"),
                  ("customModelsConfig", ""), ("gcp", "project, location")]]
SCHEMA_BY_KEY = {f["key"]: f for f in SCHEMA}
MODES = ["", "accept-edits", "auto", "plan"]


def read_settings():
    """(dict, exists, error)"""
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, False, None
    except (ValueError, OSError) as e:
        return {}, True, str(e)
    if not isinstance(data, dict):
        return {}, True, "в файле не JSON-объект"
    return data, True, None


def coerce(f, v):
    t = f["type"]
    if v is None or v == "":
        return None
    if t == "select":
        if v not in f["options"]:
            raise ValueError(f"{f['key']}: недопустимое значение {v!r}")
        return v
    if t == "bool":
        if not isinstance(v, bool):
            raise ValueError(f"{f['key']}: ожидается true/false")
        return v
    if t == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"{f['key']}: ожидается целое число")
        return v
    if t == "text":
        if not isinstance(v, str) or "\n" in v or len(v) > 500:
            raise ValueError(f"{f['key']}: ожидается строка в одну строку")
        return v.strip()
    if t == "lines":
        if not isinstance(v, list) or not all(isinstance(x, str) and "\n" not in x for x in v):
            raise ValueError(f"{f['key']}: ожидается список строк")
        return [x.strip() for x in v if x.strip()] or None
    if t == "json":
        if not isinstance(v, dict):
            raise ValueError(f"{f['key']}: ожидается JSON-объект")
        return v or None
    raise ValueError("неизвестный тип")


def write_settings(cfg):
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    if SETTINGS_PATH.exists():
        shutil.copy2(SETTINGS_PATH, SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".webide-bak"))
    tmp = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, SETTINGS_PATH)


def load_state():
    try:
        d = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def project_flags(pid):
    return load_state().get("flags", {}).get(pid, {})


def flag_args(fl):
    a = []
    if fl.get("model"):
        a += ["--model", fl["model"]]
    if fl.get("mode"):
        a += ["--mode", fl["mode"]]
    if fl.get("effort"):
        a += ["--effort", fl["effort"]]
    if fl.get("sandbox"):
        a.append("--sandbox")
    if fl.get("skip"):
        a.append("--dangerously-skip-permissions")
    for d in fl.get("addDirs", []):
        a += ["--add-dir", d]
    if fl.get("extra"):
        a += shlex.split(fl["extra"])
    return a


def build_cmd(proj):
    """Шаблон cmd проекта + флаги проекта вместо {AGY_FLAGS}."""
    tpl = proj["cmd"]
    if "{AGY_FLAGS}" not in tpl:
        return tpl
    try:
        args = flag_args(project_flags(proj["id"]))
    except ValueError:
        args = []
    return tpl.replace("{AGY_FLAGS}", " ".join(shlex.quote(x) for x in args))


# ───────────────────────── лимиты (5 часов / неделя; Claude+GPT и Gemini) ─────────────────────────
# Официального API у agy нет, единственный поддерживаемый источник это команда /usage (/quota) в его TUI.
# Поэтому в фоне запускаем отдельный экземпляр agy, вводим /usage, читаем экран (pyte) и разбираем текст.
# Формат вывода в документации не описан, поэтому парсер терпимый, а сырой вывод всегда доступен в UI.

LIMITS_ON = os.environ.get("LIMITS_ENABLED", "1") != "0"
LIMITS_TTL = float(os.environ.get("LIMITS_TTL", "300"))
LIMITS_CMD = os.environ.get("LIMITS_CMD", 'exec "${AGY_BIN:-agy}"')
_limits = {"t": 0.0, "data": None}
_limits_lock = asyncio.Lock()

_GROUPS = [("claude", re.compile(r"claude|anthropic|gpt|openai|sonnet|opus|haiku", re.I)), ("gemini", re.compile(r"gemini", re.I))]
_WIN = re.compile(r"(?<!in )(?<!of )(?:\b(?:5|five)[\s-]*(?:hours?|hrs?|h)\b|\b(?:weekly|week|7[\s-]*days?)\b)", re.I)
_PCT = re.compile(r"(\d{1,3}(?:[.,]\d+)?)\s*%")
_RESET = re.compile(r"(?:resets?|refreshes?|renews?|обновится|сброс)\s*(?:in|at|on|в|через)?\s*:?\s*(.+?)\s*(?:[|;)\]]|\s{3,}|$)", re.I)
_REMAIN = re.compile(r"remaining|left|available|осталось", re.I)
_USED = re.compile(r"\bused\b|consumed|usage|израсходовано", re.I)
_FILLED, _EMPTY = "█▓■●▰", "░▒□○▱"


def _win_of(text):
    return "week" if re.search(r"week|7", text, re.I) else "h5"


def parse_usage(text):
    """Достаёт из экрана /usage доли оставшегося лимита: {группа: {окно: {remaining, reset, assumed}}}."""
    default_used = len(_USED.findall(text)) > len(_REMAIN.findall(text))
    default_known = bool(_REMAIN.search(text) or _USED.search(text))
    items, grp, win = {}, None, None
    lines = text.split("\n")
    for idx, line in enumerate(lines):
        found = [g for g, rx in _GROUPS if rx.search(line)]
        if len(found) == 1 and found[0] != grp:
            grp, win = found[0], None
        wins = list(_WIN.finditer(line))
        if len(wins) >= 2:
            segs = [(_win_of(m.group(0)), line[m.start():(wins[i + 1].start() if i + 1 < len(wins) else len(line))]) for i, m in enumerate(wins)]
        elif wins:
            win = _win_of(wins[0].group(0))
            segs = [(win, line)]
        else:
            segs = [(win, line)] if win else []
        for w, seg in segs:
            frac, used_hint = None, None
            m = _PCT.search(seg)
            if m:
                frac = min(float(m.group(1).replace(",", ".")), 100.0) / 100
            else:
                filled, empty = sum(seg.count(c) for c in _FILLED), sum(seg.count(c) for c in _EMPTY)
                if filled + empty >= 5:
                    frac = filled / (filled + empty)
            if frac is None:
                continue
            if _REMAIN.search(seg) and not _USED.search(seg):
                used = False
            elif _USED.search(seg) and not _REMAIN.search(seg):
                used = True
            else:
                used = default_used
            known = bool(_REMAIN.search(seg) or _USED.search(seg)) or default_known
            rm = _RESET.search(line[line.lower().find(seg.lower()[:12]):] if seg else line) or _RESET.search(seg)
            if not rm:
                for next_offset in (1, 2):
                    if idx + next_offset < len(lines):
                        rm = _RESET.search(lines[idx + next_offset])
                        if rm:
                            break
            item = {"remaining": round(1 - frac if used else frac, 3), "reset": rm.group(1).strip() if rm else None, "assumed": not known}
            g = grp or "all"
            cur = items.setdefault(g, {}).get(w)
            if cur is None or item["remaining"] < cur["remaining"]:  # в семействе несколько моделей: берём худший
                items[g][w] = item
    return items


async def probe_usage(cwd):
    """(экран, ошибка). Запускает agy в pty, вводит /usage, читает экран и закрывает процесс."""
    s = Session("_limits", cwd, LIMITS_CMD, 140, 60)
    try:
        await wait_idle(s, 2.5, 30)
        if not s.alive:
            return snapshot(s, 200), "agy завершился при запуске"
        first = snapshot(s, 200)
        if re.search(r"trust|доверя", first, re.I) and re.search(r"\[y|\(y|yes|1\.", first, re.I) and not re.search(r"/usage", first):
            return first, "agy спрашивает доверие к папке: откройте проект и подтвердите в терминале"
        await agent_send(s, "/usage")
        await wait_idle(s, 3.0, 30)
        a = snapshot(s, 200)
        if parse_usage(a):
            return a, None
        # часть TUI сначала только подставляет команду из подсказки, второй Enter выполняет её
        s.write(b"\r")
        await wait_idle(s, 3.0, 30)
        b = snapshot(s, 200)
        return (b if len(b) >= len(a) else a), None
    finally:
        if s.alive:
            await s.kill()


async def get_limits(cwd, force=False):
    async with _limits_lock:
        now = time.time()
        age = now - _limits["t"]
        if _limits["data"] and age < (20 if force else LIMITS_TTL):
            return {**_limits["data"], "age": round(age)}
        try:
            raw, err = await asyncio.wait_for(probe_usage(cwd), 120)
        except Exception as e:  # noqa: BLE001
            raw, err = "", f"не удалось запустить agy: {e!r}"
        items = parse_usage(raw) if raw else {}
        if not err and not items:
            err = "в выводе /usage не найдено лимитов (формат не распознан, смотрите сырой вывод)"
        data = {"disabled": False, "ok": bool(items), "error": err, "items": items, "raw": raw, "ts": now}
        if items or not _limits["data"] or not _limits["data"]["items"]:
            _limits["data"] = data
        else:  # не затираем последний удачный результат неудачной попыткой
            _limits["data"] = {**_limits["data"], "error": err}
        _limits["t"] = now - (LIMITS_TTL - 60 if not items else 0)  # неудачу повторяем через минуту
        return {**_limits["data"], "age": 0}


def format_limits(d):
    names, wl = {"claude": "Claude/GPT", "gemini": "Gemini", "all": "Всего"}, {"h5": "5ч", "week": "неделя"}
    lines = []
    for g in ("claude", "gemini", "all"):
        for w in ("h5", "week"):
            it = d["items"].get(g, {}).get(w)
            if it:
                lines.append(f"{names[g]}, {wl[w]}: осталось {round(it['remaining'] * 100)}%" + (f" (сброс: {it['reset']})" if it["reset"] else "") + (" ?" if it["assumed"] else ""))
    return "\n".join(lines) or (d.get("error") or "нет данных")


async def api_limits(request):
    if not LIMITS_ON:
        return web.json_response({"disabled": True})
    pid = request.query.get("project")
    try:
        cwd = get_project(pid)["path"] if pid else str(WORKSPACE)
    except web.HTTPNotFound:
        cwd = str(WORKSPACE)
    return web.json_response(await get_limits(cwd, request.query.get("refresh") == "1"))


# ───────────────────────── доступные модели (agy models) ─────────────────────────

MODELS_TTL = float(os.environ.get("MODELS_TTL", "300"))
MODELS_CMD = os.environ.get("MODELS_CMD", "")
_models_cache = {"t": 0.0, "data": None}
_models_lock = asyncio.Lock()
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\r")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")


def parse_models(text):
    """Разбирает вывод `agy models` в список [{"id": ..., "label": ...}]."""
    models = []
    seen = set()
    cleaned = _ANSI_RE.sub("", text or "")
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in line:
            mid, label = line.split("\t", 1)
        else:
            parts = re.split(r"\s{2,}", line, maxsplit=1)
            mid, label = parts if len(parts) == 2 else (line, line)
        mid = mid.strip()
        label = label.strip() or mid
        if not mid or not _MODEL_ID_RE.fullmatch(mid) or mid in seen:
            continue
        seen.add(mid)
        models.append({"id": mid, "label": label})
    return models


def _clean_models_stderr(stderr_text):
    cleaned = _ANSI_RE.sub("", stderr_text or "")
    lines = []
    for raw in cleaned.splitlines():
        ln = raw.strip("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏ \t")
        if ln and ln != "Fetching available models...":
            lines.append(ln)
    return "; ".join(lines)


async def probe_models():
    """Запускает `agy models` и возвращает (models, error)."""
    if MODELS_CMD:
        proc = await asyncio.create_subprocess_shell(
            MODELS_CMD,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    else:
        agy_bin = os.environ.get("AGY_BIN", "agy")
        resolved = shutil.which(agy_bin)
        if not resolved and not os.path.isabs(agy_bin):
            fallback = Path.home() / ".local" / "bin" / agy_bin
            if fallback.is_file() and os.access(fallback, os.X_OK):
                resolved = str(fallback)
        if not resolved and not (os.path.isabs(agy_bin) and os.access(agy_bin, os.X_OK)):
            return [], f"Команда не найдена: {agy_bin}"
        proc = await asyncio.create_subprocess_exec(
            resolved or agy_bin,
            "models",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20.0)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return [], "Таймаут ожидания agy models"
    out_text = stdout.decode("utf-8", "replace")
    err_text = _clean_models_stderr(stderr.decode("utf-8", "replace"))
    if proc.returncode != 0:
        msg = err_text or _ANSI_RE.sub("", out_text).strip() or f"код выхода {proc.returncode}"
        return [], msg[:300]
    models = parse_models(out_text)
    if not models:
        return [], err_text[:300] or "Список доступных моделей пуст"
    return models, None


async def get_models(force=False):
    async with _models_lock:
        now = time.time()
        cached = _models_cache["data"]
        age = now - _models_cache["t"]
        if not force and cached and cached.get("ok") and age < MODELS_TTL:
            return {**cached, "age": round(age)}
        try:
            models, err = await probe_models()
        except Exception as e:
            models, err = [], f"не удалось запустить agy models: {e!r}"
        data = {"ok": bool(models) and not err, "models": models, "error": err, "ts": now}
        if data["ok"] or not cached or not cached.get("models"):
            _models_cache["data"] = data
            _models_cache["t"] = now if data["ok"] else 0.0
            return {**data, "age": 0}
        return {**cached, "error": err, "age": round(now - _models_cache["t"])}


async def api_agy_models(request):
    return web.json_response(await get_models(request.query.get("refresh") == "1"))


async def api_agy_get(request):
    cfg, exists, err = read_settings()
    out = {"path": str(SETTINGS_PATH), "exists": exists, "error": err, "schema": SCHEMA, "values": cfg}
    pid = request.query.get("project")
    if pid:
        proj = get_project(pid)
        s = sessions.get(pid)
        out["project"] = {"id": pid, "flags": project_flags(pid), "hasPlaceholder": "{AGY_FLAGS}" in proj["cmd"],
                          "alive": bool(s and s.alive), "modes": MODES}
    return web.json_response(out)


async def api_agy_put(request):
    b = await request.json()
    cfg, exists, err = read_settings()
    if err and not b.get("force"):
        raise web.HTTPConflict(text=f"settings.json повреждён ({err}). Исправьте файл вручную или сохраните с перезаписью.")
    try:
        for key, v in (b.get("values") or {}).items():
            f = SCHEMA_BY_KEY.get(key)
            if not f:
                raise ValueError(f"неизвестная настройка: {key}")
            v = coerce(f, v)
            if v is None or v == f["default"]:
                cfg.pop(key, None)  # agy хранит только отличия от значений по умолчанию
            else:
                cfg[key] = v
    except ValueError as e:
        raise web.HTTPBadRequest(text=str(e))
    try:
        write_settings(cfg)
    except OSError as e:
        raise web.HTTPInternalServerError(text=f"не удалось записать {SETTINGS_PATH}: {e}")
    return web.json_response({"ok": True, "values": cfg})


async def api_agy_flags(request):
    b = await request.json()
    pid = get_project(b.get("project"))["id"]
    raw, fl = b.get("flags") or {}, {}
    try:
        for k in ("model", "effort", "extra"):
            v = raw.get(k, "")
            if not isinstance(v, str) or "\n" in v or len(v) > 500:
                raise ValueError(f"{k}: ожидается строка в одну строку")
            if v.strip():
                fl[k] = v.strip()
        if raw.get("mode", "") not in MODES:
            raise ValueError("mode: недопустимое значение")
        if raw.get("mode"):
            fl["mode"] = raw["mode"]
        for k in ("sandbox", "skip"):
            if raw.get(k) is True:
                fl[k] = True
        dirs = raw.get("addDirs") or []
        if not isinstance(dirs, list) or not all(isinstance(x, str) and "\n" not in x for x in dirs):
            raise ValueError("addDirs: ожидается список строк")
        if [x.strip() for x in dirs if x.strip()]:
            fl["addDirs"] = [x.strip() for x in dirs if x.strip()]
        flag_args(fl)  # проверка, что extra разбирается shlex
    except ValueError as e:
        raise web.HTTPBadRequest(text=str(e))
    st = load_state()
    flags = st.setdefault("flags", {})
    if fl:
        flags[pid] = fl
    else:
        flags.pop(pid, None)
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_PATH)
    return web.json_response({"ok": True, "flags": fl})


async def api_agy_restart(request):
    """Перезапуск агента проекта. continue=true: agy -c (продолжить последний диалог)."""
    b = await request.json()
    proj = get_project(b.get("project"))
    s = sessions.get(proj["id"])
    if s and s.alive:
        await s.kill()
    ensure_session(proj, cont=bool(b.get("continue", True)))
    return web.json_response({"ok": True})


# ───────────────────────── MCP (Model Context Protocol) ─────────────────────────
GLOBAL_MCP_PATH = Path(os.environ.get("AGY_GLOBAL_MCP", Path.home() / ".gemini" / "config" / "mcp_config.json"))


def read_mcp_file(path: Path):
    """(servers: dict, disabled: dict, exists: bool, error: str|None)"""
    if not path.is_file():
        return {}, {}, False, None
    try:
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}, {}, True, None
        data = json.loads(raw)
    except Exception as e:
        return {}, {}, True, str(e)
    if not isinstance(data, dict):
        return {}, {}, True, "в файле не JSON-объект"
    servers = data.get("mcpServers") or {}
    disabled = data.get("_disabledMcpServers") or {}
    if not isinstance(servers, dict):
        servers = {}
    if not isinstance(disabled, dict):
        disabled = {}
    clean_servers = {}
    for k, v in servers.items():
        if isinstance(v, dict):
            if v.get("disabled") is True:
                vc = dict(v)
                vc.pop("disabled", None)
                disabled[k] = vc
            else:
                clean_servers[k] = v
    return clean_servers, disabled, True, None


def write_mcp_file(path: Path, servers: dict, disabled: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    out = {"mcpServers": servers}
    if disabled:
        out["_disabledMcpServers"] = disabled
    bak = path.with_name(path.name + ".webide-bak")
    if path.is_file():
        try:
            shutil.copy2(path, bak)
        except OSError:
            pass
    tmp = path.with_name(f".tmp.{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def get_mcp_path_and_scope(scope: str, pid: str | None = None) -> tuple[Path, str]:
    if scope == "project" and pid:
        proj = get_project(pid)
        proj_dir = Path(proj["path"])
        if (proj_dir / "mcp_config.json").is_file():
            return proj_dir / "mcp_config.json", proj["name"]
        return proj_dir / ".agents" / "mcp_config.json", proj["name"]
    return GLOBAL_MCP_PATH, "Global"


def extract_mcp_permissions(cfg: dict) -> dict:
    """
    Returns a dict mapping:
    server_id -> { tool_name: "allow" | "ask" | "deny" }
    """
    perms = (cfg.get("permissions") or {})
    result = {}
    for level in ("allow", "ask", "deny"):
        rules = perms.get(level) or []
        for r in rules:
            if not isinstance(r, str):
                continue
            r = r.strip()
            m = re.match(r"^mcp\(([^/)]+)(?:/([^)]+))?\)$", r)
            if m:
                srv = m.group(1).strip()
                tool = (m.group(2) or "*").strip()
                if srv not in result:
                    result[srv] = {}
                result[srv][tool] = level
    return result


def set_mcp_permission(cfg: dict, server_id: str, tool_name: str, level: str):
    perms = cfg.setdefault("permissions", {})
    for lvl in ("allow", "ask", "deny"):
        if lvl not in perms or not isinstance(perms[lvl], list):
            perms[lvl] = []

    target_rule = f"mcp({server_id}/{tool_name})" if tool_name and tool_name != "*" else f"mcp({server_id}/*)"
    alt_rule = f"mcp({server_id})" if (tool_name == "*" or not tool_name) else None

    for lvl in ("allow", "ask", "deny"):
        perms[lvl] = [r for r in perms[lvl] if r != target_rule and (not alt_rule or r != alt_rule)]

    if level in ("allow", "ask", "deny"):
        perms[level].append(target_rule)

    return perms


async def api_mcp_get(request):
    pid = request.query.get("project")
    g_servers, g_disabled, g_exists, g_err = read_mcp_file(GLOBAL_MCP_PATH)
    settings_cfg, _, _ = read_settings()
    res = {
        "global": {
            "path": str(GLOBAL_MCP_PATH),
            "exists": g_exists,
            "error": g_err,
            "servers": g_servers,
            "disabled": g_disabled,
        },
        "env": {
            "has_node": shutil.which("node") is not None,
            "has_npm": shutil.which("npm") is not None,
            "has_npx": shutil.which("npx") is not None,
            "has_python3": shutil.which("python3") is not None,
            "has_uv": (shutil.which("uv") is not None) or (shutil.which("uvx") is not None),
        },
        "mcpPermissions": extract_mcp_permissions(settings_cfg)
    }
    if pid:
        try:
            p_path, p_name = get_mcp_path_and_scope("project", pid)
            p_servers, p_disabled, p_exists, p_err = read_mcp_file(p_path)
            res["project"] = {
                "id": pid,
                "name": p_name,
                "path": str(p_path),
                "exists": p_exists,
                "error": p_err,
                "servers": p_servers,
                "disabled": p_disabled,
            }
        except web.HTTPNotFound:
            pass
    return web.json_response(res)


async def api_mcp_save(request):
    b = await request.json()
    scope = b.get("scope", "global")
    pid = b.get("project")
    server_id = (b.get("id") or "").strip()
    old_id = (b.get("oldId") or "").strip()
    enabled = bool(b.get("enabled", True))
    cfg = b.get("config") or {}

    if not server_id or not re.match(r"^[a-zA-Z0-9_\-\.]+$", server_id):
        raise web.HTTPBadRequest(text="Имя сервера должно состоять из латинских букв, цифр, дефисов и точек")

    transport = b.get("transport", "stdio")
    cleaned_cfg = {}
    if transport == "http" or "url" in cfg:
        url = (cfg.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise web.HTTPBadRequest(text="URL должен начинаться с http:// или https://")
        cleaned_cfg["url"] = url
    else:
        cmd = (cfg.get("command") or "").strip()
        if not cmd:
            raise web.HTTPBadRequest(text="Укажите исполняемую команду (command)")
        cleaned_cfg["command"] = cmd
        args = cfg.get("args")
        if isinstance(args, list):
            cleaned_cfg["args"] = [str(a) for a in args]
        elif isinstance(args, str) and args.strip():
            try:
                cleaned_cfg["args"] = shlex.split(args.strip())
            except Exception:
                cleaned_cfg["args"] = args.strip().split()
        env = cfg.get("env")
        if isinstance(env, dict):
            cleaned_cfg["env"] = {str(k): str(v) for k, v in env.items() if str(k).strip()}

    target_path, _ = get_mcp_path_and_scope(scope, pid)
    servers, disabled, _, err = read_mcp_file(target_path)
    if err and not b.get("force"):
        raise web.HTTPConflict(text=f"Файл конфига повреждён ({err}). Сохраните с перезаписью или исправьте вручную.")

    if old_id and old_id != server_id:
        servers.pop(old_id, None)
        disabled.pop(old_id, None)
        # перенести правила разрешений при переименовании сервера
        settings_cfg, _, _ = read_settings()
        perms = settings_cfg.get("permissions") or {}
        old_prefix = f"mcp({old_id}/"
        old_full = f"mcp({old_id})"
        migrated = False
        for lvl in ("allow", "ask", "deny"):
            if lvl in perms and isinstance(perms[lvl], list):
                new_list = []
                for r in perms[lvl]:
                    if r.startswith(old_prefix):
                        new_list.append(f"mcp({server_id}/{r[len(old_prefix):]}")
                        migrated = True
                    elif r == old_full or r == f"mcp({old_id}/*)":
                        new_list.append(f"mcp({server_id}/*)")
                        migrated = True
                    else:
                        new_list.append(r)
                perms[lvl] = new_list
        if migrated:
            try:
                write_settings(settings_cfg)
            except Exception:
                pass

    if enabled:
        servers[server_id] = cleaned_cfg
        disabled.pop(server_id, None)
    else:
        disabled[server_id] = cleaned_cfg
        servers.pop(server_id, None)

    try:
        write_mcp_file(target_path, servers, disabled)
    except OSError as e:
        raise web.HTTPInternalServerError(text=f"Не удалось записать {target_path}: {e}")

    # если в запросе передан уровень разрешения для всех инструментов сервера (toolPermission)
    tool_perm = b.get("toolPermission")
    if tool_perm and tool_perm in ("allow", "ask", "deny", "default"):
        settings_cfg, _, _ = read_settings()
        set_mcp_permission(settings_cfg, server_id, "*", tool_perm)
        try:
            write_settings(settings_cfg)
        except Exception:
            pass

    settings_cfg, _, _ = read_settings()
    return web.json_response({
        "ok": True,
        "id": server_id,
        "path": str(target_path),
        "mcpPermissions": extract_mcp_permissions(settings_cfg)
    })


async def api_mcp_toggle(request):
    b = await request.json()
    scope = b.get("scope", "global")
    pid = b.get("project")
    server_id = (b.get("id") or "").strip()
    target_path, _ = get_mcp_path_and_scope(scope, pid)
    servers, disabled, exists, err = read_mcp_file(target_path)
    if not exists or err:
        raise web.HTTPBadRequest(text=f"Конфиг не найден или повреждён ({err})")

    if server_id in servers:
        disabled[server_id] = servers.pop(server_id)
        now_enabled = False
    elif server_id in disabled:
        servers[server_id] = disabled.pop(server_id)
        now_enabled = True
    else:
        raise web.HTTPNotFound(text=f"Сервер {server_id} не найден")

    write_mcp_file(target_path, servers, disabled)
    return web.json_response({"ok": True, "id": server_id, "enabled": now_enabled})


async def api_mcp_delete(request):
    b = await request.json()
    scope = b.get("scope", "global")
    pid = b.get("project")
    server_id = (b.get("id") or "").strip()
    target_path, _ = get_mcp_path_and_scope(scope, pid)
    servers, disabled, exists, _ = read_mcp_file(target_path)
    if not exists:
        return web.json_response({"ok": True})

    servers.pop(server_id, None)
    disabled.pop(server_id, None)
    write_mcp_file(target_path, servers, disabled)

    # очистить правила для удаленного сервера из settings.json
    settings_cfg, _, _ = read_settings()
    perms = settings_cfg.get("permissions") or {}
    prefix = f"mcp({server_id}/"
    full = f"mcp({server_id})"
    full_star = f"mcp({server_id}/*)"
    changed = False
    for lvl in ("allow", "ask", "deny"):
        if lvl in perms and isinstance(perms[lvl], list):
            new_list = [r for r in perms[lvl] if not (r.startswith(prefix) or r == full or r == full_star)]
            if len(new_list) != len(perms[lvl]):
                perms[lvl] = new_list
                changed = True
    if changed:
        try:
            write_settings(settings_cfg)
        except Exception:
            pass

    return web.json_response({"ok": True})


async def api_mcp_permission(request):
    b = await request.json()
    server_id = (b.get("server") or "").strip()
    tools = b.get("tools")
    tool_name = b.get("tool")
    level = (b.get("level") or "default").strip().lower()

    if not server_id or not re.match(r"^[a-zA-Z0-9_\-\.]+$", server_id):
        raise web.HTTPBadRequest(text="Неверный ID сервера")

    if level not in ("allow", "ask", "deny", "default"):
        raise web.HTTPBadRequest(text="Недопустимый уровень разрешения (allow, ask, deny, default)")

    cfg, _, err = read_settings()
    if err and not b.get("force"):
        raise web.HTTPConflict(text=f"settings.json повреждён ({err})")

    # Determine list of tools to update (single tool or batch of tools)
    if isinstance(tools, list):
        tools_list = [str(t).strip() for t in tools if str(t).strip()]
    elif tool_name is not None:
        tools_list = [str(tool_name).strip()]
    else:
        tools_list = ["*"]

    valid_tools = []
    for t in tools_list:
        if t == "*" or re.match(r"^[a-zA-Z0-9_\-\.\*]+$", t):
            valid_tools.append(t)

    if not valid_tools:
        raise web.HTTPBadRequest(text="Не указаны инструменты для обновления")

    for t in valid_tools:
        set_mcp_permission(cfg, server_id, t, level)

    # Clean up any literal non-* wildcards (e.g. mcp(server/query_*)) if requested
    if b.get("cleanup_wildcards", True):
        perms = cfg.get("permissions") or {}
        for lvl in ("allow", "ask", "deny"):
            if lvl in perms and isinstance(perms[lvl], list):
                perms[lvl] = [
                    r for r in perms[lvl]
                    if not (r.startswith(f"mcp({server_id}/") and "*" in r and not r.endswith("/*)"))
                ]

    try:
        write_settings(cfg)
    except OSError as e:
        raise web.HTTPInternalServerError(text=f"Не удалось записать {SETTINGS_PATH}: {e}")

    return web.json_response({
        "ok": True,
        "server": server_id,
        "tools": valid_tools,
        "level": level,
        "updatedCount": len(valid_tools),
        "mcpPermissions": extract_mcp_permissions(cfg)
    })


async def api_mcp_test(request):
    b = await request.json()
    transport = b.get("transport", "stdio")
    cfg = b.get("config") or {}
    url = cfg.get("url") or b.get("url")
    cmd = cfg.get("command") or b.get("command")
    args = cfg.get("args") or b.get("args") or []
    if isinstance(args, str):
        try:
            args = shlex.split(args)
        except Exception:
            args = args.split()
    env = dict(os.environ)
    custom_env = cfg.get("env") or b.get("env") or {}
    if isinstance(custom_env, dict):
        for k, v in custom_env.items():
            env[str(k)] = str(v)

    if transport == "http" or url:
        if not url:
            return web.json_response({"ok": False, "error": "Не указан URL"})
        try:
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "webide", "version": "1.0"}
                }
            }
            import aiohttp
            async with aiohttp.ClientSession() as sess:
                async with sess.post(url, json=init_payload, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status >= 400:
                        return web.json_response({"ok": False, "error": f"HTTP {resp.status}: {await resp.text()}"})
                    data = await resp.json()
                    server_info = (data.get("result") or {}).get("serverInfo", {})
            return web.json_response({"ok": True, "serverInfo": server_info, "tools": []})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)})

    if not cmd:
        return web.json_response({"ok": False, "error": "Не указана команда запуска (command)"})

    full_cmd = [cmd] + [str(a) for a in args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
            env=env
        )

    except FileNotFoundError:
        return web.json_response({"ok": False, "error": f"Команда не найдена: {cmd}. Убедитесь, что пакет установлен."})
    except Exception as e:
        return web.json_response({"ok": False, "error": f"Ошибка запуска процесса: {e}"})

    try:
        init_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "webide-tester", "version": "1.0"}
            }
        }) + "\n"
        proc.stdin.write(init_req.encode("utf-8"))
        await proc.stdin.drain()

        init_resp_line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
        if not init_resp_line:
            err_out = await proc.stderr.read(1024)
            return web.json_response({"ok": False, "error": f"Сервер закрыл stdout без ответа. stderr: {err_out.decode('utf-8', 'replace')}"})

        init_data = json.loads(init_resp_line.decode("utf-8"))
        server_info = (init_data.get("result") or {}).get("serverInfo", {})

        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8"))
        await proc.stdin.drain()

        tools_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {}
        }) + "\n"
        proc.stdin.write(tools_req.encode("utf-8"))
        await proc.stdin.drain()

        tools_resp_line = await asyncio.wait_for(proc.stdout.readline(), timeout=8.0)
        tools = []
        if tools_resp_line:
            tools_data = json.loads(tools_resp_line.decode("utf-8"))
            tools = (tools_data.get("result") or {}).get("tools", [])

        return web.json_response({
            "ok": True,
            "serverInfo": server_info,
            "tools": tools,
            "toolsCount": len(tools)
        })
    except asyncio.TimeoutError:
        return web.json_response({"ok": False, "error": "Таймаут ожидания ответа MCP-сервера (10 сек)"})
    except Exception as e:
        err_out = b""
        try:
            err_out = await asyncio.wait_for(proc.stderr.read(1024), timeout=1.0)
        except Exception:
            pass
        return web.json_response({"ok": False, "error": f"{e}. stderr: {err_out.decode('utf-8', 'replace')}"})
    finally:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


# ───────────────────────── API для агента (Telegram и любые скрипты) ─────────────────────────

KEYS = {
    "enter": b"\r", "esc": b"\x1b", "tab": b"\t", "shift-tab": b"\x1b[Z", "space": b" ", "backspace": b"\x7f",
    "up": b"\x1b[A", "down": b"\x1b[B", "right": b"\x1b[C", "left": b"\x1b[D",
    "ctrl-c": b"\x03", "ctrl-d": b"\x04", "ctrl-l": b"\x0c", "ctrl-r": b"\x12",
}
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]|\r")


def snapshot(s, lines=40):
    """Текущий вид терминала как обычный текст (последние `lines` непустых строк экрана)."""
    if s.screen:
        rows = [r.rstrip() for r in s.screen.display]
    else:
        rows = [r.rstrip() for r in ANSI_RE.sub("", bytes(s.buf[-16384:]).decode("utf-8", "replace")).split("\n")]
    while rows and not rows[-1]:
        rows.pop()
    while rows and not rows[0]:
        rows.pop(0)
    return "\n".join(rows[-lines:])


async def agent_send(s, text, enter=True):
    """Печатает текст в сессию. Enter отправляется отдельным нажатием: TUI принимает
    «текст+\\r» одним куском за вставку и не отправляет сообщение. Многострочный текст идёт как bracketed paste."""
    s.last_out = time.monotonic()
    text = text.replace("\r\n", "\n")
    if "\n" in text:
        s.write(b"\x1b[200~" + text.replace("\n", "\r").encode() + b"\x1b[201~")
    elif text:
        s.write(text.encode())
    if enter:
        await asyncio.sleep(0.2)
        s.write(b"\r")
    s.last_out = time.monotonic()


def agent_keys(s, names):
    for n in names:
        k = KEYS.get(n.lower())
        if k is None:
            raise web.HTTPBadRequest(text=f"неизвестная клавиша: {n}")
        s.write(k)
    s.last_out = time.monotonic()


async def wait_idle(s, quiet=4.0, timeout=120.0):
    """Ждёт, пока вывод не затихнет на `quiet` секунд (или процесс не завершится / не истечёт timeout)."""
    t0 = time.monotonic()
    await asyncio.sleep(min(0.5, quiet))
    while s.alive and time.monotonic() - s.last_out < quiet and time.monotonic() - t0 < timeout:
        await asyncio.sleep(0.2)


def _agent_reply(s, lines):
    return {"alive": s.alive, "screen": snapshot(s, lines), "idle": round(time.monotonic() - s.last_out, 1)}


async def api_agent_send(request):
    b = await request.json()
    s = ensure_session(get_project(b.get("project")))
    await agent_send(s, str(b.get("text", "")), enter=b.get("enter", True))
    if b.get("wait"):
        await wait_idle(s, float(b.get("quiet", 4)), float(b.get("timeout", 120)))
    return web.json_response(_agent_reply(s, _int(b.get("lines"), 40)))


async def api_agent_key(request):
    b = await request.json()
    s = ensure_session(get_project(b.get("project")))
    keys = b.get("keys") or [b.get("key", "")]
    agent_keys(s, keys)
    if b.get("wait"):
        await wait_idle(s, float(b.get("quiet", 4)), float(b.get("timeout", 120)))
    return web.json_response(_agent_reply(s, _int(b.get("lines"), 40)))


async def api_agent_screen(request):
    proj = get_project(request.query.get("project"))
    s = sessions.get(proj["id"])
    if not s or not s.alive:
        return web.json_response({"alive": False, "screen": "", "idle": None})
    return web.json_response(_agent_reply(s, _int(request.query.get("lines"), 40)))


async def ws_term(request):
    proj = get_project(request.query.get("project"))
    cols, rows = _int(request.query.get("cols"), 80), _int(request.query.get("rows"), 24)
    s = ensure_session(proj, cols, rows)
    s.resize(cols, rows)

    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8 * 1024 * 1024)
    await ws.prepare(request)
    q = asyncio.Queue()
    if s.buf:
        q.put_nowait(bytes(s.buf))
    s.clients.add(q)

    async def pump():
        while True:
            item = await q.get()
            if item is None:
                await ws.send_json({"type": "exit"})
                return
            await ws.send_bytes(item)

    task = asyncio.create_task(pump())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                s.write(msg.data)
            elif msg.type == WSMsgType.TEXT:
                try:
                    m = json.loads(msg.data)
                except ValueError:
                    continue
                if m.get("type") == "resize":
                    s.resize(_int(m.get("cols"), 80), _int(m.get("rows"), 24))
    finally:
        s.clients.discard(q)
        task.cancel()
    return ws


async def api_term_kill(request):
    proj = get_project(request.query.get("project"))
    s = sessions.get(proj["id"])
    if s and s.alive:
        await s.kill()
    return web.json_response({"ok": True})


# ───────────────────────── создание / переименование / удаление ─────────────────────────

def _pack_archive(src: Path, dst: Path, fmt: str):
    if fmt == "zip":
        with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zf:
            if src.is_dir():
                for item in sorted(src.rglob("*")):
                    zf.write(item, str(Path(src.name) / item.relative_to(src)))
            else:
                zf.write(src, src.name)
    elif fmt in ("tar", "tar.gz"):
        mode = "w:gz" if fmt == "tar.gz" else "w"
        with tarfile.open(dst, mode) as tf:
            tf.add(src, arcname=src.name)
    else:
        raise ValueError(f"неподдерживаемый формат: {fmt}")


def _unpack_archive(archive: Path, dest: Path):
    dest_resolved = dest.resolve()
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            for info in zf.infolist():
                target = (dest_resolved / info.filename).resolve()
                if not target.is_relative_to(dest_resolved):
                    raise ValueError(f"небезопасный путь в архиве: {info.filename}")
            zf.extractall(dest_resolved)
    elif any(name.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(archive, "r:*") as tf:
            for member in tf.getmembers():
                target = (dest_resolved / member.name).resolve()
                if not target.is_relative_to(dest_resolved):
                    raise ValueError(f"небезопасный путь в архиве: {member.name}")
                if member.issym() or member.islnk():
                    link_target = (target.parent / member.linkname).resolve()
                    if not link_target.is_relative_to(dest_resolved):
                        raise ValueError(f"небезопасная ссылка в архиве: {member.name}")
            tf.extractall(dest_resolved)
    else:
        raise ValueError("неподдерживаемый формат архива")


async def api_upload(request):
    reader = await request.multipart()
    proj_name = None
    target_dir = ""
    uploaded = []
    dest_dir = None
    root = None

    while True:
        field = await reader.next()
        if field is None:
            break
        if field.name == "project":
            proj_name = (await field.read(decode=True)).decode("utf-8", "replace")
        elif field.name == "path":
            target_dir = (await field.read(decode=True)).decode("utf-8", "replace")
        elif field.name == "file":
            if dest_dir is None:
                proj = get_project(proj_name)
                root, dest_dir = resolve(proj, target_dir)
                if dest_dir.exists() and not dest_dir.is_dir():
                    raise web.HTTPBadRequest(text="целевой путь не является папкой")
                dest_dir.mkdir(parents=True, exist_ok=True)
            fname = Path(field.filename or "").name
            if not fname or fname in (".", ".."):
                continue
            dest = (dest_dir / fname).resolve()
            if not dest.is_relative_to(root):
                raise web.HTTPForbidden(text="недопустимый путь")
            with open(dest, "wb") as f:
                while True:
                    chunk = await field.read_chunk()
                    if not chunk:
                        break
                    f.write(chunk)
            uploaded.append(str(dest.relative_to(root)))

    if not uploaded:
        raise web.HTTPBadRequest(text="нет файлов для загрузки")
    return web.json_response({"ok": True, "files": uploaded})


async def api_fs(request):
    b = await request.json()
    proj = get_project(b.get("project"))
    root, p = resolve(proj, b.get("path", ""))
    op = b.get("op")
    if p == root and op in ("rename", "delete"):
        raise web.HTTPBadRequest(text="нельзя изменить корень проекта")
    try:
        if op in ("file", "dir"):
            if p.exists():
                raise web.HTTPConflict(text="уже существует")
            if op == "dir":
                p.mkdir(parents=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
        elif op == "rename":
            _, q = resolve(proj, b.get("to", ""))
            if q.exists():
                raise web.HTTPConflict(text="уже существует")
            if q == p or p in q.parents:
                raise web.HTTPBadRequest(text="нельзя переместить папку в саму себя")
            q.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(q))
        elif op == "delete":
            if not p.exists():
                raise web.HTTPNotFound(text="не найдено")
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
        elif op == "pack":
            if not p.exists():
                raise web.HTTPNotFound(text="не найдено")
            fmt = b.get("format", "zip")
            if fmt not in ("zip", "tar", "tar.gz"):
                raise web.HTTPBadRequest(text="неподдерживаемый формат")
            to_rel = b.get("to") or f"{b.get('path', '').rstrip('/')}.{fmt}"
            _, q = resolve(proj, to_rel)
            if q.exists():
                raise web.HTTPConflict(text="уже существует")
            q.parent.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(_pack_archive, p, q, fmt)
        elif op == "unpack":
            if not p.is_file():
                raise web.HTTPNotFound(text="архив не найден")
            to_rel = b.get("to")
            if to_rel is not None:
                _, dest = resolve(proj, to_rel)
            else:
                dest = p.parent
            dest.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(_unpack_archive, p, dest)
        else:
            raise web.HTTPBadRequest(text="unknown op")
    except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError) as e:
        raise web.HTTPBadRequest(text=str(e))
    return web.json_response({"ok": True})


# ───────────────────────── git ─────────────────────────

URL_RE = re.compile(r"^(https?://|ssh://|git://|git@[\w.-]+:)\S+$")
REF_RE = re.compile(r"^[\w][\w./-]{0,200}$")


async def run_git(cwd, *args, stdin=None, timeout=60, check=True):
    env = dict(
        os.environ, GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", LC_ALL="C.UTF-8",
        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0="*",
    )
    sp = asyncio.subprocess
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(cwd), env=env,
            stdin=sp.PIPE if stdin is not None else sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE,
        )
    except FileNotFoundError:
        raise web.HTTPInternalServerError(text="git не установлен в контейнере")
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise web.HTTPGatewayTimeout(text=f"git {args[0]}: таймаут {timeout} с")
    out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    if check and proc.returncode:
        raise web.HTTPBadRequest(text=(err or out).strip()[-1500:] or f"git {args[0]} завершился с ошибкой")
    return proc.returncode, out, err


def proj_root(request, key="project"):
    return Path(get_project(request.query.get(key))["path"]).resolve()


async def is_repo(root):
    rc, out, _ = await run_git(root, "rev-parse", "--show-toplevel", check=False)
    return rc == 0 and Path(out.strip()).resolve() == root


def parse_branch(line):
    info = {"name": "", "upstream": None, "ahead": 0, "behind": 0, "gone": False, "detached": False}
    s = line[3:]
    if s.startswith("No commits yet on "):
        info["name"] = s[len("No commits yet on "):]
        return info
    if s.startswith("HEAD (no branch)"):
        info.update(name="HEAD", detached=True)
        return info
    m = re.match(r"^(.+?)(?:\.\.\.(\S+))?(?: \[(.*)\])?$", s)
    if m:
        info["name"], info["upstream"] = m.group(1), m.group(2)
        br = m.group(3) or ""
        if "gone" in br:
            info["gone"] = True
        a, bh = re.search(r"ahead (\d+)", br), re.search(r"behind (\d+)", br)
        info["ahead"], info["behind"] = int(a.group(1)) if a else 0, int(bh.group(1)) if bh else 0
    return info


async def api_git_status(request):
    root = proj_root(request)
    if not await is_repo(root):
        return web.json_response({"repo": False})
    _, out, _ = await run_git(root, "status", "--porcelain=v1", "-b", "-z", "--untracked-files=all")
    parts, files, branch, i = out.split("\0"), [], {}, 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if not e:
            continue
        if e.startswith("## "):
            branch = parse_branch(e)
            continue
        x, y, path = e[0], e[1], e[3:]
        if x in "RC":
            i += 1  # следующее поле: старый путь
        files.append({"path": path, "x": x, "y": y})
    _, rem, _ = await run_git(root, "remote", check=False)
    rc, _, _ = await run_git(root, "rev-parse", "--verify", "-q", "HEAD", check=False)
    return web.json_response({
        "repo": True, "branch": branch, "remotes": rem.split(), "hasCommits": rc == 0,
        "files": files[:3000], "truncated": len(files) > 3000,
    })


async def api_git_branches(request):
    root = proj_root(request)
    _, loc, _ = await run_git(root, "branch", "--format=%(refname:short)", check=False)
    _, rem, _ = await run_git(root, "branch", "-r", "--format=%(refname:short)", check=False)
    local = [x for x in loc.split("\n") if x and not x.startswith("(")]
    remote = [x for x in rem.split("\n") if x and "/HEAD" not in x and "/" in x]
    return web.json_response({"local": local, "remote": remote})


async def api_git_log(request):
    root = proj_root(request)
    rc, out, _ = await run_git(root, "log", "-n", "30", "--format=%h%x1f%s%x1f%an%x1f%ar", check=False)
    items = [dict(zip(("hash", "subject", "author", "when"), l.split("\x1f"))) for l in out.split("\n") if l] if rc == 0 else []
    return web.json_response(items)


async def api_git_show(request):
    proj = get_project(request.query.get("project"))
    root, p = resolve(proj, request.query.get("path", ""))
    rel = p.relative_to(root).as_posix()
    rc, out, _ = await run_git(root, "show", f"HEAD:{rel}", check=False)
    return web.json_response({"content": out if rc == 0 else "", "exists": rc == 0})


def _msg(out, err):
    return (out + "\n" + err).strip()[-1500:]


async def git_push(root):
    rc, _, _ = await run_git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    if rc == 0:
        return await run_git(root, "push", timeout=300)
    _, rem, _ = await run_git(root, "remote")
    remotes = rem.split()
    if not remotes:
        raise web.HTTPBadRequest(text="нет remote: сначала добавьте адрес репозитория")
    remote = "origin" if "origin" in remotes else remotes[0]
    return await run_git(root, "push", "-u", remote, "HEAD", timeout=300)


async def api_git_op(request):
    proj = get_project(request.query.get("project"))
    root = Path(proj["path"]).resolve()
    b = await request.json()
    op = b.get("op")
    if op == "init":
        _, out, err = await run_git(root, "init", "-b", "main")
        return web.json_response({"output": _msg(out, err)})
    if not await is_repo(root):
        raise web.HTTPBadRequest(text="это не git-репозиторий")
    rels = [resolve(proj, x)[1].relative_to(root).as_posix() or "." for x in b.get("paths", [])]
    out = err = ""
    if op == "stage":
        _, out, err = await run_git(root, "add", "-A", "--", *(rels or ["."]))
    elif op == "unstage":
        rc, _, _ = await run_git(root, "rev-parse", "--verify", "-q", "HEAD", check=False)
        if rc == 0:
            _, out, err = await run_git(root, "reset", "-q", "HEAD", "--", *(rels or ["."]))
        else:
            _, out, err = await run_git(root, "rm", "--cached", "-r", "-q", "--", *(rels or ["."]), check=False)
    elif op == "discard":
        for r in rels:
            rc, _, _ = await run_git(root, "ls-files", "--error-unmatch", "--", r, check=False)
            if rc == 0:
                await run_git(root, "restore", "--worktree", "--", r)
            else:
                _, t = resolve(proj, r)
                if t.is_dir():
                    shutil.rmtree(t)
                elif t.exists():
                    t.unlink()
    elif op == "commit":
        msg = (b.get("message") or "").strip()
        if not msg:
            raise web.HTTPBadRequest(text="пустое сообщение коммита")
        if b.get("all"):
            await run_git(root, "add", "-A")
        _, out, err = await run_git(root, "commit", "-m", msg)
    elif op == "fetch":
        _, out, err = await run_git(root, "fetch", "--all", "--prune", timeout=300)
    elif op == "pull":
        _, out, err = await run_git(root, "pull", "--no-rebase", "--no-edit", timeout=300)
    elif op == "push":
        _, out, err = await git_push(root)
    elif op == "sync":
        rc, _, _ = await run_git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
        if rc == 0:
            _, o1, e1 = await run_git(root, "pull", "--no-rebase", "--no-edit", timeout=300)
        else:
            o1 = e1 = ""
        _, o2, e2 = await git_push(root)
        out, err = o1 + "\n" + o2, e1 + "\n" + e2
    elif op == "checkout":
        name = b.get("branch", "")
        if not REF_RE.match(name):
            raise web.HTTPBadRequest(text="некорректное имя ветки")
        args = ["checkout", "-b", name] if b.get("create") else ["checkout", name]
        _, out, err = await run_git(root, *args)
    elif op == "remote_add":
        url = (b.get("url") or "").strip()
        if not URL_RE.match(url):
            raise web.HTTPBadRequest(text="ожидается URL вида https://…, ssh://… или git@host:path")
        _, rem, _ = await run_git(root, "remote")
        await run_git(root, "remote", "set-url" if "origin" in rem.split() else "add", "origin", url)
    else:
        raise web.HTTPBadRequest(text="unknown op")
    return web.json_response({"output": _msg(out, err)})


async def api_project_new(request):
    b = await request.json()
    return web.json_response({"id": await create_project(b.get("url"), b.get("name"))})


async def create_project(url, name):
    """Новая пустая папка или git clone в WORKSPACE. Возвращает id проекта. Ошибки: web.HTTPException."""
    url, name = (url or "").strip(), (name or "").strip()
    if url:
        if not URL_RE.match(url):
            raise web.HTTPBadRequest(text="ожидается URL вида https://…, ssh://… или git@host:path")
        if not name:
            name = re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1])
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", name):
        raise web.HTTPBadRequest(text="имя проекта: латиница, цифры, . _ - (до 64 символов)")
    dest = WORKSPACE / name
    if dest.exists():
        raise web.HTTPConflict(text="такая папка уже есть")
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    if url:
        await run_git(WORKSPACE, "clone", "--", url, name, timeout=900)
    else:
        dest.mkdir()
    return name


async def api_git_credentials(request):
    b = await request.json()
    host, user, token = (b.get("host") or "").strip(), (b.get("username") or "").strip(), b.get("token") or ""
    if not re.fullmatch(r"[\w.-]+(:\d+)?", host) or not user or not token or "\n" in user + token:
        raise web.HTTPBadRequest(text="нужны host, логин и токен")
    data = f"protocol=https\nhost={host}\nusername={user}\npassword={token}\n\n".encode()
    await run_git(BASE, "credential", "approve", stdin=data)
    return web.json_response({"ok": True})


# ───────────────────────── запуск ─────────────────────────

CDN = {
    "MONACO": "https://cdn.jsdelivr.net/npm/monaco-editor@0.52.0/min",
    "XTERM": "https://cdn.jsdelivr.net/npm/@xterm/xterm@5.5.0",
    "FIT": "https://cdn.jsdelivr.net/npm/@xterm/addon-fit@0.10.0",
}
LOCAL = {"MONACO": "/vendor/monaco-editor/min", "XTERM": "/vendor/xterm", "FIT": "/vendor/addon-fit"}
LOCAL_MARKERS = ["monaco-editor/min/vs/loader.js", "xterm/lib/xterm.js", "addon-fit/lib/addon-fit.js"]


async def api_lang_get(request):
    name = request.match_info.get("name", "")
    if not re.match(r"^[a-zA-Z0-9_\-]+\.json$", name):
        raise web.HTTPBadRequest(text="Invalid language file name")
    path = (BASE / "lang" / name).resolve()
    if not path.is_file() or not str(path).startswith(str((BASE / "lang").resolve())):
        raise web.HTTPNotFound()
    return web.Response(
        text=path.read_text(encoding="utf-8"),
        content_type="application/json",
        charset="utf-8",
        headers={"Cache-Control": "no-cache"},
    )


async def sw_js(request):
    p = BASE / "sw.js"
    if not p.is_file():
        raise web.HTTPNotFound()
    return web.Response(
        text=p.read_text(encoding="utf-8"),
        content_type="application/javascript",
        headers={
            "Cache-Control": "no-cache",
            "Service-Worker-Allowed": "/"
        }
    )


async def manifest_json(request):
    p = BASE / "manifest.json"
    if not p.is_file():
        raise web.HTTPNotFound()
    return web.Response(
        text=p.read_text(encoding="utf-8"),
        content_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=86400"}
    )


async def index(request):
    """Если библиотеки скачаны в VENDOR_DIR, отдаём их локально, иначе берём с CDN."""
    local = all((VENDOR / m).is_file() for m in LOCAL_MARKERS)
    html = (BASE / "index.html").read_text(encoding="utf-8")
    for k, v in (LOCAL if local else CDN).items():
        html = html.replace("{{" + k + "}}", v)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


def main():
    app = web.Application(middlewares=[guard], client_max_size=MAX_FILE + 2 ** 20)
    app.add_routes([
        web.get("/", index),
        web.get("/sw.js", sw_js),
        web.get("/manifest.json", manifest_json),
        web.get("/favicon.ico", lambda r: web.Response(status=204)),
        web.get("/api/projects", api_projects),
        web.get("/api/tree", api_tree),
        web.get("/api/file", api_file_get),
        web.get("/api/file/raw", api_file_raw),
        web.put("/api/file", api_file_put),
        web.get("/api/stat", api_stat),
        web.get("/api/search", api_search),
        web.post("/api/search/replace", api_search_replace),
        web.get("/api/db/schema", api_db_schema),
        web.post("/api/db/query", api_db_query),
        web.post("/api/term/kill", api_term_kill),
        web.get("/api/limits", api_limits),
        web.get("/api/agy/settings", api_agy_get),
        web.put("/api/agy/settings", api_agy_put),
        web.put("/api/agy/flags", api_agy_flags),
        web.post("/api/agy/restart", api_agy_restart),
        web.get("/api/agy/models", api_agy_models),
        web.get("/api/mcp", api_mcp_get),
        web.post("/api/mcp/save", api_mcp_save),
        web.post("/api/mcp/toggle", api_mcp_toggle),
        web.delete("/api/mcp", api_mcp_delete),
        web.post("/api/mcp/test", api_mcp_test),
        web.post("/api/mcp/permission", api_mcp_permission),
        web.post("/api/agent/send", api_agent_send),
        web.post("/api/agent/key", api_agent_key),
        web.get("/api/agent/screen", api_agent_screen),
        web.post("/api/fs", api_fs),
        web.post("/api/upload", api_upload),
        web.get("/api/git/status", api_git_status),
        web.get("/api/git/branches", api_git_branches),
        web.get("/api/git/log", api_git_log),
        web.get("/api/git/show", api_git_show),
        web.post("/api/git/op", api_git_op),
        web.post("/api/git/credentials", api_git_credentials),
        web.post("/api/project/new", api_project_new),
        web.get("/lang/{name}", api_lang_get),
        web.get("/api/lang/{name}", api_lang_get),
        web.get("/ws/term", ws_term),
    ])
    import tgbot  # Telegram-мост; включается переменной TG_TOKEN
    tgbot.setup(app, sys.modules[__name__])
    if VENDOR.is_dir():
        app.router.add_static("/vendor", VENDOR)
    print(f"[webide] http://{HOST}:{PORT}  workspace={WORKSPACE}  vendor={'local' if VENDOR.is_dir() else 'CDN'}", flush=True)
    if GENERATED_PASS:
        print(f"[webide] AUTH_PASS не задан, сгенерирован: {AUTH_USER} / {AUTH_PASS}", flush=True)
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()