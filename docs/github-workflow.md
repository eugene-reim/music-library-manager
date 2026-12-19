# GitHub workflow

Рабочая доска: [Music Library Manager - Development](https://github.com/users/eugene-reim/projects/5).

## Источник истины

- GitHub Issues являются источником истины для задач и решений.
- GitHub Project отражает статус, приоритет, milestone и последовательность работ.
- Публичные issue и документация не должны содержать токены, cookies, приватные URL с ключами и персональные данные.

## Поля проекта

- `Status`: Backlog, Waiting, Ready, In Progress, Verification, Done.
- `Priority`: Critical, High, Normal, Low.
- `Start date`, `Target date`.
- Встроенные поля GitHub: Assignees, Labels, Milestone, Repository, Parent issue, Sub-issues progress.

## Представления

- Backlog: таблица задач со статусами Backlog и Ready.
- Kanban: поток задач по статусам.
- Roadmap: сроки и milestones.
- Bug Tracker: задачи с меткой `bug`.
- Release QA: задачи с меткой `status: needs-verification`.
- History: закрытые задачи.

## Статусы

- Backlog: задача сформулирована, но не готова к немедленной реализации.
- Waiting: заблокирована внешним условием или решением.
- Ready: достаточно контекста и критериев приемки для начала.
- In Progress: реализация или проверка уже идёт.
- Verification: реализация завершена, требуется проверка и приемка.
- Done: критерии приемки подтверждены.

## Приоритеты

- Critical: безопасность, сохранность данных или блокирующая архитектурная предпосылка.
- High: обязательная работа текущего milestone.
- Normal: плановая работа.
- Low: улучшение, не влияющее на основной сценарий.

## Milestones

- v0.1 - Foundation.
- v0.2 - Catalog and metadata.
- v0.3 - Yandex Music.
- v0.4 - Web UI.
- v1.0 - Production cutover.

## Правила изменений

- Задача должна иметь понятный результат, критерии приемки и ограничения.
- Изменения схемы данных требуют миграции и теста.
- Секреты и runtime-данные не попадают в репозиторий и issues.
- Production cutover Navidrome и Music Assistant выполняется только после подтверждённой сохранности библиотеки и согласования.
- Удаление старой коллекции и уникальных записей не входит в автоматические задачи.
