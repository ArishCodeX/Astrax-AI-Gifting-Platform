# Astrax frontend

React + Vite + TypeScript app for the Astrax gifting platform, in the "packing table" design.
It talks only to the existing FastAPI backend (`../`), which is unchanged.

## Run it

```bash
# 1. backend (from astrax/)
python main.py --provider mock          # http://127.0.0.1:8000

# 2. frontend (from astrax/frontend/)
npm install
npm run dev                             # http://127.0.0.1:5173
```

The API has no CORS, so the browser must reach it on the same origin. Vite proxies `/v1` and `/health` to
`ASTRAX_API` (default `http://127.0.0.1:8000`). In production, build with `npm run build` and serve `dist/`
behind a reverse proxy that also forwards `/v1` (see `nginx.conf`).

## Tests

End-to-end tests drive a real browser against the real backend (mock LLM), at 1440 px and 390 px.

```bash
npx playwright install chromium         # or set CHROME_PATH to an installed Chrome
ASTRAX_ADMIN_PASSWORD=<EDGE_SI_ADMIN_PASSWORD> npm run test:e2e
```

The admin tests log in as `admin` and create a second admin to exercise the four-eyes rule.

```bash
npm run check        # ESLint (incl. jsx-a11y), TypeScript, unit tests (Vitest)
npm test             # unit tests only: the shipping/GST estimate is checked against values from the backend's own code
ASTRAX_BROWSERS=all npm run test:e2e        # adds Firefox, WebKit and iPhone (npx playwright install firefox webkit)
ASTRAX_WEB_URL=http://localhost:8080 npm run test:e2e   # test a running build, e.g. the Docker image
```

`e2e/a11y.spec.ts` runs an axe-core WCAG 2.1 AA audit over every buyer and admin screen.

## Docker

```bash
docker build -t astrax-frontend .
docker run -p 8080:80 -e API_UPSTREAM=http://host.docker.internal:8000 astrax-frontend
# or alongside the backend stack, without editing its compose file (from astrax/):
docker compose -f docker-compose.yml -f frontend/docker-compose.frontend.yml up -d --build
```

nginx serves the build and proxies `/v1` and `/health` to `API_UPSTREAM` on the same origin (the API has no CORS).

## CI

`ci/frontend.yml` runs lint, types, unit tests, build, the Playwright suite in Chrome, Firefox and WebKit against
the real API in mock mode, and the Docker build. It only runs when `frontend/**` changes. To turn it on, copy it to
`.github/workflows/frontend.yml` at the repository root (it isn't there already because the backend side of the
repo, including `.github/`, is frozen for frontend work).

## Layout

```
src/
  api/          client (errors, 401 handling), endpoint wrappers, response types, admin endpoints
  auth/         session storage (tab-scoped, expires with the JWT) and AuthContext
  components/   primitives (Button, fields, Chip, Stamp, Toast, Empty, Error), CategoryIcon, AppShell
  features/composer/   the packing table: HamperBox, PackingSlip, ItemDrawer, Versions, Concierge, NoteCard, TeamPanel, Steps
  lib/          formatting (₹ Indian grouping), domain rules, shipping/GST estimate, hooks
  pages/        auth, dashboard, brief, request (composer), review + receipt, impact report, admin/* (queue, ticket, ledger, people, system)
  styles/       design tokens and base styles
e2e/            Playwright specs
```

## Things that are deliberate

- **Shipping and GST are estimates** (`src/lib/estimate.ts`), using the backend's own sample rates copied from
  `edge_si/fusion/tools.py`, because no endpoint returns them for a proposal. Keep the two in sync, or replace the
  module when a quote endpoint exists.
- **Wrong-headcount guard.** The backend can price a hamper for 1 person instead of the headcount (non-Diwali
  occasions). The composer flags it, offers a one-click fix through "ask for changes", and approval is blocked until
  `proposal.quantity === recipients_count`.
- **No-hamper recovery.** If the first AI answer has no hamper (`curating`, no proposal), the page offers "Pack the hamper".
- **Note card** is saved in `localStorage` only; the API has no field for it.
- **Live updates are polling.** The API has no push channel. The request page polls every 20 s while it is waiting
  on the AI or the team (and watches the team ticket, because a team answer doesn't change the request), and the
  admin queue polls every 20 s. Polling pauses in hidden tabs. `localStorage['astrax.pollMs']` overrides the interval.
- **Impact report** (`/requests/:id/impact`) only uses the proposal's own per-product plastic and CO₂ figures,
  multiplied out, and says so on the page.
- **Receipt** is shown from the approve response and kept for the tab; the receipt endpoint is admin-only.
