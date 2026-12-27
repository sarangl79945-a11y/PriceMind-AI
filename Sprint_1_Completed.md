# Sprint 1 – Render Deployment of PriceMind AI

**Goal**
- Host the existing PriceMind AI Flask application on Render without changing any Amazon‑search logic.
- Provide a clear, beginner‑friendly deployment guide and all necessary configuration files.

---
## Scope of Work
| Area | What was required |
|------|-------------------|
| Deployment configuration | `Procfile`, `render.yaml`, updated `requirements.txt`, updated `app.py`.
| Documentation | `README_Render.md` – step‑by‑step instructions, env‑var list, verification steps.
| Version‑control readiness | Ensure sensitive files (`.env`) stay ignored.
| Verification | Local tests (app runs on `$PORT`, gunicorn present) and a checklist for Render.

---
## Completed Items (Delivered)
1. **Procfile** – tells Render to start the service with `gunicorn app:app`.
2. **render.yaml** – full Render service definition, including required environment variables.
3. **requirements.txt** – added `gunicorn==22.0.0`.
4. **app.py** – modified the `__main__` block to use `0.0.0.0` and the `$PORT` variable; optional debug via `FLASK_DEBUG`.
5. **README_Render.md** – a beginner‑friendly guide covering:
   - Prerequisites
   - Repository layout
   - Deploying via Git or manual upload
   - Setting environment variables in Render
   - Build & start sequence
   - Verification and future migration notes
6. **.gitignore** – already excludes `.env` to keep secrets out of the repository.
7. **Artifact list** – the files above are ready to be committed.

---
## Files to Commit (Git commands)
```bash
cd C:/PriceMind_AI
git add Procfile render.yaml requirements.txt app.py README_Render.md
git commit -m "Sprint 1: Add Render deployment files (Procfile, render.yaml, gunicorn, app run fix, README)"
git push origin <branch-name>
```
*(Replace `<branch-name>` with your working branch, e.g., `main` or `deploy`.)*

---
## Verification Checklist
- [ ] `Procfile` present at repo root.
- [ ] `render.yaml` contains all env‑var placeholders.
- [ ] `requirements.txt` lists `gunicorn`.
- [ ] `app.py` runs on the port from `os.getenv("PORT")`.
- [ ] `README_Render.md` opens correctly and lists all required env‑vars.
- [ ] `.gitignore` still contains `.env`.

---
## Next Steps (Sprint 2 Preview)
- Connect the repository to Render and create the web service.
- Populate the environment variables in the Render dashboard.
- Deploy and perform a live‑site sanity check (search works, data loads).
- If future features are desired (dynamic Amazon search, caching, etc.), plan those for Sprint 2.

---
**All deliverables are now in the repository and ready for you to push.**
