"""Fase 2 RAVE: cuentas con email + contrasena y perfiles por cuenta.

Sin dependencias nuevas: usa hashlib/scrypt de la stdlib y psycopg2 (ya instalado).
"""
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nube_db import _conn as _conn_base
from nube_db import disponible as _disponible

DIAS_SESION = 180
_ITER = 200000


def disponible():
    return _disponible()


def init_db():
    sql = Path(__file__).with_name("schema_fase2.sql").read_text(encoding="utf-8")
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute(sql)
        c.commit()
    finally:
        c.close()


_ITER_SCRYPT = 2 ** 14

def hash_pass(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=_ITER_SCRYPT, r=8, p=1)
    return f"scrypt${_ITER_SCRYPT}$8$1${salt.hex()}${dk.hex()}"


def check_pass(pw: str, stored: str) -> bool:
    stored = stored or ""
    try:
        if stored.startswith("scrypt$"):
            parts = stored.split("$")
            n = int(parts[1]); r = int(parts[2]); p = int(parts[3])
            salt = bytes.fromhex(parts[4]); h = parts[5]
            dk = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=n, r=r, p=p)
            return hmac.compare_digest(dk.hex(), h)
        if stored.startswith("pbkdf2$"):
            algo, it, salt_hex, hash_hex = stored.split("$")
            if algo != "pbkdf2":
                return False
            dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"),
                                      bytes.fromhex(salt_hex), int(it))
            return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False
    return False


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()[:180]


def _codigo_legible() -> str:
    # 4 grupos de 4 caracteres sin ambiguos, ej. K7QF-2M9X-P4RT-8WZ3
    abc = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    grupos = ["".join(secrets.choice(abc) for _ in range(4)) for _ in range(4)]
    return "-".join(grupos)


# ---------- cuentas ----------
def crear_cuenta(email: str, pw: str):
    """Devuelve (cuenta_id, codigo_recuperacion). Lanza ValueError si ya existe."""
    email = _norm_email(email)
    if len(pw or "") < 8:
        raise ValueError("La contraseña debe tener al menos 8 caracteres")
    if "@" not in email or "." not in email.split("@")[-1]:
        raise ValueError("Correo inválido")
    codigo = _codigo_legible()
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT id FROM cuentas WHERE email=%s", (email,))
        if cur.fetchone():
            raise ValueError("Ese correo ya tiene cuenta")
        cur.execute("INSERT INTO cuentas(email,pass_hash,cod_rec_hash) VALUES(%s,%s,%s) RETURNING id",
                    (email, hash_pass(pw), hash_pass(codigo.replace("-", "").upper())))
        cuenta_id = cur.fetchone()[0]
        c.commit()
        return cuenta_id, codigo
    finally:
        c.close()


def login(email: str, pw: str):
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT id, pass_hash FROM cuentas WHERE email=%s", (_norm_email(email),))
        r = cur.fetchone()
        if not r or not check_pass(pw or "", r[1]):
            return None
        return r[0]
    finally:
        c.close()


def recuperar(email: str, codigo: str, nueva: str):
    """Cambia la contraseña usando el código de recuperación. True si salió bien."""
    if len(nueva or "") < 8:
        return False
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT id, cod_rec_hash FROM cuentas WHERE email=%s", (_norm_email(email),))
        r = cur.fetchone()
        if not r or not r[1]:
            return False
        if not check_pass((codigo or "").replace("-", "").replace(" ", "").upper(), r[1]):
            return False
        cur.execute("UPDATE cuentas SET pass_hash=%s, updated_at=now() WHERE id=%s",
                    (hash_pass(nueva), r[0]))
        cur.execute("DELETE FROM sesiones WHERE cuenta_id=%s", (r[0],))
        c.commit()
        return True
    finally:
        c.close()


def generar_codigo_recuperacion(email: str):
    """Genera un código de recuperación nuevo y guarda su huella. Devuelve (email_norm, codigo) o (email_norm, None) si no existe la cuenta."""
    email = _norm_email(email)
    codigo = _codigo_legible()
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT id FROM cuentas WHERE email=%s", (email,))
        r = cur.fetchone()
        if not r:
            return email, None
        cur.execute("UPDATE cuentas SET cod_rec_hash=%s, updated_at=now() WHERE id=%s",
                    (hash_pass(codigo.replace("-", "").upper()), r[0]))
        c.commit()
        return email, codigo
    finally:
        c.close()


