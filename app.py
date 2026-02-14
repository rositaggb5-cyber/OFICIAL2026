import os
import io
import re
import base64
import sqlite3
from datetime import datetime, date, timedelta

from flask import Flask, render_template, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash

import qrcode
from dotenv import load_dotenv

# Google Sheets
import gspread
from google.oauth2.service_account import Credentials

# -----------------------------
# 0) ENV + APP
# -----------------------------
load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "CAMBIAME_POR_ENV")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

APP_ENV = os.getenv("APP_ENV", "prod").lower().strip()
DB_FILE = "oficialia_sistema_test.db" if APP_ENV == "test" else "oficialia_sistema.db"
DB_PATH = os.path.join(BASE_DIR, DB_FILE)

SHEETS_ID = os.getenv("GOOGLE_SHEETS_ID", "").strip()
SHEETS_TAB = os.getenv("GOOGLE_SHEETS_TAB", "EXPEDIENTES 2026").strip()
SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "credentials/service_account.json").strip()

AREAS = ["DIRECCIÓN", "TRANSMISIONES", "COORDINACIÓN", "CERTIFICACIONES", "VALUACIÓN", "CARTOGRAFÍA", "TRÁMITE Y REGISTRO"]
ROLES = ["Administradora", "Director", "Oficialía", "Jefe de Área", "Secretaria", "Trabajador", "Consejero"]

# -----------------------------
# 1) DB Helpers
# -----------------------------
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def col_exists(conn, table, col):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == col for r in rows)

