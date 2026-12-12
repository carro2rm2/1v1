
import sqlite3
import secrets
from pathlib import Path
from datetime import datetime, date, time, timedelta

import requests
from flask import Flask, request, redirect, url_for, session, flash, render_template_string
from werkzeug.security import generate_password_hash, check_password_hash

# =========================================================
# 1. APP, DATABASE, AND CLOUDFLARE COURT FINDER
# =========================================================

APP_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = APP_DIR / "instance"
INSTANCE_DIR.mkdir(exist_ok=True)

if (INSTANCE_DIR / "hoops.db").exists():
    DB_PATH = INSTANCE_DIR / "hoops.db"
else:
    DB_PATH = APP_DIR / "hoops.db"

SECRET_FILE = INSTANCE_DIR / "secret_key.txt"
if SECRET_FILE.exists():
    SECRET_KEY = SECRET_FILE.read_text().strip()
else:
    SECRET_KEY = secrets.token_hex(32)
    SECRET_FILE.write_text(SECRET_KEY)

COURT_FINDER_URL = "https://spring-rice-844c.rmcarroll604.workers.dev/"
COURT_FINDER_TIMEOUT_SECONDS = 50

# Every scheduled game reserves one hour.
GAME_DURATION_MINUTES = 60

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=365)
app.config["SESSION_COOKIE_NAME"] = "hoops_login"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db():
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL COLLATE NOCASE UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS availability (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            game_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            location TEXT NOT NULL,
            matched INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            player_one INTEGER NOT NULL REFERENCES users(id),
            player_two INTEGER NOT NULL REFERENCES users(id),
            game_date TEXT NOT NULL,
            game_time TEXT NOT NULL,
            location TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(player_one, player_two, game_date, game_time, location)
        );

        CREATE TABLE IF NOT EXISTS weekly_availability (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            weekday INTEGER NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            UNIQUE(user_id, weekday)
        );

        CREATE TABLE IF NOT EXISTS player_locations (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            radius_miles REAL NOT NULL DEFAULT 5,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0
        );
        """)

        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(matches)").fetchall()
        }

        if "status" not in columns:
            conn.execute(
                "ALTER TABLE matches ADD COLUMN status TEXT DEFAULT 'scheduled'"
            )

        if "court_latitude" not in columns:
            conn.execute(
                "ALTER TABLE matches ADD COLUMN court_latitude REAL"
            )

        if "court_longitude" not in columns:
            conn.execute(
                "ALTER TABLE matches ADD COLUMN court_longitude REAL"
            )

        conn.execute("""
            UPDATE matches
            SET status='pending_court'
            WHERE (court_latitude IS NULL OR court_longitude IS NULL)
              AND location='Court to be arranged with your opponent'
        """)


@app.before_request
def keep_login():
    if session.get("user_id"):
        session.permanent = True


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None

    with db() as conn:
        return conn.execute(
            "SELECT id, username FROM users WHERE id=?",
            (user_id,)
        ).fetchone()


def notify(user_id, message):
    with db() as conn:
        conn.execute("""
            INSERT INTO notifications(user_id, message, created_at)
            VALUES (?, ?, ?)
        """, (
            user_id,
            message,
            datetime.now().isoformat(timespec="seconds")
        ))


def distance_miles(lat1, lon1, lat2, lon2):
    """Independent distance check so we don't blindly trust API results."""
    import math

    radius = 3958.8
    lat1 = math.radians(float(lat1))
    lat2 = math.radians(float(lat2))
    dlat = lat2 - lat1
    dlon = math.radians(float(lon2) - float(lon1))

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )

    return radius * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def is_school_daytime(game_date, game_time):
    """True for Monday-Friday games from 7:00 AM up to 3:00 PM."""
    scheduled_date = date.fromisoformat(str(game_date))
    scheduled_time = time.fromisoformat(str(game_time))

    return (
        scheduled_date.weekday() < 5
        and time(7, 0) <= scheduled_time < time(15, 0)
    )


