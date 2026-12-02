from flask import (
    Flask,
    render_template,
    request,
    send_from_directory,
    redirect,
    url_for,
    session,
    abort,
    send_file,
    flash
)
from flask_cors import CORS

import uuid
import joblib
import os
import sqlite3
import csv
import io
import math

from functools import wraps
from werkzeug.utils import secure_filename
from werkzeug.security import (
    generate_password_hash,
    check_password_hash
)

from database.db import (
    init_db,
    insert_grievance,
    get_connection,
    create_user,
    get_user_by_email,
    get_user_by_id,
    get_user_grievances,
    get_all_grievances,
    update_grievance_status,
    save_duplicate_reviews,
    get_duplicate_reviews,
    get_duplicate_review_stats,
    update_duplicate_review,
    convert_to_ist,
    get_user_notifications,
    get_unread_notification_count,
    mark_notification_read,
    backfill_sla_deadlines,
    get_sla_stats,
    check_and_escalate_overdue_grievances,
    get_user_feedback,
    submit_feedback,
    get_all_feedback
)

from ai.severity_rules import predict_severity
from ai.department_routing import assign_department
from ai.image_processing import process_grievance_image
from ai.pothole_detection import detect_potholes

from ai.gps_cluster_service import (
    cluster_saved_grievances,
    get_cluster_summary
)

from collections import Counter
from datetime import datetime

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from difflib import SequenceMatcher


# =========================
# LOAD NLP MODEL
# =========================

nlp_model = joblib.load("ai/models/nlp_category_model.pkl")


# =========================
# FLASK CONFIGURATION
# =========================

app = Flask(__name__)

app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY",
    "janseva-ai-local-development-key-change-before-deployment"
)

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get("FLASK_HTTPS_ONLY", "").lower() == "true"
)

UPLOAD_FOLDER = os.path.join(app.root_path, "uploads")

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

CORS(app)

# Initialize database
init_db()

# Assign SLA deadlines to existing grievances
backfill_sla_deadlines()

# =========================
# FILE VALIDATION
# =========================

def allowed_file(filename):

    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


# =========================
# AUTHENTICATION DECORATORS
# =========================

def login_required(view):

    @wraps(view)
    def wrapped_view(*args, **kwargs):

        user_id = session.get("user_id")

        if not user_id:
            return redirect(url_for("login"))

        user = get_user_by_id(user_id)

        if not user:
            session.clear()
            return redirect(url_for("login"))

        return view(*args, **kwargs)

    return wrapped_view


def role_required(required_role):

    def decorator(view):

        @wraps(view)
        def wrapped_view(*args, **kwargs):

            user_id = session.get("user_id")

            if not user_id:
                return redirect(url_for("login"))

            user = get_user_by_id(user_id)

            if not user:
                session.clear()
                return redirect(url_for("login"))

            if user["role"] != required_role:
                abort(403)

            return view(*args, **kwargs)

        return wrapped_view

    return decorator


# =========================
# HOME PAGE
# =========================

@app.route("/")
def home():

    user = None

    if "user_id" in session:
        user = get_user_by_id(session["user_id"])

    return render_template(
        "index.html",
        user=user
    )


# =========================
# CITIZEN REGISTRATION
# =========================

@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not full_name or not email or not password:
            return render_template(
                "register.html",
                error="Please fill in all required fields."
            ), 400

        if len(full_name) > 100 or len(email) > 254:
            return render_template(
                "register.html",
                error="Name or email is too long."
            ), 400

        if len(password) < 8:
            return render_template(
                "register.html",
                error="Password must contain at least 8 characters."
            ), 400

        if password != confirm_password:
            return render_template(
                "register.html",
                error="Passwords do not match."
            ), 400

        existing_user = get_user_by_email(email)

        if existing_user:
            return render_template(
                "register.html",
                error="This email address is already registered."
            ), 400

        password_hash = generate_password_hash(password)

        try:

            create_user(
                full_name,
                email,
                password_hash
            )

        except sqlite3.IntegrityError:

            return render_template(
                "register.html",
                error="This email address is already registered."
            ), 400

        return redirect(url_for("login"))

    return render_template("register.html")


# =========================
# USER LOGIN
# =========================

@app.route("/login", methods=["GET", "POST"])
def login():

    if request.method == "POST":

        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        user = get_user_by_email(email) if email else None

        if user and check_password_hash(
            user["password_hash"],
            password
        ):

            session.clear()

            session["user_id"] = user["id"]
            session["role"] = user["role"]
            session["full_name"] = user["full_name"]

            if user["role"] == "admin":
                return redirect(url_for("admin_dashboard"))

            return redirect(url_for("citizen_dashboard"))

        return render_template(
            "login.html",
            error="Invalid email address or password."
        ), 401

    return render_template("login.html")


# =========================
# USER LOGOUT
# =========================

@app.route("/logout")
@login_required
def logout():

    session.clear()

    return redirect(url_for("home"))


# =========================
# CITIZEN DASHBOARD
# =========================


