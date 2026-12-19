# music-catalog

Сервис входит в существующий Compose-проект `media` в `/opt/docker/media/compose.yml`. Отдельный compose-стек не создаётся.

## Конвейер

1. `inbox` ожидает стабилизации файла.
2. FFprobe и полное декодирование FFmpeg с `-xerror` проверяют файл.
3. `fpcalc` создаёт Chromaprint, SHA256 фиксирует точный файл.
4. Классификатор определяет версию: original, remix, acoustic, slowed, sped_up, live, radio_edit, extended, remaster и другие признаки.
5. Проверяются точные и акустические дубликаты.
6. MusicBrainz ищет точное совпадение по названию, исполнителю и длительности. При неоднозначности, отсутствии совпадения или похожей версии файл получает статус review.
7. Точное совпадение импортируется через Beets в `library`.
8. Теги записываются через Mutagen: исполнитель, название, альбом, исполнитель альбома, номера, дата и MusicBrainz ID.
9. Файл, запись, исполнители, версия, релиз, качество и история сохраняются в отдельной базе каталога.

## Расположение

- Compose-сервис: `music-catalog` в проекте `media`.
- Конфигурация Beets: `/opt/docker/media/music-catalog/config/config.yaml`.
- База Beets: `/opt/docker/media/music-catalog/config/library.db`.
- База каталога: `/home/eugene/Music/database/catalog.sqlite3`.
- Скрипты: `/opt/docker/media/music-catalog/scripts/`.
- Музыкальные тома: только `inbox`, `library`, `quarantine`, `database`.

## Основные таблицы каталога

- `artists`, `recording_artists`: исполнители и их роли.
- `works`: произведения без привязки к конкретной версии.
- `recordings`: версии с `version_type`, `version_flags`, `version_key`, MBID и ISRC.
- `releases`, `release_tracks`: альбомы, сборники, номера треков.
- `files`: физические файлы, SHA256, Chromaprint, формат и качество.
- `sources`: источник загрузки.
- `quality_upgrades`: очередь улучшения Lossy-записей.
- `review_queue`: записи, требующие проверки.
- `import_history`: история операций.

## Команды

```sh
docker compose -f /opt/docker/media/compose.yml ps music-catalog
docker logs --tail 50 music-catalog
docker compose -f /opt/docker/media/compose.yml restart music-catalog
docker exec music-catalog /lsiopy/bin/python3 /scripts/watch_inbox.py --list-review
```

Проверка базы каталога:

```sh
sqlite3 -readonly /home/eugene/Music/database/catalog.sqlite3 \
  "SELECT r.title, r.version_type, r.musicbrainz_id, f.path, f.quality_label
   FROM files f JOIN recordings r ON r.id=f.recording_id;"
```

## Ручная проверка

```sh
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py list
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py show 1
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py approve 1 \
  --artist "Artist" --title "Title"
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py reject 1 \
  --note "duplicate or unwanted version"
docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py requeue 1
```

`approve` сохраняет ручные метаданные в `manual_overrides`, возвращает файл из карантина в `inbox`, после чего обработчик импортирует его без запроса MusicBrainz. `reject` не удаляет файл, а только закрывает запись в очереди. `requeue` возвращает запись в автоматическую обработку без ручных метаданных.

Для релизов путь строится как `$albumartist/$year - $album/$track $title` без `%aunique{}`, поэтому треки одного альбома попадают в одну папку даже при импорте по одному. Трек без релиза импортируется как сингл в `$artist/$title`.

## Причины карантина

- `decode_failed`, `fingerprint_failed`, `missing_metadata`;
- `duplicate_exact`, `duplicate_acoustic`;
- `review_similar_version`, `review_possible_duplicate`, `review_version_collision`;
- `metadata_review`, `import_failed`, `tag_write_failed`, `internal_error`.

Все спорные файлы остаются в `quarantine/<reason>/` с файлом `.reason.json` и записью в `review_queue`.

## Ограничения текущей версии

- Автоматически принимается только однозначное точное совпадение MusicBrainz.
- Компиляционные релизы не выбираются как основной альбом; такой трек импортируется как сингл.
- Обложки автоматически пока не загружаются.
- Отдельного веб-интерфейса проверки нет, используется CLI `catalog_admin.py` и таблица `review_queue`.
- Существующие файлы `library` при первом запуске индексируются без MusicBrainz-запросов.

## Откат

Резервные копии compose и прежней версии сервиса:

- `/opt/docker/media/compose.yml.bak-20261219-music-catalog-v1`
- `/opt/docker/media/music-catalog.backup-v1-20261219/`