def get_courts(
    lat1, lon1, lat2, lon2,
    radius1, radius2, game_date, game_time
):
    """Find eligible courts within both players' travel radii."""

    payload = {
        "player1": {
            "lat": float(lat1),
            "lon": float(lon1),
            "radius_miles": float(radius1)
        },
        "player2": {
            "lat": float(lat2),
            "lon": float(lon2),
            "radius_miles": float(radius2)
        }
    }

    response = requests.post(
        COURT_FINDER_URL,
        json=payload,
        headers={
            "Accept": "application/json",
            "User-Agent": "1v1Hoops/2.0"
        },
        timeout=COURT_FINDER_TIMEOUT_SECONDS
    )

    try:
        result = response.json()
    except ValueError:
        raise RuntimeError(
            f"Court finder returned an unreadable response "
            f"(HTTP {response.status_code})."
        )

    if response.status_code != 200 or not result.get("success"):
        detail = (
            result.get("error")
            or result.get("message")
            or f"HTTP {response.status_code}"
        )
        raise RuntimeError(f"Cloudflare court search failed: {detail}")

    eligible = []

    for item in result.get("courts", []):
        try:
            lat = float(item["latitude"])
            lon = float(item["longitude"])

            d1 = distance_miles(lat1, lon1, lat, lon)
            d2 = distance_miles(lat2, lon2, lat, lon)

        except (KeyError, TypeError, ValueError):
            continue

        if d1 > float(radius1) or d2 > float(radius2):
            continue

        is_school_property = bool(
            item.get("is_school_property", False)
        )

        if is_school_daytime(game_date, game_time) and is_school_property:
            continue

        name = str(
            item.get("name") or "Public basketball court"
        ).strip()

        if not name:
            name = "Public basketball court"

        eligible.append({
            "name": name,
            "lat": lat,
            "lon": lon,
            "distance1": d1,
            "distance2": d2,
            "combined": d1 + d2,
            "is_school_property": is_school_property,
            "map_url": item.get("map_url") or
                f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
        })

    eligible.sort(
        key=lambda c: (
            c["combined"],
            max(c["distance1"], c["distance2"])
        )
    )

    print(
        f"Cloudflare court finder returned "
        f"{result.get('count', len(result.get('courts', [])))} "
        f"court(s); {len(eligible)} are within both players' travel radii."
    )

    return eligible


# =========================================================
# 2. MATCHMAKING AND OVERLAP PROTECTION
# =========================================================

DAYS = [
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday"
]


def next_game_date(weekday):
    earliest = date.today() + timedelta(days=2)
    days_ahead = (weekday - earliest.weekday()) % 7
    return earliest + timedelta(days=days_ahead)


def get_player_location(conn, user_id):
    return conn.execute(
        "SELECT * FROM player_locations WHERE user_id=?",
        (user_id,)
    ).fetchone()


def has_player_time_conflict(
    conn,
    player_ids,
    game_date,
    game_time,
    exclude_match_id=None
):
    """
    Check whether any player already has a scheduled game that overlaps
    the proposed one-hour time slot.

    Games that end exactly when another begins are allowed.
    """

    proposed_start = datetime.fromisoformat(
        f"{game_date}T{game_time}"
    )

    proposed_end = proposed_start + timedelta(
        minutes=GAME_DURATION_MINUTES
    )

    player_ids = tuple(set(int(pid) for pid in player_ids))

    if not player_ids:
        return False

    placeholders = ",".join("?" for _ in player_ids)

    sql = f"""
        SELECT id, player_one, player_two, game_date, game_time
        FROM matches
        WHERE status='scheduled'
          AND game_date=?
          AND (
              player_one IN ({placeholders})
              OR player_two IN ({placeholders})
          )
          AND datetime(game_date || ' ' || game_time) < datetime(?)
          AND datetime(
              game_date || ' ' || game_time,
              '+{GAME_DURATION_MINUTES} minutes'
          ) > datetime(?)
    """

    params = [
        game_date,
        *player_ids,
        *player_ids,
        proposed_end.isoformat(sep=" "),
        proposed_start.isoformat(sep=" ")
    ]

    if exclude_match_id is not None:
        sql += " AND id != ?"
        params.append(exclude_match_id)

    sql += " LIMIT 1"

    conflict = conn.execute(sql, params).fetchone()
    return conflict is not None