@app.route("/citizen-dashboard")
@role_required("citizen")
def citizen_dashboard():

    user = get_user_by_id(session["user_id"])

    # Fetch grievances belonging to the logged-in citizen
    grievances = get_user_grievances(session["user_id"])

    # Fetch citizen notifications
    notifications = get_user_notifications(
        session["user_id"]
    )

    unread_notification_count = get_unread_notification_count(
        session["user_id"]
    )

    # Fetch grievances that already have feedback
    feedback_grievance_ids = get_user_feedback(
        session["user_id"]
    )

    # Count unresolved and resolved grievances
    status_counts = {
        "Pending": 0,
        "Resolved": 0
    }

    for grievance in grievances:

        status = (
            grievance.get("status") or ""
        ).strip().lower()

        if status in ["pending", "submitted", "in progress"]:
            status_counts["Pending"] += 1

        elif status == "resolved":
            status_counts["Resolved"] += 1

    # Get the 3 most recent grievances
    latest_grievances = grievances[:3]

    return render_template(
        "citizen_dashboard.html",
        user=user,
        total_grievances=len(grievances),
        status_counts=status_counts,
        latest_grievances=latest_grievances,
        notifications=notifications,
        unread_notification_count=unread_notification_count,
        feedback_grievance_ids=feedback_grievance_ids
    )

@app.route("/submit-feedback/<grievance_id>", methods=["POST"])
@role_required("citizen")
def submit_feedback_route(grievance_id):

    user_id = session["user_id"]

    rating = request.form.get("rating")
    comment = request.form.get("comment", "")

    # Save feedback after validating ownership and resolution
    success = submit_feedback(
        grievance_id,
        user_id,
        rating,
        comment
    )

    if success:
        print(f"Feedback submitted for {grievance_id}")
    else:
        print(f"Feedback submission failed for {grievance_id}")

    return redirect(url_for("citizen_dashboard"))

# =========================
# MY GRIEVANCES
# =========================

@app.route("/my-grievances")
@role_required("citizen")
def my_grievances():

    grievances = get_user_grievances(session["user_id"])

    return render_template(
        "my_grievances.html",
        grievances=grievances
    )


@app.route(
    "/citizen/notification/read/<int:notification_id>",
    methods=["POST"]
)
@role_required("citizen")
def mark_notification_read_route(notification_id):

    mark_notification_read(
        notification_id,
        session["user_id"]
    )

    return redirect(url_for("citizen_dashboard"))

# =========================
# GPS DISTANCE CALCULATION
# =========================

def calculate_gps_distance(lat1, lon1, lat2, lon2):

    """
    Calculate distance between two GPS coordinates in metres.
    Uses the Haversine formula.
    """

    earth_radius = 6371000

    lat1 = math.radians(lat1)
    lon1 = math.radians(lon1)
    lat2 = math.radians(lat2)
    lon2 = math.radians(lon2)

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlon / 2) ** 2
    )

    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return earth_radius * c


# =========================
# DUPLICATE GRIEVANCE DETECTION
# =========================

def detect_duplicate_grievances(
    category,
    description,
    location,
    latitude=None,
    longitude=None,
    existing_grievances=None
):
    """
    Hybrid duplicate grievance detection using:
    1. Category matching
    2. TF-IDF and Cosine Similarity
    3. SequenceMatcher
    4. GPS distance
    5. Location text matching
    """

    if existing_grievances is None:
        existing_grievances = get_all_grievances()
    potential_duplicates = []

    new_description = " ".join((description or "").lower().split())
    new_location = " ".join((location or "").lower().split())

    category_matches = [
        grievance for grievance in existing_grievances
        if grievance.get("category") == category
        and grievance.get("description")
    ]

    if not category_matches:
        return potential_duplicates

    old_descriptions = [
        " ".join(grievance["description"].lower().split())
        for grievance in category_matches
    ]

    try:

        all_descriptions = [new_description] + old_descriptions

        vectorizer = TfidfVectorizer(
            stop_words="english",
            ngram_range=(1, 2)
        )

        tfidf_matrix = vectorizer.fit_transform(all_descriptions)

        cosine_scores = cosine_similarity(
            tfidf_matrix[0:1],
            tfidf_matrix[1:]
        )[0]

    except ValueError:

        cosine_scores = [0.0] * len(category_matches)

    cosine_threshold = 0.40
    sequence_threshold = 0.60

    for index, grievance in enumerate(category_matches):

        old_description = old_descriptions[index]

        cosine_score = float(cosine_scores[index])

        sequence_score = SequenceMatcher(
            None,
            new_description,
            old_description
        ).ratio()

        if not (
            cosine_score >= cosine_threshold
            or sequence_score >= sequence_threshold
        ):
            continue

        old_latitude = grievance.get("latitude")
        old_longitude = grievance.get("longitude")

        distance = None

        if (
            latitude is not None
            and longitude is not None
            and old_latitude is not None
            and old_longitude is not None
        ):

            distance = calculate_gps_distance(
                float(latitude),
                float(longitude),
                float(old_latitude),
                float(old_longitude)
            )

            if distance > 100:
                continue

        else:

            old_location = " ".join(
                (grievance.get("location") or "").lower().split()
            )

            if new_location != old_location:
                continue

        best_similarity = max(cosine_score, sequence_score)

        potential_duplicates.append({

            "grievance_id": grievance.get("grievance_id"),
            "description": grievance.get("description"),
            "location": grievance.get("location"),
            "status": grievance.get("status"),

            "similarity": round(best_similarity * 100, 2),

            "cosine_similarity": round(
                cosine_score * 100, 2
            ),

            "sequence_similarity": round(
                sequence_score * 100, 2
            ),

            "distance": round(distance, 2)
            if distance is not None else None

        })

    return potential_duplicates


