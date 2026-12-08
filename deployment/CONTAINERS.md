# Local container stack

This is a **local development convenience**, not a production deployment recipe. It uses intentionally non-production credentials, exposes PostgreSQL on localhost, and does not configure HTTPS, a trusted ingress, SMTP, backups, scheduled workers, or private object storage.

## Prerequisites

- Docker Desktop with Docker Compose v2
- Repository checkout on the `chore/containerize-local-stack` branch (or after this change is merged)

From the repository root:

```sh
docker compose -f compose.yaml up --build
```

The stack starts PostgreSQL, applies backend Alembic migrations, starts FastAPI, then starts Next.js.

- Frontend: http://localhost:3000
- API root: http://localhost:8000/
- Liveness: http://localhost:8000/api/v1/health
- Readiness: http://localhost:8000/api/v1/health/ready

Stop with `docker compose -f compose.yaml down`. To also delete the local database volume, use `docker compose -f compose.yaml down -v` (destructive; local database data will be removed).

## Important

Do not use the credentials or settings in `compose.yaml` outside local development. Before any public deployment, follow [deployment README](README.md) and its production gate. In particular, configure managed PostgreSQL with TLS, unique secrets, verified-email SMTP, exact HTTPS origins, trusted ingress controls, backups/restore testing, and the required scheduled workers. Keep diagnosis and model inference disabled unless their separate governance and validation gates are met.