def assign_court_to_existing_match(
    match_row,
    location_one,
    location_two
):
    """Repair an older placeholder matchup without creating a conflict."""

    try:
        courts = get_courts(
            location_one["latitude"],
            location_one["longitude"],
            location_two["latitude"],
            location_two["longitude"],
            location_one["radius_miles"],
            location_two["radius_miles"],
            match_row["game_date"],
            match_row["game_time"]
        )

    except Exception as error:
        print(
            f"Could not repair old courtless match "
            f"{match_row['id']}: {error}"
        )
        return False

    if not courts:
        return False

    court = courts[0]

    try:
        with db() as conn:
            conn.execute("BEGIN IMMEDIATE")

            conflict = has_player_time_conflict(
                conn,
                [
                    match_row["player_one"],
                    match_row["player_two"]
                ],
                match_row["game_date"],
                match_row["game_time"],
                exclude_match_id=match_row["id"]
            )

            if conflict:
                print(
                    f"Could not repair match {match_row['id']}: "
                    f"one of the players already has an overlapping game."
                )
                return False

            conn.execute("""
                UPDATE matches
                SET location=?,
                    court_latitude=?,
                    court_longitude=?,
                    status='scheduled'
                WHERE id=?
            """, (
                court["name"],
                court["lat"],
                court["lon"],
                match_row["id"]
            ))

    except sqlite3.Error as error:
        print(f"Database error repairing match: {error}")
        return False

    game_day = date.fromisoformat(
        match_row["game_date"]
    ).strftime("%A, %B %d")

    for uid in (
        match_row["player_one"],
        match_row["player_two"]
    ):
        notify(
            uid,
            f"Your matchup on {game_day} at "
            f"{match_row['game_time']} now has a court assigned: "
            f"{court['name']}."
        )

    return True


def get_player_location_for_pair(user_id):
    with db() as conn:
        return get_player_location(conn, user_id)