def init_db():
    conn = get_db()
    c = conn.cursor()

    # Config / llaves
    c.execute("""
        CREATE TABLE IF NOT EXISTS config (
            k TEXT PRIMARY KEY,
            v TEXT
        )
    """)

    # Secuencias (folios salidas y folio oficial de entradas)
    c.execute("""
        CREATE TABLE IF NOT EXISTS secuencias (
            nombre TEXT PRIMARY KEY,
            valor INTEGER NOT NULL
        )
    """)
    c.execute("INSERT OR IGNORE INTO secuencias(nombre, valor) VALUES ('entrada_oficial', 0)")
    c.execute("INSERT OR IGNORE INTO secuencias(nombre, valor) VALUES ('salida', 0)")

    # Usuarios
    c.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            user TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            nombre TEXT NOT NULL,
            rol TEXT NOT NULL,
            depto TEXT NOT NULL,
            status TEXT DEFAULT 'OFFLINE',
            must_change_password INTEGER DEFAULT 1
        )
    """)

    # Correspondencia
    c.execute("""
        CREATE TABLE IF NOT EXISTS correspondencia (
            id INTEGER PRIMARY KEY AUTOINCREMENT,

            tipo_flujo TEXT NOT NULL,      -- ENTRADA | SALIDA
            tipo_tramite TEXT NOT NULL,    -- NORMAL | REZAGO | OFICIO

            folio_captura TEXT,            -- folio manual recepción (entrada)
            folio_oficial TEXT,            -- folio oficial (se asigna al terminar entrada)
            folio_anterior TEXT,           -- del sheet (columna Folio)

            folio_ext TEXT,
            cuenta TEXT,
            sicam TEXT,

            dependencia TEXT,
            asunto TEXT,
            metodo_entrega TEXT,

            depto TEXT,
            encargado TEXT,
            recibe TEXT,

            status TEXT DEFAULT 'PENDIENTE',
            seguimiento TEXT,

            fecha_ingreso TEXT,
            termino_texto TEXT,            -- "3 dias", "sin termino", etc
            termino_dias INTEGER DEFAULT 0,
            fecha_limite TEXT,             -- fecha_ingreso + termino_dias
            fecha_conclusion TEXT,          -- si llega del sheet o se usa al terminar

            capturista TEXT
        )
    """)

    c.execute("CREATE INDEX IF NOT EXISTS idx_corr_folio_captura ON correspondencia(folio_captura)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_corr_folio_oficial ON correspondencia(folio_oficial)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_corr_cuenta ON correspondencia(cuenta)")

    # Quejas
    c.execute("""
        CREATE TABLE IF NOT EXISTS quejas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario TEXT,
            fecha TEXT,
            mensaje TEXT
        )
    """)

    # Chat
    c.execute("""
        CREATE TABLE IF NOT EXISTS chat (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            remitente TEXT,
            mensaje TEXT,
            fecha TEXT
        )
    """)

    # Directorio
    c.execute("""
        CREATE TABLE IF NOT EXISTS directorio (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tipo TEXT NOT NULL,            -- INTERNO | EXTERNO | PERITO
            nombre TEXT NOT NULL,

            num_perito TEXT,
            telefono TEXT,
            whatsapp TEXT,
            extension TEXT,
            correo TEXT,
            emergencia TEXT,

            activo INTEGER DEFAULT 1,
            creado TEXT
        )
    """)
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_perito ON directorio(num_perito)")

    # Citas valuación
    c.execute("""
        CREATE TABLE IF NOT EXISTS citas_valuacion (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            num_perito TEXT NOT NULL,
            nombre TEXT NOT NULL,
            fecha TEXT NOT NULL,
            hora TEXT NOT NULL,
            asunto TEXT NOT NULL,

            preferencia_contacto TEXT NOT NULL,  -- WHATSAPP | CORREO
            contacto TEXT NOT NULL,              -- número o correo

            estado TEXT DEFAULT 'SOLICITADA',
            nota_admin TEXT,

            creado TEXT NOT NULL
        )
    """)
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_cita_perito_fecha ON citas_valuacion(num_perito, fecha)")

    # Catálogo términos (por si luego quieres reglas por área/tipo)
    c.execute("""
        CREATE TABLE IF NOT EXISTS catalogo_terminos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            area TEXT,
            tipo TEXT,
            dias INTEGER
        )
    """)

    # Seed users
    def seed_user(u, pw, nombre, rol, depto, must_change=1):
        c.execute("SELECT user FROM usuarios WHERE user=?", (u,))
        if c.fetchone() is None:
            c.execute("""
                INSERT INTO usuarios(user, password_hash, nombre, rol, depto, status, must_change_password)
                VALUES (?,?,?,?,?,'OFFLINE',?)
            """, (u, generate_password_hash(pw), nombre, rol, depto, must_change))

    seed_user("RODOLFO.GONZALEZ", "director2026", "RODOLFO GONZÁLEZ SÁNCHEZ", "Director", "DIRECCIÓN", 1)
    seed_user("ROSA.GUTIERREZ", "admin2026", "ROSA GUADALUPE GUTIÉRREZ BOTELLO", "Administradora", "DIRECCIÓN", 1)

    conn.commit()
    conn.close()

def require_login():
    return "user" in session

def is_admin(user_row):
    return user_row["rol"] in ("Director", "Administradora")

def next_seq(nombre: str) -> int:
    conn = get_db()
    c = conn.cursor()
    cur = c.execute("SELECT valor FROM secuencias WHERE nombre=?", (nombre,)).fetchone()
    val = int(cur["valor"]) if cur else 0
    val += 1
    c.execute("INSERT OR IGNORE INTO secuencias(nombre, valor) VALUES (?,0)", (nombre,))
    c.execute("UPDATE secuencias SET valor=? WHERE nombre=?", (val, nombre))
    conn.commit()
    conn.close()
    return val

def make_folio_salida():
    n = next_seq("salida")
    return f"TES/DCAT/{n:03d}/2026"

def make_folio_entrada_oficial():
    n = next_seq("entrada_oficial")
    return f"TES/DCAT/{n}/2026"

def parse_fecha_ddmmyyyy(s: str):
    s = (s or "").strip()
    if not s:
        return None
    # si viene como "07/01/2026"
    try:
        return datetime.strptime(s, "%d/%m/%Y").date()
    except:
        pass
    # si viene como ISO
    try:
        return datetime.fromisoformat(s).date()
    except:
        return None

def parse_termino_dias(termino_texto: str) -> int:
    t = (termino_texto or "").strip().lower()
    if not t or "sin" in t:
        return 0
    m = re.search(r"(\d+)", t)
    return int(m.group(1)) if m else 0

def calc_fecha_limite(fecha_ingreso_date: date, termino_dias: int):
    if not fecha_ingreso_date or not termino_dias:
        return None
    return (fecha_ingreso_date + timedelta(days=int(termino_dias)))

# -----------------------------
# 2) Google Sheets Sync (TU SHEET REAL)
# -----------------------------
def sheets_client():
    if not os.path.exists(SA_FILE):
        raise RuntimeError("No existe el JSON del Service Account en credentials/")
    scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
    creds = Credentials.from_service_account_file(SA_FILE, scopes=scopes)
    return gspread.authorize(creds)

def sync_from_sheets():
    """
    Pestaña: EXPEDIENTES 2026
    Columnas (según tu screenshot):
      Folio, Año, Folio de Direccion, Folio de Dep., Ingreso al Departamento,
      Termino de Oficio, Status, Recibe o Investiga el Oficio,
      Dependencia que manda, (Nombre o Ubicacion o Cuenta a Buscar)
    """
    if not SHEETS_ID:
        raise RuntimeError("Falta GOOGLE_SHEETS_ID en .env")

    gc = sheets_client()
    sh = gc.open_by_key(SHEETS_ID)
    ws = sh.worksheet(SHEETS_TAB)
    rows = ws.get_all_records()

    conn = get_db()
    c = conn.cursor()

    processed = 0
    for r in rows:
        folio_anterior = str(r.get("Folio", "")).strip() or None
        folio_oficial = str(r.get("Folio de Direccion", "")).strip() or None

        # Si no hay folio de dirección, no podemos hacer UPSERT confiable
        if not folio_oficial:
            continue

        depto = str(r.get("Ingreso al Departamento", "")).strip()  # esto es FECHA en tu sheet
        fecha_ingreso_dt = parse_fecha_ddmmyyyy(depto)  # aquí lo convertimos a date

        termino_texto = str(r.get("Termino de Oficio", "")).strip() or ""
        termino_dias = parse_termino_dias(termino_texto)

        fecha_limite_dt = calc_fecha_limite(fecha_ingreso_dt, termino_dias)

        status = str(r.get("Status", "PENDIENTE")).strip().upper() or "PENDIENTE"
        encargado = str(r.get("Recibe o Investiga el Oficio", "")).strip() or None
        dependencia = str(r.get("Dependencia que manda", "")).strip() or None
        cuenta = str(r.get("Nombre o Ubicacion o Cuenta a Buscar", "")).strip() or None

        # Como tu sheet no trae área/depto real, lo ponemos como "DIRECCIÓN" por defecto
        # (si tú luego agregas una columna "Área", aquí la usamos)
        area_real = "DIRECCIÓN"

        # buscar si existe por folio_oficial
        existing = c.execute("SELECT id FROM correspondencia WHERE folio_oficial=?", (folio_oficial,)).fetchone()

        if existing:
            c.execute("""
                UPDATE correspondencia
                SET folio_anterior=?,
                    cuenta=?,
                    dependencia=?,
                    encargado=?,
                    status=?,
                    fecha_ingreso=?,
                    termino_texto=?,
                    termino_dias=?,
                    fecha_limite=?,
                    metodo_entrega='Sheets',
                    depto=?
                WHERE id=?
            """, (
                folio_anterior,
                cuenta,
                dependencia,
                encargado,
                status,
                (fecha_ingreso_dt.isoformat() if fecha_ingreso_dt else None),
                termino_texto,
                termino_dias,
                (fecha_limite_dt.isoformat() if fecha_limite_dt else None),
                area_real,
                existing["id"]
            ))
        else:
            c.execute("""
                INSERT INTO correspondencia(
                    tipo_flujo, tipo_tramite,
                    folio_captura, folio_oficial, folio_anterior,
                    folio_ext, cuenta, sicam,
                    dependencia, asunto, metodo_entrega,
                    depto, encargado, recibe,
                    status, seguimiento,
                    fecha_ingreso, termino_texto, termino_dias, fecha_limite, fecha_conclusion,
                    capturista
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                "ENTRADA", "NORMAL",
                None, folio_oficial, folio_anterior,
                None, cuenta, None,
                dependencia, None, "Sheets",
                area_real, encargado, None,
                status, None,
                (fecha_ingreso_dt.isoformat() if fecha_ingreso_dt else None),
                termino_texto, termino_dias,
                (fecha_limite_dt.isoformat() if fecha_limite_dt else None),
                (date.today().isoformat() if "TERMIN" in status else None),
                "SYNC_SHEETS"
            ))

        processed += 1

    conn.commit()
    conn.close()
    return processed

