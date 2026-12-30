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

import joblib
import pandas as pd
from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, g
)
from werkzeug.security import generate_password_hash, check_password_hash


BASE_DIR = Path(__file__).resolve().parent
LISTINGS_FILE = BASE_DIR / "property_listings.csv"
DATABASE = BASE_DIR / "houseprice_users.db"
AVNESTER_URL = "https://api.avnester.com/public/v1/search_properties"

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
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

        db.commit()


init_db()


@app.before_request
def load_logged_in_user():
    user_id = session.get("user_id")
    g.user = None

    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id, name, email, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()

        if g.user is None:
            session.clear()


@app.context_processor
def inject_user():
    return {"current_user": getattr(g, "user", None)}


def login_required(view):
    @wraps(view)
    def wrapped_view(**kwargs):
        if getattr(g, "user", None) is None:
            flash("Please log in to continue.", "info")
            return redirect(url_for("login", next=request.path))
        return view(**kwargs)
    return wrapped_view


# ---------------------------------------------------------
# CURRENCY FORMAT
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
# LOAD HISTORICAL ML MODEL AND DATASET
# ---------------------------------------------------------

try:
    model = joblib.load(BASE_DIR / "house_price_pipeline.pkl")
    train_df = pd.read_csv(BASE_DIR / "train.csv")
except Exception:
    traceback.print_exc()
    raise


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
    "<\u20B990 L",
    "\u20B990 L\u20131.35 Cr",
    "\u20B91.35\u20131.8 Cr",
    "\u20B91.8\u20132.25 Cr",
    "\u20B92.25\u20132.7 Cr",
    "\u20B92.7\u20133.6 Cr",
    "\u20B93.6 Cr+",
]

price_counts = (
    pd.cut(
        prices_usd,
        bins=price_bins_usd,
        labels=price_labels,
        right=False,
    )
    .value_counts(sort=False)
    .tolist()
)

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
# URL VALIDATION
# ---------------------------------------------------------

def safe_http_url(value):
    value = str(value or "").strip()
    parsed = urlparse(value)

    return (
        value
        if parsed.scheme in ("http", "https") and parsed.netloc
        else ""
    )


# ---------------------------------------------------------
# CSV PROPERTY LISTINGS
# ---------------------------------------------------------

def load_property_listings():
    if not LISTINGS_FILE.exists():
        return [], None

    try:
        df = pd.read_csv(LISTINGS_FILE)

        missing = [
            column for column in REQUIRED_COLUMNS
            if column not in df.columns
        ]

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


