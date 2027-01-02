from pathlib import Path
import json
import os
import re
import secrets
import sqlite3
import traceback
from functools import wraps
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import smtplib
from uuid import uuid4
from io import BytesIO

import joblib
import pandas as pd

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, g, send_file
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
)

# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(env_path: Path):
    """Load simple KEY=VALUE pairs from a local .env file without overriding existing env vars."""
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
    except OSError:
        pass


_load_env_file(BASE_DIR / ".env")
LISTINGS_FILE = BASE_DIR / "property_listings.csv"
DATABASE = BASE_DIR / "houseprice_users.db"
AVNESTER_URL = "https://api.avnester.com/public/v1/search_properties"

RENTAL_UPLOAD_DIR = BASE_DIR / "static" / "uploads" / "rentals"
RENTAL_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

USD_TO_INR = 90.0
SUPPORTED_CITIES = ("Chennai", "Coimbatore")

REQUIRED_COLUMNS = [
    "title", "location", "price", "bedrooms", "bathrooms",
    "area_sqft", "image_url", "source", "verified_date", "listing_url",
]


# ---------------------------------------------------------
# DATABASE
# ---------------------------------------------------------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DATABASE) as db:
        db.execute("PRAGMA foreign_keys = ON")

        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        columns = [
            row[1] for row in db.execute("PRAGMA table_info(users)")
        ]

        if "phone" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN phone TEXT")

        if "is_verified" not in columns:
            db.execute("ALTER TABLE users ADD COLUMN is_verified INTEGER NOT NULL DEFAULT 1")

        db.execute("""
            CREATE TABLE IF NOT EXISTS saved_properties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                listing_key TEXT NOT NULL,
                property_json TEXT NOT NULL,
                saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, listing_key),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS rental_properties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                location TEXT NOT NULL,
                description TEXT,
                monthly_rent REAL NOT NULL,
                bedrooms INTEGER NOT NULL,
                bathrooms INTEGER NOT NULL,
                area_sqft REAL NOT NULL,
                image_filename TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(owner_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS rental_visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                property_id INTEGER NOT NULL,
                visitor_id INTEGER NOT NULL,
                visit_date TEXT NOT NULL,
                visit_time TEXT NOT NULL,
                message TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(property_id) REFERENCES rental_properties(id)
                    ON DELETE CASCADE,
                FOREIGN KEY(visitor_id) REFERENCES users(id)
                    ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS live_property_visits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                visitor_id INTEGER NOT NULL,
                property_title TEXT NOT NULL,
                property_location TEXT NOT NULL,
                listing_url TEXT,
                visit_date TEXT NOT NULL,
                visit_time TEXT NOT NULL,
                message TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(visitor_id) REFERENCES users(id)
                    ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS prediction_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                city TEXT NOT NULL,
                area REAL NOT NULL,
                bedrooms INTEGER NOT NULL,
                bathrooms INTEGER NOT NULL,
                price_per_sqft REAL NOT NULL,
                predicted_price REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id)
                    ON DELETE CASCADE
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_type TEXT NOT NULL CHECK(account_type IN ('user', 'admin')),
                account_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS email_verification_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                expires_at TEXT NOT NULL,
                used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)

        db.commit()


init_db()


# ---------------------------------------------------------
# LOAD USER AND ADMIN SESSIONS
# ---------------------------------------------------------

@app.before_request
def load_logged_in_user():
    user_id = session.get("user_id")
    g.user = None

    if user_id is not None:
        g.user = get_db().execute(
            """
            SELECT id, name, email, phone, created_at
            FROM users
            WHERE id = ?
            """,
            (user_id,),
        ).fetchone()

        if g.user is None:
            session.pop("user_id", None)


@app.before_request
def load_logged_in_admin():
    admin_id = session.get("admin_id")
    g.admin = None

    if admin_id is not None:
        g.admin = get_db().execute(
            """
            SELECT id, name, email
            FROM admins
            WHERE id = ?
            """,
            (admin_id,),
        ).fetchone()

        if g.admin is None:
            session.pop("admin_id", None)


# ---------------------------------------------------------
# ADMIN ACCOUNT CREATION
# ---------------------------------------------------------

def create_admin_account():
    import getpass

    email = input("Admin email: ").strip().lower()
    name = input("Admin name: ").strip()
    password = getpass.getpass("Create admin password: ")

    if not email or not name or not password:
        print("All fields are required.")
        return

    if len(password) < 8:
        print("Password must contain at least 8 characters.")
        return

    with sqlite3.connect(DATABASE) as db:
        existing = db.execute(
            "SELECT id FROM admins WHERE email = ?",
            (email,),
        ).fetchone()

        if existing:
            print("Admin account already exists.")
            return

        db.execute(
            """
            INSERT INTO admins (name, email, password_hash)
            VALUES (?, ?, ?)
            """,
            (name, email, generate_password_hash(password)),
        )
        db.commit()

    print("Admin account created successfully.")


# ---------------------------------------------------------
# AUTHENTICATION DECORATORS
# ---------------------------------------------------------

def admin_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if getattr(g, "admin", None) is None:
            flash("Please log in to continue.", "info")
            return redirect(url_for("login"))
        return view(**kwargs)
    return wrapped_view


@app.context_processor
def inject_user():
    return {
        "current_user": getattr(g, "user", None),
        "current_admin": getattr(g, "admin", None),
    }


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if getattr(g, "user", None) is None:
            flash("Please log in to continue.", "info")
            return redirect(url_for("login", next=request.path))
        return view(**kwargs)
    return wrapped_view


# ---------------------------------------------------------
# CURRENCY
# ---------------------------------------------------------

def to_inr(amount):
    return float(amount) * USD_TO_INR


def format_inr(amount):
    value = int(round(float(amount)))
    sign = "-" if value < 0 else ""
    digits = str(abs(value))

    if len(digits) <= 3:
        grouped = digits
    else:
        last_three = digits[-3:]
        remaining = digits[:-3]
        groups = []

        while remaining:
            groups.insert(0, remaining[-2:])
            remaining = remaining[:-2]

        grouped = ",".join(groups + [last_three])

    return f"{sign}\u20B9{grouped}"


app.jinja_env.filters["inr"] = format_inr


# ---------------------------------------------------------
# HISTORICAL ML MODEL AND DATA
# ---------------------------------------------------------

model = None
model_error = None

try:
    model = joblib.load(BASE_DIR / "house_price_pipeline.pkl")
except Exception as exc:
    model_error = str(exc)
    app.logger.warning("Historical ML model unavailable: %s", exc)


train_df = pd.read_csv(BASE_DIR / "train.csv")
X_reference = train_df.drop(["SalePrice", "Id"], axis=1)

default_values = {}

for column in X_reference.columns:
    if pd.api.types.is_numeric_dtype(X_reference[column]):
        default_values[column] = X_reference[column].median()
    else:
        mode_values = X_reference[column].mode(dropna=True)
        default_values[column] = (
            mode_values.iloc[0] if not mode_values.empty else "Unknown"
        )

prices_usd = train_df["SalePrice"].dropna()

price_bins_usd = [
    0, 100000, 150000, 200000, 250000, 300000, 400000, float("inf")
]

price_labels = [
    "<\u20B990 L", "\u20B990 L\u20131.35 Cr",
    "\u20B91.35\u20131.8 Cr", "\u20B91.8\u20132.25 Cr",
    "\u20B92.25\u20132.7 Cr", "\u20B92.7\u20133.6 Cr",
    "\u20B93.6 Cr+",
]

price_counts = pd.cut(
    prices_usd,
    bins=price_bins_usd,
    labels=price_labels,
    right=False,
).value_counts(sort=False).tolist()

metrics = {
    "records": int(len(train_df)),
    "features": int(len(X_reference.columns)),
    "average": to_inr(prices_usd.mean()),
    "median": to_inr(prices_usd.median()),
    "minimum": to_inr(prices_usd.min()),
    "maximum": to_inr(prices_usd.max()),
    "avg_area": float(train_df["GrLivArea"].median()),
    "bedrooms": int(train_df["BedroomAbvGr"].median()),
    "bathrooms": int(train_df["FullBath"].median()),
}

model_performance = {
    "mae": to_inr(17284.64),
    "r2": 89.37,
    "model_name": "Random Forest Regressor",
}


# ---------------------------------------------------------
# HELPERS
# ---------------------------------------------------------

def safe_http_url(value):
    value = str(value or "").strip()
    parsed = urlparse(value)

    return (
        value
        if parsed.scheme in ("http", "https") and parsed.netloc
        else ""
    )


def allowed_image(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower()
        in ALLOWED_IMAGE_EXTENSIONS
    )


def load_property_listings():
    if not LISTINGS_FILE.exists():
        return [], None

    try:
        df = pd.read_csv(LISTINGS_FILE)
        missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]

        if missing:
            return [], "CSV is missing columns: " + ", ".join(missing)

        df = df.fillna("")
        listings = []

        for _, row in df.iterrows():
            try:
                price = float(row["price"])
                area = float(row["area_sqft"])
                bedrooms = int(float(row["bedrooms"]))
                bathrooms = int(float(row["bathrooms"]))

                if price <= 0 or area <= 0:
                    continue

                listings.append({
                    "title": str(row["title"]),
                    "location": str(row["location"]),
                    "price": price,
                    "bedrooms": bedrooms,
                    "bathrooms": bathrooms,
                    "area_sqft": area,
                    "image_url": safe_http_url(row["image_url"]),
                    "source": str(row["source"]),
                    "verified_date": str(row["verified_date"]),
                    "listing_url": safe_http_url(row["listing_url"]),
                    "verification_note": "",
                })

            except (ValueError, TypeError):
                continue

        return listings, None

    except Exception:
        app.logger.exception("Could not read property listings CSV")
        return [], "Unable to read the property CSV file."


def extract_api_listings(payload):
    if isinstance(payload, list):
        return payload

    if not isinstance(payload, dict):
        return []

    for key in ("listings", "properties", "results", "items"):
        if isinstance(payload.get(key), list):
            return payload[key]

    for parent in ("data", "result", "response"):
        child = payload.get(parent)

        if isinstance(child, list):
            return child

        if isinstance(child, dict):
            for key in ("listings", "properties", "results", "items"):
                if isinstance(child.get(key), list):
                    return child[key]

    return []


def fetch_avnester_properties(
    city, locality, transaction_type, property_type,
    bedrooms, min_price, max_price, limit
):
    body = {
        "city": city or "Chennai",
        "transactionType": transaction_type or "sale",
        "limit": limit,
    }

    if locality:
        body["locality"] = locality
    if property_type:
        body["propertyType"] = property_type
    if bedrooms:
        body["bedrooms"] = bedrooms
    if min_price:
        body["minPrice"] = min_price
    if max_price:
        body["maxPrice"] = max_price

    api_request = Request(
        AVNESTER_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    with urlopen(api_request, timeout=18) as response:
        payload = json.loads(response.read().decode("utf-8"))

    listings = []

    for item in extract_api_listings(payload):
        if not isinstance(item, dict):
            continue

        city_name = item.get("city") or city or ""
        locality_name = item.get("locality") or ""
        location = ", ".join(
            p for p in (locality_name, city_name) if p
        )

        verification = item.get("verification") or {}
        if not isinstance(verification, dict):
            verification = {}

        caveats = item.get("caveats") or verification.get("caveats") or []

        if isinstance(caveats, str):
            caveats = [caveats]

        verification_note = ", ".join(
            str(x).replace("_", " ") for x in caveats
        )

        if not verification_note:
            verification_note = (
                "Check the original source before relying on this listing."
            )

        try:
            price = float(item.get("price"))
            area = float(
                item.get("carpetAreaSqft")
                or item.get("areaSqft")
                or item.get("builtUpAreaSqft")
                or 0
            )
        except (TypeError, ValueError):
            continue

        if price <= 0:
            continue

        bhk = item.get("bhk")
        bathrooms = item.get("bathrooms")

        listings.append({
            "title": item.get("title") or "Property listing",
            "location": location or item.get("location") or city_name,
            "price": price,
            "bedrooms": bhk if bhk not in (None, "") else "N/A",
            "bathrooms": bathrooms if bathrooms not in (None, "") else "N/A",
            "area_sqft": area if area > 0 else "Not provided",
            "image_url": safe_http_url(
                item.get("imageThumbnailUrl") or item.get("imageUrl")
            ),
            "source": item.get("attribution") or "AVnester",
            "verified_date": (
                verification.get("lastVerifiedAt")
                or item.get("verifiedAt")
                or "Not provided"
            ),
            "listing_url": safe_http_url(
                item.get("sourceUrl") or item.get("url")
            ),
            "verification_note": verification_note,
        })

    total = payload.get("total") if isinstance(payload, dict) else None

    if (
        total is None
        and isinstance(payload, dict)
        and isinstance(payload.get("data"), dict)
    ):
        total = payload["data"].get("total")

    attribution = (
        payload.get("attribution", "AVnester")
        if isinstance(payload, dict)
        else "AVnester"
    )

    handoff_url = (
        safe_http_url(payload.get("handoffUrl"))
        if isinstance(payload, dict)
        else ""
    )

    return listings, total, attribution, handoff_url


def get_city_market_snapshot(city):
    try:
        listings, total, attribution, handoff_url = (
            fetch_avnester_properties(
                city, "", "sale", "", "", "", "", 20
            )
        )

        valid_prices = []
        price_per_sqft = []

        for item in listings:
            try:
                price = float(item.get("price", 0))
                area = float(item.get("area_sqft", 0))

                if price > 0:
                    valid_prices.append(price)

                if price > 0 and area > 0:
                    price_per_sqft.append(price / area)

            except (TypeError, ValueError):
                continue

        return {
            "city": city,
            "count": len(valid_prices),
            "average": (
                float(pd.Series(valid_prices).mean())
                if valid_prices else None
            ),
            "median": (
                float(pd.Series(valid_prices).median())
                if valid_prices else None
            ),
            "minimum": min(valid_prices) if valid_prices else None,
            "maximum": max(valid_prices) if valid_prices else None,
            "rate": (
                float(pd.Series(price_per_sqft).median())
                if price_per_sqft else None
            ),
            "error": (
                None if valid_prices
                else "No live sale price data is currently available."
            ),
            "attribution": attribution,
            "total": total,
            "handoff_url": handoff_url,
        }

    except Exception:
        app.logger.exception(
            "Could not retrieve live market prices for %s", city
        )

        return {
            "city": city,
            "count": 0,
            "average": None,
            "median": None,
            "minimum": None,
            "maximum": None,
            "rate": None,
            "error": "Live market data is temporarily unavailable.",
            "attribution": "AVnester",
            "total": 0,
            "handoff_url": "",
        }


def rental_row_to_dict(row):
    item = dict(row)
    item["image_url"] = url_for(
        "static",
        filename="uploads/rentals/" + item.pop("image_filename"),
    )
    return item


# ---------------------------------------------------------
# LANDING PAGE
# ---------------------------------------------------------

@app.route("/")
def landing():
    return render_template("landing.html")


# ---------------------------------------------------------
# USER DASHBOARD AND PRICE PREDICTION
# ---------------------------------------------------------

@app.route("/dashboard", methods=["GET", "POST"])
@app.route("/predict", methods=["GET", "POST"])
@login_required
def home():
    prediction = None
    prediction_city = "Chennai"
    prediction_rate = None
    error = None
    submitted = None

    if request.method == "POST":
        prediction_city = request.form.get(
            "city", "Chennai"
        ).strip()
    else:
        prediction_city = request.args.get(
            "marketCity",
            request.args.get("city", "Chennai"),
        ).strip()

    if prediction_city not in SUPPORTED_CITIES:
        prediction_city = "Chennai"

    market_stats = get_city_market_snapshot(prediction_city)
    prediction_rate = market_stats["rate"]

    if request.method == "POST":
        try:
            area = float(request.form.get("area", ""))
            bedrooms = int(request.form.get("bedrooms", ""))
            bathrooms = int(request.form.get("bathrooms", ""))

            if not 300 <= area <= 10000:
                raise ValueError(
                    "Living area should be between 300 and 10,000 sq ft."
                )

            if not (0 <= bedrooms <= 10 and 0 <= bathrooms <= 8):
                raise ValueError(
                    "Please enter a valid number of bedrooms and bathrooms."
                )

            if prediction_rate is None:
                raise ValueError(
                    "Current price data is unavailable for this city. "
                    "Please try again later."
                )

            prediction = area * prediction_rate

            get_db().execute(
                """
                INSERT INTO prediction_history (
                    user_id, city, area, bedrooms, bathrooms,
                    price_per_sqft, predicted_price
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    g.user["id"],
                    prediction_city,
                    area,
                    bedrooms,
                    bathrooms,
                    prediction_rate,
                    prediction,
                ),
            )
            get_db().commit()

            submitted = {
                "area": area,
                "bedrooms": bedrooms,
                "bathrooms": bathrooms,
            }

        except (ValueError, KeyError) as exc:
            error = str(exc) or "Please enter valid property details."

        except Exception:
            app.logger.exception("Price estimation failed")
            error = "Price estimation could not be completed."

    rent_city = request.args.get(
        "rentCity", prediction_city
    ).strip()

    if rent_city not in SUPPORTED_CITIES:
        rent_city = prediction_city

    rent_listings = []
    rent_total = 0
    rent_error = None
    rent_attribution = "AVnester"
    rent_handoff_url = ""

    try:
        (
            rent_listings,
            rent_total,
            rent_attribution,
            rent_handoff_url,
        ) = fetch_avnester_properties(
            rent_city, "", "rent", "", "", "", "", 20
        )

        rent_listings = [
            x for x in rent_listings if x.get("image_url")
        ][:6]

    except Exception:
        app.logger.exception(
            "Rental listings could not be processed"
        )
        rent_error = "Live rental listings are temporarily unavailable."

    target_template = (
        "predict.html"
        if request.path == "/predict" or request.method == "POST"
        else "index.html"
    )

    return render_template(
        target_template,
        metrics=metrics,
        model_performance=model_performance,
        price_labels=price_labels,
        price_counts=price_counts,
        market_stats=market_stats,
        market_city=prediction_city,
        prediction=prediction,
        prediction_city=prediction_city,
        prediction_rate=prediction_rate,
        error=error,
        submitted=submitted,
        rent_listings=rent_listings,
        rent_city=rent_city,
        rent_total=rent_total,
        rent_error=rent_error,
        rent_attribution=rent_attribution,
        rent_handoff_url=rent_handoff_url,
    )