def save_duplicate_suggestions_for_grievance(
    grievance,
    all_grievances
):
    """
    Detect possible duplicates and always store the newer
    grievance as grievance_id and the older one as
    possible_duplicate_id.
    """

    grievance_id = grievance.get("grievance_id")

    # Newest-first ordering is provided by get_all_grievances()
    position = {
        item.get("grievance_id"): index
        for index, item in enumerate(all_grievances)
    }

    existing_grievances = [
        item
        for item in all_grievances
        if item.get("grievance_id") != grievance_id
        and (item.get("status") or "").strip().lower()
        != "duplicate"
    ]

    if not existing_grievances:
        return 0

    potential_duplicates = detect_duplicate_grievances(
        category=grievance.get("category"),
        description=grievance.get("description"),
        location=grievance.get("location"),
        latitude=grievance.get("latitude"),
        longitude=grievance.get("longitude"),
        existing_grievances=existing_grievances
    )

    saved_count = 0

    for match in potential_duplicates:

        match_id = match.get("grievance_id")

        if match_id not in position or grievance_id not in position:
            continue

        if position[grievance_id] < position[match_id]:

            # Current grievance is newer
            newer_id = grievance_id

            duplicate_data = match

        else:

            # Matched grievance is newer
            newer_id = match_id

            duplicate_data = {
                "grievance_id": grievance_id,
                "description": grievance.get("description"),
                "location": grievance.get("location"),
                "status": grievance.get("status"),
                "similarity": match.get("similarity", 0),
                "cosine_similarity": match.get(
                    "cosine_similarity", 0
                ),
                "sequence_similarity": match.get(
                    "sequence_similarity", 0
                ),
                "distance": match.get("distance")
            }

        saved_count += save_duplicate_reviews(
            newer_id,
            [duplicate_data]
        )

    return saved_count

# ==========================================
# HISTORICAL DUPLICATE GRIEVANCE SCAN
# ==========================================



def scan_historical_duplicate_grievances():
    all_grievances = get_all_grievances()

    unresolved_statuses = {
        "pending",
        "submitted",
        "in progress"
    }

    resolved_grievances = [
        grievance
        for grievance in all_grievances
        if (grievance.get("status") or "").strip().lower() == "resolved"
    ]

    unresolved_grievances = [
        grievance
        for grievance in all_grievances
        if (grievance.get("status") or "").strip().lower()
        in unresolved_statuses
    ]

    saved_count = 0

    # Compare every unresolved grievance against every resolved grievance.
    for original in resolved_grievances:

        for candidate in unresolved_grievances:

            if candidate.get("grievance_id") == original.get("grievance_id"):
                continue

            potential_duplicates = detect_duplicate_grievances(
                category=candidate.get("category"),
                description=candidate.get("description"),
                location=candidate.get("location"),
                latitude=candidate.get("latitude"),
                longitude=candidate.get("longitude"),
                existing_grievances=[original]
            )

            if potential_duplicates:
                saved_count += save_duplicate_reviews(
                    candidate.get("grievance_id"),
                    potential_duplicates
                )

    return saved_count

# =========================
# LODGE GRIEVANCE
# =========================

