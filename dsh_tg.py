"""Телеграм-бот для DeepSeek Harness (DSH). Запуск: start.bat, настройки: config.json.

Сообщение владельца уходит в сессию работающей DSH (dsh web), ту же, что видна в её окне,
с выбранной там моделью. Ответ в чат отправляет этот скрипт, а не модель.
Нужен только Python 3.8+, без пакетов.
"""
import base64, http.client, json, os, queue, re, secrets, shutil, signal, socket, ssl, subprocess, sys, threading, time, uuid
import urllib.error, urllib.request
from urllib.parse import quote, urlsplit
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIN = os.name == "nt"
HELP = ("Пишите задание обычным текстом.\n"
        "/sessions - список сессий DSH\n/use 2 - перейти в сессию номер 2 из списка\n/new - новая сессия\n"
        "/model - список моделей, /model 2 - выбрать вторую, /model glm - найти\n"
        "/file имя - прислать файл из папки проекта, /file без имени - что в ней есть\n"
        "/stop - остановить задание и очистить очередь\n/status - что сейчас происходит\n"
        "Файлы и фото тоже можно присылать: с подписью это сразу задание, без подписи бот спросит, что с ними делать.")
MB = 1024 * 1024
IMAGES = ((rb"\x89PNG\r\n", "image/png"), (rb"\xff\xd8\xff", "image/jpeg"), (rb"GIF8", "image/gif"), (rb"RIFF....WEBP", "image/webp"))


SCREEN = queue.Queue()


def screen():
    """Печатает журнал в окно. Выделение мышью в окне Windows останавливает печать, поэтому она в своём потоке."""
    while True:
        line = SCREEN.get()
        try:
            print(line, flush=True)
        except (OSError, ValueError):
            pass
        SCREEN.task_done()


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    with open(HERE / "dsh_tg.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")
    SCREEN.put(line)


def short(text):
    text = " ".join(text.split())
    return text if len(text) <= 80 else text[:79] + "…"


def load_config():
    path = HERE / "config.json"
    if not path.exists():
        sys.exit("Нет config.json: скопируйте config.example.json и заполните его.")
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    if not re.fullmatch(r"\d+:[\w-]+", cfg.get("token", "")):
        sys.exit("config.json: в token нужен токен отдельного бота из @BotFather.")
    if cfg.get("project") and not Path(cfg["project"]).is_dir():
        sys.exit("config.json: папка project не найдена: " + cfg["project"])
    cfg["dsh_url"] = cfg.get("dsh_url", "http://127.0.0.1:3080").rstrip("/")
    return cfg


APP_CLOSED = ("Приложение DSH Desktop закрыто или в нём не подключён плагин. Откройте приложение, подождите полминуты и повторите. "
              "Если не помогло, запустите install_desktop.bat и перезапустите приложение.")


class DshError(Exception):
    """DSH ответила отказом."""


class DshLogin(Exception):
    """DSH работает, но не пускает: нужна ссылка с токеном."""


class Dsh:
    """Локальный API работающей DSH."""

    def __init__(self, cfg, load, store):
        self.cfg, self.load, self.store = cfg, load, store
        self.url, self.proc, self.link = urlsplit(cfg["dsh_url"]), None, None
        home = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")
        self.link_file, self.link_lock, self.open_lock = home / "dsh-tg-link.txt", threading.Lock(), threading.Lock()
        # Есть профиль приложения DSH Desktop - работаем с приложением, dsh web не запускаем.
        self.desktop = cfg.get("desktop", (home / "profiles" / "desktop").is_dir())

    def http(self, method, path, body=None, cookie=None, wait=40):
        kind = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        conn = kind(self.url.hostname, self.url.port, timeout=wait)
        try:
            head = {"Content-Type": "application/json"}
            if cookie:
                head["Cookie"] = cookie
            conn.request(method, path, body, head)
            r = conn.getresponse()
            return r.status, r.getheader("Set-Cookie"), r.read()
        finally:
            conn.close()

    def call(self, name, **request):
        return self.remote("session/" + name, {"_request" if name == "list" else "request": request})

    def follow_desktop(self):
        """Адрес приложения меняется при каждом его запуске, новую ссылку пишет плагин desktop-plugin."""
        with self.link_lock:
            try:
                link = self.link_file.read_text(encoding="utf-8").strip()
            except OSError:
                raise DshError(APP_CLOSED) from None
            if link != self.link:
                self.url = urlsplit(link)
                if not self.login(link):
                    raise DshError(APP_CLOSED)
                self.link = link

    def remote(self, method, args):
        if self.desktop:
            self.follow_desktop()
        body = json.dumps({"type": "client-request", "rpcId": uuid.uuid4().hex, "method": method, "payload": {"args": args}})
        status, _, raw = self.http("POST", "/api/" + method, body, self.load())
        if status == 401:
            raise DshLogin()
        if status != 200:
            raise DshError(f"DSH не поддерживает {method} (HTTP {status}), нужна версия 0.2.2 или новее")
        result = json.loads(raw)["result"]
        if not result["ok"]:
            raise DshError(result["error"].get("message") or result["error"].get("code"))
        return result.get("value")

    def login(self, link):
        """Меняет ссылку из окна DSH на cookie: он живёт 30 дней и переживает перезапуск DSH."""
        m = re.search(r"[?&]token=([\w-]+)", link or "")
        if not m:
            return False
        try:
            status, cookie, _ = self.http("GET", "/?token=" + m.group(1), wait=10)
        except (OSError, http.client.HTTPException):
            return False  # порт ещё не отвечает
        if status != 303 or not cookie:
            return False
        self.store(cookie.split(";")[0])
        return True

    def read_output(self, proc):
        with open(HERE / "dsh_web.log", "w", encoding="utf-8") as f:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace")
                if "token=" in line:
                    self.link = line
                f.write(re.sub(r"token=[\w-]+", "token=***", line))
                f.flush()

    def ensure(self):
        """Подключается к DSH, а если она не запущена, запускает её. DshLogin = нужна ссылка от человека."""
        try:
            return self.call("list")
        except OSError:
            if self.desktop:
                self.link = None
                raise DshError(APP_CLOSED) from None
        except DshLogin:
            if self.link and self.login(self.link):
                return self.call("list")
            raise
        exe = shutil.which(self.cfg.get("dsh") or "dsh")
        if not exe:
            raise DshError("DSH не запущена, а команда dsh не найдена. Запустите DSH сами.")
        if not self.proc or self.proc.poll() is not None:
            log("DSH не запущена, запускаю", exe)
            self.link = None
            self.proc = subprocess.Popen([exe, "web", "--port", str(self.url.port or 80)], cwd=self.cfg.get("project") or str(Path.home()),
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=not WIN)
            threading.Thread(target=self.read_output, args=(self.proc,), daemon=True).start()
        until = time.time() + float(self.cfg.get("start_sec", 180))
        while time.time() < until:
            if self.link and self.login(self.link):
                return self.call("list")
            if self.proc.poll() is not None:
                break
            time.sleep(0.5)
        code = self.proc.poll()
        self.close()  # иначе недозапущенная DSH останется и займёт порт
        time.sleep(0.5)
        tail = (HERE / "dsh_web.log").read_text(encoding="utf-8", errors="replace").strip()[-1500:]
        raise DshError(("DSH не напечатала ссылку для входа за отведённое время" if code is None else f"DSH закрылась при запуске, код {code}")
                       + ". Её вывод (dsh_web.log):\n" + (tail or "(пусто)"))

    def find_app(self):
        """Путь к приложению DSH Desktop или его ярлыку."""
        if self.cfg.get("app"):
            return self.cfg["app"] if Path(self.cfg["app"]).exists() else None
        if not WIN:
            return None
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):  # приложение само записывает себя для ссылок dsh://
            try:
                command = winreg.QueryValue(root, r"Software\Classes\dsh\shell\open\command")
            except OSError:
                continue
            exe = re.match(r'"([^"]+\.exe)"|(\S+\.exe)', command or "", re.I)
            if exe and Path(exe[1] or exe[2]).is_file():
                return exe[1] or exe[2]
        links = [x for base in ("APPDATA", "ProgramData") if os.environ.get(base)
                 for x in (Path(os.environ[base]) / "Microsoft/Windows/Start Menu/Programs").rglob("*.lnk")
                 if re.match(r"(deepseek harness|dsh desktop)", x.stem, re.I)]
        return str(min(links, key=lambda x: len(x.stem))) if links else None

    def open_app(self, say, stopped=lambda: False):
        """Если приложение Desktop закрыто, открывает его и ждёт подключения. False = владелец остановил ожидание."""
        if not self.desktop:
            return True
        with self.open_lock:
            try:
                self.call("list")
                return True
            except (OSError, http.client.HTTPException):
                self.link = None
            except DshError as e:
                if str(e) != APP_CLOSED:
                    raise
            app = self.find_app() if self.cfg.get("open_app", True) else None
            if not app:
                raise DshError(APP_CLOSED)
            log("Открываю приложение DSH:", app)
            say("DSH закрыта, открываю приложение. Это может занять минуту.")
            # Через Проводник: иначе DSH станет дочерней программой бота и закроется при его перезапуске.
            subprocess.Popen(["explorer.exe", app] if WIN else [app], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=not WIN)
            until = time.time() + float(self.cfg.get("start_sec", 180))
            while time.time() < until:
                if stopped():
                    return False
                time.sleep(1)
                try:
                    self.call("list")
                    log("DSH подключена: приложение Desktop")
                    return True
                except (OSError, http.client.HTTPException, DshError, DshLogin):
                    self.link = None
            raise DshError("Открыл приложение DSH, но подключиться к нему не получилось. Посмотрите его окно: возможно, оно ждёт вас "
                           "или обновляется. Если там всё в порядке, запустите install_desktop.bat и перезапустите приложение.")

    def close(self):
        """Закрывает только ту DSH, которую запустил этот скрипт."""
        if not self.proc or self.proc.poll() is not None:
            return
        if WIN:  # dsh.cmd запускает node, поэтому нужно всё дерево процессов
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(self.proc.pid, signal.SIGTERM)

    def models(self):
        """Модели, готовые к работе: те, что DSH показывает в своём списке выбора."""
        found = self.remote("models/catalog", {})
        ready = [{"provider": g["id"], "model": m["id"]} for g in found["groups"] for m in g["models"]]
        self.failed = [f.get("name") or f.get("id") or f.get("provider") or "?" for f in found.get("failures") or []]
        return ready, found.get("default") or {}

    def sessions(self):
        items = [s for s in self.call("list")["items"] if not s.get("blank") and s.get("origin") != "subagent"]
        return sorted(items, key=lambda s: -s["updatedAt"])


