# InsureCo: Insurance Management Platform

[![CI](https://github.com/HSEshan/Insurance-Company-Platform/actions/workflows/ci.yml/badge.svg)](https://github.com/HSEshan/Insurance-Company-Platform/actions/workflows/ci.yml)

The back office of a made-up insurer, from first quote to paid claim. Agents price and sell
policies, managers approve them, customers file claims, adjusters decide them, and every role
sees only what it should.

**[Try the live demo](https://insurance.eshanhs.dev/)**: one click signs you in as a customer, agent, adjuster or manager.

[![Landing page with an itemized quote](.github/images/landing.png)](https://insurance.eshanhs.dev/)

This is a portfolio project. No insurance is sold and no money moves.

## What it does

| Area | In the app |
|---|---|
| **Quotes** | Auto, home and life. Every price lists its base premium and each factor applied; bad risks are declined with a reason |
| **Policies** | Review, bind, endorse, cancel and reinstate, each with a payment schedule and a declaration page as PDF |
| **Claims** | File, assign, investigate, ask for information, approve or reject, dispute, pay out, close. New claims get a fraud score that only staff can see |
| **Billing** | Installments, recorded and voided payments, receipts, overdue notices, and lapse after 30 unpaid days |
| **Reports and audit** | Manager dashboards, CSV exports, and an audit log with the full before and after of a change |
| **Staff** | Invite, change roles, and deactivate, with open work handed over to someone else |
| **Accounts** | Sign-up, password reset, email and phone verification, two-factor sign-in with recovery codes |
| **Chat** | A scripted FAQ assistant with a simulated handoff to a person. No AI model behind it |

![Claims in every stage, as a manager sees them](.github/images/claims.png)

## How it works

```mermaid
flowchart LR
  B[Browser<br>React SPA] --> N[Nginx]
  N --> A[FastAPI]
  A --> P[(PostgreSQL)]
  A --> R[(Redis)]
  A --> M[(MinIO files)]
  A -- tasks --> R
  S[Celery beat] -- schedule --> R
  R --> W[Celery worker]
  W --> P
  W --> M
  W --> E[Email]
  B -- presigned upload and download --> M
```

Some decisions worth a look:

- **Prices are explainable.** The [rating engine](backend/app/services/rating/engine.py) is a pure function: the same input gives the same price, with every factor named.
- **A double click counts once.** Creating a quote, payment or claim carries a key that is stored in the same transaction, so a retry returns the first result ([`idempotency.py`](backend/app/api/idempotency.py)).
- **Simultaneous requests are tested.** Payments, binding and claim decisions lock the rows they change, and tests race them against a real Postgres ([`test_concurrency_postgres.py`](backend/tests/test_concurrency_postgres.py)).
- **Emails survive a crash.** Notifications are saved with the change that caused them, and a sweep sends whatever is still unsent.
- **Files skip the API.** The browser uploads straight to storage with a short-lived signed URL; the server then checks what arrived.
- **Sign-in is guarded.** Role checks on every route, account lockout, rate limits, sessions that can be revoked, and encrypted Social Security numbers.

## Tech

| Layer | Used |
|---|---|
| API | Python 3.12, FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic |
| Data and jobs | PostgreSQL 16, Redis 7, Celery, MinIO (S3-compatible) |
| Frontend | React 19, TypeScript, Vite, Tailwind 4, TanStack Query, Zustand |
| Tests | pytest, Vitest, Playwright, Ruff, mypy, ESLint |
| Running it | Docker Compose, GitHub Actions, Nginx on a single small server |

## Run it locally

You need Docker.

```bash
docker compose up --build -d
docker compose exec backend python -m scripts.seed
```

| Service | Address |
|---|---|
| App | http://localhost:5173 |
| API docs | http://localhost:8000/api/docs |
| Mail (MailHog) | http://localhost:8025 |
| File storage (MinIO) | http://localhost:9001, `minioadmin` / `minioadmin` |

The seed creates these accounts, **for local use**. Change or remove them before you put your own copy online.

| Role | Email | Password |
|---|---|---|
| Super Admin | admin@insureco.com | Admin123! |
| Manager | manager@insureco.com | Manager123! |
| Agent | agent@insureco.com | Agent123! |
| Adjuster | adjuster@insureco.com | Adjuster123! |
| Customer | customer@insureco.com | Customer123! |

The live demo has the last four. Staff administration needs a Super Admin, so try that one locally.

<details>
<summary>Run the API and frontend without Docker</summary>

Postgres, Redis and MinIO still have to run somewhere, for example with
`docker compose up -d postgres redis minio mailhog`.

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env
alembic upgrade head
python -m scripts.seed
uvicorn app.main:app --reload
```

```bash
cd frontend
npm install
npm run dev
```

</details>

## Tests

More than 1,600: about 1,460 for the API, 180 for the frontend, and 26 in a real browser that walk
through sign-up, quoting, binding, payments and a claim from filing to closing. CI runs them on every push to `main`.

```bash
# API, from backend/
ruff check app scripts alembic tests
mypy app
pytest -q

# Frontend, from frontend/
npm run typecheck
npm run lint
npm test

# Browser, from frontend/, with the seeded stack running
npx playwright install chromium
npm run test:e2e
```

The migration and concurrency tests need a Postgres they may create databases on. Set
`TEST_POSTGRES_URL` to run them; without it they are skipped.

## Project layout

```
backend/app/        models, schemas, services (business rules), api, workers
backend/alembic/    database migrations
backend/scripts/    demo data
frontend/src/       features/ (one folder per area), shared components, stores
frontend/e2e/       browser tests
deploy/             server setup and Nginx examples
```
