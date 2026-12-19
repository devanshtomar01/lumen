# Lumen

Lumen turns a messy GitHub repository into a clean, recruiter-ready **Proof Card**: one page that says what problem you solved, how you built it, and which tools you used. Every card lives at a short shareable URL, and every developer gets a public profile grid.

- Card page: `/u/{username}/{slug}`
- Profile grid: `/u/{username}`

## Features

- **GitHub auto-import.** Paste a public repo URL and Lumen fills in the title, tagline, primary language, homepage and star count.
- **Split-screen editor.** Inputs on the left, a live preview of the exact final card on the right (HTMX, no page reloads).
- **Recruiter quick-skim toggle.** Switch a card between a 30-second Summary and a Technical view with build decisions and the full stack.
- **Per-card analytics.** Views, demo clicks and repo clicks, plus click-through rate on the dashboard.
- **Cookie-based auth.** Argon2 password hashing and signed, HttpOnly session cookies.

## Tech stack

| Layer | Choice |
| --- | --- |
| Backend | FastAPI, httpx, uvicorn |
| Database | PostgreSQL (SQLite fallback for local testing) via SQLModel |
| Frontend | Jinja2 templates, HTMX, Tailwind CSS (Play CDN) |
| Auth | itsdangerous signed cookies, argon2-cffi |

There is no Node.js, React or npm build step.

## Run locally

```bash
git clone https://github.com/devanshtomar01/lumen.git
cd lumen
python -m venv .venv
# macOS/Linux: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # then set SECRET_KEY
fastapi dev main.py
```

Open http://127.0.0.1:8000. With `DATABASE_URL` unset, Lumen creates a local `lumen.db` SQLite file automatically.

## Configuration

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string. Leave unset to use local SQLite. |
| `SECRET_KEY` | Signs session cookies. Use a long random value in production. |
| `COOKIE_SECURE` | Set to `1` when serving over HTTPS. |
| `GITHUB_TOKEN` | Optional. Raises the GitHub API rate limit for imports. |

## Deploy

Lumen runs on any host that can start a Python web process.

- **Database:** a hosted PostgreSQL instance (for example Neon). Use the full connection string, including `?sslmode=require`, as `DATABASE_URL`.
- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Set `SECRET_KEY` and `COOKIE_SECURE=1` in the host's environment variables.

Do not rely on SQLite in production on hosts with ephemeral filesystems: the file is lost on restart or redeploy.

## Project structure

```
lumen/
├── main.py          # routes and app logic
├── database.py      # engine and sessions
├── models.py        # User, Project, ProjectEvent
├── auth.py          # password hashing, signed cookies, slugify
├── requirements.txt
├── .env.example
└── templates/       # Jinja2 pages and HTMX partials
```

## License

MIT. See `LICENSE`.
