from flask import Flask, render_template, request, redirect, url_for, session, flash
import sqlite3
import os
import google.generativeai as genai
from datetime import date, datetime
import qrcode
import io
import base64
import pandas as pd

app = Flask(__name__)
app.secret_key = "CLAVE_MAESTRA_FINAL_2026"

# CONFIGURACIÓN
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'oficialia_sistema.db')

try:
    genai.configure(api_key="AIzaSyAZZrX6EfJ8G7c9doA3cGuAi6LibdqrPrE")
    model = genai.GenerativeModel('gemini-1.5-flash')
except: model = None

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("CREATE TABLE IF NOT EXISTS usuarios (user TEXT PRIMARY KEY, password TEXT, nombre TEXT, rol TEXT, depto TEXT, status TEXT DEFAULT 'OFFLINE')")
    c.execute('''CREATE TABLE IF NOT EXISTS correspondencia 
                 (folio TEXT PRIMARY KEY, cuenta TEXT, sicamdtr TEXT, folio_ext TEXT, 
                  dependencia TEXT, asunto TEXT, nombre_ubica TEXT, metodo_entrega TEXT,
                  depto TEXT, encargado TEXT, recibe_investiga TEXT, status TEXT, 
                  seguimiento TEXT, ubicacion_fisica TEXT, quien_firma TEXT, 
                  capturista TEXT, fecha_ingreso TEXT, tipo_tramite TEXT, tipo_flujo TEXT)''')
    c.execute("CREATE TABLE IF NOT EXISTS chat (id INTEGER PRIMARY KEY, remitente TEXT, mensaje TEXT, fecha TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS citas_hernan (id INTEGER PRIMARY KEY, solicitante TEXT, fecha TEXT, hora TEXT, asunto TEXT, contacto TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS quejas (id INTEGER PRIMARY KEY, usuario TEXT, queja TEXT, fecha TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS consejo (id INTEGER PRIMARY KEY, tema TEXT, fecha TEXT, asistencia TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS rh_faltas (id INTEGER PRIMARY KEY, empleado TEXT, fecha TEXT, retardo INTEGER)")
    
    # Usuario de Respaldo
    try: c.execute("INSERT INTO usuarios VALUES ('RODOLFO.GONZALEZ', 'director2026', 'RODOLFO GONZÁLEZ SÁNCHEZ', 'Director', 'DIRECCIÓN', 'OFFLINE')")
    except: pass
    conn.commit(); conn.close()

init_db()

# --- FUNCIONES ---
def generar_folio(tipo):
    conn = get_db()
    if tipo == 'SALIDA':
        c = conn.execute("SELECT count(*) FROM correspondencia WHERE tipo_flujo='SALIDA'").fetchone()[0] + 1
        res = f"TES/DCAT/SAL-{c:03d}/2026"
    else:
        c = conn.execute("SELECT count(*) FROM correspondencia WHERE tipo_tramite='NORMAL'").fetchone()[0] + 1
        res = f"TES/DCAT/{c:03d}/2026"
    conn.close(); return res

def iniciales(nombre): return "".join([n[0]+"." for n in nombre.split()]).upper() if nombre else ""

# --- RUTAS ---
@app.route('/')
def index(): return render_template('login.html')

@app.route('/login', methods=['POST'])
def login():
    u = request.form['usuario'].upper(); p = request.form['password']
    conn = get_db(); res = conn.execute("SELECT * FROM usuarios WHERE user=? AND password=?", (u, p)).fetchone()
    if res:
        session['user'] = dict(res)
        conn.execute("UPDATE usuarios SET status='ONLINE' WHERE user=?", (u,)); conn.commit(); conn.close()
        return redirect(url_for('dashboard'))
    conn.close(); flash("Datos incorrectos"); return redirect(url_for('index'))

@app.route('/dashboard')
def dashboard():
    if 'user' not in session: return redirect(url_for('index'))
    u = session['user']; conn = get_db()
    
    if u['rol'] in ['Director', 'Administradora', 'Oficialía']:
        entradas = conn.execute("SELECT * FROM correspondencia WHERE tipo_flujo='ENTRADA' ORDER BY folio DESC").fetchall()
        salidas = conn.execute("SELECT * FROM correspondencia WHERE tipo_flujo='SALIDA' ORDER BY folio DESC").fetchall()
    else:
        entradas = conn.execute("SELECT * FROM correspondencia WHERE tipo_flujo='ENTRADA' AND (encargado=? OR depto=?)", (u['nombre'], u['depto'])).fetchall()
        salidas = conn.execute("SELECT * FROM correspondencia WHERE tipo_flujo='SALIDA' AND (encargado=? OR depto=?)", (u['nombre'], u['depto'])).fetchall()
        
    staff = conn.execute("SELECT nombre FROM usuarios").fetchall()
    chat = conn.execute("SELECT * FROM chat ORDER BY id DESC LIMIT 15").fetchall()
    online = conn.execute("SELECT nombre, depto FROM usuarios WHERE status='ONLINE'").fetchall()
    citas = conn.execute("SELECT * FROM citas_hernan ORDER BY fecha").fetchall()
    quejas = conn.execute("SELECT * FROM quejas").fetchall() if u['rol'] in ['Director', 'Administradora'] else []
    
    stats = {'total': len(entradas)+len(salidas), 'pendientes': len([x for x in entradas if 'PENDIENTE' in x['status']]), 'terminados': len([x for x in entradas if 'TERMINADO' in x['status']])}
    conn.close()
    return render_template('dashboard.html', user=u, entradas=entradas, salidas=salidas, staff=staff, chat=chat, online=online, citas=citas, quejas=quejas, stats=stats, folio_sug=generar_folio('NORMAL'), salida_sug=generar_folio('SALIDA'), fecha=date.today())

