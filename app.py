
import math
import sqlite3
import secrets
from pathlib import Path
from datetime import datetime, date, time, timedelta

import requests
from flask import Flask, request, redirect, url_for, session, flash, render_template_string
from werkzeug.security import generate_password_hash, check_password_hash


# =========================================================
# 1. APP AND DATABASE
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

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=365)
app.config["SESSION_COOKIE_NAME"] = "hoops_login"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


def db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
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


# =========================================================
# 2. LOCATION AND COURT SEARCH
# =========================================================

def distance_miles(lat1, lon1, lat2, lon2):
    earth_radius = 3958.8

    lat1 = math.radians(lat1)
    lat2 = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2)
        * math.sin(delta_lon / 2) ** 2
    )

    return earth_radius * 2 * math.atan2(
        math.sqrt(a), math.sqrt(1 - a)
    )


def get_courts(lat1, lon1, lat2, lon2, radius1, radius2):
    """Find basketball courts that are not tagged as indoor or restricted."""
    midpoint_lat = (lat1 + lat2) / 2
    midpoint_lon = (lon1 + lon2) / 2

    # Search far enough to cover both players' individual travel areas.
    search_radius = int(
        max(
            distance_miles(lat1, lon1, midpoint_lat, midpoint_lon),
            distance_miles(lat2, lon2, midpoint_lat, midpoint_lon)
        ) * 1609.34
        + max(radius1, radius2) * 1609.34
    )

    # Search basketball-tagged features, including courts mapped as pitches
    # or playground facilities. Do not search generic parks or generic gyms:
    # neither guarantees that an outdoor basketball court is present.
    query = f"""
    [out:json][timeout:25];
    (
      nwr(around:{search_radius},{midpoint_lat},{midpoint_lon})
        ["sport"~"basketball",i];
      nwr(around:{search_radius},{midpoint_lat},{midpoint_lon})
        ["leisure"="pitch"]["sport"~"basketball",i];
      nwr(around:{search_radius},{midpoint_lat},{midpoint_lon})
        ["leisure"="playground"]["sport"~"basketball",i];
    );
    out center tags;
    """

    # Public Overpass servers. If one is busy or unavailable, try the next.
    overpass_servers = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.private.coffee/api/interpreter"
    ]

    elements = None
    last_error = None

    for server in overpass_servers:
        try:
            response = requests.post(
                server,
                data={"data": query},
                headers={"User-Agent": "1v1Hoops/1.1 (outdoor court search)"},
                timeout=6
            )
            response.raise_for_status()
            payload = response.json()
            elements = payload.get("elements", [])
            break
        except Exception as error:
            last_error = error
            print(f"Court search failed on {server}: {error}")

    if elements is None:
        print("All court search servers failed:", last_error)
        return []

    courts = []
    seen = set()

    for item in elements:
        tags = item.get("tags", {})

        # Reject facilities explicitly identified as indoor.
        if str(tags.get("indoor", "")).lower() in ("yes", "1", "true"):
            continue
        if str(tags.get("location", "")).lower() == "indoor":
            continue
        if str(tags.get("outdoor", "")).lower() in ("no", "0", "false"):
            continue
        if str(tags.get("building", "")).lower() in (
            "sports_hall", "gymnasium", "sports_centre"
        ):
            continue
        if str(tags.get("leisure", "")).lower() == "sports_centre":
            continue

        # Reject places explicitly marked private, members-only, or paid.
        access = str(tags.get("access", "")).lower()
        if access in ("private", "no", "customers", "members", "members_only"):
            continue
        if str(tags.get("fee", "")).lower() in ("yes", "required"):
            continue
        if str(tags.get("charge", "")).strip():
            continue

        if item.get("type") == "node":
            lat = item.get("lat")
            lon = item.get("lon")
        else:
            center = item.get("center", {})
            lat = center.get("lat")
            lon = center.get("lon")

        if lat is None or lon is None:
            continue

        # Only accept records actually tagged for basketball.
        sport_tags = str(tags.get("sport", "")).lower()
        if "basketball" not in sport_tags:
            continue

        name = tags.get("name") or tags.get("name:en")
        if not name:
            name = "Outdoor basketball court"

        key = (round(float(lat), 5), round(float(lon), 5))
        if key in seen:
            continue
        seen.add(key)

        distance1 = distance_miles(lat1, lon1, float(lat), float(lon))
        distance2 = distance_miles(lat2, lon2, float(lat), float(lon))

        # A court must be within BOTH players' selected travel radii.
        if distance1 <= radius1 and distance2 <= radius2:
            courts.append({
                "name": name,
                "lat": float(lat),
                "lon": float(lon),
                "distance1": distance1,
                "distance2": distance2,
                "combined": distance1 + distance2
            })

    courts.sort(
        key=lambda c: (c["combined"], max(c["distance1"], c["distance2"]))
    )

    print(f"Outdoor basketball court search found {len(courts)} eligible court(s).")
    return courts


