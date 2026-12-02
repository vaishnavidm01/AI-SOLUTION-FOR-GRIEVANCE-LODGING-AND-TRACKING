
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta


# =========================
# DATABASE LOCATION
# =========================

DB_PATH = Path(__file__).resolve().parent / "grievances.db"
print("Application DB path:", DB_PATH.resolve())
# =========================
# UTC TO IST CONVERSION
# =========================

def convert_to_ist(timestamp):

    if not timestamp:
        return None

    try:
        utc_time = datetime.strptime(
            timestamp,
            "%Y-%m-%d %H:%M:%S"
        )

        ist_time = utc_time + timedelta(hours=5, minutes=30)

        return ist_time.strftime("%d-%m-%Y %I:%M:%S %p IST")

    except (ValueError, TypeError):
        return timestamp

def calculate_sla_deadline(severity):

    sla_durations = {
        "critical": timedelta(hours=24),
        "high": timedelta(days=3),
        "medium": timedelta(days=7),
        "low": timedelta(days=15)
    }

    duration = sla_durations.get(
        (severity or "").strip().lower()
    )

    if duration is None:
        return None

    deadline = datetime.utcnow() + duration

    return deadline.strftime(
        "%Y-%m-%d %H:%M:%S"
    )
def backfill_sla_deadlines():

    sla_durations = {
        "critical": timedelta(hours=24),
        "high": timedelta(days=3),
        "medium": timedelta(days=7),
        "low": timedelta(days=15)
    }

    conn = get_connection()

    try:

        # Find existing grievances without an SLA deadline
        grievances = conn.execute("""
            SELECT grievance_id, severity, created_at
            FROM grievances
            WHERE sla_deadline IS NULL
        """).fetchall()

        for grievance in grievances:

            severity = (
                grievance["severity"] or ""
            ).strip().lower()

            duration = sla_durations.get(severity)

            if duration is None:
                continue

            if not grievance["created_at"]:
                continue

            try:
                created_at = datetime.fromisoformat(
                    str(grievance["created_at"])
                )

                deadline = created_at + duration

                conn.execute("""
                    UPDATE grievances
                    SET sla_deadline = ?
                    WHERE grievance_id = ?
                      AND sla_deadline IS NULL
                """, (
                    deadline.strftime("%Y-%m-%d %H:%M:%S"),
                    grievance["grievance_id"]
                ))

            except (ValueError, TypeError):
                continue

        conn.commit()

    finally:
        conn.close()

def check_and_escalate_overdue_grievances():

    conn = get_connection()

    try:

        cursor = conn.execute("""
            UPDATE grievances

            SET
                is_escalated = 1,
                escalated_at = CURRENT_TIMESTAMP

            WHERE
                sla_deadline IS NOT NULL
                AND sla_deadline <= CURRENT_TIMESTAMP
                AND is_escalated = 0
                AND LOWER(TRIM(status)) != 'resolved'
        """)

        conn.commit()

        return cursor.rowcount

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

def get_sla_stats():

    conn = get_connection()

    try:

        overdue = conn.execute("""
            SELECT COUNT(*)
            FROM grievances
            WHERE sla_deadline IS NOT NULL
              AND sla_deadline <= CURRENT_TIMESTAMP
              AND LOWER(TRIM(status)) != 'resolved'
        """).fetchone()[0]

        escalated = conn.execute("""
            SELECT COUNT(*)
            FROM grievances
            WHERE is_escalated = 1
        """).fetchone()[0]

        return {
            "overdue": overdue,
            "escalated": escalated
        }

    finally:
        conn.close()
# =========================
# DATABASE CONNECTION
# =========================

def get_connection():

    conn = sqlite3.connect(DB_PATH)

    conn.row_factory = sqlite3.Row

    # Enable foreign key support
    conn.execute("PRAGMA foreign_keys = ON")

    return conn


# =========================
# INITIALIZE DATABASE
# =========================

