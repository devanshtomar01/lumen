import html
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

import httpx
import markdown
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, delete, func, select

from auth import (
    clear_session_cookie,
    get_current_user,
    hash_password,
    require_user,
    set_session_cookie,
    slugify,
    verify_password,
)
from database import create_db_and_tables, get_session
from models import Project, ProjectEvent, User


@asynccontextmanager
async def lifespan(app: FastAPI):
    create_db_and_tables()
    yield


app = FastAPI(title="Lumen", lifespan=lifespan)
templates = Jinja2Templates(directory="templates")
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

def safe_url(value: Optional[str]) -> str:
    """Only allow http(s) URLs; anything else becomes an empty string."""
    value = (value or "").strip()
    if re.match(r"^https?://[^\s]+$", value, re.IGNORECASE):
        return value[:500]
    return ""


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
    return {
        "p": p,
        "tags": split_tags(p.tech_stack),
        "problem_html": render_md(p.problem_md),
        "decisions_html": render_md(p.decisions_md),
        "username": username,
    }


class ProjectForm:
    """Shared form-field contract. HTML input names MUST match these parameter names:
    title, slug, tagline, problem_md, decisions_md, tech_stack,
    repo_url, live_url, screenshot_url, stars_count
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
        stars_count: str = Form("0"),
    ):
        self.title = title.strip()[:120]
        self.slug = slug.strip()
        self.tagline = tagline.strip()[:200]
        self.problem_md = problem_md.strip()[:2000]
        self.decisions_md = decisions_md.strip()[:6000]
        self.tech_stack = tech_stack.strip()[:400]
        self.repo_url = safe_url(repo_url)
        self.live_url = safe_url(live_url)
        self.screenshot_url = safe_url(screenshot_url)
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
            screenshot_url=self.screenshot_url or None,
            stars_count=self.stars_count,
        )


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
):
    ctx = card_context(p, user.username)
    ctx.update({"user": user, "project": project, "error": error})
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

    counts: dict[int, dict[str, int]] = {p.id: {} for p in projects}
    if projects:
        rows = session.exec(
            select(ProjectEvent.project_id, ProjectEvent.event_type, func.count())
            .where(ProjectEvent.project_id.in_([p.id for p in projects]))
            .group_by(ProjectEvent.project_id, ProjectEvent.event_type)
        ).all()
        for project_id, event_type, n in rows:
            counts[project_id][event_type] = n

    rows_ctx = []
    for p in projects:
        c = counts[p.id]
        rows_ctx.append(
            {
                "p": p,
                "tags": split_tags(p.tech_stack),
                "views": c.get("view", 0),
                "clicks": c.get("demo_click", 0) + c.get("repo_click", 0),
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
    return render_editor(request, user, project, project=project)


@app.post("/preview", response_class=HTMLResponse)
def preview(
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
):
    ctx = card_context(form.to_project(user.id), user.username)
    ctx.update({"error": None, "oob": False})
    return templates.TemplateResponse(request, "partials/preview.html", ctx)


@app.post("/projects")
def create_project(
    request: Request,
    form: ProjectForm = Depends(),
    user: User = Depends(require_user),
    session: Session = Depends(get_session),
):
    if not form.title:
        return render_editor(request, user, form.to_project(user.id),
                             error="Give your card a title before publishing.", status_code=400)

    project = form.to_project(user.id)
    project.slug = unique_slug(session, user.id, form.slug or form.title)
    project.is_published = True
    session.add(project)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return render_editor(request, user, form.to_project(user.id),
                             error="That slug is already in use. Try another.", status_code=400)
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

    if not form.title:
        transient = form.to_project(user.id)
        transient.id = project.id
        return render_editor(request, user, transient, project=project,
                             error="Give your card a title before publishing.", status_code=400)

    project.title = form.title
    project.tagline = form.tagline
    project.problem_md = form.problem_md
    project.decisions_md = form.decisions_md
    project.tech_stack = form.tech_stack
    project.repo_url = form.repo_url or None
    project.live_url = form.live_url or None
    project.screenshot_url = form.screenshot_url or None
    project.stars_count = form.stars_count
    project.is_published = True
    project.updated_at = datetime.now(timezone.utc)
    if form.slug:
        project.slug = unique_slug(session, user.id, form.slug, exclude_id=project.id)

    session.add(project)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        return render_editor(request, user, project, project=project,
                             error="That slug is already in use. Try another.", status_code=400)
    session.refresh(project)
    return RedirectResponse(f"/u/{user.username}/{project.slug}", status_code=303)


# =====================================================================
# GitHub auto-import
# =====================================================================

async def fetch_repo(owner: str, repo: str) -> tuple[Optional[dict], Optional[str]]:
    headers = {
        "User-Agent": "Lumen-ProofCard/1.0 (+https://github.com)",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0), follow_redirects=True) as client:
            r = await client.get(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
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

    raw_url = (form.repo_url or "").strip()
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
            oob = True

    ctx = card_context(p, user.username)
    ctx.update({"error": error, "oob": oob})
    return templates.TemplateResponse(request, "partials/preview.html", ctx)


# =====================================================================
# Click tracking
# =====================================================================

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

    ctx = card_context(project, author.username)
    ctx.update(
        {
            "user": viewer,
            "author": author,
            "mode": "summary",
            "view_count": count_events(session, project.id, "view"),
            "share_url": str(request.url).split("?")[0],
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
