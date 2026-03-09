import os
import sqlite3
import uuid
from functools import wraps

from flask import (
    Flask,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "database.db")
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
SCHEMA_PATH = os.path.join(BASE_DIR, "schema.sql")
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "pdf"}

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "worksure-dev-secret")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    with open(SCHEMA_PATH, "r", encoding="utf-8") as schema_file:
        db.executescript(schema_file.read())
    db.commit()
    db.close()


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_upload(file_storage, folder_name):
    if not file_storage or not file_storage.filename:
        return None
    if not allowed_file(file_storage.filename):
        return None
    filename = secure_filename(file_storage.filename)
    unique_name = f"{uuid.uuid4().hex}_{filename}"
    target_dir = os.path.join(UPLOAD_DIR, folder_name)
    os.makedirs(target_dir, exist_ok=True)
    save_path = os.path.join(target_dir, unique_name)
    file_storage.save(save_path)
    return f"uploads/{folder_name}/{unique_name}"


def login_required(user_type):
    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if session.get("user_type") != user_type or not session.get("user_id"):
                flash("Please log in to continue.", "warning")
                endpoint = "worker_login" if user_type == "worker" else "employer_login"
                return redirect(url_for(endpoint))
            return view(*args, **kwargs)

        return wrapped_view

    return decorator


def recalculate_trust_score(worker_id):
    db = get_db()
    worker = db.execute(
        "SELECT verification_status FROM workers WHERE id = ?",
        (worker_id,),
    ).fetchone()
    if not worker:
        return 0

    reviews = db.execute(
        "SELECT rating FROM reviews WHERE worker_id = ?",
        (worker_id,),
    ).fetchall()

    completed_jobs = len(reviews)
    average_rating = sum(review["rating"] for review in reviews) / completed_jobs if completed_jobs else 0
    negative_reviews = sum(1 for review in reviews if review["rating"] <= 2)

    score = 0
    if worker["verification_status"] == "verified":
        score += 30
    if completed_jobs and average_rating >= 4:
        score += 20
    score += completed_jobs * 10
    score -= negative_reviews * 10
    score = max(0, min(score, 100))

    db.execute(
        "UPDATE workers SET trust_score = ? WHERE id = ?",
        (score, worker_id),
    )
    db.commit()
    return score


def get_worker_with_stats(worker_id):
    db = get_db()
    worker = db.execute(
        """
        SELECT w.*,
               COALESCE(AVG(r.rating), 0) AS avg_rating,
               COUNT(r.id) AS review_count
        FROM workers w
        LEFT JOIN reviews r ON r.worker_id = w.id
        WHERE w.id = ?
        GROUP BY w.id
        """,
        (worker_id,),
    ).fetchone()
    return worker


def search_workers_query(name="", skill="", location="", min_trust=""):
    db = get_db()
    query = """
        SELECT w.*,
               COALESCE(AVG(r.rating), 0) AS avg_rating,
               COUNT(r.id) AS review_count
        FROM workers w
        LEFT JOIN reviews r ON r.worker_id = w.id
        WHERE 1 = 1
    """
    params = []

    if name:
        query += " AND w.name LIKE ?"
        params.append(f"%{name}%")
    if skill:
        query += " AND w.skill LIKE ?"
        params.append(f"%{skill}%")
    if location:
        query += " AND w.location LIKE ?"
        params.append(f"%{location}%")
    if min_trust:
        query += " AND w.trust_score >= ?"
        params.append(int(min_trust))

    query += " GROUP BY w.id ORDER BY w.trust_score DESC, w.verification_status DESC, w.name ASC"
    return db.execute(query, params).fetchall()


def get_review_history(worker_id):
    db = get_db()
    return db.execute(
        """
        SELECT r.*, e.name AS employer_name, e.company
        FROM reviews r
        JOIN employers e ON e.id = r.employer_id
        WHERE r.worker_id = ?
        ORDER BY r.created_at DESC
        """,
        (worker_id,),
    ).fetchall()


