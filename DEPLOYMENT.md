# API Docker Hub build and manual production deployment

GitHub Actions runs tests, builds the production API image, and publishes it to:

```text
jbscosoft/binops-sys
```

Production deployment is intentionally manual. GitHub Actions does not connect
to the production server.

## GitHub Actions and Docker Hub

Create the GitHub repository secret:

```text
DOCKERHUB_TOKEN
```

It must contain a Docker Hub access token with read/write permission for the
shared `jbscosoft/binops-sys` repository.

The workflow publishes:

- `api-latest` for pushes to `main`.
- `api-YYYYMMDD-HHMMSS`, generated from the UTC build datetime, as the immutable deployment and rollback tag.

The shared repository can also contain tags such as `ui-latest`,
`ui-YYYYMMDD-HHMMSS`, and `db-18.4` without requiring separate Docker Hub
repositories.

Pull requests run tests without publishing an image. Pushes to `main` or
`testenv` run tests and publish images, but never deploy to the server.

## Files required on the production server

Place these files in `/opt/binops-sys-api`:

```text
compose.server.yaml
deploy/api.env
```

Prepare the directory:

```bash
sudo mkdir -p /opt/binops-sys-api/deploy
sudo chown -R "$USER":"$USER" /opt/binops-sys-api
cd /opt/binops-sys-api
chmod 600 deploy/api.env
```

The production environment should include:

```env
ENVIRONMENT=production
AUTO_CREATE_TABLES=false
DATABASE_URL=postgresql://admin:YOUR_URL_ENCODED_PASSWORD@database:5432/wasteops_db
CORS_ORIGINS=https://erisa.binopsug.com
JWT_SECRET_KEY=REPLACE_WITH_A_LONG_RANDOM_SECRET
```

Retain the remaining OTP, SMTP, Pahappa SMS, token-expiry, and authentication
values from `deploy/api.env.example`. Login OTPs sent by SMS use
`PAHAPPA_SMS_USERNAME`, `PAHAPPA_SMS_API_KEY`, and `PAHAPPA_SMS_SENDER_ID`.
Never commit `deploy/api.env`.

## Shared Docker network

The API and PostgreSQL containers communicate through the external network
`binops_backend`. Create it once:

```bash
docker network inspect binops_backend >/dev/null 2>&1 \
  || docker network create binops_backend
```

Both the API and database Compose files must declare this external network.
PostgreSQL must have the network alias `database`.

Verify:

```bash
docker network inspect binops_backend \
  --format '{{range .Containers}}{{.Name}} → {{.IPv4Address}}{{println}}{{end}}'
```

## Docker Hub login on the server

For a private repository, use a read-only Docker Hub token:

```bash
docker login --username jbscosoft
```

## Manual production deployment

First confirm the desired image exists in Docker Hub. Prefer the immutable datetime
tag shown in the successful GitHub Actions run.

Create `/opt/binops-sys-api/.deploy.env`:

```env
API_IMAGE_TAG=api-20260811-143025
```

Deploy:

```bash
cd /opt/binops-sys-api

docker compose \
  --env-file .deploy.env \
  -f compose.server.yaml \
  pull api

docker compose \
  --env-file .deploy.env \
  -f compose.server.yaml \
  up -d --remove-orphans api
```

The API listens on port `8001` inside its container and is published only on:

```text
127.0.0.1:9001
```

Caddy can therefore proxy `/api/*` to `127.0.0.1:9001`, while port `9001`
remains unavailable externally.

## Deploy `api-latest`

For a simple manual deployment of the latest API image from `main`:

```bash
cd /opt/binops-sys-api
API_IMAGE_TAG=api-latest docker compose -f compose.server.yaml pull api
API_IMAGE_TAG=api-latest docker compose -f compose.server.yaml up -d --remove-orphans api
```

Immutable datetime tags are recommended because they provide an exact rollback target.

## Verification

Check the container and API:

```bash
docker compose -f compose.server.yaml ps
docker inspect --format '{{.State.Health.Status}}' binops-sys-api
curl --fail http://127.0.0.1:9001/health
docker compose -f compose.server.yaml logs --tail=100 api
```

Check Docker DNS and PostgreSQL connectivity:

```bash
docker exec binops-sys-api \
  python -c "import socket; print(socket.gethostbyname('database'))"

docker exec binops-sys-api \
  python -c "import socket; connection=socket.create_connection(('database',5432),5); print('Database TCP connection successful'); connection.close()"
```

## Database migrations

Back up PostgreSQL before applying schema changes. Apply only reviewed migration
files required by the version being deployed. Do not automatically run
unreviewed migrations from the API container.

The API reads the RBAC and invoice payment tables, login-session metadata, SMS
delivery logs, staff links, the OTP provider setting and the password-change
flag. Before deploying a build with these features, verify that the matching
files in `migrations/manual/` through `033_link_users_to_staff.sql` have been
applied. The customer collection-route and multi-tenant RBAC migrations both
start with `026`; track them by full filename.

Apply `034_add_insert_actor.sql` followed by `035_add_update_actor.sql` in the
application schema. New rows record the logged-in username in both audit
fields. Later edits preserve `added_by` and use the logged-in editor for
`updated_by`. If there is no verified editor, the prior `updated_by` is kept,
with `added_by` as a fallback. The migration also fills missing `updated_by`
values from existing `added_by` values. A trusted maintenance job can set its
actor for a transaction with `SET LOCAL wasteops.added_by = 'maintenance-account'`.
Use the same trigger on new application tables, or rerun migration `035`.

## Manual rollback

Put the previous known-good tag in `.deploy.env`:

```env
API_IMAGE_TAG=api-20260810-091500
```

Then pull and recreate:

```bash
cd /opt/binops-sys-api
docker compose --env-file .deploy.env -f compose.server.yaml pull api
docker compose --env-file .deploy.env -f compose.server.yaml up -d api
curl --fail http://127.0.0.1:9001/health
```