# -----------------------------
# 3) Routes
# -----------------------------
init_db()

@app.route("/")
def index():
    return render_template("login.html")

@app.route("/login", methods=["POST"])
def login():
    u = request.form.get("usuario", "").upper().strip()
    p = request.form.get("password", "").strip()

    conn = get_db()
    user = conn.execute("SELECT * FROM usuarios WHERE user=?", (u,)).fetchone()
    if not user:
        conn.close()
        flash("Datos incorrectos")
        return redirect(url_for("index"))

    if not check_password_hash(user["password_hash"], p):
        conn.close()
        flash("Datos incorrectos")
        return redirect(url_for("index"))

    session["user"] = user["user"]
    session["nombre"] = user["nombre"]
    session["rol"] = user["rol"]
    session["depto"] = user["depto"]

    conn.execute("UPDATE usuarios SET status='ONLINE' WHERE user=?", (u,))
    conn.commit()
    conn.close()

    if int(user["must_change_password"]) == 1:
        return redirect(url_for("cambiar_password"))

    return redirect(url_for("dashboard"))

@app.route("/logout")
def logout():
    if "user" in session:
        conn = get_db()
        conn.execute("UPDATE usuarios SET status='OFFLINE' WHERE user=?", (session["user"],))
        conn.commit()
        conn.close()
    session.clear()
    return redirect(url_for("index"))

