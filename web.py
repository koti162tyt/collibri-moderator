"""
HTTP-API collibri-moderator (только стандартная библиотека).

Маршруты (панель проксирует /m/collibri-moderator/...):
  GET    /health                    — жив ли модуль
  GET    /stats                     — счётчики модератора
  GET    /settings                  — настройки
  POST   /settings                  — изменить настройки
  GET    /rules                     — список правил
  POST   /rules                     — создать правило (id в теле или сгенерируется)
  GET    /rules/<id>                — одно правило
  PATCH  /rules/<id>                — изменить правило
  DELETE /rules/<id>                — удалить правило
  GET    /history?limit=50          — история нарушений
  POST   /test                      — прогнать сообщение по правилам без действий

Слушает только 127.0.0.1 на PANEL_MODULE_PORT (или MODERATOR_WEB_PORT автономно).
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_BODY = 512 * 1024


def web_config(env=None) -> dict:
    env = os.environ if env is None else env
    host = (env.get("PANEL_MODULE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port_text = (env.get("PANEL_MODULE_PORT") or "").strip() or \
        (env.get("MODERATOR_WEB_PORT") or "8098").strip() or "8098"
    try:
        port = int(port_text)
    except ValueError:
        port = 8098
    return {"host": host, "port": port}


def serve(api, moderator, config: dict) -> ThreadingHTTPServer | None:
    def log(message: str) -> None:
        api.log(message)

    class Handler(BaseHTTPRequestHandler):
        server_version = "collibri-moderator/1.0"

        def log_message(self, *args) -> None:
            pass

        def _json(self, status: int, payload) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY:
                raise ValueError("тело запроса больше 512 КБ")
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ValueError("тело запроса — не JSON")
            if not isinstance(body, dict):
                raise ValueError("тело запроса должно быть JSON-объектом")
            return body

        def _route(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/health":
                return self._json(200, {"status": "ok", "module": "collibri-moderator"})
            if method == "GET" and path == "/stats":
                return self._json(200, moderator.stats())
            if method == "GET" and path == "/settings":
                return self._json(200, {"settings": moderator.get_settings()})
            if method == "POST" and path == "/settings":
                return self._json(200, {"settings": moderator.patch_settings(self._read_body())})
            if method == "GET" and path == "/history":
                try:
                    limit = int(query.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                return self._json(200, {"history": moderator.history(limit)})
            if method == "POST" and path == "/test":
                body = self._read_body()
                content = body.get("content", body.get("text", ""))
                if not isinstance(content, str):
                    return self._json(400, {"error": "content должен быть строкой"})
                message = {
                    "kind": "message", "content": content,
                    "author": body.get("author") or {"id": 1, "name": "test", "bot": False},
                    "channel_id": body.get("channel_id"), "message_id": body.get("message_id", 1),
                }
                return self._json(200, {"hits": moderator.test_message(message)})
            if method == "GET" and path == "/rules":
                rules = moderator.list_rules()
                return self._json(200, {"rules": rules, "count": len(rules)})
            if method == "POST" and path == "/rules":
                body = self._read_body()
                rule_id = body.pop("id", None)
                try:
                    rule = moderator.add_rule(rule_id, body)
                except ValueError as error:
                    return self._json(400, {"error": str(error)})
                return self._json(201, {"rule": rule})
            if path.startswith("/rules/"):
                rule_id = path[len("/rules/"):].strip("/")
                if "/" in rule_id:
                    return self._json(404, {"error": "нет такого пути"})
                if method == "GET":
                    rule = moderator.get_rule(rule_id)
                    if rule is None:
                        return self._json(404, {"error": f"нет правила {rule_id!r}"})
                    return self._json(200, {"rule": rule})
                if method == "PATCH":
                    try:
                        rule = moderator.update_rule(rule_id, self._read_body())
                    except KeyError:
                        return self._json(404, {"error": f"нет правила {rule_id!r}"})
                    except ValueError as error:
                        return self._json(400, {"error": str(error)})
                    return self._json(200, {"rule": rule})
                if method == "DELETE":
                    if not moderator.delete_rule(rule_id):
                        return self._json(404, {"error": f"нет правила {rule_id!r}"})
                    return self._json(200, {"ok": True})
            return self._json(404, {"error": "нет такого пути"})

        def _handle(self, method: str) -> None:
            try:
                self._route(method)
            except ValueError as error:
                self._json(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001
                log(f"ошибка обработки {method} {self.path}: {type(error).__name__}: {error}")
                self._json(500, {"error": f"внутренняя ошибка: {type(error).__name__}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle("PATCH")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle("DELETE")

    try:
        httpd = ThreadingHTTPServer((config["host"], config["port"]), Handler)
    except OSError as error:
        log(f"не удалось занять порт {config['port']}: {error}")
        return None
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="moderator-web", daemon=True).start()
    return httpd