def find_matches_for_user(user_id):
    """
    Schedule a game only when:
    1. Both players have overlapping weekly availability.
    2. An eligible court is found within both travel radii.
    3. Neither player has another game overlapping the proposed hour.

    The final conflict check and insertion happen inside BEGIN IMMEDIATE,
    preventing simultaneous matchmaking requests from double-booking players.
    """

    with db() as conn:
        mine_location = get_player_location(conn, user_id)

        mine_schedule_rows = conn.execute(
            "SELECT * FROM weekly_availability WHERE user_id=?",
            (user_id,)
        ).fetchall()

        if not mine_location or not mine_schedule_rows:
            return 0

        other_users = conn.execute("""
            SELECT u.id, u.username
            FROM users u
            JOIN player_locations p ON p.user_id=u.id
            WHERE u.id != ?
        """, (user_id,)).fetchall()

    my_schedule = {
        row["weekday"]: row
        for row in mine_schedule_rows
    }

    created = 0

    for other in other_users:

        with db() as conn:
            other_location = get_player_location(conn, other["id"])

            other_rows = conn.execute(
                "SELECT * FROM weekly_availability WHERE user_id=?",
                (other["id"],)
            ).fetchall()

        if not other_location or not other_rows:
            continue

        other_schedule = {
            row["weekday"]: row
            for row in other_rows
        }

        for weekday, mine in my_schedule.items():

            theirs = other_schedule.get(weekday)

            if not theirs:
                continue

            overlap_start = max(
                mine["start_time"],
                theirs["start_time"]
            )

            overlap_end = min(
                mine["end_time"],
                theirs["end_time"]
            )

            if overlap_start >= overlap_end:
                continue

            # A one-hour game must fit entirely inside both players'
            # overlapping availability windows.
            available_start = datetime.combine(
                date.today(),
                time.fromisoformat(overlap_start)
            )

            available_end = datetime.combine(
                date.today(),
                time.fromisoformat(overlap_end)
            )

            if (
                available_start + timedelta(
                    minutes=GAME_DURATION_MINUTES
                ) > available_end
            ):
                continue

            game_date = next_game_date(weekday)

            player_one, player_two = sorted(
                (user_id, other["id"])
            )

            game_time = overlap_start

            # Check whether this pair already has a matchup on this date.
            with db() as conn:
                pair_existing = conn.execute("""
                    SELECT *
                    FROM matches
                    WHERE player_one=?
                      AND player_two=?
                      AND game_date=?
                    ORDER BY game_time
                    LIMIT 1
                """, (
                    player_one,
                    player_two,
                    game_date.isoformat()
                )).fetchone()

            if pair_existing:
                if (
                    pair_existing["court_latitude"] is None
                    or pair_existing["court_longitude"] is None
                ):
                    assign_court_to_existing_match(
                        pair_existing,
                        get_player_location_for_pair(player_one),
                        get_player_location_for_pair(player_two)
                    )

                continue

            # Preliminary check avoids unnecessary court API requests.
            # This is repeated inside the final transaction before insertion.
            with db() as conn:
                already_booked = has_player_time_conflict(
                    conn,
                    [user_id, other["id"]],
                    game_date.isoformat(),
                    game_time
                )

            if already_booked:
                continue

            # Find and validate a court BEFORE inserting a match.
            try:
                courts = get_courts(
                    mine_location["latitude"],
                    mine_location["longitude"],
                    other_location["latitude"],
                    other_location["longitude"],
                    mine_location["radius_miles"],
                    other_location["radius_miles"],
                    game_date.isoformat(),
                    game_time
                )

            except Exception as error:
                print(
                    f"Court finder error for players "
                    f"{player_one}/{player_two}: {error}"
                )
                continue

            if not courts:
                print(
                    f"No eligible court for players "
                    f"{player_one}/{player_two} "
                    f"on {game_date.isoformat()}; no matchup created."
                )
                continue

            court = courts[0]
            created_at = datetime.now().isoformat(
                timespec="seconds"
            )

            # Critical protection:
            # Lock the SQLite database for writing, check both players
            # again, and insert before releasing the lock.
            try:
                with db() as conn:
                    conn.execute("BEGIN IMMEDIATE")

                    conflict = has_player_time_conflict(
                        conn,
                        [user_id, other["id"]],
                        game_date.isoformat(),
                        game_time
                    )

                    if conflict:
                        print(
                            f"Match skipped for players "
                            f"{player_one}/{player_two}: "
                            f"one player was booked by another request."
                        )
                        continue

                    conn.execute("""
                        INSERT INTO matches (
                            player_one,
                            player_two,
                            game_date,
                            game_time,
                            location,
                            created_at,
                            status,
                            court_latitude,
                            court_longitude
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)
                    """, (
                        player_one,
                        player_two,
                        game_date.isoformat(),
                        game_time,
                        court["name"],
                        created_at,
                        court["lat"],
                        court["lon"]
                    ))

            except sqlite3.IntegrityError:
                continue

            except sqlite3.Error as error:
                print(f"Could not save matchup: {error}")
                continue

            game_day = game_date.strftime("%A, %B %d")

            court_details = (
                f"Court: {court['name']} "
                f"({court['distance1']:.1f} miles from you; "
                f"{court['distance2']:.1f} miles from your opponent)."
            )

            notify(
                user_id,
                f"New matchup scheduled against {other['username']} "
                f"on {game_day} at {game_time}. {court_details} "
                f"Game duration: {GAME_DURATION_MINUTES} minutes."
            )

            notify(
                other["id"],
                f"New matchup scheduled against you on "
                f"{game_day} at {game_time}. "
                f"Court: {court['name']}. "
                f"Game duration: {GAME_DURATION_MINUTES} minutes."
            )

            created += 1

    return created


# =========================================================
# 3. PAGE DESIGN
# =========================================================