# ---------------------------------------------------------
# INVESTMENT CALCULATOR
# ---------------------------------------------------------

@app.route("/investment-calculator", methods=["GET", "POST"])
@login_required
def investment_calculator():
    result = None
    error = None

    if request.method == "POST":
        try:
            property_price = float(request.form.get("property_price", 0))
            monthly_rent = float(request.form.get("monthly_rent", 0))

            if property_price <= 0 or monthly_rent < 0:
                raise ValueError

            annual_rent = monthly_rent * 12
            rental_yield = (annual_rent / property_price) * 100

            result = {
                "property_price": property_price,
                "monthly_rent": monthly_rent,
                "annual_rent": annual_rent,
                "rental_yield": rental_yield,
            }

        except (ValueError, TypeError):
            error = "Please enter valid numeric values."

    return render_template(
        "investment_calculator.html",
        result=result,
        error=error,
    )


# ---------------------------------------------------------
# PREDICTION HISTORY
# ---------------------------------------------------------

@app.route("/prediction-history")
@login_required
def prediction_history():
    history = get_db().execute(
        """
        SELECT city, area, bedrooms, bathrooms, price_per_sqft,
               predicted_price, created_at
        FROM prediction_history
        WHERE user_id = ?
        ORDER BY id DESC
        """,
        (g.user["id"],),
    ).fetchall()

    return render_template(
        "prediction_history.html",
        history=history,
    )