# =========================================================
# 3. MATCHMAKING
# =========================================================

DAYS = [
    "Monday", "Tuesday", "Wednesday", "Thursday",
    "Friday", "Saturday", "Sunday"
]


def next_game_date(weekday):
    earliest = date.today() + timedelta(days=2)
    days_ahead = (weekday - earliest.weekday()) % 7
    return earliest + timedelta(days=days_ahead)


def find_matches_for_user(user_id):
    """Create matchups from overlapping schedules, even if court search fails."""
    with db() as conn:
        mine_location = conn.execute("""
            SELECT * FROM player_locations WHERE user_id=?
        """, (user_id,)).fetchone()

        mine_schedule = conn.execute("""
            SELECT * FROM weekly_availability WHERE user_id=?
        """, (user_id,)).fetchall()

        if not mine_location or not mine_schedule:
            return 0

        other_users = conn.execute("""
            SELECT u.id, u.username,
                   p.latitude, p.longitude, p.radius_miles
            FROM users u
            JOIN player_locations p ON p.user_id=u.id
            WHERE u.id != ?
        """, (user_id,)).fetchall()

        my_schedule = {row["weekday"]: row for row in mine_schedule}

    created = 0

    for other in other_users:
        with db() as conn:
            other_schedule = conn.execute("""
                SELECT * FROM weekly_availability WHERE user_id=?
            """, (other["id"],)).fetchall()

        other_schedule = {row["weekday"]: row for row in other_schedule}

        for weekday, mine in my_schedule.items():
            theirs = other_schedule.get(weekday)
            if not theirs:
                continue

            overlap_start = max(mine["start_time"], theirs["start_time"])
            overlap_end = min(mine["end_time"], theirs["end_time"])
            if overlap_start >= overlap_end:
                continue

            game_date = next_game_date(weekday)
            player_one, player_two = sorted((user_id, other["id"]))
            game_time = overlap_start

            # Do not schedule either player for two games on the same date.
            with db() as conn:
                already = conn.execute("""
                    SELECT 1 FROM matches
                    WHERE game_date=?
                      AND (player_one IN (?,?) OR player_two IN (?,?))
                    LIMIT 1
                """, (
                    game_date.isoformat(),
                    user_id, other["id"], user_id, other["id"]
                )).fetchone()

            if already:
                continue

            # Create the matchup first. Court lookup is optional and cannot
            # prevent players with compatible schedules from being matched.
            court_name = "Court to be arranged with your opponent"
            court_lat = None
            court_lon = None

            with db() as conn:
                try:
                    cursor = conn.execute("""
                        INSERT INTO matches (
                            player_one, player_two, game_date,
                            game_time, location, created_at,
                            status, court_latitude, court_longitude
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'scheduled', NULL, NULL)
                    """, (
                        player_one,
                        player_two,
                        game_date.isoformat(),
                        game_time,
                        court_name,
                        datetime.now().isoformat(timespec="seconds")
                    ))
                    match_id = cursor.lastrowid
                    created += 1
                except sqlite3.IntegrityError:
                    continue

            # Try to attach a nearby public outdoor basketball court.
            # If the external map service is blocked or unavailable, keep
            # the matchup and leave the court as to-be-arranged.
            try:
                courts = get_courts(
                    float(mine_location["latitude"]),
                    float(mine_location["longitude"]),
                    float(other["latitude"]),
                    float(other["longitude"]),
                    float(mine_location["radius_miles"]),
                    float(other["radius_miles"])
                )
                if courts:
                    court = courts[0]
                    court_name = court["name"]
                    court_lat = court["lat"]
                    court_lon = court["lon"]
                    with db() as conn:
                        conn.execute("""
                            UPDATE matches
                            SET location=?, court_latitude=?, court_longitude=?
                            WHERE id=?
                        """, (court_name, court_lat, court_lon, match_id))
            except Exception as error:
                print("Optional court lookup error; matchup kept:", error)

            game_day = game_date.strftime('%A, %B %d')
            if court_lat is not None:
                court_message = f"Court: {court_name}."
            else:
                court_message = (
                    "Court: not selected yet. Coordinate with your opponent "
                    "before the game."
                )

            notify(
                user_id,
                f"New matchup scheduled against {other['username']} "
                f"on {game_day} at {game_time}. {court_message}"
            )
            notify(
                other["id"],
                f"New matchup scheduled against you on "
                f"{game_day} at {game_time}. {court_message}"
            )

    return created


