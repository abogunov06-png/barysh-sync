# Barysh Sync

Собирает снимки аукциона WoW Forever из официального API Blizzard и готовит данные для аддона Barysh.

Работает в GitHub Actions (`.github/workflows/sync.yml`) несколько раз в час. История цен и продаж
хранится в релизе `data` (`barysh.db.gz`), готовый для аддона файл — там же (`Live.lua.gz`).

Ключи Battle.net — только в секретах репозитория `BNET_CLIENT_ID` и `BNET_CLIENT_SECRET`.

На ПК: в `config.ini` раздел `[cloud]` → `repo = владелец/имя`; `python sync.py --loop` раз в 10 минут
забирает свежий `Live.lua` в папку аддона.

Данные © Blizzard Entertainment.