# ---------------------------------------------------------
# DOWNLOAD PREDICTION REPORT
# ---------------------------------------------------------

@app.route("/download-prediction-report")
@login_required
def download_prediction_report():
    record = get_db().execute(
        """
        SELECT city, area, bedrooms, bathrooms,
               price_per_sqft, predicted_price, created_at
        FROM prediction_history
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 1
        """,
        (g.user["id"],),
    ).fetchone()

    if record is None:
        flash("Please calculate a property price before downloading.")
        return redirect(url_for("home"))

    buffer = BytesIO()

    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=45,
        leftMargin=45,
        topMargin=45,
        bottomMargin=45,
    )

    styles = getSampleStyleSheet()
    content = []

    content.append(Paragraph(
        "HousePrice AI - Property Price Report",
        styles["Title"]
    ))
    content.append(Spacer(1, 20))

    report_data = [
        ["Property Detail", "Value"],
        ["City", str(record["city"])],
        ["Area", f'{record["area"]:,.0f} sq.ft.'],
        ["Bedrooms", str(record["bedrooms"])],
        ["Bathrooms", str(record["bathrooms"])],
        ["Price per sq.ft.", f'Rs. {record["price_per_sqft"]:,.2f}'],
        ["Estimated Price", f'Rs. {record["predicted_price"]:,.2f}'],
        ["Prediction Date", str(record["created_at"])],
    ]

    report_table = Table(report_data, colWidths=[210, 270])
    report_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0b2852")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("PADDING", (0, 0), (-1, -1), 9),
        ("BACKGROUND", (0, 1), (-1, -1), colors.whitesmoke),
    ]))

    content.append(report_table)
    content.append(Spacer(1, 20))

    content.append(Paragraph(
        "Disclaimer: This is an indicative listing-based estimate, "
        "not a formal property valuation. Actual prices may vary.",
        styles["BodyText"]
    ))

    document.build(content)
    buffer.seek(0)

    return send_file(
        buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name="HousePrice_AI_Prediction_Report.pdf",
    )