# =========================================================
# 4. PAGE DESIGN
# =========================================================

BASE = """
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} | 1v1 Hoops</title>
<style>
:root {
 --bg:#101511; --panel:#19221c; --panel2:#202c24;
 --line:#304034; --green:#b6f36b;
 --muted:#a7b4a8; --white:#f4f7f1;
}
* { box-sizing:border-box; }
body {
 margin:0; background:var(--bg); color:var(--white);
 font-family:Arial,sans-serif;
}
header {
 border-bottom:1px solid var(--line); padding:17px 22px;
 display:flex; justify-content:space-between;
 align-items:center; gap:15px;
}
.brand { font-size:21px; font-weight:900; }
.brand span { color:var(--green); }
nav a {
 color:var(--muted); text-decoration:none;
 margin-left:15px; font-size:14px;
}
nav a:hover { color:var(--green); }
main { width:min(940px,calc(100% - 30px)); margin:34px auto 70px; }
.hero {
 padding:30px; border:1px solid var(--line);
 border-radius:18px; background:linear-gradient(135deg,#1d2a20,#172019);
 margin-bottom:22px;
}
.eyebrow {
 color:var(--green); font-size:12px; font-weight:bold;
 letter-spacing:2px; text-transform:uppercase;
}
h1 { font-size:clamp(30px,6vw,46px); line-height:1.05; margin:12px 0; }
h2 { margin:0 0 15px; font-size:21px; }
p { color:var(--muted); line-height:1.55; }
.grid {
 display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr));
 gap:16px;
}
.card {
 background:var(--panel); border:1px solid var(--line);
 border-radius:15px; padding:21px; margin-bottom:17px;
}
label { display:block; color:var(--muted); font-size:13px; margin:12px 0 6px; }
input,select {
 width:100%; padding:11px; border-radius:9px;
 border:1px solid var(--line); background:#101711;
 color:var(--white); font-size:15px;
}
button,.button {
 display:inline-block; border:0; border-radius:9px;
 background:var(--green); color:#172014;
 padding:12px 17px; margin-top:15px;
 font-weight:bold; text-decoration:none; cursor:pointer;
}
button:hover,.button:hover { filter:brightness(1.08); }
.full { width:100%; }
.muted { color:var(--muted); }
.small { font-size:12px; }
.match { border-left:4px solid var(--green); }
.match-time { color:var(--green); font-weight:bold; font-size:18px; }
.notice {
 padding:12px 14px; border-radius:9px;
 background:var(--panel2); margin-bottom:15px;
}
.day-row {
 display:grid; grid-template-columns:110px 1fr 1fr;
 gap:10px; align-items:center; margin:12px 0;
}
.day-row input[type=checkbox] { width:auto; }
.day-name { font-weight:bold; }
hr { border:0; border-top:1px solid var(--line); margin:18px 0; }
@media(max-width:560px) {
 header { align-items:flex-start; flex-direction:column; }
 nav a { margin:0 12px 0 0; }
 .hero { padding:22px; }
 .day-row { grid-template-columns:85px 1fr 1fr; gap:6px; }
}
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
  {% for message in messages %}
   <div class="notice">{{ message }}</div>
  {% endfor %}
 {% endwith %}
 {{ content|safe }}
</main>
</body>
</html>
"""


