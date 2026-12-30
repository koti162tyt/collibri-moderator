# collibri-moderator — автомодератор Discord для Collibri

Модуль слушает события `discord.update` (сообщения и правки сообщений) в
шине панели, проверяет их по настраиваемым правилам и применяет действия:
удаляет сообщение, пишет предупреждение в лог-канал или через
`collibri-notify`, выдаёт роль мута через `collibri-ds`. Ведёт историю
нарушений.

## Как работает

```
discord.update (шина)
      │  kind = message | message_edit
      ▼
фильтры: выключен ли модуль, дубль (message_id+kind+channel_id),
         боты/вебхуки, исключённые роли и каналы
      │
      ▼
правила (все включённые, сверху вниз не останавливаются):
 links · caps · flood · mentions · badwords
      │
      ▼
действия правила: delete · warn · mute (none — ничеgо не делать)
      │
      ├─ delete → collibri-ds POST /delete   {channel_id, message_id}
      ├─ warn   → collibri-notify POST /send {text, level, route, dedup_key}
      │           (если notify_route задан; иначе collibri-ds /send в log_channel_id)
      └─ mute   → collibri-ds POST /guild/<guild_id>/member/<user_id>/roles
                  {add: [muted_role_id], reason}
```

Порт автономного запуска — 8098, под панелью слушает `PANEL_MODULE_PORT`
на 127.0.0.1. Курсор шины — в `data/state.json`, правила/настройки/история —
в `data/moderator.json`.

## Правила

| Тип | Поля | Когда срабатывает |
|---|---|---|
| `links` | `allowed_domains: [...]` | в тексте есть URL (http/https/www) или приглашение Discord, чей хост не входит в разрешённые домены; `discord.gg`/`discord.com/invite` запрещены всегда |
| `caps` | `min_length` (12), `max_caps_ratio` (0.7) | букв не меньше `min_length` и доля заглавных выше порога |
| `flood` | `count` (5), `window_seconds` (10) | автор отправил `count` сообщений за окно секунд (включая текущее) |
| `mentions` | `max_mentions` (4) | в тексте больше `max_mentions` упоминаний (`<@id>`, `@everyone`, `@here`) |
| `badwords` | `words: [...]` | в тексте встречается слово из списка (целым словом, без учёта регистра) |

Общие поля правила: `id`, `type`, `enabled`, `actions` (`delete`, `warn`,
`mute` или `none`), `detail` — текст причины в истории и предупреждении.
По умолчанию включены `links`, `caps`, `flood`, `mentions`; `badwords`
выключен, пока не задан список слов.

Срабатывают все подходящие правила; действия выполняются по порядку.
При срабатывании без действия (`none`) нарушение всё равно попадает в
историю и счётчики.

## Исключения и дедупликация

- `exclude_bots: true` — сообщения ботов и вебхуков (`author.bot`,
  `webhook_id`) не проверяются.
- `exclude_roles` — если у автора есть хотя бы одна из этих ролей (список
  id), сообщение не проверяется.
- `exclude_channels` — сообщения из этих каналов не проверяются.
- Дедупликация: ключ `ds:<channel_id>:<kind>:<message_id>`, последние 1000
  ключей хранятся в `moderator.json`. Повтор события после рестарта
  шины/транспорта не приводит к повторному удалению или предупреждению.

## Настройки (`POST /settings`)

| Поле | По умолчанию | Что значит |
|---|---|---|
| `enabled` | `true` | проверять ли сообщения |
| `log_channel_id` | `null` | канал Discord для предупреждений и служебных записей |
| `muted_role_id` | `null` | **обязательная** для mute: id роли мута в Discord |
| `notify_route` | `""` | маршрут `collibri-notify` для предупреждений; пусто — писать в `log_channel_id` |
| `exclude_roles` | `[]` | id ролей, чьи сообщения не проверяются |
| `exclude_channels` | `[]` | id каналов, чьи сообщения не проверяются |
| `exclude_bots` | `true` | игнорировать ботов и вебхуков |
| `warn_template` | `"⚠️ {author}: нарушено правило «{rule}» — {detail}"` | шаблон предупреждения |
| `mute_reason` | `"Автомодерация: {rule}"` | причина для Discord-аудита при выдаче роли мута |
| `ds_module` / `notify_module` | `collibri-ds` / `collibri-notify` | ключи соседних модулей в панели |

