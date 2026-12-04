import os
import sqlite3
from flask import Flask, render_template, request, redirect, session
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
            avg_service_mins INTEGER DEFAULT 10,
            is_open INTEGER DEFAULT 1
        )
        """
    )

    cursor.execute("PRAGMA table_info(departments)")
    existing_cols = [col["name"] for col in cursor.fetchall()]
    if "is_open" not in existing_cols:
        cursor.execute("ALTER TABLE departments ADD COLUMN is_open INTEGER DEFAULT 1")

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
            phone_number TEXT,
            department_id INTEGER NOT NULL,
            visit_type TEXT DEFAULT 'walk_in',
            appointment_date TEXT,
            appointment_time TEXT,
            status TEXT DEFAULT 'waiting',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (department_id) REFERENCES departments(id)
        )
        """
    )

    default_depts = [
        ("OPD", "General OPD", 10, 1),
        ("LAB", "Laboratory", 15, 1),
        ("PHR", "Pharmacy", 8, 1),
    ]
    for code, name, avg_min, is_open in default_depts:
        cursor.execute(
            """
            INSERT OR IGNORE INTO departments (code, name, avg_service_mins, is_open)
            VALUES (%s, %s, %s, %s)
            """,
            (code, name, avg_min, is_open),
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
    qr_filename = f"{ticket_code}.png"
    qr_path = os.path.join(QR_DIR, qr_filename)
    target_url = f"https://smartqueue-gigk.onrender.com/?lookup_code={ticket_code}"
    img = qrcode.make(target_url)
    img.save(qr_path)
    return qr_filename


def get_departments_list(cursor):
    cursor.execute(
        """
        SELECT id, code, name, avg_service_mins, COALESCE(is_open, 1) AS is_open
        FROM departments
        ORDER BY id ASC
        """
    )
    return cursor.fetchall()


def build_ticket_details(cursor, ticket_row):
    dept_id = ticket_row["department_id"]
    cursor.execute(
        """
        SELECT COUNT(*) AS ahead
        FROM queue_tickets
        WHERE department_id = %s AND LOWER(status) = 'waiting' AND id < %s
        """,
        (dept_id, ticket_row["id"]),
    )
    ahead = cursor.fetchone()["ahead"]

    cursor.execute(
        "SELECT avg_service_mins FROM departments WHERE id = %s",
        (dept_id,),
    )
    dept_row = cursor.fetchone()
    avg_mins = dept_row["avg_service_mins"] if dept_row and dept_row["avg_service_mins"] else 10

    item = dict(ticket_row)
    item["people_ahead"] = ahead
    item["est_wait"] = ahead * avg_mins
    item["qr_filename"] = f"{item['ticket_code']}.png"
    return item


# -------------------- PATIENT PORTAL & BOOKING --------------------
@app.route("/", methods=["GET"])
def index():
    lookup_code = request.args.get("lookup_code", "").strip().upper()
    conn = get_db()
    cursor = conn.cursor()

    departments = get_departments_list(cursor)

    cursor.execute(
        """
        SELECT qt.*, d.code AS dept_code, d.name AS dept_name
        FROM queue_tickets qt
        JOIN departments d ON qt.department_id = d.id
        ORDER BY qt.id DESC
        """
    )
    tickets = cursor.fetchall()

    found_ticket = None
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
        row = cursor.fetchone()
        if row:
            found_ticket = build_ticket_details(cursor, row)

    cursor.close()
    conn.close()

    return render_template(
        "index.html",
        departments=departments,
        tickets=tickets,
        lookup_code=lookup_code,
        found_ticket=found_ticket,
    )


@app.route("/book", methods=["POST"])
def book_ticket():
    patient_name = request.form.get("patient_name", "").strip()
    phone_number = request.form.get("phone_number", "").strip()
    dept_id = request.form.get("department_id", type=int)
    visit_type = request.form.get("visit_type", "walk_in").strip()
    appointment_date = request.form.get("appointment_date", "").strip()
    appointment_time = request.form.get("appointment_time", "").strip()

    conn = get_db()
    cursor = conn.cursor()

    departments = get_departments_list(cursor)
    if not dept_id and departments:
        dept_id = departments[0]["id"]

    cursor.execute("SELECT * FROM departments WHERE id = %s", (dept_id,))
    dept = cursor.fetchone()

    created = None
    if patient_name and dept:
        cursor.execute(
            "SELECT COUNT(*) AS cnt FROM queue_tickets WHERE department_id = %s",
            (dept_id,),
        )
        seq = cursor.fetchone()["cnt"] + 101
        ticket_code = f"{dept['code']}-{seq}"

        cursor.execute(
            """
            INSERT INTO queue_tickets
            (ticket_code, patient_name, phone_number, department_id, visit_type, appointment_date, appointment_time, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'waiting')
            """,
            (
                ticket_code,
                patient_name,
                phone_number,
                dept_id,
                visit_type,
                appointment_date,
                appointment_time,
            ),
        )
        conn.commit()

        generate_qr(ticket_code)

        cursor.execute(
            """
            SELECT qt.*, d.code AS dept_code, d.name AS dept_name
            FROM queue_tickets qt
            JOIN departments d ON qt.department_id = d.id
            WHERE qt.ticket_code = %s
            """,
            (ticket_code,),
        )
        row = cursor.fetchone()
        if row:
            created = build_ticket_details(cursor, row)

    cursor.execute(
        """
        SELECT qt.*, d.code AS dept_code, d.name AS dept_name
        FROM queue_tickets qt
        JOIN departments d ON qt.department_id = d.id
        ORDER BY qt.id DESC
        """
    )
    tickets = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template(
        "index.html",
        departments=departments,
        tickets=tickets,
        created=created,
        lookup_code="",
        found_ticket=None,
    )


# -------------------- TV DISPLAY --------------------
@app.route("/display", methods=["GET"])
def tv_display():
    conn = get_db()
    cursor = conn.cursor()

    departments = get_departments_list(cursor)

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

    departments = get_departments_list(cursor)

    selected_dept_id = (
        request.form.get("dept_id", type=int)
        or request.form.get("department_id", type=int)
        or request.args.get("dept_id", type=int)
        or request.args.get("department_id", type=int)
    )
    if not selected_dept_id and departments:
        selected_dept_id = departments[0]["id"]

    if request.method == "POST":
        action = request.form.get("action", "").strip().lower()
        ticket_id = request.form.get("ticket_id", type=int)
        post_dept_id = (
            request.form.get("dept_id", type=int)
            or request.form.get("department_id", type=int)
            or selected_dept_id
        )

        if "complete" in action and ticket_id:
            cursor.execute(
                "UPDATE queue_tickets SET status = 'completed' WHERE id = %s",
                (ticket_id,),
            )
            conn.commit()
            cursor.close()
            conn.close()
            return redirect(f"/staff?dept_id={post_dept_id}")

        if "next" in action or "call" in action:
            cursor.execute(
                """
                UPDATE queue_tickets
                SET status = 'completed'
                WHERE department_id = %s AND LOWER(status) = 'serving'
                """,
                (post_dept_id,),
            )
            cursor.execute(
                """
                SELECT id FROM queue_tickets
                WHERE department_id = %s AND LOWER(status) = 'waiting'
                ORDER BY id ASC LIMIT 1
                """,
                (post_dept_id,),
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
            return redirect(f"/staff?dept_id={post_dept_id}")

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


@app.route("/staff/call-next/<int:dept_id>", methods=["GET", "POST"])
@app.route("/staff/call_next/<int:dept_id>", methods=["GET", "POST"])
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


@app.route("/staff/complete/<int:ticket_id>", methods=["GET", "POST"])
@app.route("/staff/complete-ticket/<int:ticket_id>", methods=["GET", "POST"])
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
        avg_min = request.form.get("avg_service_mins", type=int) or 10
        if code and name:
            cursor.execute(
                """
                INSERT OR IGNORE INTO departments (code, name, avg_service_mins, is_open)
                VALUES (%s, %s, %s, 1)
                """,
                (code, name, avg_min),
            )
            conn.commit()

    departments = get_departments_list(cursor)

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets")
    total_cnt = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'waiting'")
    waiting_cnt = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'serving'")
    serving_cnt = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM queue_tickets WHERE LOWER(status) = 'completed'")
    completed_cnt = cursor.fetchone()["cnt"]

    cursor.close()
    conn.close()

    stats = {
        "total": total_cnt,
        "waiting": waiting_cnt,
        "serving": serving_cnt,
        "completed": completed_cnt,
    }

    return render_template(
        "admin.html",
        departments=departments,
        stats=stats,
    )


@app.route("/admin/add-dept", methods=["POST"])
def admin_add_dept():
    if "user_id" not in session:
        return redirect("/login")

    code = request.form.get("code", "").strip().upper()
    name = request.form.get("name", "").strip()
    avg_min = request.form.get("avg_service_mins", type=int) or 10

    if code and name:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT OR IGNORE INTO departments (code, name, avg_service_mins, is_open)
            VALUES (%s, %s, %s, 1)
            """,
            (code, name, avg_min),
        )
        conn.commit()
        cursor.close()
        conn.close()

    return redirect("/admin")


@app.route("/admin/update-dept/<int:dept_id>", methods=["POST"])
def admin_update_dept(dept_id):
    if "user_id" not in session:
        return redirect("/login")

    avg_min = request.form.get("avg_service_mins", type=int) or 10
    is_open = 1 if str(request.form.get("is_open", "1")) == "1" else 0

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE departments
        SET avg_service_mins = %s, is_open = %s
        WHERE id = %s
        """,
        (avg_min, is_open, dept_id),
    )
    conn.commit()
    cursor.close()
    conn.close()

    return redirect("/admin")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
