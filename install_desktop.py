"""Подключает плагин desktop-plugin к приложению DSH Desktop. Запуск: install_desktop.bat
Добавляет одну запись в <папка DSH>/profiles/desktop/cordis.patch.yml, прежний файл сохраняет рядом."""
import os, re, shutil, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
home = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")
patch = home / "profiles" / "desktop" / "cordis.patch.yml"
if not patch.parent.is_dir():
    sys.exit(f"Не найдена папка {patch.parent}. Запустите DSH Desktop один раз и повторите.")
old = patch.read_text(encoding="utf-8-sig") if patch.exists() else ""
if "dsh-tg-link" in old:
    sys.exit("Плагин уже подключён.")
if patch.exists():
    shutil.copy2(patch, patch.with_name("cordis.patch.yml.before-dsh-tg-" + time.strftime("%Y%m%d-%H%M%S")))
body = re.sub(r"(?m)^\[\][ \t]*(#.*)?$", "", old).rstrip()  # пустой список мешает добавить запись
if re.search(r"(?m)^[^\s#-]", body):
    sys.exit(f"Файл {patch} записан в необычном виде, изменять его не буду. Пришлите его начало без ключей.")
plugin = (HERE / "desktop-plugin" / "index.js").as_uri()
patch.write_text((body + "\n" if body else "") + f"- insert:\n    - id: dsh-tg-link\n      name: '{plugin}'\n", encoding="utf-8")
print("Готово. Полностью закройте DSH Desktop (значок в трее, Quit) и откройте снова.")