# ---------------------------------------------------------
# REGISTER
# ---------------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if getattr(g, "admin", None):
        return redirect(url_for("admin_dashboard"))

    if getattr(g, "user", None):
        return redirect("/dashboard")

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(name) < 2:
            flash(
                "Please enter your name (at least 2 characters).",
                "error",
            )

        elif not re.fullmatch(
            r"[A-Za-z0-9._%+-]+@gmail\.com", email
        ):
            flash(
                "Please enter a valid Gmail address ending with @gmail.com.",
                "error",
            )

        elif phone and not re.fullmatch(r"[0-9]{10}", phone):
            flash(
                "Please enter a valid 10-digit mobile number.",
                "error",
            )

        elif len(password) < 8:
            flash(
                "Password must contain at least 8 characters.",
                "error",
            )

        elif password != confirm_password:
            flash("Passwords do not match.", "error")

        else:
            try:
                cursor = get_db().execute(
                    """
                    INSERT INTO users (name, email, phone, password_hash, is_verified)
                    VALUES (?, ?, ?, ?, 0)
                    """,
                    (
                        name,
                        email,
                        phone or None,
                        generate_password_hash(password),
                    ),
                )

                get_db().commit()
                new_user_id = cursor.lastrowid

                if smtp_is_configured():
                    raw_token = _create_verification_token(get_db(), new_user_id)
                    verify_url = url_for("verify_email", token=raw_token, _external=True)
                    try:
                        send_verification_email(email, name, verify_url)
                        flash(
                            "Account created! Please check your Gmail inbox (and Spam/Junk folder) "
                            "and click the verification link before logging in.",
                            "success",
                        )
                    except Exception:
                        app.logger.exception("Failed to send verification email")
                        flash(
                            "Account created, but the verification email could not be sent. "
                            "Please check your SMTP configuration.",
                            "error",
                        )
                else:
                    flash(
                        "Account created, but SMTP email is not configured on this server. "
                        "Configure .env to send verification emails.",
                        "warning",
                    )

                return redirect(url_for("login"))

            except sqlite3.IntegrityError:
                flash(
                    "This Gmail address already has an account. "
                    "Please log in.",
                    "error",
                )

    return render_template("register.html")


# ---------------------------------------------------------
# UNIFIED LOGIN - ADMIN AND USER
# ---------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if getattr(g, "admin", None):
        return redirect(url_for("admin_dashboard"))

    if getattr(g, "user", None):
        return redirect("/dashboard")

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        login_type = request.form.get("login_type", "user")

        db = get_db()

        if login_type == "admin":
            admin = db.execute(
                "SELECT * FROM admins WHERE email = ?",
                (email,),
            ).fetchone()

            if admin and check_password_hash(
                admin["password_hash"], password
            ):
                session.clear()
                session["admin_id"] = admin["id"]

                flash("Admin login successful.", "success")
                return redirect(url_for("admin_dashboard"))

            flash("Invalid admin email or password.", "error")

        else:
            user = db.execute(
                "SELECT * FROM users WHERE email = ?",
                (email,),
            ).fetchone()

            if user and check_password_hash(
                user["password_hash"], password
            ):
                if "is_verified" in user.keys() and user["is_verified"] == 0:
                    flash(
                        "Please verify your email address before logging in. "
                        "Check your Gmail inbox and Spam/Junk folder for the verification link.",
                        "warning",
                    )
                    return render_template("login.html")

                session.clear()
                session["user_id"] = user["id"]

                flash("User login successful.", "success")

                next_page = request.args.get("next", "")

                if next_page.startswith("/") and not next_page.startswith("//"):
                    return redirect(next_page)

                return redirect("/dashboard")

            flash("Invalid user email or password.", "error")

    return render_template("login.html")



# Old admin login URL now redirects to the common login page
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    return redirect(url_for("login"))


# ---------------------------------------------------------
# SECURE PASSWORD RESET (USER & MAIN ADMIN)
# ---------------------------------------------------------

def smtp_is_configured():
    return bool(
        os.environ.get("MAIL_SERVER", "").strip()
        and os.environ.get("MAIL_USERNAME", "").strip()
        and os.environ.get("MAIL_PASSWORD", "").strip()
    )


def send_password_reset_email(to_email, reset_url, account_type):
    server = os.environ.get("MAIL_SERVER", "").strip()
    port = int(os.environ.get("MAIL_PORT", "587"))
    use_tls = os.environ.get("MAIL_USE_TLS", "true").strip().lower() in ("1", "true", "yes")
    username = os.environ.get("MAIL_USERNAME", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    sender = os.environ.get("MAIL_DEFAULT_SENDER", username).strip() or username

    label = "Admin" if account_type == "admin" else "User"
    msg = EmailMessage()
    msg["Subject"] = f"HousePrice AI – {label} Password Reset"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(
        f"You requested a password reset for your HousePrice AI {label} account.\n\n"
        f"Reset link (expires in 20 minutes, single use):\n{reset_url}\n\n"
        "If you did not request this, you can safely ignore this email."
    )

    with smtplib.SMTP(server, port, timeout=15) as smtp:
        if use_tls:
            smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)


def _create_reset_token(db, account_type, account_id):
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()

    db.execute(
        """
        UPDATE password_reset_tokens
        SET used = 1
        WHERE account_type = ? AND account_id = ? AND used = 0
        """,
        (account_type, account_id),
    )
    db.execute(
        """
        INSERT INTO password_reset_tokens (account_type, account_id, token_hash, expires_at)
        VALUES (?, ?, ?, ?)
        """,
        (account_type, account_id, token_hash, expires_at),
    )
    db.commit()
    return raw_token


