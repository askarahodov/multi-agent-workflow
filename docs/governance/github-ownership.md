# Владение компонентами и GitHub review

Задача #345. Проект для согласования. Каноническая карта областей — [OWNERSHIP](../architecture/OWNERSHIP.md). CODEOWNERS должен отражать утверждённых людей/команды с доступом и реальной независимой проверкой, а не создавать фиктивные идентичности.

Проверенный факт: репозиторий принадлежит askarahodov. Отдельные GitHub identity владельцев подсистем и независимых проверяющих в текущей сессии не согласованы. Не назначать автоматически владельца репозитория единственным reviewer всех подсистем: это не доказывает разделение полномочий.

Перед добавлением CODEOWNERS: утвердить владельцев для orchestration, agent-management, QA, runtime, frontend, shared, tools, docs, CI; проверить их GitHub доступ, покрытие путей и отсутствие ошибочных паттернов. Отдельно проверить ruleset #44 и обязательное review. CODEOWNERS не заменяет branch protection.

В этом PR GitHub поддерживаемые файлы CONTRIBUTING/SECURITY и шаблоны размещены в .github, чтобы не конфликтовать с корневым layout guard. Осталось согласование CODEOWNERS и независимая приёмка; применимые поля и шаблоны проверяются в CI проекта #345.

## Ветки и завершение задач

GF-06/GF-07/GF-10 обязательны: один Issue/PR/ветка, после принятого merge удалить source branch и связанный чистый локальный worktree; проверить удаление на GitHub и локальном хосте. Не удалять ветку только потому, что закрыт PR, исчез upstream или истекло 48 часов. Учитывать squash receipt, точный head, опубликованный merge, зависимые PR и уникальные коммиты. Ветки без PR, release/hotfix и отдельная external QA coordination line подлежат явной классификации. Автоматический удалённый audit и безопасная локальная очистка в scripts/git/maintenance; см. docs/branch-cleanup. GitHub auto-delete проверяется по API, не предполагается.

## Ограничение незавершённой работы (WIP)

Решение владельца от 26.11.2026: максимум 5 одновременно незавершённых задач с рабочими ветками/PR, предпочтительно 3. Считать draft, ожидающие CI/review и активные рабочие ветки без PR; stacked PR не исключать из лимита. Служебные и поддерживаемые релизные ветки инвентаризируются отдельно. При превышении лимита запрещено начинать новые задачи или создавать новые рабочие ветки/PR: сначала завершить текущие либо обоснованно разрешить их блокеры. Не закрывать Issues/PR искусственно ради лимита. Считать один исходный Issue, одну ветку и один PR основной единицей работы. Контроль выполняют координатор, автоматизация разработки и принимающий; это не автоматический GitHub ruleset.

Приоритет стабилизации: #359 и #357; затем #316/#317 и #350–#356 с соблюдением зависимостей. #354 зависит от #352: проверки для PR в main не запускаются полностью на stacked base. Не ослаблять CI; после принятого merge родителя перепроверить кандидат #354, перенести base на main и получить все обязательные проверки. Не создавать дублирующий PR. До получения независимого согласования и выполнения GF-09 merge запрещён.

## Пилот автоматизированного review

См. `docs/governance/automated-review-pilot.md` и GF-09 §4.2. Пилот только после принятия bootstrap; EVIDENCE_READY не равно формальному approval, не меняет WIP и не разрешает обход GitHub protections. Human approval для чувствительных изменений сохраняется.

## Проверка PR metadata и squash subject (#345)

Инцидент `b9c9ebb` / GitFlow run 46365122931: PR #363 прошёл CI, но squash-коммит с кириллической первой буквой summary нарушил GF-04. На следующем main `1d1fc0b` 8/8 workflows PASS. Исторический FAIL сохраняется, историю не переписывать. Причина: CI проверял commits кандидата, не предполагаемый заголовок squash-коммита.

GitFlow проверяет PR title из настоящего GitHub event по `load_pattern` canonical checker **из trusted base**. Поля передаются как данные, без shell interpolation. При ручном override заголовка оператор обязан на актуальном доверенном main выполнить точный preflight:

```sh
python3 scripts/git/gitflow-hooks/check_commits.py --repo . --subject 'feat(contracts): enforce versioned schema evolution (#365)'
```

Проверка только читает правила и возвращает код; она не создаёт commit, не отправляет review, не разрешает merge. GitHub API может принимать override независимо от CI, поэтому обязательна проверка фактически передаваемой строки. Не заменять post-merge GF-04 и audit. Не менять GitHub settings/ruleset автоматически.

Quality Gate проверяет `.github/ISSUE_TEMPLATE`, CONTRIBUTING/SECURITY, PR template и метаданные реального ready PR. Поля: Refs (один исходный Issue), Requirement IDs / ADR / contracts, Local make check (PASS/NOT_RUN с причиной, FAIL не считается готовым), CI evidence (PENDING с причиной или Actions URL), Doc impact, Risks / rollback, Blocked / limitations. Draft допускает незаполненные поля; подлинный in-repository Dependabot — исключение только для human template, не для остальных gates. Код-блоки, цитаты, HTML-комментарии, placeholder и дубли не являются metadata. Проверка присутствия не удостоверяет evidence и не снимает независимое review или live/production gate. CI сам выполняет actual tests; PENDING в тексте не является PASS. Пример в `scripts/git/tests/test_pr_governance.py` и PR #345 implementation; не создавать фиктивный Issue для демонстрации.

CODEOWNERS остаётся отсутствующим, пока реальные владельцы и доступы не согласованы. Не добавлять вымышленные identity. Scoped merge authorization для #363–365 исчерпано; оно не применяется к этому PR.