def init_db():

    conn = get_connection()

    try:

        # Create users table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                full_name TEXT NOT NULL,

                email TEXT UNIQUE NOT NULL,

                password_hash TEXT NOT NULL,

                role TEXT NOT NULL DEFAULT 'citizen'
                    CHECK(role IN ('citizen', 'admin')),

                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP

            )
        """)

        # Create grievances table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS grievances (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                grievance_id TEXT UNIQUE NOT NULL,

                category TEXT NOT NULL,

                description TEXT NOT NULL,

                location TEXT,

                image_filename TEXT,

                status TEXT DEFAULT 'Submitted',

                severity TEXT DEFAULT 'Pending',

                department TEXT DEFAULT 'Unassigned',

                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP

            )
        """)

        # Check existing grievance columns
        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(grievances)"
            ).fetchall()
        }

        # Add missing columns safely
        migrations = {
            "department": "TEXT DEFAULT 'Unassigned'",
            "potholes_detected": "INTEGER DEFAULT 0",
            "detection_confidence": "REAL DEFAULT 0",
            "latitude": "REAL",
            "longitude": "REAL",
            "user_id": "INTEGER REFERENCES users(id)",
            "sla_deadline": "TIMESTAMP",
            "is_escalated": "INTEGER DEFAULT 0",
            "escalated_at": "TIMESTAMP"
        }

        for column, definition in migrations.items():

            if column not in columns:

                conn.execute(
                    f"ALTER TABLE grievances ADD COLUMN {column} {definition}"
                )
            # Create duplicate grievance review table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS duplicate_reviews (

                    id INTEGER PRIMARY KEY AUTOINCREMENT,

                    grievance_id TEXT NOT NULL,

                    possible_duplicate_id TEXT NOT NULL,

                    similarity REAL DEFAULT 0,

                    cosine_similarity REAL DEFAULT 0,

                    sequence_similarity REAL DEFAULT 0,

                    distance REAL,

                    review_status TEXT DEFAULT 'Pending'
                        CHECK(
                            review_status IN (
                                'Pending',
                                'Confirmed Duplicate',
                                'Not Duplicate'
                            )
                        ),

                    reviewed_by INTEGER,

                    reviewed_at TIMESTAMP,

                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                    FOREIGN KEY (grievance_id)
                        REFERENCES grievances(grievance_id),

                    FOREIGN KEY (possible_duplicate_id)
                        REFERENCES grievances(grievance_id),

                    FOREIGN KEY (reviewed_by)
                        REFERENCES users(id),

                    UNIQUE (grievance_id, possible_duplicate_id)

                )
            """)

            # Index for faster duplicate review lookup
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_duplicate_reviews_status
                ON duplicate_reviews(review_status)
            """)

        # Index for faster citizen grievance lookup
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_grievances_user_id
            ON grievances(user_id)
        """)
        # Create citizen notifications table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                user_id INTEGER NOT NULL,

                grievance_id TEXT NOT NULL,

                message TEXT NOT NULL,

                is_read INTEGER DEFAULT 0,

                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (user_id)
                    REFERENCES users(id),

                FOREIGN KEY (grievance_id)
                    REFERENCES grievances(grievance_id)

            )
        """)


        # Index for faster citizen notification lookup
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_notifications_user_id
            ON notifications(user_id)
        """)

        # Create citizen feedback table
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback (

                id INTEGER PRIMARY KEY AUTOINCREMENT,

                grievance_id TEXT NOT NULL UNIQUE,

                user_id INTEGER NOT NULL,

                rating INTEGER NOT NULL
                    CHECK(rating BETWEEN 1 AND 5),

                comment TEXT,

                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

                FOREIGN KEY (grievance_id)
                    REFERENCES grievances(grievance_id),

                FOREIGN KEY (user_id)
                    REFERENCES users(id)

            )
        """)

        # Index for faster feedback lookup
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_feedback_user_id
            ON feedback(user_id)
        """)

        conn.commit()


    finally:
        conn.close()


# =========================
# USER MANAGEMENT
# =========================

def create_user(full_name, email, password_hash, role="citizen"):

    conn = get_connection()

    try:

        cursor = conn.execute("""
            INSERT INTO users
            (full_name, email, password_hash, role)
            VALUES (?, ?, ?, ?)
        """, (
            full_name,
            email.strip().lower(),
            password_hash,
            role
        ))

        conn.commit()

        return cursor.lastrowid

    finally:
        conn.close()


def get_user_by_email(email):

    conn = get_connection()

    try:

        user = conn.execute("""
            SELECT *
            FROM users
            WHERE email = ?
        """, (email.strip().lower(),)).fetchone()

        return dict(user) if user else None

    finally:
        conn.close()


def get_user_by_id(user_id):

    conn = get_connection()

    try:

        user = conn.execute("""
            SELECT id, full_name, email, role, created_at
            FROM users
            WHERE id = ?
        """, (user_id,)).fetchone()

        return dict(user) if user else None

    finally:
        conn.close()


# =========================
# INSERT GRIEVANCE
# =========================

def insert_grievance(
        grievance_id,
        category,
        description,
        location,
        image_filename,
        severity,
        department,
        potholes_detected=0,
        detection_confidence=0.0,
        latitude=None,
        longitude=None,
        user_id=None,

):
    sla_deadline = calculate_sla_deadline(severity)
    conn = get_connection()

    try:

        conn.execute("""
            INSERT INTO grievances
            (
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
                user_id,
                sla_deadline
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,?)
        """, (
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
            user_id,
            sla_deadline
        ))

        conn.commit()

    finally:
        conn.close()

# =========================
# CITIZEN GRIEVANCES
# =========================

def get_user_grievances(user_id):

    conn = get_connection()

    try:

        rows = conn.execute("""
            SELECT *
            FROM grievances
            WHERE user_id = ?
            ORDER BY created_at DESC
        """, (user_id,)).fetchall()

        grievances = [dict(row) for row in rows]

        for grievance in grievances:
            grievance["created_at"] = convert_to_ist(
                grievance["created_at"]
            )

        return grievances

    finally:
        conn.close()
# =========================
# GET ALL GRIEVANCES - ADMIN
# =========================


def get_all_grievances():

    conn = get_connection()

    try:

        rows = conn.execute("""
            SELECT *
            FROM grievances
            ORDER BY created_at DESC
        """).fetchall()

        grievances = [dict(row) for row in rows]

        for grievance in grievances:

            # Check overdue status using original UTC timestamp
            deadline = grievance.get("sla_deadline")

            try:
                deadline_time = (
                    datetime.fromisoformat(str(deadline))
                    if deadline else None
                )
            except (ValueError, TypeError):
                deadline_time = None

            status = (
                grievance.get("status") or ""
            ).strip().lower()

            grievance["is_overdue"] = (
                deadline_time is not None
                and deadline_time <= datetime.utcnow()
                and status != "resolved"
            )

            # Convert timestamps to IST for display
            grievance["created_at"] = convert_to_ist(
                grievance["created_at"]
            )

            grievance["sla_deadline"] = convert_to_ist(
                grievance["sla_deadline"]
            )

        return grievances

    finally:
        conn.close()


# =========================
# SAVE DUPLICATE REVIEWS
# =========================


def save_duplicate_reviews(grievance_id, potential_duplicates):

    conn = get_connection()
    inserted_count = 0

    try:
        for duplicate in potential_duplicates:

            duplicate_id = duplicate.get("grievance_id")

            # Ignore invalid IDs and self-comparisons
            if not duplicate_id or duplicate_id == grievance_id:
                continue

            # Check both directions of the grievance pair
            existing_pair = conn.execute("""
                SELECT id
                FROM duplicate_reviews
                WHERE
                    (grievance_id = ? AND possible_duplicate_id = ?)
                    OR
                    (grievance_id = ? AND possible_duplicate_id = ?)
                LIMIT 1
            """, (
                grievance_id,
                duplicate_id,
                duplicate_id,
                grievance_id
            )).fetchone()

            # Do not insert an existing pair again
            if existing_pair:
                continue

            cursor = conn.execute("""
                INSERT INTO duplicate_reviews
                (
                    grievance_id,
                    possible_duplicate_id,
                    similarity,
                    cosine_similarity,
                    sequence_similarity,
                    distance
                )
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                grievance_id,
                duplicate_id,
                duplicate.get("similarity", 0),
                duplicate.get("cosine_similarity", 0),
                duplicate.get("sequence_similarity", 0),
                duplicate.get("distance")
            ))

            inserted_count += cursor.rowcount

        conn.commit()
        return inserted_count

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()



