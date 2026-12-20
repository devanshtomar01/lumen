import base64
import html
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
import markdown
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, func, select
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from auth import (
    clear_session_cookie,
    get_current_user,
    hash_password,
    require_user,
    set_session_cookie,
    slugify,
    verify_password,
)
from database import create_db_and_tables, describe_database, get_session
from models import Project, ProjectEvent, ProjectScreenshot, UploadedImage, User


logger = logging.getLogger("lumen")
BASE_DIR = Path(__file__).resolve().parent


def init_db() -> None:
    """Create tables if they do not exist yet. Safe to run many times."""
    print(f"[lumen] database: {describe_database()}", flush=True)
    try:
        create_db_and_tables()
    except Exception:  # never crash the import; log it instead
        logger.exception("Could not create database tables")


# Runs on every cold start, so it also works on serverless hosts (Vercel).
init_db()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Lumen", lifespan=lifespan)
# Hosts like Vercel and Render sit behind a proxy; trust X-Forwarded-Proto so
# generated share links use https instead of http.
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["APP_NAME"] = "Lumen"
templates.env.globals["YEAR"] = datetime.now(timezone.utc).year

EVENT_TYPES = {"view", "demo_click", "repo_click"}

GITHUB_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/?#].*)?$",
    re.IGNORECASE,
)


# =====================================================================
# Helpers
# =====================================================================

DOMAIN_LIKE_RE = re.compile(r"^(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}(?:[:/?#]|$)")


def safe_url(value: Optional[str]) -> str:
    """Only allow http(s) URLs; anything else becomes an empty string.
    A bare domain such as "github.com/me/app" is upgraded to https://."""
    value = (value or "").strip()
    if value and "://" not in value and DOMAIN_LIKE_RE.match(value):
        value = "https://" + value
    if re.match(r"^https?://[^\s]+$", value, re.IGNORECASE):
        return value[:500]
    return ""


IMAGE_MAX_BYTES = 2 * 1024 * 1024
MAX_IMAGES_PER_USER = 30
IMG_PATH_RE = re.compile(r"^/img/\d{1,12}$")
GITHUB_BLOB_RE = re.compile(
    r"^https?://github\.com/([^/\s]+)/([^/\s]+)/blob/([^\s?#]+)(?:\?[^\s#]*)?$", re.IGNORECASE
)
BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)\s*$")


def safe_image_url(value: Optional[str]) -> str:
    """An uploaded image (/img/123) or an http(s) link. GitHub 'blob' page links
    are converted to the raw image link so they actually display."""
    value = (value or "").strip()
    if IMG_PATH_RE.match(value):
        return value
    url = safe_url(value)
    match = GITHUB_BLOB_RE.match(url)
    if match:
        url = f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}/{match.group(3)}"
    return url


