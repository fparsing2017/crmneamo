import os
import re
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

import bcrypt
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from pathlib import Path
from starlette.middleware.sessions import SessionMiddleware

from app.db import get_db, init_db

BASE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE / "templates"))


def telegram_url(value) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    for prefix in ("https://t.me/", "https://telegram.me/"):
        if lower.startswith(prefix):
            return raw
    for prefix in ("http://t.me/", "http://telegram.me/", "t.me/", "telegram.me/"):
        if lower.startswith(prefix):
            return "https://" + raw[len("http://"):] if lower.startswith("http://") else "https://" + raw
    handle = raw[1:] if raw.startswith("@") else raw
    digits = "".join(ch for ch in handle if ch.isdigit())
    looks_like_phone = handle.startswith("+") or (digits and all(ch.isdigit() or ch in " -()" for ch in handle))
    if looks_like_phone and len(digits) >= 7:
        return f"https://t.me/+{digits}"
    handle = handle.strip().strip("/")
    if handle and all(ch.isalnum() or ch == "_" for ch in handle):
        return f"https://t.me/{handle}"
    return ""


def money(value) -> str:
    number = int(value or 0)
    grouped = f"{number:,}".replace(",", " ")
    return f"{grouped} ₽"


def duration(value) -> str:
    seconds = int(value or 0)
    if seconds <= 0:
        return "0 мин"
    if seconds < 60:
        return "меньше минуты"
    minutes, _rest = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} ч {minutes:02d} мин"
    if hours:
        return f"{hours} ч"
    return f"{minutes} мин"


def clock(value) -> str:
    if not value:
        return ""
    moment = datetime.fromisoformat(value)
    now = datetime.now().astimezone()
    if moment.date() == now.date():
        return moment.strftime("%H:%M")
    return moment.strftime("%d.%m %H:%M")


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def archive_days(db) -> int:
    row = db.execute("SELECT value FROM settings WHERE key = 'archive_days'").fetchone()
    if not row:
        return 7
    try:
        days = int(row["value"])
    except (TypeError, ValueError):
        return 7
    if days < 0:
        return 7
    return min(days, 3650)


def archive_predicate(cutoff):
    if cutoff:
        return (
            "(t.archived = 1 OR (t.done = 1 AND t.done_at IS NOT NULL AND t.done_at <= ?))",
            [cutoff],
        )
    return "t.archived = 1", []


def is_archived(db, task) -> bool:
    if task.get("archived"):
        return True
    cutoff = archive_cutoff(archive_days(db))
    return bool(cutoff and task.get("done") and task.get("done_at") and task["done_at"] <= cutoff)


def archive_cutoff(days: int):
    if days <= 0:
        return None
    return (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")


def next_done_at(was_done, current, becoming_done: int):
    if not becoming_done:
        return None
    if was_done and current:
        return current
    return now_iso()


def elapsed_seconds(started_at) -> int:
    if not started_at:
        return 0
    delta = datetime.now().astimezone() - datetime.fromisoformat(started_at)
    return max(0, int(delta.total_seconds()))


def attach_time(db, tasks: list[dict]) -> list[dict]:
    if not tasks:
        return tasks
    ids = [task["id"] for task in tasks]
    marks = ",".join("?" * len(ids))
    totals = {
        row["task_id"]: row["seconds"]
        for row in db.execute(
            f"""
            SELECT task_id, COALESCE(SUM(seconds), 0) AS seconds
            FROM time_entries
            WHERE task_id IN ({marks})
            GROUP BY task_id
            """,
            ids,
        )
    }
    running = {
        row["task_id"]: row["started_at"]
        for row in db.execute(
            f"""
            SELECT task_id, started_at
            FROM time_entries
            WHERE seconds IS NULL AND task_id IN ({marks})
            """,
            ids,
        )
    }
    for task in tasks:
        tracked = int(totals.get(task["id"]) or 0)
        started = running.get(task["id"])
        task["tracked_seconds"] = tracked
        task["timer_started"] = started
        task["spent_seconds"] = tracked + elapsed_seconds(started)
    return tasks


def close_open_timers(db, task_id: int | None = None) -> None:
    sql = "SELECT id, started_at FROM time_entries WHERE seconds IS NULL"
    params: list = []
    if task_id is not None:
        sql += " AND task_id = ?"
        params.append(task_id)
    rows = db.execute(sql, params).fetchall()
    stopped = now_iso()
    for row in rows:
        seconds = elapsed_seconds(row["started_at"])
        if seconds < 1:
            db.execute("DELETE FROM time_entries WHERE id = ?", (row["id"],))
            continue
        db.execute(
            "UPDATE time_entries SET stopped_at = ?, seconds = ? WHERE id = ?",
            (stopped, seconds, row["id"]),
        )


_URL = re.compile(r"(?<![\w/])((?:https?://|www\.)[^\s<]+)", re.IGNORECASE)


def linkify(value):
    raw = str(value or "")
    pieces = []
    last = 0
    for match in _URL.finditer(raw):
        pieces.append(escape(raw[last:match.start()]))
        token = match.group(1)
        trimmed = token.rstrip(".,;:!?)]}")
        tail = token[len(trimmed):]
        href = trimmed if trimmed.lower().startswith(("http://", "https://")) else "https://" + trimmed
        pieces.append(
            Markup(
                f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">{escape(trimmed)}</a>'
            )
        )
        pieces.append(escape(tail))
        last = match.end()
    pieces.append(escape(raw[last:]))
    return Markup("").join(pieces)


def link_chips(value):
    seen = []
    for match in _URL.finditer(str(value or "")):
        token = match.group(1).rstrip(".,;:!?)]}")
        if token and token not in seen:
            seen.append(token)
    chips = []
    for trimmed in seen:
        href = trimmed if trimmed.lower().startswith(("http://", "https://")) else "https://" + trimmed
        chips.append(
            Markup(
                f'<a href="{escape(href)}" target="_blank" rel="noopener noreferrer">{escape(trimmed)}</a>'
            )
        )
    return Markup("").join(chips)


def dmy(value) -> str:
    if not value:
        return ""
    parts = str(value)[:10].split("-")
    if len(parts) != 3:
        return str(value)
    return f"{parts[2]}.{parts[1]}.{parts[0]}"


templates.env.filters["money"] = money
templates.env.filters["dmy"] = dmy
templates.env.filters["duration"] = duration
templates.env.filters["clock"] = clock
templates.env.filters["tg"] = telegram_url
templates.env.filters["linkify"] = linkify
templates.env.filters["link_chips"] = link_chips


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET", "dev-only-change-me"),
    max_age=14 * 24 * 3600,
    same_site="lax",
    https_only=True,
)