@app.route("/lodge", methods=["GET", "POST"])
@role_required("citizen")
def lodge():

    if request.method == "POST":

        description = request.form.get("description")
        location = request.form.get("location")

        if not description or not description.strip():
            return "Please enter a grievance description.", 400

        if not location or not location.strip():
            return "Please enter the grievance location.", 400

        description = description.strip()
        location = location.strip()

        latitude = request.form.get("latitude") or None
        longitude = request.form.get("longitude") or None

        try:

            latitude = float(latitude) if latitude is not None else None
            longitude = float(longitude) if longitude is not None else None

        except ValueError:

            latitude = None
            longitude = None

        if latitude is not None and longitude is not None:

            if not (-90 <= latitude <= 90):
                latitude = None
                longitude = None

            elif not (-180 <= longitude <= 180):
                latitude = None
                longitude = None

        else:

            latitude = None
            longitude = None

        # Predict category using NLP model
        category = nlp_model.predict([description])[0]

        print("AI Predicted Category:", category)

        # Detect potential duplicate grievances
        potential_duplicates = detect_duplicate_grievances(
            category=category,
            description=description,
            location=location,
            latitude=latitude,
            longitude=longitude
        )

        if potential_duplicates:

            print("\nPotential duplicate grievances found:")

            for duplicate in potential_duplicates:

                print(
                    "Grievance ID:",
                    duplicate["grievance_id"],
                    "| Similarity:",
                    duplicate["similarity"],
                    "%"
                )

        # Department routing
        department = assign_department(category)

        print("Assigned Department:", department)

        # Estimate severity
        image = request.files.get("image")
        has_photo = bool(image and image.filename)

        severity = predict_severity(
            description=description,
            category=category,
            has_photo=has_photo
        )

        print("Estimated Severity:", severity)

        # Generate unique grievance ID
        grievance_id = "GRV-" + str(uuid.uuid4())[:8].upper()

        image_filename = None
        potholes_detected = 0
        detection_confidence = 0.0

        # Image upload and processing
        if image and image.filename:

            if not allowed_file(image.filename):

                return (
                    "Invalid image type. Please upload PNG, JPG, JPEG, or WEBP.",
                    400
                )

            original_filename = secure_filename(image.filename)

            if not original_filename:
                return "Invalid filename.", 400

            extension = os.path.splitext(original_filename)[1].lower()

            image_filename = f"{grievance_id}{extension}"

            image_path = os.path.join(
                app.config["UPLOAD_FOLDER"],
                image_filename
            )

            image.save(image_path)

            # OpenCV preprocessing
            processed_image = process_grievance_image(image_path)

            if processed_image is None:

                os.remove(image_path)

                return "Uploaded file is not a valid or readable image.", 400

            print("OpenCV preprocessing successful!")

            # YOLO pothole detection
            pothole_result = detect_potholes(image_path)

            print("YOLO Pothole Detection:", pothole_result)

            if pothole_result.get("success"):

                potholes_detected = pothole_result.get(
                    "potholes_detected", 0
                )

                detections = pothole_result.get("detections", [])

                if detections:

                    detection_confidence = max(
                        item.get("confidence", 0.0)
                        for item in detections
                    )

                print("Potholes detected:", potholes_detected)
                print("Detection confidence:", detection_confidence)

            else:

                print(
                    "Pothole detection failed:",
                    pothole_result.get("message")
                )

        # Save grievance in database
        insert_grievance(
            grievance_id,
            category,
            description,
            location,
            image_filename,
            severity,
            department,
            potholes_detected,
            detection_confidence,
            latitude,
            longitude,
            user_id=session["user_id"]
        )
        # Save potential duplicate matches for admin review
        if potential_duplicates:
            saved_count = save_duplicate_reviews(
                grievance_id,
                potential_duplicates
            )

            print(
                "Potential duplicate review records saved:",
                saved_count
            )

        print("\n==============================")
        print("NEW GRIEVANCE")
        print("==============================")
        print("Grievance ID :", grievance_id)
        print("Category     :", category)
        print("Description  :", description)
        print("Location     :", location)

        if image_filename:
            print("Image        :", image_filename)

        print("Citizen ID   :", session["user_id"])
        print("==============================\n")

        return render_template(
            "success.html",
            grievance_id=grievance_id,
            potential_duplicates=potential_duplicates
        )

    return render_template("lodge.html")


# =========================
# SERVE UPLOADED IMAGES
# =========================

@app.route("/uploads/<filename>")
@login_required
def uploaded_file(filename):

    user = get_user_by_id(session["user_id"])

    conn = get_connection()

    try:

        grievance = conn.execute(
            """
            SELECT user_id
            FROM grievances
            WHERE image_filename = ?
            """,
            (filename,)
        ).fetchone()

    finally:

        conn.close()

    if not grievance:
        abort(404)

    # Admin can view all images.
    # Citizens can view only their own images.
    if (
        user["role"] != "admin"
        and grievance["user_id"] != session["user_id"]
    ):
        abort(403)

    return send_from_directory(
        app.config["UPLOAD_FOLDER"],
        filename
    )
# =========================
# TRACK GRIEVANCE
# =========================

@app.route("/track", methods=["GET", "POST"])
@login_required
def track():

    # Open tracking page
    if request.method == "GET":

        return render_template(
            "track.html",
            grievance=None,
            error=None
        )

    grievance_id = request.form.get(
        "grievance_id", ""
    ).strip()

    user = get_user_by_id(session["user_id"])

    conn = get_connection()

    try:

        if user["role"] == "admin":

            grievance = conn.execute(
                """
                SELECT *
                FROM grievances
                WHERE grievance_id = ?
                """,
                (grievance_id,)
            ).fetchone()

        else:

            grievance = conn.execute(
                """
                SELECT *
                FROM grievances
                WHERE grievance_id = ?
                  AND user_id = ?
                """,
                (grievance_id, session["user_id"])
            ).fetchone()

    finally:

        conn.close()

    if grievance:
        grievance = dict(grievance)

        grievance["created_at"] = convert_to_ist(
            grievance["created_at"]
        )

        return render_template(
            "track.html",
            grievance=grievance
        )

    return render_template(
        "track.html",
        grievance=None,
        error="Grievance ID not found or you do not have permission to view it."
    )