@app.route("/cambiar_password", methods=["GET", "POST"])
def cambiar_password():
    if not require_login():
        return redirect(url_for("index"))

    if request.method == "GET":
        return render_template("cambiar_password.html")

    old = request.form.get("old", "")
    n1 = request.form.get("n1", "")
    n2 = request.form.get("n2", "")

    if n1 != n2 or len(n1) < 6:
        flash("La nueva clave no coincide o es muy corta (mínimo 6).")
        return redirect(url_for("cambiar_password"))

    conn = get_db()
    user = conn.execute("SELECT * FROM usuarios WHERE user=?", (session["user"],)).fetchone()
    if not user or not check_password_hash(user["password_hash"], old):
        conn.close()
        flash("Clave actual incorrecta.")
        return redirect(url_for("cambiar_password"))

    conn.execute("""
        UPDATE usuarios SET password_hash=?, must_change_password=0
        WHERE user=?
    """, (generate_password_hash(n1), session["user"]))
    conn.commit()
    conn.close()

    flash("Contraseña actualizada.")
    return redirect(url_for("dashboard"))

@app.route("/dashboard")
def dashboard():
    if not require_login():
        return redirect(url_for("index"))

    conn = get_db()
    user = conn.execute("SELECT user,nombre,rol,depto FROM usuarios WHERE user=?", (session["user"],)).fetchone()

    if user["rol"] in ("Director", "Administradora", "Oficialía"):
        entradas = conn.execute("""
            SELECT * FROM correspondencia
            WHERE tipo_flujo='ENTRADA'
            ORDER BY id DESC
            LIMIT 200
        """).fetchall()
    else:
        entradas = conn.execute("""
            SELECT * FROM correspondencia
            WHERE tipo_flujo='ENTRADA' AND (encargado=? OR depto=?)
            ORDER BY id DESC
            LIMIT 200
        """, (user["nombre"], user["depto"])).fetchall()

    salidas = conn.execute("""
        SELECT * FROM correspondencia
        WHERE tipo_flujo='SALIDA'
        ORDER BY id DESC
        LIMIT 200
    """).fetchall()

    staff = conn.execute("SELECT nombre,depto,rol FROM usuarios ORDER BY nombre").fetchall()
    online = conn.execute("SELECT nombre FROM usuarios WHERE status='ONLINE' ORDER BY nombre").fetchall()
    chat = conn.execute("SELECT remitente,mensaje,fecha FROM chat ORDER BY id DESC LIMIT 50").fetchall()

    total = conn.execute("SELECT COUNT(*) as c FROM correspondencia WHERE tipo_flujo='ENTRADA'").fetchone()["c"]
    pendientes = conn.execute("SELECT COUNT(*) as c FROM correspondencia WHERE tipo_flujo='ENTRADA' AND status NOT LIKE '%TERMINADO%'").fetchone()["c"]
    terminados = conn.execute("SELECT COUNT(*) as c FROM correspondencia WHERE tipo_flujo='ENTRADA' AND status LIKE '%TERMINADO%'").fetchone()["c"]
    salidas_count = conn.execute("SELECT COUNT(*) as c FROM correspondencia WHERE tipo_flujo='SALIDA'").fetchone()["c"]

    folio_sug = ""  # ENTRADA manual
    salida_sug = make_folio_salida()

    por_vencer = conn.execute("""
        SELECT * FROM correspondencia
        WHERE tipo_flujo='ENTRADA'
          AND fecha_limite IS NOT NULL
          AND status NOT LIKE '%TERMINADO%'
        ORDER BY fecha_limite ASC
        LIMIT 50
    """).fetchall()

    conn.close()

    stats = {"total": total, "pendientes": pendientes, "terminados": terminados, "salidas": salidas_count}

    return render_template(
        "dashboard.html",
        user=user,
        entradas=entradas,
        salidas=salidas,
        staff=staff,
        online=online,
        chat=chat,
        stats=stats,
        folio_sug=folio_sug,
        salida_sug=salida_sug,
        por_vencer=por_vencer,
        env=APP_ENV
    )

