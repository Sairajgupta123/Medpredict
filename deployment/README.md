# Deployment readiness

This directory tracks the deployment gate for the MediPredict prototype. It does **not**
mean that a hosted environment is configured or that the application is production-ready.

## Current release position

- Frontend: Next.js production build and TypeScript checks run in GitHub Actions.
- Backend: FastAPI tests and PostgreSQL migrations run in GitHub Actions.
- API health endpoints:
  - `GET /api/v1/health` checks process liveness without PostgreSQL.
  - `GET /api/v1/health/ready` checks PostgreSQL connectivity.
  - `GET /api/v1/models/status` reports research artifact configuration only; it never loads
    models or enables inference.
- Skin-image intake requires private object storage and authenticated access.
- Symptom text handling is a limited phrase-review prototype, not diagnosis or triage.
- No deployment URL, hosting configuration, or production secrets are maintained here.

## Local integration smoke test

Run PostgreSQL using the repository's database setup, then start the backend and frontend
in separate terminals.

Backend (from `backend/`):

```bash
python -m pip install -e ".[dev]"
alembic upgrade head
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Frontend (from `frontend/`):

```bash
npm install
npm run typecheck
npm run build
npm run start
```

Set `DATABASE_URL` and the backend settings from the root `.env.example`. Set
`NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1` in `frontend/.env.local`.
When the frontend and backend use separate container networks, set
`MEDIPREDICT_API_INTERNAL_URL` to the backend's private service URL.

## PostgreSQL backup and restore

See [`postgres-backup-restore.md`](postgres-backup-restore.md) for the operator runbook and guarded scripts:

- `bash deployment/postgres-backup.sh` creates a custom-format backup and SHA-256 checksum with bounded local retention.
- `bash deployment/postgres-restore.sh` verifies the checksum and restores only after an explicit `ALLOW_DATABASE_RESTORE=YES` acknowledgement. Use a newly provisioned, isolated, empty database; never target production.
- Both scripts require a protected `PGPASSFILE` and reject inline URL passwords. Backups remain local until an operator copies them to separately encrypted storage.

These scripts do not replace managed PostgreSQL point-in-time recovery, off-site encrypted storage, scheduled execution, or a successful restore drill. Keep the production gate blocked until those controls are configured and tested.

### Production backup schedule contract

The repository does not provision a scheduler, remote backup destination, encryption key,
or managed-database point-in-time recovery. Configure these controls in the hosting
platform before treating PostgreSQL as protected:

- Define an owner-approved recovery point objective (RPO) and recovery time objective
  (RTO). Set the backup cadence to meet that RPO; do not assume the example's 14-day
  local file cleanup is a backup retention policy.
- Prefer managed PostgreSQL automated backups and point-in-time recovery. Add a
  scheduled `pg_dump` export only as a separately monitored recovery layer.
- Run `bash deployment/postgres-backup.sh` from a restricted backend operations
  environment using a dedicated read-only backup role, protected `PGPASSFILE`,
  TLS-enforced database URL, and a private temporary workspace.
- After the script succeeds, copy both the `.dump` archive and matching `.sha256`
  file to a separate encrypted storage account using workload identity or a
  short-lived credential. Verify the remote checksum after upload; do not treat
  a local-only file as an off-site backup.
- Use a non-overlapping scheduler job. Alert on non-zero exit, missing expected
  backup, remote upload/checksum mismatch, unexpected archive-size changes, or
  backup age exceeding the approved RPO. Never include connection strings,
  password-file contents or patient data in job logs.
- Perform a restore drill at an operator-defined cadence and after material
  infrastructure/schema changes. Restore only to a newly provisioned isolated
  database, run Alembic and synthetic application smoke tests, measure actual
  restore duration against the RTO, and record evidence in the release record.
- Retain backups according to the approved legal, privacy and recovery policy.
  Apply encryption at rest, least-privilege access, deletion controls and
  lifecycle rules to the remote destination. Keep encryption keys independent
  from the backup objects.

The backup script's local lock prevents concurrent runs on one shared filesystem;
it is not a distributed lock across separate runners. Ensure the scheduler itself
prevents overlapping jobs or uses a shared distributed lock when multiple runners
can execute the same backup schedule.

## Database connection and migration operations

The API uses SQLAlchemy connection pre-ping, a bounded connection pool, a 30-second pool wait limit, a 30-minute connection recycle interval, and a 5-second PostgreSQL connection timeout by default. Tune these settings to the managed database connection limit and number of API replicas. The combined maximum is approximately `replicas × (DATABASE_POOL_SIZE + DATABASE_MAX_OVERFLOW)`. Keep that total below the database application connection budget, leaving capacity for migrations, workers, monitoring, and administration.

Configure these environment variables per deployment:

- `DATABASE_POOL_SIZE` (default 5; allowed 1–50)
- `DATABASE_MAX_OVERFLOW` (default 10; allowed 0–100)
- `DATABASE_POOL_TIMEOUT_SECONDS` (default 30; allowed 1–120)
- `DATABASE_POOL_RECYCLE_SECONDS` (default 1800; allowed 60–86400)
- `DATABASE_CONNECT_TIMEOUT_SECONDS` (default 5; allowed 1–30)

Run migrations as a one-off release step, not independently in every API replica:

```bash
cd backend
alembic upgrade head
alembic current
```

Do not start or route traffic to the new API release until migrations succeed and readiness returns HTTP 200. Prefer backward-compatible expand/contract migrations. A failed migration requires operator review; do not blindly downgrade production schema or automatically roll back data changes. Restore a verified backup into an isolated environment before attempting recovery.

Verify the public, non-sensitive endpoints:

```bash
curl --fail http://127.0.0.1:8000/api/v1/health
curl --fail http://127.0.0.1:8000/api/v1/health/ready
curl --fail http://127.0.0.1:8000/api/v1/models/status
curl --fail http://127.0.0.1:3000/
```

Expected health responses are HTTP 200. The readiness endpoint must not be treated as
successful unless it can execute its database query. Model status must continue to report
`clinical_diagnosis_enabled: false` and `inference_enabled: false` for both research
capabilities until an independently reviewed model release is explicitly implemented.

Then manually verify login, logout, symptom phrase review, skin-image intake denial when
storage is not configured, and owner-scoped history/review authorization using test accounts
and synthetic non-identifiable data only. Never upload real patient images or symptoms to
a test environment without an approved privacy and consent process.

## Ingress and client-IP trust boundary

The repository currently contains no reverse-proxy, API-gateway, WAF, or container
ingress configuration. The API therefore does not derive a client identity from
`X-Forwarded-For` or other forwarded-client headers, and its authentication
throttles remain per-email only. Do not enable framework-level forwarded-header
trust or add IP-based application throttling until the hosting topology and exact
trusted proxy hop count are known.

At deployment, configure the edge to:
- discard client-supplied forwarding headers and write canonical values itself;
- expose the API only through the trusted ingress (or explicitly document any
  direct-access exception);
- enforce per-IP/network limits for registration, login, verification and reset
  endpoints, with stricter controls for credential attempts;
- pass forwarded headers only from documented proxy addresses and configure the
  ASGI server's trusted-proxy allowlist to those addresses only;
- test direct-origin access, spoofed forwarding headers, IPv4/IPv6 behavior and
  legitimate shared-NAT traffic before enabling the policy.

Until this is verified, per-email throttling is only a supplemental control and
must not be represented as protection against distributed or email-rotation abuse.

## Frontend session and browser-request boundary

The frontend auth proxy keeps the bearer token in the `medipredict_session`
HttpOnly cookie; browser JavaScript receives only the user/session metadata.
The cookie uses `SameSite=Lax`, `Path=/`, and the `Secure` attribute in
production. Login and registration are bounded same-origin JSON proxies, and
only an explicit login creates a browser session. Logout revokes the upstream
session before clearing the cookie; transient upstream failures preserve the
cookie so the user can retry. Authenticated account deletion clears the browser
cookie only after the upstream request succeeds.

All frontend state-changing API route handlers must validate the browser
`Origin` against the externally visible `Host` and protocol before forwarding
the request. The current route audit covers login, registration, logout,
verification, password reset, account deletion, skin-image intake and consent
revocation, symptom normalization and catalog matching. Private account export
and session/profile reads are GET-only and require the HttpOnly session cookie.
Keep this inventory synchronized whenever a new state-changing route is added.

The origin helper accepts exactly one `X-Forwarded-Proto` value (`http` or
`https`) because Next.js may run behind an internal HTTP hop; comma-separated
chains and unsupported protocols are rejected. This header is security-sensitive:
the public ingress must overwrite client-supplied forwarded-protocol headers,
preserve the canonical Host, and be the only network path to the frontend.
Do not treat the application check as proof of proxy trust; verify spoofed
forwarded headers and HTTPS behavior at the deployed edge. The repository's
production smoke script exercises missing, malformed and cross-origin Origin
rejections, but does not replace those ingress tests.

## Scheduled operational jobs

Run the account-erasure worker every 15 minutes from the backend environment using
the privacy-safe wrapper:

```bash
bash deployment/run-worker.sh account-deletion
```

It claims at most 25 pending or abandoned requests per run (maximum batch size 100),
revokes reviewer access before deleting private objects, retries storage failures, and
prints aggregate counts only. Alert on repeated failures and ensure the worker has the
same database access and private object-store permissions as the API. Do not report an
account as fully erased until the request reaches `completed`.

Run the authentication throttle and email-verification token cleanups daily:

```bash
bash deployment/run-worker.sh auth-rate-limit-cleanup
bash deployment/run-worker.sh email-verification-cleanup
```

Each job deletes a bounded batch and prints aggregate counts only. Schedule repeated
runs if a backlog exceeds one batch.


Also configure IP/network-level limits at the trusted ingress (API gateway, reverse proxy, or WAF); the application-level per-email limits are not a replacement for edge protection.

When private skin-image storage is deliberately enabled, also schedule the bounded image
retention worker from the backend environment (for example, every 15 minutes):

```bash
bash deployment/run-worker.sh skin-image-retention
```

The worker processes at most 100 expired image records per run by default (maximum 500),
deletes objects through the configured private S3-compatible adapter, revokes expired
reviewer scopes, and reports aggregate counts only. A failed deletion remains marked
`deletion_pending` for a later retry; the worker exits non-zero if any deletion failed.

### Scheduler contract for private image retention

The repository intentionally does not select a hosting vendor or install a scheduler.
A production operator must provision the scheduled job explicitly; a green CI run or
healthy API does not mean this worker is running.

Use the following contract when creating the platform CronJob/scheduled task:

- **Cadence:** every 15 minutes, using UTC.
- **Command:** from the same immutable backend release image and working directory as
  the API, run `bash deployment/run-worker.sh skin-image-retention`.
- **Environment:** inject the same reviewed `DATABASE_URL`, `SKIN_IMAGE_S3_BUCKET`,
  `SKIN_IMAGE_S3_REGION`, `SKIN_IMAGE_S3_ENCRYPTION`, optional KMS/HTTPS endpoint
  settings, and workload-identity/IAM role used by the API. Do not copy long-lived
  cloud credentials into the job definition when workload identity is available.
- **Timeout:** set `WORKER_TIMEOUT_SECONDS=600` for a 15-minute cadence, leaving
  recovery time before the next scheduled invocation. Do not set the timeout equal
  to or longer than the schedule interval.
- **Concurrency:** configure the scheduler to forbid overlapping executions where
  supported. Database row locks and two-hour deletion leases are additional fencing,
  not a replacement for monitoring or scheduler policy.
- **Retries/alerts:** retain the scheduler's failed-job state and alert on non-zero
  exit, timeout, missing successful run, repeated `possible_backlog=true`, or
  `deletion_pending` rows older than the operator-approved recovery target.
  Keep logs aggregate-only; do not add image IDs, patient identifiers, object keys,
  or exception payloads to alert labels.
- **Release coupling:** deploy the worker from the same commit as the API schema and
  retention code. Run `alembic upgrade head` as a release step before scheduling a
  worker that uses the new schema.

Before enabling real image intake, execute one controlled end-to-end rehearsal in a
non-production account and bucket using synthetic images: upload, verify private
object/checksum, allow the retention deadline to expire (or use a test-only short
retention setting), run the scheduled command, confirm all object versions/delete
markers are gone, confirm the row reaches `deleted`, and confirm the consent/audit
records remain. Also test a denied delete permission and verify the worker exits
non-zero while the image remains retryable. Record the scheduler resource ID,
cadence, last successful execution, IAM policy review and rehearsal evidence in the
release record. Do not mark the production gate complete until these checks pass.

When an owner withdraws image-history consent, the API records an immediate
retention-expiry marker before attempting object deletion. If storage is unavailable,
the scheduled worker retries that pending deletion after its two-hour lease, even when
the owner had never configured a retention schedule. Other deletion flows retain their
own explicit retry/reconciliation path. A pending deletion is leased using its persisted
request timestamp: another retention worker will not reclaim it immediately, and an
abandoned/failed claim becomes eligible again after two hours. Schedule the worker frequently enough to meet the documented
retention recovery target and alert on repeated failures.
Do not enable image intake until private bucket access, encryption, lifecycle policy,
retention duration, monitoring and recovery have been reviewed. The worker is not a
substitute for an object-store lifecycle policy or an operational alert on repeated failures.

## Worker backlog signals

Each bounded worker emits `possible_backlog=true|false` in its aggregate summary.
For account deletion, this is based on a one-row look-ahead beyond the selected batch.
For retention and the two token/rate-limit cleanup jobs, it is a conservative signal:
the configured batch was filled, so additional eligible work may remain. It does not
claim an exact queue depth. Alert on repeated `possible_backlog=true` runs and keep
the scheduled cadence frequent enough to drain work; investigate persistent backlog
or non-zero exit codes. These signals contain no user or image identifiers.

## Privacy-safe worker execution wrapper

For scheduled execution, prefer the allowlisted wrapper so the scheduler receives a
bounded duration, exit status and aggregate-only summary without replaying raw worker
stderr or tracebacks:

```bash
bash deployment/run-worker.sh account-deletion
bash deployment/run-worker.sh skin-image-retention
bash deployment/run-worker.sh auth-rate-limit-cleanup
bash deployment/run-worker.sh email-verification-cleanup
```

Set `WORKER_TIMEOUT_SECONDS` per job (default 900; allowed 1–86400). The wrapper
accepts only the four named worker jobs, propagates non-zero worker/timeout exit codes,
and emits a low-cardinality `worker_run` status line with duration. It prints only
recognized aggregate summary lines; raw exception text and stderr are discarded to
avoid leaking identifiers or credentials into scheduler logs. Use the scheduler's
exit-code alerting and retain aggregate logs according to the incident policy.

## Private S3 image deletion and versioning

The S3 adapter uses server-side encryption and never sets a public ACL. For
unversioned buckets, deletion uses the idempotent `DeleteObject` operation.
For buckets with versioning enabled or suspended, deletion enumerates versions
and delete markers for the exact opaque image key and permanently removes them
in bounded batches. A partial version-delete response is treated as a failure,
so the retention/account-erasure worker leaves the database record pending for
retry instead of marking the image deleted.

The adapter calls `GetBucketVersioning` before every permanent deletion,
including unversioned buckets, so grant that bucket-level permission to the
retention/deletion worker for the configured image bucket in all configurations.
If bucket versioning is enabled or suspended, it additionally requires
`ListBucketVersions` on that bucket and `DeleteObjectVersion` only under the
`skin-images/*` object prefix, in addition to the required object put/get/delete
permissions. For an unversioned bucket, the adapter uses `DeleteObject` after
confirming versioning is not enabled or suspended. Do not grant bucket-wide
administrative access. Verify the policy against the actual cloud provider and
test denied/partial-delete behavior before enabling image intake.

When `SKIN_IMAGE_S3_ENCRYPTION=aws:kms`, the worker/API role also needs KMS
permissions on the one configured customer-managed key (and the key policy must
allow that role): `kms:GenerateDataKey` for encrypted uploads and
`kms:Decrypt` for image retrieval. The adapter requests S3 checksum metadata
with `HeadObject(ChecksumMode=ENABLED)`; for SSE-KMS checksum retrieval, grant
both `kms:Decrypt` and `kms:GenerateDataKey` on that same key. Scope these
permissions to the configured key ARN, not all account keys. Validate upload,
HEAD/checksum reconciliation, retrieval and deletion using the actual role
before enabling image intake. For `AES256` (SSE-S3), no customer-managed KMS
permissions are needed.

Configure an independent bucket lifecycle policy for current and noncurrent
versions, expired delete markers, and incomplete multipart uploads. The
application retention worker remains the authoritative per-record expiry and
consent workflow; a bucket lifecycle policy is defense in depth and must not
delete objects before the disclosed application retention deadline. Confirm
lifecycle behavior with synthetic objects in a non-production bucket.

## Operational monitoring and alerting

The application exposes liveness and database-readiness separately; configure the
platform to probe `/api/v1/health` for process liveness and
`/api/v1/health/ready` for traffic readiness. A readiness failure should remove
the instance from service and page the database/platform owner according to the
deployment's incident policy. Do not expose database exception details in probes.

For scheduled workers, capture exit code, start/end time, duration and aggregate
counts from stdout/stderr. Never forward raw exception payloads, request bodies,
email addresses, image identifiers, object keys or tokens into alert labels.

Alert and investigate when:
- any account-deletion batch exits non-zero or reports `failed > 0`;
- pending account-deletion backlog grows or its oldest request exceeds the
  operator-defined erasure service target;
- authentication-throttle or verification-token cleanup repeatedly fails or
  leaves a growing backlog;
- any image-retention batch exits non-zero, reports failed deletions, or leaves
  `deletion_pending` objects beyond the configured operational recovery target;
- database readiness, migration checks, backup verification or restore drills fail.

Dashboard at minimum: API liveness/readiness, HTTP 5xx and 429 rates, worker
success/failure counts and duration, deletion backlog age, expired-image cleanup
counts, database connection saturation, backup age/checksum status and last
successful restore-drill timestamp. Keep labels aggregate and low-cardinality;
do not use user IDs, emails, symptoms or image IDs as metric dimensions.

A green health probe does not prove that scheduled workers, object storage,
backups, SMTP delivery or clinical governance are healthy. Track each as a
separate operational dependency and keep the release gate blocked until verified.

## Production gate — not yet cleared

Before exposing the application publicly, complete and independently verify all of the
following:

- [ ] Deploy frontend and API behind HTTPS with trusted certificates.
- [ ] Configure a managed PostgreSQL database, backups, restore test, migrations and
      least-privilege credentials, TLS-enforced connections (sslmode=require or stronger), and verified backups.
- [ ] Set a unique random `APP_SECRET_KEY` (at least 32 characters); rotate any secret
      that may have been used outside local development.
- [ ] Set `REQUIRE_VERIFIED_EMAIL=true`, configure working SMTP host/sender with STARTTLS,
      and verify the full registration → email verification → login flow. Production API
      startup now fails closed when email verification, PostgreSQL, HTTPS origins or SMTP
      requirements are missing.
- [ ] Set exact production `CORS_ORIGINS` and `FRONTEND_BASE_URL`; do not use wildcards
      with credentialed requests.
- [ ] Configure secure cookie behavior for the actual frontend/API topology and verify
      CSRF/origin protections in the deployed environment.
- [ ] Configure the trusted reverse proxy to overwrite (not append or pass through
      client-supplied) `X-Forwarded-Proto`, preserve the canonical `Host`, and accept
      forwarded headers only from known proxy hops; verify same-origin checks over HTTPS.
- [ ] Configure trusted-ingress IP/network rate limiting, schedule the daily
      `bash deployment/run-worker.sh auth-rate-limit-cleanup` job, and monitor abuse; complete
      account recovery, email verification,
      and a reviewed token refresh/revocation design.
- [ ] If image intake is enabled, configure a private encrypted object bucket, public
      access blocking, least-privilege IAM, `SKIN_IMAGE_RETENTION_DAYS` (1–3650),
      retention/deletion jobs, lifecycle policy, backups, and access audit monitoring.
      Production startup fails when a bucket is configured without an explicit retention
      period; intake records expiry per image and discloses the period before consent.
- [ ] Verify that logs, traces, analytics and error reporting never capture passwords,
      bearer tokens, symptom text, image bytes, object keys or other sensitive payloads.
- [ ] Complete security, privacy, accessibility and operational reviews; document incident
      response and a tested rollback procedure.
- [ ] Keep clinical diagnosis, triage, treatment advice and model inference disabled unless
      the relevant datasets, model artifacts, validation, clinical oversight and governance
      have been independently approved.

## Release evidence

Record the deployed commit SHA, frontend URL, API URL, migration revision, CI run links,
smoke-test timestamp and reviewer sign-off in the release record when a real environment
has been provisioned. Do not place credentials, patient data, or private object URLs here.