@app.context_processor
def inject_session_context():
    return {"session": session}


@app.route("/")
def index():
    db = get_db()
    featured_workers = db.execute(
        """
        SELECT id, name, skill, location, profile_photo, trust_score, verification_status
        FROM workers
        ORDER BY trust_score DESC, verification_status DESC, id DESC
        LIMIT 6
        """
    ).fetchall()
    stats = {
        "workers": db.execute("SELECT COUNT(*) FROM workers").fetchone()[0],
        "employers": db.execute("SELECT COUNT(*) FROM employers").fetchone()[0],
        "verified": db.execute(
            "SELECT COUNT(*) FROM workers WHERE verification_status = 'verified'"
        ).fetchone()[0],
    }
    return render_template("index.html", featured_workers=featured_workers, stats=stats)


@app.route("/worker/register", methods=["GET", "POST"])
def worker_register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        location = request.form.get("location", "").strip()
        skill = request.form.get("skill", "").strip()
        experience = request.form.get("experience", "0").strip()

        if not all([name, phone, email, password, location, skill, experience]):
            flash("Please complete all required worker registration fields.", "error")
            return redirect(url_for("worker_register"))

        try:
            experience_years = int(experience)
        except ValueError:
            flash("Experience must be a valid number.", "error")
            return redirect(url_for("worker_register"))

        profile_photo = save_upload(request.files.get("profile_photo"), "profile_photos")
        id_proof = save_upload(request.files.get("id_proof"), "id_proofs")
        password_hash = generate_password_hash(password)
        db = get_db()

        try:
            cursor = db.execute(
                """
                INSERT INTO workers (
                    name, email, phone, password, location, skill, experience,
                    id_proof, profile_photo, verification_status, trust_score
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0)
                """,
                (
                    name,
                    email,
                    phone,
                    password_hash,
                    location,
                    skill,
                    experience_years,
                    id_proof,
                    profile_photo,
                ),
            )
            worker_id = cursor.lastrowid
            if id_proof:
                db.execute(
                    """
                    INSERT INTO verification_requests (worker_id, document, status)
                    VALUES (?, ?, 'pending')
                    """,
                    (worker_id, id_proof),
                )
            db.commit()
            flash("Worker account created. You can log in now.", "success")
            return redirect(url_for("worker_login"))
        except sqlite3.IntegrityError:
            db.rollback()
            flash("A worker account with this email already exists.", "error")
        except sqlite3.Error:
            db.rollback()
            flash("Unable to create worker account right now.", "error")

    return render_template("worker_register.html")


@app.route("/worker/login", methods=["GET", "POST"])
def worker_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        worker = db.execute("SELECT * FROM workers WHERE email = ?", (email,)).fetchone()

        if worker and check_password_hash(worker["password"], password):
            session.clear()
            session["user_id"] = worker["id"]
            session["user_type"] = "worker"
            flash("Logged in successfully.", "success")
            return redirect(url_for("worker_dashboard"))

        flash("Invalid worker email or password.", "error")

    return render_template("worker_login.html")


