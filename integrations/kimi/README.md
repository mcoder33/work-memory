# WorkMem в Kimi Code

Адаптер подключает нативные hooks Kimi Code к существующей установке WorkMem. `SessionStart` восстанавливает контекст, `UserPromptSubmit` сохраняет запрос и подбирает память, `Stop` сохраняет финальный ответ. MCP, отдельный сервер и регистрация в Codex не требуются.

## Установка

Сначала установите WorkMem из корня репозитория:

```sh
python3 install.py \
  --vault "$HOME/Documents/Obsidian/Work Memory" \
  --since "$(date +%F)"
```

Затем зарегистрируйте hooks Kimi Code:

```sh
python3 integrations/kimi/install.py
```

По умолчанию используются `~/.config/work-memory/config.json` и `~/.kimi-code/config.toml`. Их можно заменить флагами `--config` и `--kimi-config`.

Установщик:

- копирует WorkMem runtime и адаптер в версионированный каталог внутри `state` — переключение ветки репозитория не ломает hooks;
- добавляет `state/kimi-sessions` в `sources`, сохраняя остальные настройки;
- сохраняет чужие hooks и настройки Kimi, заменяя только прежние обработчики `workmem_kimi.py` для выбранной конфигурации;
- создаёт резервные копии изменённых конфигов в каталоге `state`;
- поддерживает повторный запуск для обновления без дублирования hooks.

После установки выполните `/reload` в Kimi Code или откройте новую сессию. Проверить доставку событий можно по файлам `state/kimi-hook-status/{SessionStart,UserPromptSubmit,Stop}.json`. В них нет текста переписки; `reason` объясняет пропущенный экспорт `Stop` (`empty_response`, `duplicate_turn` или `continuation`). Ручной запуск адаптера проверяет только обработчик, но не доказывает вызов hook самим Kimi.

## Проверка

```sh
python3 integrations/kimi/test_workmem_kimi.py
```

Тесты используют временные каталоги и проверяют content parts Kimi, сохранение пользователя и ассистента, завершение сессии, защиту от повторного `Stop`, независимость от Codex, повторную установку и сохранение существующих настроек.
