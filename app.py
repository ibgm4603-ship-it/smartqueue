import os
import sqlite3
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, session
import qrcode

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "smartqueue-secret-key-2026")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SQLITE_PATH", os.path.join(BASE_DIR, "smartqueue.db"))
QR_DIR = os.path.join(BASE_DIR, "static", "qrcodes")
os.makedirs(QR_DIR, exist_ok=True)


class DictCursorWrapper:
    def __init__(self, cursor):
        self._cursor = cursor

    def _adapt_sql(self, query):
        return query.replace("%s", "?")

    def execute(self, query, params=None):
        sql = self._adapt_sql(query)
        if params is None:
            return self._cursor.execute(sql)
        return self._cursor.execute(sql, params)

    def fetchone(self):
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        rows = self._cursor.fetchall()
        return [dict(r) for r in rows]

    @property
    def lastrowid(self):
        return self._cursor.lastrowid

    def close(self):
        return self._cursor.close()


class DBConnectionWrapper:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self, dictionary=True):
        cur = self._conn.cursor()
        return DictCursorWrapper(cur) if dictionary else cur

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return DBConnectionWrapper(conn)


def init_db():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS departments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            avg_service_minutes INTEGER DEFAULT 10
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password TEXT NOT NULL,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL
        )
        """
    )

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS queue_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_code TEXT NOT NULL UNIQUE,
            patient_name TEXT NOT NULL,
            phone TEXT,
            department_id INTEGER NOT NULL,
            visit_type TEXT DEFAULT 'walk_in',
            appointment_time TEXT,
            status TEXT DEFAULT 'waiting',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (department_id) REFERENCES departments(id)
        )
        """
    )

    default_depts = [
        ("OPD", "General OPD", 10),
        ("LAB", "Laboratory", 15),
        ("PHR", "Pharmacy", 8),
    ]
    for code, name, avg_min in default_depts:
        cursor.execute(
            """
            INSERT OR IGNORE INTO departments (code, name, avg_service_minutes)
            VALUES (%s, %s, %s)
            """,
            (code, name, avg_min),
        )

    default_users = [
        ("admin", "admin123", "System Admin", "admin"),
        ("staff1", "staff123", "OPD Nurse / Staff", "staff"),
    ]
    for username, password, full_name, role in default_users:
        cursor.execute(
            """
            INSERT OR IGNORE INTO users (username, password, full_name, role)
            VALUES (%s, %s, %s, %s)
            """,
            (username, password, full_name, role),
        )

    conn.commit()
    cursor.close()
    conn.close()


init_db()


def generate_qr(ticket_code):
    qr_path = os.path.join(QR_DIR, f"{ticket_code}.png")
    img = qrcode.make(ticket_code)
    img.save(qr_path)
    return f"/static/qrcodes/{ticket_code}.png"


# -------------------- PATIENT PORTAL & BOOKING --------------------
@app.route("/", methods=["GET"])
def index():
    lookup_code = request.args.get("ticket_code", "").strip().upper()
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    cursor.execute(
        """
        SELECT qt.*, d.code AS dept_code, d.name AS dept_name
        FROM queue_tickets qt
        JOIN departments d ON qt.department_id = d.id
        WHERE LOWER(qt.status) IN ('waiting', 'serving')
        ORDER BY qt.id ASC
        """
    )
    live_tickets = cursor.fetchall()

    lookup_ticket = None
    if lookup_code:
        cursor.execute(
            """
            SELECT qt.*, d.code AS dept_code, d.name AS dept_name
            FROM queue_tickets qt
            JOIN departments d ON qt.department_id = d.id
            WHERE UPPER(qt.ticket_code) = %s
            """,
            (lookup_code,),
        )
        lookup_ticket = cursor.fetchone()

    cursor.close()
    conn.close()

    return render_template(
        "index.html",
        departments=departments,
        live_tickets=live_tickets,
        lookup_ticket=lookup_ticket,
        lookup_code=lookup_code,
    )


@app.route("/book", methods=["GET", "POST"])
def book_ticket():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    generated_ticket = None
    qr_url = None
    people_ahead = 0
    est_wait = 0

    if request.method == "POST":
        patient_name = request.form.get("patient_name", "").strip()
        phone = request.form.get("phone", "").strip()
        dept_id = request.form.get("department_id", type=int) or request.form.get("dept_id", type=int)
        visit_type = request.form.get("visit_type", "walk_in").strip()
        appointment_time = request.form.get("appointment_time", "").strip()

        if not dept_id and departments:
            dept_id = departments[0]["id"]

        cursor.execute("SELECT * FROM departments WHERE id = %s", (dept_id,))
        dept = cursor.fetchone()

        if patient_name and dept:
            cursor.execute(
                "SELECT COUNT(*) AS cnt FROM queue_tickets WHERE department_id = %s",
                (dept_id,),
            )
            seq = cursor.fetchone()["cnt"] + 101
            ticket_code = f"{dept['code']}-{seq}"

            cursor.execute(
                """
                SELECT COUNT(*) AS ahead
                FROM queue_tickets
                WHERE department_id = %s AND LOWER(status) = 'waiting'
                """,
                (dept_id,),
            )
            people_ahead = cursor.fetchone()["ahead"]
            est_wait = people_ahead * (dept["avg_service_minutes"] or 10)

            cursor.execute(
                """
                INSERT INTO queue_tickets
                (ticket_code, patient_name, phone, department_id, visit_type, appointment_time, status)
                VALUES (%s, %s, %s, %s, %s, %s, 'waiting')
                """,
                (
                    ticket_code,
                    patient_name,
                    phone,
                    dept_id,
                    visit_type,
                    appointment_time or datetime.now().strftime("%Y-%m-%d %H:%M"),
                ),
            )
            conn.commit()

            cursor.execute(
                """
                SELECT qt.*, d.code AS dept_code, d.name AS dept_name
                FROM queue_tickets qt
                JOIN departments d ON qt.department_id = d.id
                WHERE qt.ticket_code = %s
                """,
                (ticket_code,),
            )
            generated_ticket = cursor.fetchone()
            qr_url = generate_qr(ticket_code)

    cursor.execute(
        """
        SELECT qt.*, d.code AS dept_code, d.name AS dept_name
        FROM queue_tickets qt
        JOIN departments d ON qt.department_id = d.id
        ORDER BY qt.id DESC LIMIT 20
        """
    )
    recent_tickets = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template(
        "index.html",
        departments=departments,
        live_tickets=recent_tickets,
        generated_ticket=generated_ticket,
        qr_url=qr_url,
        people_ahead=people_ahead,
        est_wait=est_wait,
    )


