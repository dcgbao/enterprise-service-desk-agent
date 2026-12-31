# Demo authentication

Follow the [local setup](../data/seed/README.md) to initialize and seed PostgreSQL. The seed creates accounts with discarded random passwords. To enable sign-in for a synthetic account or rotate its password, run the corresponding command from the repository root.

```sh
docker compose run --rm init python -m app.db.demo_password demo.requester
docker compose run --rm init python -m app.db.demo_password demo.manager
docker compose run --rm init python -m app.db.demo_password demo.support
```

Use distinct generated passwords of 15–256 characters. Interactive input is hidden. For automation, pipe one line from a secret manager to the same command with `run --rm -T`. Keep passwords out of command arguments, environment files and transcripts. The initializer matches both the seed UUID and login, stores an Argon2id hash and revokes that account's sessions in one transaction. Reseeding preserves configured hashes.

## Browser contract

Compose sets `BROWSER_ORIGIN` to `http://127.0.0.1:3000` with the configured web port. Use that exact origin in the browser. An override must be a single canonical origin without a trailing slash. With no origin configured, the API exposes health routes only. Normal deployment requires the exact trusted HTTPS origin. The temporary AWS `DemoHttp` mode explicitly enables an HTTP ALB origin on port 80 and uses a cookie without the `Secure` flag. Use synthetic accounts only. See the [deployment runbook](../deploy/README.md#5-verify-routing-and-deployment-mode).

| Request | Contract |
| --- | --- |
| `POST /api/auth/login` | Send JSON fields `login` and `password` with the exact Origin. Success rotates the HttpOnly session cookie and returns the same fields as `/me`. |
| `GET /api/auth/me` | Return `user_id`, `display_name`, `roles` and `csrf_token` for the current session. Keep the CSRF token in memory. |
| `POST /api/auth/logout` | Send the exact Origin, cookie and `X-CSRF-Token` header. Success revokes this session, expires its cookie and returns 204. |

Sessions expire after eight hours. Cookies are host-only with `SameSite=Lax` and path `/`. HTTPS uses a Secure cookie with the `__Host-` prefix. The single process admits five attempts per normalized login and 30 total in a sliding minute, including successful logins. Two password checks may run concurrently. A 429 response includes `Retry-After` in seconds. Restarting clears the throttle. Database sessions survive restarts.

Protected routes use `Depends(current_actor)` for session, current role and CSRF checks. Apply the resource scopes and action guards in `app.services.authorization` as well. The guards do not perform business transitions or replace transactional checks under lock. Expose only explicitly authorized DTO fields.