# ==========================================
# VIEW GRIEVANCE IMAGE
# ==========================================

@app.route("/grievance-image/<grievance_id>")
@login_required
def view_grievance_image(grievance_id):

    conn = get_connection()

    try:

        grievance = conn.execute(
            """
            SELECT image_filename
            FROM grievances
            WHERE grievance_id = ?
            """,
            (grievance_id,)
        ).fetchone()

    finally:

        conn.close()

    if not grievance or not grievance["image_filename"]:
        return "Image not found.", 404

    image_filename = os.path.basename(
        grievance["image_filename"]
    )

    image_path = os.path.join(
        app.config["UPLOAD_FOLDER"],
        image_filename
    )

    if not os.path.isfile(image_path):
        return "Uploaded image is unavailable.", 404

    return send_from_directory(
        app.config["UPLOAD_FOLDER"],
        image_filename
    )


# =========================
# ADMIN DASHBOARD
# =========================

@app.route("/admin-dashboard")
@role_required("admin")
def admin_dashboard():
    # Check and escalate overdue grievances
    check_and_escalate_overdue_grievances()
    # Get SLA statistics
    sla_stats = get_sla_stats()
    # Get pending AI duplicate recommendations count
    # Get pending AI duplicate recommendations count
    conn = get_connection()

    try:
        pending_duplicate_count = conn.execute("""
            SELECT COUNT(*)
            FROM duplicate_reviews
            WHERE review_status = 'Pending'
        """).fetchone()[0]

    finally:
        conn.close()
    print("PENDING DUPLICATE COUNT:", pending_duplicate_count)

    # Get all grievances from database
    all_grievances = get_all_grievances()
    # =========================
    # FOCUSED AI DUPLICATE RECOMMENDATIONS
    # =========================

    recommended_for = request.args.get(
        "recommended_for", ""
    ).strip()

    # Automatically select the latest resolved grievance
    # having pending AI duplicate recommendations
    if not recommended_for:

        conn = get_connection()

        try:
            latest_recommendation = conn.execute("""
                SELECT dr.possible_duplicate_id

                FROM duplicate_reviews dr

                JOIN grievances original
                    ON dr.possible_duplicate_id =
                       original.grievance_id

                JOIN grievances candidate
                    ON dr.grievance_id =
                       candidate.grievance_id

                WHERE dr.review_status = 'Pending'
                  AND original.status = 'Resolved'
                  AND LOWER(candidate.status) IN (
                      'pending',
                      'submitted',
                      'in progress'
                  )

                ORDER BY dr.created_at DESC

                LIMIT 1
            """).fetchone()

            if latest_recommendation:
                recommended_for = latest_recommendation[
                    "possible_duplicate_id"
                ]

        finally:
            conn.close()

    focused_duplicate_reviews = []

    if recommended_for:

        conn = get_connection()

        try:
            rows = conn.execute("""
                SELECT
                    dr.id,
                    dr.grievance_id,
                    dr.possible_duplicate_id,
                    dr.similarity,
                    dr.cosine_similarity,
                    dr.sequence_similarity,
                    dr.distance,
                    dr.review_status,
                    dr.created_at,

                    g1.description AS new_description,
                    g1.category AS new_category,
                    g1.location AS new_location,
                    g1.status AS new_status,

                    g2.description AS existing_description,
                    g2.category AS existing_category,
                    g2.location AS existing_location,
                    g2.status AS existing_status

                FROM duplicate_reviews dr

                JOIN grievances g1
                    ON dr.grievance_id = g1.grievance_id

                JOIN grievances g2
                    ON dr.possible_duplicate_id = g2.grievance_id

                WHERE dr.possible_duplicate_id = ?
                  AND dr.review_status = 'Pending'
                  AND g2.status = 'Resolved'
                  AND LOWER(g1.status) IN (
                      'pending',
                      'submitted',
                      'in progress'
                  )

                ORDER BY dr.similarity DESC,
                         dr.created_at DESC

            """, (recommended_for,)).fetchall()

            focused_duplicate_reviews = [
                dict(row) for row in rows
            ]

        finally:
            conn.close()

    # Read selected filters
    selected_department = request.args.get(
        "department", ""
    ).strip()

    selected_severity = request.args.get(
        "severity", ""
    ).strip()

    selected_status = request.args.get(
        "status", ""
    ).strip()

    quick_filter = request.args.get(
        "quick_filter", ""
    ).strip().lower()

    allowed_statuses = [
        "Pending",
        "Submitted",
        "In Progress",
        "Resolved"
    ]

    # =========================
    # DEPARTMENT-WISE STATISTICS
    # =========================


    road_count = 0
    water_count = 0
    garbage_count = 0

    active_statuses = {
        "pending",
        "submitted",
        "in progress"
    }

    for grievance in all_grievances:

        status = (
                grievance.get("status") or ""
        ).strip().lower()

        # Count only active grievances
        if status not in active_statuses:
            continue

        department = (
                grievance.get("department") or ""
        ).lower()

        category = (
                grievance.get("category") or ""
        ).lower()

        if (
                "road" in department
                or "road" in category
                or "mobility" in category
        ):
            road_count += 1

        elif (
                "water" in department
                or "water" in category
        ):
            water_count += 1

        elif (
                "waste" in department
                or "garbage" in department
                or "garbage" in category
                or "waste" in category
        ):
            garbage_count += 1

    # =========================
    # SEVERITY STATISTICS
    # =========================

    critical_count = sum(
        1 for g in all_grievances
        if (
            g.get("severity") or ""
        ).strip().lower() == "critical"
    )

    # =========================
    # STATUS STATISTICS
    # =========================

    status_counts = {
        status: 0 for status in allowed_statuses
    }

    for grievance in all_grievances:

        status = (
                grievance.get("status") or ""
        ).strip()

        if status in status_counts:
            status_counts[status] += 1

    pending_count = status_counts["Pending"]
    resolved_count = status_counts["Resolved"]


    # =========================
    # ANALYTICS 1:
    # DEPARTMENT DISTRIBUTION
    # =========================

    department_counter = Counter()

    for grievance in all_grievances:

        department = (
            grievance.get("department") or "Unassigned"
        ).strip()

        if not department:
            department = "Unassigned"

        department_counter[department] += 1

    department_labels = list(
        department_counter.keys()
    )

    department_values = list(
        department_counter.values()
    )

    # =========================
    # ANALYTICS 2:
    # SEVERITY DISTRIBUTION
    # =========================

    severity_levels = [
        "Critical",
        "High",
        "Medium",
        "Low"
    ]

    severity_counts = {
        level: 0 for level in severity_levels
    }

    for grievance in all_grievances:

        severity = (
            grievance.get("severity") or ""
        ).strip().title()

        if severity in severity_counts:
            severity_counts[severity] += 1

    severity_labels = list(
        severity_counts.keys()
    )

    severity_values = list(
        severity_counts.values()
    )

    # =========================
    # ANALYTICS 3:
    # STATUS DISTRIBUTION
    # =========================

    status_labels = allowed_statuses

    status_values = [
        status_counts[status]
        for status in status_labels
    ]

    # =========================
    # ANALYTICS 4:
    # MONTHLY GRIEVANCE TRENDS
    # LAST 6 MONTHS
    # =========================

    current_date = datetime.now()

    monthly_data = {}

    for offset in range(5, -1, -1):

        month_number = current_date.month - offset
        year = current_date.year

        while month_number <= 0:

            month_number += 12
            year -= 1

        month_key = f"{year}-{month_number:02d}"

        month_label = datetime(
            year,
            month_number,
            1
        ).strftime("%b %Y")

        monthly_data[month_key] = {
            "label": month_label,
            "count": 0
        }

    for grievance in all_grievances:

        created_at = grievance.get("created_at")

        if not created_at:
            continue

        try:

            if isinstance(created_at, datetime):

                created_date = created_at

            else:

                created_date = datetime.strptime(
                    str(created_at),
                    "%d-%m-%Y %I:%M:%S %p IST"
                )

            month_key = created_date.strftime("%Y-%m")

            if month_key in monthly_data:

                monthly_data[month_key]["count"] += 1

        except (ValueError, TypeError):

            continue

    monthly_labels = [
        item["label"]
        for item in monthly_data.values()
    ]

    monthly_values = [
        item["count"]
        for item in monthly_data.values()
    ]

    # =========================
    # QUICK FILTER FROM DASHBOARD CARDS
    # =========================

    if quick_filter == "road":

        selected_department = (
            "Roads and Infrastructure Department"
        )

    elif quick_filter == "water":

        selected_department = (
            "Water Management Department"
        )

    elif quick_filter == "garbage":

        selected_department = (
            "Solid Waste Management Department"
        )

    elif quick_filter == "critical":

        selected_severity = "Critical"

    elif quick_filter == "pending":

        selected_status = "Pending"

    elif quick_filter == "resolved":

        selected_status = "Resolved"

    elif quick_filter == "total":

        selected_department = ""
        selected_severity = ""
        selected_status = ""

    # =========================
    # FILTER GRIEVANCES
    # =========================

    grievances = all_grievances

    # Department filter
    if selected_department:

        filtered_grievances = []

        for grievance in grievances:

            department = (
                grievance.get("department") or ""
            ).lower()

            category = (
                grievance.get("category") or ""
            ).lower()

            matches_department = False

            if selected_department == "Roads and Infrastructure Department":

                matches_department = (
                    "road" in department
                    or "road" in category
                    or "mobility" in category
                )

            elif selected_department == "Water Management Department":

                matches_department = (
                    "water" in department
                    or "water" in category
                )

            elif selected_department == "Solid Waste Management Department":

                matches_department = (
                    "waste" in department
                    or "garbage" in department
                    or "garbage" in category
                    or "waste" in category
                )

            if matches_department:
                filtered_grievances.append(grievance)

        grievances = filtered_grievances

    # Severity filter
    if selected_severity:

        grievances = [
            grievance for grievance in grievances
            if (
                grievance.get("severity") or ""
            ).strip().lower()
            == selected_severity.lower()
        ]

    # Status filter
    if selected_status in allowed_statuses:

        grievances = [
            grievance for grievance in grievances
            if (
                grievance.get("status") or ""
            ).strip().lower()
            == selected_status.lower()
        ]
    # =========================
    # SLA AND RESOLVED QUICK FILTERS
    # =========================

    if quick_filter == "resolved":

        grievances = [
            grievance for grievance in grievances
            if (
                grievance.get("status") or ""
            ).strip().lower() == "resolved"
        ]
    
    elif quick_filter == "overdue":

        grievances = [
            grievance for grievance in grievances
            if grievance.get("is_overdue") is True
        ]

    elif quick_filter == "escalated":

        grievances = [
            grievance for grievance in grievances
            if int(grievance.get("is_escalated") or 0) == 1
        ]
    # =========================
    # DISPLAY ADMIN DASHBOARD
    # =========================

    return render_template(
        "admin_dashboard.html",

        grievances=grievances,
        sla_stats=sla_stats,
        pending_duplicate_count=pending_duplicate_count,
        total_grievances=len(all_grievances),

        road_count=road_count,
        water_count=water_count,
        garbage_count=garbage_count,

        critical_count=critical_count,
        pending_count=pending_count,
        resolved_count=resolved_count,

        selected_department=selected_department,
        selected_severity=selected_severity,
        selected_status=selected_status,

        department_labels=department_labels,
        department_values=department_values,

        severity_labels=severity_labels,
        severity_values=severity_values,

        status_labels=status_labels,
        status_values=status_values,

        monthly_labels=monthly_labels,
        monthly_values=monthly_values,
        recommended_for=recommended_for,
        focused_duplicate_reviews=focused_duplicate_reviews,
        focused_duplicate_count=len(focused_duplicate_reviews),
    )