def _handle_forgot_password(account_type):
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not smtp_is_configured():
            flash(
                "Password reset email service (SMTP) is not configured on this server. "
                "Please set MAIL_SERVER, MAIL_USERNAME, and MAIL_PASSWORD environment variables.",
                "warning",
            )
            return render_template("forgot_password.html", account_type=account_type)

        db = get_db()
        table = "admins" if account_type == "admin" else "users"
        account = db.execute(f"SELECT id, email FROM {table} WHERE email = ?", (email,)).fetchone()

        if account:
            raw_token = _create_reset_token(db, account_type, account["id"])
            reset_url = url_for(
                "reset_password",
                account_type=account_type,
                token=raw_token,
                _external=True,
            )
            try:
                send_password_reset_email(account["email"], reset_url, account_type)
            except Exception:
                app.logger.exception("Failed to send password reset email")
                flash(
                    "Unable to send the password reset email right now. "
                    "Please verify your SMTP configuration and try again.",
                    "error",
                )
                return render_template("forgot_password.html", account_type=account_type)

        flash(
            "If that email address is registered, a password reset link has been sent.",
            "success",
        )
        return redirect(url_for("login"))

    return render_template("forgot_password.html", account_type=account_type)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    return _handle_forgot_password("user")


@app.route("/admin/forgot-password", methods=["GET", "POST"])
def admin_forgot_password():
    return _handle_forgot_password("admin")


def _create_verification_token(db, user_id):
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()

    db.execute(
        """
        UPDATE email_verification_tokens
        SET used = 1
        WHERE user_id = ? AND used = 0
        """,
        (user_id,),
    )
    db.execute(
        """
        INSERT INTO email_verification_tokens (user_id, token_hash, expires_at)
        VALUES (?, ?, ?)
        """,
        (user_id, token_hash, expires_at),
    )
    db.commit()
    return raw_token


def send_verification_email(to_email, name, verify_url):
    server = os.environ.get("MAIL_SERVER", "").strip()
    port = int(os.environ.get("MAIL_PORT", "587"))
    use_tls = os.environ.get("MAIL_USE_TLS", "true").strip().lower() in ("1", "true", "yes")
    username = os.environ.get("MAIL_USERNAME", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip()
    sender = os.environ.get("MAIL_DEFAULT_SENDER", username).strip() or username

    msg = EmailMessage()
    msg["Subject"] = "HousePrice AI – Verify Your Email Address"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(
        f"Hello {name},\n\n"
        "Thank you for registering with HousePrice AI!\n\n"
        f"Please verify your email address using this single-use link (expires in 24 hours):\n{verify_url}\n\n"
        "If you did not create this account, you can ignore this email."
    )

    with smtplib.SMTP(server, port, timeout=15) as smtp:
        if use_tls:
            smtp.starttls()
        smtp.login(username, password)
        smtp.send_message(msg)


@app.route("/verify-email/<token>")
def verify_email(token):
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db = get_db()
    row = db.execute(
        """
        SELECT id, user_id, expires_at, used
        FROM email_verification_tokens
        WHERE token_hash = ?
        """,
        (token_hash,),
    ).fetchone()

    now_utc = datetime.now(timezone.utc)
    valid = False
    if row and row["used"] == 0:
        try:
            valid = datetime.fromisoformat(row["expires_at"]) > now_utc
        except ValueError:
            valid = False

    if not valid:
        flash("This email verification link is invalid, expired, or already used.", "error")
        return redirect(url_for("login"))

    db.execute("UPDATE users SET is_verified = 1 WHERE id = ?", (row["user_id"],))
    db.execute("UPDATE email_verification_tokens SET used = 1 WHERE id = ?", (row["id"],))
    db.commit()

    flash("Your email has been verified! You can now log in.", "success")
    return redirect(url_for("login"))


@app.route("/reset-password/<account_type>/<token>", methods=["GET", "POST"])
def reset_password(account_type, token):
    if account_type not in ("user", "admin"):
        flash("Invalid password reset link.", "error")
        return redirect(url_for("login"))

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db = get_db()
    row = db.execute(
        """
        SELECT id, account_id, expires_at, used
        FROM password_reset_tokens
        WHERE account_type = ? AND token_hash = ?
        """,
        (account_type, token_hash),
    ).fetchone()

    now_utc = datetime.now(timezone.utc)
    token_valid = False
    if row and row["used"] == 0:
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
            token_valid = expires_at > now_utc
        except ValueError:
            token_valid = False

    if not token_valid:
        flash("This password reset link is invalid, expired, or already used.", "error")
        return redirect(
            url_for("admin_forgot_password" if account_type == "admin" else "forgot_password")
        )

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(password) < 8:
            flash("Password must contain at least 8 characters.", "error")
        elif password != confirm_password:
            flash("Passwords do not match.", "error")
        else:
            table = "admins" if account_type == "admin" else "users"
            db.execute(
                f"UPDATE {table} SET password_hash = ? WHERE id = ?",
                (generate_password_hash(password), row["account_id"]),
            )
            db.execute(
                "UPDATE password_reset_tokens SET used = 1 WHERE id = ?",
                (row["id"],),
            )
            db.commit()
            flash("Your password has been reset successfully. Please log in.", "success")
            return redirect(url_for("login"))

    return render_template("reset_password.html", account_type=account_type, token=token)


# ---------------------------------------------------------
# ADMIN DASHBOARD
# ---------------------------------------------------------

@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    db = get_db()

    total_users = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    total_properties = db.execute(
        "SELECT COUNT(*) FROM rental_properties"
    ).fetchone()[0]

    rental_visit_count = db.execute(
        "SELECT COUNT(*) FROM rental_visits"
    ).fetchone()[0]

    live_visit_count = db.execute(
        "SELECT COUNT(*) FROM live_property_visits"
    ).fetchone()[0]

    total_visits = rental_visit_count + live_visit_count

    rental_pending_count = db.execute(
        "SELECT COUNT(*) FROM rental_visits WHERE status = 'pending'"
    ).fetchone()[0]

    live_pending_count = db.execute(
        "SELECT COUNT(*) FROM live_property_visits WHERE status = 'pending'"
    ).fetchone()[0]

    pending_visits = rental_pending_count + live_pending_count

    visitors = db.execute("""
        SELECT * FROM (
            SELECT
                rv.id AS visit_id,
                'rental' AS visit_type,
                u.name AS visitor_name,
                u.email AS visitor_email,
                rp.title || ' - ' || rp.location AS property_name,
                rv.visit_date AS visit_date,
                rv.visit_time AS visit_time,
                rv.status AS status,
                rv.created_at AS created_at
            FROM rental_visits rv
            JOIN users u ON rv.visitor_id = u.id
            JOIN rental_properties rp ON rv.property_id = rp.id

            UNION ALL

            SELECT
                lpv.id AS visit_id,
                'live' AS visit_type,
                u.name AS visitor_name,
                u.email AS visitor_email,
                lpv.property_title || ' - ' || lpv.property_location AS property_name,
                lpv.visit_date AS visit_date,
                lpv.visit_time AS visit_time,
                lpv.status AS status,
                lpv.created_at AS created_at
            FROM live_property_visits lpv
            JOIN users u ON lpv.visitor_id = u.id
        )
        ORDER BY created_at DESC
    """).fetchall()

    return render_template(
        "admin_dashboard.html",
        total_users=total_users,
        total_properties=total_properties,
        total_visits=total_visits,
        pending_visits=pending_visits,
        visitors=visitors,
    )


@app.route(
    "/admin/visit/<visit_type>/<int:visit_id>/decision",
    methods=["POST"],
)
@admin_required
def admin_decide_visit_request(visit_type, visit_id):
    decision = request.form.get("decision", "").strip().lower()

    if decision not in ("accepted", "rejected"):
        flash("Invalid visit decision.", "error")
        return redirect(url_for("admin_dashboard"))

    if visit_type == "rental":
        table_name = "rental_visits"
    elif visit_type == "live":
        table_name = "live_property_visits"
    else:
        flash("Invalid visit type.", "error")
        return redirect(url_for("admin_dashboard"))

    db = get_db()

    cursor = db.execute(
        f"""
        UPDATE {table_name}
        SET status = ?
        WHERE id = ? AND status = 'pending'
        """,
        (decision, visit_id),
    )
    db.commit()

    if cursor.rowcount:
        flash(
            "Visit request " + decision + " successfully.",
            "success",
        )
    else:
        flash(
            "Request not found or already processed.",
            "error",
        )

    return redirect(url_for("admin_dashboard"))


@app.route("/admin/logout", methods=["POST"])
@admin_required
def admin_logout():
    session.clear()
    flash("Admin logged out successfully.", "success")
    return redirect(url_for("landing"))


# ---------------------------------------------------------
# USER LOGOUT
# ---------------------------------------------------------

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("landing"))