@app.route("/employer/register", methods=["GET", "POST"])
def employer_register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        company = request.form.get("company", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        location = request.form.get("location", "").strip()

        if not all([name, phone, email, password, location]):
            flash("Please complete all required employer registration fields.", "error")
            return redirect(url_for("employer_register"))

        db = get_db()
        try:
            db.execute(
                """
                INSERT INTO employers (name, email, phone, password, company, location)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (name, email, phone, generate_password_hash(password), company, location),
            )
            db.commit()
            flash("Employer account created. You can log in now.", "success")
            return redirect(url_for("employer_login"))
        except sqlite3.IntegrityError:
            db.rollback()
            flash("An employer account with this email already exists.", "error")
        except sqlite3.Error:
            db.rollback()
            flash("Unable to create employer account right now.", "error")

    return render_template("employer_register.html")


@app.route("/employer/login", methods=["GET", "POST"])
def employer_login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        employer = db.execute("SELECT * FROM employers WHERE email = ?", (email,)).fetchone()

        if employer and check_password_hash(employer["password"], password):
            session.clear()
            session["user_id"] = employer["id"]
            session["user_type"] = "employer"
            flash("Logged in successfully.", "success")
            return redirect(url_for("employer_dashboard"))

        flash("Invalid employer email or password.", "error")

    return render_template("employer_login.html")


@app.route("/worker/dashboard")
@login_required("worker")
def worker_dashboard():
    worker = get_worker_with_stats(session["user_id"])
    reviews = get_review_history(session["user_id"])
    verification_requests = get_db().execute(
        """
        SELECT * FROM verification_requests
        WHERE worker_id = ?
        ORDER BY id DESC
        """,
        (session["user_id"],),
    ).fetchall()
    return render_template(
        "worker_dashboard.html",
        worker=worker,
        reviews=reviews,
        verification_requests=verification_requests,
    )


@app.route("/employer/dashboard")
@login_required("employer")
def employer_dashboard():
    employer = get_db().execute(
        "SELECT * FROM employers WHERE id = ?",
        (session["user_id"],),
    ).fetchone()
    filters = {
        "name": request.args.get("name", "").strip(),
        "skill": request.args.get("skill", "").strip(),
        "location": request.args.get("location", "").strip(),
        "min_trust": request.args.get("min_trust", "").strip(),
    }
    workers = search_workers_query(
        filters["name"], filters["skill"], filters["location"], filters["min_trust"]
    )
    return render_template(
        "employer_dashboard.html",
        employer=employer,
        workers=workers,
        filters=filters,
    )


@app.route("/worker/profile/<int:worker_id>")
def worker_profile(worker_id):
    worker = get_worker_with_stats(worker_id)
    if not worker:
        flash("Worker profile not found.", "error")
        return redirect(url_for("index"))

    reviews = get_review_history(worker_id)
    return render_template("worker_profile.html", worker=worker, reviews=reviews)


@app.route("/search-workers")
def search_workers():
    filters = {
        "name": request.args.get("name", "").strip(),
        "skill": request.args.get("skill", "").strip(),
        "location": request.args.get("location", "").strip(),
        "min_trust": request.args.get("min_trust", "").strip(),
    }
    workers = search_workers_query(
        filters["name"], filters["skill"], filters["location"], filters["min_trust"]
    )
    return render_template("search_workers.html", workers=workers, filters=filters)


@app.route("/worker/profile/edit", methods=["GET", "POST"])
@login_required("worker")
def edit_worker_profile():
    db = get_db()
    worker = db.execute("SELECT * FROM workers WHERE id = ?", (session["user_id"],)).fetchone()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip().lower()
        location = request.form.get("location", "").strip()
        skill = request.form.get("skill", "").strip()
        experience = request.form.get("experience", "0").strip()

        if not all([name, phone, email, location, skill, experience]):
            flash("Please complete all required profile fields.", "error")
            return redirect(url_for("edit_worker_profile"))

        try:
            experience_years = int(experience)
        except ValueError:
            flash("Experience must be a valid number.", "error")
            return redirect(url_for("edit_worker_profile"))

        profile_photo = save_upload(request.files.get("profile_photo"), "profile_photos")
        id_proof = save_upload(request.files.get("id_proof"), "id_proofs")

        try:
            db.execute(
                """
                UPDATE workers
                SET name = ?, phone = ?, email = ?, location = ?, skill = ?, experience = ?,
                    profile_photo = COALESCE(?, profile_photo),
                    id_proof = COALESCE(?, id_proof)
                WHERE id = ?
                """,
                (
                    name,
                    phone,
                    email,
                    location,
                    skill,
                    experience_years,
                    profile_photo,
                    id_proof,
                    session["user_id"],
                ),
            )

            if id_proof:
                db.execute(
                    "UPDATE workers SET verification_status = 'pending' WHERE id = ?",
                    (session["user_id"],),
                )
                db.execute(
                    """
                    INSERT INTO verification_requests (worker_id, document, status)
                    VALUES (?, ?, 'pending')
                    """,
                    (session["user_id"], id_proof),
                )
            db.commit()
            recalculate_trust_score(session["user_id"])
            flash("Profile updated successfully.", "success")
            return redirect(url_for("worker_dashboard"))
        except sqlite3.IntegrityError:
            db.rollback()
            flash("That email is already in use.", "error")
        except sqlite3.Error:
            db.rollback()
            flash("Unable to update your profile right now.", "error")

    return render_template("worker_register.html", worker=worker, is_edit=True)


@app.route("/verification/request", methods=["POST"])
@login_required("worker")
def submit_verification_request():
    document = save_upload(request.files.get("document"), "id_proofs")
    if not document:
        flash("Please upload a valid document file.", "error")
        return redirect(url_for("worker_dashboard"))

    db = get_db()
    db.execute("UPDATE workers SET verification_status = 'pending' WHERE id = ?", (session["user_id"],))
    db.execute(
        """
        INSERT INTO verification_requests (worker_id, document, status)
        VALUES (?, ?, 'pending')
        """,
        (session["user_id"], document),
    )
    db.commit()
    recalculate_trust_score(session["user_id"])
    flash("Verification request submitted.", "success")
    return redirect(url_for("worker_dashboard"))


@app.route("/reviews/add/<int:worker_id>", methods=["POST"])
@login_required("employer")
def add_review(worker_id):
    rating = request.form.get("rating", "").strip()
    review_text = request.form.get("review_text", "").strip()

    try:
        rating_value = int(rating)
    except ValueError:
        flash("Please choose a valid rating.", "error")
        return redirect(url_for("worker_profile", worker_id=worker_id))

    if rating_value < 1 or rating_value > 5:
        flash("Ratings must be between 1 and 5.", "error")
        return redirect(url_for("worker_profile", worker_id=worker_id))

    db = get_db()
    db.execute(
        """
        INSERT INTO reviews (worker_id, employer_id, rating, review_text)
        VALUES (?, ?, ?, ?)
        """,
        (worker_id, session["user_id"], rating_value, review_text),
    )
    db.commit()
    recalculate_trust_score(worker_id)
    flash("Review submitted successfully.", "success")
    return redirect(url_for("worker_profile", worker_id=worker_id))


@app.route("/admin/verification", methods=["GET", "POST"])
def admin_verification():
    db = get_db()
    if request.method == "POST":
        request_id = request.form.get("request_id", "").strip()
        action = request.form.get("action", "").strip()
        verification_request = db.execute(
            "SELECT * FROM verification_requests WHERE id = ?",
            (request_id,),
        ).fetchone()

        if verification_request and action in {"approved", "rejected"}:
            db.execute(
                "UPDATE verification_requests SET status = ? WHERE id = ?",
                (action, request_id),
            )
            worker_status = "verified" if action == "approved" else "rejected"
            db.execute(
                "UPDATE workers SET verification_status = ? WHERE id = ?",
                (worker_status, verification_request["worker_id"]),
            )
            db.commit()
            recalculate_trust_score(verification_request["worker_id"])
            flash(f"Verification request {action}.", "success")

    requests = db.execute(
        """
        SELECT vr.*, w.name AS worker_name, w.skill, w.location
        FROM verification_requests vr
        JOIN workers w ON w.id = vr.worker_id
        ORDER BY vr.id DESC
        """
    ).fetchall()
    return render_template("verification_admin.html", requests=requests)


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("index"))


init_db()


if __name__ == "__main__":
    app.run(debug=True)
