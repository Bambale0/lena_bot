# Production autodeploy

APIX deploys from branch `main` after the `APIX CI/CD` backend and webapp checks complete successfully.

## GitHub configuration

Create or update the `production` environment and set these secrets:

| Name | Value |
| --- | --- |
| `DEPLOY_HOST` | Production server IP or hostname |
| `DEPLOY_KNOWN_HOSTS` | Verified SSH host key line |
| `DEPLOY_SSH_PRIVATE_KEY` | Private Ed25519 deploy key |

The workflow accepts legacy `LENA_HOST` before `DEPLOY_HOST`. If both are
set, they must agree; remove or correct a stale alias in the effective
`production` environment (environment settings can override repository
settings). `vars.DEPLOY_PORT` takes precedence over `secrets.LENA_PORT`,
then the default is 22.

`DEPLOY_KNOWN_HOSTS` must contain an independently verified entry for the
effective SSH host and port. Use `[host]:port` for non-default ports. The
workflow does not automatically trust a scanned key. Verify any changed
fingerprint through an independent authorized server-management channel.

The preflight reports only the setting names, whether the pinned entry
matches, and a bounded connectivity classification; it never prints the
host, private key, or known_hosts content. `HOST_SECRET_CONFLICT`,
`KNOWN_HOST_MISMATCH`, `DNS_FAILED`, `TCP_TIMEOUT`, `TCP_REFUSED` and
`TCP_UNREACHABLE` distinguish configuration from network failures.
`TCP_REACHABLE` is not authentication: the actual SSH transfer and
execution still require the pinned live host key and deploy identity.
On persistent TCP timeouts investigate the runner-to-host network with
the hosting provider; do not disable firewall or host-key verification.

Set these variables on the repository or environment:

| Name | Value |
| --- | --- |
| `AUTODEPLOY_ENABLED` | `true` |
| `DEPLOY_USER` | `root` |
| `DEPLOY_PORT` | `22` |
| `DEPLOY_PATH` | `/root/mkdir/lena_bot` |
| `DEPLOY_APP_SUBDIR` | `artflow` |
| `DEPLOY_BRANCH` | `main` |
| `DEPLOY_PUBLIC_HEALTH_URL` | `https://apixbotai.com/api/v1/health` |

## Server requirements

The server checkout must already contain production `.env` at `artflow/.env`.
The deploy script never creates or overwrites `.env`.

The application loads its runtime credentials only from `artflow/.env`.
In particular, `NEIRONYCH_API_KEY` must come from this canonical file.
The existing `.env.neironych` is a separate local lab file: production Compose
must not load it. Leave that real file untouched; do not copy, rename, overwrite
or delete it as part of a production deployment or credential repair.

The `backend-quality` deploy-contract gate resolves Compose against synthetic
files in a temporary directory, including a conflicting lab value, to prevent
an optional local file from overriding or supplying production credentials.
These tests never read either real server secret file.

Required runtime tools:

- Git
- Docker Engine with the Compose plugin
- `curl`
- `flock`
- GNU `df` and `awk`

Before fetching or building, the deploy script requires at least 10 GiB available
on both the checkout filesystem and Docker root filesystem. Unknown capacity
or an unavailable Docker root also stops the deploy. This floor matches the
NEUROMIX minimum guard; it does not predict build size or replace capacity alerts.
The script does not delete media, backups, containers, volumes or images to
satisfy this guard.

## Deploy flow

The `deploy` job in `.github/workflows/ci.yml` requires all exact-SHA gates,
validates the SSH target and connectivity, then uploads and executes
`artflow/scripts/deploy-production.sh` over authenticated SSH. The script:

1. Acquires a deployment lock.
2. Fetches and fast-forwards `origin/main`.
3. Builds the webapp assets in a Node 22 container.
4. Validates `docker compose`.
5. Builds the app image.
6. Starts PostgreSQL and Redis.
7. Runs Alembic migrations.
8. Starts the app and Nginx.
9. Checks the public health URL.

The script does not run `git reset` and does not discard local production overrides.
If a future commit conflicts with local tracked changes, Git stops the deployment.

## Rollback

Revert the bad commit on `main`, wait for CI to pass, and let autodeploy deploy the reverted commit.
Database migrations are not automatically downgraded; use a forward repair migration after schema changes reach production.