# ---------------------------------------------------------
# PROFILE
# ---------------------------------------------------------

@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = re.sub(
            r"\D",
            "",
            request.form.get("phone", "").strip(),
        )

        if len(name) < 2:
            flash(
                "Name must contain at least 2 characters.",
                "error",
            )

        elif not re.fullmatch(
            r"[A-Za-z0-9._%+-]+@gmail\.com",
            email,
        ):
            flash(
                "Please enter a valid Gmail address.",
                "error",
            )

        elif phone and not re.fullmatch(r"[6-9]\d{9}", phone):
            flash(
                "Please enter a valid 10-digit Indian mobile number.",
                "error",
            )

        else:
            existing_email = get_db().execute(
                """
                SELECT id
                FROM users
                WHERE email = ? COLLATE NOCASE
                AND id != ?
                """,
                (email, g.user["id"]),
            ).fetchone()

            if existing_email:
                flash(
                    "This email is already registered.",
                    "error",
                )

            else:
                get_db().execute(
                    """
                    UPDATE users
                    SET name = ?, email = ?, phone = ?
                    WHERE id = ?
                    """,
                    (
                        name,
                        email,
                        phone or None,
                        g.user["id"],
                    ),
                )

                get_db().commit()

                flash(
                    "Profile updated successfully.",
                    "success",
                )
                return redirect(url_for("profile"))

    user = get_db().execute(
        """
        SELECT id, name, email, phone, created_at
        FROM users
        WHERE id = ?
        """,
        (g.user["id"],),
    ).fetchone()

    saved_count = get_db().execute(
        """
        SELECT COUNT(*)
        FROM saved_properties
        WHERE user_id = ?
        """,
        (g.user["id"],),
    ).fetchone()[0]

    rental_count = get_db().execute(
        """
        SELECT COUNT(*)
        FROM rental_properties
        WHERE owner_id = ?
        """,
        (g.user["id"],),
    ).fetchone()[0]

    return render_template(
        "profile.html",
        profile_user=user,
        saved_count=saved_count,
        rental_count=rental_count,
    )


# ---------------------------------------------------------
# SAVE PROPERTY
# ---------------------------------------------------------

@app.route("/save-property", methods=["POST"])
@login_required
def save_property():
    fields = {
        "title": request.form.get("title", "Property listing")[:200],
        "location": request.form.get("location", "")[:250],
        "price": request.form.get("price", "")[:40],
        "bedrooms": request.form.get("bedrooms", "")[:20],
        "bathrooms": request.form.get("bathrooms", "")[:20],
        "area_sqft": request.form.get("area_sqft", "")[:30],
        "image_url": safe_http_url(request.form.get("image_url", "")),
        "source": request.form.get("source", "")[:100],
        "verified_date": request.form.get("verified_date", "")[:80],
        "listing_url": safe_http_url(request.form.get("listing_url", "")),
    }

    key = request.form.get("listing_key", "").strip()[:200]

    if not key:
        key = str(abs(hash(json.dumps(fields, sort_keys=True))))

    try:
        get_db().execute(
            """
            INSERT OR IGNORE INTO saved_properties
            (user_id, listing_key, property_json)
            VALUES (?, ?, ?)
            """,
            (
                g.user["id"],
                key,
                json.dumps(fields),
            ),
        )

        get_db().commit()
        flash("Property saved to your account.", "success")

    except Exception:
        app.logger.exception("Could not save property")
        flash(
            "Could not save this property. Please try again.",
            "error",
        )

    return redirect(request.referrer or url_for("properties"))


@app.route("/saved-properties")
@login_required
def saved_properties():
    rows = get_db().execute(
        """
        SELECT id, property_json, saved_at
        FROM saved_properties
        WHERE user_id = ?
        ORDER BY id DESC
        """,
        (g.user["id"],),
    ).fetchall()

    saved = []

    for row in rows:
        try:
            item = json.loads(row["property_json"])
            item["saved_id"] = row["id"]
            item["saved_at"] = row["saved_at"]
            saved.append(item)
        except (TypeError, json.JSONDecodeError):
            continue

    return render_template(
        "saved_properties.html",
        listings=saved,
    )


@app.route("/remove-saved/<int:saved_id>", methods=["POST"])
@login_required
def remove_saved(saved_id):
    get_db().execute(
        """
        DELETE FROM saved_properties
        WHERE id = ? AND user_id = ?
        """,
        (saved_id, g.user["id"]),
    )
    get_db().commit()

    flash("Saved property removed.", "success")
    return redirect(url_for("saved_properties"))


# ---------------------------------------------------------
# PROPERTY EXPLORER
# ---------------------------------------------------------

@app.route("/properties")
@login_required
def properties():
    search_query = request.args.get("q", "").strip()
    city = request.args.get("city", "Chennai").strip()

    if city not in SUPPORTED_CITIES:
        city = "Chennai"

    transaction_type = request.args.get(
        "transactionType", "sale"
    ).strip()

    if transaction_type not in ("sale", "rent"):
        transaction_type = "sale"

    property_type = request.args.get("propertyType", "").strip()
    bedrooms = request.args.get("bedrooms", "").strip()
    min_price = request.args.get("minPrice", "").strip()
    max_price = request.args.get("maxPrice", "").strip()

    try:
        limit = max(
            1,
            min(20, int(request.args.get("limit", "10"))),
        )
    except ValueError:
        limit = 10

    api_error = None
    api_total = None
    handoff_url = ""
    attribution = "AVnester"
    listings = []

    try:
        (
            listings,
            api_total,
            attribution,
            handoff_url,
        ) = fetch_avnester_properties(
            city,
            search_query,
            transaction_type,
            property_type,
            bedrooms,
            min_price,
            max_price,
            limit,
        )

    except Exception:
        app.logger.exception("AVnester property request failed")
        api_error = (
            "Live property search is temporarily unavailable. "
            "You can still view uploaded CSV records below."
        )

    csv_listings, listing_error = load_property_listings()

    if search_query:
        csv_listings = [
            item for item in csv_listings
            if search_query.casefold()
            in item["location"].casefold()
        ]

    return render_template(
        "properties.html",
        listings=listings,
        csv_listings=csv_listings,
        listing_error=listing_error,
        api_error=api_error,
        api_total=api_total,
        attribution=attribution,
        handoff_url=handoff_url,
        search_query=search_query,
        city=city,
        transaction_type=transaction_type,
        property_type=property_type,
        bedrooms=bedrooms,
        min_price=min_price,
        max_price=max_price,
    )


