# Argus

Argus is a codebase exploration project built around semantic search and answers with source citations. This checkout provides a FastAPI backend foundation, a local PostgreSQL service with pgvector, and an independently installable Python CLI package.

## Prerequisites

- Python 3.12 with `venv` and pip.
- Docker with the Compose plugin and access to a running Docker daemon.
- `curl` for checking the live API.
- Git on a POSIX system such as Linux, macOS, or WSL for repository ingestion.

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

From `backend/`, download the pinned tokenizer JSON once before running repository ingestion or backend tests.

```sh
mkdir -p assets
curl --fail --location \
  https://huggingface.co/jinaai/jina-embeddings-v2-base-code/resolve/516f4baf13dec4ddddda8631e019b5737c8bc250/tokenizer.json \
  --output assets/jina-code-tokenizer.json
```

Argus loads this local file and verifies its SHA-256 digest, `b01c78a902aa4facb2f47f95449f48e2f7bbfea5d2472ee2f6ce92323c6f86e5`. Chunking uses the tokenizer offline with special tokens enabled and truncation disabled. [Pinned tokenizer asset](https://huggingface.co/jinaai/jina-embeddings-v2-base-code/blob/516f4baf13dec4ddddda8631e019b5737c8bc250/tokenizer.json)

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

## Repository API

Sign in and send `Authorization: Bearer <access_token>` with each request.

| Request | Result |
| --- | --- |
| `GET /repositories/discover?url=…&page=1` | List up to 30 branches for a public HTTPS GitHub repository. Use `next_page` to request the next page. |
| `POST /repositories` | Send JSON with `url` and optional `branch`. Argus uses the default branch when omitted. A `202` starts or joins an ingestion. A `200` reuses a completed result for the same commit and current processing rules. Both return `association_id`, `ingestion_id`, and `state`. |
| `GET /repositories/{association_id}/ingestions/{ingestion_id}` | Poll the target commit, state, stage, file counts, and any failure reason. The terminal states are `ingested`, `failed`, and `interrupted`. |
| `GET /repositories` | List your tracked repository branches and their availability. |
| `DELETE /repositories/{association_id}` | Remove your association and its progress access. Returns `204`. |

Ingestion continues after the client disconnects. Repeat the same add request after a failure or interruption to retry. A `409` means a different snapshot of the branch is in progress. A `503` includes `Retry-After` when verification or queue capacity is temporarily unavailable. A completed manifest has `index_ready=false` until searchable indexes are implemented.

Run the API with one worker. It processes one ingestion at a time and queues up to eight more. Git fetches one branch at depth one with a 120-second deadline, 64 KiB of retained diagnostics, and a 512 MiB sampled disk limit. Argus rejects repositories reported above 256 MiB, caps each scan at 10,000 tracked entries, and skips files over 1 MiB. The scan has a five-minute deadline, with a separate 120-second limit on each Git blob read.

Argus parses each eligible file and splits it into chunks of up to 512 tokens. Files with syntax errors use text-based chunking. After rechecking access, Argus saves the file manifest and result counts and removes the temporary clone. Source text and chunks are transient. A restart marks unfinished attempts interrupted and clears abandoned clone directories.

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
