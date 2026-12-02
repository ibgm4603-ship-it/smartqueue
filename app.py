import os
import sqlite3
import mysql.connector
import qrcode
from flask import Flask, flash, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get(
    "SECRET_KEY", "sq_9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f0a9b8c7d6e"
)

QR_FOLDER = os.path.join("static", "qrcodes")
os.makedirs(QR_FOLDER, exist_ok=True)

DB_CONFIG = {
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": int(os.environ.get("DB_PORT", 3306)),
    "user": os.environ.get("DB_USER", "root"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "database": os.environ.get("DB_NAME", "smartqueue_db"),
}


def use_sqlite():
    # Use SQLite on Render unless external DB_HOST is explicitly provided
    if os.environ.get("USE_SQLITE", "").lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("DB_HOST"):
        return False
    return bool(os.environ.get("RENDER"))


def get_sqlite_path():
    # /tmp is writable on Render free instances
    if os.environ.get("RENDER"):
        return "/tmp/smartqueue.db"
    return "smartqueue.db"


class DBConnectionWrapper:
    def __init__(self, raw_conn, is_sqlite):
        self.raw_conn = raw_conn
        self.is_sqlite = is_sqlite

    def cursor(self, dictionary=True):
        if self.is_sqlite:
            self.raw_conn.row_factory = sqlite3.Row
            return DBCursorWrapper(self.raw_conn.cursor(), is_sqlite=True)
        return self.raw_conn.cursor(dictionary=dictionary)

    def commit(self):
        self.raw_conn.commit()

    def close(self):
        self.raw_conn.close()


class DBCursorWrapper:
    def __init__(self, raw_cursor, is_sqlite):
        self.raw_cursor = raw_cursor
        self.is_sqlite = is_sqlite

    def _adapt_sql(self, sql):
        if not self.is_sqlite:
            return sql
        adapted = sql.replace("%s", "?")
        adapted = adapted.replace("INT AUTO_INCREMENT PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
        adapted = adapted.replace("TIMESTAMP DEFAULT CURRENT_TIMESTAMP", "TEXT DEFAULT CURRENT_TIMESTAMP")
        adapted = adapted.replace("ENUM('admin', 'staff') NOT NULL DEFAULT 'staff'", "TEXT NOT NULL DEFAULT 'staff'")
        adapted = adapted.replace("LOWER(status)", "LOWER(status)")
        return adapted

    def execute(self, sql, params=None):
        adapted_sql = self._adapt_sql(sql)
        if params is not None:
            return self.raw_cursor.execute(adapted_sql, params)
        return self.raw_cursor.execute(adapted_sql)

    def executemany(self, sql, seq_of_params):
        adapted_sql = self._adapt_sql(sql)
        return self.raw_cursor.executemany(adapted_sql, seq_of_params)

    def fetchone(self):
        row = self.raw_cursor.fetchone()
        if row is None:
            return None
        if self.is_sqlite and isinstance(row, sqlite3.Row):
            return dict(row)
        return row

    def fetchall(self):
        rows = self.raw_cursor.fetchall()
        if self.is_sqlite:
            return [dict(r) if isinstance(r, sqlite3.Row) else r for r in rows]
        return rows

    @property
    def lastrowid(self):
        return self.raw_cursor.lastrowid

    def close(self):
        self.raw_cursor.close()


def get_db():
    if use_sqlite():
        conn = sqlite3.connect(get_sqlite_path(), check_same_thread=False)
        return DBConnectionWrapper(conn, is_sqlite=True)
    conn = mysql.connector.connect(**DB_CONFIG)
    return DBConnectionWrapper(conn, is_sqlite=False)


def get_dept_avg_mins(dept_row):
    if not dept_row:
        return 10
    val = dept_row.get("avg_service_minutes")
    if val is None:
        val = dept_row.get("avg_service_mins")
    return int(val) if val else 10


def ensure_database_schema():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(50) UNIQUE NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            full_name VARCHAR(100) NOT NULL,
            role ENUM('admin', 'staff') NOT NULL DEFAULT 'staff',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS departments (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            code VARCHAR(20) NOT NULL,
            avg_service_minutes INT NOT NULL DEFAULT 10,
            is_open INT NOT NULL DEFAULT 1
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS queue_tickets (
            id INT AUTO_INCREMENT PRIMARY KEY,
            ticket_code VARCHAR(30) NOT NULL,
            patient_name VARCHAR(120) NOT NULL,
            phone VARCHAR(30) NULL,
            department_id INT NOT NULL,
            booking_type VARCHAR(30) NOT NULL DEFAULT 'walk_in',
            appointment_date VARCHAR(30) NULL,
            time_slot VARCHAR(30) NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'waiting',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("SELECT COUNT(*) AS cnt FROM users")
    if cursor.fetchone()["cnt"] == 0:
        users = [
            ("admin", generate_password_hash("admin123"), "Hospital Administrator", "admin"),
            ("staff1", generate_password_hash("staff123"), "OPD Nurse / Staff", "staff"),
        ]
        cursor.executemany(
            "INSERT INTO users (username, password_hash, full_name, role) VALUES (%s, %s, %s, %s)",
            users,
        )

    cursor.execute("SELECT COUNT(*) AS cnt FROM departments")
    if cursor.fetchone()["cnt"] == 0:
        departments = [
            ("General OPD", "OPD", 10, 1),
            ("Laboratory", "LAB", 15, 1),
            ("Pharmacy", "PHR", 8, 1),
        ]
        cursor.executemany(
            "INSERT INTO departments (name, code, avg_service_minutes, is_open) VALUES (%s, %s, %s, %s)",
            departments,
        )

    if not use_sqlite():
        required_columns = {
            "phone": "VARCHAR(30) NULL AFTER patient_name",
            "booking_type": "VARCHAR(30) NOT NULL DEFAULT 'walk_in'",
            "appointment_date": "DATE NULL",
            "time_slot": "VARCHAR(30) NULL",
        }
        for col_name, col_def in required_columns.items():
            cursor.execute(f"SHOW COLUMNS FROM queue_tickets LIKE '{col_name}'")
            if not cursor.fetchone():
                cursor.execute(f"ALTER TABLE queue_tickets ADD COLUMN {col_name} {col_def}")

    conn.commit()
    cursor.close()
    conn.close()


try:
    ensure_database_schema()
except Exception as e:
    print(f"Schema init warning: {e}")


def save_qr_image(data_text, filename):
    qr = qrcode.QRCode(version=1, box_size=6, border=2)
    qr.add_data(data_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    filepath = os.path.join(QR_FOLDER, filename)
    img.save(filepath)
    return filename


# -------------------- AUTH ROUTES --------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM users WHERE username = %s", (username,))
        user = cursor.fetchone()
        cursor.close()
        conn.close()

        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["full_name"] = user["full_name"]
            session["role"] = user["role"]
            if user["role"] == "admin":
                return redirect("/admin")
            return redirect("/staff")
        else:
            error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


# -------------------- PATIENT PORTAL --------------------
@app.route("/", methods=["GET", "POST"])
@app.route("/book", methods=["GET", "POST"])
def index():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM departments WHERE is_open = 1 ORDER BY id ASC")
    raw_departments = cursor.fetchall()
    departments = []
    for d in raw_departments:
        d_copy = dict(d)
        d_copy["avg_service_mins"] = get_dept_avg_mins(d)
        departments.append(d_copy)

    created = None
    lookup_code = request.args.get("lookup_code", "").strip().upper()
    found_ticket = None

    if request.method == "POST":
        patient_name = request.form.get("patient_name", "").strip()
        phone = (
            request.form.get("phone_number")
            or request.form.get("phone")
            or ""
        ).strip()
        department_id = request.form.get("department_id")
        visit_type = (
            request.form.get("visit_type")
            or request.form.get("booking_type")
            or "walk_in"
        ).strip()
        appointment_date = request.form.get("appointment_date") or None
        appointment_time = (
            request.form.get("appointment_time")
            or request.form.get("time_slot")
            or None
        )

        cursor.execute("SELECT * FROM departments WHERE id = %s", (department_id,))
        dept = cursor.fetchone()

        if dept and patient_name:
            cursor.execute(
                "SELECT COUNT(*) AS cnt FROM queue_tickets WHERE department_id = %s",
                (department_id,),
            )
            count = cursor.fetchone()["cnt"]
            ticket_number = 101 + count
            ticket_code = f"{dept['code']}-{ticket_number}"

            cursor.execute(
                """
                INSERT INTO queue_tickets
                (ticket_code, patient_name, phone, department_id, booking_type, appointment_date, time_slot, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'waiting')
                """,
                (
                    ticket_code,
                    patient_name,
                    phone,
                    department_id,
                    visit_type,
                    appointment_date,
                    appointment_time,
                ),
            )
            new_ticket_id = cursor.lastrowid
            conn.commit()

            cursor.execute(
                """
                SELECT COUNT(*) AS ahead FROM queue_tickets
                WHERE department_id = %s AND status = 'waiting' AND id < %s
                """,
                (department_id, new_ticket_id),
            )
            people_ahead = cursor.fetchone()["ahead"]
            avg_mins = get_dept_avg_mins(dept)
            est_wait = people_ahead * avg_mins

            qr_filename = f"{ticket_code}.png"
            save_qr_image(
                f"SmartQueue Ticket: {ticket_code} | {patient_name}",
                qr_filename,
            )

            created = {
                "ticket_code": ticket_code,
                "patient_name": patient_name,
                "dept_name": dept["name"],
                "department_name": dept["name"],
                "visit_type": visit_type,
                "booking_type": visit_type,
                "appointment_date": appointment_date,
                "appointment_time": appointment_time,
                "time_slot": appointment_time,
                "people_ahead": people_ahead,
                "est_wait": est_wait,
                "qr_filename": qr_filename,
            }

    if lookup_code:
        cursor.execute(
            """
            SELECT qt.*, d.name AS dept_name, d.code AS dept_code,
                   d.avg_service_minutes
            FROM queue_tickets qt
            JOIN departments d ON qt.department_id = d.id
            WHERE qt.ticket_code = %s
            """,
            (lookup_code,),
        )
        t_row = cursor.fetchone()
        if t_row:
            cursor.execute(
                """
                SELECT COUNT(*) AS ahead FROM queue_tickets
                WHERE department_id = %s AND status = 'waiting' AND id < %s
                """,
                (t_row["department_id"], t_row["id"]),
            )
            ahead = cursor.fetchone()["ahead"]
            avg_m = get_dept_avg_mins(t_row)
            found_ticket = dict(t_row)
            found_ticket["visit_type"] = t_row.get("booking_type") or "walk_in"
            found_ticket["appointment_time"] = t_row.get("time_slot") or ""
            found_ticket["people_ahead"] = ahead
            found_ticket["est_wait"] = ahead * avg_m

    cursor.execute("""
        SELECT qt.*, d.name AS dept_name, d.code AS dept_code
        FROM queue_tickets qt
        JOIN departments d ON qt.department_id = d.id
        WHERE qt.status IN ('waiting', 'serving')
        ORDER BY qt.id ASC
    """)
    raw_tickets = cursor.fetchall()
    tickets = []
    for row in raw_tickets:
        item = dict(row)
        item["visit_type"] = row.get("booking_type") or "walk_in"
        item["appointment_time"] = row.get("time_slot") or ""
        tickets.append(item)

    cursor.close()
    conn.close()

    return render_template(
        "index.html",
        departments=departments,
        created=created,
        lookup_code=lookup_code,
        found_ticket=found_ticket,
        tickets=tickets,
    )


# -------------------- TV DISPLAY --------------------
@app.route("/display")
def display():
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM departments WHERE is_open = 1 ORDER BY id ASC")
    departments = cursor.fetchall()

    board = []
    for dept in departments:
        dept_id = dept["id"]

        cursor.execute(
            """
            SELECT * FROM queue_tickets
            WHERE department_id = %s AND LOWER(status) = 'serving'
            ORDER BY id DESC LIMIT 1
            """,
            (dept_id,),
        )
        serving = cursor.fetchone()

        cursor.execute(
            """
            SELECT * FROM queue_tickets
            WHERE department_id = %s AND LOWER(status) = 'waiting'
            ORDER BY id ASC
            """,
            (dept_id,),
        )
        waiting_rows = cursor.fetchall()
        next_up = waiting_rows[0] if waiting_rows else None

        board.append(
            {
                "id": dept_id,
                "name": dept["name"],
                "code": dept["code"],
                "serving": serving,
                "next_up": next_up,
                "waiting_count": len(waiting_rows),
            }
        )

    cursor.close()
    conn.close()

    return render_template("display.html", board=board)


# -------------------- STAFF DASHBOARD --------------------
@app.route("/staff", methods=["GET", "POST"])
def staff_dashboard():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    selected_dept_id = request.args.get("department_id", type=int)
    if not selected_dept_id and departments:
        selected_dept_id = departments[0]["id"]

    if request.method == "POST":
        action = request.form.get("action")
        selected_dept_id = int(request.form.get("department_id", selected_dept_id or 1))

        if action == "call_next":
            cursor.execute(
                """
                UPDATE queue_tickets
                SET status = 'completed'
                WHERE department_id = %s AND LOWER(status) = 'serving'
                """,
                (selected_dept_id,),
            )
            cursor.execute(
                """
                SELECT id FROM queue_tickets
                WHERE department_id = %s AND LOWER(status) = 'waiting'
                ORDER BY id ASC LIMIT 1
                """,
                (selected_dept_id,),
            )
            next_ticket = cursor.fetchone()
            if next_ticket:
                cursor.execute(
                    "UPDATE queue_tickets SET status = 'serving' WHERE id = %s",
                    (next_ticket["id"],),
                )
            conn.commit()

        elif action == "complete_ticket":
            ticket_id = request.form.get("ticket_id")
            cursor.execute(
                "UPDATE queue_tickets SET status = 'completed' WHERE id = %s",
                (ticket_id,),
            )
            conn.commit()

        elif action == "cancel_ticket":
            ticket_id = request.form.get("ticket_id")
            cursor.execute(
                "UPDATE queue_tickets SET status = 'cancelled' WHERE id = %s",
                (ticket_id,),
            )
            conn.commit()

    cursor.execute(
        """
        SELECT * FROM queue_tickets
        WHERE department_id = %s AND LOWER(status) = 'serving'
        ORDER BY id ASC LIMIT 1
        """,
        (selected_dept_id,),
    )
    currently_serving = cursor.fetchone()

    cursor.execute(
        """
        SELECT * FROM queue_tickets
        WHERE department_id = %s AND LOWER(status) = 'waiting'
        ORDER BY id ASC
        """,
        (selected_dept_id,),
    )
    waiting_list = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template(
        "staff.html",
        departments=departments,
        selected_dept_id=selected_dept_id,
        currently_serving=currently_serving,
        waiting_list=waiting_list,
    )


# -------------------- ADMIN DASHBOARD --------------------
@app.route("/admin", methods=["GET", "POST"])
def admin_dashboard():
    if session.get("role") != "admin":
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    if request.method == "POST":
        action = request.form.get("action")
        if action == "add_dept":
            name = request.form.get("name", "").strip()
            code = request.form.get("code", "").strip().upper()
            avg_mins = int(request.form.get("avg_service_mins") or 10)
            if name and code:
                cursor.execute(
                    """
                    INSERT INTO departments (name, code, avg_service_minutes, is_open)
                    VALUES (%s, %s, %s, 1)
                    """,
                    (name, code, avg_mins),
                )
                conn.commit()
                flash("Department added successfully.", "success")
        cursor.close()
        conn.close()
        return redirect("/admin")

    cursor.execute("""
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN LOWER(status) = 'waiting' THEN 1 ELSE 0 END) AS waiting,
            SUM(CASE WHEN LOWER(status) = 'serving' THEN 1 ELSE 0 END) AS serving,
            SUM(CASE WHEN LOWER(status) = 'completed' THEN 1 ELSE 0 END) AS completed
        FROM queue_tickets
    """)
    row = cursor.fetchone() or {}
    stats = {
        "total": int(row.get("total") or 0),
        "waiting": int(row.get("waiting") or 0),
        "serving": int(row.get("serving") or 0),
        "completed": int(row.get("completed") or 0),
    }

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    raw_depts = cursor.fetchall()
    departments = []
    for d in raw_depts:
        item = dict(d)
        item["avg_service_mins"] = get_dept_avg_mins(d)
        item["is_open"] = int(d.get("is_open") if d.get("is_open") is not None else 1)
        departments.append(item)

    cursor.close()
    conn.close()

    return render_template("admin.html", stats=stats, departments=departments)


@app.route("/admin/add-dept", methods=["POST"])
def admin_add_dept():
    if session.get("role") != "admin":
        return redirect("/login")

    name = request.form.get("name", "").strip()
    code = request.form.get("code", "").strip().upper()
    avg_mins = int(request.form.get("avg_service_mins") or 10)

    if name and code:
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute(
            """
            INSERT INTO departments (name, code, avg_service_minutes, is_open)
            VALUES (%s, %s, %s, 1)
            """,
            (name, code, avg_mins),
        )
        conn.commit()
        cursor.close()
        conn.close()
        flash("Department added successfully.", "success")

    return redirect("/admin")


@app.route("/admin/update-dept/<int:dept_id>", methods=["POST"])
def admin_update_dept(dept_id):
    if session.get("role") != "admin":
        return redirect("/login")

    avg_mins = int(request.form.get("avg_service_mins") or 10)
    is_open = int(request.form.get("is_open") if request.form.get("is_open") is not None else 1)

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        """
        UPDATE departments
        SET avg_service_minutes = %s, is_open = %s
        WHERE id = %s
        """,
        (avg_mins, is_open, dept_id),
    )
    conn.commit()
    cursor.close()
    conn.close()
    flash("Department updated successfully.", "success")

    return redirect("/admin")


if __name__ == "__main__":
    ensure_database_schema()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
