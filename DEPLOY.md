# مشغّل بايثون — deploy notes

State at 18:10, Dec 22.

## What exists

- Bot: **@PyRunnerWakil_bot** (token in the vault under «مشغّل بايثون — توكن بوت تيليجرام», also in the Railway service `pyrunner` env). Not hosted anywhere yet; it only polls while a process runs.
- Code in this folder: `pyrunner.py` (bot + runner), `webui.py` (terminal UI), `Dockerfile`, `test_local.py` (16 checks), `test_web.py` (15 checks). Both suites green.
- GitHub repo created, empty and private: https://github.com/rayah2rr-lang/pyrunner
- Render account created (Google OAuth, rayah2rr@gmail.com), no card, sitting on Create-a-Service.

## Next steps, in order

1. Push the four files to the repo. The PAT page at github.com/settings/tokens/new needs the note filled, the `repo` scope checked, and the "Generate token" button at the very bottom (its ref does not appear in the accessibility tree; click by screenshot coordinates instead). Then:
   `git init && git add . && git commit -m init && git push https://<user>:<token>@github.com/rayah2rr-lang/pyrunner.git HEAD:main`
2. Render → New → Web Service → from the repo. Private repo needs the GitHub App installed on rayah2rr-lang; making the repo public avoids that step and the code holds no secrets.
   - Runtime: Docker (the Dockerfile is ready; python:3.11-slim + tini + bubblewrap).
   - Instance: Free.
   - Health check path: `/health` (the app serves it on `$PORT`).
   - Env: `PYRUN_BOT_TOKEN`, `PYRUN_OWNER_ID=7508297684`, `PYRUN_PUBLIC=0`, `PYRUN_WEB_PORT=$PORT`, `PYRUN_WEB_URL=<render url>`, `OPENROUTER_API_KEY`, `CF_ACCOUNT_ID`, `CF_API_TOKEN`, `GEMINI_API_KEY`, `PYRUN_OPENROUTER_MODEL=openrouter/free`, `PYRUN_LLM_ORDER=openrouter,cloudflare,huggingface,gemini,groq,pollinations`.
3. Keep-awake: Cloudflare Worker with a cron trigger `*/5 * * * *` doing `fetch('<render url>/health')`. Free plan, no card.
4. Proof: message the bot right after deploy, then again after 15+ idle minutes.
5. Known limitation to state in the bot's own reply the first time it happens: Render's disk is ephemeral, so on restart the Telegram offset, the hourly quota counters and the uploaded files reset. Move them to D1/KV next.

## Free limits to confirm on the live service

- Render free web service: 750 instance-hours/month, sleeps after ~15 min without traffic, ephemeral disk, no card.
- Cloudflare Workers free: 100k requests/day, cron triggers included, no card.

## Costs so far

Nothing. No card entered anywhere. Railway Hobby ($5/mo) is the only paid option that was ruled out.