@app.route("/admin/duplicate-reviews")
@role_required("admin")
def admin_duplicate_reviews():

    review_status = request.args.get(
        "status",
        "Pending"
    ).strip()

    allowed_statuses = [
        "Pending",
        "Confirmed Duplicate",
        "Not Duplicate"
    ]

    if review_status not in allowed_statuses:
        abort(400)

    duplicate_reviews = get_duplicate_reviews(review_status)

    review_stats = get_duplicate_review_stats()

    return render_template(
        "admin_duplicate_reviews.html",
        duplicate_reviews=duplicate_reviews,
        selected_status=review_status,
        review_stats=review_stats
    )

@app.route("/admin-feedback")
@role_required("admin")
def admin_feedback():

    # Fetch all citizen feedback
    feedback_list = get_all_feedback()

    # Calculate feedback statistics
    total_feedback = len(feedback_list)

    if total_feedback > 0:
        average_rating = round(
            sum(item["rating"] for item in feedback_list)
            / total_feedback,
            2
        )
    else:
        average_rating = 0

    return render_template(
        "admin_feedback.html",
        feedback_list=feedback_list,
        total_feedback=total_feedback,
        average_rating=average_rating
    )
# ==========================================
# RUN HISTORICAL DUPLICATE SCAN
# ==========================================

