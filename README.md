# Argus

Argus is a codebase exploration project built around semantic search and answers with source citations. This checkout provides a FastAPI backend foundation, a local PostgreSQL service with pgvector, and an independently installable Python CLI package.

## Prerequisites

- Python 3.12 with `venv` and pip.
- Docker with the Compose plugin and access to a running Docker daemon.
- `curl` for checking the live API.

The commands below use a POSIX shell. On Windows, use Git Bash for the shell examples, create each environment with `py -3.12 -m venv .venv`, and use the corresponding executables under `.venv/Scripts/`.

## Set up the backend

From the repository root, create the local settings file once.

```sh
cp backend/.env.example backend/.env
```

Set `POSTGRES_PASSWORD` in `backend/.env`. The example sets `POSTGRES_DB=argus` and `ARGUS_TEST_DB=argus_test`. Keep the test database name different from the development database name. PostgreSQL listens on `127.0.0.1:5432` by default. If port 5432 is in use, set `POSTGRES_PORT` to an available port in `backend/.env`. Compose and the backend both use that value. Shell environment variables take precedence over the file. Keep `backend/.env` local.

Generate a dedicated signing secret and set `ARGUS_JWT_SECRET` in `backend/.env` to the command's output. The API requires this secret at startup. Alembic uses only the database settings.

```sh
python3.12 -c 'import secrets; print(secrets.token_hex(32))'
```

From `backend/`, create the virtual environment and install the pins.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements-dev.txt
.venv/bin/python -m pip check
```

From the repository root, start PostgreSQL and wait for the health check. Create the test database once per database volume before running the backend tests.

```sh
docker compose --env-file backend/.env up -d --wait db
docker compose --env-file backend/.env exec -T db \
  sh -c 'createdb -U "$POSTGRES_USER" "${ARGUS_TEST_DB:?Set ARGUS_TEST_DB in backend/.env}"'
```

From `backend/`, migrate the development database and start the API with one worker.

```sh
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
```

In a second terminal, check the live API. Expect HTTP 200 and `Argus` as the OpenAPI `info.title`.

```sh
curl -fsS http://127.0.0.1:8000/openapi.json
```

Alembic enables pgvector in the development database. To verify the installed extension, run this from the repository root. Expect `vector` version `0.8.7`.

```sh
docker compose --env-file backend/.env exec -T db \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dx vector"'
```

## Authentication API

| Request | Send | Result |
| --- | --- | --- |
| `POST /auth/register` | JSON with `email` and `password` (15–128 characters) | `204` creates the account. `409` means the email is already registered. |
| `POST /auth/login` | JSON with `email` and `password` | `200` creates a device session and returns an `access_token`, `refresh_token`, `token_type`, and `expires_in`. |
| `GET /users/me` | `Authorization: Bearer <access_token>` | `200` returns the signed-in account's `id` and `email`. |
| `POST /auth/refresh` | JSON with the latest `refresh_token` | `200` returns a replacement token pair. Keep the new pair together. |
| `POST /auth/logout` | JSON with the device's `refresh_token` | `204` signs out that device. Repeating logout returns `204`. |

Access tokens expire after 15 minutes. Refresh works without an access token and renews the 30-day inactivity window up to the session's 365-day deadline. Send one refresh request at a time per device. Reusing a consumed refresh token revokes that device's session. If a successful refresh response is lost and the old token is retried, sign in again on that device. Access tokens issued before logout or revocation can still be used until they expire.

Registration and login share a limit of 10 attempts per connecting address in a 60-second window. A throttled request receives HTTP 429 and a `Retry-After` header. The server command above disables forwarded address headers so the limit uses the actual connection address. Invalid credentials and unusable tokens return HTTP 401. Token responses include `Cache-Control: no-store`.

## Install the CLI package

The CLI package installs independently of the backend. From `cli/`, create a separate virtual environment, install the pinned tools and the package, and verify the import.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --no-deps -r requirements-dev.txt
.venv/bin/python -m pip install --no-build-isolation --no-deps .
.venv/bin/python -m pip check
.venv/bin/python -I -c "import argus"
```

## Run local checks

Run these commands separately from `backend/` and `cli/`. The backend tests use `ARGUS_TEST_DB` on the running PostgreSQL instance and apply migrations to that database. The CLI tests run independently.

```sh
.venv/bin/python -m pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

To apply formatting, run `.venv/bin/ruff format .` in the corresponding project.

When finished, stop Uvicorn with `Ctrl+C`. From the repository root, stop Compose and retain the database volume.

```sh
docker compose --env-file backend/.env down
```

## Refresh dependency pins

Update the affected project's `pyproject.toml` and requirement files together. From that project's directory, create a temporary environment for resolution and update its pip so it can read the `dev` dependency group.

```sh
argus_pin_dir=$(mktemp -d)
python3.12 -m venv "$argus_pin_dir/.venv"
"$argus_pin_dir/.venv/bin/python" -m pip install --upgrade pip
```

1. Copy the runtime declarations from `[project].dependencies` into `"$argus_pin_dir/runtime.in"`, one requirement per line. If there are runtime dependencies, resolve them with the command below. Record every resolved package as an exact `==` pin in `requirements.txt`. Preserve declared extras such as `sqlalchemy[asyncio]`. The CLI currently has no runtime dependencies.

   ```sh
   "$argus_pin_dir/.venv/bin/python" -m pip install --dry-run --ignore-installed \
     --report "$argus_pin_dir/runtime.json" -r "$argus_pin_dir/runtime.in"
   ```

2. Resolve the `dev` group against the updated runtime pins. For the CLI, also copy the `[build-system].requires` entries into `"$argus_pin_dir/build.in"` and append `-r "$argus_pin_dir/build.in"` to this command. Keep `-r requirements.txt` at the top of `requirements-dev.txt` and pin the additional packages from the report. Retain platform markers such as the Windows-only Pytest dependency. [pip installation reports](https://pip.pypa.io/en/stable/reference/installation-report/)

   ```sh
   "$argus_pin_dir/.venv/bin/python" -m pip install --dry-run --ignore-installed \
     --report "$argus_pin_dir/dev.json" -r requirements.txt --group dev
   ```

3. Repeat the documented install with a fresh `.venv`, run `pip check`, and run the project's local checks.
