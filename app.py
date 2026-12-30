"""
Точка входа collibri-moderator.

Под панелью:  python app.py
Автономно:    python app.py --once        — один опрос шины и штатный выход

Под панелью модуль:
  * слушает HTTP на PANEL_MODULE_PORT (см. web.py);
  * опрашивает шину: события discord.update (topics=["discord.update"])
    с курсором в data/state.json;
  * проверяет сообщения по правилам и действует через collibri-ds
    (/delete, /send, /guild/<g>/member/<u>/roles) и collibri-notify.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent
if str(MODULE_ROOT) not in sys.path:
    sys.path.insert(0, str(MODULE_ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import moderator as core  # noqa: E402

EXIT_OK = 0
EXIT_FAILED = 1
TOPICS = ["discord.update"]


class Api:
    """Мост между модератором и шиной."""

    def __init__(self) -> None:
        self._link = None
        try:
            from link import Link, LinkUnavailable  # noqa: F401
            self._link = Link(timeout=15.0)
            self._LinkUnavailable = LinkUnavailable
        except Exception:  # noqa: BLE001
            self._LinkUnavailable = Exception

    @property
    def link_ready(self) -> bool:
        return self._link is not None and bool(self._link.available)

    def log(self, message: str) -> None:
        print(f"[collibri-moderator] {message}", flush=True)

    def call(self, key: str, path: str, method: str = "POST", body=None, timeout: float = 15.0):
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.call(key, path, method=method, body=body, timeout=timeout)

    def events(self, since: int, limit: int = 100) -> dict:
        if not self.link_ready:
            raise RuntimeError("шина недоступна: нет PANEL_URL или PANEL_INTERNAL_TOKEN")
        return self._link.events(since=since, topics=TOPICS, limit=limit)


class StateFile:
    """Курсор событий шины: переживает перезапуск модуля."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.cursor = 0
        self._lock = threading.Lock()
        if path.exists():
            try:
                self.cursor = int(json.loads(path.read_text(encoding="utf-8")).get("cursor") or 0)
            except (OSError, ValueError, TypeError):
                self.cursor = 0

    def get(self) -> int:
        with self._lock:
            return self.cursor

    def set(self, value: int) -> None:
        with self._lock:
            if value == self.cursor:
                return
            self.cursor = int(value)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps({"cursor": self.cursor}), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError as error:
                print(f"[collibri-moderator] не удалось сохранить курсор: {error}", flush=True)


def poll_once(api, bot, state: StateFile) -> int:
    result = api.events(state.get())
    events = result.get("events") or []
    for event in events:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        try:
            handled = bot.handle_message(payload)
        except Exception as error:  # noqa: BLE001 — одно событие не роняет цикл
            api.log(f"событие #{event.get('id')} не обработано: {type(error).__name__}: {error}")
            continue
        if handled and handled.get("handled"):
            api.log(f"message #{event.get('id')}: действий {len(handled.get('actions') or [])}")
    state.set(int(result.get("cursor") or state.get()))
    if result.get("dropped"):
        api.log("часть событий discord.update потеряна: шина переполнена")
    return len(events)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    once = "--once" in argv
    poll_interval = 1.0
    try:
        poll_interval = float(os.getenv("MODERATOR_POLL", "1") or "1")
    except ValueError:
        poll_interval = 1.0
    poll_interval = min(60.0, max(0.2, poll_interval))

    api = Api()
    api.log(f"старт; шина {'доступна' if api.link_ready else 'недоступна (работаю автономно)'}")

    data_dir = Path(os.getenv("MODERATOR_DATA_DIR") or (MODULE_ROOT / "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    state = StateFile(data_dir / "state.json")

    try:
        bot = core.Moderator(data_dir, call=api.call, log=api.log)
    except Exception as error:  # noqa: BLE001
        api.log(f"не удалось загрузить настройки: {type(error).__name__}: {error}")
        return EXIT_FAILED

    if once:
        if not api.link_ready:
            api.log("режим --once: шина недоступна, обрабатывать нечего; штатный выход")
            return EXIT_OK
        try:
            count = poll_once(api, bot, state)
            api.log(f"режим --once: обработано событий {count}, курсор {state.get()}; штатный выход")
        except Exception as error:  # noqa: BLE001
            api.log(f"режим --once: шина не ответила ({type(error).__name__}: {error}); штатный выход")
        return EXIT_OK

    import web  # noqa: E402
    config = web.web_config()
    server = web.serve(api, bot, config)
    if server is not None:
        api.log(f"HTTP на http://{config['host']}:{config['port']}")
        api.log(f"правил: {bot.stats().get('rules')}")

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda signum, frame: (api.log(f"сигнал {signum} — останавливаюсь"),
                                                       stop.set()))
        except (ValueError, OSError):
            pass

    def poller() -> None:
        while not stop.is_set():
            if api.link_ready:
                try:
                    poll_once(api, bot, state)
                except Exception as error:  # noqa: BLE001 — шина не должна ронять модуль
                    api.log(f"опрос шины не удался: {type(error).__name__}: {error}")
            stop.wait(poll_interval)

    thread = threading.Thread(target=poller, name="moderator-poller", daemon=True)
    thread.start()
    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass

    api.log("остановлен штатно")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