def sniff_image(data: bytes) -> Optional[str]:
    """Identify the real image type from the file's first bytes (never trust the name)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decision_items(md: Optional[str]) -> list[str]:
    items = []
    for line in (md or "").splitlines():
        m = BULLET_RE.match(line)
        if m:
            items.append(m.group(1))
    return items


def render_md(text: Optional[str]) -> Markup:
    """Markdown -> safe HTML. Raw HTML in the source is escaped first."""
    text = (text or "").strip()
    if not text:
        return Markup("")
    escaped = html.escape(text, quote=False)
    return Markup(markdown.markdown(escaped, extensions=["sane_lists", "nl2br"]))


def split_tags(tech_stack: Optional[str]) -> list[str]:
    seen, tags = set(), []
    for raw in (tech_stack or "").split(","):
        tag = raw.strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            tags.append(tag[:32])
    return tags[:14]


def parse_int(value: str, default: int = 0) -> int:
    try:
        return max(0, int(str(value).strip()))
    except (ValueError, TypeError):
        return default


def card_context(p: Project, username: str = "") -> dict:
    """Everything preview.html / card_tab.html / card.html need to render a card."""
    items = decision_items(p.decisions_md)
    if items:
        highlights = render_md("\n".join("- " + i for i in items[:3]))
    else:
        first_paragraph = (p.decisions_md or "").strip().split("\n\n")[0][:320]
        highlights = render_md(first_paragraph)
    return {
        "p": p,
        "tags": split_tags(p.tech_stack),
        "problem_html": render_md(p.problem_md),
        "decisions_html": render_md(p.decisions_md),
        "highlights_html": highlights,
        "decision_count": len(items),
        "username": username,
        "screenshots": (
            [{"url": p.screenshot_url, "alt": f"{p.title} screenshot"}]
            if p.screenshot_url else []
        ),
    }


def screenshot_urls(form: "ProjectForm") -> list[str]:
    urls = list(form.screenshot_urls)
    if form.screenshot_url and form.screenshot_url not in urls:
        urls.insert(0, form.screenshot_url)
    return urls


def screenshot_candidates(urls: list[str], selected: bool = False) -> list[dict]:
    return [
        {"url": url, "alt": f"Project screenshot {index}", "selected": selected}
        for index, url in enumerate(urls, 1)
    ]


def form_readme_screenshots(form: "ProjectForm") -> list[dict[str, str]]:
    selected = set(form.screenshot_urls)
    options = []
    seen: set[str] = set()
    for index, raw_url in enumerate(form.readme_option_urls):
        url = safe_image_url(raw_url)
        if not url or url in seen:
            continue
        seen.add(url)
        alt = form.readme_option_alts[index] if index < len(form.readme_option_alts) else ""
        options.append({"url": url, "alt": alt[:200] or f"README image {len(options) + 1}",
                        "selected": url in selected})
    return options


def project_screenshots(session: Session, project: Project) -> list[dict[str, str]]:
    screenshots = []
    if project.screenshot_url:
        screenshots.append({"url": project.screenshot_url, "alt": f"{project.title} screenshot"})
    extra = session.exec(
        select(ProjectScreenshot)
        .where(ProjectScreenshot.project_id == project.id)
        .order_by(ProjectScreenshot.position)
    ).all()
    screenshots.extend({"url": image.image_url, "alt": image.alt_text} for image in extra)
    return screenshots


def persist_project_screenshots(session: Session, project: Project, urls: list[str]) -> None:
    project.screenshot_url = urls[0] if urls else None
    session.flush()
    session.exec(delete(ProjectScreenshot).where(ProjectScreenshot.project_id == project.id))
    for position, url in enumerate(urls[1:4], start=1):
        session.add(
            ProjectScreenshot(
                project_id=project.id,
                image_url=url,
                alt_text=f"{project.title} screenshot {position + 1}",
                position=position,
            )
        )


class ProjectForm:
    """Shared form-field contract. HTML input names MUST match these parameter names:
    title, slug, tagline, problem_md, decisions_md, tech_stack,
    repo_url, live_url, screenshot_url, screenshot_urls, stars_count
    """

    def __init__(
        self,
        title: str = Form(""),
        slug: str = Form(""),
        tagline: str = Form(""),
        problem_md: str = Form(""),
        decisions_md: str = Form(""),
        tech_stack: str = Form(""),
        repo_url: str = Form(""),
        live_url: str = Form(""),
        screenshot_url: str = Form(""),
        screenshot_urls: list[str] = Form([]),
        readme_option_urls: list[str] = Form([]),
        readme_option_alts: list[str] = Form([]),
        stars_count: str = Form("0"),
    ):
        self.title = title.strip()[:120]
        self.slug = slug.strip()
        self.tagline = tagline.strip()[:200]
        self.problem_md = problem_md.strip()[:2000]
        self.decisions_md = decisions_md.strip()[:6000]
        self.tech_stack = tech_stack.strip()[:400]
        self.repo_url_raw = repo_url.strip()
        self.repo_url = safe_url(repo_url)
        self.live_url = safe_url(live_url)
        self.screenshot_url = safe_image_url(screenshot_url)
        self.screenshot_urls = []
        for url in screenshot_urls:
            safe_url_value = safe_image_url(url)
            if safe_url_value and safe_url_value not in self.screenshot_urls:
                self.screenshot_urls.append(safe_url_value)
        self.readme_option_urls = readme_option_urls
        self.readme_option_alts = readme_option_alts
        self.stars_count = parse_int(stars_count)

    def to_project(self, user_id: int = 0) -> Project:
        """Transient (unsaved) Project used for previews and error re-renders."""
        return Project(
            user_id=user_id,
            slug=slugify(self.slug or self.title, 80),
            title=self.title,
            tagline=self.tagline,
            problem_md=self.problem_md,
            decisions_md=self.decisions_md,
            tech_stack=self.tech_stack,
            repo_url=self.repo_url or None,
            live_url=self.live_url or None,
            screenshot_url=self.screenshot_url or (self.screenshot_urls[0] if self.screenshot_urls else None),
            stars_count=self.stars_count,
        )


def project_form_error(form: ProjectForm) -> Optional[str]:
    if not form.title:
        return "Give your card a title before publishing."
    if not form.problem_md:
        return "Add a short project summary so visitors understand what it solves."
    if not form.decisions_md:
        return "Add a technical overview of the architecture and key decisions."
    return None


def unique_slug(session: Session, user_id: int, base: str, exclude_id: Optional[int] = None) -> str:
    base = slugify(base, 70) or "project"
    candidate, n = base, 2
    while True:
        stmt = select(Project).where(Project.user_id == user_id, Project.slug == candidate)
        existing = session.exec(stmt).first()
        if existing is None or existing.id == exclude_id:
            return candidate
        candidate = f"{base}-{n}"
        n += 1


def get_owned_project(session: Session, user: User, project_id: int) -> Project:
    project = session.get(Project, project_id)
    if project is None or project.user_id != user.id:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


def get_public_project(
    session: Session, username: str, slug: str, viewer: Optional[User]
) -> tuple[User, Project]:
    author = session.exec(select(User).where(User.username == username.lower())).first()
    if author is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    project = session.exec(
        select(Project).where(Project.user_id == author.id, Project.slug == slug)
    ).first()
    if project is None:
        raise HTTPException(status_code=404, detail="Card not found")
    if not project.is_published and not (viewer and viewer.id == author.id):
        raise HTTPException(status_code=404, detail="Card not found")
    return author, project


def count_events(session: Session, project_id: int, event_type: str) -> int:
    return session.exec(
        select(func.count())
        .select_from(ProjectEvent)
        .where(ProjectEvent.project_id == project_id, ProjectEvent.event_type == event_type)
    ).one()


def log_event(session: Session, project_id: int, event_type: str) -> None:
    session.add(ProjectEvent(project_id=project_id, event_type=event_type))
    session.commit()


def sample_project() -> Project:
    return Project(
        id=0,
        user_id=0,
        slug="queuekit",
        title="Queuekit",
        tagline="A durable background job queue for FastAPI, backed by Postgres.",
        problem_md=(
            "Small teams need retries and scheduled jobs but can't justify running Redis and a "
            "separate worker fleet. Queuekit gives them reliable background work using the "
            "database they already operate."
        ),
        decisions_md=(
            "- **Postgres `SKIP LOCKED`** over Redis: one fewer moving part, transactional enqueue.\n"
            "- **At-least-once delivery** with idempotency keys instead of chasing exactly-once.\n"
            "- **Polling with jittered backoff** rather than LISTEN/NOTIFY, for predictable load.\n"
            "- **Typed task payloads** via Pydantic so bad jobs fail at enqueue, not at 3 a.m."
        ),
        tech_stack="Python, FastAPI, PostgreSQL, SQLModel, Docker",
        repo_url="https://github.com/example/queuekit",
        live_url="https://queuekit.example.com",
        stars_count=412,
    )


def render_editor(
    request: Request,
    user: User,
    p: Project,
    project: Optional[Project] = None,
    error: Optional[str] = None,
    status_code: int = 200,
    screenshots: Optional[list[dict[str, str]]] = None,
    readme_screenshots: Optional[list[dict[str, str]]] = None,
):
    ctx = card_context(p, user.username)
    ctx.update({
        "user": user,
        "project": project,
        "error": error,
        "screenshots": screenshots if screenshots is not None else ctx["screenshots"],
        "readme_screenshots": readme_screenshots or [],
        "managed_screenshots": bool(readme_screenshots),
    })
    return templates.TemplateResponse(request, "editor.html", ctx, status_code=status_code)


def render_auth(
    request: Request,
    mode: str,
    error: Optional[str] = None,
    form: Optional[dict] = None,
    status_code: int = 200,
):
    return templates.TemplateResponse(
        request,
        "auth.html",
        {"user": None, "mode": mode, "error": error, "form": form or {}},
        status_code=status_code,
    )


# =====================================================================
# Landing
# =====================================================================

@app.get("/", response_class=HTMLResponse)
def index(request: Request, user: Optional[User] = Depends(get_current_user)):
    ctx = card_context(sample_project(), "example")
    ctx.update({"user": user, "error": None})
    return templates.TemplateResponse(request, "index.html", ctx)


# =====================================================================
# Auth
# =====================================================================

@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, user: Optional[User] = Depends(get_current_user)):
    if user:
        return RedirectResponse("/dashboard", status_code=303)
    return render_auth(request, "register")


@app.post("/register", response_class=HTMLResponse)
def register(
    request: Request,
    username: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    bio: str = Form(""),
    github_url: str = Form(""),
    session: Session = Depends(get_session),
):
    handle = slugify(username, 30)
    email_clean = email.strip().lower()
    form = {"username": handle or username.strip(), "email": email_clean,
            "bio": bio.strip()[:160], "github_url": github_url.strip()}

    error = None
    if len(handle) < 3:
        error = "Username must be at least 3 letters or numbers."
    elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_clean) or len(email_clean) > 254:
        error = "Enter a valid email address."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    elif github_url.strip() and not safe_url(github_url):
        error = "GitHub URL must start with http:// or https://."
    elif session.exec(select(User).where(User.username == handle)).first():
        error = "That username is taken."
    elif session.exec(select(User).where(User.email == email_clean)).first():
        error = "An account with that email already exists."

    if error:
        return render_auth(request, "register", error, form, status_code=400)

    user = User(
        username=handle,
        email=email_clean,
        password_hash=hash_password(password),
        bio=bio.strip()[:160] or None,
        github_url=safe_url(github_url) or None,
    )
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return render_auth(request, "register", "Username or email already in use.", form, 400)
    session.refresh(user)

    response = RedirectResponse("/dashboard", status_code=303)
    set_session_cookie(response, user.id)
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user: Optional[User] = Depends(get_current_user)):
    if user:
        return RedirectResponse("/dashboard", status_code=303)
    return render_auth(request, "login")


@app.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    session: Session = Depends(get_session),
):
    email_clean = email.strip().lower()
    user = session.exec(select(User).where(User.email == email_clean)).first()
    if user is None or not verify_password(password, user.password_hash):
        return render_auth(request, "login", "Invalid email or password.",
                           {"email": email_clean}, status_code=400)
    response = RedirectResponse("/dashboard", status_code=303)
    set_session_cookie(response, user.id)
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/", status_code=303)
    clear_session_cookie(response)
    return response


# =====================================================================
# Dashboard
# =====================================================================

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    projects = session.exec(
        select(Project).where(Project.user_id == user.id).order_by(Project.updated_at.desc())
    ).all()
    ids = [p.id for p in projects]

    counts: dict[int, dict[str, int]] = {p.id: {} for p in projects}
    today = datetime.now(timezone.utc).date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    daily: dict[int, dict] = {p.id: {d: 0 for d in days} for p in projects}

    if projects:
        rows = session.exec(
            select(ProjectEvent.project_id, ProjectEvent.event_type, func.count())
            .where(ProjectEvent.project_id.in_(ids))
            .group_by(ProjectEvent.project_id, ProjectEvent.event_type)
        ).all()
        for project_id, event_type, n in rows:
            counts[project_id][event_type] = n

        since = datetime.combine(days[0], datetime.min.time(), tzinfo=timezone.utc)
        recent = session.exec(
            select(ProjectEvent.project_id, ProjectEvent.created_at).where(
                ProjectEvent.project_id.in_(ids),
                ProjectEvent.event_type == "view",
                ProjectEvent.created_at >= since,
            )
        ).all()
        for project_id, created in recent:
            if created.tzinfo is not None:
                created = created.astimezone(timezone.utc)
            if created.date() in daily[project_id]:
                daily[project_id][created.date()] += 1

    rows_ctx = []
    for p in projects:
        c = counts[p.id]
        series = [daily[p.id][d] for d in days]
        peak = max(series)
        spark = [
            {
                "n": n,
                "pct": (max(18, round(n * 100 / peak)) if n and peak else 8),
                "label": d.strftime("%a %d %b"),
            }
            for n, d in zip(series, days)
        ]
        rows_ctx.append(
            {
                "p": p,
                "tags": split_tags(p.tech_stack),
                "views": c.get("view", 0),
                "clicks": c.get("demo_click", 0) + c.get("repo_click", 0),
                "spark": spark,
                "week": sum(series),
            }
        )

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "rows": rows_ctx,
            "base_url": str(request.base_url).rstrip("/"),
            "total_views": sum(r["views"] for r in rows_ctx),
            "total_clicks": sum(r["clicks"] for r in rows_ctx),
            "week_views": sum(r["week"] for r in rows_ctx),
        },
    )


@app.delete("/projects/{project_id}", response_class=HTMLResponse)
def delete_project(
    project_id: int,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    project = get_owned_project(session, user, project_id)
    session.exec(delete(ProjectEvent).where(ProjectEvent.project_id == project.id))
    session.exec(delete(ProjectScreenshot).where(ProjectScreenshot.project_id == project.id))
    session.delete(project)
    session.commit()
    # Empty body: HTMX swaps the row (outerHTML) with nothing, removing it.
    return HTMLResponse("")


# =====================================================================
# Editor
# =====================================================================

@app.get("/editor", response_class=HTMLResponse)
def editor_new(request: Request, user: User = Depends(require_user)):
    return render_editor(request, user, Project(user_id=user.id, slug="", title=""))


@app.get("/editor/{project_id}", response_class=HTMLResponse)
def editor_edit(
    project_id: int,
    request: Request,
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    project = get_owned_project(session, user, project_id)
    screenshots = project_screenshots(session, project)
    for image in screenshots:
        image["selected"] = True
    return render_editor(
        request, user, project, project=project,
        screenshots=screenshots, readme_screenshots=screenshots,
    )


@app.post("/preview", response_class=HTMLResponse)
def preview(
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
):
    ctx = card_context(form.to_project(user.id), user.username)
    ctx["screenshots"] = screenshot_candidates(screenshot_urls(form))
    ctx.update({"error": None, "oob": False})
    return templates.TemplateResponse(request, "partials/preview.html", ctx)


@app.post("/projects")
def create_project(
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    selected_screenshots = screenshot_urls(form)
    validation_error = project_form_error(form)
    if validation_error:
        return render_editor(request, user, form.to_project(user.id),
                             error=validation_error, status_code=400,
                             screenshots=screenshot_candidates(selected_screenshots),
                             readme_screenshots=form_readme_screenshots(form)
                             or screenshot_candidates(selected_screenshots, selected=True))
    if len(selected_screenshots) > 4:
        return render_editor(
            request, user, form.to_project(user.id),
            error="Choose up to four project screenshots.", status_code=400,
            screenshots=screenshot_candidates(selected_screenshots),
            readme_screenshots=form_readme_screenshots(form)
            or screenshot_candidates(selected_screenshots, selected=True),
        )

    project = form.to_project(user.id)
    project.slug = unique_slug(session, user.id, form.slug or form.title)
    project.is_published = True
    session.add(project)
    try:
        persist_project_screenshots(session, project, selected_screenshots)
        session.commit()
    except IntegrityError:
        session.rollback()
        return render_editor(request, user, form.to_project(user.id),
                             error="That slug is already in use. Try another.", status_code=400,
                             screenshots=screenshot_candidates(selected_screenshots),
                             readme_screenshots=form_readme_screenshots(form)
                             or screenshot_candidates(selected_screenshots, selected=True))
    session.refresh(project)
    return RedirectResponse(f"/u/{user.username}/{project.slug}", status_code=303)


@app.post("/projects/{project_id}")
def update_project(
    project_id: int,
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    project = get_owned_project(session, user, project_id)
    selected_screenshots = screenshot_urls(form)

    validation_error = project_form_error(form)
    if validation_error:
        transient = form.to_project(user.id)
        transient.id = project.id
        return render_editor(request, user, transient, project=project,
                             error=validation_error, status_code=400,
                             screenshots=screenshot_candidates(selected_screenshots),
                             readme_screenshots=form_readme_screenshots(form)
                             or screenshot_candidates(selected_screenshots, selected=True))
    if len(selected_screenshots) > 4:
        return render_editor(
            request, user, form.to_project(user.id), project=project,
            error="Choose up to four project screenshots.", status_code=400,
            screenshots=screenshot_candidates(selected_screenshots),
            readme_screenshots=form_readme_screenshots(form)
            or screenshot_candidates(selected_screenshots, selected=True),
        )

    project.title = form.title
    project.tagline = form.tagline
    project.problem_md = form.problem_md
    project.decisions_md = form.decisions_md
    project.tech_stack = form.tech_stack
    project.repo_url = form.repo_url or None
    project.live_url = form.live_url or None
    project.stars_count = form.stars_count
    project.is_published = True
    project.updated_at = datetime.now(timezone.utc)
    if form.slug:
        project.slug = unique_slug(session, user.id, form.slug, exclude_id=project.id)

    session.add(project)
    try:
        persist_project_screenshots(session, project, selected_screenshots)
        session.commit()
    except IntegrityError:
        session.rollback()
        return render_editor(request, user, project, project=project,
                             error="That slug is already in use. Try another.", status_code=400,
                             screenshots=screenshot_candidates(selected_screenshots),
                             readme_screenshots=form_readme_screenshots(form)
                             or screenshot_candidates(selected_screenshots, selected=True))
    session.refresh(project)
    return RedirectResponse(f"/u/{user.username}/{project.slug}", status_code=303)


# =====================================================================
# GitHub auto-import
# =====================================================================

def github_headers() -> dict[str, str]:
    headers = {
        "User-Agent": "Lumen-ProofCard/1.0 (+https://github.com)",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class ReadmeImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.images: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "img":
            return
        attributes = dict(attrs)
        source = attributes.get("src")
        if source:
            self.images.append((source, attributes.get("alt") or ""))


README_MARKDOWN_IMAGE_RE = re.compile(
    r"!\[([^\]]*)\]\((?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\)"
)
README_IMAGE_HOSTS = {
    "github.com",
    "raw.githubusercontent.com",
    "user-images.githubusercontent.com",
    "private-user-images.githubusercontent.com",
    "objects.githubusercontent.com",
}


def readme_image_url(source: str, owner: str, repo: str, branch: str) -> Optional[str]:
    source = source.strip()
    if not source or source.startswith("data:"):
        return None
    if source.startswith("/") and not source.startswith("//"):
        source = source.lstrip("/")
    base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/"
    url = urljoin(base, source)
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in README_IMAGE_HOSTS:
        return None
    blob = re.match(
        r"^https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.*)$", url, re.IGNORECASE
    )
    if blob:
        url = f"https://raw.githubusercontent.com/{blob.group(1)}/{blob.group(2)}/{blob.group(3)}/{blob.group(4)}"
    return url if len(url) <= 500 else None


def parse_readme_images(content: str, owner: str, repo: str, branch: str) -> list[dict[str, str]]:
    found: list[tuple[str, str]] = []
    found.extend(
        (match.group(2) or match.group(3), match.group(1))
        for match in README_MARKDOWN_IMAGE_RE.finditer(content)
    )
    html_images = ReadmeImageParser()
    html_images.feed(content)
    found.extend(html_images.images)

    images: list[dict[str, str]] = []
    seen: set[str] = set()
    for source, alt in found:
        url = readme_image_url(source, owner, repo, branch)
        if url and url not in seen:
            seen.add(url)
            images.append({"url": url, "alt": (alt.strip() or "README screenshot")[:200]})
        if len(images) == 12:
            break
    return images


async def fetch_readme_screenshots(
    owner: str, repo: str, branch: str
) -> list[dict[str, str]]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
            response = await client.get(
                f"https://api.github.com/repos/{owner}/{repo}/readme",
                headers=github_headers(),
            )
    except httpx.TimeoutException:
        logger.info("Timed out while checking the README for screenshots: %s/%s", owner, repo)
        return []
    except httpx.HTTPError:
        logger.info("Could not check the README for screenshots: %s/%s", owner, repo)
        return []

    if response.status_code != 200:
        return []
    try:
        data = response.json()
        encoded_content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(encoded_content, str):
            logger.info("GitHub returned an unreadable README for %s/%s", owner, repo)
            return []
        content = base64.b64decode(encoded_content).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        logger.info("GitHub returned an unreadable README for %s/%s", owner, repo)
        return []
    return parse_readme_images(content, owner, repo, branch)


async def fetch_repo(owner: str, repo: str) -> tuple[Optional[dict], Optional[str]]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
            r = await client.get(
                f"https://api.github.com/repos/{owner}/{repo}", headers=github_headers()
            )
    except httpx.TimeoutException:
        return None, "GitHub took too long to respond. Try again in a moment."
    except httpx.HTTPError:
        return None, "Could not reach GitHub. Check your connection and try again."

    if r.status_code == 404:
        return None, "Repository not found. It may be private or the URL may be wrong."
    if r.status_code in (403, 429):
        return None, "GitHub rate limit reached. Wait a few minutes, or fill the fields manually."
    if r.status_code != 200:
        return None, f"GitHub returned an unexpected response ({r.status_code})."
    try:
        return r.json(), None
    except ValueError:
        return None, "GitHub returned an unreadable response."


@app.post("/github/fetch", response_class=HTMLResponse)
async def github_fetch(
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
):
    """Returns partials/preview.html. On success, `oob` is True so the template can
    also emit hx-swap-oob inputs that refill the left-hand form fields."""
    p = form.to_project(user.id)
    error: Optional[str] = None
    oob = False
    readme_screenshots: list[dict[str, str]] = []

    raw_url = form.repo_url_raw
    match = GITHUB_URL_RE.match(raw_url) if raw_url else None

    if not raw_url:
        error = "Paste a public GitHub repository URL to import."
    elif match is None:
        error = "That doesn't look like a GitHub repo URL. Use https://github.com/owner/repo."
    else:
        owner, repo = match.group(1), match.group(2)
        data, error = await fetch_repo(owner, repo)
        if data is not None:
            p.repo_url = data.get("html_url") or f"https://github.com/{owner}/{repo}"
            p.title = (data.get("name") or repo).strip()[:120]
            p.tagline = (data.get("description") or "").strip()[:200]
            p.stars_count = int(data.get("stargazers_count") or 0)

            homepage = safe_url(data.get("homepage"))
            if homepage:
                p.live_url = homepage

            stack: list[str] = []
            if data.get("language"):
                stack.append(data["language"])
            for topic in (data.get("topics") or [])[:5]:
                if topic and topic.lower() not in [s.lower() for s in stack]:
                    stack.append(topic)
            if stack:
                p.tech_stack = ", ".join(stack)[:400]
            branch = data.get("default_branch") or "main"
            readme_screenshots = await fetch_readme_screenshots(owner, repo, branch)
            oob = True

    ctx = card_context(p, user.username)
    ctx.update({
        "error": error,
        "oob": oob,
        "readme_screenshots": readme_screenshots,
        "screenshots": screenshot_candidates(screenshot_urls(form)),
    })
    return templates.TemplateResponse(request, "partials/preview.html", ctx)


# =====================================================================
# Click tracking
# =====================================================================

@app.post("/upload/screenshot", response_class=HTMLResponse)
async def upload_screenshot(
    request: Request,
    form: ProjectForm = Depends(),
    file: UploadFile = File(...),
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    """Stores an uploaded screenshot and returns partials/preview.html with the
    new /img/{id} link filled into the editor (oob=True refills the inputs)."""
    p = form.to_project(user.id)
    error: Optional[str] = None

    data = await file.read(IMAGE_MAX_BYTES + 1)
    mime = sniff_image(data) if data else None
    already = session.exec(
        select(func.count()).select_from(UploadedImage).where(UploadedImage.user_id == user.id)
    ).one()

    if not data:
        error = "Choose an image file to upload."
    elif len(data) > IMAGE_MAX_BYTES:
        error = "That image is larger than 2 MB. Try a smaller or compressed one."
    elif mime is None:
        error = "Use a PNG, JPG, WebP or GIF image."
    elif already >= MAX_IMAGES_PER_USER:
        error = "Upload limit reached. Paste an image link instead."
    else:
        image = UploadedImage(user_id=user.id, content_type=mime, data=data)
        session.add(image)
        session.commit()
        session.refresh(image)
        p.screenshot_url = f"/img/{image.id}"

    ctx = card_context(p, user.username)
    selected = screenshot_urls(form)
    if p.screenshot_url and p.screenshot_url not in selected:
        selected.insert(0, p.screenshot_url)
    ctx["screenshots"] = screenshot_candidates(selected[:4])
    ctx.update({
        "error": error,
        "oob": True,
        "readme_screenshots": form_readme_screenshots(form),
    })
    return templates.TemplateResponse(request, "partials/preview.html", ctx)


@app.get("/img/{image_id}")
def serve_image(image_id: int, session: Session = Depends(get_session)):
    image = session.get(UploadedImage, image_id)
    if image is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(
        content=bytes(image.data),
        media_type=image.content_type,
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/p/{project_id}/track")
def track(
    project_id: int,
    event_type: str = Query(..., alias="type"),
    session: Session = Depends(get_session),
    viewer: Optional[User] = Depends(get_current_user),
):
    project = session.get(Project, project_id)
    if project is None or (not project.is_published and not (viewer and viewer.id == project.user_id)):
        raise HTTPException(status_code=404, detail="Not found")

    if event_type == "demo_click":
        target = safe_url(project.live_url)
    elif event_type == "repo_click":
        target = safe_url(project.repo_url)
    else:
        raise HTTPException(status_code=400, detail="Invalid event type")

    if not target:
        raise HTTPException(status_code=404, detail="No link set for this card")

    log_event(session, project.id, event_type)
    return RedirectResponse(target, status_code=302)


# =====================================================================
# Public card + profile
# =====================================================================

@app.get("/u/{username}/{slug}/tab", response_class=HTMLResponse)
def card_tab(
    username: str,
    slug: str,
    request: Request,
    mode: str = Query("summary"),
    session: Session = Depends(get_session),
    viewer: Optional[User] = Depends(get_current_user),
):
    author, project = get_public_project(session, username, slug, viewer)
    mode = "tech" if mode == "tech" else "summary"
    ctx = card_context(project, author.username)
    ctx["screenshots"] = project_screenshots(session, project)
    ctx.update({"mode": mode, "author": author})
    return templates.TemplateResponse(request, "partials/card_tab.html", ctx)


@app.get("/u/{username}/{slug}", response_class=HTMLResponse)
def public_card(
    username: str,
    slug: str,
    request: Request,
    session: Session = Depends(get_session),
    viewer: Optional[User] = Depends(get_current_user),
):
    author, project = get_public_project(session, username, slug, viewer)

    # Don't inflate numbers with the owner's own visits.
    if not (viewer and viewer.id == author.id):
        log_event(session, project.id, "view")

    more = session.exec(
        select(Project)
        .where(
            Project.user_id == author.id,
            Project.is_published == True,  # noqa: E712
            Project.id != project.id,
        )
        .order_by(Project.updated_at.desc())
        .limit(3)
    ).all()
    card_total = session.exec(
        select(func.count())
        .select_from(Project)
        .where(Project.user_id == author.id, Project.is_published == True)  # noqa: E712
    ).one()

    repo_match = re.search(r"github\.com/([^/\s]+/[^/\s?#]+)", project.repo_url or "", re.IGNORECASE)

    ctx = card_context(project, author.username)
    screenshots = project_screenshots(session, project)
    share_image_url = screenshots[0]["url"] if screenshots else ""
    share_image_alt = screenshots[0]["alt"] if screenshots else ""
    if share_image_url.startswith("/"):
        share_image_url = str(request.base_url).rstrip("/") + share_image_url
    ctx["screenshots"] = screenshots
    ctx.update(
        {
            "user": viewer,
            "author": author,
            "mode": "summary",
            "view_count": count_events(session, project.id, "view"),
            "share_url": str(request.url).split("?")[0],
            "share_image_url": share_image_url,
            "share_image_alt": share_image_alt,
            "more": [{"p": x, "tags": split_tags(x.tech_stack)} for x in more],
            "card_total": card_total,
            "repo_name": repo_match.group(1) if repo_match else "",
        }
    )
    return templates.TemplateResponse(request, "card.html", ctx)


@app.get("/u/{username}", response_class=HTMLResponse)
def public_profile(
    username: str,
    request: Request,
    session: Session = Depends(get_session),
    viewer: Optional[User] = Depends(get_current_user),
):
    author = session.exec(select(User).where(User.username == username.lower())).first()
    if author is None:
        raise HTTPException(status_code=404, detail="Profile not found")

    projects = session.exec(
        select(Project)
        .where(Project.user_id == author.id, Project.is_published == True)  # noqa: E712
        .order_by(Project.updated_at.desc())
    ).all()

    return templates.TemplateResponse(
        request,
        "profile.html",
        {
            "user": viewer,
            "author": author,
            "cards": [{"p": p, "tags": split_tags(p.tech_stack)} for p in projects],
        },
    )
