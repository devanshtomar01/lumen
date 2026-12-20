# Lumen

Lumen turns a GitHub repository into a shareable project card so reviewers can understand its purpose and technical decisions without first scanning the repository.

## Demo / Screenshots

Live demo: [TODO: add deployed URL]

| Home | Editor | Project card | Dashboard |
| --- | --- | --- | --- |
| ![Home page](docs/home.png) | ![Card editor](docs/editor.png) | ![Project card](docs/Card.png) | ![Dashboard](docs/dashboard.png) |

## Key Features

- Register and sign in with Argon2-hashed passwords and signed session cookies.
- Import repository details from GitHub and select up to four images found in its README.
- Create and edit cards with a live preview, project summary, technical overview, links, and screenshots.
- Share public project cards and profiles; view summary and technical tabs.
- Track card views and demo/repository link clicks in the dashboard.

## Tech Stack

- **Languages:** Python, HTML, CSS, JavaScript
- **Backend:** FastAPI, SQLModel
- **Frontend:** Jinja2, HTMX, Tailwind CSS (CDN)
- **Databases:** SQLite for local use; PostgreSQL for hosted deployments
- **Integrations:** GitHub REST API

## Prerequisites & Installation

- Python [TODO: specify supported version]
- Git

```powershell
git clone https://github.com/devanshtomar01/lumen.git
Set-Location lumen
python -m venv .venv
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
pip install -r requirements.txt
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Put the generated value in `.env` as `SECRET_KEY`. Leave `DATABASE_URL` unset to use local SQLite. `GITHUB_TOKEN` is optional and raises the GitHub API rate limit. For HTTPS deployments, set `COOKIE_SECURE=1` and use PostgreSQL.

## Quick Start / Usage

```powershell
fastapi dev main.py
```

Open <http://127.0.0.1:8000>, create an account, import or enter a project, then save and publish its card.

## Known Limitations

- No deployment URL is configured yet.
- README import checks at most 12 image candidates; cards can display up to four. Linked images remain hosted at their original URLs.
- There is no database migration tool; `create_all` creates missing tables but does not update existing table schemas.
- Tailwind CSS is loaded from a CDN, which is not recommended for production builds.
- `SECRET_KEY` has a development fallback and `COOKIE_SECURE` defaults off; configure both appropriately before deployment.
- User uploads are limited to 30 images and are not reclaimed when a card is deleted.
- Automated tests currently cover README image parsing, not the full application.

## License

MIT — [TODO: add a LICENSE file and copyright holder/year].