def page(title, template, **kwargs):
    user = current_user()
    content = render_template_string(template, user=user, **kwargs)
    return render_template_string(
        BASE, title=title, user=user, content=content
    )


# =========================================================
# 5. PAGE CONTENT
# =========================================================

HOME = """
<section class="hero">
 <div class="eyebrow">Find your next opponent</div>
 <h1>Make your next<br>game happen.</h1>
 <p>Set your weekly availability. We'll find another player,
 schedule a future matchup, and help you arrange a nearby basketball court.</p>
 <a class="button" href="{{ url_for('register') }}">Get on the court</a>
</section>
<div class="grid">
 <section class="card">
  <h2>01 · Set your schedule</h2>
  <p>Tell us which days and times you typically play.</p>
 </section>
 <section class="card">
  <h2>02 · Find your matchup</h2>
  <p>We look for players with overlapping weekly availability.</p>
 </section>
 <section class="card">
  <h2>03 · Meet at a court</h2>
  <p>We suggest a nearby court when map data is available; otherwise, players can agree on one.</p>
 </section>
</div>
"""

REGISTER = """
<div class="card" style="max-width:460px;margin:auto">
<h2>Create your player account</h2>
<form method="post">
 <label>Username</label>
 <input name="username" required minlength="3" maxlength="24"
        autocomplete="username">
 <label>Password</label>
 <input type="password" name="password" required minlength="8"
        autocomplete="new-password">
 <button class="full">Create account</button>
</form>
<p class="small">Already registered?
<a href="{{ url_for('login') }}" style="color:var(--green)">Log in</a></p>
</div>
"""

LOGIN = """
<div class="card" style="max-width:460px;margin:auto">
<h2>Welcome back</h2>
<form method="post">
 <label>Username</label>
 <input name="username" required autocomplete="username">
 <label>Password</label>
 <input type="password" name="password" required
        autocomplete="current-password">
 <button class="full">Log in</button>
</form>
<p class="small">New here?
<a href="{{ url_for('register') }}" style="color:var(--green)">Create an account</a></p>
</div>
"""