BASE = """
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} | 1v1 Hoops</title>
<style>
:root { --bg:#101511; --panel:#19221c; --panel2:#202c24; --line:#304034; --green:#b6f36b; --muted:#a7b4a8; --white:#f4f7f1; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--white); font-family:Arial,sans-serif; }
header { border-bottom:1px solid var(--line); padding:17px 22px; display:flex; justify-content:space-between; align-items:center; gap:15px; }
.brand { font-size:21px; font-weight:900; }
.brand span { color:var(--green); }
nav a { color:var(--muted); text-decoration:none; margin-left:15px; font-size:14px; }
nav a:hover { color:var(--green); }
main { width:min(940px,calc(100% - 30px)); margin:34px auto 70px; }
.hero { padding:30px; border:1px solid var(--line); border-radius:18px; background:linear-gradient(135deg,#1d2a20,#172019); margin-bottom:22px; }
.eyebrow { color:var(--green); font-size:12px; font-weight:bold; letter-spacing:2px; text-transform:uppercase; }
h1 { font-size:clamp(30px,6vw,46px); line-height:1.05; margin:12px 0; }
h2 { margin:0 0 15px; font-size:21px; }
p { color:var(--muted); line-height:1.55; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:16px; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:15px; padding:21px; margin-bottom:17px; }
label { display:block; color:var(--muted); font-size:13px; margin:12px 0 6px; }
input,select { width:100%; padding:11px; border-radius:9px; border:1px solid var(--line); background:#101711; color:var(--white); font-size:15px; }
button,.button { display:inline-block; border:0; border-radius:9px; background:var(--green); color:#172014; padding:12px 17px; margin-top:15px; font-weight:bold; text-decoration:none; cursor:pointer; }
button:hover,.button:hover { filter:brightness(1.08); }
.full { width:100%; }
.muted { color:var(--muted); }
.small { font-size:12px; }
.match { border-left:4px solid var(--green); }
.match-time { color:var(--green); font-weight:bold; font-size:18px; }
.notice { padding:12px 14px; border-radius:9px; background:var(--panel2); margin-bottom:15px; }
.day-row { display:grid; grid-template-columns:110px 1fr 1fr; gap:10px; align-items:center; margin:12px 0; }
.day-row input[type=checkbox] { width:auto; }
.day-name { font-weight:bold; }
hr { border:0; border-top:1px solid var(--line); margin:18px 0; }
@media(max-width:560px) { header { align-items:flex-start; flex-direction:column; } nav a { margin:0 12px 0 0; } .hero { padding:22px; } .day-row { grid-template-columns:85px 1fr 1fr; gap:6px; } }
</style>
</head>
<body>
<header>
 <div class="brand">1v1 <span>HOOPS</span></div>
 <nav>
 {% if user %}
  <a href="{{ url_for('dashboard') }}">Dashboard</a>
  <a href="{{ url_for('availability') }}">Availability</a>
  <a href="{{ url_for('logout') }}">Log out</a>
 {% else %}
  <a href="{{ url_for('login') }}">Log in</a>
  <a href="{{ url_for('register') }}">Sign up</a>
 {% endif %}
 </nav>
</header>
<main>
 {% with messages = get_flashed_messages() %}
  {% for message in messages %}<div class="notice">{{ message }}</div>{% endfor %}
 {% endwith %}
 {{ content|safe }}
</main>
</body>
</html>
"""


def page(title, template, **kwargs):
    user = current_user()
    content = render_template_string(
        template,
        user=user,
        **kwargs
    )
    return render_template_string(
        BASE,
        title=title,
        user=user,
        content=content
    )


HOME = """
<section class="hero">
 <div class="eyebrow">Find your next opponent</div>
 <h1>Make your next<br>game happen.</h1>
 <p>Set your weekly availability. We'll find another player and schedule a game only when a public basketball court is available within both players' travel radii.</p>
 <a class="button" href="{{ url_for('register') }}">Get on the court</a>
</section>
<div class="grid">
 <section class="card"><h2>01 · Set your schedule</h2><p>Tell us which days and times you typically play.</p></section>
 <section class="card"><h2>02 · Find your matchup</h2><p>We look for players with overlapping weekly availability.</p></section>
 <section class="card"><h2>03 · Get your court</h2><p>Your game is confirmed only after an eligible public outdoor basketball court is assigned.</p></section>
</div>
"""


REGISTER = """
<div class="card" style="max-width:460px;margin:auto">
<h2>Create your player account</h2>
<form method="post">
 <label>Username</label><input name="username" required minlength="3" maxlength="24" autocomplete="username">
 <label>Password</label><input type="password" name="password" required minlength="8" autocomplete="new-password">
 <button class="full">Create account</button>
</form>
<p class="small">Already registered? <a href="{{ url_for('login') }}" style="color:var(--green)">Log in</a></p>
</div>
"""