@app.route("/admin/duplicate-reviews/scan", methods=["POST"])
@role_required("admin")
def run_historical_duplicate_scan():

    saved_count = scan_historical_duplicate_grievances()

    flash(
        f"Historical scan completed. {saved_count} potential duplicate review(s) found.",
        "success"
    )

    return redirect(url_for("admin_duplicate_reviews"))

@app.route("/admin/duplicate-reviews/<int:review_id>", methods=["POST"])
@role_required("admin")
def review_duplicate_grievance(review_id):

    review_status = request.form.get("review_status", "").strip()

    allowed_statuses = [
        "Confirmed Duplicate",
        "Not Duplicate"
    ]

    if review_status not in allowed_statuses:
        abort(400)

    reviewed_by = session.get("user_id")

    if not reviewed_by:
        abort(403)

    # Get the resolved original grievance ID before updating the review
    conn = get_connection()

    try:
        review = conn.execute("""
            SELECT possible_duplicate_id
            FROM duplicate_reviews
            WHERE id = ?
        """, (review_id,)).fetchone()

        if not review:
            abort(404)

        original_grievance_id = review["possible_duplicate_id"]

    finally:
        conn.close()

    # Use the existing review logic
    updated = update_duplicate_review(
        review_id,
        review_status,
        reviewed_by
    )

    if not updated:
        abort(404)

    flash("Duplicate review decision saved successfully.", "success")

    # Return to recommendations for the same resolved grievance
    return redirect(
        url_for(
            "admin_dashboard",
            recommended_for=original_grievance_id
        ) + "#ai-duplicate-recommendations"
    )

# =====================================
# ADMIN: EXPORT GRIEVANCES AS CSV
# =====================================