@app.route("/guardar", methods=["POST"])
def guardar():
    if not require_login():
        return redirect(url_for("index"))

    modo = request.form.get("modo", "").strip().upper()
    conn = get_db()
    c = conn.cursor()

    cuenta = request.form.get("cuenta") or None
    sicam = request.form.get("sicam") or None
    folio_ext = request.form.get("folio_ext") or None
    dependencia = request.form.get("dependencia") or None
    asunto = request.form.get("asunto") or None
    metodo = request.form.get("metodo") or None
    depto = request.form.get("depto") or session.get("depto")
    encargado = request.form.get("encargado") or None
    recibe = request.form.get("recibe") or None

    termino_texto = request.form.get("termino_texto") or ""
    termino_dias = parse_termino_dias(termino_texto)

    fecha_ingreso_dt = date.today()
    fecha_limite_dt = calc_fecha_limite(fecha_ingreso_dt, termino_dias)

    if modo == "ENTRADA":
        folio_captura = (request.form.get("folio_manual") or "").strip()
        folio_anterior = (request.form.get("folio_anterior") or "").strip() or None

        if not folio_captura:
            conn.close()
            flash("Falta el folio manual de recepción.")
            return redirect(url_for("dashboard"))

        c.execute("""
            INSERT INTO correspondencia(
                tipo_flujo, tipo_tramite,
                folio_captura, folio_oficial, folio_anterior,
                folio_ext, cuenta, sicam,
                dependencia, asunto, metodo_entrega,
                depto, encargado, recibe,
                status, seguimiento,
                fecha_ingreso, termino_texto, termino_dias, fecha_limite, fecha_conclusion,
                capturista
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            "ENTRADA", "NORMAL",
            folio_captura, None, folio_anterior,
            folio_ext, cuenta, sicam,
            dependencia, asunto, metodo,
            depto, encargado, recibe,
            "PENDIENTE", None,
            fecha_ingreso_dt.isoformat(), termino_texto, termino_dias,
            (fecha_limite_dt.isoformat() if fecha_limite_dt else None),
            None,
            session.get("nombre")
        ))

        conn.commit()
        conn.close()
        flash(f"Entrada guardada: {folio_captura}")
        return redirect(url_for("dashboard"))

    elif modo == "SALIDA":
        folio_salida = make_folio_salida()

        c.execute("""
            INSERT INTO correspondencia(
                tipo_flujo, tipo_tramite,
                folio_captura, folio_oficial, folio_anterior,
                folio_ext, cuenta, sicam,
                dependencia, asunto, metodo_entrega,
                depto, encargado, recibe,
                status, seguimiento,
                fecha_ingreso, termino_texto, termino_dias, fecha_limite, fecha_conclusion,
                capturista
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            "SALIDA", "OFICIO",
            None, folio_salida, None,
            folio_ext, cuenta, sicam,
            dependencia, asunto, "Interno",
            depto, session.get("nombre"), recibe,
            "ENVIADO", None,
            fecha_ingreso_dt.isoformat(), "", 0, None, None,
            session.get("nombre")
        ))

        conn.commit()
        conn.close()
        flash(f"Salida registrada: {folio_salida}")
        return redirect(url_for("dashboard"))

    conn.close()
    flash("Modo no reconocido.")
    return redirect(url_for("dashboard"))

