# medalize_be — DocGet backend

Django REST API backing the DocGet mobile app (and the couple of public
share-link pages on `medalize_web`). See the top-level `../CLAUDE.md` first
for product context, brand-name history, and cross-repo decisions — this
file is backend-specific.

**Live in production**: `https://api.docget.az` — real HTTPS, Hostinger VPS,
Docker Compose (`db`, `redis`, `web`, `nginx`, `worker`, `beat`). Verify with
`curl https://api.docget.az/api/health/` before assuming otherwise.

## Stack

Django 6, DRF, `djangorestframework-simplejwt` (JWT auth), Postgres,
Redis + Celery (cache + async tasks + beat schedule), Cloudinary (media CDN),
Firebase Admin SDK (push), `phonenumbers` (AZ phone validation), Payriff
(payments, one provider abstraction, mock provider for local dev).

Run tests: `python manage.py test --settings=config.test_settings` (needs a
local Postgres, default creds `postgres`/`postgres` — `config.test_settings`
swaps cache/email to in-memory so Redis isn't required). Also run
`manage.py check` and `makemigrations --check --dry-run` — both should be
clean. As of 2026-09-14: **857 tests**, 2 known-unrelated pre-existing
failures in `apps/notifications/tests/test_sms.py` (SMS provider request
shape — `1sms.az`'s real field names never got confirmed, see below), full
run takes ~8 minutes so background it. `../run_tests.sh backend` wraps all
of this.

## Apps (`apps/`)

`core` (i18n registries — cities/regions/specializations, as JSON not
gettext, see below; geocoding proxy; shared upload/storage helpers),
`users` (auth, JWT, `User`/`DoctorProfile`/`PatientProfile`, phone/OTP),
`doctors` (workplaces, working hours, blocked periods — all
`IsDoctorVerified`-gated), `hospitals` (hospital account type + doctor
roster/invite flow, layered on top of doctors), `appointments` (booking,
slots, reviews, favorites, waitlist), `messaging` (patient↔doctor threads),
`records` (medical record uploads), `prescriptions`, `medications` (dose
reminders — scheduling is mobile-local, no server beat task for this one),
`family` (dependent profiles, consent flow), `notifications` (push/email/SMS
dispatch, preferences, Celery tasks), `payments` (Payriff integration),
`subscriptions` (doctor paid plans).

## Auth — read before touching anything here

**Phone + password + OTP, Azerbaijan-only. No email exists anywhere in this
system** — `User.email` was fully dropped (column and all) in the 2026-08-11/12
migration. OTP verifies phone ownership at register/change/reset; it is NOT
passwordless, and NOT required on every login. `phone` is `USERNAME_FIELD`,
normalized to E.164 via `apps/users/phone.py`, hard-restricted to region `AZ`
+ mobile-type numbers (doubles as an anti-abuse filter — don't loosen this
without a reason). `_send_email()` in `apps/notifications/tasks.py` is an
intentional permanent no-op, kept as a function (not deleted) so a future
email channel has exactly one place to rewire — don't "clean it up."
`send_transactional_email` is a *different*, still-functional task (used by
`apps.family`'s dependent-consent notices) that takes a raw address, not a
`User` — don't confuse the two.

JWT embeds `role` as a claim (refresh/`/me` never needs a DB round-trip for
it just to know role). Social login (Google/Apple) links by
`(provider, provider_uid)` only — no email-match bridge exists anymore. A
social sign-up with no existing link gets a stateless, signed,
15-minute-TTL `pending_social_token` and must complete phone collection via
`POST /auth/social/complete/` before an account exists.

## Timezone — Asia/Baku, single-market assumption, already mostly correct

`settings.TIME_ZONE = env('TIME_ZONE', default='Asia/Baku')`, `USE_TZ=True`.
**Every doctor/patient/workplace is treated as being in this one zone** — see
the long comment right above `TIME_ZONE` in `config/settings.py` before
changing it; if this ever needs to become per-workplace (multi-country
expansion), that comment says so explicitly.

DRF's default `DateTimeField.to_representation()` already calls
`timezone.localtime()` — **every API response already sends the correct
`+04:00`-offset Baku time**, verified directly (`DateTimeField().to_representation(timezone.now())`
→ `"...+04:00"`). The gotcha that actually bit this codebase: anywhere code
formats a `DateTimeField` *directly* with `.strftime()` instead of going
through DRF serialization — e.g. building a push/email notification's
message text — prints the raw UTC instant, four hours off. Fixed in
`apps/notifications/tasks.py` (via a `_local_date_str()` helper — 2026-09-14)
after it went unnoticed for a while; if you add a new notification task that
interpolates an appointment time into message text, use
`timezone.localtime(dt)` before formatting, and check the regression test in
`apps/notifications/tests/test_tasks.py`. Slot-generation/working-hours logic

(`apps/appointments/views.py`, `serializers.py`) already does this correctly
via `timezone.make_aware(datetime.combine(local_date, wh.start_time))` — that
pattern was fine, it was purely the notification-text code that missed it.

`CELERY_TIMEZONE` matches `TIME_ZONE` now too. Every current
`CELERY_BEAT_SCHEDULE` entry is `timedelta`-based (interval, not
wall-clock), so this setting currently has no visible effect — but the first
`crontab(hour=...)` schedule anyone adds will actually depend on it being
right, so don't revert it to `'UTC'`.

## i18n — JSON registry, not gettext

Despite what an old plan doc says, backend i18n is **not** Django gettext
`.po`/`.mo` files. It's plain JSON dict lookups: `apps/notifications/i18n/templates.json`
(notification text), `apps/users/i18n/specializations.json` (doctor
specialization labels), `apps/core/i18n/{locations,regions}.json` (AZ
city/region registry — 75 entries, 11 cities of republican subordination +
64 districts, 14 economic regions), `apps/assistant/i18n/messages.json`.
`User.language` (6 choices) drives which translation a given user sees;
`viewer_language()` falls back to a `?lang=` query param for anonymous
requests (public share-link endpoints). All 6 languages have real,
hand-verified translations for the well-known content; the AZ location
registry's fr/zh coverage is honestly disclosed as partial (~12 well-known
places translated, the other ~63 obscure rayons fall back to English rather
than fabricated translations) — don't "complete" that without a native
speaker, per the existing docstring in `apps/core/i18n/__init__.py`.

## Media / uploads — Cloudinary, signed, never public

Doctor diplomas and avatars upload to Cloudinary's `authenticated` delivery
type via `apps/core/storage.py::PrivateMediaMixin` — always a signed URL,
optionally genuinely time-limited (5 min) if `CLOUDINARY_AUTH_TOKEN_KEY` is
set. This replaced a real pre-launch vulnerability (diplomas were publicly
fetchable with non-randomized filenames) — **reuse this exact pattern for
any future patient-file feature; never reintroduce public/local media
serving for anything containing PII.** Filenames are randomized
(`apps/core/uploads.py`), extensions derived from validated content, not
client input. `PIL.Image.MAX_IMAGE_PIXELS` is capped (decompression-bomb
guard).

## Entitlements / subscriptions

Doctor-only paid plans (Başlanğıc 19.99 AZN / Peşəkar 39.99 AZN, 7-day trial
starting at *verification* not registration). Single source of truth for
every limit check (workplace cap, monthly appointment cap, chat, doctor-list
visibility) is `apps/subscriptions/entitlements.py` — queried by
`DoctorListView`, `SlotListView`, `BookingSerializer`,
`assistant.service.search_doctors`, `WorkplaceListCreateView`,
`ThreadListCreateView`, `DoctorStatsView`. There is deliberately no
`IsSubscribed` permission class — every enforcement point is a count/feature
check against this module, not a blanket gate (an `expired` doctor's
`PLAN_LIMITS['none']` already zeroes out workplace count, etc.). Billing is
manual/monthly, not auto-renew — Payriff has no confirmed recurring-charge
API. Prescriptions are **never** gated by subscription status, on any
plan/expired state — a deliberate clinical-safety call, not an oversight.

## Payments

`apps/payments/providers/` — `payriff` (real, `payriff.com`, API v3,
needs `PAYRIFF_SECRET_KEY` or the endpoints answer 503,
booking still works fine either way) or `mock` (same-shape fake checkout,
marks paid on submit, local/dev only — never set in production). Payment
amount is always server-computed, never trusted from the client. The webhook
never trusts its own body — always re-verifies via `check_status()`. Payriff
callbacks are not signed; don't invent a scheme. `recheck_pending_payments`
(beat) covers lost callbacks.
Booking payment races are guarded with `transaction.atomic()` +
`select_for_update()` on the appointment row.

## Testing/security posture — mostly already audited, don't re-discover the same things

This backend has been through several full adversarial security passes
(2026-07-23 `/grill-me`, 2026-07-26 hardening, 2026-07-26 pre-launch sweep).
Things confirmed *already correct*, so don't waste time re-verifying from
scratch: IDOR checks across appointments/doctors/users/notifications, no
mass-assignment on any serializer, Google/Apple token verification
(signature+audience+issuer), Payriff amount/webhook handling above,
`django-cors-headers` scoped correctly. Deliberately deferred, not
forgotten: `Payment.provider_order_id` has no DB-level uniqueness constraint
(theoretical risk, needs a real migration to fix cleanly, not a one-liner).

`SMS_PROVIDER=onesms` (`apps/notifications/sms.py::OneSmsProvider`, for
1sms.az) is flagged **⚠️ UNVERIFIED** in its own docstring — its request
field names are a best guess pending confirmation from 1sms.az support.
This is also why the 2 known-failing SMS tests exist — don't "fix" them by
guessing at the real API shape; that needs the provider's actual docs.

## Env vars

`.env.example` is extensively self-documented — read it before asking what a
setting does, most have a comment explaining the why, not just the what.
Notable ones: `TIME_ZONE`, `SMS_PROVIDER`/`SMS_API_URL`/`SMS_API_KEY` (phone
login literally doesn't work for real users without this — currently the
biggest launch blocker), `PAYMENT_PROVIDER`, `CLOUDINARY_*`,
`FIREBASE_CREDENTIALS_JSON`, `ASSISTANT_ENCRYPTION_KEY` (Fernet — AI
assistant answers 503 without it), `REDIS_PASSWORD`/`DB_PASSWORD` (no
fallback by design — a forgotten value fails loud, not silently weak).

## Deployment

Hostinger VPS (not Hetzner — Hetzner rejected the card; not the original
`.az` registrar either, DNS is delegated to Vercel's nameservers, which also
hosts `medalize_web`). `docker compose` brings up `db`/`redis`/`web`/`nginx`/
`worker`/`beat`. Real Let's Encrypt cert via `certbot certonly --standalone`
on the host directly (not containerized) — nginx's `certs/` are symlinks
into `/etc/letsencrypt/live/...`, so nginx's container **must** bind-mount
`/etc/letsencrypt:/etc/letsencrypt:ro` too, or the symlinks resolve to
nothing inside the container and nginx crash-loops (a real bug hit and fixed
on first deploy, `bae1853`). Firebase Admin key is bind-mounted, not baked
into the image (`secrets/firebase-adminsdk.json`, gitignored). Seed data
(`manage.py seed_data --clear`, safe — only touches non-superuser rows) is
currently on the server for App Review demo purposes — **must be cleared
before real user registration opens.**