# ---------------------------------------------------------
# AVNESTER API RESPONSE
# ---------------------------------------------------------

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

    raw_listings = extract_api_listings(payload)
    listings = []

    for item in raw_listings:
        if not isinstance(item, dict):
            continue

        city_name = item.get("city") or city or ""
        locality_name = item.get("locality") or ""

        location = ", ".join(
            part for part in (locality_name, city_name) if part
        )

        verification = item.get("verification") or {}
        if not isinstance(verification, dict):
            verification = {}

        caveats = (
            item.get("caveats")
            or verification.get("caveats")
            or []
        )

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

        bedrooms_value = item.get("bhk")
        bathrooms_value = item.get("bathrooms")

        listings.append({
            "title": item.get("title") or "Property listing",
            "location": location or item.get("location") or city_name,
            "price": price,
            "bedrooms": (
                bedrooms_value
                if bedrooms_value not in (None, "")
                else "N/A"
            ),
            "bathrooms": (
                bathrooms_value
                if bathrooms_value not in (None, "")
                else "N/A"
            ),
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

    total = payload.get("total")

    if total is None and isinstance(payload.get("data"), dict):
        total = payload["data"].get("total")

    attribution = payload.get("attribution") or "AVnester"
    handoff_url = safe_http_url(payload.get("handoffUrl"))

    return listings, total, attribution, handoff_url


# ---------------------------------------------------------
# LIVE CITY MARKET SNAPSHOT
# ---------------------------------------------------------

def get_city_market_snapshot(city):
    try:
        listings, total, attribution, handoff_url = (
            fetch_avnester_properties(
                city=city,
                locality="",
                transaction_type="sale",
                property_type="",
                bedrooms="",
                min_price="",
                max_price="",
                limit=20,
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


# ---------------------------------------------------------
# HOME AND PRICE ESTIMATION
# FIXED: /predict NOW ACCEPTS GET AND POST
# ---------------------------------------------------------

@app.route("/", methods=["GET", "POST"])
@app.route("/predict", methods=["GET", "POST"])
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
        # Supports both ?city=Chennai and ?marketCity=Chennai
        prediction_city = request.args.get(
            "marketCity",
            request.args.get("city", "Chennai")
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
            city=rent_city,
            locality="",
            transaction_type="rent",
            property_type="",
            bedrooms="",
            min_price="",
            max_price="",
            limit=20,
        )

        rent_listings = [
            item for item in rent_listings
            if item.get("image_url")
        ][:6]

    except Exception:
        app.logger.exception("Rental listings could not be processed")
        rent_error = (
            "Live rental listings are temporarily unavailable."
        )

    return render_template(
        "index.html",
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
# REGISTER
# ---------------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if getattr(g, "user", None):
        return redirect(url_for("home"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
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
        elif len(password) < 8:
            flash(
                "Password must contain at least 8 characters.",
                "error",
            )
        elif password != confirm_password:
            flash("Passwords do not match.", "error")
        else:
            try:
                db = get_db()
                cursor = db.execute(
                    """
                    INSERT INTO users (name, email, password_hash)
                    VALUES (?, ?, ?)
                    """,
                    (name, email, generate_password_hash(password)),
                )
                db.commit()
                session.clear()
                session["user_id"] = cursor.lastrowid
                flash("Account created successfully. Welcome!", "success")
                return redirect(url_for("profile"))

            except sqlite3.IntegrityError:
                flash(
                    "This Gmail address already has an account. Please log in.",
                    "error",
                )

    return render_template("register.html")


# ---------------------------------------------------------
# LOGIN
# ---------------------------------------------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if getattr(g, "user", None):
        return redirect(url_for("home"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?",
            (email,),
        ).fetchone()

        if user is None or not check_password_hash(
            user["password_hash"], password
        ):
            flash("Incorrect Gmail address or password.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            flash("Logged in successfully.", "success")

            next_page = request.args.get("next", "")

            if next_page.startswith("/") and not next_page.startswith("//"):
                return redirect(next_page)

            return redirect(url_for("home"))

    return render_template("login.html")


# ---------------------------------------------------------
# LOGOUT
# ---------------------------------------------------------

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("home"))


# ---------------------------------------------------------
# PROFILE
# ---------------------------------------------------------

@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        name = request.form.get("name", "").strip()

        if len(name) < 2:
            flash("Name must contain at least 2 characters.", "error")
        else:
            get_db().execute(
                "UPDATE users SET name = ? WHERE id = ?",
                (name, g.user["id"]),
            )
            get_db().commit()
            flash("Profile updated successfully.", "success")
            return redirect(url_for("profile"))

    user = get_db().execute(
        "SELECT id, name, email, created_at FROM users WHERE id = ?",
        (g.user["id"],),
    ).fetchone()

    saved_count = get_db().execute(
        "SELECT COUNT(*) FROM saved_properties WHERE user_id = ?",
        (g.user["id"],),
    ).fetchone()[0]

    return render_template(
        "profile.html",
        profile_user=user,
        saved_count=saved_count,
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
        db = get_db()
        db.execute(
            """
            INSERT OR IGNORE INTO saved_properties
            (user_id, listing_key, property_json)
            VALUES (?, ?, ?)
            """,
            (g.user["id"], key, json.dumps(fields)),
        )
        db.commit()
        flash("Property saved to your account.", "success")

    except Exception:
        app.logger.exception("Could not save property")
        flash("Could not save this property. Please try again.", "error")

    return redirect(request.referrer or url_for("properties"))


# ---------------------------------------------------------
# SAVED PROPERTIES
# ---------------------------------------------------------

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

    return render_template("saved_properties.html", listings=saved)


# ---------------------------------------------------------
# REMOVE SAVED PROPERTY
# ---------------------------------------------------------

@app.route("/remove-saved/<int:saved_id>", methods=["POST"])
@login_required
def remove_saved(saved_id):
    get_db().execute(
        "DELETE FROM saved_properties WHERE id = ? AND user_id = ?",
        (saved_id, g.user["id"]),
    )
    get_db().commit()
    flash("Saved property removed.", "success")
    return redirect(url_for("saved_properties"))


# ---------------------------------------------------------
# PROPERTY EXPLORER
# ---------------------------------------------------------

@app.route("/properties")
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
    attribution = "AVnester"
    handoff_url = ""
    listings = []

    try:
        (
            listings,
            api_total,
            attribution,
            handoff_url,
        ) = fetch_avnester_properties(
            city=city,
            locality=search_query,
            transaction_type=transaction_type,
            property_type=property_type,
            bedrooms=bedrooms,
            min_price=min_price,
            max_price=max_price,
            limit=limit,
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
            if search_query.casefold() in item["location"].casefold()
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
        limit=limit,
    )


# ---------------------------------------------------------
# UPLOAD PROPERTY CSV
# ---------------------------------------------------------

@app.route("/upload-properties", methods=["POST"])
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
            column for column in REQUIRED_COLUMNS
            if column not in df.columns
        ]

        if missing:
            flash("Missing CSV columns: " + ", ".join(missing), "error")
            return redirect(url_for("properties"))

        for column in ["price", "bedrooms", "bathrooms", "area_sqft"]:
            df[column] = pd.to_numeric(df[column], errors="coerce")

        df = df.dropna(
            subset=["price", "bedrooms", "bathrooms", "area_sqft"]
        )

        df = df[
            (df["price"] > 0) & (df["area_sqft"] > 0)
        ]

        if df.empty:
            flash("No valid property records found in the CSV.", "error")
            return redirect(url_for("properties"))

        df.to_csv(LISTINGS_FILE, index=False)

        flash(
            f"{len(df)} property records uploaded successfully.",
            "success",
        )

    except Exception:
        app.logger.exception("Property CSV upload failed")
        flash("CSV upload failed. Please check the file format.", "error")

    return redirect(url_for("properties"))


# ---------------------------------------------------------
# HEALTH CHECK
# ---------------------------------------------------------

@app.route("/health")
def health():
    return {
        "status": "ok",
        "model_loaded": True,
        "database_ready": DATABASE.exists(),
    }


# ---------------------------------------------------------
# RUN APPLICATION
# ---------------------------------------------------------

if __name__ == "__main__":
    print(f"Project folder: {BASE_DIR}")
    print("Live market data: AVnester sale listings")
    print("Prediction: listing-based median price per sq.ft")
    print("Historical model: Ames Housing academic dataset")
    print("Open http://127.0.0.1:5000 in your browser.")

    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False,
    )