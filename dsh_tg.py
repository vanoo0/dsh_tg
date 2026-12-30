"""Телеграм-бот для DeepSeek Harness (DSH). Запуск: start.bat, настройки: config.json.

Сообщение владельца уходит в сессию работающей DSH (dsh web), ту же, что видна в её окне,
с выбранной там моделью. Ответ в чат отправляет этот скрипт, а не модель.
Нужен только Python 3.8+, без пакетов.
"""
import http.client, json, os, re, secrets, shutil, signal, socket, subprocess, sys, threading, time, uuid
import urllib.error, urllib.request
from urllib.parse import urlsplit
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIN = os.name == "nt"
HELP = ("Пишите задание обычным текстом.\n"
        "/sessions - список сессий DSH\n/use 2 - перейти в сессию номер 2 из списка\n/new - новая сессия\n"
        "/model - список моделей, /model 2 - выбрать вторую, /model glm - найти\n"
        "/stop - остановить задание и очистить очередь\n/status - что сейчас происходит")


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    print(line, flush=True)
    with open(HERE / "dsh_tg.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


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
        self.link_file, self.link_lock = home / "dsh-tg-link.txt", threading.Lock()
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
        return result["value"]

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


class TgError(Exception):
    def __init__(self, code, text, wait=0):
        super().__init__(f"{code} {text}")
        self.code, self.wait = code, wait


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.api = cfg.get("api", "https://api.telegram.org") + "/bot" + cfg["token"] + "/"
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.started, self.stopping, self.shown = 0.0, False, []
        self.state = {"offset": 0, "owner": None, "session": None, "title": "", "cookie": None,
                      "queue": [], "running": None, "outbox": []}
        self.state_file = HERE / "state.json"
        if self.state_file.exists():
            self.state.update(json.loads(self.state_file.read_text(encoding="utf-8")))
        self.code = None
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
        req = urllib.request.Request(self.api + method, json.dumps(args).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=wait) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:  # в тексте ошибки нет адреса с токеном
            try:
                body = json.loads(e.read())
            except ValueError:
                body = {}
            raise TgError(e.code, body.get("description", ""), (body.get("parameters") or {}).get("retry_after", 0)) from None

    def say(self, text):
        """Ставит ответ в сохраняемую очередь: обрыв связи или перезапуск его не теряет."""
        with self.lock:
            text = text.strip() or "(пустой ответ)"
            while text:
                cut = len(text)
                if cut > 3500:
                    cut = text.rfind("\n", 1000, 3500)
                    cut = 3500 if cut < 0 else cut
                part, text = text[:cut].strip(), text[cut:].strip()
                if part:
                    self.state["outbox"].append(part)
            self.save()
            self.wake.notify_all()

    def sender(self):
        delay = 2
        while True:
            with self.lock:
                while not self.state["outbox"] or not self.state["owner"]:
                    self.wake.wait()
                part, owner = self.state["outbox"][0], self.state["owner"]
            try:
                self.call("sendMessage", chat_id=owner, text=part)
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
        while self.state["running"] is job:
            try:
                self.call("sendChatAction", wait=5, chat_id=self.state["owner"], action="typing")
            except Exception:
                pass
            time.sleep(4)

    def look(self, job):
        """Ищет в журнале сессии своё сообщение и конец его хода. Возвращает ответ или None."""
        page = self.dsh.call("events", address={"kind": "session", "sessionId": job["session"]}, maxMessages=40 if job.get("seq") else 200)
        events = [r["event"] for r in page["records"]]
        for e in events:
            if e["type"] == "user/message" and (e["data"].get("source") or {}).get("rpcId") == job["id"]:
                with self.lock:
                    job["seq"] = e["seq"]
                    self.save()
        if not job.get("seq"):
            return None
        after = [e for e in events if e["seq"] > job["seq"]]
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
            try:
                if not sent:
                    if not job.get("session"):
                        if not self.state["session"]:
                            self.pick_session()
                        with self.lock:
                            job["session"] = self.state["session"]
                            self.save()
                    # Повтор с тем же requestId DSH принимает один раз, поэтому после сбоя он безопасен.
                    self.dsh.call("prompt", requestId=job["id"], sessionId=job["session"], mode="queue",
                                  content=[{"type": "text", "text": job["text"]}])
                    sent = True
                if self.stopping:
                    self.stopping = False
                    done = self.stop_job(job)
                    if done:
                        return done
                answer = self.look(job)
                if answer is not None:
                    return answer
                waits = bool(self.dsh.call("state", sessionId=job["session"]).get("pendingInput"))
                if waits and not asked:
                    self.say("DSH ждёт вашего ответа или разрешения в своём окне. Отсюда ответить нельзя, можно только /stop.")
                asked, offline = waits, False
            except (OSError, http.client.HTTPException) as e:
                if self.stopping and not sent:
                    self.stopping = False
                    return "Остановлено."
                if not offline:
                    log("Нет связи с DSH:", type(e).__name__, e)
                offline, sent = True, False
                self.dsh.ensure()
            time.sleep(1.5)

    def worker(self):
        while True:
            with self.lock:
                while not self.state["queue"] and not self.state["running"]:
                    self.wake.wait()
                if not self.state["running"]:
                    self.state["running"] = self.state["queue"].pop(0)
                    self.stopping = False
                    self.save()
                job, self.started = self.state["running"], time.time()
            threading.Thread(target=self.typing, args=(job,), daemon=True).start()
            log("Задание:", job["text"][:80].replace("\n", " "))
            try:
                if job["text"] == "/new":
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
                self.state["running"] = None
                self.say(answer)

    def show_sessions(self):
        try:
            self.shown = self.dsh.sessions()[:10]
            lines = [f"{i}. {title(s)}" + (" (выбрана)" if s["sessionId"] == self.state["session"] else "") for i, s in enumerate(self.shown, 1)]
            self.say("\n".join(lines) + "\n\nПерейти: /use номер" if lines else "Сессий пока нет.")
        except Exception as e:
            self.say(f"Не получилось прочитать сессии: {e or 'DSH требует вход'}")

    def show_models(self, number, word=""):
        try:
            ready, _ = self.dsh.models()
            session = self.state["session"]
            if number:
                if number > len(ready):
                    return self.say("Нет такого номера: /model")
                if not session:
                    return self.say("Сначала выберите сессию: /sessions или /new")
                self.dsh.call("selectModel", sessionId=session, **ready[number - 1])
                return self.say(f"Модель сессии: {ready[number - 1]['model']}. DSH запомнила её и для новых сессий.")
            now = next((model_of(x) for x in self.dsh.call("list")["items"] if x["sessionId"] == session), {})
            if not ready:
                return self.say("В этой DSH нет настроенных моделей. Откройте её окно, Settings → Models, и добавьте свою модель.")
            lines, group = [], None
            for i, m in enumerate(ready, 1):  # номера общие, поэтому годятся и после поиска
                if word not in (m["provider"] + " " + m["model"]).lower():
                    continue
                if m["provider"] != group:
                    group = m["provider"]
                    lines.append(f"\n{group}:")
                lines.append(f"{i}. {m['model']}" + (" - выбрана" if same(now, m) else ""))
            if self.dsh.failed:
                lines.append("\nНе ответили провайдеры: " + ", ".join(map(str, self.dsh.failed)))
            self.say("\n".join(lines) + "\n\nВыбрать: /model номер. Искать: /model часть названия" if lines else "Ничего не найдено: /model")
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
        command = text.lower().split("@")[0]
        if command in ("/start", "/help"):
            self.say(HELP)
        elif command == "/status":
            busy = f"Работаю {int((time.time() - self.started) / 60)} мин." if self.state["running"] else "Свободна."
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
            if self.state["running"]:
                self.stopping = True
            else:
                self.say("Сейчас заданий нет.")
        elif not text:
            self.say("Понимаю только текст. Файлы положите в папку проекта и напишите их имена.")
        elif text.startswith("/") and command != "/new":
            self.say("Неизвестная команда.\n" + HELP)
        else:
            if self.state["running"] is not None:
                self.say("Принято, выполню после текущего задания.")
            self.state["queue"].append({"id": "tg-" + uuid.uuid4().hex, "text": "/new" if command == "/new" else text})
            self.wake.notify_all()

    def new_code(self):
        self.code, self.tries = str(secrets.randbelow(10 ** 8)).zfill(8), 5
        print(f"\n>>> Отправьте боту этот код, чтобы стать владельцем: {self.code}\n", flush=True)

    def listen(self):
        quiet = False
        while True:
            try:
                updates = self.call("getUpdates", 70, offset=self.state["offset"], timeout=self.cfg.get("poll_sec", 50), allowed_updates=["message"])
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
        for job in (self.sender, self.worker):
            threading.Thread(target=job, daemon=True).start()
        try:
            self.listen()
        finally:
            self.dsh.close()


if __name__ == "__main__":
    config = load_config()
    guard = socket.socket()  # вторая копия на том же ПК не запустится
    try:
        guard.bind(("127.0.0.1", int(config.get("guard_port", 47831))))
    except OSError:
        sys.exit("Скрипт уже запущен в другом окне.")
    try:
        Bot(config).main()
    except KeyboardInterrupt:
        log("Остановлено с клавиатуры")