LOGIN = """
<div class="card" style="max-width:460px;margin:auto">
<h2>Welcome back</h2>
<form method="post">
 <label>Username</label><input name="username" required autocomplete="username">
 <label>Password</label><input type="password" name="password" required autocomplete="current-password">
 <button class="full">Log in</button>
</form>
<p class="small">New here? <a href="{{ url_for('register') }}" style="color:var(--green)">Create an account</a></p>
</div>
"""


DASHBOARD = """
<section class="hero">
 <div class="eyebrow">Player dashboard</div>
 <h1>Welcome,<br>{{ user.username }}.</h1>
 <p>Your weekly schedule helps us find players and assign a public basketball court before confirming a game.</p>
 <a class="button" href="{{ url_for('availability') }}">Edit my availability</a>
</section>
<div class="card">
 <h2>Confirmed games</h2>
 {% if matches %}
  {% for m in matches %}
   <div class="card match">
    <div class="match-time">{{ m.game_date }} · {{ m.game_time }}</div>
    <h2 style="margin:8px 0">You vs. {{ m.opponent }}</h2>
    <p><strong>Court:</strong> {{ m.location }}</p>
    {% if m.court_latitude is not none and m.court_longitude is not none %}
     <a target="_blank" rel="noopener" href="https://www.google.com/maps/search/?api=1&query={{ m.court_latitude }},{{ m.court_longitude }}" style="color:var(--green)">Get directions to court</a>
    {% endif %}
    <p class="small">The court was selected within both players' travel radii. Games reserve one hour.</p>
   </div>
  {% endfor %}
 {% else %}<p>No confirmed games yet. Save your weekly availability to enter the matchmaking pool.</p>{% endif %}
</div>
{% if pending %}
<div class="card">
 <h2>Previous matchups awaiting a court</h2>
 <p>These were created by an earlier version of the app. They are not confirmed games. We'll try to assign a court when you next save your availability.</p>
 {% for m in pending %}<p>{{ m.game_date }} · {{ m.game_time }} · vs. {{ m.opponent }} — awaiting court</p>{% endfor %}
</div>
{% endif %}
<div class="card">
 <h2>Your weekly availability</h2>
 {% if schedule %}{% for s in schedule %}<p><strong>{{ days[s.weekday] }}</strong> · {{ s.start_time }}–{{ s.end_time }}</p>{% endfor %}
 {% else %}<p>You haven't set your weekly availability yet.</p>{% endif %}
</div>
<div class="card">
 <h2>Notifications</h2>
 {% if notifications %}{% for n in notifications %}<p>{{ n.message }}<br><span class="small muted">{{ n.created_at }}</span></p><hr>{% endfor %}
 {% else %}<p>No new notifications.</p>{% endif %}
</div>
"""


AVAILABILITY = """
<div class="card">
<h2>Your location and travel radius</h2>
<p>Allow location access so we can find public basketball courts near both players. Your exact coordinates are used for matching and are not displayed to other players.</p>
<form method="post" id="availabilityForm">
 <input type="hidden" name="latitude" id="latitude"><input type="hidden" name="longitude" id="longitude">
 <button type="button" onclick="getLocation()" class="full">Use my current location</button>
 <p id="locationStatus" class="small muted">{% if has_location %}Your previously saved location will be used unless you update it.{% else %}Location has not been provided yet.{% endif %}</p>
 <label>Maximum travel distance</label>
 <select name="radius" required>
  <option value="2" {% if radius == 2 %}selected{% endif %}>2 miles</option>
  <option value="5" {% if radius == 5 %}selected{% endif %}>5 miles</option>
  <option value="10" {% if radius == 10 %}selected{% endif %}>10 miles</option>
  <option value="15" {% if radius == 15 %}selected{% endif %}>15 miles</option>
  <option value="25" {% if radius == 25 %}selected{% endif %}>25 miles</option>
 </select>
 <hr><h2>Typical weekly availability</h2><p>Select the days you can usually play. Enter one time window for each selected day.</p>
 {% for day in days %}
 <div class="day-row"><div class="day-name">{{ day }}</div><input type="checkbox" name="day_{{ loop.index0 }}" id="day_{{ loop.index0 }}" {% if day in existing %}checked{% endif %} onchange="toggleDay({{ loop.index0 }})"><span class="small muted">Available</span></div>
 <div class="day-row" id="times_{{ loop.index0 }}" style="{% if day not in existing %}display:none{% endif %}">
  <input type="time" name="start_{{ loop.index0 }}" value="{{ existing[day].start_time if day in existing else '17:00' }}">
  <input type="time" name="end_{{ loop.index0 }}" value="{{ existing[day].end_time if day in existing else '19:00' }}">
 </div>
 {% endfor %}
 <button class="full">Save schedule and find matchups</button>
</form>
</div>
<script>
function getLocation() {
 const status = document.getElementById("locationStatus");
 status.textContent = "Requesting location permission...";
 if (!navigator.geolocation) {
  status.textContent = "Geolocation is not supported by this browser.";
  return;
 }
 navigator.geolocation.getCurrentPosition(function(position) {
  document.getElementById("latitude").value = position.coords.latitude;
  document.getElementById("longitude").value = position.coords.longitude;
  status.textContent = "Location successfully added.";
 }, function(error) {
  status.textContent = "Location permission failed. Please allow location access in your browser.";
 }, {enableHighAccuracy:true, timeout:15000});
}
function toggleDay(day) {
 const checked = document.getElementById("day_" + day).checked;
 document.getElementById("times_" + day).style.display = checked ? "grid" : "none";
}
</script>
"""


