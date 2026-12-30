"""
Ядро collibri-moderator: правила автомодерации Discord-сообщений,
срабатывания, действия через шину, история нарушений и дедупликация.

Только стандартная библиотека. Вызовы соседей идут через колбэк
call(key, path, method, body, timeout) -> Response с .ok(), .status, .text().
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

DEFAULT_SETTINGS = {
    "enabled": True,
    "log_channel_id": None,
    "notify_route": "",
    "muted_role_id": None,
    "exclude_roles": [],
    "exclude_channels": [],
    "exclude_bots": True,
    "ds_module": "collibri-ds",
    "notify_module": "collibri-notify",
    "warn_template": "⚠️ {author}: нарушено правило «{rule}» — {detail}",
    "mute_reason": "Автомодерация: {rule}",
}
DEFAULT_RULES = [
    {"id": "links", "type": "links", "enabled": True, "actions": ["delete", "warn"],
     "allowed_domains": ["github.com", "youtube.com", "youtu.be"],
     "detail": "ссылка запрещена"},
    {"id": "caps", "type": "caps", "enabled": True, "actions": ["delete", "warn"],
     "min_length": 12, "max_caps_ratio": 0.7, "detail": "слишком много заглавных"},
    {"id": "flood", "type": "flood", "enabled": True, "actions": ["delete", "mute"],
     "count": 5, "window_seconds": 10, "detail": "флуд"},
    {"id": "mentions", "type": "mentions", "enabled": True, "actions": ["delete", "warn"],
     "max_mentions": 4, "detail": "слишком много упоминаний"},
    {"id": "badwords", "type": "badwords", "enabled": False, "actions": ["delete", "warn"],
     "words": [], "detail": "запрещённое слово"},
]
RULE_TYPES = ("links", "caps", "flood", "mentions", "badwords")
ACTIONS = ("delete", "warn", "mute", "none")
HISTORY_LIMIT = 1000
SEEN_MAX = 1000
NAME_RE = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+|(?:discord\.gg|discord\.com/invite)/[^\s<>\"']+",
                    re.IGNORECASE)
INVITE_RE = re.compile(r"(?:discord\.gg|discord\.com/invite)/[^\s<>\"']+", re.IGNORECASE)
MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")
WORD_RE = re.compile(r"\w+", re.UNICODE)
DEFAULT_ACTIONS = ["delete", "warn"]


def _error_text(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:300]


def _as_actions(value) -> list[str]:
    if value is None:
        return list(DEFAULT_ACTIONS)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ValueError("actions: непустой список: delete | warn | mute | none")
    clean: list[str] = []
    for item in value:
        text = str(item).strip().lower()
        if text not in ACTIONS:
            raise ValueError(f"actions: неизвестное действие {item!r}; допустимы {', '.join(ACTIONS)}")
        if text == "none":
            return ["none"]
        if text not in clean:
            clean.append(text)
    return clean or ["none"]


def _as_int_list(value, field: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field}: список чисел")
    out: list[int] = []
    for item in value:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            raise ValueError(f"{field}: только числа (id ролей/каналов)") from None
    return out


def normalize_rule(rule_id: str, spec: dict, previous: dict | None = None) -> dict:
    """Проверяет правило; при изменении поля мержатся с previous."""
    rule_id = str(rule_id or "").strip() or str(uuid_id())
    if not NAME_RE.fullmatch(rule_id):
        raise ValueError("id правила: латиница, цифры, _ . - (до 64)")
    if not isinstance(spec, dict):
        raise ValueError("правило должно быть JSON-объектом")
    merged = dict(previous or {})
    merged.update(spec)
    rule_type = str(merged.get("type") or (previous or {}).get("type") or "").strip().lower()
    if rule_type not in RULE_TYPES:
        raise ValueError(f"type: допустимы {', '.join(RULE_TYPES)}")
    rule = {
        "id": rule_id,
        "type": rule_type,
        "enabled": bool(merged.get("enabled", True)),
        "actions": _as_actions(merged.get("actions", (previous or {}).get("actions"))),
        "detail": str(merged.get("detail") or "").strip() or f"нарушено правило {rule_type}",
    }
    if rule_type == "links":
        domains = merged.get("allowed_domains") or []
        if not isinstance(domains, list):
            raise ValueError("allowed_domains: список доменов")
        clean = []
        for d in domains:
            text = str(d).strip().lower().lstrip(".")
            if text:
                clean.append(text)
        rule["allowed_domains"] = clean
    elif rule_type == "caps":
        rule["min_length"] = _int_field(merged.get("min_length", 12), "min_length", 1, 4000)
        ratio = merged.get("max_caps_ratio", 0.7)
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            raise ValueError("max_caps_ratio: число от 0 до 1") from None
        if not (0 < ratio <= 1):
            raise ValueError("max_caps_ratio: число от 0 до 1")
        rule["max_caps_ratio"] = ratio
    elif rule_type == "flood":
        rule["count"] = _int_field(merged.get("count", 5), "count", 2, 100)
        rule["window_seconds"] = _float_field(merged.get("window_seconds", 10),
                                              "window_seconds", 1.0, 3600.0)
    elif rule_type == "mentions":
        rule["max_mentions"] = _int_field(merged.get("max_mentions", 4), "max_mentions", 1, 100)
    elif rule_type == "badwords":
        words = merged.get("words") or []
        if not isinstance(words, list):
            raise ValueError("words: список слов")
        rule["words"] = [str(w).strip().lower() for w in words if str(w).strip()]
    return rule


def _int_field(value, field: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field}: целое число") from None
    if not (low <= number <= high):
        raise ValueError(f"{field}: вне диапазона {low}–{high}")
    return number


def _float_field(value, field: str, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field}: число") from None
    if not (low <= number <= high):
        raise ValueError(f"{field}: вне диапазона {low}–{high}")
    return number


def uuid_id() -> str:
    import uuid
    return "r-" + uuid.uuid4().hex[:8]


def normalize_settings(patch: dict, current: dict | None = None) -> dict:
    merged = json.loads(json.dumps(current or DEFAULT_SETTINGS))
    if not isinstance(patch, dict):
        raise ValueError("settings должен быть JSON-объектом")
    if "enabled" in patch:
        merged["enabled"] = bool(patch["enabled"])
    if "exclude_bots" in patch:
        merged["exclude_bots"] = bool(patch["exclude_bots"])
    for field in ("log_channel_id", "muted_role_id"):
        if field in patch:
            value = patch[field]
            if value is None or str(value).strip() == "":
                merged[field] = None
            else:
                try:
                    merged[field] = int(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{field}: id канала/роли — целое число") from None
    for field in ("exclude_roles", "exclude_channels"):
        if field in patch:
            merged[field] = _as_int_list(patch[field], field)
    for field in ("notify_route", "warn_template", "mute_reason", "ds_module", "notify_module"):
        if field in patch:
            merged[field] = str(patch[field] or "").strip()
    return merged


# ---------------------------------------------------------------- сопоставление правил


def check_rule(rule: dict, message: dict, flood_times: list[float], now: float) -> str | None:
    """Возвращает причину срабатывания или None."""
    text = str(message.get("content") or "")
    rule_type = rule["type"]
    if rule_type == "links":
        allowed = rule.get("allowed_domains") or []
        for match in URL_RE.finditer(text):
            url = match.group(0).lower()
            if INVITE_RE.search(url):
                return rule["detail"] or "приглашение на сервер"
            host = url
            host = re.sub(r"^(?:https?://)?(?:www\.)?", "", host)
            host = host.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
            if not any(host == d or host.endswith("." + d) for d in allowed):
                return f"{rule['detail'] or 'ссылка запрещена'}: {host}"
        return None
    if rule_type == "caps":
        letters = [ch for ch in text if ch.isalpha()]
        if len(letters) < int(rule.get("min_length", 12)):
            return None
        upper = sum(1 for ch in letters if ch.isupper())
        if letters and (upper / len(letters)) > float(rule.get("max_caps_ratio", 0.7)):
            return f"{rule.get('detail') or 'капс'}: {upper}/{len(letters)} заглавных"
        return None
    if rule_type == "flood":
        window = float(rule.get("window_seconds", 10))
        recent = [ts for ts in flood_times if now - ts <= window]
        if len(recent) + 1 >= int(rule.get("count", 5)):
            return f"{rule.get('detail') or 'флуд'}: {len(recent) + 1} сообщений за {int(window)} с"
        return None
    if rule_type == "mentions":
        count = len(MENTION_RE.findall(text))
        if count > int(rule.get("max_mentions", 4)):
            return f"{rule.get('detail') or 'упоминания'}: {count}"
        return None
    if rule_type == "badwords":
        words = rule.get("words") or []
        if not words:
            return None
        lowered = text.lower()
        for word in words:
            if re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", lowered):
                return f"{rule.get('detail') or 'запрещённое слово'}: {word}"
        return None
    return None


class Moderator:
    """Правила, проверка сообщений, действия, история."""

    def __init__(self, data_dir, call, log=None, now=time.time) -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / "moderator.json"
        self._call = call
        self._log = log or (lambda message: None)
        self._now = now
        self._lock = threading.RLock()
        self._settings: dict = json.loads(json.dumps(DEFAULT_SETTINGS))
        self._rules: dict[str, dict] = {}
        self._history: list[dict] = []
        self._seen: list[str] = []
        self._flood: dict[str, list[float]] = {}
        self._stats = {"messages": 0, "checked": 0, "violations": 0, "deleted": 0,
                       "warned": 0, "muted": 0, "errors": 0, "duplicates": 0,
                       "ignored": 0, "last_error": None}
        self._load()
        if not self._rules:
            for rule in DEFAULT_RULES:
                self._rules[rule["id"]] = normalize_rule(rule["id"], rule)

    # ---------- хранение ----------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            broken = self._path.with_name(self._path.name + ".broken")
            try:
                os.replace(self._path, broken)
            except OSError:
                pass
            self._log(f"файл moderator.json повреждён ({error}); сохранён как {broken.name}")
            return
        if isinstance(raw.get("settings"), dict):
            try:
                self._settings = normalize_settings(raw["settings"], DEFAULT_SETTINGS)
            except ValueError as error:
                self._log(f"настройки не прочитаны ({error}); беру умолчания")
        for rule_id, spec in (raw.get("rules") or {}).items():
            try:
                self._rules[str(rule_id)] = normalize_rule(str(rule_id), spec)
            except ValueError as error:
                self._log(f"правило {rule_id!r} пропущено: {error}")
        if isinstance(raw.get("history"), list):
            self._history = raw["history"][-HISTORY_LIMIT:]
        if isinstance(raw.get("seen"), list):
            self._seen = [str(item) for item in raw["seen"]][-SEEN_MAX:]
        if isinstance(raw.get("stats"), dict):
            self._stats.update({k: v for k, v in raw["stats"].items() if k in self._stats})

    def _save_locked(self) -> None:
        payload = {
            "version": 1, "saved_at": self._now(),
            "settings": self._settings, "rules": self._rules,
            "history": self._history[-HISTORY_LIMIT:], "seen": self._seen[-SEEN_MAX:],
            "stats": self._stats,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as error:
            self._log(f"не удалось сохранить moderator.json: {error}")

    # ---------- настройки ----------

    def get_settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def patch_settings(self, patch: dict) -> dict:
        with self._lock:
            self._settings = normalize_settings(patch, self._settings)
            self._save_locked()
            settings = json.loads(json.dumps(self._settings))
        self._log("настройки модератора обновлены")
        return settings

    # ---------- правила ----------

    def list_rules(self) -> list[dict]:
        with self._lock:
            return [json.loads(json.dumps(rule)) for rule in self._rules.values()]

    def get_rule(self, rule_id: str) -> dict | None:
        with self._lock:
            rule = self._rules.get(rule_id)
            return json.loads(json.dumps(rule)) if rule else None

    def add_rule(self, rule_id: str | None, spec: dict) -> dict:
        new_id = str(rule_id or "").strip() or uuid_id()
        rule = normalize_rule(new_id, spec)
        with self._lock:
            if rule["id"] in self._rules:
                raise ValueError(f"правило {rule['id']!r} уже есть")
            self._rules[rule["id"]] = rule
            self._save_locked()
        self._log(f"правило {rule['id']!r} ({rule['type']}) добавлено")
        return json.loads(json.dumps(rule))

    def update_rule(self, rule_id: str, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError("тело запроса должно быть JSON-объектом")
        with self._lock:
            current = self._rules.get(rule_id)
            if current is None:
                raise KeyError(rule_id)
            rule = normalize_rule(rule_id, patch, current)
            self._rules[rule_id] = rule
            self._save_locked()
        self._log(f"правило {rule_id!r} изменено")
        return json.loads(json.dumps(rule))

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            if rule_id not in self._rules:
                return False
            del self._rules[rule_id]
            self._save_locked()
        self._log(f"правило {rule_id!r} удалено")
        return True

    # ---------- история и статистика ----------

    def history(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._history[-max(1, min(int(limit), HISTORY_LIMIT)):])

    def stats(self) -> dict:
        with self._lock:
            return {**self._stats, "rules": len(self._rules),
                    "enabled_rules": sum(1 for r in self._rules.values() if r.get("enabled"))}

    # ---------- проверка ----------

    def test_message(self, message: dict) -> list[dict]:
        """Прогоняет сообщение по правилам без действий. Возвращает срабатывания."""
        if not isinstance(message, dict):
            raise ValueError("сообщение должно быть JSON-объектом")
        text = message.get("content")
        if text is None:
            text = message.get("text")
        if not isinstance(text, str):
            text = ""
        author = message.get("author") or {}
        author_id = str(author.get("id") if isinstance(author, dict) else author or "")
        now = self._now()
        with self._lock:
            rules = list(self._rules.values())
            flood = list(self._flood.get(author_id, [])) if author_id else []
        hits: list[dict] = []
        for rule in rules:
            if not rule.get("enabled"):
                continue
            reason = check_rule(rule, {"content": text, "mentions": message.get("mentions")},
                                flood, now)
            if reason:
                hits.append({"rule_id": rule["id"], "type": rule["type"],
                             "actions": list(rule.get("actions") or []), "detail": reason})
        return hits

    def _is_excluded(self, message: dict) -> str | None:
        settings = self._settings
        author = message.get("author") or {}
        if settings.get("exclude_bots", True) and (
                (isinstance(author, dict) and author.get("bot")) or message.get("webhook_id")):
            return "бот/вебхук"
        channel_id = message.get("channel_id")
        try:
            channel_int = int(channel_id) if channel_id is not None else None
        except (TypeError, ValueError):
            channel_int = None
        if channel_int is not None and channel_int in settings.get("exclude_channels", []):
            return "канал-исключение"
        roles = author.get("roles") if isinstance(author, dict) else None
        if isinstance(roles, list):
            role_ids = set()
            for r in roles:
                try:
                    role_ids.add(int(r))
                except (TypeError, ValueError):
                    pass
            if role_ids & set(settings.get("exclude_roles", [])):
                return "роль-исключение"
        return None

    def _is_duplicate(self, message: dict) -> bool:
        message_id = message.get("message_id")
        if message_id is None:
            return False
        kind = message.get("kind") or "message"
        channel_id = message.get("channel_id")
        key = f"ds:{channel_id}:{kind}:{message_id}"
        with self._lock:
            if key in self._seen:
                return True
            self._seen.append(key)
            if len(self._seen) > SEEN_MAX:
                self._seen = self._seen[-SEEN_MAX:]
            return False

    def _remember_flood(self, author_id: str, now: float) -> None:
        with self._lock:
            times = [ts for ts in self._flood.get(author_id, []) if now - ts <= 3600]
            times.append(now)
            self._flood[author_id] = times[-200:]
            if len(self._flood) > 500:
                cutoff = now - 3600
                self._flood = {k: [t for t in v if t > cutoff]
                               for k, v in self._flood.items() if any(t > cutoff for t in v)}
            self._stats["checked"] += 1

    # ---------- действия ----------

    def _ds_call(self, path: str, body: dict) -> tuple[bool, str | None]:
        module = self._settings.get("ds_module") or "collibri-ds"
        try:
            response = self._call(module, path, "POST", body, 15.0)
        except Exception as error:  # noqa: BLE001
            return False, _error_text(error)
        if hasattr(response, "ok") and not response.ok():
            text = ""
            try:
                text = response.text()[:200]
            except Exception:  # noqa: BLE001
                pass
            return False, f"код {getattr(response, 'status', '?')}: {text}"
        return True, None

    def _apply_action(self, action: str, rule: dict, message: dict,
                      reason: str) -> tuple[bool, str | None, str]:
        settings = self._settings
        channel_id = message.get("channel_id")
        message_id = message.get("message_id")
        author = message.get("author") or {}
        author_id = author.get("id") if isinstance(author, dict) else None
        guild_id = message.get("guild_id")
        author_name = (author.get("display_name") or author.get("name")
                       if isinstance(author, dict) else str(author or "?")) or "?"
        if action == "delete":
            if channel_id is None or message_id is None:
                return False, "нет channel_id/message_id", "delete"
            ok, error = self._ds_call("/delete", {"channel_id": int(channel_id),
                                                  "message_id": int(message_id)})
            return ok, error, "delete"
        if action == "warn":
            text = (settings.get("warn_template") or "⚠️ {author}: {rule} — {detail}").format(
                author=author_name, rule=rule["id"], detail=reason)
            route = (settings.get("notify_route") or "").strip()
            if route:
                try:
                    response = self._call(settings.get("notify_module") or "collibri-notify",
                                          "/send", "POST",
                                          {"text": text, "level": "warn", "route": route,
                                           "dedup_key": f"moderator:{message.get('message_id')}:{rule['id']}"},
                                          15.0)
                except Exception as error:  # noqa: BLE001
                    return False, _error_text(error), "warn"
                if hasattr(response, "ok") and not response.ok():
                    return False, f"код {response.status}", "warn"
                return True, None, "warn"
            log_channel = settings.get("log_channel_id")
            if log_channel is None:
                return True, "нет канала для предупреждения (log_channel_id) — записано в историю", "warn"
            ok, error = self._ds_call("/send", {"channel_id": int(log_channel), "content": text})
            return ok, error, "warn"
        if action == "mute":
            role_id = settings.get("muted_role_id")
            if role_id is None:
                return False, "не настроена muted_role_id (роль мута)", "mute"
            if not guild_id or author_id is None:
                return False, "нет guild_id или author.id", "mute"
            reason_text = (settings.get("mute_reason") or "Автомодерация: {rule}").format(
                rule=rule["id"], detail=reason)
            ok, error = self._ds_call(
                f"/guild/{int(guild_id)}/member/{int(author_id)}/roles",
                {"add": [int(role_id)], "reason": reason_text})
            return ok, error, "mute"
        return True, None, "none"

    def handle_message(self, message: dict, do_actions: bool = True) -> dict:
        """Обрабатывает одно сообщение discord.update (kind == message/message_edit)."""
        if not isinstance(message, dict):
            raise ValueError("сообщение должно быть JSON-объектом")
        with self._lock:
            self._stats["messages"] += 1
            enabled = bool(self._settings.get("enabled", True))
        if not enabled:
            return {"ok": True, "handled": False, "reason": "модерация выключена"}
        kind = str(message.get("kind") or "message")
        if kind not in ("message", "message_edit"):
            with self._lock:
                self._stats["ignored"] += 1
            return {"ok": True, "handled": False, "reason": f"kind {kind!r} не проверяется"}
        if self._is_duplicate(message):
            with self._lock:
                self._stats["duplicates"] += 1
            return {"ok": True, "handled": False, "reason": "дубликат"}
        excluded = self._is_excluded(message)
        if excluded:
            with self._lock:
                self._stats["ignored"] += 1
            return {"ok": True, "handled": False, "reason": f"исключение: {excluded}"}
        hits = self.test_message(message)
        now = self._now()
        author = message.get("author") or {}
        author_id = str(author.get("id") if isinstance(author, dict) else author or "")
        if not hits:
            if author_id:
                self._remember_flood(author_id, now)
            return {"ok": True, "handled": False, "reason": "нарушений нет"}
        if author_id:
            self._remember_flood(author_id, now)
        actions_done: list[dict] = []
        for hit in hits:
            rule = self.get_rule(hit["rule_id"]) or {"id": hit["rule_id"], "actions": hit["actions"]}
            for action in hit.get("actions") or []:
                if action == "none":
                    continue
                if not do_actions:
                    actions_done.append({"action": action, "ok": True, "error": None,
                                         "dry_run": True})
                    continue
                ok, error, action_name = self._apply_action(action, rule, message, hit["detail"])
                entry = {"action": action_name, "ok": ok, "error": error if not ok else None}
                actions_done.append(entry)
        with self._lock:
            self._stats["violations"] += 1
            for done in actions_done:
                if not done["ok"]:
                    self._stats["errors"] += 1
                    self._stats["last_error"] = f"{done['action']}: {done['error']}"
                elif done["action"] == "delete":
                    self._stats["deleted"] += 1
                elif done["action"] == "warn":
                    self._stats["warned"] += 1
                elif done["action"] == "mute":
                    self._stats["muted"] += 1
        record = {
            "at": now, "rule_id": hits[0]["rule_id"],
            "rules": [h["rule_id"] for h in hits],
            "detail": "; ".join(h["detail"] for h in hits),
            "guild_id": message.get("guild_id"), "channel_id": message.get("channel_id"),
            "message_id": message.get("message_id"),
            "author_id": author.get("id") if isinstance(author, dict) else author,
            "author": (author.get("display_name") or author.get("name"))
            if isinstance(author, dict) else str(author or ""),
            "content": str(message.get("content") or "")[:300],
            "actions": actions_done,
        }
        with self._lock:
            self._history.append(record)
            if len(self._history) > HISTORY_LIMIT:
                self._history = self._history[-HISTORY_LIMIT:]
            self._save_locked()
        self._log(f"нарушение {record['rule_id']} от {record['author'] or record['author_id']}: "
                  f"{record['detail']}; действий {len(actions_done)}")
        return {"ok": True, "handled": True, "hits": hits, "actions": actions_done,
                "record": record}
