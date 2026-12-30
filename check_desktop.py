"""Проверяет, почему DSH Desktop не показывает сессии или не виден боту. Запуск: check_desktop.bat
Сама ничего не меняет. Если общий список проектов переведён в формат DSH 0.4, а приложение старше,
предлагает вернуть прежний формат и меняет файлы только после ответа «да», прежние файлы сохраняет рядом."""
import json, os, re, shutil, subprocess, sys, time
from pathlib import Path

WIN = os.name == "nt"
home = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")
workspace, schedule = home / "storages" / "workspace.json", home / "storages" / "schedule.json"


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def desktop_version():
    if os.environ.get("DSH_TG_DESKTOP_VERSION"):  # для проверки скрипта не на Windows
        return os.environ["DSH_TG_DESKTOP_VERSION"]
    if not WIN:
        return None
    import winreg
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\Uninstall", 0, winreg.KEY_READ | view) as base:
                    for i in range(winreg.QueryInfoKey(base)[0]):
                        try:
                            with winreg.OpenKey(base, winreg.EnumKey(base, i)) as key:
                                if str(winreg.QueryValueEx(key, "DisplayName")[0]).startswith("DeepSeek Harness"):
                                    return str(winreg.QueryValueEx(key, "DisplayVersion")[0])
                        except OSError:
                            pass
            except OSError:
                pass
    return None


def number(version):
    m = re.match(r"(\d+)\.(\d+)", version or "")
    return (int(m[1]), int(m[2])) if m else None


def running():
    """Имена запущенных программ, которые держат данные DSH; None = узнать не удалось."""
    if not WIN:
        return []
    try:
        script = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'DeepSeek Harness*' -or "
                  "($_.Name -eq 'node.exe' -and $_.CommandLine -match 'deepseek-ai.dsh') } | ForEach-Object { $_.Name }")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=60)
        return sorted(set(r.stdout.decode("utf-8", "replace").split("\r\n")) - {""}) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def old_workspace(data):
    """Формат 3 -> 2: папка проекта возвращается из таблицы environments в запись проекта."""
    places = data["tables"].get("environments", {})
    for item in data["tables"]["workspaces"].values():
        if "path" not in item:
            item["path"] = places[item.pop("defaultEnvironmentId")]["resources"][0]["path"]
    data["tables"].pop("environments", None)
    data["unit"]["version"] = 2
    return data


def old_schedule(data, paths):
    """Формат 3 -> 2: задание снова называет папку, а не номер проекта."""
    def walk(x):
        if isinstance(x, dict):
            if "workspaceId" in x:
                x["cwd"] = paths[x.pop("workspaceId")]
            x = list(x.values())
        for y in x if isinstance(x, list) else ():
            walk(y)
    walk(data["tables"])
    data["unit"]["version"] = 2
    return data


def restore(space, plan):
    new = {workspace: old_workspace(space)}
    if plan and plan["unit"]["version"] == 3:
        new[schedule] = old_schedule(plan, {k: v["path"] for k, v in space["tables"]["workspaces"].items()})
    mark = ".before-restore-" + time.strftime("%Y%m%d-%H%M%S")
    for path in new:
        shutil.copy2(path, path.with_name(path.name + mark))
    for path, data in new.items():
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    print("Готово. Прежние файлы сохранены рядом, в конце имени", mark)


def main():
    profile = home / "profiles" / "desktop"
    patch = profile / "cordis.patch.yml"
    text = patch.read_text(encoding="utf-8-sig", errors="replace") if patch.exists() else ""
    app = desktop_version()
    cli = read(Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@deepseek-ai" / "dsh" / "package.json") if WIN else None
    space, plan = read(workspace), read(schedule)
    form = space["unit"]["version"] if space else None
    logs = [p for p in (home / "sessions").glob("*/*") if p.is_dir()]
    copies = sorted(p.name for p in profile.glob("cordis.patch.yml.*"))
    print("Версия DSH Desktop:", app or "не определилась")
    print("Версия команды dsh:", cli["version"] if cli else "не найдена")
    print("Сессий на диске:", len(logs))
    print("Формат списка проектов:", form or "файла нет", "| проектов:", len(space["tables"]["workspaces"]) if space else 0)
    print("Плагин в профиле Desktop:", "подключён" if "dsh-tg-link" in text else "НЕ подключён")
    print("Файл ссылки для бота:", "есть" if (home / "dsh-tg-link.txt").exists() else "нет")
    print("Копии настроек профиля:", ", ".join(copies) or "нет")
    print()
    if any(".bak-" in x for x in copies) and "dsh-tg-link" not in text:
        print("Приложение запускали с отключением плагинов: настройки моделей лежат в копии .bak-, их можно вернуть.")
    if number(app) and number(app) < (0, 3):
        print("Для бота нужна DSH Desktop 0.3 или новее: обновите приложение.")
    if form != 3 or not number(app) or number(app) >= (0, 4):
        return print("Формат списка проектов подходит этой версии." if form and number(app) else "Причину по этим данным не определить.",
                     "Пришлите этот текст.")
    print(f"Причина найдена: DSH 0.4 перевела общий список проектов в новый формат, а Desktop {app} его не открывает.\n"
          "Сами сессии на месте. Лучший выход - обновить DSH Desktop до 0.4 или новее, тогда менять ничего не нужно.\n"
          "Если обновления нет, можно вернуть прежний формат. Сессии, в которых уже работала 0.4, старая версия может не открыть.")
    if input("Вернуть прежний формат сейчас? Напишите да или нет: ").strip().lower() not in ("да", "yes", "y"):
        return print("Ничего не изменено.")
    busy = running()
    if busy is None or busy:
        return print("Ничего не изменено. Сначала закройте DSH Desktop (значок в трее, Quit) и окна dsh:", ", ".join(busy or ["список программ не получен"]))
    try:
        restore(space, plan)
    except (KeyError, IndexError, TypeError) as e:
        return print("Ничего не изменено: файл устроен иначе, чем ожидалось:", repr(e))
    print("Не запускайте больше dsh web версии 0.4, пока не обновите приложение: она снова переведёт список.")


main()