# ---------------------------------------------------------
# LIVE PROPERTY VISIT BOOKING
# ---------------------------------------------------------

@app.route("/live-property/book-visit", methods=["POST"])
@login_required
def book_live_property_visit():
    property_title = request.form.get(
        "property_title", ""
    ).strip()

    property_location = request.form.get(
        "property_location", ""
    ).strip()

    listing_url = request.form.get(
        "listing_url", ""
    ).strip()

    visit_date = request.form.get("visit_date", "").strip()
    visit_time = request.form.get("visit_time", "").strip()
    message = request.form.get("message", "").strip()

    if not property_title or not property_location:
        flash("Property details are missing.", "error")
        return redirect(url_for("properties"))

    if len(property_title) > 200 or len(property_location) > 300:
        flash("Invalid property details.", "error")
        return redirect(url_for("properties"))

    try:
        selected_date = date.fromisoformat(visit_date)

        if selected_date < date.today():
            flash(
                "Please select today or a future date.",
                "error",
            )
            return redirect(url_for("properties"))

    except ValueError:
        flash("Please select a valid visit date.", "error")
        return redirect(url_for("properties"))

    if not re.fullmatch(r"(0[9]|1[0-8]):[0-5][0-9]", visit_time):
        flash(
            "Please select a visit time between 9 AM and 6:59 PM.",
            "error",
        )
        return redirect(url_for("properties"))

    if len(message) > 500:
        flash("Message must be within 500 characters.", "error")
        return redirect(url_for("properties"))

    get_db().execute(
        """
        INSERT INTO live_property_visits (
            visitor_id, property_title, property_location,
            listing_url, visit_date, visit_time, message
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            g.user["id"],
            property_title,
            property_location,
            listing_url[:1000],
            visit_date,
            visit_time,
            message,
        ),
    )

    get_db().commit()

    flash(
        "Your property visit request has been submitted. Admin will review it.",
        "success",
    )

    return redirect(url_for("properties"))


# ---------------------------------------------------------
# CSV PROPERTY UPLOAD
# ---------------------------------------------------------

@app.route("/upload-properties", methods=["POST"])
@login_required
def upload_properties():
    uploaded_file = request.files.get("file")

    if not uploaded_file or not uploaded_file.filename:
        flash("Please select a CSV file.", "error")
        return redirect(url_for("properties"))

    if not uploaded_file.filename.lower().endswith(".csv"):
        flash("Only CSV files are accepted.", "error")
        return redirect(url_for("properties"))

    try:
        df = pd.read_csv(uploaded_file)

        missing = [
            c for c in REQUIRED_COLUMNS
            if c not in df.columns
        ]

        if missing:
            flash(
                "Missing CSV columns: " + ", ".join(missing),
                "error",
            )
            return redirect(url_for("properties"))

        for column in ["price", "bedrooms", "bathrooms", "area_sqft"]:
            df[column] = pd.to_numeric(
                df[column], errors="coerce"
            )

        df = df.dropna(
            subset=["price", "bedrooms", "bathrooms", "area_sqft"]
        )

        df = df[
            (df["price"] > 0)
            & (df["area_sqft"] > 0)
        ]

        if df.empty:
            flash(
                "No valid property records found in the CSV.",
                "error",
            )
            return redirect(url_for("properties"))

        df.to_csv(LISTINGS_FILE, index=False)

        flash(
            f"{len(df)} property records uploaded successfully.",
            "success",
        )

    except Exception:
        app.logger.exception("Property CSV upload failed")
        flash(
            "CSV upload failed. Please check the file format.",
            "error",
        )

    return redirect(url_for("properties"))


# ---------------------------------------------------------
# USER RENTAL PROPERTY UPLOAD
# ---------------------------------------------------------

@app.route("/add-rental", methods=["GET", "POST"])
@login_required
def add_rental():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        location = request.form.get("location", "").strip()
        description = request.form.get("description", "").strip()
        image = request.files.get("photo")

        try:
            rent = float(request.form.get("monthly_rent", ""))
            bedrooms = int(request.form.get("bedrooms", ""))
            bathrooms = int(request.form.get("bathrooms", ""))
            area = float(request.form.get("area_sqft", ""))

            if not title or not location:
                raise ValueError(
                    "Please enter property title and location."
                )

            if not (500 <= rent <= 10000000):
                raise ValueError(
                    "Monthly rent must be between ₹500 and ₹1,00,00,000."
                )

            if not (
                0 <= bedrooms <= 15
                and 0 <= bathrooms <= 15
            ):
                raise ValueError(
                    "Please enter valid bedroom and bathroom counts."
                )

            if not (100 <= area <= 50000):
                raise ValueError(
                    "Area must be between 100 and 50,000 sq.ft."
                )

            if not image or not image.filename:
                raise ValueError("Please select a property photo.")

            if not allowed_image(image.filename):
                raise ValueError(
                    "Photo must be JPG, JPEG, PNG or WEBP."
                )

        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("add_rental"))

        extension = image.filename.rsplit(".", 1)[1].lower()
        filename = secure_filename(f"{uuid4().hex}.{extension}")
        image.save(RENTAL_UPLOAD_DIR / filename)

        get_db().execute(
            """
            INSERT INTO rental_properties (
                owner_id, title, location, description,
                monthly_rent, bedrooms, bathrooms,
                area_sqft, image_filename
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                g.user["id"],
                title[:150],
                location[:250],
                description[:2000],
                rent,
                bedrooms,
                bathrooms,
                area,
                filename,
            ),
        )

        get_db().commit()

        flash(
            "Your rental property has been published.",
            "success",
        )

        return redirect(url_for("my_rentals"))

    return render_template("add_rental.html")


# ---------------------------------------------------------
# RENTAL LISTINGS
# ---------------------------------------------------------

@app.route("/rentals")
def rental_listings():
    rows = get_db().execute("""
        SELECT rp.*, u.name AS owner_name
        FROM rental_properties rp
        JOIN users u ON u.id = rp.owner_id
        WHERE rp.status = 'available'
        ORDER BY rp.id DESC
    """).fetchall()

    listings = [rental_row_to_dict(row) for row in rows]

    return render_template(
        "rental_listings.html",
        listings=listings,
    )