# -------------------- TV DISPLAY --------------------
@app.route("/display", methods=["GET"])
def tv_display():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    board = []
    for d in departments:
        cursor.execute(
            """
            SELECT * FROM queue_tickets
            WHERE department_id = %s AND LOWER(status) = 'serving'
            ORDER BY id ASC LIMIT 1
            """,
            (d["id"],),
        )
        serving = cursor.fetchone()

        cursor.execute(
            """
            SELECT * FROM queue_tickets
            WHERE department_id = %s AND LOWER(status) = 'waiting'
            ORDER BY id ASC LIMIT 5
            """,
            (d["id"],),
        )
        waiting = cursor.fetchall()

        board.append(
            {
                "department": d,
                "serving": serving,
                "waiting": waiting,
            }
        )

    cursor.close()
    conn.close()

    return render_template("display.html", board=board, departments=departments)


# -------------------- AUTHENTICATION --------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM users WHERE username = %s AND password = %s",
            (username, password),
        )
        user = cursor.fetchone()
        cursor.close()
        conn.close()

        if user:
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["full_name"] = user["full_name"]
            session["role"] = user["role"]
            if user["role"] == "admin":
                return redirect("/admin")
            return redirect("/staff")
        error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect("/login")


# -------------------- STAFF DASHBOARD --------------------
@app.route("/staff", methods=["GET", "POST"])
def staff_dashboard():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    selected_dept_id = (
        request.args.get("dept_id", type=int)
        or request.args.get("department_id", type=int)
    )
    if not selected_dept_id and departments:
        selected_dept_id = departments[0]["id"]

    cursor.execute(
        """
        SELECT * FROM queue_tickets
        WHERE department_id = %s AND LOWER(status) = 'serving'
        ORDER BY id ASC LIMIT 1
        """,
        (selected_dept_id,),
    )
    serving = cursor.fetchone()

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
        serving=serving,
        currently_serving=serving,
        waiting_list=waiting_list,
    )


@app.route("/staff/call-next/<int:dept_id>", methods=["POST"])
def staff_call_next(dept_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        UPDATE queue_tickets
        SET status = 'completed'
        WHERE department_id = %s AND LOWER(status) = 'serving'
        """,
        (dept_id,),
    )
    cursor.execute(
        """
        SELECT id FROM queue_tickets
        WHERE department_id = %s AND LOWER(status) = 'waiting'
        ORDER BY id ASC LIMIT 1
        """,
        (dept_id,),
    )
    next_ticket = cursor.fetchone()
    if next_ticket:
        cursor.execute(
            "UPDATE queue_tickets SET status = 'serving' WHERE id = %s",
            (next_ticket["id"],),
        )

    conn.commit()
    cursor.close()
    conn.close()
    return redirect(f"/staff?dept_id={dept_id}")


@app.route("/staff/complete/<int:ticket_id>", methods=["POST"])
def staff_complete_ticket(ticket_id):
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT department_id FROM queue_tickets WHERE id = %s", (ticket_id,))
    row = cursor.fetchone()
    dept_id = row["department_id"] if row else None

    cursor.execute(
        "UPDATE queue_tickets SET status = 'completed' WHERE id = %s",
        (ticket_id,),
    )
    conn.commit()
    cursor.close()
    conn.close()

    if dept_id:
        return redirect(f"/staff?dept_id={dept_id}")
    return redirect("/staff")


# -------------------- ADMIN DASHBOARD --------------------
@app.route("/admin", methods=["GET", "POST"])
def admin_dashboard():
    if "user_id" not in session:
        return redirect("/login")

    conn = get_db()
    cursor = conn.cursor()

    if request.method == "POST":
        code = request.form.get("code", "").strip().upper()
        name = request.form.get("name", "").strip()
        avg_min = request.form.get("avg_service_minutes", type=int) or 10
        if code and name:
            cursor.execute(
                """
                INSERT OR IGNORE INTO departments (code, name, avg_service_minutes)
                VALUES (%s, %s, %s)
                """,
                (code, name, avg_min),
            )
            conn.commit()

    cursor.execute("SELECT * FROM departments ORDER BY id ASC")
    departments = cursor.fetchall()

    cursor.execute("SELECT COUNT(*) AS total FROM queue_tickets")
    total_tickets = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'waiting'")
    waiting_count = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'serving'")
    serving_count = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'completed'")
    completed_count = cursor.fetchone()["cnt"]

    cursor.close()
    conn.close()

    return render_template(
        "admin.html",
        departments=departments,
        total_tickets=total_tickets,
        waiting_count=waiting_count,
        serving_count=serving_count,
        completed_count=completed_count,
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