# =========================================================
# 4. ROUTES
# =========================================================

@app.route("/")
def home():
    if current_user():
        return redirect(url_for("dashboard"))

    return page("Home", HOME)


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user():
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if len(username) < 3 or len(username) > 24 or len(password) < 8:
            flash(
                "Use a username of 3–24 characters and a password "
                "of at least 8 characters."
            )

        else:
            try:
                with db() as conn:
                    cur = conn.execute(
                        """
                        INSERT INTO users(
                            username,
                            password_hash,
                            created_at
                        )
                        VALUES(?,?,?)
                        """,
                        (
                            username,
                            generate_password_hash(password),
                            datetime.now().isoformat(timespec="seconds")
                        )
                    )

                    session["user_id"] = cur.lastrowid
                    session.permanent = True

                return redirect(url_for("dashboard"))

            except sqlite3.IntegrityError:
                flash("That username is already taken.")

    return page("Sign up", REGISTER)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        with db() as conn:
            found = conn.execute(
                "SELECT * FROM users WHERE username=?",
                (username,)
            ).fetchone()

        if found and check_password_hash(
            found["password_hash"],
            password
        ):
            session["user_id"] = found["id"]
            session.permanent = True
            return redirect(url_for("dashboard"))

        flash("Username or password was incorrect.")

    return page("Log in", LOGIN)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


@app.route("/dashboard")
def dashboard():
    user = current_user()

    if not user:
        return redirect(url_for("login"))

    with db() as conn:
        base_query = """
            SELECT m.*,
              CASE
                WHEN m.player_one=? THEN u2.username
                ELSE u1.username
              END AS opponent
            FROM matches m
            JOIN users u1 ON u1.id=m.player_one
            JOIN users u2 ON u2.id=m.player_two
            WHERE (m.player_one=? OR m.player_two=?)
        """

        matches = conn.execute(
            base_query
            + """
              AND m.status='scheduled'
              AND m.court_latitude IS NOT NULL
              AND m.court_longitude IS NOT NULL
              ORDER BY m.game_date,m.game_time
            """,
            (user["id"], user["id"], user["id"])
        ).fetchall()

        pending = conn.execute(
            base_query
            + """
              AND (
                m.status='pending_court'
                OR m.court_latitude IS NULL
                OR m.court_longitude IS NULL
              )
              ORDER BY m.game_date,m.game_time
            """,
            (user["id"], user["id"], user["id"])
        ).fetchall()

        schedule = conn.execute(
            """
            SELECT *
            FROM weekly_availability
            WHERE user_id=?
            ORDER BY weekday
            """,
            (user["id"],)
        ).fetchall()

        notifications = conn.execute(
            """
            SELECT *
            FROM notifications
            WHERE user_id=?
            ORDER BY id DESC
            LIMIT 15
            """,
            (user["id"],)
        ).fetchall()

        conn.execute(
            "UPDATE notifications SET is_read=1 WHERE user_id=?",
            (user["id"],)
        )

    return page(
        "Dashboard",
        DASHBOARD,
        matches=matches,
        pending=pending,
        schedule=schedule,
        notifications=notifications,
        days=DAYS
    )