DASHBOARD = """
<section class="hero">
 <div class="eyebrow">Player dashboard</div>
 <h1>Welcome,<br>{{ user.username }}.</h1>
 <p>Your weekly schedule helps us find players and arrange games
 in advance.</p>
 <a class="button" href="{{ url_for('availability') }}">Edit my availability</a>
</section>

<div class="card">
 <h2>Your scheduled games</h2>
 {% if matches %}
  {% for m in matches %}
   <div class="card match">
    <div class="match-time">
     {{ m.game_date }} · {{ m.game_time }}
    </div>
    <h2 style="margin:8px 0">You vs. {{ m.opponent }}</h2>
    <p><strong>Court:</strong> {{ m.location }}</p>
    {% if m.court_latitude is none or m.court_longitude is none %}
     <p class="small">No court has been selected automatically. Please coordinate with your opponent before heading out.</p>
    {% endif %}
    {% if m.court_latitude is not none and m.court_longitude is not none %}
     <a target="_blank"
        href="https://www.openstreetmap.org/?mlat={{ m.court_latitude }}&mlon={{ m.court_longitude }}#map=17/{{ m.court_latitude }}/{{ m.court_longitude }}"
        style="color:var(--green)">View court map</a>
    {% endif %}
    <p class="small">Scheduled at least 48 hours in advance.</p>
   </div>
  {% endfor %}
 {% else %}
  <p>No scheduled games yet. Add your weekly availability to enter
  the matchmaking pool.</p>
 {% endif %}
</div>

<div class="card">
 <h2>Your weekly availability</h2>
 {% if schedule %}
  {% for s in schedule %}
   <p><strong>{{ days[s.weekday] }}</strong> ·
   {{ s.start_time }}–{{ s.end_time }}</p>
  {% endfor %}
 {% else %}
  <p>You haven't set your weekly availability yet.</p>
 {% endif %}
</div>

<div class="card">
 <h2>Notifications</h2>
 {% if notifications %}
  {% for n in notifications %}
   <p>{{ n.message }}<br>
   <span class="small muted">{{ n.created_at }}</span></p>
   <hr>
  {% endfor %}
 {% else %}
  <p>No new notifications.</p>
 {% endif %}
</div>
"""

AVAILABILITY = """
<div class="card">
<h2>Your location and travel radius</h2>
<p>Allow location access so we can find courts near you.
Your exact coordinates are used for matching and are not displayed
to other players.</p>

<form method="post" id="availabilityForm">
 <input type="hidden" name="latitude" id="latitude">
 <input type="hidden" name="longitude" id="longitude">

 <button type="button" onclick="getLocation()" class="full">
  Use my current location
 </button>
 <p id="locationStatus" class="small muted">
  {% if has_location %}Your previously saved location will be used unless you update it.{% else %}Location has not been provided yet.{% endif %}
 </p>

 <label>Maximum travel distance</label>
 <select name="radius" required>
  <option value="2" {% if radius == 2 %}selected{% endif %}>2 miles</option>
  <option value="5" {% if radius == 5 %}selected{% endif %}>5 miles</option>
  <option value="10" {% if radius == 10 %}selected{% endif %}>10 miles</option>
  <option value="15" {% if radius == 15 %}selected{% endif %}>15 miles</option>
  <option value="25" {% if radius == 25 %}selected{% endif %}>25 miles</option>
 </select>

 <hr>
 <h2>Typical weekly availability</h2>
 <p>Select the days you can usually play. Enter one time window
 for each selected day.</p>

 {% for day in days %}
 <div class="day-row">
  <div class="day-name">{{ day }}</div>
  <input type="checkbox" name="day_{{ loop.index0 }}"
         id="day_{{ loop.index0 }}"
         {% if day in existing %}checked{% endif %}
         onchange="toggleDay({{ loop.index0 }})">
  <span class="small muted">Available</span>
 </div>
 <div class="day-row" id="times_{{ loop.index0 }}"
      style="{% if day not in existing %}display:none{% endif %}">
  <input type="time" name="start_{{ loop.index0 }}"
         value="{{ existing[day].start_time if day in existing else '17:00' }}">
  <input type="time" name="end_{{ loop.index0 }}"
         value="{{ existing[day].end_time if day in existing else '19:00' }}">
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

 navigator.geolocation.getCurrentPosition(
  function(position) {
   document.getElementById("latitude").value =
    position.coords.latitude;
   document.getElementById("longitude").value =
    position.coords.longitude;
   status.textContent = "Location successfully added.";
  },
  function(error) {
   status.textContent =
    "Location permission failed. Please allow location access in your browser.";
  },
  {enableHighAccuracy:true, timeout:15000}
 );
}

function toggleDay(day) {
 const checked = document.getElementById("day_" + day).checked;
 document.getElementById("times_" + day).style.display =
  checked ? "grid" : "none";
}
</script>
"""