def update_grievance_status(grievance_id, new_status):

    allowed_statuses = [
        "Pending",
        "Submitted",
        "In Progress",
        "Resolved"
    ]

    if new_status not in allowed_statuses:
        return False

    conn = get_connection()

    try:
        grievance = conn.execute("""
            SELECT user_id, status
            FROM grievances
            WHERE grievance_id = ?
        """, (grievance_id,)).fetchone()

        if not grievance:
            return False

        user_id = grievance["user_id"]
        old_status = grievance["status"]

        # Prevent manually changing a confirmed duplicate.
        if old_status == "Duplicate":
            return False

        conn.execute("""
            UPDATE grievances
            SET status = ?
            WHERE grievance_id = ?
        """, (
            new_status,
            grievance_id
        ))

        # Notify the citizen about the original grievance.
        if old_status != new_status and user_id is not None:

            message = (
                f"Your grievance {grievance_id} "
                f"status has been updated from "
                f"{old_status} to {new_status}."
            )

            conn.execute("""
                INSERT INTO notifications
                (user_id, grievance_id, message)
                VALUES (?, ?, ?)
            """, (
                user_id,
                grievance_id,
                message
            ))

        # When the original grievance becomes Resolved,
        # resolve every admin-confirmed duplicate linked to it.
        if new_status == "Resolved" and old_status != "Resolved":

            confirmed_duplicates = conn.execute("""
                SELECT DISTINCT
                    g.grievance_id,
                    g.user_id,
                    g.status
                FROM duplicate_reviews AS dr
                JOIN grievances AS g
                    ON g.grievance_id = dr.grievance_id
                WHERE dr.possible_duplicate_id = ?
                  AND dr.review_status = 'Confirmed Duplicate'
                  AND g.status != 'Resolved'
            """, (grievance_id,)).fetchall()

            for duplicate in confirmed_duplicates:

                duplicate_id = duplicate["grievance_id"]
                duplicate_user_id = duplicate["user_id"]
                duplicate_old_status = duplicate["status"]

                conn.execute("""
                    UPDATE grievances
                    SET status = 'Resolved'
                    WHERE grievance_id = ?
                """, (duplicate_id,))

                if duplicate_user_id is not None:

                    message = (
                        f"Your grievance {duplicate_id} "
                        f"has been marked Resolved because "
                        f"the linked original grievance "
                        f"{grievance_id} has been resolved."
                    )

                    conn.execute("""
                        INSERT INTO notifications
                        (user_id, grievance_id, message)
                        VALUES (?, ?, ?)
                    """, (
                        duplicate_user_id,
                        duplicate_id,
                        message
                    ))

        conn.commit()
        return True

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