_LOGIN_WINDOW = 15 * 60
_LOGIN_LIMIT = 8
_login_fails: dict[str, list[float]] = {}
_DUMMY_PASSWORD_HASH = bcrypt.hashpw(b"not-a-real-password", bcrypt.gensalt())


def client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _recent_fails(ip: str) -> list[float]:
    now = time.monotonic()
    recent = [stamp for stamp in _login_fails.get(ip, []) if now - stamp < _LOGIN_WINDOW]
    if recent:
        _login_fails[ip] = recent
    else:
        _login_fails.pop(ip, None)
    return recent


def login_blocked(ip: str) -> bool:
    return len(_recent_fails(ip)) >= _LOGIN_LIMIT


def login_fail(ip: str) -> None:
    recent = _recent_fails(ip)
    recent.append(time.monotonic())
    _login_fails[ip] = recent


def login_clear(ip: str) -> None:
    _login_fails.pop(ip, None)


def password_matches(password: str, hashed: bytes) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed)
    except ValueError:
        return False
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = os.urandom(16).hex()
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, token: str | None) -> None:
    if not token or token != request.session.get("csrf"):
        raise HTTPException(status_code=403, detail="Сессия устарела, обновите страницу")


def current_user(request: Request, db):
    uid = request.session.get("user_id")
    if not uid:
        return None
    row = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return dict(row) if row else None


def flash(request: Request, text: str) -> None:
    request.session["flash"] = text


def pop_flash(request: Request):
    return request.session.pop("flash", None)


def safe_next(value: str | None, default: str) -> str:
    if not value or not value.startswith("/") or value.startswith("//"):
        return default
    return value


def parse_amount(raw: str) -> int:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    return int(digits) if digits else 0


def parse_points(value: str | None) -> int:
    number = opt_int(value)
    if number is None or number < 0:
        return 0
    return number


def opt_int(value: str | None):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def users_list(db):
    return [dict(r) for r in db.execute("SELECT id, name, email, is_admin FROM users ORDER BY name")]


def contacts_list(db):
    return [
        dict(r)
        for r in db.execute("SELECT id, name, company, phone, telegram FROM contacts ORDER BY name")
    ]


def stages_list(db):
    return [dict(r) for r in db.execute("SELECT * FROM stages ORDER BY position, id")]


def stages_with_counts(db):
    return [
        dict(r)
        for r in db.execute(
            """
            SELECT s.*,
                   (SELECT COUNT(*) FROM deals d WHERE d.stage_id = s.id) AS deal_count
            FROM stages s
            ORDER BY s.position, s.id
            """
        )
    ]


def reindex_stages(db):
    rows = db.execute("SELECT id FROM stages ORDER BY position, id").fetchall()
    for index, row in enumerate(rows):
        db.execute("UPDATE stages SET position = ? WHERE id = ?", (index, row["id"]))


def parse_color(raw: str) -> str:
    raw = (raw or "").strip()
    if len(raw) == 7 and raw.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in raw[1:]):
        return raw.lower()
    return "#4c8bf5"


def kind_flags(kind: str):
    if kind == "success":
        return 1, 0
    if kind == "lost":
        return 0, 1
    return 0, 0


def require_user(request: Request, db):
    user = current_user(request, db)
    if not user:
        return None, RedirectResponse("/login", status_code=303)
    return user, None


def render(request: Request, db, template: str, **extra):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    return templates.TemplateResponse(
        request,
        template,
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            **extra,
        },
    )


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/login")
def login_form(request: Request, db=Depends(get_db)):
    if current_user(request, db):
        return RedirectResponse("/", status_code=303)
    has_users = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] > 0
    return templates.TemplateResponse(
        request,
        "login.html",
        {
            "csrf": csrf_token(request),
            "error": None,
            "email": "",
            "has_users": has_users,
        },
    )


@app.post("/login")
def login(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    ip = client_ip(request)
    has_users = db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] > 0
    if login_blocked(ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf": csrf_token(request),
                "error": "Слишком много попыток, подождите",
                "email": email.strip(),
                "has_users": has_users,
            },
            status_code=429,
        )
    check_csrf(request, csrf)
    row = db.execute(
        "SELECT * FROM users WHERE email = ? COLLATE NOCASE",
        (email.strip(),),
    ).fetchone()
    if row:
        ok = password_matches(password, row["password_hash"].encode())
    else:
        password_matches(password, _DUMMY_PASSWORD_HASH)
        ok = False
    if not ok:
        login_fail(ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "csrf": csrf_token(request),
                "error": "Неверная почта или пароль",
                "email": email.strip(),
                "has_users": has_users,
            },
            status_code=401,
        )
    login_clear(ip)
    request.session["user_id"] = row["id"]
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form(""), db=Depends(get_db)):
    if current_user(request, db):
        check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def board(request: Request, db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    stages = stages_list(db)
    deals = [
        dict(r)
        for r in db.execute(
            """
            SELECT d.*, c.name AS contact_name, u.name AS owner_name,
                   (SELECT COUNT(*) FROM tasks t WHERE t.deal_id = d.id AND t.done = 0) AS open_tasks
            FROM deals d
            LEFT JOIN contacts c ON c.id = d.contact_id
            LEFT JOIN users u ON u.id = d.owner_id
            ORDER BY d.position, d.id
            """
        )
    ]
    by_stage = {stage["id"]: [] for stage in stages}
    total = 0
    for deal in deals:
        by_stage.setdefault(deal["stage_id"], []).append(deal)
        total += deal["amount"]
    return templates.TemplateResponse(
        request,
        "deals.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            "stages": stages,
            "by_stage": by_stage,
            "contacts": contacts_list(db),
            "users": users_list(db),
            "total": total,
            "deal_count": len(deals),
        },
    )


