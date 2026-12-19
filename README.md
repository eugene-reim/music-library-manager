# Music Library Manager

Локальный сервис-помощник для домашней музыкальной библиотеки: каталогизация, проверка метаданных, контроль качества, синхронизация избранного Яндекс Музыки и веб-интерфейс.

Статус: этап основания. В репозитории находится выделенный исходный код текущего worker каталога и документация будущего продукта. Веб-интерфейс и новая архитектура ещё не реализованы.

## Что должен делать продукт

- Принимать новые файлы через `Music/inbox`.
- Проверять аудио, метаданные, версию записи и дубликаты.
- Раскладывать подтверждённую музыку в `Music/library` по релизам и годам.
- Хранить артистов, произведения, записи, версии, релизы, файлы, источники и историю импорта.
- Показывать очередь спорных импортов и давать подтверждать, отклонять и повторно обрабатывать записи через веб-интерфейс.
- Сравнивать локальную библиотеку с избранным Яндекс Музыки и синхронизировать отсутствующие треки разрешённым способом.
- Показывать Lossy-записи, которые можно улучшить до Lossless, со ссылками на источник.
- Отображать карточки и графики состояния библиотеки.
- Не удалять локальные файлы при удалении трека из избранного.
- Сохранять уникальные версии и одну физическую копию записи.

## Архитектура

Планируемая основа:

- Python worker и API.
- Отдельная база каталога SQLite в WAL-режиме.
- FastAPI для API и отдачи собранного фронтенда.
- React, TypeScript и Vite для веб-интерфейса.
- Один Docker-образ с разными entrypoint для web/API и worker.
- Развёртывание в существующем Compose-проекте `media`, без нового независимого стека.
- Собственная минимальная реализация клиента Яндекс Музыки без зависимости от стороннего загрузчика.

Подробнее: [docs/architecture.md](docs/architecture.md), [docs/api-contracts.md](docs/api-contracts.md), [ADR 0001](docs/decisions/0001-technology-baseline.md) и [ADR 0002](docs/decisions/0002-api-boundaries-and-data-flow.md).

## Структура репозитория

```text
worker/    текущий worker каталогизации и его тесты
tools/     операционные скрипты массового импорта
docs/      видение, архитектура, модель данных и рабочий процесс
```

## Безопасность и данные

В репозиторий не попадают музыка, SQLite-базы, резервные копии, токены, cookies, журналы и пользовательские отчёты. Runtime-данные остаются вне git.

Правила: [AGENTS.md](AGENTS.md), [SECURITY.md](SECURITY.md).

## GitHub workflow

- [GitHub Project: Music Library Manager - Development](https://github.com/users/eugene-reim/projects/5)
- [GitHub Issues](https://github.com/eugene-reim/music-library-manager/issues)
- [Правила работы с доской](docs/github-workflow.md)

## Документация

- [docs/vision.md](docs/vision.md)
- [docs/architecture.md](docs/architecture.md)
- [docs/api-contracts.md](docs/api-contracts.md)
- [docs/domain-model.md](docs/domain-model.md)
- [docs/current-state.md](docs/current-state.md)
- [docs/github-workflow.md](docs/github-workflow.md)
- [ADR 0001: технологическая основа](docs/decisions/0001-technology-baseline.md)
- [ADR 0002: границы API, фоновые jobs и владение данными](docs/decisions/0002-api-boundaries-and-data-flow.md)

## Разработка

Текущий worker имеет собственные инструкции в [worker/README.md](worker/README.md). Запуск тестов из корня репозитория после установки Python-зависимостей:

```sh
python3 -m unittest discover -s worker -p 'test_*.py'
```

Полная архитектура приложения и команды запуска появятся на следующих этапах.