def get_user_notifications(user_id, unread_only=False):

    conn = get_connection()

    try:

        query = """
            SELECT
                id,
                grievance_id,
                message,
                is_read,
                created_at
            FROM notifications
            WHERE user_id = ?
        """

        if unread_only:
            query += " AND is_read = 0"

        query += " ORDER BY created_at DESC, id DESC"

        rows = conn.execute(
            query,
            (user_id,)
        ).fetchall()

        notifications = [dict(row) for row in rows]

        for notification in notifications:
            notification["created_at"] = convert_to_ist(
                notification["created_at"]
            )

        return notifications

    finally:
        conn.close()


def get_unread_notification_count(user_id):

    conn = get_connection()

    try:

        row = conn.execute("""
            SELECT COUNT(*)
            FROM notifications
            WHERE user_id = ?
              AND is_read = 0
        """, (user_id,)).fetchone()

        return row[0] if row else 0

    finally:
        conn.close()


def mark_notification_read(notification_id, user_id):

    conn = get_connection()

    try:

        cursor = conn.execute("""
            UPDATE notifications
            SET is_read = 1
            WHERE id = ?
              AND user_id = ?
        """, (notification_id, user_id))

        conn.commit()

        return cursor.rowcount > 0

    finally:
        conn.close()

# =========================
# GPS GRIEVANCES
# =========================


def get_grievances_with_gps():

    conn = get_connection()

    try:

        rows = conn.execute("""
            SELECT
                grievance_id,
                category,
                description,
                latitude,
                longitude,
                severity,
                department,
                status,
                image_filename
            FROM grievances
            WHERE latitude IS NOT NULL
              AND longitude IS NOT NULL
        """).fetchall()

        return [dict(row) for row in rows]

    finally:
        conn.close()
# =========================
# GET DUPLICATE REVIEWS
# =========================