@app.route("/availability", methods=["GET", "POST"])
def availability():
    user = current_user()

    if not user:
        return redirect(url_for("login"))

    existing = {}

    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM weekly_availability WHERE user_id=?",
            (user["id"],)
        ).fetchall()

        for row in rows:
            existing[DAYS[row["weekday"]]] = row

        saved_location = get_player_location(
            conn,
            user["id"]
        )

    radius = (
        saved_location["radius_miles"]
        if saved_location
        else 5
    )

    if request.method == "POST":

        try:
            latitude_input = request.form.get(
                "latitude", ""
            ).strip()

            longitude_input = request.form.get(
                "longitude", ""
            ).strip()

            if latitude_input and longitude_input:
                lat = float(latitude_input)
                lon = float(longitude_input)

            elif saved_location:
                lat = float(saved_location["latitude"])
                lon = float(saved_location["longitude"])

            else:
                raise ValueError(
                    "Please click 'Use my current location' before saving."
                )

            radius = float(
                request.form.get("radius", "5")
            )

            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Invalid coordinates.")

            if radius not in (2, 5, 10, 15, 25):
                raise ValueError("Invalid travel radius.")

            new_schedule = []

            for weekday in range(7):
                if request.form.get(f"day_{weekday}") == "on":

                    start = request.form.get(
                        f"start_{weekday}", ""
                    ).strip()

                    end = request.form.get(
                        f"end_{weekday}", ""
                    ).strip()

                    if not start or not end:
                        raise ValueError(
                            f"Please enter both times for {DAYS[weekday]}."
                        )

                    start_time = time.fromisoformat(start)
                    end_time = time.fromisoformat(end)

                    if start_time >= end_time:
                        raise ValueError(
                            f"Your {DAYS[weekday]} time window is invalid."
                        )

                    new_schedule.append(
                        (weekday, start, end)
                    )

            if not new_schedule:
                raise ValueError(
                    "Please select at least one available day."
                )

        except (ValueError, TypeError) as error:
            flash(
                str(error)
                or "Please check your location and availability."
            )
            return redirect(url_for("availability"))

        with db() as conn:
            conn.execute("""
                INSERT INTO player_locations(
                    user_id,
                    latitude,
                    longitude,
                    radius_miles,
                    updated_at
                )
                VALUES(?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    latitude=excluded.latitude,
                    longitude=excluded.longitude,
                    radius_miles=excluded.radius_miles,
                    updated_at=excluded.updated_at
            """, (
                user["id"],
                lat,
                lon,
                radius,
                datetime.now().isoformat(timespec="seconds")
            ))

            conn.execute(
                "DELETE FROM weekly_availability WHERE user_id=?",
                (user["id"],)
            )

            conn.executemany(
                """
                INSERT INTO weekly_availability(
                    user_id,
                    weekday,
                    start_time,
                    end_time
                )
                VALUES(?,?,?,?)
                """,
                [
                    (user["id"], weekday, start, end)
                    for weekday, start, end in new_schedule
                ]
            )

        flash("Your location and weekly availability have been saved.")

        try:
            count = find_matches_for_user(user["id"])

            if count:
                flash(
                    f"We found and scheduled {count} new matchup(s), "
                    f"each with an assigned court!"
                )
            else:
                flash(
                    "No new confirmed matchups yet. A game is only "
                    "scheduled when we find a public basketball court "
                    "within both players' travel radii and neither "
                    "player has an overlapping game."
                )

        except Exception as error:
            print("Matching error:", error)

            flash(
                "Your schedule was saved, but matchmaking encountered "
                "an error. Check the PythonAnywhere error log."
            )

        return redirect(url_for("dashboard"))

    return page(
        "Availability",
        AVAILABILITY,
        days=DAYS,
        existing=existing,
        radius=radius,
        has_location=bool(saved_location)
    )


# =========================================================
# 5. START THE APP
# =========================================================

init_db()

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        use_reloader=False
    )

