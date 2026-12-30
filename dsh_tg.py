"""Телеграм-бот для DeepSeek Harness (DSH). Запуск: start.bat, настройки: config.json.

Сообщение владельца -> dsh --profile headless --json (текст через stdin) -> итоговый ответ в чат.
Ответ отправляет этот скрипт, а не модель. Нужен только Python 3.8+, без пакетов.
"""
import json, os, re, secrets, shutil, signal, socket, subprocess, sys, threading, time
import urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
WIN = os.name == "nt"
HELP = ("Пишите задание обычным текстом.\n"
        "/new - новый диалог\n/stop - остановить задание и очистить очередь\n/status - что сейчас происходит")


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
    project = Path(cfg.get("project", "")).resolve()
    if not cfg.get("project") or not project.is_dir():
        sys.exit("config.json: папка project не найдена: " + str(cfg.get("project")))
    # DSH может писать в project, поэтому скрипт и токен не должны лежать внутри неё.
    if project == HERE or project in HERE.parents:
        sys.exit("config.json: папка project не должна содержать папку этого скрипта.")
    cfg["project"] = str(project)
    dsh = shutil.which(cfg.get("dsh") or "dsh")
    if not dsh:
        sys.exit("Команда dsh не найдена. Установите: npm install -g @deepseek-ai/dsh")
    cfg["dsh"] = dsh
    return cfg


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
        self.proc, self.started, self.stopped = None, 0.0, None
        self.state = {"offset": 0, "owner": None, "session": None, "queue": [], "running": None, "outbox": []}
        self.state_file = HERE / "state.json"
        if self.state_file.exists():
            self.state.update(json.loads(self.state_file.read_text(encoding="utf-8")))
        self.code = None

    # --- состояние и Телеграм ---
    def save(self):  # вызывать под self.lock
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.state_file)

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

    # --- запуск DSH ---
    def kill(self, why):
        with self.lock:
            proc = self.proc
            if not proc or proc.poll() is not None:
                return False
            self.stopped = why
        if WIN:  # dsh.cmd запускает node, поэтому нужно всё дерево процессов
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return True

    def typing(self, proc):
        while proc.poll() is None:
            try:
                self.call("sendChatAction", wait=5, chat_id=self.state["owner"], action="typing")
            except Exception:
                pass
            try:
                proc.wait(4)
            except subprocess.TimeoutExpired:
                pass

    def run_dsh(self, text):
        cmd = [self.cfg["dsh"], "--profile", "headless", "--json",
               "--permission-mode", self.cfg.get("permission_mode", "workspace-write"), "--approval-policy", "never"]
        with self.lock:
            if self.state["session"]:
                cmd += ["--session-id", self.state["session"]]
        limit = float(self.cfg.get("timeout_min", 30))
        final, error = None, ""
        with open(HERE / "dsh_stderr.log", "w+b") as err:
            with self.lock:
                if self.state["running"] is None:  # /stop успел раньше запуска
                    return "Остановлено."
                self.stopped, self.started = None, time.time()
                proc = self.proc = subprocess.Popen(cmd, cwd=self.cfg["project"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                    stderr=err, start_new_session=not WIN)
            timer = threading.Timer(limit * 60, self.kill, [f"Остановлено: прошло {limit:g} мин."])
            timer.daemon = True
            timer.start()
            threading.Thread(target=self.typing, args=(proc,), daemon=True).start()
            try:
                try:
                    proc.stdin.write(text.encode("utf-8"))
                    proc.stdin.close()
                except OSError:
                    pass  # dsh уже вышел, причина будет ниже
                for raw in proc.stdout:
                    try:
                        event = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("type")
                    if kind == "session" and re.fullmatch(r"[\w.:-]+", str(event.get("sessionId", ""))):
                        with self.lock:
                            self.state["session"] = event["sessionId"]
                            self.save()
                    elif kind == "final":
                        final = event
                    elif kind == "error":
                        error = str(event.get("message", ""))
                code = proc.wait()
            finally:
                timer.cancel()
            err.seek(0)
            tail = err.read().decode("utf-8", "replace").strip()[-600:]
        if self.stopped:
            return self.stopped
        answer = str((final or {}).get("text") or "").strip()
        reason = ((final or {}).get("reason") or {}).get("kind")
        if code == 0 and reason == "completed":
            return answer or "DSH закончила без текста ответа."
        log("Ошибка DSH, код", code, "причина", reason, "|", error, "|", tail)
        return (f"DSH не закончила задание (код {code}).\n{error or tail or 'Причина не указана.'}"
                + (f"\n\nПоследний ответ:\n{answer}" if answer else "")
                + "\n\nЕсли ошибка повторяется, начните новый диалог: /new")

    def worker(self):
        while True:
            with self.lock:
                while not self.state["queue"]:
                    self.wake.wait()
                text = self.state["running"] = self.state["queue"].pop(0)
                self.save()
            if text == "/new":
                with self.lock:
                    self.state["session"] = None
                answer = "Начат новый диалог."
            else:
                log("Задание:", text[:80].replace("\n", " "))
                try:
                    answer = self.run_dsh(text)
                except Exception as e:
                    log("Сбой запуска:", type(e).__name__, e)
                    answer = f"Не удалось запустить DSH: {e}"
            with self.lock:
                self.proc, self.state["running"] = None, None
                self.say(answer)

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
            busy = f"Работаю {int((time.time() - self.started) / 60)} мин." if self.proc else "Свободна."
            self.say(f"{busy}\nВ очереди: {len(self.state['queue'])}\nДиалог: {self.state['session'] or 'новый'}\nПапка: {self.cfg['project']}")
        elif command == "/stop":
            self.state["queue"].clear()
            had = self.state["running"] is not None
            if had and not self.proc:
                self.state["running"] = None
            if had:
                threading.Thread(target=self.kill, args=("Остановлено.",), daemon=True).start()
            else:
                self.say("Сейчас заданий нет.")
        elif not text:
            self.say("Понимаю только текст. Файлы положите в папку проекта и напишите их имена.")
        elif text.startswith("/") and command != "/new":
            self.say("Неизвестная команда.\n" + HELP)
        else:
            if self.state["running"] is not None:
                self.say("Принято, выполню после текущего задания.")
            self.state["queue"].append("/new" if command == "/new" else text)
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

    def main(self):
        with self.lock:
            lost, self.state["running"] = self.state["running"], None
            if self.cfg.get("owner"):
                self.state["owner"] = int(self.cfg["owner"])
            if self.state["owner"] is None:
                self.new_code()
            if lost and lost != "/new":  # само не повторяем: часть действий могла уже выполниться
                self.say("Скрипт перезапущен, это задание прервано и не повторяется:\n" + lost[:300])
            self.save()
        log("Запущено. Папка:", self.cfg["project"], "| dsh:", self.cfg["dsh"])
        for job in (self.sender, self.worker):
            threading.Thread(target=job, daemon=True).start()
        try:
            self.listen()
        finally:
            self.kill("Скрипт закрыт.")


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
