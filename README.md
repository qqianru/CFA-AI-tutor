# cfa-panel-review — Render deployment

Web-hosted version of `dataset/build/26d_serve_review.py` so Bob and Hongfei
can triage the Phase 26 flag queue from anywhere without your laptop running.

## Design

| Concern | Choice |
|---|---|
| Hosting | Render Web Service (Starter, paid tier) |
| Code | This folder, pushed to a **private** GitHub repo |
| Data | NOT in git — uploaded to Render persistent disk via `seed_render.py` |
| Persistence | 1 GB Render persistent disk mounted at `/var/data` |
| Auth | HTTP Basic. Username = reviewer's name (logged on each decision). Password = shared `REVIEW_PASSWORD` env var |
| Admin upload | Separate `ADMIN_PASSWORD` gates `/admin/seed` so only Cheryl can reseed |

Decisions are written atomically to `/var/data/decisions/review_decisions.json`
and persist across deploys / restarts.

## One-time setup

1. **Make a private GitHub repo** (call it `cfa-panel-review`) and push *only this
   folder*:

   ```powershell
   cd C:\CFA_KG\CFA_CDM\deploy
   git init
   git add .
   git commit -m "Initial: Flask review server for Render"
   gh repo create cfa-panel-review --private --source=. --remote=origin --push
   ```

   (Or do it via the GitHub web UI if you'd rather.)

2. **Create the Render service** from the repo:
   - Render dashboard → New → Web Service → connect the `cfa-panel-review` repo.
   - Render reads `render.yaml`; just confirm.
   - In Environment, set:
     - `REVIEW_PASSWORD` — the shared password you'll give Bob & Hongfei
     - `ADMIN_PASSWORD` — a different password only you keep, used by `seed_render.py`
   - Deploy. First boot will take ~2 min.

3. **Seed the dataset** (one time, then re-run whenever the dataset changes):

   ```powershell
   cd C:\CFA_KG\CFA_CDM\deploy
   pip install requests
   python seed_render.py --url https://cfa-panel-review.onrender.com
   ```

   Enter `ADMIN_PASSWORD` when prompted. The script zips ~3 MB of JSON and
   POSTs it to `/admin/seed`, which extracts onto `/var/data/dataset/`.

4. **Visit the site**: `https://cfa-panel-review.onrender.com`
   Username = your name; password = `REVIEW_PASSWORD`.

## Sharing with Bob & Hongfei

Send them three things:
- URL: `https://cfa-panel-review.onrender.com`
- Username: their first name (gets logged on decisions for the audit trail)
- Password: the `REVIEW_PASSWORD` value

## Downloading their decisions

The decisions file is on the Render disk; pull it via Render's Shell tab:

```
cat /var/data/decisions/review_decisions.json
```

Or expose it through an authed download endpoint later if needed.

## Local development

`python app.py` from this directory with no env vars points at the local
`C:/CFA_KG/CFA_CDM/dataset` and disables auth — same UX as the original
`26d_serve_review.py`.

To test the Render config locally:

```powershell
$env:DATA_DIR = "C:\CFA_KG\CFA_CDM\dataset"
$env:DECISIONS_DIR = "$PWD\decisions"
$env:REVIEW_PASSWORD = "test"
$env:ADMIN_PASSWORD  = "admintest"
python app.py
```

## IP discipline

The licensed Schweser/CFAI item stems live only on the Render persistent disk,
never in the GitHub repo (see `.gitignore`). The site is behind HTTP Basic Auth.
Don't share the password publicly and don't link the site from any public page.

## Files

```
deploy/
├── app.py            Flask server (env-aware fork of 26d_serve_review.py)
├── requirements.txt  Flask + gunicorn
├── render.yaml       Render IaC (web service + 1 GB disk)
├── seed_render.py    Local helper: zip dataset/ → POST to /admin/seed
├── .gitignore        Excludes data files from the repo
└── README.md         this file
```
