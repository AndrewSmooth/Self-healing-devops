# Подключение GitLab репозитория

Пошаговая инструкция для дипломной демки. Делается один раз на тестовом репо.

## 1. Создать тестовый проект на gitlab.com

Любой пустой проект на gitlab.com. Назовём его `self-healing-demo`. Запомни project ID
(виден в settings или в URL вида `gitlab.com/<user>/self-healing-demo/-/edit`).

В корень репозитория положи минимальный Maven-проект (можно скопировать из
[tests/fixtures/broken-java/](../tests/fixtures/broken-java/)) и файл `.gitlab-ci.yml`:

```yaml
stages: [build]

build:
  stage: build
  image: maven:3.9-eclipse-temurin-17
  script:
    - mvn -B compile
```

## 2. Получить Personal Access Token

GitLab → User Settings → Access Tokens → Create.
Scopes: `api` + `write_repository`. Запиши значение — больше его увидеть нельзя.

## 3. Сгенерировать webhook secret

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

## 4. Сгенерировать FERNET_KEY и положить в .env

```powershell
docker compose run --rm app python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Полученное значение — в `.env` под `FERNET_KEY=...`.

## 5. Поднять туннель для webhook

GitLab.com должен достучаться до твоего локального сервиса. Варианты:

**ngrok:**
```powershell
ngrok http 8000
# скопируй https://abcd-1234.ngrok-free.app
```

**cloudflared (без регистрации):**
```powershell
cloudflared tunnel --url http://localhost:8000
```

Сохрани публичный URL — он понадобится для webhook.

## 6. Подключить репо к сервису

```powershell
$body = @{
  gitlab_project_id = 12345678
  name = "self-healing-demo"
  default_branch = "main"
  gitlab_token = "glpat-..."
  webhook_secret = "<значение из шага 3>"
  llm_provider = "gemini"
} | ConvertTo-Json

Invoke-RestMethod -Uri http://localhost:8000/api/repos -Method POST `
  -Body $body -ContentType "application/json"
```

Должен вернуться `{"id": 1, ...}`. Загляни на `http://localhost:8000/` — репо появится в списке.

## 7. Прописать webhook в GitLab

В GitLab проекте: Settings → Webhooks → Add new webhook.

- **URL:** `https://<твой-туннель>/webhook/gitlab`
- **Secret Token:** значение из шага 3 (тот же `webhook_secret`)
- **Trigger:** только "Pipeline events"
- **SSL verification:** включено

Жми "Test → Pipeline events" — должен прийти 202 (если pipeline в проекте уже падал) или
"ignored" с причиной (если успешный).

## 8. Проверить end-to-end

Закоммить в репо заведомо сломанный Java-файл (например, удалив `;` в любом методе).
Push в main → GitLab запустит pipeline → он упадёт → webhook прилетит в наш сервис.

На странице `http://localhost:8000/` появится запись в "Последние попытки" со
статусом `FAILED` (это пока stub из шага 4a; реальная починка — в 4b).