## HTTP-API

Через панель: `/m/collibri-moderator/...` (web_path — `moderator`).

| Метод | Путь | Что делает |
|---|---|---|
| `GET` | `/health` | `{"status": "ok"}` |
| `GET` | `/stats` | `messages`, `checked`, `violations`, `deleted`, `warned`, `muted`, `errors`, `duplicates`, `ignored`, `rules` |
| `GET` | `/settings` | настройки |
| `POST` | `/settings` | изменить настройки (поля мержатся) |
| `GET` | `/rules` | список правил |
| `POST` | `/rules` | создать правило; `id` можно задать в теле или сгенерируется |
| `GET` | `/rules/<id>` | одно правило; `404`, если нет |
| `PATCH` | `/rules/<id>` | изменить правило (поля мержатся) |
| `DELETE` | `/rules/<id>` | удалить правило |
| `GET` | `/history?limit=50` | история нарушений: `at`, `rule_id`, `rules`, `detail`, автор, канал, сообщение, текст, `actions` |
| `POST` | `/test` | `{content, author?, channel_id?, message_id?}` — прогнать по правилам **без действий**, ответ `{hits: [...]}` |

## Настройка Discord

1. В Discord заведи роль «Muted» и запрети ей писать во всех каналах
   (права канала: `Send Messages = false`, `Add Reactions = false`,
   `Speak = false`). Её id впиши в `muted_role_id`.
2. Включи в Developer Portal для бота: **Message Content Intent** и
   **Server Members Intent** — без них транспорт не увидит текст и состав
   ролей участника (это настраивается для `collibri-ds`).
3. Учти: бот не может применять роль выше своей в иерархии ролей, и ему
   нужно право **Manage Roles**. Роль мута должна быть ниже роли бота.
4. Канал предупреждений (`log_channel_id`) должен быть виден боту.

## Окружение

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MODERATOR_POLL` | `1` | период опроса шины `discord.update`, секунды (0.2–60) |
| `MODERATOR_DATA_DIR` | `data/` внутри модуля | каталог `moderator.json` и `state.json` |
| `MODERATOR_WEB_PORT` | `8098` | локальный порт автономного запуска |

`PANEL_MODULE_PORT`, `PANEL_URL`, `PANEL_INTERNAL_TOKEN` выдаёт панель.
Без шины модуль работает автономно: HTTP и настройки живы, события не
слушаются.

## Зависимости

`recommends: [collibri-tg, collibri-ds, collibri-notify]` — без
`collibri-ds` действия delete/send/roles не выполнятся (будут в
`stats.errors` и истории), без `collibri-notify` warn пойдёт в
`log_channel_id`. Без соседей модуль всё равно стартует.

## Проверка

```bash
python -m py_compile app.py moderator.py web.py ci_check.py link.py fake_panel.py
python ci_check.py
```

`ci_check.py` офлайн: панель-заглушка (`fake_panel.py`) на `127.0.0.1`,
`collibri-ds` и `collibri-notify` — обработчики в заглушке. Проверяются:
ссылка/разрешённый домен/инвайт, капс, упоминания, плохие слова, флуд с
mute ролью, пауза флуда, исключения (бот, роль, канал), дедупликация,
warn через notify и через log-канал, `POST /test` без действий,
выключенный модуль, битые правила и настройки, события через шину,
история и статистика, переживание рестарта, `--once` с кодом 0 без панели.

## Подключение

```yaml
modules:
  - repo: https://github.com/koti162tyt/collibri-moderator
```
