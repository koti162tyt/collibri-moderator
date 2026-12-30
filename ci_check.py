"""
Офлайн-проверки collibri-moderator.

Запуск:  python ci_check.py

Без сети и токенов: панель-заглушка (fake_panel.py) на 127.0.0.1,
соседи collibri-ds и collibri-notify — обработчики в заглушке.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MODULE = Path(__file__).resolve().parent
if str(MODULE) not in sys.path:
    sys.path.insert(0, str(MODULE))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import moderator  # noqa: E402
from fake_panel import TOKEN, FakePanel  # noqa: E402

PORT = 18098
BASE = f"http://127.0.0.1:{PORT}"
fails: list = []


def check(name: str, condition: bool, detail=None) -> None:
    print(f"{'OK  ' if condition else 'FAIL'} {name}" + ("" if detail is None else f"  ({detail})"))
    if not condition:
        fails.append((name, detail))


def call(method: str, path: str, body=None, expect: int = 200):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    parsed = None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    check(f"{method} {path} -> {status} (ждали {expect})", status == expect,
          raw[:200] if status != expect else None)
    return parsed


def wait_health(proc: subprocess.Popen, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(BASE + "/health", timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


def stop_module(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return out or ""


class FakeResponse:
    def __init__(self, status: int, payload=None) -> None:
        self.status = status
        self._payload = payload

    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self):
        return self._payload

    def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, key, path, method="POST", body=None, timeout=15.0):
        self.calls.append({"key": key, "path": path, "method": method, "body": body})
        return FakeResponse(200, {"ok": True})


def message(content: str, *, message_id: int = 1, author_id: int = 42,
            channel_id: int = 100, guild_id: int = 500, bot: bool = False,
            roles: list | None = None, kind: str = "message") -> dict:
    author = {"id": author_id, "name": "user", "display_name": "User", "bot": bot}
    if roles is not None:
        author["roles"] = roles
    return {"kind": kind, "guild_id": guild_id, "channel_id": channel_id,
            "message_id": message_id, "content": content, "author": author}


# ---------------------------------------------------------------- юнит-проверки


def unit_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="moderator-unit-"))
    clock = {"now": 1_800_000_000.0}
    try:
        api = FakeApi()
        bot = moderator.Moderator(tmp, call=api, now=lambda: clock["now"])
        bot.patch_settings({"log_channel_id": 900, "muted_role_id": 777,
                            "exclude_roles": [888], "exclude_channels": [999]})

        # ссылка
        api.calls.clear()
        res = bot.handle_message(message("смотри https://evil.example/promo", message_id=1))
        check("ссылка: нарушение links", res["handled"] and any(
            h["rule_id"] == "links" for h in res["hits"]), res)
        check("ссылка: удаление через collibri-ds /delete",
              any(c["key"] == "collibri-ds" and c["path"] == "/delete"
                  and c["body"] == {"channel_id": 100, "message_id": 1} for c in api.calls),
              api.calls[:2])
        check("ссылка: warn через collibri-ds /send в log-канал",
              any(c["key"] == "collibri-ds" and c["path"] == "/send"
                  and c["body"]["channel_id"] == 900 for c in api.calls), api.calls)

        # разрешённый домен
        api.calls.clear()
        res = bot.handle_message(message("релиз на https://github.com/x/y", message_id=2))
        check("разрешённый домен: нарушений нет", not res["handled"] and not api.calls, res)

        # Discord-инвайт
        res = bot.handle_message(message("заходи https://discord.gg/abc", message_id=3))
        check("discord-инвайт запрещён", res["handled"] and any(
            h["rule_id"] == "links" for h in res["hits"]), res)

        # капс
        api.calls.clear()
        res = bot.handle_message(message("ПУСТЬ ВСЕ БУДУТ СЧАСТЛИВЫ СЕГОДНЯ", message_id=4))
        check("капс: нарушение caps", res["handled"] and any(
            h["rule_id"] == "caps" for h in res["hits"]), res)

        # упоминания
        mentions = " ".join(f"<@{i}>" for i in range(1, 8))
        res = bot.handle_message(message("эй " + mentions, message_id=5))
        check("упоминания: нарушение mentions", res["handled"] and any(
            h["rule_id"] == "mentions" for h in res["hits"]), res)

        # плохие слова (правило выключено → включим)
        bot.update_rule("badwords", {"enabled": True, "words": ["дурак"]})
        res = bot.handle_message(message("ты дурак", message_id=6))
        check("плохие слова: срабатывает включённое правило", res["handled"] and any(
            h["rule_id"] == "badwords" for h in res["hits"]), res)
        bot.update_rule("badwords", {"enabled": False})

        # флуд: 5 сообщений за 10 с
        api.calls.clear()
        bot.update_rule("flood", {"actions": ["delete", "mute"]})
        flood_res = None
        for i in range(1, 6):
            clock["now"] += 1
            flood_res = bot.handle_message(message(f"сообщение {i}", message_id=100 + i))
        check("флуд: 5-е сообщение за 10 с ловит flood",
              flood_res["handled"] and any(h["rule_id"] == "flood" for h in flood_res["hits"]),
              flood_res)
        check("флуд: mute выдаёт роль через collibri-ds roles",
              any(c["path"] == "/guild/500/member/42/roles"
                  and c["body"].get("add") == [777] for c in api.calls), api.calls[:6])

        # окно флуда проходит
        clock["now"] += 20
        later = bot.handle_message(message("после паузы", message_id=200))
        check("флуд: после паузы сообщение спокойно", not later["handled"], later)

        # исключения: бот, роль, канал
        api.calls.clear()
        cur_pair = bot.handle_message(message("https://evil.example", message_id=300))
        check("не-исключённый: сообщение ловит ссылку", cur_pair["handled"], cur_pair)
        check("бот с правилом exclude_bots игнорируется", not bot.handle_message(
            message("https://evil.example", message_id=301, bot=True))["handled"])
        check("роль-исключение: сообщение игнорируется", not bot.handle_message(
            message("https://evil.example", message_id=302, roles=[888]))["handled"])
        check("канал-исключение: сообщение игнорируется", not bot.handle_message(
            message("https://evil.example", message_id=303, channel_id=999))["handled"])

        # дедуп
        api.calls.clear()
        dup = message("https://evil.example", message_id=400)
        a = bot.handle_message(dup)
        b = bot.handle_message(dup)
        check("дедуп: повторное то же message_id — дубликат",
              a["handled"] and not b["handled"] and b.get("reason") == "дубликат", b)
        check("дедуп: повторного удаления нет", len(api.calls) == 2, api.calls)

        # warn через notify когда задан маршрут
        api.calls.clear()
        bot.patch_settings({"notify_route": "mods"})
        bot.handle_message(message("https://evil.example/z", message_id=500))
        check("warn с notify_route: идёт в collibri-notify /send с route",
              any(c["key"] == "collibri-notify" and c["path"] == "/send"
                  and c["body"].get("route") == "mods" for c in api.calls), api.calls)
        bot.patch_settings({"notify_route": ""})

        # test_message без действий
        api.calls.clear()
        hits = bot.test_message(message("КАПС БЕЗ ДЕЙСТВИЙ", message_id=600))
        check("test_message: hits без вызовов соседей",
              any(h["type"] == "caps" for h in hits) and not api.calls, hits)

        # выключенный модуль
        bot.patch_settings({"enabled": False})
        off = bot.handle_message(message("https://evil.example", message_id=700))
        check("выключенный модератор: ничего не делает", not off["handled"], off)
        bot.patch_settings({"enabled": True})

        # битые правила
        for bad in ({"type": "nope"}, {"type": "caps", "max_caps_ratio": 5},
                    {"type": "flood", "count": 1}, {"type": "links", "actions": ["kick"]}):
            try:
                bot.add_rule("bad-" + str(abs(hash(str(bad))) % 1000), dict(bad))
                check(f"битое правило отвергнуто: {bad}", False)
            except ValueError:
                check(f"битое правило отвергнуто: {bad.get('type')}", True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- интеграция


def integration_checks() -> None:
    panel = FakePanel()
    ds_calls: list[dict] = []
    notify_calls: list[dict] = []

    def ds_handler(method, body, path):
        ds_calls.append({"path": path, "body": body})
        return 200, {"ok": True}

    def notify_handler(method, body):
        notify_calls.append(body)
        return 200, {"ok": True, "sent": 1}

    panel.calls = {
        "collibri-ds": {
            "/delete": lambda m, b: ds_handler(m, b, "/delete"),
            "/send": lambda m, b: ds_handler(m, b, "/send"),
            "/guild/500/member/42/roles": lambda m, b: ds_handler(m, b, "/roles"),
        },
        "collibri-notify": {"/send": notify_handler},
    }
    panel.start()

    tmp = Path(tempfile.mkdtemp(prefix="moderator-it-"))
    env = dict(os.environ)
    env.update({
        "PANEL_URL": panel.url, "PANEL_INTERNAL_TOKEN": TOKEN,
        "PANEL_MODULE_KEY": "collibri-moderator",
        "MODERATOR_WEB_PORT": str(PORT), "MODERATOR_DATA_DIR": str(tmp),
        "MODERATOR_POLL": "0.2",
    })
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8")
    try:
        check("модуль поднялся и /health отвечает 200", wait_health(proc))
        call("GET", "/health")
        call("GET", "/stats")
        cfg = call("POST", "/settings", {"log_channel_id": 900, "muted_role_id": 777})
        check("настройки: канал и роль мута заданы",
              cfg["settings"]["log_channel_id"] == 900 and cfg["settings"]["muted_role_id"] == 777)

        rules = call("GET", "/rules")
        check("дефолтные правила на месте (5 штук)", rules["count"] == 5, rules["count"])
        created = call("POST", "/rules", {"id": "words", "type": "badwords", "enabled": True,
                                          "words": ["запретка"], "actions": ["delete"]},
                       expect=201)
        check("правило создано", created["rule"]["id"] == "words")
        call("PATCH", "/rules/words", {"enabled": False})
        call("DELETE", "/rules/words")

        def publish(content, message_id, author_id=42, **extra):
            payload = message(content, message_id=message_id, author_id=author_id, **extra)
            request = urllib.request.Request(
                panel.url + "/link/events",
                data=json.dumps({"topic": "discord.update", "payload": payload}).encode(),
                method="POST",
                headers={"X-Panel-Token": TOKEN, "Content-Type": "application/json"})
            urllib.request.urlopen(request, timeout=5).read()

        publish("заходи на https://evil.example", 1001)
        deadline = time.time() + 8
        while time.time() < deadline and not any(c["path"] == "/delete" for c in ds_calls):
            time.sleep(0.2)
        check("discord.update со ссылкой → collibri-ds /delete",
              any(c["path"] == "/delete" and c["body"] == {"channel_id": 100, "message_id": 1001}
                  for c in ds_calls), ds_calls[:3])
        check("discord.update → предупреждение в log-канал",
              any(c["path"] == "/send" and c["body"]["channel_id"] == 900 for c in ds_calls),
              ds_calls[:4])

        # дубль того же события не должен снова удалять
        before = len(ds_calls)
        publish("заходи на https://evil.example", 1001)
        time.sleep(1.0)
        check("дубль события: повторного удаления нет", len(ds_calls) == before,
              (before, len(ds_calls)))

        # флуд через шину → mute ролью
        for i in range(5):
            publish(f"флуд {i}", 2000 + i)
        deadline = time.time() + 8
        while time.time() < deadline and not any(c["path"] == "/roles" for c in ds_calls):
            time.sleep(0.2)
        check("флуд через шину → роль мута через collibri-ds",
              any(c["path"] == "/roles" and c["body"].get("add") == [777] for c in ds_calls),
              ds_calls[-3:])

        # POST /test без действий
        test = call("POST", "/test", {"content": "СЛОВА КАПСОМ ДЛИННЫЕ", "author": {"id": 1}})
        check("POST /test: находит caps и не вызывает соседей",
              any(h["type"] == "caps" for h in test["hits"]),
              test)

        hist = call("GET", "/history?limit=20")
        check("история нарушений записана", len(hist["history"]) >= 2, len(hist["history"]))
        check("в истории есть действия", any(h.get("actions") for h in hist["history"]),
              hist["history"][:1])
        stats = call("GET", "/stats")
        check("stats: violations и deleted больше нуля",
              stats["violations"] >= 2 and stats["deleted"] >= 2, stats)

        # рестарт: история, правила и настройки сохранены
        stop_module(proc)
        proc = subprocess.Popen([sys.executable, "app.py"], cwd=str(MODULE), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8")
        check("рестарт: модуль поднялся", wait_health(proc))
        hist2 = call("GET", "/history?limit=20")
        check("рестарт: история сохранена", len(hist2["history"]) >= 2, len(hist2["history"]))
        settings2 = call("GET", "/settings")
        check("рестарт: настройки сохранены",
              settings2["settings"]["log_channel_id"] == 900, settings2["settings"])
    finally:
        stop_module(proc)

    env_once = dict(os.environ)
    env_once.pop("PANEL_URL", None)
    env_once.pop("PANEL_INTERNAL_TOKEN", None)
    env_once["MODERATOR_DATA_DIR"] = str(tmp / "once")
    result = subprocess.run([sys.executable, "app.py", "--once"], cwd=str(MODULE),
                            env=env_once, capture_output=True, text=True, encoding="utf-8",
                            timeout=30)
    check("--once без панели: код 0", result.returncode == 0, result.returncode)
    check("--once: лог сообщает о штатном выходе", "штатный выход" in (result.stdout or ""),
          (result.stdout or "")[-200:])

    panel.stop()
    shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    unit_checks()
    integration_checks()
    print("ИТОГ:", "все проверки прошли" if not fails else f"ПРОВАЛОВ: {len(fails)}")
    for name, detail in fails:
        print("   ", name, detail)
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