@app.route("/admin/export-grievances")
@role_required("admin")
def export_grievances_csv():

    grievances = get_all_grievances()

    output = io.StringIO()
    writer = csv.writer(output)

    # CSV column headings
    writer.writerow([
        "Grievance ID",
        "Category",
        "Description",
        "Location",
        "Department",
        "Severity",
        "Status",
        "Submitted Date",
        "Potholes Detected",
        "Detection Confidence",
        "Latitude",
        "Longitude"
    ])

    # Add grievance records
    for grievance in grievances:

        writer.writerow([
            grievance.get("grievance_id", ""),
            grievance.get("category", ""),
            grievance.get("description", ""),
            grievance.get("location", ""),
            grievance.get("department", ""),
            grievance.get("severity", ""),
            grievance.get("status", ""),
            grievance.get("created_at", ""),
            grievance.get("potholes_detected", ""),
            grievance.get("detection_confidence", ""),
            grievance.get("latitude", ""),
            grievance.get("longitude", "")
        ])

    output.seek(0)

    return send_file(
        io.BytesIO(
            output.getvalue().encode("utf-8-sig")
        ),
        mimetype="text/csv",
        as_attachment=True,
        download_name="janseva_grievance_report.csv"
    )


# ==========================================
# ADMIN - SEARCH GRIEVANCE BY ID
# ==========================================

@app.route("/admin-search", methods=["GET", "POST"])
@role_required("admin")
def admin_search():

    grievance = None
    error = None

    if request.method == "POST":

        grievance_id = request.form.get(
            "grievance_id", ""
        ).strip()

        if not grievance_id:

            error = "Please enter a grievance ID."

        else:

            conn = get_connection()

            try:

                grievance = conn.execute(
                    """
                    SELECT *
                    FROM grievances
                    WHERE grievance_id = ?
                    """,
                    (grievance_id,)
                ).fetchone()

            finally:

                conn.close()

            if not grievance:

                error = "No grievance found with this ID."

    return render_template(
        "admin_search.html",
        grievance=grievance,
        error=error
    )


# =========================
# UPDATE GRIEVANCE STATUS
# =========================


@app.route(
    "/admin/update-status/<grievance_id>",
    methods=["POST"]
)
@role_required("admin")
def update_status(grievance_id):

    new_status = request.form.get("status", "").strip()

    allowed_statuses = [
        "Pending",
        "Submitted",
        "In Progress",
        "Resolved"
    ]

    if new_status not in allowed_statuses:
        abort(400)

    previous_grievances = get_all_grievances()

    grievance_before_update = next(
        (
            item for item in previous_grievances
            if item.get("grievance_id") == grievance_id
        ),
        None
    )

    was_resolved = (
        grievance_before_update is not None
        and (grievance_before_update.get("status") or "").strip().lower()
        == "resolved"
    )

    updated = update_grievance_status(
        grievance_id,
        new_status
    )

    if not updated:
        return redirect(url_for("admin_dashboard"))

    # Generate recommendations only on the first transition to Resolved.
    if new_status == "Resolved" and not was_resolved:

        all_grievances = get_all_grievances()

        original = next(
            (
                item for item in all_grievances
                if item.get("grievance_id") == grievance_id
            ),
            None
        )

        if original:

            unresolved_statuses = {
                "pending",
                "submitted",
                "in progress"
            }

            unresolved_grievances = [
                item for item in all_grievances
                if (item.get("status") or "").strip().lower()
                in unresolved_statuses
            ]

            saved_count = 0

            for candidate in unresolved_grievances:

                potential_duplicates = detect_duplicate_grievances(
                    category=candidate.get("category"),
                    description=candidate.get("description"),
                    location=candidate.get("location"),
                    latitude=candidate.get("latitude"),
                    longitude=candidate.get("longitude"),
                    existing_grievances=[original]
                )

                if potential_duplicates:
                    saved_count += save_duplicate_reviews(
                        candidate.get("grievance_id"),
                        potential_duplicates
                    )

            # Check whether pending recommendations exist
            # for this resolved grievance
            conn = get_connection()

            try:
                pending_recommendations = conn.execute("""
                    SELECT COUNT(*)
                    FROM duplicate_reviews
                    WHERE possible_duplicate_id = ?
                      AND review_status = 'Pending'
                """, (grievance_id,)).fetchone()[0]

            finally:
                conn.close()

            if pending_recommendations > 0:
                return redirect(
                    url_for(
                        "admin_dashboard",
                        recommended_for=grievance_id
                    ) + "#ai-duplicate-recommendations"
                )

    return redirect(url_for("admin_dashboard"))


# =========================
# GPS MAP - ADMIN ONLY
# =========================

@app.route("/gps-map")
@role_required("admin")
def gps_map():

    return render_template("gps_map.html")


# =========================
# GPS GRIEVANCE API - ADMIN ONLY
# =========================

@app.route("/api/gps-grievances")
@role_required("admin")
def gps_grievances_api():

    grievances = cluster_saved_grievances()

    summary = get_cluster_summary()

    return {
        "total": summary["total_gps_grievances"],
        "clusters_found": summary["clusters_found"],
        "unclustered": summary["unclustered_grievances"],
        "grievances": grievances
    }


# =========================
# RUN SERVER
# =========================

if __name__ == "__main__":

    app.run(debug=True)