@app.route('/guardar', methods=['POST'])
def guardar():
    f = request.form; modo = f['modo']
    if modo == 'ENTRADA': folio = generar_folio('NORMAL'); tipo='NORMAL'; flujo='ENTRADA'
    elif modo == 'SALIDA': folio = f['folio_manual']; tipo='OFICIO'; flujo='SALIDA'
    else: folio = f"TES/DCAT/{f['folio_ant']}/{f['anio']}/2026"; tipo='REZAGO'; flujo='ENTRADA'
    
    asunto = f['asunto']
    if 'usar_ia' in f and model:
        try: asunto = model.generate_content(f"Mejora formalmente: {asunto}").text
        except: pass

    conn = get_db()
    try:
        conn.execute("""INSERT INTO correspondencia VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (folio, f.get('cuenta',''), f.get('sicam',''), f.get('folio_ext',''), f.get('dependencia',''), 
                      asunto, f.get('ubica',''), f.get('metodo',''), f.get('depto',''), f.get('encargado',''), 
                      f.get('recibe',''), f.get('status','PENDIENTE'), f.get('seguimiento',''), f.get('fisica',''), 
                      f.get('firma',''), session['user']['nombre'], str(date.today()), tipo, flujo))
        conn.commit(); flash(f"✅ Guardado: {folio}")
    except Exception as e: flash(f"Error: {e}")
    conn.close(); return redirect(url_for('dashboard'))

@app.route('/accion', methods=['POST'])
def accion():
    f = request.form; act = f['tipo_accion']; conn = get_db()
    if act == 'TURNAR': conn.execute("UPDATE correspondencia SET encargado=?, status='EN PROCESO' WHERE folio=?", (f['nuevo_encargado'], f['folio_id']))
    elif act == 'FINALIZAR': conn.execute("UPDATE correspondencia SET status='TERMINADO' WHERE folio=?", (f['folio_id'],))
    elif act == 'CHAT': conn.execute("INSERT INTO chat (remitente, mensaje, fecha) VALUES (?,?,?)", (session['user']['nombre'], f['mensaje'], datetime.now().strftime("%H:%M")))
    elif act == 'QUEJA': conn.execute("INSERT INTO quejas (usuario, queja, fecha) VALUES (?,?,?)", (session['user']['nombre'], f['queja'], str(date.today()))); flash("Enviado.")
    elif act == 'CITA': conn.execute("INSERT INTO citas_hernan (solicitante, fecha, hora, asunto, contacto) VALUES (?,?,?,?,?)", (f['solicitante'], f['fecha'], f['hora'], f['asunto'], f['contacto'])); flash("Cita Agendada")
    elif act == 'CONSEJO': conn.execute("INSERT INTO consejo (tema, fecha, asistencia) VALUES (?,?,?)", (f['tema'], str(date.today()), str(request.form.getlist('asistentes'))))
    elif act == 'RH': # Procesa Excel RH
        try:
            file = request.files['archivo_rh']
            df = pd.read_excel(file)
            # Logica simple: Si la hora > 09:15 cuenta como retardo
            for _, row in df.iterrows():
                if str(row.get('Hora','')) > '09:15:00':
                    conn.execute("INSERT INTO rh_faltas (empleado, fecha, retardo) VALUES (?,?,1)", (row.get('Empleado',''), str(date.today())))
            flash("Excel procesado. Retardos registrados.")
        except: flash("Error al leer Excel")

    conn.commit(); conn.close(); return redirect(url_for('dashboard'))

@app.route('/imprimir/<folio>')
def imprimir(folio):
    if 'user' not in session: return redirect(url_for('index'))
    conn = get_db(); res = conn.execute("SELECT * FROM correspondencia WHERE folio=?", (folio,)).fetchone(); conn.close()
    if res:
        qr = qrcode.QRCode(box_size=10, border=4); qr.add_data(f"FOLIO:{folio}|STATUS:{res['status']}"); qr.make(fit=True)
        img = qr.make_image(fill='black', back_color='white'); data = io.BytesIO(); img.save(data, "PNG")
        return render_template('imprimir.html', r=res, qr=base64.b64encode(data.getvalue()).decode('utf-8'), hoy=date.today())
    return "Folio no encontrado"

@app.route('/consulta', methods=['POST'])
def consulta_publica():
    conn=get_db(); res=conn.execute("SELECT * FROM correspondencia WHERE folio=? OR (cuenta=? AND tipo_tramite='REZAGO')", (request.form['dato'], request.form['dato'])).fetchone(); conn.close()
    return render_template('consulta.html', res=res, f_ini=iniciales)
@app.route('/consulta', methods=['GET'])
def consulta_page(): return render_template('consulta.html', res=None)
@app.route('/logout')
def logout(): session.clear(); return redirect(url_for('index'))

if __name__ == '__main__': app.run(debug=True)