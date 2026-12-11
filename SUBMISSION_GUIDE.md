# Astrax hackathon submission: GitHub, live URL, demo video

Everything below is free. Total time: about 45 minutes plus recording.
Folder on your laptop: `D:\arish\Downloads\astrax-full-2026-12-11\astrax`

Three small deploy files were prepared (no backend code changed):

| File | What it does |
|---|---|
| `.gitignore` | adds `.env.*`, keys, `node_modules/`, `frontend/dist/` (already had `.env`, `edge_si_data/`, `__pycache__/`) |
| `frontend/docker/nginx.conf.template` | sends the API's own hostname upstream, so the frontend can proxy to a hosted `https://` API |
| `render.yaml` | one-click Render blueprint: `astrax-api` + `astrax-web`, both on the free plan |

---

## 1. Public GitHub repo (10 min)

1. Install Git if needed: https://git-scm.com/download/win
2. On github.com: **New repository** → name `astrax` → **Public** → do NOT add a README/.gitignore → **Create**.
3. In PowerShell:

```powershell
cd D:\arish\Downloads\astrax-full-2026-12-11\astrax
git init
git add .
git status            # CHECK: no .env, no edge_si_data, no node_modules, no *.key in the list
git commit -m "Astrax: AI B2B corporate gifting platform"
git branch -M main
git remote add origin https://github.com/<your-username>/astrax.git
git push -u origin main
```

If `git status` shows `.env` or `edge_si_data`, stop and run `git rm -r --cached .env edge_si_data` before committing.

Safety check after the push: on GitHub, press `t` and search `.env` → only `.env.example` should appear.
If you ever pushed a real key by mistake, revoke it at console.groq.com and make a new one (deleting the file is not enough).

**Repo URL to submit:** `https://github.com/<your-username>/astrax`

---

## 2. Live prototype on Render free (20 min)

Why Render: free Docker web services, no card needed, deploys straight from GitHub, and it reuses your existing Dockerfiles.
Two services because the API has no CORS: the frontend's nginx serves the app and forwards `/v1` to the API on the same origin.

1. Get a free Groq key: https://console.groq.com/keys → **Create API key** (starts `gsk_`).
2. Sign up at https://render.com with **GitHub** login.
3. Dashboard → **New** → **Blueprint** → pick your `astrax` repo → Render reads `render.yaml`.
4. It asks for the secret values:
   - `OPENAI_API_KEY` → your Groq key
   - `EDGE_SI_ADMIN_PASSWORD` → a password for the judges (not your personal one)
   - `API_UPSTREAM` → type `https://astrax-api.onrender.com` for now (fix in step 6 if the name differs)
5. Click **Apply**. The API build takes ~5–8 min (OR-Tools), the frontend ~3 min.
6. Open the **astrax-api** service → copy its URL at the top. If it is not exactly `https://astrax-api.onrender.com`,
   go to **astrax-web → Environment → API_UPSTREAM**, paste the real URL (no trailing slash), **Save** (it redeploys).
7. Test: open `https://<astrax-api URL>/health` → should return OK. Then open the **astrax-web** URL, log in as `admin` with your password, build one hamper.

**Live URL to submit:** the astrax-web URL, e.g. `https://astrax-web.onrender.com`

### Free-tier facts to know
- Services sleep after 15 min idle; the first visit then takes ~1 minute to wake. Before judging, open both URLs once.
  Put this note in the submission form: *"Free hosting: first load may take up to 60 s to wake."*
- Disk is not kept between restarts: users/orders created by judges reset when the service sleeps. The admin account is recreated from `EDGE_SI_ADMIN_PASSWORD` each start.
- If Groq is slow or rate-limited, `EDGE_SI_LLM_FALLBACK_TO_MOCK=true` keeps the app answering. For an always-instant demo, set `EDGE_SI_LLM_PROVIDER=mock` on astrax-api.
- Pushing to GitHub `main` redeploys automatically.

Give judges this in the form's notes field:
```
Live: https://astrax-web.onrender.com   (first load may take ~60 s on free hosting)
Admin login: admin / <the judge password>
```

---

## 3. Demo video (2–3 min)

### Record for free
- **Loom** (easiest, gives a share link instantly; free plan allows 5-min videos): https://www.loom.com → install desktop app → Screen + Cam → record → copy link.
- **Or OBS Studio** (no limit, no watermark): https://obsproject.com → Sources: *Display Capture* + *Audio Input* → Settings → Output → Recording format MP4 → **Start Recording**.
  Upload to **YouTube → Create → Upload → Visibility: Unlisted** (anyone with the link can watch), or Google Drive → Share → *Anyone with the link: Viewer*.
- Windows built-in alternative: **Win + Alt + R** (Xbox Game Bar) records the current window.

Before recording: browser at 100% zoom, hide bookmarks bar, close notifications, use the live URL (proves it is deployed), set `EDGE_SI_LLM_PROVIDER=mock` if you do not want to wait 25 s on camera (or cut the wait in editing).

### Script and shot list (~2:30)

| Time | On screen | Say |
|---|---|---|
| 0:00–0:15 | Login page of the live URL | "This is Astrax, an AI platform that plans corporate gift hampers for B2B teams: budget, headcount, sustainability and delivery in one place." |
| 0:15–0:30 | Log in → dashboard | "HR or a procurement manager logs in and lands on their dashboard." |
| 0:30–1:05 | Brief screen: type a real brief (e.g. "Diwali gifts for 120 employees, ₹1,500 each, eco-friendly, deliver to Bangalore and Pune") | "They describe what they want in plain English. Astrax's agents read the brief, pick products from the catalogue and pack hampers that fit the budget." |
| 1:05–1:35 | Composer: the generated hamper, then open the swap drawer and swap one item | "Every item is explained, and the buyer can swap anything; the totals and impact update instantly." |
| 1:35–1:55 | Review → receipt | "Review shows the full cost per head and the order total, then a receipt." |
| 1:55–2:15 | Impact page (sustainability numbers / PDF) | "Astrax also reports the ESG impact of the order, ready to share with leadership." |
| 2:15–2:35 | Admin queue + system page | "Admins see a ticket queue and system health, including the AI's security and audit layer." |
| 2:35–2:50 | GitHub repo page | "The code is open on GitHub: a Python FastAPI backend with OR-Tools optimisation and a React frontend. Thanks for watching." |

Adjust the brief and numbers to what your app actually shows; keep each shot short and show results, not loading.

---

## Final answers for the form
- GitHub Repository URL: `https://github.com/<you>/astrax`
- Live Prototype URL: `https://astrax-web.onrender.com` (your actual URL)
- Demo Video URL: your Loom link, or the YouTube unlisted link