@app.post("/deals")
def create_deal(
    request: Request,
    title: str = Form(""),
    amount: str = Form(""),
    stage_id: str = Form(""),
    contact_id: str = Form(""),
    owner_id: str = Form(""),
    notes: str = Form(""),
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    title = title.strip()
    stage = opt_int(stage_id)
    if not title or stage is None:
        flash(request, "Укажите название сделки и этап")
        return RedirectResponse(safe_next(next, "/"), status_code=303)
    exists = db.execute("SELECT id FROM stages WHERE id = ?", (stage,)).fetchone()
    if not exists:
        flash(request, "Такого этапа нет")
        return RedirectResponse(safe_next(next, "/"), status_code=303)
    position = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM deals WHERE stage_id = ?",
        (stage,),
    ).fetchone()["p"]
    cur = db.execute(
        """
        INSERT INTO deals (title, amount, contact_id, stage_id, owner_id, notes, position)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            title,
            parse_amount(amount),
            opt_int(contact_id),
            stage,
            opt_int(owner_id) or user["id"],
            notes.strip(),
            position,
        ),
    )
    flash(request, "Сделка создана")
    return RedirectResponse(safe_next(next, f"/deals/{cur.lastrowid}"), status_code=303)


class ReorderBody(BaseModel):
    stage_id: int
    order: list[int]


@app.post("/deals/reorder")
def reorder_deals(body: ReorderBody, request: Request, db=Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return JSONResponse({"error": "auth"}, status_code=401)
    check_csrf(request, request.headers.get("x-csrf-token"))
    stage = db.execute("SELECT id FROM stages WHERE id = ?", (body.stage_id,)).fetchone()
    if not stage:
        raise HTTPException(status_code=400, detail="Этап не найден")
    for index, deal_id in enumerate(body.order):
        db.execute(
            "UPDATE deals SET stage_id = ?, position = ? WHERE id = ?",
            (body.stage_id, index, deal_id),
        )
    return {"ok": True}


@app.get("/deals/{deal_id}")
def deal_page(deal_id: int, request: Request, db=Depends(get_db)):
    deal = db.execute(
        """
        SELECT d.*, c.name AS contact_name, c.telegram AS contact_telegram, c.phone AS contact_phone
        FROM deals d
        LEFT JOIN contacts c ON c.id = d.contact_id
        WHERE d.id = ?
        """,
        (deal_id,),
    ).fetchone()
    if not deal:
        flash(request, "Сделка не найдена")
        user, redirect = require_user(request, db)
        if redirect:
            return redirect
        return RedirectResponse("/", status_code=303)
    cutoff = archive_cutoff(archive_days(db))
    hidden, hidden_params = archive_predicate(cutoff)
    deal_sql = """
            SELECT t.*, u.name AS assignee_name
            FROM tasks t
            LEFT JOIN users u ON u.id = t.assignee_id
            WHERE t.deal_id = ?
    """
    deal_params: list = [deal_id, *hidden_params]
    deal_sql += f" AND NOT {hidden} ORDER BY t.done, t.due_at IS NULL, t.due_at, t.id"
    tasks = [
        dict(r)
        for r in db.execute(deal_sql, deal_params)
    ]
    attach_time(db, tasks)
    return render(
        request,
        db,
        "deal.html",
        deal=dict(deal),
        tasks=tasks,
        stages=stages_list(db),
        contacts=contacts_list(db),
        users=users_list(db),
    )


@app.post("/deals/{deal_id}")
def update_deal(
    deal_id: int,
    request: Request,
    title: str = Form(""),
    amount: str = Form(""),
    stage_id: str = Form(""),
    contact_id: str = Form(""),
    owner_id: str = Form(""),
    notes: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    current = db.execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchone()
    if not current:
        flash(request, "Сделка не найдена")
        return RedirectResponse("/", status_code=303)
    title = title.strip()
    stage = opt_int(stage_id)
    if not title or stage is None:
        flash(request, "Укажите название и этап")
        return RedirectResponse(f"/deals/{deal_id}", status_code=303)
    position = current["position"]
    if stage != current["stage_id"]:
        position = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM deals WHERE stage_id = ?",
            (stage,),
        ).fetchone()["p"]
    db.execute(
        """
        UPDATE deals
        SET title = ?, amount = ?, stage_id = ?, contact_id = ?, owner_id = ?, notes = ?, position = ?
        WHERE id = ?
        """,
        (
            title,
            parse_amount(amount),
            stage,
            opt_int(contact_id),
            opt_int(owner_id) or user["id"],
            notes.strip(),
            position,
            deal_id,
        ),
    )
    flash(request, "Сделка сохранена")
    return RedirectResponse(f"/deals/{deal_id}", status_code=303)


@app.post("/deals/{deal_id}/delete")
def delete_deal(deal_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    db.execute("DELETE FROM deals WHERE id = ?", (deal_id,))
    flash(request, "Сделка удалена")
    return RedirectResponse("/", status_code=303)


@app.get("/contacts")
def contacts_page(request: Request, q: str = "", db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    query = q.strip()
    if query:
        like = f"%{query}%"
        rows = db.execute(
            """
            SELECT * FROM contacts
            WHERE name LIKE ? OR phone LIKE ? OR email LIKE ? OR company LIKE ? OR telegram LIKE ?
            ORDER BY name
            LIMIT 300
            """,
            (like, like, like, like, like),
        )
    else:
        rows = db.execute("SELECT * FROM contacts ORDER BY name LIMIT 300")
    return templates.TemplateResponse(
        request,
        "contacts.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            "contacts": [dict(r) for r in rows],
            "q": query,
        },
    )


@app.post("/contacts")
def create_contact(
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    telegram: str = Form(""),
    company: str = Form(""),
    notes: str = Form(""),
    deal_id: str = Form(""),
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    name = name.strip()
    deal = opt_int(deal_id)
    fallback = f"/deals/{deal}" if deal else "/contacts"
    if not name:
        flash(request, "Укажите имя контакта")
        return RedirectResponse(safe_next(next, fallback), status_code=303)
    cur = db.execute(
        """
        INSERT INTO contacts (name, phone, email, telegram, company, notes, owner_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (name, phone.strip(), email.strip(), telegram.strip(), company.strip(), notes.strip(), user["id"]),
    )
    if deal and db.execute("SELECT id FROM deals WHERE id = ?", (deal,)).fetchone():
        db.execute("UPDATE deals SET contact_id = ? WHERE id = ?", (cur.lastrowid, deal))
    flash(request, "Контакт создан")
    return RedirectResponse(safe_next(next, f"/contacts/{cur.lastrowid}"), status_code=303)


@app.get("/contacts/{contact_id}")
def contact_page(contact_id: int, request: Request, db=Depends(get_db)):
    row = db.execute("SELECT * FROM contacts WHERE id = ?", (contact_id,)).fetchone()
    if not row:
        flash(request, "Контакт не найден")
        _user, redirect = require_user(request, db)
        if redirect:
            return redirect
        return RedirectResponse("/contacts", status_code=303)
    deals = [
        dict(r)
        for r in db.execute(
            """
            SELECT d.*, s.name AS stage_name, s.color AS stage_color
            FROM deals d
            JOIN stages s ON s.id = d.stage_id
            WHERE d.contact_id = ?
            ORDER BY d.id DESC
            """,
            (contact_id,),
        )
    ]
    return render(
        request,
        db,
        "contact.html",
        contact=dict(row),
        deals=deals,
        stages=stages_list(db),
    )


@app.post("/contacts/{contact_id}")
def update_contact(
    contact_id: int,
    request: Request,
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    telegram: str = Form(""),
    company: str = Form(""),
    notes: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    name = name.strip()
    if not name:
        flash(request, "Укажите имя контакта")
        return RedirectResponse(f"/contacts/{contact_id}", status_code=303)
    db.execute(
        """
        UPDATE contacts SET name = ?, phone = ?, email = ?, telegram = ?, company = ?, notes = ?
        WHERE id = ?
        """,
        (name, phone.strip(), email.strip(), telegram.strip(), company.strip(), notes.strip(), contact_id),
    )
    flash(request, "Контакт сохранён")
    return RedirectResponse(f"/contacts/{contact_id}", status_code=303)


@app.post("/contacts/{contact_id}/delete")
def delete_contact(contact_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    db.execute("DELETE FROM contacts WHERE id = ?", (contact_id,))
    flash(request, "Контакт удалён")
    return RedirectResponse("/contacts", status_code=303)


def task_columns_list(db):
    return [dict(r) for r in db.execute("SELECT * FROM task_columns ORDER BY position, id")]


def task_columns_with_counts(db):
    return [
        dict(r)
        for r in db.execute(
            """
            SELECT c.*,
                   (SELECT COUNT(*) FROM tasks t WHERE t.column_id = c.id) AS task_count
            FROM task_columns c
            ORDER BY c.position, c.id
            """
        )
    ]


def reindex_task_columns(db):
    rows = db.execute("SELECT id FROM task_columns ORDER BY position, id").fetchall()
    for index, row in enumerate(rows):
        db.execute("UPDATE task_columns SET position = ? WHERE id = ?", (index, row["id"]))


def open_column_id(db):
    row = db.execute(
        "SELECT id FROM task_columns WHERE is_done = 0 ORDER BY position, id LIMIT 1"
    ).fetchone()
    if not row:
        row = db.execute("SELECT id FROM task_columns ORDER BY position, id LIMIT 1").fetchone()
    return row["id"]


def done_column_id(db):
    row = db.execute(
        "SELECT id FROM task_columns WHERE is_done = 1 ORDER BY position, id LIMIT 1"
    ).fetchone()
    if not row:
        row = db.execute("SELECT id FROM task_columns ORDER BY position DESC, id DESC LIMIT 1").fetchone()
    return row["id"]


def board_query(filter_name: str, deal: str) -> str:
    parts = []
    if filter_name != "all":
        parts.append(f"filter={filter_name}")
    if deal:
        parts.append(f"deal={deal}")
    return ("?" + "&".join(parts)) if parts else ""


def task_scope(db, user, filter: str, deal: str):
    if filter not in {"all", "mine", "overdue", "critical"}:
        filter = "all"
    deal = (deal or "").strip()
    deal_id = opt_int(deal)
    if deal != "none" and (
        deal_id is None or not db.execute("SELECT id FROM deals WHERE id = ?", (deal_id,)).fetchone()
    ):
        deal = ""
        deal_id = None
    where = "1 = 1"
    params: list = []
    today = date.today().isoformat()
    if filter == "mine":
        where += " AND t.assignee_id = ?"
        params.append(user["id"])
    elif filter == "overdue":
        where += " AND t.done = 0 AND t.due_at IS NOT NULL AND t.due_at != '' AND t.due_at < ?"
        params.append(today)
    elif filter == "critical":
        where += " AND t.critical = 1"
    if deal == "none":
        where += " AND t.deal_id IS NULL"
    elif deal_id is not None:
        where += " AND t.deal_id = ?"
        params.append(deal_id)
    days = archive_days(db)
    cutoff = archive_cutoff(days)
    hidden, hidden_params = archive_predicate(cutoff)
    board_where = where + f" AND NOT {hidden}"
    board_params = [*params, *hidden_params]
    archive_where = where + f" AND {hidden}"
    archive_params = [*params, *hidden_params]
    return {
        "filter": filter,
        "deal": deal,
        "today": today,
        "days": days,
        "board_where": board_where,
        "board_params": board_params,
        "archive_where": archive_where,
        "archive_params": archive_params,
    }


@app.get("/tasks")
def tasks_page(request: Request, filter: str = "all", deal: str = "", db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    scope = task_scope(db, user, filter, deal)
    filter = scope["filter"]
    deal = scope["deal"]
    today = scope["today"]
    days = scope["days"]
    archive_count = db.execute(
        f"SELECT COUNT(*) AS n FROM tasks t WHERE {scope['archive_where']}",
        scope["archive_params"],
    ).fetchone()["n"]
    rows = [
        dict(r)
        for r in db.execute(
            f"""
            SELECT t.*, u.name AS assignee_name, d.title AS deal_title, c.name AS contact_name
            FROM tasks t
            LEFT JOIN users u ON u.id = t.assignee_id
            LEFT JOIN deals d ON d.id = t.deal_id
            LEFT JOIN contacts c ON c.id = t.contact_id
            WHERE {scope["board_where"]}
            ORDER BY t.position, t.id
            """,
            scope["board_params"],
        )
    ]
    attach_time(db, rows)
    columns = task_columns_list(db)
    by_column = {column["id"]: [] for column in columns}
    fallback = columns[0]["id"] if columns else None
    for task in rows:
        by_column.setdefault(task["column_id"], by_column.get(fallback, [])).append(task)
    return templates.TemplateResponse(
        request,
        "tasks.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": today,
            "columns": columns,
            "by_column": by_column,
            "task_count": len(rows),
            "points_total": sum(task["points"] or 0 for task in rows),
            "filter": filter,
            "deal": deal,
            "board_query": board_query(filter, deal),
            "archive_count": archive_count,
            "archive_days": days,
            "users": users_list(db),
            "deals": [
                dict(r)
                for r in db.execute("SELECT id, title FROM deals ORDER BY title COLLATE NOCASE LIMIT 300")
            ],
        },
    )


@app.get("/tasks/archive")
def tasks_archive(
    request: Request,
    filter: str = "all",
    deal: str = "",
    offset: int = 0,
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    if offset < 0:
        offset = 0
    scope = task_scope(db, user, filter, deal)
    page_size = 10
    rows = [
        dict(r)
        for r in db.execute(
            f"""
            SELECT t.*, u.name AS assignee_name, d.title AS deal_title
            FROM tasks t
            LEFT JOIN users u ON u.id = t.assignee_id
            LEFT JOIN deals d ON d.id = t.deal_id
            WHERE {scope["archive_where"]}
            ORDER BY t.done_at DESC, t.id DESC
            LIMIT ? OFFSET ?
            """,
            [*scope["archive_params"], page_size + 1, offset],
        )
    ]
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    attach_time(db, rows)
    return templates.TemplateResponse(
        request,
        "archive.html",
        {
            "csrf": csrf_token(request),
            "tasks": rows,
            "has_more": has_more,
            "next_offset": offset + page_size,
            "empty": offset == 0 and not rows,
            "next": "/tasks" + board_query(scope["filter"], scope["deal"]),
        },
    )


@app.post("/tasks/{task_id}/restore")
def restore_task(
    task_id: int,
    request: Request,
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not db.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone():
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    column = done_column_id(db)
    position = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
        (column,),
    ).fetchone()["p"]
    db.execute(
        """
        UPDATE tasks
        SET column_id = ?, done = 1, status = 'done', position = ?, done_at = ?, archived = 0
        WHERE id = ?
        """,
        (column, position, now_iso(), task_id),
    )
    flash(request, "Задача возвращена на доску")
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


@app.post("/tasks/{task_id}/archive")
def archive_task(
    task_id: int,
    request: Request,
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    row = db.execute("SELECT id, done, done_at, column_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    column = db.execute("SELECT is_done FROM task_columns WHERE id = ?", (row["column_id"],)).fetchone()
    if not row["done"] or not column or not column["is_done"]:
        done_column = done_column_id(db)
        done_at = now_iso()
        position = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
            (done_column,),
        ).fetchone()["p"]
        db.execute(
            """
            UPDATE tasks
            SET column_id = ?, done = 1, status = 'done', position = ?, done_at = ?, archived = 1
            WHERE id = ?
            """,
            (done_column, position, done_at, task_id),
        )
    else:
        db.execute(
            "UPDATE tasks SET done_at = ?, archived = 1 WHERE id = ?",
            (row["done_at"] or now_iso(), task_id),
        )
    flash(request, "Задача в архиве")
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


@app.post("/tasks/{task_id}/critical")
def toggle_critical(
    task_id: int,
    request: Request,
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    row = db.execute("SELECT critical FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    db.execute("UPDATE tasks SET critical = ? WHERE id = ?", (0 if row["critical"] else 1, task_id))
    flash(request, "Пометка снята" if row["critical"] else "Задача помечена как критичная")
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


@app.post("/tasks")
def create_task(
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    due_at: str = Form(""),
    points: str = Form(""),
    critical: str = Form(""),
    assignee_id: str = Form(""),
    deal_id: str = Form(""),
    contact_id: str = Form(""),
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    title = title.strip()
    if not title:
        flash(request, "Укажите текст задачи")
        return RedirectResponse(safe_next(next, "/tasks"), status_code=303)
    deal = opt_int(deal_id)
    contact = opt_int(contact_id)
    if deal and not contact:
        linked = db.execute("SELECT contact_id FROM deals WHERE id = ?", (deal,)).fetchone()
        if linked:
            contact = linked["contact_id"]
    due = due_at.strip() or None
    column_id = open_column_id(db)
    position = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
        (column_id,),
    ).fetchone()["p"]
    db.execute(
        """
        INSERT INTO tasks (title, description, due_at, points, critical, done, status, position, column_id, assignee_id, deal_id, contact_id)
        VALUES (?, ?, ?, ?, ?, 0, 'todo', ?, ?, ?, ?, ?)
        """,
        (title, description.strip(), due, parse_points(points), 1 if critical == "1" else 0, position, column_id, opt_int(assignee_id) or user["id"], deal, contact),
    )
    flash(request, "Задача создана")
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


class TaskReorderBody(BaseModel):
    column_id: int
    order: list[int]


@app.post("/tasks/reorder")
def reorder_tasks(body: TaskReorderBody, request: Request, db=Depends(get_db)):
    user = current_user(request, db)
    if not user:
        return JSONResponse({"error": "auth"}, status_code=401)
    check_csrf(request, request.headers.get("x-csrf-token"))
    column = db.execute(
        "SELECT is_done FROM task_columns WHERE id = ?",
        (body.column_id,),
    ).fetchone()
    if not column:
        raise HTTPException(status_code=400, detail="Колонка не найдена")
    done = 1 if column["is_done"] else 0
    status = "done" if done else "todo"
    for index, task_id in enumerate(body.order):
        current = db.execute("SELECT done, done_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
        done_at = next_done_at(current["done"], current["done_at"], done) if current else None
        db.execute(
            "UPDATE tasks SET column_id = ?, done = ?, status = ?, position = ?, done_at = ? WHERE id = ?",
            (body.column_id, done, status, index, done_at, task_id),
        )
    return {"ok": True}


@app.get("/tasks/{task_id}")
def task_page(task_id: int, request: Request, db=Depends(get_db)):
    row = db.execute(
        """
        SELECT t.*, d.title AS deal_title
        FROM tasks t
        LEFT JOIN deals d ON d.id = t.deal_id
        WHERE t.id = ?
        """,
        (task_id,),
    ).fetchone()
    if not row:
        flash(request, "Задача не найдена")
        _user, redirect = require_user(request, db)
        if redirect:
            return redirect
        return RedirectResponse("/tasks", status_code=303)
    task = dict(row)
    attach_time(db, [task])
    entries = [
        dict(item)
        for item in db.execute(
            """
            SELECT id, started_at, stopped_at, seconds
            FROM time_entries
            WHERE task_id = ? AND seconds IS NOT NULL
            ORDER BY id DESC
            """,
            (task_id,),
        )
    ]
    return render(
        request,
        db,
        "task.html",
        task=task,
        in_archive=is_archived(db, task),
        entries=entries,
        columns=task_columns_list(db),
        users=users_list(db),
        deals=[dict(r) for r in db.execute("SELECT id, title FROM deals ORDER BY id DESC LIMIT 300")],
    )


@app.post("/tasks/{task_id}")
def update_task(
    task_id: int,
    request: Request,
    title: str = Form(""),
    description: str = Form(""),
    due_at: str = Form(""),
    points: str = Form(""),
    critical: str = Form(""),
    column_id: str = Form(""),
    assignee_id: str = Form(""),
    deal_id: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    current = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not current:
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    title = title.strip()
    if not title:
        flash(request, "Укажите текст задачи")
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    column = opt_int(column_id)
    column_row = None
    if column is not None:
        column_row = db.execute("SELECT * FROM task_columns WHERE id = ?", (column,)).fetchone()
    if not column_row:
        column = current["column_id"]
        column_row = db.execute("SELECT * FROM task_columns WHERE id = ?", (column,)).fetchone()
    done = 1 if column_row and column_row["is_done"] else 0
    status = "done" if done else "todo"
    done_at = next_done_at(current["done"], current["done_at"], done)
    position = current["position"]
    if column != current["column_id"]:
        position = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
            (column,),
        ).fetchone()["p"]
    deal = opt_int(deal_id)
    contact = current["contact_id"]
    if deal:
        linked = db.execute("SELECT contact_id FROM deals WHERE id = ?", (deal,)).fetchone()
        if linked:
            contact = linked["contact_id"]
    db.execute(
        """
        UPDATE tasks
        SET title = ?, description = ?, due_at = ?, points = ?, critical = ?, column_id = ?, status = ?, done = ?, done_at = ?, archived = ?, position = ?, assignee_id = ?, deal_id = ?, contact_id = ?
        WHERE id = ?
        """,
        (
            title,
            description.strip(),
            due_at.strip() or None,
            parse_points(points),
            1 if critical == "1" else 0,
            column,
            status,
            done,
            done_at,
            0 if not done else current["archived"],
            position,
            opt_int(assignee_id),
            deal,
            contact,
            task_id,
        ),
    )
    flash(request, "Задача сохранена")
    return RedirectResponse("/tasks", status_code=303)


def _task_exists(db, task_id: int):
    return db.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()


@app.post("/tasks/{task_id}/timer/start")
def start_timer(task_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not _task_exists(db, task_id):
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    already = db.execute(
        "SELECT id FROM time_entries WHERE task_id = ? AND seconds IS NULL",
        (task_id,),
    ).fetchone()
    if not already:
        close_open_timers(db)
        db.execute(
            "INSERT INTO time_entries (task_id, started_at) VALUES (?, ?)",
            (task_id, now_iso()),
        )
    flash(request, "Таймер запущен")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@app.post("/tasks/{task_id}/timer/stop")
def stop_timer(task_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not _task_exists(db, task_id):
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    close_open_timers(db, task_id)
    flash(request, "Время записано")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@app.post("/tasks/{task_id}/time")
def add_time(
    task_id: int,
    request: Request,
    hours: str = Form(""),
    minutes: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not _task_exists(db, task_id):
        flash(request, "Задача не найдена")
        return RedirectResponse("/tasks", status_code=303)
    hour_count = opt_int(hours) or 0
    minute_count = opt_int(minutes) or 0
    if hour_count < 0 or minute_count < 0 or minute_count > 59 or hour_count > 999:
        flash(request, "Укажите часы и минуты")
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    seconds = hour_count * 3600 + minute_count * 60
    if seconds <= 0:
        flash(request, "Укажите время больше нуля")
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)
    moment = now_iso()
    db.execute(
        """
        INSERT INTO time_entries (task_id, started_at, stopped_at, seconds)
        VALUES (?, ?, ?, ?)
        """,
        (task_id, moment, moment, seconds),
    )
    flash(request, "Время добавлено")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@app.post("/tasks/{task_id}/time/{entry_id}/delete")
def delete_time(task_id: int, entry_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    db.execute(
        "DELETE FROM time_entries WHERE id = ? AND task_id = ?",
        (entry_id, task_id),
    )
    flash(request, "Запись времени удалена")
    return RedirectResponse(f"/tasks/{task_id}", status_code=303)


@app.post("/tasks/{task_id}/delete")
def delete_task(
    task_id: int,
    request: Request,
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    flash(request, "Задача удалена")
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


@app.post("/tasks/{task_id}/toggle")
def toggle_task(
    task_id: int,
    request: Request,
    next: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    row = db.execute("SELECT done, done_at FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row:
        column = open_column_id(db) if row["done"] else done_column_id(db)
        done = 0 if row["done"] else 1
        status = "done" if done else "todo"
        position = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
            (column,),
        ).fetchone()["p"]
        db.execute(
            "UPDATE tasks SET column_id = ?, done = ?, status = ?, position = ?, done_at = ? WHERE id = ?",
            (column, done, status, position, next_done_at(row["done"], row["done_at"], done), task_id),
        )
    return RedirectResponse(safe_next(next, "/tasks"), status_code=303)


@app.get("/task-columns")
def task_columns_page(request: Request, db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    return templates.TemplateResponse(
        request,
        "task_columns.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            "columns": task_columns_with_counts(db),
            "archive_days": archive_days(db),
        },
    )


@app.post("/task-columns/settings")
def save_archive_days(
    request: Request,
    days: str = Form("7"),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    number = opt_int(days)
    if number is None or number < 0 or number > 3650:
        flash(request, "Укажите число дней от 0 до 3650")
        return RedirectResponse("/task-columns", status_code=303)
    db.execute(
        """
        INSERT INTO settings (key, value) VALUES ('archive_days', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(number),),
    )
    flash(request, "Срок архива сохранён" if number else "Автоархив выключен")
    return RedirectResponse("/task-columns", status_code=303)


@app.post("/task-columns")
def create_task_column(
    request: Request,
    name: str = Form(""),
    color: str = Form("#4c8bf5"),
    is_done: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    name = name.strip()
    if not name:
        flash(request, "Укажите название колонки")
        return RedirectResponse("/task-columns", status_code=303)
    position = db.execute(
        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM task_columns"
    ).fetchone()["p"]
    db.execute(
        "INSERT INTO task_columns (name, position, color, is_done) VALUES (?, ?, ?, ?)",
        (name, position, parse_color(color), 1 if is_done == "1" else 0),
    )
    flash(request, "Колонка добавлена")
    return RedirectResponse("/task-columns", status_code=303)


@app.post("/task-columns/{column_id}")
def update_task_column(
    column_id: int,
    request: Request,
    name: str = Form(""),
    color: str = Form("#4c8bf5"),
    is_done: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    row = db.execute("SELECT id FROM task_columns WHERE id = ?", (column_id,)).fetchone()
    if not row:
        flash(request, "Колонка не найдена")
        return RedirectResponse("/task-columns", status_code=303)
    name = name.strip()
    if not name:
        flash(request, "Укажите название колонки")
        return RedirectResponse("/task-columns", status_code=303)
    done = 1 if is_done == "1" else 0
    db.execute(
        "UPDATE task_columns SET name = ?, color = ?, is_done = ? WHERE id = ?",
        (name, parse_color(color), done, column_id),
    )
    if done:
        db.execute(
            "UPDATE tasks SET done = 1, status = 'done', done_at = COALESCE(done_at, ?) WHERE column_id = ?",
            (now_iso(), column_id),
        )
    else:
        db.execute(
            "UPDATE tasks SET done = 0, status = 'todo', done_at = NULL WHERE column_id = ?",
            (column_id,),
        )
    flash(request, "Колонка сохранена")
    return RedirectResponse("/task-columns", status_code=303)


@app.post("/task-columns/{column_id}/move")
def move_task_column(
    column_id: int,
    request: Request,
    direction: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    rows = [row["id"] for row in db.execute("SELECT id FROM task_columns ORDER BY position, id")]
    if column_id not in rows:
        return RedirectResponse("/task-columns", status_code=303)
    index = rows.index(column_id)
    swap = index - 1 if direction == "up" else index + 1
    if 0 <= swap < len(rows):
        rows[index], rows[swap] = rows[swap], rows[index]
        for position, item_id in enumerate(rows):
            db.execute("UPDATE task_columns SET position = ? WHERE id = ?", (position, item_id))
    return RedirectResponse("/task-columns", status_code=303)


@app.post("/task-columns/{column_id}/delete")
def delete_task_column(
    column_id: int,
    request: Request,
    move_to: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    column = db.execute("SELECT id FROM task_columns WHERE id = ?", (column_id,)).fetchone()
    if not column:
        return RedirectResponse("/task-columns", status_code=303)
    total = db.execute("SELECT COUNT(*) AS n FROM task_columns").fetchone()["n"]
    if total <= 1:
        flash(request, "Нельзя удалить последнюю колонку")
        return RedirectResponse("/task-columns", status_code=303)
    task_count = db.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE column_id = ?",
        (column_id,),
    ).fetchone()["n"]
    target = opt_int(move_to)
    if task_count:
        if target is None or target == column_id:
            flash(request, "Выберите колонку, куда перенести задачи")
            return RedirectResponse("/task-columns", status_code=303)
        target_row = db.execute(
            "SELECT id, is_done FROM task_columns WHERE id = ?",
            (target,),
        ).fetchone()
        if not target_row:
            flash(request, "Колонка для переноса не найдена")
            return RedirectResponse("/task-columns", status_code=303)
        start = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM tasks WHERE column_id = ?",
            (target,),
        ).fetchone()["p"]
        tasks = db.execute(
            "SELECT id, done, done_at FROM tasks WHERE column_id = ? ORDER BY position, id",
            (column_id,),
        ).fetchall()
        done = 1 if target_row["is_done"] else 0
        for offset, task in enumerate(tasks):
            db.execute(
                """
                UPDATE tasks
                SET column_id = ?, position = ?, done = ?, status = ?, done_at = ?
                WHERE id = ?
                """,
                (
                    target,
                    start + offset,
                    done,
                    "done" if done else "todo",
                    next_done_at(task["done"], task["done_at"], done),
                    task["id"],
                ),
            )
    db.execute("DELETE FROM task_columns WHERE id = ?", (column_id,))
    reindex_task_columns(db)
    flash(request, "Колонка удалена")
    return RedirectResponse("/task-columns", status_code=303)


@app.get("/team")
def team_page(request: Request, db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    if not user["is_admin"]:
        flash(request, "Страница команды доступна администратору")
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request,
        "team.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            "members": users_list(db),
        },
    )


@app.get("/stages")
def stages_page(request: Request, db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    return templates.TemplateResponse(
        request,
        "stages.html",
        {
            "user": user,
            "csrf": csrf_token(request),
            "flash": pop_flash(request),
            "today": date.today().isoformat(),
            "stages": stages_with_counts(db),
        },
    )


@app.post("/stages")
def create_stage(
    request: Request,
    name: str = Form(""),
    color: str = Form("#4c8bf5"),
    kind: str = Form("normal"),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    name = name.strip()
    if not name:
        flash(request, "Укажите название этапа")
        return RedirectResponse("/stages", status_code=303)
    success, lost = kind_flags(kind)
    position = db.execute("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM stages").fetchone()["p"]
    db.execute(
        "INSERT INTO stages (name, position, color, is_success, is_lost) VALUES (?, ?, ?, ?, ?)",
        (name, position, parse_color(color), success, lost),
    )
    flash(request, "Этап добавлен")
    return RedirectResponse("/stages", status_code=303)


@app.post("/stages/{stage_id}")
def update_stage(
    stage_id: int,
    request: Request,
    name: str = Form(""),
    color: str = Form("#4c8bf5"),
    kind: str = Form("normal"),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    row = db.execute("SELECT id FROM stages WHERE id = ?", (stage_id,)).fetchone()
    if not row:
        flash(request, "Этап не найден")
        return RedirectResponse("/stages", status_code=303)
    name = name.strip()
    if not name:
        flash(request, "Укажите название этапа")
        return RedirectResponse("/stages", status_code=303)
    success, lost = kind_flags(kind)
    db.execute(
        "UPDATE stages SET name = ?, color = ?, is_success = ?, is_lost = ? WHERE id = ?",
        (name, parse_color(color), success, lost, stage_id),
    )
    flash(request, "Этап сохранён")
    return RedirectResponse("/stages", status_code=303)


@app.post("/stages/{stage_id}/move")
def move_stage(
    stage_id: int,
    request: Request,
    direction: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    rows = [row["id"] for row in db.execute("SELECT id FROM stages ORDER BY position, id")]
    if stage_id not in rows:
        return RedirectResponse("/stages", status_code=303)
    index = rows.index(stage_id)
    swap = index - 1 if direction == "up" else index + 1
    if 0 <= swap < len(rows):
        rows[index], rows[swap] = rows[swap], rows[index]
        for position, item_id in enumerate(rows):
            db.execute("UPDATE stages SET position = ? WHERE id = ?", (position, item_id))
    return RedirectResponse("/stages", status_code=303)


@app.post("/stages/{stage_id}/delete")
def delete_stage(
    stage_id: int,
    request: Request,
    move_to: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    _user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    stage = db.execute("SELECT id FROM stages WHERE id = ?", (stage_id,)).fetchone()
    if not stage:
        return RedirectResponse("/stages", status_code=303)
    total = db.execute("SELECT COUNT(*) AS n FROM stages").fetchone()["n"]
    if total <= 1:
        flash(request, "Нельзя удалить последний этап")
        return RedirectResponse("/stages", status_code=303)
    deal_count = db.execute(
        "SELECT COUNT(*) AS n FROM deals WHERE stage_id = ?",
        (stage_id,),
    ).fetchone()["n"]
    target = opt_int(move_to)
    if deal_count:
        if target is None or target == stage_id:
            flash(request, "Выберите этап, куда перенести сделки")
            return RedirectResponse("/stages", status_code=303)
        target_row = db.execute("SELECT id FROM stages WHERE id = ?", (target,)).fetchone()
        if not target_row:
            flash(request, "Этап для переноса не найден")
            return RedirectResponse("/stages", status_code=303)
        start = db.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM deals WHERE stage_id = ?",
            (target,),
        ).fetchone()["p"]
        deals = db.execute(
            "SELECT id FROM deals WHERE stage_id = ? ORDER BY position, id",
            (stage_id,),
        ).fetchall()
        for offset, deal in enumerate(deals):
            db.execute(
                "UPDATE deals SET stage_id = ?, position = ? WHERE id = ?",
                (target, start + offset, deal["id"]),
            )
    db.execute("DELETE FROM stages WHERE id = ?", (stage_id,))
    reindex_stages(db)
    flash(request, "Этап удалён")
    return RedirectResponse("/stages", status_code=303)


@app.post("/team")
def create_member(
    request: Request,
    name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    is_admin: str = Form(""),
    csrf: str = Form(""),
    db=Depends(get_db),
):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not user["is_admin"]:
        return RedirectResponse("/", status_code=303)
    name = name.strip()
    email = email.strip()
    if not name or not email or len(password) < 6:
        flash(request, "Нужны имя, почта и пароль от 6 символов")
        return RedirectResponse("/team", status_code=303)
    exists = db.execute(
        "SELECT id FROM users WHERE email = ? COLLATE NOCASE",
        (email,),
    ).fetchone()
    if exists:
        flash(request, "Такая почта уже есть")
        return RedirectResponse("/team", status_code=303)
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    db.execute(
        "INSERT INTO users (name, email, password_hash, is_admin) VALUES (?, ?, ?, ?)",
        (name, email, hashed, 1 if is_admin == "1" else 0),
    )
    flash(request, "Сотрудник добавлен")
    return RedirectResponse("/team", status_code=303)


@app.post("/team/{member_id}/delete")
def delete_member(member_id: int, request: Request, csrf: str = Form(""), db=Depends(get_db)):
    user, redirect = require_user(request, db)
    if redirect:
        return redirect
    check_csrf(request, csrf)
    if not user["is_admin"]:
        return RedirectResponse("/", status_code=303)
    if member_id == user["id"]:
        flash(request, "Нельзя удалить свою учётку")
        return RedirectResponse("/team", status_code=303)
    target = db.execute("SELECT is_admin FROM users WHERE id = ?", (member_id,)).fetchone()
    if not target:
        return RedirectResponse("/team", status_code=303)
    if target["is_admin"]:
        admins = db.execute("SELECT COUNT(*) AS n FROM users WHERE is_admin = 1").fetchone()["n"]
        if admins <= 1:
            flash(request, "Нельзя удалить последнего администратора")
            return RedirectResponse("/team", status_code=303)
    db.execute("UPDATE deals SET owner_id = NULL WHERE owner_id = ?", (member_id,))
    db.execute("UPDATE contacts SET owner_id = NULL WHERE owner_id = ?", (member_id,))
    db.execute("UPDATE tasks SET assignee_id = NULL WHERE assignee_id = ?", (member_id,))
    db.execute("DELETE FROM users WHERE id = ?", (member_id,))
    flash(request, "Сотрудник удалён")
    return RedirectResponse("/team", status_code=303)
