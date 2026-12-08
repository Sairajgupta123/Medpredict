# Render deployment (Blueprint)

This repository includes a Render Blueprint in `render.yaml`. It defines a PostgreSQL database, a Docker-based FastAPI service, and a Node-based Next.js service.

## Before creating resources

Render services and database may incur charges depending on the plan selected. Review the plan and pricing shown in your Render account before confirming creation.

1. Create a Render account and open the Render Dashboard.
2. Choose **New → Blueprint** and connect `Sairajgupta123/Medpredict`.
3. Select branch `deploy/render-blueprint` for the initial review (after this PR is merged, use `main`).
4. Review the resources and costs before applying the Blueprint.

## Required environment values

The Blueprint intentionally leaves sensitive/provider-specific values unsynced. Configure these in the Render Dashboard:

- API `DATABASE_URL`: use the database's **internal** connection URL and append `?sslmode=require` (or `&sslmode=require` if it already has query parameters). The API expects PostgreSQL TLS in production.
- API `FRONTEND_BASE_URL`: the deployed frontend's exact HTTPS URL.
- API `CORS_ORIGINS`: the same frontend origin, without a path (for example, `https://your-frontend.onrender.com`).
- API SMTP values: a working SMTP host, username/password if required, and sender email. Verification email is mandatory in production.
- Frontend `NEXT_PUBLIC_API_BASE_URL`: the API's public HTTPS URL followed by `/api/v1`.

Because the service URLs are assigned by Render, deploy the resources first, then set these values and redeploy. If Blueprint creation requires values before services exist, create the PostgreSQL database first in Render, then use its internal URL. Never put real secrets in GitHub.

## Deployment caveats

- Skin-image storage remains disabled unless private S3-compatible storage and retention are configured.
- Research model artifacts are not loaded and inference/clinical diagnosis are disabled by design.
- Configure backups and test restore before handling real user data.
- Verify API health at `/api/v1/health` and test registration, email verification, login, and database readiness before sharing the site.