@app.route("/accion", methods=["POST"])
def accion():
    if not require_login():
        return redirect(url_for("index"))

    act = request.form.get("tipo_accion", "").strip().upper()
    folio_id = request.form.get("folio_id", "").strip()

    conn = get_db()
    c = conn.cursor()

    if act == "TURNAR":
        nuevo = request.form.get("nuevo_encargado", "").strip()
        if nuevo:
            c.execute("UPDATE correspondencia SET encargado=? WHERE folio_oficial=? OR folio_captura=?", (nuevo, folio_id, folio_id))
            conn.commit()
            flash("Turnado correctamente.")
        conn.close()
        return redirect(url_for("dashboard"))

    if act == "FINALIZAR":
        row = c.execute("""
            SELECT * FROM correspondencia
            WHERE (folio_oficial=? OR folio_captura=?)
            ORDER BY id DESC
            LIMIT 1
        """, (folio_id, folio_id)).fetchone()

        if row:
            if row["tipo_flujo"] == "ENTRADA" and (row["folio_oficial"] is None or row["folio_oficial"] == ""):
                folio_oficial = make_folio_entrada_oficial()
                c.execute("""
                    UPDATE correspondencia
                    SET folio_oficial=?, status='TERMINADO', fecha_conclusion=?
                    WHERE id=?
                """, (folio_oficial, date.today().isoformat(), row["id"]))
                conn.commit()
                flash(f"Finalizado. Folio oficial asignado: {folio_oficial}")
            else:
                c.execute("UPDATE correspondencia SET status='TERMINADO', fecha_conclusion=? WHERE id=?", (date.today().isoformat(), row["id"]))
                conn.commit()
                flash("Finalizado.")
        conn.close()
        return redirect(url_for("dashboard"))

    if act == "CHAT":
        msg = (request.form.get("mensaje") or "").strip()
        if msg:
            c.execute("INSERT INTO chat(remitente,mensaje,fecha) VALUES (?,?,?)",
                      (session.get("nombre"), msg, datetime.now().isoformat(timespec="seconds")))
            conn.commit()
            flash("Mensaje enviado.")
        conn.close()
        return redirect(url_for("dashboard"))

    if act == "QUEJA":
        q = (request.form.get("queja") or "").strip()
        if q:
            c.execute("INSERT INTO quejas(usuario,fecha,mensaje) VALUES (?,?,?)",
                      (session.get("nombre"), datetime.now().isoformat(timespec="seconds"), q))
            conn.commit()
            flash("Queja registrada (confidencial).")
        conn.close()
        return redirect(url_for("dashboard"))

    if act == "SYNC_SHEETS":
        user = conn.execute("SELECT * FROM usuarios WHERE user=?", (session["user"],)).fetchone()
        if not user or not is_admin(user):
            conn.close()
            flash("Sin permisos.")
            return redirect(url_for("dashboard"))

        try:
            up = sync_from_sheets()
            flash(f"Sync completado: {up} filas procesadas.")
        except Exception as e:
            flash(f"Error Sync: {e}")
        conn.close()
        return redirect(url_for("dashboard"))

    conn.close()
    flash("Acción no reconocida.")
    return redirect(url_for("dashboard"))

@app.route("/consulta", methods=["GET", "POST"])
def consulta():
    if request.method == "GET":
        return render_template("consulta.html", res=None)

    dato = (request.form.get("dato") or "").strip()
    if not dato:
        return render_template("consulta.html", res=None)

    conn = get_db()
    res = conn.execute("""
        SELECT * FROM correspondencia
        WHERE folio_oficial LIKE ? OR folio_captura LIKE ? OR cuenta LIKE ?
        ORDER BY id DESC
        LIMIT 1
    """, (f"%{dato}%", f"%{dato}%", f"%{dato}%")).fetchone()
    conn.close()

    return render_template("consulta.html", res=res)

@app.route("/imprimir/<path:folio>")
def imprimir(folio):
    if not require_login():
        return redirect(url_for("index"))

    conn = get_db()
    r = conn.execute("""
        SELECT * FROM correspondencia
        WHERE folio_oficial=? OR folio_captura=?
        ORDER BY id DESC LIMIT 1
    """, (folio, folio)).fetchone()
    conn.close()

    if not r:
        return "Folio no encontrado", 404

    payload = r["folio_oficial"] if r["folio_oficial"] else r["folio_captura"]
    qr_text = f"FOLIO:{payload}"

    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(qr_text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    qr_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

    return render_template("imprimir.html", r=r, qr=qr_b64)

if __name__ == "__main__":
    app.run(debug=True)