def cambiar_email(email: str, codigo: str, nuevo: str):
    """Cambia el correo de la cuenta usando el código de recuperación."""
    nuevo = _norm_email(nuevo)
    if "@" not in nuevo or "." not in nuevo.split("@")[-1]:
        raise ValueError("Correo nuevo inválido")
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT id, cod_rec_hash FROM cuentas WHERE email=%s", (_norm_email(email),))
        r = cur.fetchone()
        if not r or not r[1]:
            return False
        if not check_pass((codigo or "").replace("-", "").replace(" ", "").upper(), r[1]):
            return False
        cur.execute("SELECT id FROM cuentas WHERE email=%s", (nuevo,))
        if cur.fetchone():
            raise ValueError("Ese correo ya tiene cuenta")
        cur.execute("UPDATE cuentas SET email=%s, updated_at=now() WHERE id=%s", (nuevo, r[0]))
        c.commit()
        return True
    finally:
        c.close()


# ---------- sesiones ----------
def crear_sesion(cuenta_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expira = datetime.now(timezone.utc) + timedelta(days=DIAS_SESION)
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("DELETE FROM sesiones WHERE expira < now()")
        cur.execute("INSERT INTO sesiones(token,cuenta_id,expira) VALUES(%s,%s,%s)",
                    (token, cuenta_id, expira))
        c.commit()
        return token
    finally:
        c.close()


def cuenta_de_token(token: str):
    if not token:
        return None
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("SELECT c.id, c.email FROM sesiones s JOIN cuentas c ON c.id=s.cuenta_id "
                    "WHERE s.token=%s AND s.expira > now()", (token,))
        r = cur.fetchone()
        if not r:
            return None
        # Sesión deslizante: mientras se use, se renueva sola. Solo caduca si
        # nadie entra durante DIAS_SESION días.
        cur.execute("UPDATE sesiones SET expira = now() + make_interval(days => %s) "
                    "WHERE token=%s AND expira < now() + make_interval(days => %s)",
                    (DIAS_SESION, token, max(1, DIAS_SESION // 2)))
        if cur.rowcount:
            c.commit()
        return {"id": r[0], "email": r[1]}
    finally:
        c.close()


def cerrar_sesion(token: str):
    if not token:
        return
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("DELETE FROM sesiones WHERE token=%s", (token,))
        c.commit()
    finally:
        c.close()


# ---------- perfiles de la cuenta ----------
_SQL_UPSERT_PERFIL = (
    "INSERT INTO perfiles_cuenta(cuenta_id,nombre,fecha,hora,lugar,lat,lon,tz,tz_name,datos_json,visibilidad) "
    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
    "ON CONFLICT(cuenta_id,nombre) DO UPDATE SET fecha=EXCLUDED.fecha, hora=EXCLUDED.hora, "
    "lugar=EXCLUDED.lugar, lat=EXCLUDED.lat, lon=EXCLUDED.lon, tz=EXCLUDED.tz, "
    "tz_name=EXCLUDED.tz_name, datos_json=EXCLUDED.datos_json, "
    "visibilidad=EXCLUDED.visibilidad, updated_at=now()"
)


_SQL_UPSERT_PERFIL_MASIVO = _SQL_UPSERT_PERFIL.replace(
    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", "VALUES %s")


def _fila_perfil(cuenta_id: int, perfil: dict):
    # Fotos: no se guardan en la nube, solo en la copia local del proyecto.
    perfil = dict(perfil)
    perfil.pop("foto", None)
    dj = perfil.get("datos_json")
    if isinstance(dj, dict) and dj.get("foto"):
        dj = dict(dj)
        dj.pop("foto", None)
        perfil["datos_json"] = dj
    vis = perfil.get("visibilidad") or "privado"
    if vis not in ("privado", "publico"):
        vis = "privado"
    return (cuenta_id, perfil.get("nombre", "")[:120], perfil.get("fecha", ""), perfil.get("hora", ""),
            perfil.get("lugar", ""), perfil.get("lat"), perfil.get("lon"), perfil.get("tz"),
            perfil.get("tz_name", ""), json.dumps(perfil.get("datos_json") or {}), vis)


def subir_perfiles(cuenta_id: int, perfiles):
    """Sube/actualiza varios perfiles con UNA conexión y una sola confirmación.
    Antes se abría una conexión por persona: con 130 personas tardaba minutos."""
    filas = [_fila_perfil(cuenta_id, p) for p in perfiles]
    if not filas:
        return 0
    c = _conn_base()
    try:
        cur = c.cursor()
        try:
            from psycopg2.extras import execute_values
            execute_values(cur, _SQL_UPSERT_PERFIL_MASIVO, filas, page_size=300)
        except ImportError:
            cur.executemany(_SQL_UPSERT_PERFIL, filas)
        c.commit()
        return len(filas)
    finally:
        c.close()


def subir_perfil(cuenta_id: int, perfil: dict):
    return subir_perfiles(cuenta_id, [perfil])


def perfiles_de(cuenta_id: int, ligero: bool = False):
    """Perfiles de la cuenta. ligero=True omite datos_json (lista rápida para la web);
    para bajar a Alma o editar hace falta el perfil completo."""
    c = _conn_base()
    try:
        cur = c.cursor()
        if ligero:
            cur.execute("SELECT nombre,fecha,hora,lugar,visibilidad,updated_at,"
                        "COALESCE(datos_json->>'bio','') AS bio "
                        "FROM perfiles_cuenta WHERE cuenta_id=%s ORDER BY nombre", (cuenta_id,))
        else:
            cur.execute("SELECT nombre,fecha,hora,lugar,lat,lon,tz,tz_name,datos_json,visibilidad,updated_at "
                        "FROM perfiles_cuenta WHERE cuenta_id=%s ORDER BY nombre", (cuenta_id,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        c.close()


def borrar_perfil(cuenta_id: int, nombre: str):
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("DELETE FROM perfiles_cuenta WHERE cuenta_id=%s AND nombre=%s", (cuenta_id, nombre))
        n = cur.rowcount
        c.commit()
        return n
    finally:
        c.close()


def renombrar_perfil(cuenta_id: int, de: str, a: str):
    """Renombra un perfil de la cuenta (resuelve conflicto mismo diseño, otro nombre)."""
    de, a = str(de or '').strip(), str(a or '').strip()
    if not de or not a:
        return 0
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("UPDATE perfiles_cuenta SET nombre=%s, updated_at=now() "
                    "WHERE cuenta_id=%s AND nombre=%s", (a[:120], cuenta_id, de))
        n = cur.rowcount
        c.commit()
        return n
    finally:
        c.close()


def borrar_perfiles(cuenta_id: int, nombres):
    """Quita varios perfiles en una sola operación (espejo de la nube)."""
    limpios = [str(n)[:120] for n in nombres if str(n or '').strip()]
    if not limpios:
        return 0
    c = _conn_base()
    try:
        cur = c.cursor()
        cur.execute("DELETE FROM perfiles_cuenta WHERE cuenta_id=%s AND nombre = ANY(%s)",
                    (cuenta_id, limpios))
        n = cur.rowcount
        c.commit()
        return n
    finally:
        c.close()


def get_yo(cuenta_id: int):
    """Nombre del yo guardado en Neon. '' si no hay."""
    c = _conn_base()
    try:
        cur = c.cursor()
        try:
            cur.execute("SELECT yo_nombre FROM cuentas WHERE id=%s", (cuenta_id,))
            r = cur.fetchone()
            return (str(r[0] or '').strip() if r else '')
        except Exception:
            c.rollback()
            return ''
    finally:
        c.close()


def set_yo(cuenta_id: int, nombre: str):
    c = _conn_base()
    try:
        cur = c.cursor()
        try:
            cur.execute("UPDATE cuentas SET yo_nombre=%s, updated_at=now() WHERE id=%s",
                        (str(nombre or '').strip()[:120], cuenta_id))
            c.commit()
        except Exception:
            # Columna aún no migrada en Neon: reintentar tras crearla.
            c.rollback()
            cur.execute("ALTER TABLE cuentas ADD COLUMN IF NOT EXISTS yo_nombre TEXT DEFAULT ''")
            cur.execute("UPDATE cuentas SET yo_nombre=%s, updated_at=now() WHERE id=%s",
                        (str(nombre or '').strip()[:120], cuenta_id))
            c.commit()
    finally:
        c.close()