# =========================================================
# 6. ROUTES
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
            flash("Use a username of 3–24 characters and a password of at least 8 characters.")
        else:
            try:
                with db() as conn:
                    cur = conn.execute("""
                        INSERT INTO users(username,password_hash,created_at)
                        VALUES(?,?,?)
                    """, (
                        username,
                        generate_password_hash(password),
                        datetime.now().isoformat(timespec="seconds")
                    ))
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

        if found and check_password_hash(found["password_hash"], password):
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
        matches = conn.execute("""
            SELECT m.*,
              CASE WHEN m.player_one=?
                   THEN u2.username ELSE u1.username END AS opponent
            FROM matches m
            JOIN users u1 ON u1.id=m.player_one
            JOIN users u2 ON u2.id=m.player_two
            WHERE m.player_one=? OR m.player_two=?
            ORDER BY m.game_date, m.game_time
        """, (user["id"], user["id"], user["id"])).fetchall()

        schedule = conn.execute("""
            SELECT * FROM weekly_availability
            WHERE user_id=? ORDER BY weekday
        """, (user["id"],)).fetchall()

        notifications = conn.execute("""
            SELECT * FROM notifications
            WHERE user_id=?
            ORDER BY id DESC LIMIT 15
        """, (user["id"],)).fetchall()

        conn.execute("""
            UPDATE notifications SET is_read=1 WHERE user_id=?
        """, (user["id"],))

    return page(
        "Dashboard",
        DASHBOARD,
        matches=matches,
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
        rows = conn.execute("""
            SELECT * FROM weekly_availability WHERE user_id=?
        """, (user["id"],)).fetchall()

        for row in rows:
            existing[DAYS[row["weekday"]]] = row

        saved_location = conn.execute("""
            SELECT * FROM player_locations WHERE user_id=?
        """, (user["id"],)).fetchone()

    radius = saved_location["radius_miles"] if saved_location else 5

    if request.method == "POST":
        try:
            latitude_input = request.form.get("latitude", "").strip()
            longitude_input = request.form.get("longitude", "").strip()

            # Use newly provided coordinates, or reuse saved coordinates.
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

            radius = float(request.form.get("radius", "5"))

            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Invalid coordinates.")

            if radius not in (2, 5, 10, 15, 25):
                raise ValueError("Invalid travel radius.")

            new_schedule = []

            for weekday in range(7):
                if request.form.get(f"day_{weekday}") == "on":
                    start = request.form.get(f"start_{weekday}", "").strip()
                    end = request.form.get(f"end_{weekday}", "").strip()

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

                    new_schedule.append((weekday, start, end))

            if not new_schedule:
                raise ValueError(
                    "Please select at least one available day."
                )

        except (ValueError, TypeError) as error:
            flash(str(error) or "Please check your location and availability.")
            return redirect(url_for("availability"))

        with db() as conn:
            conn.execute("""
                INSERT INTO player_locations
                (user_id, latitude, longitude, radius_miles, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    latitude=excluded.latitude,
                    longitude=excluded.longitude,
                    radius_miles=excluded.radius_miles,
                    updated_at=excluded.updated_at
            """, (
                user["id"], lat, lon, radius,
                datetime.now().isoformat(timespec="seconds")
            ))

            conn.execute(
                "DELETE FROM weekly_availability WHERE user_id=?",
                (user["id"],)
            )

            conn.executemany("""
                INSERT INTO weekly_availability
                (user_id, weekday, start_time, end_time)
                VALUES (?, ?, ?, ?)
            """, [
                (user["id"], weekday, start, end)
                for weekday, start, end in new_schedule
            ])

        flash("Your location and weekly availability have been saved.")

        try:
            count = find_matches_for_user(user["id"])

            if count:
                flash(f"We found and scheduled {count} new matchup(s)!")
            else:
                flash(
                    "No new matchups yet. Your schedule is saved and "
                    "we'll look for compatible players."
                )

        except Exception as error:
            print("Matching error:", error)
            flash(
                "Your schedule was saved, but court matching encountered "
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
# 7. START THE APP
# =========================================================

init_db()

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
        use_reloader=False
    )