def model_of(s):
    used = ((s.get("projections") or {}).get("values") or {}).get("modelSelection") or {}
    return used.get("next") or used.get("lastUsed") or {}


def same(a, b):
    return bool(a) and (a.get("provider"), a.get("model")) == (b.get("provider"), b.get("model"))


def title(s):
    return ((s.get("projections") or {}).get("values") or {}).get("title") or s["sessionId"]


def safe_name(name):
    """Имя файла из Телеграма без путей и знаков, недопустимых в Windows."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    stem, dot, end = name.rpartition(".")
    stem, end = (stem, dot + end[:15]) if dot else (name, "")
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", stem or end):
        stem = "_" + stem
    return (stem[:80] + end) or "file"


def attached(m):
    """Вложение из сообщения Телеграма или None."""
    if m.get("photo"):
        f, name = max(m["photo"], key=lambda p: p.get("width", 0) * p.get("height", 0)), ".jpg"
    else:
        # у GIF есть и animation, и document с тем же файлом
        kinds = {"animation": ".mp4", "document": "", "video": ".mp4", "audio": ".mp3", "voice": ".ogg", "video_note": ".mp4"}
        kind = next((k for k in kinds if m.get(k)), None)
        if not kind:
            return None
        f, name = m[kind], kinds[kind]
    name = f.get("file_name") or time.strftime("%Y%m%d_%H%M%S", time.localtime(m.get("date"))) + f"_{m.get('message_id', 0)}{name}"
    return {"file": f["file_id"], "name": safe_name(name), "size": f.get("file_size") or 0, "group": m.get("media_group_id")}


def doing(events):
    """Одной строкой, чем DSH занята: по событиям хода после сообщения владельца."""
    done = {e["data"]["message"].get("toolCallId") for e in events if e["type"] == "tool/result"}
    calls = [e["data"] for e in events if e["type"] == "tool/call"]
    now = next((c for c in reversed(calls) if c.get("callId") not in done), None)
    if not now:
        return "думает над ответом" + (f", команд выполнено: {len(calls)}" if calls else "")
    try:
        args = json.loads(now["arguments"]) if isinstance(now.get("arguments"), str) else now.get("arguments") or {}
        detail = next((str(args[k]) for k in ("command", "file_path", "path", "pattern", "query", "url", "description") if args.get(k)), "")
    except (ValueError, AttributeError, TypeError):
        detail = ""
    return f"{now.get('name')} {' '.join(detail.split())[:200]}".strip()


class Feed:
    """Поток событий DSH (WebSocket): по нему она присылает вопросы и запросы разрешений."""

    def __init__(self, dsh):
        url, self.buf, self.part = dsh.url, b"", b""
        self.sock = socket.create_connection((url.hostname, url.port or (443 if url.scheme == "https" else 80)), 10)
        try:
            if url.scheme == "https":
                self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=url.hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET /api/remote.mux HTTP/1.1\r\nHost: {url.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nCookie: {dsh.load() or ''}\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buf:
                self.more()
            head, self.buf = self.buf.split(b"\r\n\r\n", 1)
            if b" 101 " not in head.split(b"\r\n")[0] + b" ":
                raise OSError("DSH не открыла поток событий: " + head.split(b"\r\n")[0].decode("latin-1"))
            self.send(1, json.dumps({"type": "open", "streamId": "tg", "endpoint": "$events", "payload": {"args": {}}}).encode())
        except BaseException:
            self.close()
            raise

    def more(self):
        data = self.sock.recv(65536)
        if not data:
            raise OSError("DSH закрыла поток событий")
        self.buf += data

    def send(self, kind, data):
        size = len(data)
        head = bytes([0x80 | kind]) + (bytes([0x80 | size]) if size < 126 else b"\xfe" + size.to_bytes(2, "big"))
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def frame(self):
        """Один кадр из накопленного или None, если он ещё не пришёл целиком."""
        if len(self.buf) < 2:
            return None
        size, start = self.buf[1] & 127, 2
        if size > 125:
            start = 4 if size == 126 else 10
            if len(self.buf) < start:
                return None
            size = int.from_bytes(self.buf[2:start], "big")
        if len(self.buf) < start + size:
            return None
        first, data = self.buf[0], self.buf[start:start + size]
        self.buf = self.buf[start + size:]
        return first & 128, first & 15, data

    def read(self, wait):
        """Ждёт до wait секунд и возвращает пришедшие события."""
        found, until = [], time.time() + wait
        while True:
            got = self.frame()
            if got:
                last, kind, data = got
                if kind == 8:
                    raise OSError("DSH закрыла поток событий")
                if kind == 9:
                    self.send(10, data)
                if kind > 2:
                    continue
                self.part += data
                if last:
                    message, self.part = json.loads(self.part), b""
                    if message["type"] != "item":
                        raise OSError("DSH прервала поток событий")
                    if message["value"]["type"] != "emit":  # остальные уведомления боту не нужны
                        found.append(message["value"])
                continue
            left = until - time.time()
            if found or left <= 0:
                return found
            self.sock.settimeout(left)
            try:
                self.more()
            except (socket.timeout, ssl.SSLWantReadError):
                return found
            finally:
                self.sock.settimeout(10)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def arguments(value, call):
    """Находит в событиях сессии аргументы вызова инструмента с номером call."""
    if isinstance(value, dict):
        if call in (value.get("id"), value.get("callId"), value.get("toolCallId")):
            for name in ("arguments", "args", "input"):
                if value.get(name):
                    return value[name]
        value = list(value.values())
    for x in value if isinstance(value, list) else ():
        found = arguments(x, call)
        if found:
            return found
    return None


class TgError(Exception):
    def __init__(self, code, text, wait=0):
        super().__init__(f"{code} {text}")
        self.code, self.wait = code, wait


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        host = cfg.get("api", "https://api.telegram.org")
        self.api, self.files = host + "/bot" + cfg["token"] + "/", host + "/file/bot" + cfg["token"] + "/"
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.started, self.stopping, self.shown = 0.0, False, []
        self.moved, self.last = 0.0, None  # когда в сессии задания появилось последнее событие и его номер
        self.step, self.warned, self.menu = "", None, None  # чем занята DSH, о какой тишине сказано, показанные модели
        self.state = {"offset": 0, "owner": None, "session": None, "title": "", "cookie": None,
                      "queue": [], "running": None, "outbox": [], "files": []}
        self.state_file = HERE / "state.json"
        if self.state_file.exists():
            self.state.update(json.loads(self.state_file.read_text(encoding="utf-8")))
        self.code = None
        self.feed, self.feed_after, self.asks = None, 0.0, {}  # вопросы DSH по номеру события, первый показан в чате
        self.dsh = Dsh(cfg, lambda: self.state["cookie"], self.keep_cookie)

    # --- состояние и Телеграм ---
    def save(self):  # вызывать под self.lock
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

    def keep_cookie(self, value):
        with self.lock:
            self.state["cookie"] = value
            self.save()

    def call(self, method, wait=20, **args):
        return self.post(method, json.dumps(args).encode(), "application/json", wait)

    def post(self, method, body, kind, wait):
        req = urllib.request.Request(self.api + method, body, {"Content-Type": kind})
        try:
            with urllib.request.urlopen(req, timeout=wait) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:  # в тексте ошибки нет адреса с токеном
            try:
                body = json.loads(e.read())
            except ValueError:
                body = {}
            raise TgError(e.code, body.get("description", ""), (body.get("parameters") or {}).get("retry_after", 0)) from None

    def say(self, text, keys=None):
        """Ставит ответ в сохраняемую очередь: обрыв связи или перезапуск его не теряет. keys = кнопки под ним."""
        with self.lock:
            text = text.strip() or "(пустой ответ)"
            while text:
                cut = len(text)
                if cut > 3500:
                    cut = text.rfind("\n", 1000, 3500)
                    cut = 3500 if cut < 0 else cut
                part, text = text[:cut].strip(), text[cut:].strip()
                if part:
                    self.state["outbox"].append(part if text or not keys else {"text": part, "keys": keys})
            self.save()
            self.wake.notify_all()

    def sender(self):
        delay = 2
        while True:
            with self.lock:
                while not self.state["outbox"] or not self.state["owner"]:
                    self.wake.wait()
                part, owner = self.state["outbox"][0], self.state["owner"]
            extra = {}
            if isinstance(part, dict):
                keys, wide = [{"text": t, "callback_data": d} for t, d in part["keys"]], 2 if len(part["keys"]) > 10 else 1
                extra = {"reply_markup": {"inline_keyboard": [keys[i:i + wide] for i in range(0, len(keys), wide)]}}
                part = part["text"]
            try:
                self.call("sendMessage", chat_id=owner, text=part, **extra)
            except Exception as e:
                code = getattr(e, "code", 0)
                if code != 400:  # 400 = Телеграм не примет этот текст никогда, остальное повторяем
                    log("Ответ не ушёл, повторю:", type(e).__name__, e)
                    time.sleep(max(delay, getattr(e, "wait", 0)))
                    delay = min(delay * 2, 60)
                    continue
                log("Телеграм отклонил сообщение:", e, "| текст:", part)
            delay = 2
            with self.lock:
                self.state["outbox"].pop(0)
                self.save()

    # --- работа с сессией DSH ---
    def attach(self, session, name):
        with self.lock:
            self.state["session"], self.state["title"] = session, name
            self.save()

    def new_session(self):
        """Новая сессия с папкой и моделью прежней. Возвращает строки о проекте и модели для ответа в чат."""
        known = self.dsh.sessions()
        old = next((x for x in known if x["sessionId"] == self.state["session"]), known[0] if known else {})
        cwd = self.cfg.get("project") or old.get("cwd")
        place, note = {}, "\nВ приложении она появится после первого сообщения, внизу списка, вне проектов."
        if cwd:
            place = {"cwd": str(Path(cwd))}
            try:  # с одной папкой сессия не попадает в проект; для папки уже известного проекта DSH вернёт его же
                project = self.dsh.remote("workspace/create", {"request": {"path": place["cwd"]}})["workspace"]
                place = {"workspaceId": project["workspaceId"]}
                note = f"\nПроект: {project['title']}. В приложении сессия появится после первого сообщения."
            except (DshError, KeyError) as e:
                log("Проект для папки не найден:", e)
        made = self.dsh.call("create", **place)["sessionId"]
        self.attach(made, "новая")
        try:
            ready, default = self.dsh.models()
        except DshError as e:
            log("Список моделей недоступен:", e)
            return note
        if not ready:
            return note + ("\nВ этой DSH нет настроенных моделей. Откройте её окно, Settings → Models, добавьте свою модель, "
                    "потом выберите её здесь: /model")
        # Модель прежней сессии, затем по умолчанию, затем единственная готовая.
        for want in [model_of(old)] + [model_of(x) for x in known] + [default] + (ready if len(ready) == 1 else []):
            if any(same(want, m) for m in ready):
                if not same(want, default):
                    self.dsh.call("selectModel", sessionId=made, **want)
                return note + "\nМодель: " + want["model"]
        return note + "\nМодель не выбрана, выберите: /model"

    def pick_session(self):
        """Первое сообщение без выбранной сессии идёт в ту, где работали последней."""
        last = self.dsh.sessions()
        if last:
            self.attach(last[0]["sessionId"], title(last[0]))
            self.say(f"Работаю в сессии «{title(last[0])}». Другая: /sessions, новая: /new")
        else:
            note = self.new_session().strip()
            if note:
                self.say(note)

    def typing(self, job):
        """Пока идёт задание: «печатает…» и одно обновляемое сообщение о ходе работы. В конце оно удаляется."""
        begin, shown, pause = time.time(), None, 0.0
        while self.state["running"] is job:
            try:
                self.call("sendChatAction", wait=5, chat_id=self.state["owner"], action="typing")
                text = (f"Работаю {int((time.time() - begin) / 60)} мин.\n"
                        + ("Жду вашего ответа." if self.asks else "Сейчас: " + self.step if self.step else "DSH задание ещё не начала."))
                if self.cfg.get("progress", True) and time.time() - begin > 12 and time.time() > pause and text != shown and self.state["running"] is job:
                    if job.get("note"):
                        self.call("editMessageText", wait=5, chat_id=self.state["owner"], message_id=job["note"], text=text)
                    else:
                        made = self.call("sendMessage", wait=5, chat_id=self.state["owner"], text=text, disable_notification=True)
                        with self.lock:
                            job["note"] = made["message_id"]
                            self.save()
                    shown = text
            except TgError as e:
                if e.code == 400:
                    shown = text  # сообщение уже такое же или удалено владельцем
                pause = time.time() + e.wait
            except Exception:
                pass
            time.sleep(4)
        if job.get("note"):
            try:
                self.call("deleteMessage", chat_id=self.state["owner"], message_id=job["note"])
            except Exception as e:
                log("Сообщение о ходе работы не удалено:", type(e).__name__, e)

    def tray(self):
        """Состояние для значка в трее. Пишет поверх файла: замену открытого файла Windows не разрешает."""
        old = None
        while True:
            job = self.state["running"]
            new = json.dumps({"mode": "ask" if job and self.asks else "work" if job else "on", "text": short(job["text"]) if job else ""})
            if new != old:
                try:
                    (HERE / "status.json").write_text(new, encoding="utf-8")
                    old = new
                except OSError:
                    pass
            time.sleep(1)

    def look(self, job):
        """Ищет в журнале сессии своё сообщение и конец его хода. Возвращает ответ или None."""
        page = self.dsh.call("events", address={"kind": "session", "sessionId": job["session"]}, maxMessages=40 if job.get("seq") else 200)
        events = [r["event"] for r in page["records"]]
        last = max(events, key=lambda e: e["seq"], default=None)
        if last and last["seq"] != self.last:
            self.last, self.moved = last["seq"], max(self.started, last.get("time", 0) / 1000)
        for e in events:
            if e["type"] == "user/message" and (e["data"].get("source") or {}).get("rpcId") == job["id"]:
                with self.lock:
                    job["seq"] = e["seq"]
                    self.save()
        if not job.get("seq"):
            return None
        after = [e for e in events if e["seq"] > job["seq"]]
        self.step = doing(after)
        end = next((e for e in after if e["type"] == "turn/end"), None)
        if not end:
            return None
        answer = ""
        for e in after:
            if e["type"] == "assistant/message" and e["seq"] < end["seq"]:
                text = "".join(b.get("text", "") for b in e["data"]["message"]["content"] if b.get("type") == "text").strip()
                answer = text or answer
        reason = end["data"].get("reason") or {}
        if reason.get("kind") == "completed":
            return answer or "DSH закончила без текста ответа."
        if reason.get("kind") == "aborted":
            return "Остановлено." + (f"\n\nПоследний ответ:\n{answer}" if answer else "")
        error = reason.get("error")
        error = error.get("message") if isinstance(error, dict) else error
        hint = ("\n\nМодель этой сессии здесь не настроена. Выберите свою: /model"
                if re.search("no API key|no adapter registered", str(error)) else "")
        return f"DSH не закончила задание: {error or reason.get('kind') or 'причина не указана'}{hint}"

    # --- вопросы DSH ---
    def watch(self, job, wait):
        """Принимает вопросы DSH к своей сессии и передаёт ей готовые ответы. False = потока событий нет."""
        if not self.feed:
            if time.time() < self.feed_after:
                time.sleep(wait)
                return False
            try:
                self.feed = Feed(self.dsh)
            except OSError as e:
                log("Поток событий DSH недоступен:", e)
                self.feed_after = time.time() + 15
                return False
        try:
            events = self.feed.read(wait)
        except (OSError, ValueError, KeyError) as e:
            log("Поток событий DSH прервался:", e)
            self.hang_up()
            return False
        for e in events:
            if e["type"] == "ready":
                self.client = e["clientId"]
                for ask in self.asks.values():  # открытые вопросы DSH сейчас пришлёт снова
                    ask["lost"] = time.time()
            elif e["type"] == "cancel":
                self.drop(e["eventId"])
            elif e["type"] == "waterfall" and e["agentId"] == job["session"] and e["event"] in ("approval/request", "user-questions/request"):
                if e["eventId"] in self.asks:
                    self.asks[e["eventId"]]["lost"] = None
                    continue
                ask = {"id": e["eventId"], "request": e["request"], "allow": e["event"] == "approval/request",
                       "answers": [], "names": [], "done": None, "lost": None}
                if ask["allow"]:
                    ask["what"] = self.what(job, e["request"])
                with self.lock:
                    self.asks[ask["id"]] = ask
                    if len(self.asks) == 1:
                        self.show(ask)
        for ask in list(self.asks.values()):
            if ask["lost"]:
                if time.time() - ask["lost"] > 5:
                    self.drop(ask["id"])
            elif ask["done"] is not None:
                try:
                    self.dsh.remote("$events/result", {"clientId": self.client, "eventId": ask["id"],
                                                       "outcome": {"kind": "result", "value": ask["done"]}})
                except DshError as e:  # поток сменился: откроем новый и отправим ещё раз
                    log("Ответ на вопрос не принят, повторю:", e)
                    self.hang_up()
                    return True
                self.drop(ask["id"], "Передано DSH: " + "; ".join(ask["names"]))
        return True

    def hang_up(self):
        if self.feed:
            self.feed.close()
        self.feed = None

    def drop(self, number, note="Вопрос снят: на него ответили в окне DSH или вышло время."):
        with self.lock:
            first = next(iter(self.asks), None)
            if self.asks.pop(number, None) and first == number:
                self.say(note)
                if self.asks:
                    self.show(next(iter(self.asks.values())))

    def what(self, job, request):
        """Что именно просят разрешить: команда или аргументы инструмента целиком."""
        try:
            page = self.dsh.call("events", address={"kind": "session", "sessionId": job["session"]}, maxMessages=40)
            args = arguments(page["records"], request["callId"]) if request.get("callId") else None
        except (DshError, KeyError):
            args = None
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        if isinstance(args, dict):
            return "\n".join(f"{k}: {v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
        return args

    def show(self, ask):
        key, q = ask["id"][:8], ask["request"]
        if ask["allow"]:
            text = f"DSH просит разрешение: {q.get('toolName')}\n" + (q.get("reason") or "")
            keys = [("Разрешить один раз", key + ":0:y"), ("Отклонить", key + ":0:n")]
            if not ask["what"] or len(ask["what"]) > 10000:  # вслепую не разрешаем
                keys.pop(0)
                return self.say(text + "\n\nПоказать действие целиком не получилось. Посмотрите его и разрешите в окне DSH.", keys)
            return self.say(f"{text}\n\n{ask['what']}", keys)
        n = len(ask["answers"])
        item, total = q["questions"][n], len(q["questions"])
        options, fixed = item.get("options") or [], (item.get("intent") or {}).get("kind") == "approval"
        lines = ["DSH спрашивает" + (f" ({n + 1} из {total})" if total > 1 else "") + ":", item["question"], item.get("detail") or "", ""]
        lines += [f"{i}. {o['label']}" + (f" - {o['description']}" if o.get("description") else "") for i, o in enumerate(options, 1)]
        many = item.get("multiSelect") and options
        lines += ["", "Нажмите кнопку." if fixed else "Напишите номера через запятую или свой ответ." if many else
                  "Нажмите кнопку или напишите свой ответ." if options else "Напишите ответ сообщением."]
        keys = [] if many else [(f"{i}. {o['label']}"[:60], f"{key}:{n}:{i - 1}") for i, o in enumerate(options, 1)]
        self.say(re.sub(r"\n{3,}", "\n\n", "\n".join(lines)), keys + ([] if fixed else [("Пропустить", f"{key}:{n}:s")]))

    def take(self, ask, picked, custom=None):
        """Записывает ответ на текущий вопрос; после последнего отдаёт весь набор в watch."""
        item = ask["request"]["questions"][len(ask["answers"])]
        ask["answers"].append(dict({"id": item["id"], "selected": picked}, **({"custom": custom} if custom else {})))
        ask["names"].append(custom or ", ".join(picked) or "пропущено")
        if len(ask["answers"]) == len(ask["request"]["questions"]):
            ask["done"] = {"answers": ask["answers"]}
        else:
            self.show(ask)

    def on_text(self, text):
        """Сообщение, пока DSH ждёт ответа. False = вопроса нет, это обычное задание."""
        ask = next(iter(self.asks.values()), None)
        if not ask or ask["done"] is not None:
            return False
        item = None if ask["allow"] else ask["request"]["questions"][len(ask["answers"])]
        kind = item and (item.get("intent") or {}).get("kind")
        if ask["allow"] or kind == "approval":
            self.say("DSH ждёт разрешения. Ответьте кнопкой под запросом или остановите задание: /stop")
            return True
        options = [o["label"] for o in item.get("options") or []]
        numbers = [int(x) for x in re.findall(r"\d+", text)] if re.fullmatch(r"[\d\s,.;]+", text) else []
        if not kind and numbers and all(1 <= x <= len(options) for x in numbers) and (item.get("multiSelect") or len(numbers) == 1):
            self.take(ask, [options[x - 1] for x in dict.fromkeys(numbers)])
        else:
            self.take(ask, [], text)
        return True

    def on_button(self, query):
        """Кнопка привязана к своему вопросу: нажатие под старым сообщением ничего не решает."""
        if (query.get("from") or {}).get("id") != self.state["owner"] or self.state["owner"] is None:
            return
        key, n, choice = (str(query.get("data")).split(":") + ["", ""])[:3]
        ask, note = next(iter(self.asks.values()), None), "Этот вопрос уже закрыт"
        if key == "s":
            note = "Принято"
            threading.Thread(target=self.use, args=(n,), daemon=True).start()
        elif key == "m":
            note = "Список устарел, отправьте /model ещё раз"
            if self.menu and self.menu[0] == n and self.menu[1] == self.state["session"]:
                note = "Принято"
                threading.Thread(target=self.choose_model, args=(self.menu[1], self.menu[2][int(choice)]), daemon=True).start()
        elif key == "f":
            note = "Файлы уже не ждут задания"
            if self.state["files"]:
                note = "Хорошо"
                self.state["files"].clear()
                self.say("Файлы не понадобятся, забыл о них.")
        elif ask and ask["done"] is None and ask["id"][:8] == key and n == str(len(ask["answers"])):
            note = "Принято"
            if ask["allow"]:
                ask["done"] = "allowed-once" if choice == "y" else "rejected"
                ask["names"] = ["разрешено один раз" if choice == "y" else "отклонено"]
            else:
                self.take(ask, [] if choice == "s" else [ask["request"]["questions"][int(n)]["options"][int(choice)]["label"]])
        threading.Thread(target=self.close_button, args=(query, note), daemon=True).start()

    def close_button(self, query, note):
        try:
            self.call("answerCallbackQuery", callback_query_id=query["id"], text=note)
            self.call("editMessageReplyMarkup", chat_id=self.state["owner"], message_id=query["message"]["message_id"])
        except Exception as e:
            log("Кнопка не убрана:", type(e).__name__, e)

    # --- файлы ---
    def folder(self):
        """Папка проекта выбранной сессии."""
        items = self.dsh.call("list")["items"]
        known = self.dsh.sessions() if not self.state["session"] else []
        now = next((x for x in items if x["sessionId"] == self.state["session"]), known[0] if known else {})
        cwd = now.get("cwd") or self.cfg.get("project")
        if not cwd or not Path(cwd).is_dir():
            raise DshError("Не нашёл папку проекта этой сессии.")
        return Path(cwd).resolve()

    def on_file(self, m, f):
        """Файл с подписью - задание, без подписи - ждёт следующего сообщения. Альбом приходит отдельными сообщениями."""
        caption, group = (m.get("caption") or "").strip(), f["group"]
        if f["size"] > 20 * MB:
            return self.say(f"Файл {f['name']} больше 20 МБ, Телеграм не отдаёт такие ботам. Положите его в папку проекта сами.")
        job = next((j for j in self.state["queue"] if group and j.get("group") == group), None)
        if job:
            job["files"].append(f)
            job["after"] = time.time() + 2
            return
        waiting = self.state["files"]
        same_group = [x for x in waiting if group and x["group"] == group]
        if caption:
            self.state["files"] = [x for x in waiting if x not in same_group]
            return self.add_job(caption, same_group + [f], group)
        waiting.append(f)
        if not same_group:
            self.say(f"Получил: {f['name']}. Что с этим сделать? Следующее сообщение с заданием уйдёт в DSH вместе с файлом.",
                     [("Файл не нужен", "f:drop")])

    def add_job(self, text, files=(), group=None):
        job = {"id": "tg-" + uuid.uuid4().hex, "text": text}
        if files:
            job.update(files=list(files), group=group, after=time.time() + 2 if group else 0)
        if self.state["running"] is not None:
            self.say("Принято, выполню после текущего задания.")
        self.state["queue"].append(job)
        self.wake.notify_all()

    def download(self, f, folder):
        error = None
        for _ in range(3):
            try:
                path = self.call("getFile", file_id=f["file"])["file_path"]
                with urllib.request.urlopen(self.files + quote(path), timeout=60) as answer:
                    data = answer.read(21 * MB)
                break
            except Exception as e:
                error = e
                time.sleep(2)
        else:
            raise DshError(f"Не удалось скачать {f['name']} из Телеграма: {type(error).__name__} {error}")
        try:
            folder.mkdir(exist_ok=True)
            if not (folder / ".gitignore").exists():  # присланное не попадёт в git проекта
                (folder / ".gitignore").write_text("*\n", encoding="utf-8")
            stem, end, n = Path(f["name"]).stem, Path(f["name"]).suffix, 1
            while True:
                path = folder / (f["name"] if n == 1 else f"{stem} ({n}){end}")
                try:
                    with open(path, "xb") as out:
                        out.write(data)
                    return str(path)
                except FileExistsError:
                    n += 1
        except OSError as e:
            raise DshError(f"Не удалось сохранить {f['name']}: {e}") from None

    def prompt(self, job):
        """Отправляет задание в DSH. Повтор с тем же requestId она принимает один раз, поэтому после сбоя он безопасен."""
        text, pictures = job["text"], []
        for f in job.get("files") or []:
            if not f.get("path"):
                path = self.download(f, self.folder() / "telegram")
                with self.lock:
                    f["path"] = path
                    self.save()
            path = Path(f["path"])
            data = path.read_bytes() if path.is_file() and path.stat().st_size <= 4 * MB else b""
            kind = next((k for start, k in IMAGES if re.match(start, data, re.S)), None)
            if kind:
                pictures.append({"type": "image", "mediaType": kind, "name": path.name, "data": base64.b64encode(data).decode()})
        if job.get("files"):
            text += "\n\nФайлы, присланные через Телеграм, лежат на этом компьютере:\n" + "\n".join("- " + f["path"] for f in job["files"])
        send = dict(requestId=job["id"], sessionId=job["session"], mode="queue")
        content = [{"type": "text", "text": text}]
        if pictures and not job.get("blind"):
            try:
                return self.dsh.call("prompt", content=content + pictures, **send)
            except DshError as e:
                log("DSH не приняла картинку:", e)
                job["blind"] = True
                self.say(f"Саму картинку модель этой сессии не увидит, DSH получила только путь к файлу. Причина: {e}")
        self.dsh.call("prompt", content=content, **send)

    def send_file(self, name):
        try:
            self.dsh.open_app(self.say)
            self.say_file(name)
        except Exception as e:
            log("Файл не отправлен:", type(e).__name__, e)
            self.say(f"Не получилось отправить файл: {e or 'DSH требует вход'}")

    def say_file(self, name):
        root = self.folder()
        path = (root / name.strip('"')).resolve()
        if path != root and root not in path.parents:
            return self.say(f"Этот файл вне папки проекта {root}. Отправляю только из неё.")
        if not path.exists():
            found, until = [], time.time() + 10
            for top, folders, names in os.walk(root):
                folders[:] = [d for d in folders if not d.startswith(".") and d != "node_modules"]
                found += [Path(top) / n for n in names if n.lower() == path.name.lower()]
                if len(found) > 10 or time.time() > until:
                    break
            if len(found) != 1:
                return self.say("Таких файлов несколько, напишите путь:\n" + "\n".join(f"/file {x.relative_to(root)}" for x in found[:10])
                                if found else f"Не нашёл {name} в папке {root}")
            path = found[0].resolve()
            if root not in path.parents:
                return self.say("Этот файл на самом деле лежит вне папки проекта, не отправляю.")
        if path.is_dir():
            names = sorted((x.name + ("/" if x.is_dir() else "") for x in path.iterdir()), key=lambda x: (not x.endswith("/"), x.lower()))
            return self.say(f"{path}\n\n" + "\n".join(names[:50]) + (f"\n…и ещё {len(names) - 50}" if len(names) > 50 else "")
                            + "\n\nПрислать файл: /file имя")
        home = self.dsh.link_file.parent.resolve()
        if path in (HERE / "config.json", HERE / "state.json") or home in path.parents:
            return self.say("В этом файле ключи или вход в DSH, в чат его не отправляю.")
        size = path.stat().st_size
        if not size or size > 50 * MB:
            return self.say("Файл пустой." if not size else "Файл больше 50 МБ, Телеграм не примет его от бота.")
        edge = uuid.uuid4().hex
        title_ = path.name.replace('"', "_").replace("\n", "_")
        body = (f'--{edge}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{self.state["owner"]}\r\n'
                f'--{edge}\r\nContent-Disposition: form-data; name="document"; filename="{title_}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{edge}--\r\n".encode()
        self.post("sendDocument", body, "multipart/form-data; boundary=" + edge, 300)

    def stop_job(self, job):
        """Останавливает своё задание, не трогая чужой ход, запущенный из окна DSH."""
        if job.get("seq"):
            self.dsh.call("cancel", sessionId=job["session"])
            return None
        for item in self.dsh.call("state", sessionId=job["session"]).get("queue") or []:
            if item.get("rpcId") == job["id"]:
                self.dsh.call("updateQueue", sessionId=job["session"], itemId=item["id"], action={"kind": "remove"})
                return "Остановлено, задание убрано из очереди DSH."
        self.stopping = True  # задание как раз начинается, повторим на следующем круге
        return None

    def run_job(self, job):
        sent = asked = offline = False
        while True:
            live = False
            try:
                if not sent:
                    if not job.get("session"):
                        if not self.state["session"]:
                            self.pick_session()
                        with self.lock:
                            job["session"] = self.state["session"]
                            self.save()
                    self.prompt(job)
                    sent = True
                live = self.watch(job, 1.5)
                if self.stopping:
                    self.stopping = False
                    done = self.stop_job(job)
                    if done:
                        return done
                answer = self.look(job)
                if answer is not None:
                    return answer
                waits = bool(self.dsh.call("state", sessionId=job["session"]).get("pendingInput"))
                if waits and not asked and not live:
                    self.say("DSH ждёт вашего ответа или разрешения в своём окне. Отсюда ответить нельзя, можно только /stop.")
                asked, offline = waits and not live, False
                quiet = (time.time() - self.moved) / 60
                if 0 < self.cfg.get("silent_min", 10) <= quiet and not waits and not self.asks and self.warned != self.last:
                    self.warned = self.last
                    self.say(f"DSH молчит {int(quiet)} мин.\n" + (f"Сейчас: {self.step}" if job.get("seq") else "Задание она ещё не начала, возможно, сессия занята другим.")
                             + "\nЭто может быть долгая команда или зависание. Посмотрите сессию в окне DSH. Остановить: /stop")
            except (OSError, http.client.HTTPException) as e:
                if self.stopping and not sent:
                    self.stopping = False
                    return "Остановлено."
                if not offline:
                    log("Нет связи с DSH:", type(e).__name__, e)
                offline, sent = True, False
                self.hang_up()
                self.dsh.ensure()
                time.sleep(1.5)

    def progress(self):
        """Что с текущим заданием, для /status."""
        job, now = self.state["running"], time.time()
        if not job:
            return "Свободна."
        step = ("DSH его выполняет" if job.get("seq") else "DSH его ещё не начала") + (
            f", последнее событие в сессии {int((now - self.moved) / 60)} мин. назад")
        return f"Работаю {int((now - self.started) / 60)} мин.\nЗадание: «{short(job['text'])}»\n{step}." + (f"\nСейчас: {self.step}" if self.step else "")

    def worker(self):
        old = self.state["running"]  # осталось от прошлого запуска
        while True:
            with self.lock:
                while not self.state["running"] and (not self.state["queue"] or self.state["queue"][0].get("after", 0) > time.time()):
                    self.wake.wait(0.5 if self.state["queue"] else None)  # альбому даём прийти целиком
                if not self.state["running"]:
                    self.state["running"] = self.state["queue"].pop(0)
                    self.stopping = False
                    self.save()
                job, self.started = self.state["running"], time.time()
                self.moved, self.last, self.step, self.warned = self.started, None, "", None
            threading.Thread(target=self.typing, args=(job,), daemon=True).start()
            log("Продолжаю задание:" if job is old else "Задание:", short(job["text"]))
            if job is old:
                self.say(f"Бот перезапущен. Продолжаю задание, которое не успел закончить: «{short(job['text'])}»\nОтменить его и очередь: /stop")
            try:
                if not self.dsh.open_app(self.say, lambda: self.stopping):
                    answer = "Остановлено."
                elif job["text"] == "/new":
                    self.dsh.ensure()
                    answer = "Начата новая сессия." + self.new_session()
                else:
                    answer = self.run_job(job)
            except DshLogin:
                answer = "DSH требует вход. Перезапустите start.bat и вставьте в окно ссылку, которую напечатала DSH."
            except Exception as e:
                log("Сбой:", type(e).__name__, e)
                answer = f"Не получилось: {e}\n\nЕсли сессия недоступна, выберите другую: /sessions или /new"
            with self.lock:
                self.hang_up()
                self.asks.clear()
                self.state["running"] = None
                self.say(answer)

    def show_sessions(self):
        try:
            self.dsh.open_app(self.say)
            self.shown = self.dsh.sessions()[:10]
            lines = [f"{i}. {title(s)}" + (" (выбрана)" if s["sessionId"] == self.state["session"] else "") for i, s in enumerate(self.shown, 1)]
            keys = [(f"{i}. {title(s)}"[:60], "s:" + s["sessionId"]) for i, s in enumerate(self.shown, 1) if len(s["sessionId"]) < 60]
            self.say("\n".join(lines) + "\n\nНажмите кнопку или напишите /use номер" if lines else "Сессий пока нет.", keys)
        except Exception as e:
            self.say(f"Не получилось прочитать сессии: {e or 'DSH требует вход'}")

    def use(self, session):
        try:
            self.dsh.open_app(self.say)
            found = next((s for s in self.dsh.sessions() if s["sessionId"] == session), None)
            if not found:
                return self.say("Этой сессии уже нет. Список: /sessions")
            self.attach(session, title(found))
            self.say(f"Следующие сообщения пойдут в сессию «{title(found)}».")
        except Exception as e:
            self.say(f"Не получилось: {e or 'DSH требует вход'}")

    def choose_model(self, session, m):
        try:
            self.dsh.open_app(self.say)
            self.dsh.call("selectModel", sessionId=session, **m)
            self.say(f"Модель сессии: {m['model']}. DSH запомнила её и для новых сессий.")
        except Exception as e:
            self.say(f"Не получилось: {e or 'DSH требует вход'}")

    def show_models(self, number, word=""):
        try:
            self.dsh.open_app(self.say)
            ready, _ = self.dsh.models()
            session = self.state["session"]
            if number:
                if number > len(ready):
                    return self.say("Нет такого номера: /model")
                if not session:
                    return self.say("Сначала выберите сессию: /sessions или /new")
                return self.choose_model(session, ready[number - 1])
            now = next((model_of(x) for x in self.dsh.call("list")["items"] if x["sessionId"] == session), {})
            if not ready:
                return self.say("В этой DSH нет настроенных моделей. Откройте её окно, Settings → Models, и добавьте свою модель.")
            lines, group, keys, stamp = [], None, [], uuid.uuid4().hex[:8]
            for i, m in enumerate(ready, 1):  # номера общие, поэтому годятся и после поиска
                if word not in (m["provider"] + " " + m["model"]).lower():
                    continue
                if m["provider"] != group:
                    group = m["provider"]
                    lines.append(f"\n{group}:")
                lines.append(f"{i}. {m['model']}" + (" - выбрана" if same(now, m) else ""))
                keys.append((f"{i}. {m['model']}"[:60], f"m:{stamp}:{i - 1}"))
            if self.dsh.failed:
                lines.append("\nНе ответили провайдеры: " + ", ".join(map(str, self.dsh.failed)))
            self.menu = (stamp, session, ready)
            more = f" Кнопки есть для первых 60 моделей из {len(keys)}." if len(keys) > 60 else ""
            self.say("\n".join(lines) + f"\n\nВыбрать: кнопка или /model номер. Искать: /model часть названия.{more}" if keys
                     else "Ничего не найдено: /model", keys[:60] if session else None)
        except Exception as e:
            self.say(f"Не получилось: {e or 'DSH требует вход'}")

    # --- входящие сообщения ---
    def on_message(self, m):
        who, private = (m.get("from") or {}).get("id"), (m.get("chat") or {}).get("type") == "private"
        text = (m.get("text") or "").strip()
        if not private or not who:
            return
        if self.state["owner"] is None:
            if self.code and secrets.compare_digest(text.encode(), self.code.encode()):
                self.state["owner"], self.code = who, None
                log("Владелец подтверждён, id", who)
                self.say("Подключено.\n" + HELP)
            else:
                log("Неверный код от id", who)
                self.tries -= 1
                if self.tries <= 0:
                    self.new_code()
            return
        if who != self.state["owner"]:
            log("Чужое сообщение пропущено, id", who)
            return
        f = attached(m)
        if f:
            return self.on_file(m, f)
        file = re.fullmatch(r"(?is)/file(?:@\w+)?(?:\s+(.*))?", text)
        if file:
            threading.Thread(target=self.send_file, args=(file[1] or "",), daemon=True).start()
            return
        command = text.lower().split("@")[0]
        if command in ("/start", "/help"):
            self.say(HELP)
        elif command == "/status":
            busy = self.progress()
            busy += "\nDSH ждёт вашего ответа." if self.asks else ""
            busy += f"\nФайлов ждёт задания: {len(self.state['files'])}" if self.state["files"] else ""
            self.say(f"{busy}\nВ очереди: {len(self.state['queue'])}\nСессия: {self.state['title'] or 'выберется по первому сообщению'}")
        elif command == "/sessions":
            threading.Thread(target=self.show_sessions, daemon=True).start()
        elif re.fullmatch(r"/model(\s.*|\d+)?", command):
            rest = command[6:].strip()
            args = (int(rest), "") if rest.isdecimal() else (0, rest)
            threading.Thread(target=self.show_models, args=args, daemon=True).start()
        elif re.fullmatch(r"/use\s*\d+", command):
            n = int(re.sub(r"\D", "", command))
            if 1 <= n <= len(self.shown):
                self.attach(self.shown[n - 1]["sessionId"], title(self.shown[n - 1]))
                self.say(f"Следующие сообщения пойдут в сессию «{self.state['title']}».")
            else:
                self.say("Нет такого номера. Сначала /sessions")
        elif command == "/stop":
            self.state["queue"].clear()
            self.state["files"].clear()
            self.asks.clear()
            if self.state["running"]:
                self.stopping = True
            else:
                self.say("Сейчас заданий нет.")
        elif not text:
            self.say("Понимаю текст, фото и файлы, а такие сообщения нет.")
        elif text.startswith("/") and command != "/new":
            self.say("Неизвестная команда.\n" + HELP)
        elif command == "/new" or not self.on_text(text):
            if command == "/new":
                self.add_job("/new")
            else:
                files, self.state["files"] = self.state["files"], []
                self.add_job(text, files)

    def new_code(self):
        self.code, self.tries = str(secrets.randbelow(10 ** 8)).zfill(8), 5
        print(f"\n>>> Отправьте боту этот код, чтобы стать владельцем: {self.code}\n", flush=True)

    def listen(self):
        quiet = False
        while True:
            try:
                updates = self.call("getUpdates", 70, offset=self.state["offset"], timeout=self.cfg.get("poll_sec", 50), allowed_updates=["message", "callback_query"])
                if quiet:
                    log("Связь с Телеграмом восстановлена")
                quiet = False
            except Exception as e:
                code = getattr(e, "code", 0)
                if code == 401:
                    sys.exit("Телеграм не принял токен, проверьте config.json.")
                if not quiet:
                    log("Токен уже слушает другая программа, нужен отдельный бот" if code == 409 else "Нет связи с Телеграмом:", type(e).__name__, e)
                quiet = True
                time.sleep(max(5, getattr(e, "wait", 0)))
                continue
            for u in updates:
                with self.lock:
                    try:
                        if u.get("callback_query"):
                            self.on_button(u["callback_query"])
                        else:
                            self.on_message(u.get("message") or {})
                    except Exception as e:
                        log("Сообщение не обработано:", type(e).__name__, e)
                    self.state["offset"] = u["update_id"] + 1
                    self.save()

    def connect_dsh(self):
        while True:
            try:
                self.dsh.ensure()
                return log("DSH подключена:", "приложение Desktop" if self.dsh.desktop else self.cfg["dsh_url"])
            except DshLogin:
                print("\nDSH уже запущена. Вставьте ссылку вида " + self.cfg["dsh_url"] + "/?token=..., которую она напечатала при запуске,\n"
                      "или закройте ту DSH и нажмите Enter: скрипт запустит её сам.", flush=True)
                link = input("> ").strip()
                if link and not self.dsh.login(link):
                    print("Ссылка не подошла.", flush=True)
            except DshError as e:
                if self.dsh.desktop:  # приложение можно открыть и позже
                    return log(e)
                sys.exit(str(e))

    def main(self):
        self.connect_dsh()
        with self.lock:
            if self.cfg.get("owner"):
                self.state["owner"] = int(self.cfg["owner"])
            if self.state["owner"] is None:
                self.new_code()
            self.save()
        news = HERE / "updated.txt"  # оставляет значок в трее после обновления
        if news.exists():
            self.say("Бот обновлён:\n" + "\n".join("- " + x for x in news.read_text(encoding="utf-8").splitlines()[-10:]))
            news.unlink()
        for job in (self.sender, self.worker) + ((self.tray,) if os.environ.get("DSH_TG_TRAY") else ()):
            threading.Thread(target=job, daemon=True).start()
        try:
            self.listen()
        finally:
            self.dsh.close()


def start():
    config = load_config()
    guard = socket.socket()  # вторая копия на том же ПК не запустится
    try:
        guard.bind(("127.0.0.1", int(config.get("guard_port", 47831))))
    except OSError:
        sys.exit("Скрипт уже запущен: в другом окне или скрыто, со значком в трее.")
    Bot(config).main()


if __name__ == "__main__":
    threading.Thread(target=screen, daemon=True).start()
    try:
        start()
    except KeyboardInterrupt:
        log("Остановлено с клавиатуры")
    except SystemExit as e:  # причина нужна и в журнале: при запуске из трея окна нет
        log(e.code)
        sys.exit(1)
    except Exception as e:
        log("Бот остановился из-за ошибки:", type(e).__name__, e)
        raise
    finally:
        until = time.time() + 1  # дать окну допечатать, но не ждать замершее
        while SCREEN.unfinished_tasks and time.time() < until:
            time.sleep(0.05)