@app.route("/rental/<int:property_id>")
def rental_detail(property_id):
    row = get_db().execute("""
        SELECT rp.*, u.name AS owner_name
        FROM rental_properties rp
        JOIN users u ON u.id = rp.owner_id
        WHERE rp.id = ? AND rp.status = 'available'
    """, (property_id,)).fetchone()

    if row is None:
        flash(
            "This rental property is not available.",
            "error",
        )
        return redirect(url_for("rental_listings"))

    return render_template(
        "rental_detail.html",
        property=rental_row_to_dict(row),
    )


@app.route("/my-rentals")
@login_required
def my_rentals():
    rows = get_db().execute("""
        SELECT *
        FROM rental_properties
        WHERE owner_id = ?
        ORDER BY id DESC
    """, (g.user["id"],)).fetchall()

    return render_template(
        "my_rentals.html",
        listings=[rental_row_to_dict(row) for row in rows],
    )


@app.route(
    "/rental/<int:property_id>/delete",
    methods=["POST"],
)
@login_required
def delete_rental(property_id):
    row = get_db().execute(
        """
        SELECT image_filename
        FROM rental_properties
        WHERE id = ? AND owner_id = ?
        """,
        (property_id, g.user["id"]),
    ).fetchone()

    if row is None:
        flash(
            "Property not found or you are not its owner.",
            "error",
        )
        return redirect(url_for("my_rentals"))

    get_db().execute(
        """
        DELETE FROM rental_properties
        WHERE id = ? AND owner_id = ?
        """,
        (property_id, g.user["id"]),
    )

    get_db().commit()

    try:
        (RENTAL_UPLOAD_DIR / row["image_filename"]).unlink(
            missing_ok=True
        )
    except OSError:
        app.logger.warning("Could not delete rental photo")

    flash(
        "Your rental listing has been deleted.",
        "success",
    )

    return redirect(url_for("my_rentals"))


# ---------------------------------------------------------
# RENTAL VISIT REQUESTS
# ---------------------------------------------------------

@app.route(
    "/rental/<int:property_id>/book-visit",
    methods=["POST"],
)
@login_required
def book_rental_visit(property_id):
    property_row = get_db().execute(
        """
        SELECT id, owner_id, status
        FROM rental_properties
        WHERE id = ?
        """,
        (property_id,),
    ).fetchone()

    if (
        property_row is None
        or property_row["status"] != "available"
    ):
        flash(
            "This rental property is no longer available.",
            "error",
        )
        return redirect(url_for("rental_listings"))

    if property_row["owner_id"] == g.user["id"]:
        flash(
            "You cannot book a visit to your own property.",
            "error",
        )
        return redirect(
            url_for("rental_detail", property_id=property_id)
        )

    visit_date = request.form.get("visit_date", "").strip()
    visit_time = request.form.get("visit_time", "").strip()
    message = request.form.get("message", "").strip()[:500]

    try:
        parsed_date = date.fromisoformat(visit_date)

        if parsed_date < date.today():
            raise ValueError

    except ValueError:
        flash(
            "Please choose today or a future visit date.",
            "error",
        )
        return redirect(
            url_for("rental_detail", property_id=property_id)
        )

    if not re.fullmatch(r"(0[9]|1[0-8]):[0-5][0-9]", visit_time):
        flash(
            "Please choose a visit time between 09:00 and 18:59.",
            "error",
        )
        return redirect(
            url_for("rental_detail", property_id=property_id)
        )

    get_db().execute(
        """
        INSERT INTO rental_visits (
            property_id, visitor_id, visit_date,
            visit_time, message
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            property_id,
            g.user["id"],
            visit_date,
            visit_time,
            message,
        ),
    )

    get_db().commit()

    flash(
        "Visit request sent to the property owner.",
        "success",
    )

    return redirect(url_for("my_visit_requests"))


@app.route("/my-visit-requests")
@login_required
def my_visit_requests():
    rows = get_db().execute("""
        SELECT
            rv.*,
            rp.title AS property_title,
            rp.location AS property_location,
            rp.owner_id,
            u.name AS owner_name,
            CASE
                WHEN rv.status = 'accepted'
                THEN u.phone
                ELSE NULL
            END AS owner_phone
        FROM rental_visits rv
        JOIN rental_properties rp ON rp.id = rv.property_id
        JOIN users u ON u.id = rp.owner_id
        WHERE rv.visitor_id = ?
        ORDER BY rv.id DESC
    """, (g.user["id"],)).fetchall()

    return render_template(
        "my_visit_requests.html",
        visits=rows,
    )


@app.route("/owner-visit-requests")
@login_required
def owner_visit_requests():
    rows = get_db().execute("""
        SELECT
            rv.*,
            rp.title,
            rp.location,
            rp.owner_id,
            u.name AS visitor_name,
            u.email AS visitor_email
        FROM rental_visits rv
        JOIN rental_properties rp ON rp.id = rv.property_id
        JOIN users u ON u.id = rv.visitor_id
        WHERE rp.owner_id = ?
        ORDER BY rv.id DESC
    """, (g.user["id"],)).fetchall()

    return render_template(
        "owner_visit_requests.html",
        visits=rows,
    )


@app.route(
    "/visit-request/<int:visit_id>/decision",
    methods=["POST"],
)
@login_required
def decide_visit_request(visit_id):
    decision = request.form.get("decision", "").strip()

    if decision not in ("accepted", "rejected"):
        flash(
            "Invalid visit request decision.",
            "error",
        )
        return redirect(url_for("owner_visit_requests"))

    visit = get_db().execute("""
        SELECT rv.id
        FROM rental_visits rv
        JOIN rental_properties rp ON rp.id = rv.property_id
        WHERE rv.id = ?
          AND rp.owner_id = ?
          AND rv.status = 'pending'
    """, (
        visit_id,
        g.user["id"],
    )).fetchone()

    if visit is None:
        flash(
            "Request not found, already processed, or not yours to manage.",
            "error",
        )
    else:
        get_db().execute(
            """
            UPDATE rental_visits
            SET status = ?
            WHERE id = ?
            """,
            (decision, visit_id),
        )

        get_db().commit()

        flash(
            "Visit request " + decision + ".",
            "success",
        )

    return redirect(url_for("owner_visit_requests"))


# ---------------------------------------------------------
# HEALTH CHECK
# ---------------------------------------------------------

@app.route("/health")
def health():
    return {
        "status": "ok",
        "model_loaded": model is not None,
        "model_error": model_error,
        "database_ready": DATABASE.exists(),
        "rental_upload_folder_ready": RENTAL_UPLOAD_DIR.exists(),
    }


@app.errorhandler(413)
def file_too_large(error):
    flash(
        "Uploaded file is too large. Maximum upload size is 8 MB.",
        "error",
    )

    return redirect(
        request.referrer or url_for("rental_listings")
    )


# ---------------------------------------------------------
# RUN APPLICATION
# ---------------------------------------------------------

if __name__ == "__main__":
    print(f"Project folder: {BASE_DIR}")
    print("Live market data: AVnester sale listings")
    print("Prediction: listing-based median price per sq.ft")
    print("Historical model: Ames Housing academic dataset")
    print("Rental uploads and visit booking: enabled")
    print("Owner contact: visible to customer after visit acceptance")
    print("Open http://127.0.0.1:5000 in your browser.")

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
    )