def get_duplicate_reviews(review_status="Pending"):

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

            WHERE dr.review_status = ?

            ORDER BY
                dr.similarity DESC,
                dr.created_at DESC

        """, (review_status,)).fetchall()

        return [dict(row) for row in rows]

    finally:
        conn.close()


def get_duplicate_review_stats():

    conn = get_connection()

    try:

        row = conn.execute("""
            SELECT

                COUNT(*) AS total,

                SUM(
                    CASE
                        WHEN review_status = 'Pending'
                        THEN 1 ELSE 0
                    END
                ) AS pending,

                SUM(
                    CASE
                        WHEN review_status = 'Confirmed Duplicate'
                        THEN 1 ELSE 0
                    END
                ) AS confirmed,

                SUM(
                    CASE
                        WHEN review_status = 'Not Duplicate'
                        THEN 1 ELSE 0
                    END
                ) AS not_duplicate

            FROM duplicate_reviews

        """).fetchone()

        stats = dict(row)

        total = stats["total"] or 0
        pending = stats["pending"] or 0
        confirmed = stats["confirmed"] or 0
        not_duplicate = stats["not_duplicate"] or 0

        reviewed = confirmed + not_duplicate

        stats["reviewed"] = reviewed

        stats["completion_percentage"] = round(
            (reviewed / total) * 100,
            2
        ) if total > 0 else 0

        return stats

    finally:
        conn.close()

# =========================
# UPDATE DUPLICATE REVIEW
# =========================

def update_duplicate_review(review_id, review_status, reviewed_by):

    allowed_statuses = [
        "Pending",
        "Confirmed Duplicate",
        "Not Duplicate"
    ]

    if review_status not in allowed_statuses:
        return False

    conn = get_connection()

    try:
        review = conn.execute("""
            SELECT
                grievance_id,
                possible_duplicate_id
            FROM duplicate_reviews
            WHERE id = ?
        """, (review_id,)).fetchone()

        if not review:
            return False

        duplicate_id = review["grievance_id"]
        original_id = review["possible_duplicate_id"]

        conn.execute("""
            UPDATE duplicate_reviews
            SET
                review_status = ?,
                reviewed_by = ?,
                reviewed_at = CURRENT_TIMESTAMP
            WHERE id = ?
        """, (
            review_status,
            reviewed_by,
            review_id
        ))

        if review_status == "Confirmed Duplicate":

            original = conn.execute("""
                SELECT status
                FROM grievances
                WHERE grievance_id = ?
            """, (original_id,)).fetchone()

            duplicate = conn.execute("""
                SELECT user_id, status
                FROM grievances
                WHERE grievance_id = ?
            """, (duplicate_id,)).fetchone()

            if original and duplicate:

                # If the original is already resolved,
                # resolve the newly confirmed duplicate too.
                if original["status"] == "Resolved":
                    new_status = "Resolved"
                else:
                    new_status = "Duplicate"

                old_status = duplicate["status"]
                user_id = duplicate["user_id"]

                conn.execute("""
                    UPDATE grievances
                    SET status = ?
                    WHERE grievance_id = ?
                """, (
                    new_status,
                    duplicate_id
                ))

                if old_status != new_status and user_id is not None:

                    message = (
                        f"Your grievance {duplicate_id} "
                        f"has been updated to {new_status} "
                        f"after admin confirmation of its "
                        f"relationship with {original_id}."
                    )

                    conn.execute("""
                        INSERT INTO notifications
                        (user_id, grievance_id, message)
                        VALUES (?, ?, ?)
                    """, (
                        user_id,
                        duplicate_id,
                        message
                    ))

        conn.commit()
        return True

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

def submit_feedback(grievance_id, user_id, rating, comment=None):

    # Validate rating
    try:
        rating = int(rating)
    except (ValueError, TypeError):
        return False

    if rating < 1 or rating > 5:
        return False

    conn = get_connection()

    try:

        # Verify grievance ownership and resolution status
        grievance = conn.execute("""
            SELECT user_id, status
            FROM grievances
            WHERE grievance_id = ?
        """, (grievance_id,)).fetchone()

        if not grievance:
            return False

        if grievance["user_id"] != user_id:
            return False

        if (grievance["status"] or "").strip().lower() != "resolved":
            return False

        # Insert feedback
        cursor = conn.execute("""
            INSERT OR IGNORE INTO feedback
            (
                grievance_id,
                user_id,
                rating,
                comment
            )
            VALUES (?, ?, ?, ?)
        """, (
            grievance_id,
            user_id,
            rating,
            comment.strip() if comment else None
        ))

        conn.commit()

        return cursor.rowcount > 0

    except Exception:
        conn.rollback()
        raise

    finally:
        conn.close()

def get_all_feedback():

    conn = get_connection()

    try:

        rows = conn.execute("""
            SELECT
                f.id,
                f.grievance_id,
                f.user_id,
                u.full_name,
                u.email,
                f.rating,
                f.comment,
                f.created_at

            FROM feedback f

            JOIN users u
                ON f.user_id = u.id

            ORDER BY f.created_at DESC, f.id DESC
        """).fetchall()

        feedback_list = [dict(row) for row in rows]

        for feedback in feedback_list:

            feedback["created_at"] = convert_to_ist(
                feedback["created_at"]
            )

        return feedback_list

    finally:
        conn.close()
def get_user_feedback(user_id):

    conn = get_connection()

    try:

        rows = conn.execute("""
            SELECT grievance_id
            FROM feedback
            WHERE user_id = ?
        """, (user_id,)).fetchall()

        return {
            row["grievance_id"]
            for row in rows
        }

    finally:
        conn.close()