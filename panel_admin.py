"""Panel privado de actividad de RAVE/Alma.

Se registra desde app.py con crear_blueprint(): recibe el path secreto y los
helpers de identidad del proceso principal, para no duplicar logica ni crear
imports circulares.

- Actividad: KPIs explicados, listas de mensajes sin leer, matches, bloqueos y
  reportes, serie diaria y una tabla unica de eventos con filtros y paginacion.
- Sesiones: todo lo que hizo cada persona agrupado por sesion (corte por
  inactividad), dibujado como una tira SVG horizontal con emojis y tooltips.
- Visitas: entradas web con pais y compania resueltos por IP, y descargas APK.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, Response, redirect, render_template, request, url_for

from nube_db import _conn

_TIPOS = {
    "todo": "Todo",
    "cuenta": "Cuentas",
    "perfil": "Perfiles",
    "mensaje": "Mensajes",
    "voto": "Votos",
    "bloqueo": "Bloqueos",
    "reporte": "Reportes",
    "visita": "Visitas",
    "descarga": "Descargas",
    "uso": "Uso de la app",
}

_FUENTE_TEXTO = {
    "blog": "Blog",
    "alma": "App Alma",
    "web": "Otro sitio",
    "directo": "Directo",
    "local": "Local",
}

_RANGOS = {"7": 7, "30": 30, "90": 90}

_POR_PAGINA = 50

_TZ_UY = timezone(timedelta(hours=-3))  # Uruguay: UTC-3 todo el año

# Acceso al panel: clave en .env (ADMIN_CLAVE) y bloqueo por intentos fallidos.
_CLAVE = (os.environ.get("ADMIN_CLAVE") or "").strip()
_COOKIE_PANEL = "dh_panel"
_INTENTOS = {}
_INTENTOS_LIMITE = 5
_INTENTOS_VENTANA = 600
_BAN_MINUTOS = 30

_INDICES = (
    "CREATE INDEX IF NOT EXISTS idx_cuentas_created ON cuentas(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_perfiles_cuenta_created ON perfiles_cuenta(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_buscar_msg_created ON buscar_mensajes(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_buscar_votos_updated ON buscar_votos(updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_buscar_bloqueos_created ON buscar_bloqueos(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_buscar_reportes_created ON buscar_reportes(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_ip_info_actualizado ON ip_info(actualizado)",
)

_TABLA_IP = """
CREATE TABLE IF NOT EXISTS ip_info (
    ip TEXT PRIMARY KEY,
    pais TEXT DEFAULT '',
    codigo TEXT DEFAULT '',
    organizacion TEXT DEFAULT '',
    actualizado TIMESTAMPTZ DEFAULT now()
)
"""

_VISTA = """
CREATE OR REPLACE VIEW actividad_diaria AS
SELECT dia,
       SUM(cuentas)::int   AS cuentas,
       SUM(perfiles)::int  AS perfiles,
       SUM(mensajes)::int  AS mensajes,
       SUM(votos)::int     AS votos,
       SUM(bloqueos)::int  AS bloqueos,
       SUM(reportes)::int  AS reportes,
       SUM(visitas)::int   AS visitas,
       SUM(descargas)::int AS descargas
FROM (
    SELECT created_at::date AS dia, 1 AS cuentas, 0 AS perfiles, 0 AS mensajes,
           0 AS votos, 0 AS bloqueos, 0 AS reportes, 0 AS visitas, 0 AS descargas
    FROM cuentas
    UNION ALL
    SELECT created_at::date, 0, 1, 0, 0, 0, 0, 0, 0 FROM perfiles_cuenta
    UNION ALL
    SELECT created_at::date, 0, 0, 1, 0, 0, 0, 0, 0 FROM buscar_mensajes
    UNION ALL
    SELECT COALESCE(updated_at, now())::date, 0, 0, 0, 1, 0, 0, 0, 0 FROM buscar_votos
    UNION ALL
    SELECT created_at::date, 0, 0, 0, 0, 1, 0, 0, 0 FROM buscar_bloqueos
    UNION ALL
    SELECT created_at::date, 0, 0, 0, 0, 0, 1, 0, 0 FROM buscar_reportes
    UNION ALL
    SELECT created_at::date, 0, 0, 0, 0, 0, 0, 1, 0 FROM visitas
    WHERE NOT COALESCE(es_propia, FALSE)
    UNION ALL
    SELECT created_at::date, 0, 0, 0, 0, 0, 0, 0, 1 FROM descargas_apk
) t
GROUP BY dia
"""

_UNION = """
SELECT c.created_at AS fecha, 'cuenta' AS tipo, c.email AS actor,
       'Cuenta nueva' AS detalle,
       CASE WHEN c.verificado THEN 'verificada' ELSE 'pendiente' END AS estado,
       NULL::integer AS medida, '' AS fuente, '' AS navegador
FROM cuentas c
UNION ALL
SELECT p.created_at, 'perfil', c.email, p.nombre, p.visibilidad, NULL::integer, '', ''
FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
UNION ALL
SELECT m.created_at, 'mensaje', de.email || ' -> ' || a.email, left(m.texto, 140),
       CASE WHEN m.leido_at IS NULL THEN 'sin leer' ELSE 'leido' END, NULL::integer, '', ''
FROM buscar_mensajes m
JOIN cuentas de ON de.id = m.de_cuenta
JOIN cuentas a ON a.id = m.a_cuenta
UNION ALL
SELECT COALESCE(v.updated_at, now()), 'voto', de.email || ' -> ' || a.email,
       v.de_nombre || CASE WHEN v.valor = '=' THEN ' = ' ELSE ' X ' END || v.a_nombre,
       v.valor, NULL::integer, '', ''
FROM buscar_votos v
JOIN cuentas de ON de.id = v.de_cuenta
JOIN cuentas a ON a.id = v.a_cuenta
UNION ALL
SELECT b.created_at, 'bloqueo', de.email || ' -> ' || a.email, 'Bloqueo vigente', 'activo',
       NULL::integer, '', ''
FROM buscar_bloqueos b
JOIN cuentas de ON de.id = b.de_cuenta
JOIN cuentas a ON a.id = b.a_cuenta
UNION ALL
SELECT r.created_at, 'reporte', de.email || ' -> ' || a.email,
       left(COALESCE(r.motivo, ''), 140), 'reporte', NULL::integer, '', ''
FROM buscar_reportes r
JOIN cuentas de ON de.id = r.de_cuenta
JOIN cuentas a ON a.id = r.a_cuenta
UNION ALL
SELECT vi.created_at, 'visita', vi.ip, COALESCE(NULLIF(vi.path, ''), '/'), '',
       vi.duracion_seg, COALESCE(vi.fuente, ''), COALESCE(vi.navegador, '')
FROM visitas vi
WHERE left(vi.ip, 4) <> '127.' AND vi.ip <> '::1'
  AND NOT (%(ocultar)s AND (COALESCE(vi.es_propia, FALSE) OR vi.ip = ANY(%(ips)s::text[])))
UNION ALL
SELECT d.created_at, 'descarga', d.ip,
       COALESCE(d.apk, '') || CASE WHEN d.tipo = 'actualizacion' THEN ' · actualizacion' ELSE ' · instalacion' END
       || CASE WHEN COALESCE(d.idioma, '') <> '' THEN ' · ' || d.idioma ELSE '' END
       || CASE WHEN COALESCE(d.referer, '') <> '' THEN ' · ' || left(d.referer, 120) ELSE '' END,
       '', NULL::integer, COALESCE(d.fuente, ''), COALESCE(d.navegador, '')
FROM descargas_apk d
UNION ALL
SELECT a.created_at, 'uso', COALESCE(NULLIF(a.email, ''), a.ip),
       a.metodo || ' ' || a.ruta,
       CASE WHEN a.cuenta_id IS NULL THEN 'sin sesion' ELSE 'con sesion' END,
       NULL::integer, COALESCE(a.fuente, ''), COALESCE(a.navegador, '')
FROM acciones_cuenta a
"""

_ETIQUETA_TIPO = {
    "cuenta": "Cuenta", "perfil": "Perfil", "mensaje": "Mensaje", "voto": "Voto",
    "bloqueo": "Bloqueo", "reporte": "Reporte", "visita": "Visita", "descarga": "Descarga",
    "uso": "Uso",
}

_AYUDA_TIPO = {
    "cuenta": "Se creo una cuenta nueva.",
    "perfil": "Se creo un perfil de Diseno Humano.",
    "mensaje": "Mensaje enviado en el chat entre dos cuentas.",
    "voto": "Voto = (me interesa) o X (descartar) entre dos personas.",
    "bloqueo": "Una cuenta bloqueo a otra; el bloqueo sigue vigente.",
    "reporte": "Una cuenta reporto a otra. El motivo aparece en Que paso.",
    "visita": "Entrada a la web publica.",
    "descarga": "Descarga del archivo APK de Alma.",
    "uso": "Un pedido a la API hecho por una cuenta. La ruta dice que intento hacer.",
}

_AYUDA_ESTADO = {
    "verificada": "El correo de la cuenta fue confirmado.",
    "pendiente": "La cuenta existe, pero el correo todavia no se confirmo.",
    "privado": "Perfil visible solo para su dueno.",
    "publico": "Perfil visible en Buscar personas.",
    "sin leer": "Mensaje enviado que el destinatario todavia no abrio.",
    "leido": "El destinatario abrio el mensaje.",
    "activo": "Bloqueo vigente: uno de los dos no quiere ver ni recibir al otro.",
    "reporte": "Un usuario reporto a otro. El motivo esta en Que paso.",
    "=": "Voto de match: si los dos se votan asi, se convierten en match.",
    "X": "Voto de descarte: esa persona no le interesa.",
    "con sesion": "La cuenta estaba identificada al hacer el pedido.",
    "sin sesion": "El pedido llego sin sesion: no se sabe de quien es.",
}

_GEO = {}
_VISTA_OK = False


def _num(cur, sql, args=None):
    try:
        cur.execute(sql, args or {})
        r = cur.fetchone()
        return r[0] if r and r[0] is not None else 0
    except Exception:
        return 0


def _filas(cur, sql, args=None):
    cur.execute(sql, args or {})
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _filas_planas(cur, sql, args=None):
    cur.execute(sql, args or {})
    return cur.fetchall()


def _asegurar(c):
    globals()["_VISTA_OK"] = True
    for sql in (_TABLA_IP,) + _INDICES:
        try:
            cur = c.cursor()
            cur.execute(sql)
            c.commit()
            cur.close()
        except Exception:
            c.rollback()
    try:
        cur = c.cursor()
        cur.execute(_VISTA)
        c.commit()
        cur.close()
    except Exception:
        c.rollback()


def _hoy_uy():
    """Fecha de hoy en Uruguay, no la del servidor (Render trabaja en UTC)."""
    return datetime.now(_TZ_UY).date()


def _zona_uruguay(c):
    """Hace que Neon devuelva y formatee las fechas en hora de Uruguay."""
    try:
        cur = c.cursor()
        cur.execute("SET TIME ZONE 'America/Montevideo'")
        c.commit()
        cur.close()
        return True
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        return False


def _ip_cliente():
    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return (xff or request.remote_addr or "")[:80]


def _firma(clave):
    return hmac.new(clave.encode("utf-8"), b"rave-panel", hashlib.sha256).hexdigest()


def _autorizado():
    """Sin clave configurada no se pide login (el panel avisa en rojo)."""
    if not _CLAVE:
        return True
    return hmac.compare_digest(request.cookies.get(_COOKIE_PANEL) or "", _firma(_CLAVE))


def _marcar_fallo(ip):
    ahora = time.time()
    lista = [t for t in _INTENTOS.get(ip, []) if ahora - t < _INTENTOS_VENTANA]
    lista.append(ahora)
    _INTENTOS[ip] = lista
    if len(_INTENTOS) > 500:
        _INTENTOS.clear()
    return len(lista) >= _INTENTOS_LIMITE


def _fmt_duracion(seg):
    try:
        seg = int(seg)
    except (TypeError, ValueError):
        return ""
    if seg <= 0:
        return "0 s"
    horas, resto = divmod(seg, 3600)
    minutos, segundos = divmod(resto, 60)
    if horas:
        return f"{horas} h {minutos} min"
    if minutos:
        return f"{minutos} min {segundos} s"
    return f"{segundos} s"


def _geo_batch(ips):
    """Pais y organizacion de hasta 100 IPs en una sola consulta."""
    try:
        cuerpo = json.dumps([{"query": ip} for ip in ips]).encode("utf-8")
        pedido = urllib.request.Request(
            "http://ip-api.com/batch?fields=status,country,countryCode,isp,org,as,query",
            data=cuerpo,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(pedido, timeout=3) as respuesta:
            lista = json.load(respuesta)
    except Exception:
        return {}
    salida = {}
    for item in lista or []:
        if item.get("status") != "success":
            continue
        organizacion = (item.get("org") or item.get("isp") or item.get("as") or "").strip()
        salida[item.get("query")] = {
            "pais": (item.get("country") or "").strip(),
            "codigo": (item.get("countryCode") or "").strip(),
            "organizacion": organizacion,
        }
    return salida


def _enriquecer_ips(c, ips):
    """Devuelve {ip: pais, codigo, organizacion}; usa memoria, Neon y una API."""
    limpias = []
    for ip in ips:
        ip = (ip or "").strip()
        if not ip or ip.startswith(("127.", "10.", "192.168.", "172.16.", "172.17.",
                                    "172.18.", "172.19.", "172.2", "172.30.", "172.31.", "::1")):
            continue
        if ip not in limpias:
            limpias.append(ip)
    if not limpias:
        return {}

    datos = {ip: _GEO[ip] for ip in limpias if ip in _GEO}
    faltan = [ip for ip in limpias if ip not in datos]
    if faltan:
        try:
            cur = c.cursor()
            cur.execute("SELECT ip, pais, codigo, organizacion FROM ip_info WHERE ip = ANY(%s::text[])", (faltan,))
            for ip, pais, codigo, organizacion in cur.fetchall():
                datos[ip] = _GEO[ip] = {
                    "pais": pais or "", "codigo": codigo or "", "organizacion": organizacion or "",
                }
            cur.close()
        except Exception:
            c.rollback()

    nuevos = [ip for ip in limpias if ip not in datos][:100]
    if nuevos:
        resueltas = _geo_batch(nuevos)
        try:
            cur = c.cursor()
            for ip in nuevos:
                d = resueltas.get(ip) or {"pais": "", "codigo": "", "organizacion": ""}
                datos[ip] = _GEO[ip] = d
                cur.execute(
                    "INSERT INTO ip_info(ip, pais, codigo, organizacion, actualizado) "
                    "VALUES(%s, %s, %s, %s, now()) ON CONFLICT (ip) DO UPDATE SET "
                    "pais=EXCLUDED.pais, codigo=EXCLUDED.codigo, "
                    "organizacion=EXCLUDED.organizacion, actualizado=now()",
                    (ip, d["pais"], d["codigo"], d["organizacion"]),
                )
            c.commit()
            cur.close()
        except Exception:
            c.rollback()
    vacio = {"pais": "", "codigo": "", "organizacion": ""}
    return {ip: datos.get(ip) or vacio for ip in limpias}


def _delta(actual, previo):
    actual = int(actual or 0)
    previo = int(previo or 0)
    if not previo:
        return None
    return int(round((actual - previo) * 100.0 / previo))


def _filtros(ips_propias):
    rango = (request.args.get("rango") or "30").strip()
    if rango not in _RANGOS:
        rango = "30"
    tipo = (request.args.get("tipo") or "todo").strip().lower()
    if tipo not in _TIPOS:
        tipo = "todo"
    orden = (request.args.get("orden") or "fecha").strip().lower()
    if orden not in ("fecha", "tipo", "actor"):
        orden = "fecha"
    direccion = (request.args.get("dir") or "desc").strip().lower()
    if direccion not in ("asc", "desc"):
        direccion = "desc"
    try:
        pagina = max(1, int(request.args.get("pagina") or 1))
    except (TypeError, ValueError):
        pagina = 1
    return {
        "rango": rango,
        "dias": _RANGOS[rango],
        "tipo": tipo,
        "q": (request.args.get("q") or "").strip()[:80],
        "orden": orden,
        "dir": direccion,
        "pagina": pagina,
        "ocultar": request.args.get("ocultar") == "1",
        "ips": sorted(ips_propias),
    }


def _ritmo(cur):
    filas = {}
    try:
        for r in _filas(
            cur,
            "SELECT dia, cuentas, perfiles, mensajes, votos, visitas FROM actividad_diaria "
            "WHERE dia > CURRENT_DATE - 15 ORDER BY dia",
        ):
            filas[r["dia"]] = r
    except Exception:
        cur.connection.rollback()
    hoy = _hoy_uy()
    actual = {"cuentas": 0, "perfiles": 0, "mensajes": 0, "votos": 0, "visitas": 0}
    previo = dict(actual)
    for dia, r in filas.items():
        destino = actual if (hoy - dia).days < 7 else previo
        for clave in destino:
            destino[clave] += int(r.get(clave) or 0)
    return {
        "cuentas": _delta(actual["cuentas"], previo["cuentas"]),
        "perfiles": _delta(actual["perfiles"], previo["perfiles"]),
        "mensajes": _delta(actual["mensajes"], previo["mensajes"]),
        "votos": _delta(actual["votos"], previo["votos"]),
        "visitas": _delta(actual["visitas"], previo["visitas"]),
        "actual": actual,
        "previo": previo,
    }


def _pl(n, uno, varios):
    return uno if n == 1 else varios


def _resumen(cur, dias, filtros):
    """Qué pasa en el periodo elegido, contado por personas y conversaciones.

    Un número sin periodo ni dueño engaña: 13 mensajes pueden ser una sola
    conversación. Acá el número grande es la cantidad de personas o de
    conversaciones, y el detalle dice cuántos eventos crudos la forman.
    """
    args = {"d": dias, "d2": dias * 2,
            "ips": filtros.get("ips") or [], "ocultar": bool(filtros.get("ocultar"))}
    act_d, act_h = "now() - (%(d)s * interval '1 day')", "now()"
    prev_d, prev_h = "now() - (%(d2)s * interval '1 day')", "now() - (%(d)s * interval '1 day')"

    def _par(tabla, col="created_at", extra=""):
        return (
            _num(cur, f"SELECT count(*) FROM {tabla} WHERE {col} > {act_d} AND {col} <= {act_h} {extra}", args),
            _num(cur, f"SELECT count(*) FROM {tabla} WHERE {col} > {prev_d} AND {col} <= {prev_h} {extra}", args),
        )

    def _personas(desde, hasta):
        return _num(cur, f"""
            SELECT count(*) FROM (
              SELECT id AS cuenta_id FROM cuentas WHERE created_at > {desde} AND created_at <= {hasta}
              UNION SELECT cuenta_id FROM perfiles_cuenta WHERE created_at > {desde} AND created_at <= {hasta}
              UNION SELECT de_cuenta FROM buscar_mensajes WHERE created_at > {desde} AND created_at <= {hasta}
              UNION SELECT de_cuenta FROM buscar_votos WHERE COALESCE(updated_at, now()) > {desde} AND COALESCE(updated_at, now()) <= {hasta}
              UNION SELECT de_cuenta FROM buscar_bloqueos WHERE created_at > {desde} AND created_at <= {hasta}
              UNION SELECT de_cuenta FROM buscar_reportes WHERE created_at > {desde} AND created_at <= {hasta}
              UNION SELECT cuenta_id FROM sesiones WHERE creada > {desde} AND creada <= {hasta}
            ) p""", args)

    try:
        cuentas_n, cuentas_p = _par("cuentas")
        perfiles_n, perfiles_p = _par("perfiles_cuenta")
        mensajes_n, mensajes_p = _par("buscar_mensajes")
        votos_n, votos_p = _par("buscar_votos", "COALESCE(updated_at, now())")
        visitas_n, visitas_p = _par(
            "visitas",
            extra="AND NOT (%(ocultar)s AND (COALESCE(es_propia, FALSE) OR ip = ANY(%(ips)s::text[])))"
                  " AND NOT COALESCE(es_propia, FALSE)")
        personas_n = _personas(act_d, act_h)
        personas_p = _personas(prev_d, prev_h)
        cuentas_perfiles = _num(cur, f"SELECT count(DISTINCT cuenta_id) FROM perfiles_cuenta "
                                     f"WHERE created_at > {act_d} AND created_at <= {act_h}", args)
        conversaciones = _num(cur, f"SELECT count(*) FROM (SELECT DISTINCT LEAST(m.de_cuenta, m.a_cuenta) AS a, "
                                   f"GREATEST(m.de_cuenta, m.a_cuenta) AS b FROM buscar_mensajes m "
                                   f"WHERE m.created_at > {act_d} AND m.created_at <= {act_h}) c", args)
        personas_chat = _num(cur, f"SELECT count(*) FROM (SELECT de_cuenta AS c FROM buscar_mensajes "
                                  f"WHERE created_at > {act_d} AND created_at <= {act_h} "
                                  f"UNION SELECT a_cuenta FROM buscar_mensajes "
                                  f"WHERE created_at > {act_d} AND created_at <= {act_h}) p", args)
        sin_leer_per = _num(cur, f"SELECT count(*) FROM buscar_mensajes WHERE leido_at IS NULL "
                                 f"AND created_at > {act_d} AND created_at <= {act_h}", args)
        votantes = _num(cur, f"SELECT count(DISTINCT de_cuenta) FROM buscar_votos "
                             f"WHERE COALESCE(updated_at, now()) > {act_d} "
                             f"AND COALESCE(updated_at, now()) <= {act_h}", args)
        ips = _num(cur, f"SELECT count(DISTINCT ip) FROM visitas WHERE created_at > {act_d} "
                        f"AND created_at <= {act_h} AND ip <> '' "
                        f"AND NOT (%(ocultar)s AND (COALESCE(es_propia, FALSE) OR ip = ANY(%(ips)s::text[]))) "
                        f"AND NOT COALESCE(es_propia, FALSE)", args)
        cuentas_total = _num(cur, "SELECT count(*) FROM cuentas", args)
        perfiles_total = _num(cur, "SELECT count(*) FROM perfiles_cuenta", args)
        con_perfil_total = _num(cur, "SELECT count(DISTINCT cuenta_id) FROM perfiles_cuenta", args)
        sin_leer_total = _num(cur, "SELECT count(*) FROM buscar_mensajes WHERE leido_at IS NULL", args)
        matches_total = _num(cur,
            "SELECT count(*) FROM buscar_votos v WHERE v.valor='=' AND EXISTS "
            "(SELECT 1 FROM buscar_votos w WHERE w.de_cuenta=v.a_cuenta "
            "AND w.de_nombre=v.a_nombre AND w.a_nombre=v.de_nombre AND w.valor='=')", args) // 2
        sesiones_vig = _num(cur, "SELECT count(*) FROM sesiones WHERE expira > now()", args)
    except Exception:
        cur.connection.rollback()
        return {}

    def _cmp(actual, previo, nombre=""):
        medio = f" en {nombre}" if nombre else ""
        if not previo:
            return ("sin comparación previa", "neutro") if not actual else (f"primeros datos{medio}", "neutro")
        d = _delta(actual, previo)
        if d > 0:
            return (f"+{d}%{medio} vs los {dias} días previos", "sube")
        if d < 0:
            return (f"{d}%{medio} vs los {dias} días previos", "baja")
        return (f"igual que los {dias} días previos", "neutro")

    def _tarjeta(emoji, valor, etiqueta, detalle, cmp_txt, cmp_cls, ayuda):
        return {"emoji": emoji, "valor": valor, "etiqueta": etiqueta, "detalle": detalle,
                "delta_txt": cmp_txt, "delta_cls": cmp_cls, "ayuda": ayuda}

    pc_txt, pc_cls = _cmp(personas_n, personas_p, "personas activas")
    pg_txt, pg_cls = _cmp(cuentas_n, cuentas_p)
    pf_txt, pf_cls = _cmp(perfiles_n, perfiles_p)
    ms_txt, ms_cls = _cmp(mensajes_n, mensajes_p, "mensajes")
    vs_txt, vs_cls = _cmp(visitas_n, visitas_p)

    tarjetas = [
        _tarjeta("👥", personas_n, "personas activas",
                 f"{cuentas_n} {_pl(cuentas_n, 'cuenta nueva', 'cuentas nuevas')} en el periodo",
                 pc_txt, pc_cls,
                 "Cuentas distintas que en el periodo crearon una cuenta, un perfil, "
                 "mandaron un mensaje, votaron, bloquearon, reportaron o abrieron sesión."),
        _tarjeta("💬", conversaciones, _pl(conversaciones, "conversación", "conversaciones"),
                 f"{mensajes_n} mensajes entre {personas_chat} {_pl(personas_chat, 'persona', 'personas')} · {sin_leer_per} sin leer",
                 ms_txt, ms_cls,
                 "Una conversación es un par de cuentas que se escribieron. "
                 "El número grande cuenta conversaciones, no mensajes sueltos."),
        _tarjeta("💞", matches_total, _pl(matches_total, "match histórico", "matches históricos"),
                 f"{votos_n} votos en el periodo, de {votantes} {_pl(votantes, 'persona', 'personas')}",
                 f"{votos_n} {_pl(votos_n, 'voto nuevo', 'votos nuevos')} en el periodo", "neutro",
                 "Parejas que se votaron «me interesa» mutuamente, en total hasta hoy."),
        _tarjeta("🧬", perfiles_n, _pl(perfiles_n, "perfil nuevo", "perfiles nuevos"),
                 f"de {cuentas_perfiles} {_pl(cuentas_perfiles, 'cuenta', 'cuentas')} · {perfiles_total} en total",
                 pf_txt, pf_cls,
                 "Perfiles de Diseño Humano creados en el periodo. Una cuenta puede cargar muchos en lote."),
        _tarjeta("👤", cuentas_n, _pl(cuentas_n, "cuenta nueva", "cuentas nuevas"),
                 f"{cuentas_total} en total · {con_perfil_total} con perfil",
                 pg_txt, pg_cls,
                 "Cuentas registradas en el periodo, comparadas con el periodo anterior equivalente."),
        _tarjeta("🌐", visitas_n, _pl(visitas_n, "visita", "visitas"),
                 f"desde {ips} {_pl(ips, 'IP distinta', 'IPs distintas')}",
                 vs_txt, vs_cls,
                 "Entradas a la web pública en el periodo, sin contar las propias marcadas."),
    ]
    if not personas_n and not visitas_n:
        frase = f"En los últimos {dias} días no hubo actividad registrada con cuenta ni visitas."
    else:
        frase = (
            f"En los últimos {dias} días estuvieron activas {personas_n} "
            f"{_pl(personas_n, 'persona', 'personas')} con cuenta. "
            f"Se crearon {cuentas_n} {_pl(cuentas_n, 'cuenta', 'cuentas')} y {perfiles_n} "
            f"perfiles de {cuentas_perfiles} {_pl(cuentas_perfiles, 'cuenta', 'cuentas')}; "
            f"hubo {mensajes_n} mensajes en {conversaciones} "
            f"{_pl(conversaciones, 'conversación', 'conversaciones')} entre {personas_chat} "
            f"personas ({sin_leer_per} sin leer) y {visitas_n} visitas desde {ips} IPs. "
            f"En total hay {cuentas_total} cuentas, {perfiles_total} perfiles y "
            f"{matches_total} {_pl(matches_total, 'match histórico', 'matches históricos')}."
        )
    if sesiones_vig:
        frase += (f" Ojo: hay {sesiones_vig} sesiones con cookie vigente, pero duran 180 días, "
                  "así que eso no es actividad de ahora.")
    return {"dias": dias, "frase": frase, "tarjetas": tarjetas,
            "sin_leer_total": sin_leer_total}


def _serie(cur, dias):
    try:
        filas = _filas(
            cur,
            "SELECT dia, cuentas, perfiles, mensajes, votos, bloqueos, reportes, "
            "visitas, descargas FROM actividad_diaria "
            "WHERE dia > CURRENT_DATE - %(d)s ORDER BY dia",
            {"d": dias},
        )
    except Exception:
        cur.connection.rollback()
        return []
    por_dia = {f["dia"]: f for f in filas}
    salida = []
    hoy = _hoy_uy()
    for i in range(dias - 1, -1, -1):
        dia = date.fromordinal(hoy.toordinal() - i)
        r = por_dia.get(dia) or {}
        total = sum(int(r.get(k) or 0) for k in
                    ("cuentas", "perfiles", "mensajes", "votos", "bloqueos", "reportes", "visitas", "descargas"))
        salida.append({"dia": dia, "total": total,
                       "cuentas": int(r.get("cuentas") or 0),
                       "mensajes": int(r.get("mensajes") or 0),
                       "visitas": int(r.get("visitas") or 0)})
    return salida


def _eventos(c, f):
    cur = c.cursor()
    args = {
        "tipo": f["tipo"],
        "q": "%" + f["q"] + "%",
        "ips": f["ips"],
        "ocultar": f["ocultar"],
    }
    where = "(%(tipo)s = 'todo' OR ev.tipo = %(tipo)s) " \
            "AND (ev.actor ILIKE %(q)s OR ev.detalle ILIKE %(q)s)"
    orden = {"fecha": "ev.fecha", "tipo": "ev.tipo", "actor": "ev.actor"}[f["orden"]]
    direccion = "ASC" if f["dir"] == "asc" else "DESC"
    try:
        total = _num(cur, f"SELECT count(*) FROM ({_UNION}) ev WHERE {where}", args)
        filas = _filas(
            cur,
            f"SELECT ev.fecha, ev.tipo, ev.actor, ev.detalle, ev.estado, ev.medida, "
            f"ev.fuente, ev.navegador "
            f"FROM ({_UNION}) ev WHERE {where} ORDER BY {orden} {direccion}, ev.fecha DESC "
            f"LIMIT %(lim)s OFFSET %(off)s",
            dict(args, lim=_POR_PAGINA, off=(f["pagina"] - 1) * _POR_PAGINA),
        )
    except Exception as e:
        c.rollback()
        return [], 0, str(e)[:160]

    info = _enriquecer_ips(c, [r["actor"] for r in filas if r["tipo"] in ("visita", "descarga")])
    for r in filas:
        fecha = r.get("fecha")
        r["fecha_txt"] = fecha.strftime("%d/%m %H:%M") if isinstance(fecha, (datetime, date)) else ""
        r["tipo_txt"] = _ETIQUETA_TIPO.get(r["tipo"], r["tipo"])
        r["tipo_ayuda"] = _AYUDA_TIPO.get(r["tipo"], "")
        r["actor"] = r.get("actor") or "(sin dato)"
        r["detalle"] = r.get("detalle") or ""
        r["estado"] = r.get("estado") or ""
        r["estado_ayuda"] = _AYUDA_ESTADO.get(r["estado"], "")
        r["fuente"] = r.get("fuente") or ""
        r["fuente_txt"] = _FUENTE_TEXTO.get(r["fuente"], r["fuente"])
        r["navegador"] = r.get("navegador") or ""
        r["propia"] = r["tipo"] in ("visita", "descarga") and r["actor"] in f["ips"]
        r["medida_txt"] = _fmt_duracion(r["medida"]) if r.get("medida") is not None else ""
        try:
            seg = int(r.get("medida") or 0)
        except (TypeError, ValueError):
            seg = 0
        r["medida_seg"] = seg
        r["medida_pct"] = round(min(100.0, seg / 36.0), 1)
        if r["tipo"] in ("visita", "descarga"):
            d = info.get(r["actor"]) or {}
            r["origen"] = " · ".join(x for x in (d.get("pais"), d.get("organizacion")) if x)
        else:
            r["origen"] = ""
    return filas, int(total or 0), ""


def _sin_leer(c, limite=10):
    try:
        return _filas(
            c.cursor(),
            "SELECT to_char(m.created_at, 'DD/MM HH24:MI') AS fecha, de.email AS de, "
            "a.email AS para, left(m.texto, 120) AS texto "
            "FROM buscar_mensajes m JOIN cuentas de ON de.id=m.de_cuenta "
            "JOIN cuentas a ON a.id=m.a_cuenta WHERE m.leido_at IS NULL "
            "ORDER BY m.created_at DESC LIMIT %(lim)s",
            {"lim": limite},
        )
    except Exception:
        c.rollback()
        return []


def _matches(c, limite=12):
    try:
        return _filas(
            c.cursor(),
            "SELECT v.de_nombre AS persona_a, v.a_nombre AS persona_b, "
            "max(v.updated_at) AS fecha, min(de.email) AS correo_a, min(a.email) AS correo_b "
            "FROM buscar_votos v "
            "JOIN buscar_votos w ON w.de_nombre=v.a_nombre AND w.a_nombre=v.de_nombre "
            "  AND w.valor='=' AND w.de_cuenta <> v.de_cuenta "
            "JOIN cuentas de ON de.id=v.de_cuenta JOIN cuentas a ON a.id=v.a_cuenta "
            "WHERE v.valor='=' AND v.de_nombre < v.a_nombre "
            "GROUP BY v.de_nombre, v.a_nombre ORDER BY fecha DESC NULLS LAST LIMIT %(lim)s",
            {"lim": limite},
        )
    except Exception:
        c.rollback()
        return []


def _bloqueos(c, limite=10):
    try:
        return _filas(
            c.cursor(),
            "SELECT to_char(b.created_at, 'DD/MM HH24:MI') AS fecha, de.email AS de, "
            "a.email AS para FROM buscar_bloqueos b "
            "JOIN cuentas de ON de.id=b.de_cuenta JOIN cuentas a ON a.id=b.a_cuenta "
            "ORDER BY b.created_at DESC LIMIT %(lim)s",
            {"lim": limite},
        )
    except Exception:
        c.rollback()
        return []


def _reportes(c, limite=10):
    try:
        return _filas(
            c.cursor(),
            "SELECT to_char(r.created_at, 'DD/MM HH24:MI') AS fecha, de.email AS de, "
            "a.email AS para, left(COALESCE(r.motivo, ''), 140) AS motivo "
            "FROM buscar_reportes r "
            "JOIN cuentas de ON de.id=r.de_cuenta JOIN cuentas a ON a.id=r.a_cuenta "
            "ORDER BY r.created_at DESC LIMIT %(lim)s",
            {"lim": limite},
        )
    except Exception:
        c.rollback()
        return []


def _bandera(codigo):
    codigo = (codigo or "").strip().upper()
    if len(codigo) != 2 or not codigo.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in codigo)


def _senales_ip(filas):
    """Señales de actividad sospechosa o reiterativa en visitas de una IP.

    filas: (created_at, path, user_agent) de los últimos 30 días, ordenadas.
    Son indicios para revisar, no pruebas: un sondeo legítimo también da ritmo.
    """
    from collections import Counter

    senales = []
    total = len(filas)
    if total < 20:
        return senales
    tiempos = [f[0] for f in filas if f[0] is not None]
    # Ráfaga: máximo de visitas en cualquier ventana de 10 minutos.
    mejor = 0
    j = 0
    for i, t in enumerate(tiempos):
        while j < len(tiempos) and (tiempos[j] - t).total_seconds() <= 600:
            j += 1
        mejor = max(mejor, j - i)
    if mejor >= 40:
        senales.append({"titulo": f"Ráfaga de {mejor} visitas en 10 minutos",
                        "detalle": "Muchas entradas en una ventana corta; puede ser un escaneo o un cliente automático.",
                        "fuerte": mejor >= 200})
    # Repetición: una misma ruta domina sobre el total.
    rutas = Counter((f[1] or "/") for f in filas)
    ruta_top, n_top = rutas.most_common(1)[0]
    if n_top >= 20 and n_top / total >= 0.5:
        senales.append({"titulo": f"La misma ruta {n_top} de {total} veces ({round(100 * n_top / total)} %)",
                        "detalle": f"Ruta repetida: {ruta_top}. Un sondeo automático repite siempre la misma dirección.",
                        "fuerte": n_top / total >= 0.8})
    # Ritmo mecánico: intervalos casi idénticos entre visitas seguidas.
    diffs = []
    for a, b in zip(tiempos, tiempos[1:]):
        d = (b - a).total_seconds()
        if 0 < d <= 3600:
            diffs.append(d)
    if len(diffs) >= 20:
        orden = sorted(diffs)
        mediana = orden[len(orden) // 2]
        if mediana > 0:
            cerca = sum(1 for d in diffs if abs(d - mediana) <= max(1.0, mediana * 0.2))
            if cerca / len(diffs) >= 0.7:
                senales.append({"titulo": f"Intervalos casi idénticos cada ~{round(mediana)} segundos",
                                "detalle": f"El {round(100 * cerca / len(diffs))} % de los intervalos repite el mismo ritmo: patrón típico de un programa sondeando.",
                                "fuerte": cerca / len(diffs) >= 0.9})
    # Escaneo: muchas rutas distintas dentro de una misma hora.
    por_hora = {}
    for f in filas:
        if f[0] is not None:
            por_hora.setdefault(f[0].strftime("%Y-%m-%d %H"), set()).add(f[1] or "/")
    if por_hora:
        hora_top, rutas_hora = max(por_hora.items(), key=lambda kv: len(kv[1]))
        if len(rutas_hora) >= 30:
            senales.append({"titulo": f"{len(rutas_hora)} rutas distintas en la hora del {hora_top}",
                            "detalle": "Muchas direcciones diferentes en poco tiempo: patrón típico de escaneo de rutas.",
                            "fuerte": len(rutas_hora) >= 80})
    # Navegadores que cambian seguido desde la misma IP.
    uas = Counter((f[2] or "") for f in filas)
    distintos = sum(1 for ua in uas if ua)
    if distintos >= 5:
        senales.append({"titulo": f"{distintos} navegadores distintos desde esta IP",
                        "detalle": "La misma dirección se presenta con muchos identificadores de navegador diferentes.",
                        "fuerte": distintos >= 15})
    return senales


def _ficha_ip(c, ip):
    """Ficha completa de una IP: baneos, actividad, señales y peso de tráfico."""
    ficha = {"ip": ip, "pais": "", "codigo": "", "org": "", "bandera": "—",
             "resumen": {}, "senales": [], "baneos": [], "bloqueada": False,
             "paths": [], "cuentas": [], "descargas": [], "ultimas": [],
             "por_dia": [], "peso_pct": None, "propia": False}
    try:
        cur = c.cursor()
        info = _enriquecer_ips(c, [ip])
        d = info.get(ip) or {}
        ficha["pais"] = d.get("pais", "")
        ficha["codigo"] = d.get("codigo", "")
        ficha["org"] = d.get("organizacion", "")
        ficha["bandera"] = _bandera(d.get("codigo", ""))
        resumen_q = (
            "SELECT count(*), "
            "count(*) FILTER (WHERE created_at > now() - interval '24 hours'), "
            "count(*) FILTER (WHERE created_at > now() - interval '7 days'), "
            "count(*) FILTER (WHERE created_at > now() - interval '30 days'), "
            "count(DISTINCT COALESCE(path, '')), count(DISTINCT COALESCE(user_agent, '')), "
            "count(DISTINCT cuenta_id), COALESCE(round(avg(duracion_seg)), 0), "
            "min(created_at), max(created_at) FROM visitas WHERE ip = %s")
        filas = _filas_planas(cur, resumen_q, (ip,))
        if filas:
            r = filas[0]
            ficha["resumen"] = {
                "total": r[0] or 0, "d24": r[1] or 0, "d7": r[2] or 0, "d30": r[3] or 0,
                "rutas": r[4] or 0, "navegadores": r[5] or 0, "cuentas": r[6] or 0,
                "duracion_media": _fmt_duracion(r[7]) if r[7] else "0 s",
                "primera": r[8].strftime("%d/%m/%Y %H:%M") if hasattr(r[8], "strftime") else "",
                "ultima": r[9].strftime("%d/%m/%Y %H:%M") if hasattr(r[9], "strftime") else "",
            }
            total_30 = _num(cur, "SELECT count(*) FROM visitas WHERE created_at > now() - interval '30 days'")
            if total_30:
                ficha["peso_pct"] = round(100 * ficha["resumen"]["d30"] / total_30, 1)
        ficha["baneos"] = [
            {"motivo": r[0] or "", "creado": r[1] or "",
             "hasta": "sin vencimiento" if r[2] is None else r[2], "activo": bool(r[3])}
            for r in _filas_planas(
                cur,
                "SELECT COALESCE(motivo, ''), to_char(created_at, 'DD/MM HH24:MI'), "
                "to_char(hasta, 'DD/MM HH24:MI'), activo FROM ip_bloqueadas "
                "WHERE ip = %s ORDER BY created_at DESC LIMIT 20", (ip,))]
        ficha["bloqueada"] = any(b["activo"] for b in ficha["baneos"])
        ficha["paths"] = _filas_planas(
            cur,
            "SELECT COALESCE(NULLIF(path, ''), '/') AS p, count(*) AS n FROM visitas "
            "WHERE ip = %s AND created_at > now() - interval '30 days' "
            "GROUP BY p ORDER BY n DESC LIMIT 10", (ip,))
        ficha["cuentas"] = _filas_planas(
            cur,
            "SELECT cuenta_id, count(*), to_char(max(created_at), 'DD/MM HH24:MI') "
            "FROM visitas WHERE ip = %s AND cuenta_id IS NOT NULL "
            "GROUP BY cuenta_id ORDER BY 2 DESC LIMIT 10", (ip,))
        ficha["descargas"] = _filas_planas(
            cur,
            "SELECT to_char(created_at, 'DD/MM HH24:MI'), COALESCE(tipo, ''), "
            "COALESCE(navegador, '') FROM descargas_apk WHERE ip = %s "
            "ORDER BY created_at DESC LIMIT 10", (ip,))
        ficha["por_dia"] = [
            (r[0].strftime("%d/%m") if hasattr(r[0], "strftime") else str(r[0])[:10], r[1])
            for r in _filas_planas(
                cur,
                "SELECT created_at::date AS d, count(*) FROM visitas "
                "WHERE ip = %s AND created_at > now() - interval '14 days' "
                "GROUP BY d ORDER BY d DESC LIMIT 14", (ip,))]
        ficha["ultimas"] = [
            {"fecha": r[0], "path": r[1] or "/", "fuente_txt": _FUENTE_TEXTO.get(r[2] or "", r[2] or "Directo"),
             "navegador": r[3] or "", "duracion": _fmt_duracion(r[4]) if r[4] is not None else ""}
            for r in _filas_planas(
                cur,
                "SELECT to_char(created_at, 'DD/MM HH24:MI'), COALESCE(NULLIF(path, ''), '/'), "
                "COALESCE(fuente, ''), COALESCE(navegador, ''), duracion_seg "
                "FROM visitas WHERE ip = %s ORDER BY id DESC LIMIT 50", (ip,))]
        series = _filas_planas(
            cur,
            "SELECT created_at, COALESCE(path, ''), COALESCE(user_agent, '') FROM visitas "
            "WHERE ip = %s AND created_at > now() - interval '30 days' "
            "ORDER BY created_at ASC LIMIT 5000", (ip,))
        ficha["senales"] = _senales_ip(series)
        if len(series) >= 5000:
            ficha["senales"].append({"titulo": "Más de 5000 visitas en 30 días",
                                     "detalle": "El análisis de señales usó las primeras 5000 por fecha.",
                                     "fuerte": True})
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
    return ficha


def _visitas(c, filtros):
    datos = {"tarjetas": [], "por_dia": [], "paths": [], "paises": [], "ultimas": [],
             "descargas_dia": [], "descargas_origen": [], "ips": 0, "error": ""}
    try:
        import visitas_db as vis

        try:
            vis.init_db()
        except Exception:
            pass
        cur = c.cursor()
        ips = filtros["ips"]
        excl = " AND NOT (COALESCE(es_propia, FALSE) OR ip = ANY(%(ips)s::text[]))" if ips else \
               " AND NOT COALESCE(es_propia, FALSE)"
        args = {"ips": ips}
        v_hoy = _num(cur, "SELECT count(*) FROM visitas WHERE created_at::date = CURRENT_DATE" + excl, args)
        v_24 = _num(cur, "SELECT count(*) FROM visitas WHERE created_at > now() - interval '24 hours'" + excl, args)
        v_7 = _num(cur, "SELECT count(*) FROM visitas WHERE created_at > now() - interval '7 days'" + excl, args)
        v_30 = _num(cur, "SELECT count(*) FROM visitas WHERE created_at > now() - interval '30 days'" + excl, args)
        v_total = _num(cur, "SELECT count(*) FROM visitas WHERE 1=1" + excl, args)
        v_ips = _num(cur, "SELECT count(DISTINCT ip) FROM visitas WHERE created_at > now() - interval '24 hours'" + excl, args)
        v_media = _num(cur, "SELECT round(avg(duracion_seg)) FROM visitas "
                            "WHERE duracion_seg IS NOT NULL AND duracion_seg > 0 "
                            "AND created_at > now() - interval '30 days'")
        datos["tarjetas"] = [
            {"etiqueta": "Hoy", "valor": v_hoy, "ayuda": "Entradas de hoy, sin contar tus propias visitas."},
            {"etiqueta": "Ultimas 24 h", "valor": v_24, "ayuda": "Entradas en las ultimas 24 horas."},
            {"etiqueta": "7 dias", "valor": v_7, "ayuda": "Entradas en los ultimos 7 dias."},
            {"etiqueta": "30 dias", "valor": v_30, "ayuda": "Entradas en los ultimos 30 dias."},
            {"etiqueta": "Total historico", "valor": v_total, "ayuda": "Todas las entradas registradas."},
            {"etiqueta": "IPs distintas 24 h", "valor": v_ips, "ayuda": "Cuantas direcciones IP diferentes entraron en 24 horas."},
            {"etiqueta": "Duracion media", "valor": _fmt_duracion(v_media) if v_media else "0 s",
             "ayuda": "Tiempo promedio que la pagina estuvo abierta en los ultimos 30 dias."},
            {"etiqueta": "Instalaciones APK", "valor": _num(cur, "SELECT count(*) FROM descargas_apk WHERE COALESCE(tipo, '') <> 'actualizacion'"),
             "ayuda": "Descargas del APK desde el boton de la web: instalaciones nuevas."},
            {"etiqueta": "Actualizaciones APK", "valor": _num(cur, "SELECT count(*) FROM descargas_apk WHERE tipo = 'actualizacion'"),
             "ayuda": "Veces que la app ya instalada se actualizo sola desde la web."},
        ]
        datos["por_dia"] = [
            (r[0].strftime("%d/%m") if hasattr(r[0], "strftime") else str(r[0])[:10], r[1])
            for r in _filas_planas(cur,
                                   "SELECT created_at::date AS d, count(*) FROM visitas "
                                   "WHERE created_at > now() - interval '14 days' "
                                   "GROUP BY d ORDER BY d DESC LIMIT 14")
        ]
        datos["paths"] = _filas_planas(
            cur,
            "SELECT COALESCE(NULLIF(path, ''), '/') AS p, count(*) c FROM visitas "
            "WHERE created_at > now() - interval '30 days' GROUP BY p ORDER BY c DESC LIMIT 10")
        ultimas = _filas_planas(
            cur,
            "SELECT to_char(created_at, 'DD/MM HH24:MI'), ip, path, COALESCE(pais, ''), "
            "duracion_seg, left(COALESCE(referer, ''), 40), left(COALESCE(user_agent, ''), 45), "
            "es_propia, COALESCE(fuente, ''), COALESCE(navegador, '') "
            "FROM visitas ORDER BY id DESC LIMIT 40")

        todas = [r[0] for r in _filas_planas(
            cur, "SELECT DISTINCT ip FROM visitas WHERE ip <> '' LIMIT 100")]
        info = _enriquecer_ips(c, todas + [r[1] for r in ultimas])
        datos["paises"] = _filas_planas(
            cur,
            "SELECT COALESCE(NULLIF(i.pais, ''), NULLIF(v.pais, ''), '(sin resolver)') AS p, count(*) c "
            "FROM visitas v LEFT JOIN ip_info i ON i.ip=v.ip "
            "GROUP BY 1 ORDER BY c DESC LIMIT 8")
        datos["ultimas"] = []
        for f in ultimas:
            d = info.get(f[1]) or {}
            datos["ultimas"].append({
                "fecha": f[0],
                "ip": f[1],
                "path": f[2],
                "pais": f[3] or d.get("pais", ""),
                "duracion": _fmt_duracion(f[4]) if f[4] is not None else "",
                "duracion_pct": round(min(100.0, int(f[4] or 0) / 36.0), 1),
                "referer": f[5],
                "ua": f[6],
                "propia": bool(f[7]) or (f[1] in ips),
                "org": d.get("organizacion", ""),
                "codigo": d.get("codigo", ""),
                "bandera": _bandera(d.get("codigo", "")),
                "fuente": f[8],
                "fuente_txt": _FUENTE_TEXTO.get(f[8], f[8] or "Directo"),
                "navegador": f[9],
            })
        datos["descargas_dia"] = [
            (r[0].strftime("%d/%m") if hasattr(r[0], "strftime") else str(r[0])[:10], r[1])
            for r in _filas_planas(
                cur,
                "SELECT created_at::date AS d, count(*) FROM descargas_apk "
                "WHERE created_at > now() - interval '14 days' "
                "GROUP BY d ORDER BY d DESC LIMIT 14")
        ]
        datos["descargas_origen"] = [
            (_FUENTE_TEXTO.get(f[0], f[0] or "(sin dato)"), f[1])
            for f in _filas_planas(
                cur,
                "SELECT COALESCE(fuente, ''), count(*) FROM descargas_apk "
                "WHERE created_at > now() - interval '30 days' "
                "GROUP BY 1 ORDER BY 2 DESC LIMIT 10")
        ]
        datos["ips"] = len(ips)
        cur.close()
    except Exception as e:
        datos["error"] = str(e)[:160]
    return datos


def _navegadores(c, dias=90, limite=100):
    """Recorrido por navegador o por cuenta, con IP y pais de la ultima vez."""
    datos = []
    try:
        cur = c.cursor()
        filas = _filas_planas(
            cur,
            "SELECT clave, sum(visitas)::int, sum(acciones)::int, count(DISTINCT ip)::int, "
            "min(primera), max(ultima), max(email), "
            "(array_agg(ip ORDER BY ultima DESC))[1], "
            "(array_agg(fuente ORDER BY ultima DESC))[1] "
            "FROM ( "
            "  SELECT COALESCE(NULLIF(navegador, ''), '') AS clave, 1 AS visitas, 0 AS acciones, "
            "         ip, created_at AS primera, created_at AS ultima, '' AS email, "
            "         COALESCE(fuente, '') AS fuente "
            "  FROM visitas WHERE COALESCE(navegador, '') <> '' "
            "    AND left(ip, 4) <> '127.' AND ip <> '::1' "
            "    AND created_at > now() - (%(d)s || ' days')::interval "
            "  UNION ALL "
            "  SELECT COALESCE(NULLIF(navegador, ''), 'cta:' || email) AS clave, 0, 1, "
            "         ip, created_at, created_at, email, COALESCE(fuente, '') "
            "  FROM acciones_cuenta "
            "  WHERE created_at > now() - (%(d)s || ' days')::interval "
            "    AND (COALESCE(navegador, '') <> '' OR COALESCE(email, '') <> '') "
            ") t WHERE clave <> '' GROUP BY clave ORDER BY max(ultima) DESC LIMIT %(lim)s",
            {"d": str(int(dias)), "lim": int(limite)},
        )
        info = _enriquecer_ips(c, [r[7] for r in filas if r[7]])
        for r in filas:
            d = info.get(r[7]) or {}
            clave = r[0] or ""
            datos.append({
                "clave": clave,
                "es_cuenta": clave.startswith("cta:"),
                "visitas": int(r[1] or 0),
                "acciones": int(r[2] or 0),
                "ips": int(r[3] or 0),
                "primera": r[4].strftime("%d/%m %H:%M") if hasattr(r[4], "strftime") else "",
                "ultima": r[5].strftime("%d/%m %H:%M") if hasattr(r[5], "strftime") else "",
                "cuenta": r[6] or "",
                "ip": r[7] or "",
                "fuente": r[8] or "",
                "fuente_txt": _FUENTE_TEXTO.get(r[8] or "", r[8] or "Directo"),
                "origen": " · ".join(x for x in (d.get("pais"), d.get("organizacion")) if x),
            })
    except Exception:
        c.rollback()
    return datos


# Índices de proyección de uso (Render y Neon): 100 % = llegar justo al fin
# del ciclo; más de 100 % = quedarse corto antes. Se calculan con el consumo
# acumulado del ciclo y el ritmo desde su inicio, con caché de 1 hora. Sin
# claves cargadas se muestra «no configurado» y el panel sigue funcionando.
_INDICES_CACHE = {"ts": 0.0, "datos": None}
_INDICES_TTL = 3600


def _sumar_mes(dt):
    mes = dt.month + 1
    anio = dt.year + (1 if mes > 12 else 0)
    mes = 1 if mes > 12 else mes
    for dia in (dt.day, 30, 29, 28):
        try:
            return dt.replace(year=anio, month=mes, day=dia)
        except ValueError:
            continue
    return dt.replace(year=anio, month=mes, day=28)


def _proyeccion(usado, limite, inicio, fin, ahora):
    if not limite or limite <= 0 or inicio is None or fin is None or fin <= inicio:
        return None
    transcurrido = max((ahora - inicio).total_seconds(), 1.0)
    ritmo_dia = usado / (transcurrido / 86400) if usado and usado > 0 else 0.0
    proyectado = ritmo_dia * ((fin - inicio).total_seconds() / 86400)
    indice = 100 * proyectado / limite
    if usado and usado >= limite:
        agota = ahora
    elif ritmo_dia > 0:
        agota = ahora + timedelta(days=(limite - usado) / ritmo_dia)
    else:
        agota = None
    semaforo = "rojo" if indice >= 100 else "amarillo" if indice >= 80 else "verde"
    return {"indice": indice, "proyectado": proyectado, "agota": agota,
            "semaforo": semaforo, "provisional": transcurrido < 7 * 86400}


def _fmt_num(x, dec=1):
    texto = f"{x:,.{dec}f}"
    return texto.replace(",", "\u00b7").replace(".", ",").replace("\u00b7", ".")


def _http_json(url, clave):
    try:
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {clave}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8", "replace")), ""
    except Exception as e:
        return None, str(e)[:120]


def _armar_indice(nombre, metricas, extra=""):
    """metricas: lista de (etiqueta, usado, limite, unidad, proyeccion|None)."""
    con_limite = [m for m in metricas if m[4]]
    if not con_limite:
        detalle = " · ".join(m[0] for m in metricas)
        return {"nombre": nombre, "valor": "—", "semaforo": "gris", "detalle": detalle,
                "extra": extra, "titulo": detalle, "provisional": False}
    peor = max(con_limite, key=lambda m: m[4]["indice"])
    partes = []
    for m in metricas:
        if m[4]:
            partes.append(
                f"{m[0]}: {_fmt_num(m[1])} de {_fmt_num(m[2])} {m[3]}"
                f" · proyección {_fmt_num(m[4]['proyectado'])} {m[3]}"
                f" ({_fmt_num(m[4]['indice'], 0)} %)")
        else:
            partes.append(f"{m[0]}: {_fmt_num(m[1])} {m[3]} (sin límite cargado)")
    detalle = " · ".join(partes)
    if extra:
        detalle = f"{detalle} · {extra}"
    agota = peor[4]["agota"]
    fecha = f" Agotamiento estimado: {agota.strftime('%d/%m')}." if agota else ""
    return {"nombre": nombre, "valor": f"{round(peor[4]['indice'])} %",
            "semaforo": peor[4]["semaforo"], "detalle": detalle + fecha,
            "extra": "", "titulo": detalle + fecha,
            "provisional": bool(peor[4]["provisional"])}


def _indice_neon(ahora):
    clave = (os.environ.get("NEON_API_KEY") or "").strip()
    pid = (os.environ.get("NEON_PROJECT_ID") or "").strip()
    if not clave or not pid:
        return {"nombre": "Neon", "valor": "—", "semaforo": "gris",
                "detalle": "No configurado: faltan NEON_API_KEY y/o NEON_PROJECT_ID.",
                "extra": "", "titulo": "Índice de Neon sin configurar", "provisional": False}
    base = f"https://console.neon.tech/api/v2/projects/{pid}"
    datos, err = _http_json(base, clave)
    if not datos:
        return {"nombre": "Neon", "valor": "—", "semaforo": "gris",
                "detalle": f"Sin respuesta de Neon: {err}", "extra": "",
                "titulo": "Error al consultar Neon", "provisional": False}
    inicio = None
    crudo = datos.get("consumption_period_start")
    if crudo:
        try:
            inicio = datetime.fromisoformat(str(crudo).replace("Z", "+00:00"))
        except ValueError:
            inicio = None
    if inicio is None:
        inicio = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fin = _sumar_mes(inicio)
    cu_h = (datos.get("compute_time_seconds") or 0) / 3600
    transf_gb = (datos.get("data_transfer_bytes") or 0) / 1e9
    metricas = [
        ("Cómputo", cu_h, 100.0, "CU-h", _proyeccion(cu_h, 100.0, inicio, fin, ahora)),
        ("Transferencia", transf_gb, 5.0, "GB", _proyeccion(transf_gb, 5.0, inicio, fin, ahora)),
    ]
    extra = ""
    ramas, err2 = _http_json(f"{base}/branches", clave)
    if ramas:
        lista = ramas.get("branches") if isinstance(ramas, dict) else ramas
        if isinstance(lista, list):
            total_gb = sum((r.get("logical_size") or 0) for r in lista if isinstance(r, dict)) / 1e9
            extra = f"Almacenamiento actual {_fmt_num(total_gb)} de 1 GB"
    return _armar_indice("Neon", metricas, extra)


def _indice_render(ahora):
    clave = (os.environ.get("RENDER_API_KEY") or "").strip()
    servicio = (os.environ.get("RENDER_SERVICE_ID") or "").strip()
    if not clave or not servicio:
        return {"nombre": "Render", "valor": "—", "semaforo": "gris",
                "detalle": "No configurado: faltan RENDER_API_KEY y/o RENDER_SERVICE_ID.",
                "extra": "", "titulo": "Índice de Render sin configurar", "provisional": False}
    inicio = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fin = _sumar_mes(inicio)
    qs = urllib.parse.urlencode({
        "resource": servicio,
        "startTime": inicio.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "endTime": ahora.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "resolutionSeconds": 3600,
    })
    datos, err = _http_json(f"https://api.render.com/v1/metrics/bandwidth?{qs}", clave)
    if datos is None:
        return {"nombre": "Render", "valor": "—", "semaforo": "gris",
                "detalle": f"Sin respuesta de Render: {err}", "extra": "",
                "titulo": "Error al consultar Render", "provisional": False}
    total_gb = 0.0
    for serie in datos or []:
        if not isinstance(serie, dict):
            continue
        unidad = str(serie.get("unit") or "").strip().lower()
        factor = 1 / 1e9 if unidad in ("b", "bytes", "byte") else 1.0
        for punto in serie.get("values") or []:
            if isinstance(punto, dict) and isinstance(punto.get("value"), (int, float)):
                total_gb += punto["value"] * factor
    limite_txt = (os.environ.get("RENDER_BW_LIMITE_GB") or "").strip()
    try:
        limite = float(limite_txt) if limite_txt else None
    except ValueError:
        limite = None
    proy = _proyeccion(total_gb, limite, inicio, fin, ahora) if limite else None
    if proy:
        return _armar_indice("Render", [("Ancho de banda", total_gb, limite, "GB", proy)])
    detalle = (f"Ancho de banda: {_fmt_num(total_gb)} GB usados en el ciclo")
    if total_gb > 0:
        factor_dias = (fin - inicio).total_seconds() / max((ahora - inicio).total_seconds(), 1.0)
        detalle += f" · proyección {_fmt_num(total_gb * factor_dias)} GB"
    detalle += ". Falta RENDER_BW_LIMITE_GB con el monto incluido de tu Billing."
    return {"nombre": "Render", "valor": "—", "semaforo": "gris", "detalle": detalle,
            "extra": "Con un solo servicio gratuito, las 750 horas de instancia no se agotan por sesiones.",
            "titulo": detalle, "provisional": True}


def _indices_plataformas():
    ahora_ts = time.time()
    if _INDICES_CACHE["datos"] is not None and ahora_ts - _INDICES_CACHE["ts"] < _INDICES_TTL:
        return _INDICES_CACHE["datos"]
    ahora = datetime.now(timezone.utc)
    try:
        datos = [_indice_neon(ahora), _indice_render(ahora)]
    except Exception as e:
        datos = [{"nombre": "Plataformas", "valor": "—", "semaforo": "gris",
                  "detalle": f"No se pudo calcular la proyección: {str(e)[:120]}",
                  "extra": "", "titulo": "Error en la proyección", "provisional": False}]
    _INDICES_CACHE["ts"] = ahora_ts
    _INDICES_CACHE["datos"] = datos
    return datos


# ---------- Sesiones por persona: todo lo que hizo alguien, junto ----------
# Una sesión es la actividad seguida de una misma cuenta. Se corta cuando la
# persona deja de usar la app más de _SESION_CORTE; así el recorrido queda
# agrupado y no en renglones sueltos como en la tabla de Actividad.
_SESION_CORTE = timedelta(minutes=30)
_SESIONES_MAX = 40
_SESION_SLOT = 84       # ancho reservado a cada evento en el SVG
_SESION_PAUSA = 62      # ancho reservado a un hueco de inactividad
_SESION_MARGEN = 46
_SESION_EJE = 84       # altura del eje central
_SESION_ALTO = 168

# tipo -> (emoji, etiqueta corta, ayuda para el tooltip)
_EMOJI_SESION = {
    "ingreso": ("🔑", "Ingreso", "Entró con su cuenta."),
    "salida": ("🚪", "Salida", "Cerró la sesión."),
    "cuenta": ("👤", "Su cuenta", "Tocó sus datos de cuenta."),
    "clave": ("🔐", "Clave", "Recuperó o cambió su clave o su correo."),
    "importar": ("📥", "Importó", "Cargó perfiles a su cuenta."),
    "exportar": ("📤", "Exportó", "Bajó una copia de sus datos."),
    "borrar": ("🗑️", "Borró", "Eliminó datos de su cuenta."),
    "perfil": ("🧬", "Perfiles", "Creó perfiles de Diseño Humano."),
    "editar": ("✏️", "Editó", "Actualizó perfiles que ya tenía."),
    "buscar": ("🔎", "Buscó", "Miró personas, fichas o candidatos en Buscar."),
    "voto": ("❤️", "Votó", "Votó o deshizo un voto entre dos personas."),
    "bloqueo": ("🚫", "Bloqueó", "Bloqueó a otra cuenta."),
    "reporte": ("⚠️", "Reportó", "Reportó a otra cuenta."),
    "chat": ("💬", "Chat", "Escribió o leyó mensajes entre cuentas o en el foro."),
    "ia": ("🤖", "IA", "Consultó a la inteligencia artificial."),
    "informe": ("📄", "Informe", "Generó un informe o un PDF."),
    "imagen": ("🖼️", "Imagen", "Exportó una imagen o un gráfico."),
    "foto": ("📷", "Foto", "Puso o cambió una foto de perfil."),
    "nube": ("☁️", "Nube", "Guardó o miró perfiles en la nube."),
    "contacto": ("✉️", "Contacto", "Mandó un mensaje de contacto."),
    "foro": ("🗣️", "Foro", "Publicó o comentó en el foro."),
    "visita": ("🌐", "Página", "Abrió una página del sitio."),
    "uso": ("⚙️", "Usó", "Hizo un pedido general a la app."),
}


def _clasificar_evento(origen, ruta):
    """Tipo, emoji y etiqueta corta de un evento del historial."""
    if origen in ("visita", "importacion", "cuenta", "login", "perfil", "editar",
                  "mensaje", "voto", "bloqueo", "reporte"):
        return {"visita": "visita", "importacion": "importar", "cuenta": "cuenta",
                "login": "ingreso", "perfil": "perfil", "editar": "editar",
                "mensaje": "chat", "voto": "voto", "bloqueo": "bloqueo",
                "reporte": "reporte"}[origen]
    r = (ruta or "").lower()
    if "/cuenta/login" in r:
        return "ingreso"
    if "/cuenta/logout" in r:
        return "salida"
    if "/cuenta/registro" in r:
        return "cuenta"
    if "/cuenta/recuperar" in r or "codigo" in r or "/cuenta/cambiar_correo" in r:
        return "clave"
    if "/cuenta/importar" in r:
        return "importar"
    if "/cuenta/exportar" in r:
        return "exportar"
    if "/cuenta/borrar" in r:
        return "borrar"
    if "/cuenta/" in r:
        return "cuenta"
    if "/buscar/votar" in r or "/buscar/voto_borrar" in r:
        return "voto"
    if "/buscar/bloquear" in r:
        return "bloqueo"
    if "/buscar/reportar" in r:
        return "reporte"
    if "/buscar/mensajes" in r or "/foro/" in r:
        return "chat"
    if "/buscar/" in r:
        return "buscar"
    if "ia" in r or "pregunta" in r:
        return "ia"
    if "informe" in r or "pdf" in r:
        return "informe"
    if "png" in r or "exportar" in r:
        return "imagen"
    if "foto" in r:
        return "foto"
    if "nube" in r:
        return "nube"
    if "contacto" in r:
        return "contacto"
    if "foro" in r:
        return "foro"
    if "persona" in r:
        return "perfil"
    return "uso"


def _armar_sesion(quien, filas):
    """Convierte las filas seguidas de una persona en una tira SVG."""
    inicio, fin = filas[0]["fecha"], filas[-1]["fecha"]
    items, previa = [], None
    for r in filas:
        if previa is not None:
            hueco = int((r["fecha"] - previa).total_seconds() // 60)
            if hueco >= 10:
                items.append({"pausa": True, "min": hueco})
        tipo = _clasificar_evento(r["origen"], r["ruta"])
        emoji, etiqueta, ayuda = _EMOJI_SESION.get(tipo, _EMOJI_SESION["uso"])
        hora = r["fecha"].strftime("%H:%M")
        partes = [f"{hora} · {emoji} {etiqueta}", ayuda]
        if r["origen"] == "accion":
            partes.append(f"{r['metodo']} {r['ruta']}")
        elif r["origen"] == "visita":
            partes.append(f"Página {r['ruta']}")
            if r["medida"]:
                partes.append(f"estuvo {_fmt_duracion(r['medida'])}")
        elif r["detalle"]:
            partes.append(r["detalle"])
        if r["navegador"]:
            partes.append(f"navegador {r['navegador'][:8]}")
        if r["fuente"]:
            partes.append(f"fuente {_FUENTE_TEXTO.get(r['fuente'], r['fuente'])}")
        items.append({"pausa": False, "tipo": tipo, "emoji": emoji, "etiqueta": etiqueta,
                      "hora": hora, "tooltip": " · ".join(p for p in partes if p)})
        previa = r["fecha"]

    x, marcas, conteo = _SESION_MARGEN, [], {}
    for i, it in enumerate(items):
        if it["pausa"]:
            it["x"] = x + _SESION_PAUSA / 2
            x += _SESION_PAUSA
            marcas.append(it)
            continue
        arriba = i % 2 == 0
        it.update({
            "x": x + _SESION_SLOT / 2,
            "pie": f"{it['hora']} · {it['etiqueta']}",
            "y_emoji": 58 if arriba else 110,
            "y_etiqueta": 72 if arriba else 124,
            "y_palo": 76 if arriba else 92,
        })
        conteo[(it["emoji"], it["etiqueta"], it["tipo"])] = \
            conteo.get((it["emoji"], it["etiqueta"], it["tipo"]), 0) + 1
        marcas.append(it)
        x += _SESION_SLOT

    resumen = [
        {"emoji": emoji, "etiqueta": etiqueta, "n": n,
         "ayuda": f"{n} × {etiqueta}: {_EMOJI_SESION.get(tipo, _EMOJI_SESION['uso'])[2]}"}
        for (emoji, etiqueta, tipo), n in sorted(conteo.items(), key=lambda kv: -kv[1])
    ]
    seg = max(0, int((fin - inicio).total_seconds()))
    return {
        "quien": quien,
        "inicio": inicio,
        "inicio_txt": inicio.strftime("%d/%m %H:%M"),
        "fin_txt": fin.strftime("%H:%M"),
        "duracion_txt": _fmt_duracion(seg) if seg >= 60 else "menos de 1 min",
        "n_eventos": sum(1 for m in marcas if not m["pausa"]),
        "resumen": resumen,
        "marcas": marcas,
        "ancho": int(max(marcas[-1]["x"] + _SESION_SLOT / 2 + _SESION_MARGEN, 320)),
        "alto": _SESION_ALTO,
        "eje_y": _SESION_EJE,
        "aria": f"Sesión de {quien} desde {inicio:%d/%m %H:%M} hasta {fin:%H:%M}",
    }


_LINEA_DIAS = 90
_LINEA_ROW_H = 92
_LINEA_TOP_H = 34


def _texto_evento(r, tipo, emoji, etiqueta, ayuda):
    hora = r["fecha"].strftime("%d/%m %H:%M")
    partes = [f"{hora} · {emoji} {etiqueta}", ayuda]
    if r["origen"] == "accion":
        partes.append(f"{r['metodo']} {r['ruta']}")
    elif r["origen"] == "visita":
        partes.append(f"Página {r['ruta']}")
        if r["medida"]:
            partes.append(f"estuvo {_fmt_duracion(r['medida'])}")
    elif r["detalle"]:
        partes.append(r["detalle"])
    if r["navegador"]:
        partes.append(f"navegador {r['navegador'][:8]}")
    if r["fuente"]:
        partes.append(f"fuente {_FUENTE_TEXTO.get(r['fuente'], r['fuente'])}")
    return " · ".join(p for p in partes if p)


def _linea_usuarios(c):
    """Una fila por cuenta con todo su historial en los ultimos 90 dias.

    Devuelve los eventos con su posicion en dias desde el inicio de la
    ventana: el navegador dibuja el SVG y al hacer zoom las fechas del eje
    (cada 5 dias) quedan coherentes con la escala horizontal.
    """
    hoy = _hoy_uy()
    inicio = hoy - timedelta(days=_LINEA_DIAS - 1)
    desde_dt = datetime(inicio.year, inicio.month, inicio.day, tzinfo=_TZ_UY)
    ahora = datetime.now(_TZ_UY)
    args = {"desde": desde_dt}
    try:
        cuentas = _filas(c.cursor(), "SELECT id, email FROM cuentas ORDER BY email")
        filas = _filas(c.cursor(), """
        SELECT fecha, origen, quien, metodo, ruta, fuente, navegador, detalle, medida FROM (
          SELECT a.created_at AS fecha, 'accion' AS origen,
                 COALESCE(NULLIF(a.email, ''), cu.email) AS quien,
                 a.metodo, a.ruta, COALESCE(a.fuente, '') AS fuente,
                 COALESCE(a.navegador, '') AS navegador, '' AS detalle, NULL::integer AS medida
          FROM acciones_cuenta a LEFT JOIN cuentas cu ON cu.id = a.cuenta_id
          WHERE a.created_at >= %(desde)s
          UNION ALL
          SELECT vi.created_at, 'visita', cu.email, 'GET', COALESCE(NULLIF(vi.path, ''), '/'),
                 COALESCE(vi.fuente, ''), COALESCE(vi.navegador, ''), '', vi.duracion_seg
          FROM visitas vi JOIN cuentas cu ON cu.id = vi.cuenta_id
          WHERE vi.created_at >= %(desde)s
          UNION ALL
          SELECT im.created_at, 'importacion', COALESCE(NULLIF(im.email, ''), cu.email),
                 'POST', '/api/cuenta/importar', '', '',
                 im.total::text || ' perfiles: ' || im.creadas::text || ' nuevos, '
                   || im.actualizadas::text || ' actualizados, ' || im.errores::text || ' errores',
                 NULL::integer
          FROM importaciones im LEFT JOIN cuentas cu ON cu.id = im.cuenta_id
          WHERE im.created_at >= %(desde)s
          UNION ALL
          SELECT c.created_at, 'cuenta', c.email, '', '', '', '', 'Cuenta creada', NULL::integer
          FROM cuentas c WHERE c.created_at >= %(desde)s
          UNION ALL
          SELECT s.creada, 'login', c.email, '', '', '', '', 'Sesión abierta', NULL::integer
          FROM sesiones s JOIN cuentas c ON c.id = s.cuenta_id
          WHERE s.creada >= %(desde)s
          UNION ALL
          SELECT min(p.created_at), 'perfil', c.email, '', '', '', '',
                 count(*)::text || ' perfiles creados este dia', NULL::integer
          FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
          WHERE p.created_at >= %(desde)s
          GROUP BY p.cuenta_id, c.email, date_trunc('day', p.created_at)
          UNION ALL
          SELECT min(p.updated_at), 'editar', c.email, '', '', '', '',
                 count(*)::text || ' perfiles actualizados este dia', NULL::integer
          FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
          WHERE p.updated_at > p.created_at + interval '1 minute' AND p.updated_at >= %(desde)s
          GROUP BY p.cuenta_id, c.email, date_trunc('day', p.updated_at)
          UNION ALL
          SELECT m.created_at, 'mensaje', c.email, '', '', '', '',
                 'Mensaje enviado a otra cuenta', NULL::integer
          FROM buscar_mensajes m JOIN cuentas c ON c.id = m.de_cuenta
          WHERE m.created_at >= %(desde)s
          UNION ALL
          SELECT v.updated_at, 'voto', c.email, '', '', '', '',
                 'Voto emitido a otra persona', NULL::integer
          FROM buscar_votos v JOIN cuentas c ON c.id = v.de_cuenta
          WHERE COALESCE(v.updated_at, now()) >= %(desde)s
          UNION ALL
          SELECT b.created_at, 'bloqueo', c.email, '', '', '', '',
                 'Bloqueo a otra cuenta', NULL::integer
          FROM buscar_bloqueos b JOIN cuentas c ON c.id = b.de_cuenta
          WHERE b.created_at >= %(desde)s
          UNION ALL
          SELECT r.created_at, 'reporte', c.email, '', '', '', '',
                 'Reportó a otra cuenta', NULL::integer
          FROM buscar_reportes r JOIN cuentas c ON c.id = r.de_cuenta
          WHERE r.created_at >= %(desde)s
        ) ev WHERE quien IS NOT NULL AND quien <> '' ORDER BY fecha
        """, args)
        mensajes = _filas(c.cursor(), """
        SELECT m.created_at AS fecha, de.email AS de, a.email AS para, left(COALESCE(m.texto, ''), 300) AS texto
        FROM buscar_mensajes m JOIN cuentas de ON de.id = m.de_cuenta JOIN cuentas a ON a.id = m.a_cuenta
        WHERE m.created_at >= %(desde)s ORDER BY m.created_at
        """, args)
    except Exception:
        c.rollback()
        return {}

    por_usuario = {cu["email"]: [] for cu in cuentas}
    for r in filas:
        if r["quien"] in por_usuario:
            por_usuario[r["quien"]].append(r)

    chat_por_usuario = {cu["email"]: [] for cu in cuentas}
    for m in mensajes:
        for lado, otro in ((m["de"], m["para"]), (m["para"], m["de"])):
            if lado in chat_por_usuario:
                chat_por_usuario[lado].append({
                    "fecha_txt": m["fecha"].strftime("%d/%m %H:%M") if m["fecha"] else "",
                    "yo": lado == m["de"],
                    "contraparte": otro or "",
                    "texto": m["texto"] or "",
                })

    usuarios = []
    for email, eventos in por_usuario.items():
        eventos.sort(key=lambda r: r["fecha"])
        marcadores = []
        for r in eventos:
            tipo = _clasificar_evento(r["origen"], r["ruta"])
            emoji, etiqueta, ayuda = _EMOJI_SESION.get(tipo, _EMOJI_SESION["uso"])
            marcadores.append({
                "offset": round((r["fecha"] - desde_dt).total_seconds() / 86400.0, 3),
                "tipo": tipo, "emoji": emoji, "etiqueta": etiqueta,
                "tooltip": _texto_evento(r, tipo, emoji, etiqueta, ayuda),
            })
        ultima = eventos[-1]["fecha"] if eventos else None
        if ultima is None:
            presencia, estado = "sin actividad registrada", "inactiva"
        else:
            mins = int((ahora - ultima).total_seconds() // 60)
            hora = ultima.strftime("%H:%M")
            if mins <= 15:
                presencia, estado = f"● activo ahora · {hora}", "ahora"
            elif ultima.date() == hoy:
                presencia, estado = f"● última hoy {hora}", "hoy"
            elif mins < 48 * 60:
                presencia, estado = f"● hace {max(1, mins // 60)} h", "hoy"
            else:
                presencia = f"○ hace {(ahora - ultima).days} d · {ultima.strftime('%d/%m')}"
                estado = "inactiva"
        usuarios.append({
            "email": email,
            "presencia": presencia,
            "estado": estado,
            "ultima": ultima,
            "eventos": marcadores,
            "n_eventos": len(marcadores),
            "chat": chat_por_usuario.get(email, [])[-60:],
        })
    usuarios.sort(key=lambda u: (u["ultima"] is not None, u["ultima"] or datetime.min.replace(tzinfo=_TZ_UY)),
                  reverse=True)
    for u in usuarios:
        u.pop("ultima", None)
    return {
        "dias": _LINEA_DIAS,
        "inicio": inicio.isoformat(),
        "hoy_offset": round((ahora - desde_dt).total_seconds() / 86400.0, 3),
        "row_h": _LINEA_ROW_H,
        "top_h": _LINEA_TOP_H,
        "hay_chat": any(u["chat"] for u in usuarios),
        "usuarios": usuarios,
    }


def _sesiones(c, filtros):
    """Agrupa la actividad con cuenta por persona y por hueco de inactividad."""
    cur = c.cursor()
    q = filtros.get("q") or ""
    args = {"d": filtros["dias"], "q": "%" + q + "%"}
    sql = """
    SELECT fecha, origen, quien, metodo, ruta, fuente, navegador, detalle, medida
    FROM (
      SELECT a.created_at AS fecha, 'accion' AS origen,
             COALESCE(NULLIF(a.email, ''), cu.email) AS quien,
             a.metodo, a.ruta, COALESCE(a.fuente, '') AS fuente,
             COALESCE(a.navegador, '') AS navegador, '' AS detalle, NULL::integer AS medida
      FROM acciones_cuenta a LEFT JOIN cuentas cu ON cu.id = a.cuenta_id
      WHERE (a.cuenta_id IS NOT NULL OR COALESCE(a.email, '') <> '')
        AND a.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT vi.created_at, 'visita', cu.email,
             'GET', COALESCE(NULLIF(vi.path, ''), '/'), COALESCE(vi.fuente, ''),
             COALESCE(vi.navegador, ''), '', vi.duracion_seg
      FROM visitas vi JOIN cuentas cu ON cu.id = vi.cuenta_id
      WHERE vi.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT im.created_at, 'importacion', COALESCE(NULLIF(im.email, ''), cu.email),
             'POST', '/api/cuenta/importar', '', '',
             im.total::text || ' perfiles: ' || im.creadas::text || ' nuevos, '
               || im.actualizadas::text || ' actualizados, ' || im.errores::text || ' errores',
             NULL::integer
      FROM importaciones im LEFT JOIN cuentas cu ON cu.id = im.cuenta_id
      WHERE im.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT c.created_at, 'cuenta', c.email, '', '', '', '',
             'Cuenta creada', NULL::integer
      FROM cuentas c WHERE c.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT s.creada, 'login', c.email, '', '', '', '',
             'Sesión abierta', NULL::integer
      FROM sesiones s JOIN cuentas c ON c.id = s.cuenta_id
      WHERE s.creada > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT min(p.created_at), 'perfil', c.email, '', '', '', '',
             count(*)::text || ' perfiles creados', NULL::integer
      FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
      WHERE p.created_at > now() - (%(d)s * interval '1 day')
      GROUP BY p.cuenta_id, c.email, date_trunc('minute', p.created_at)
      UNION ALL
      SELECT min(p.updated_at), 'editar', c.email, '', '', '', '',
             count(*)::text || ' perfiles actualizados', NULL::integer
      FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
      WHERE p.updated_at > p.created_at + interval '1 minute'
        AND p.updated_at > now() - (%(d)s * interval '1 day')
      GROUP BY p.cuenta_id, c.email, date_trunc('minute', p.updated_at)
      UNION ALL
      SELECT m.created_at, 'mensaje', c.email, '', '', '', '',
             'Mensaje enviado a otra cuenta', NULL::integer
      FROM buscar_mensajes m JOIN cuentas c ON c.id = m.de_cuenta
      WHERE m.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT v.updated_at, 'voto', c.email, '', '', '', '',
             'Voto emitido a otra persona', NULL::integer
      FROM buscar_votos v JOIN cuentas c ON c.id = v.de_cuenta
      WHERE v.updated_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT b.created_at, 'bloqueo', c.email, '', '', '', '',
             'Bloqueó a otra cuenta', NULL::integer
      FROM buscar_bloqueos b JOIN cuentas c ON c.id = b.de_cuenta
      WHERE b.created_at > now() - (%(d)s * interval '1 day')
      UNION ALL
      SELECT r.created_at, 'reporte', c.email, '', '', '', '',
             'Reportó a otra cuenta', NULL::integer
      FROM buscar_reportes r JOIN cuentas c ON c.id = r.de_cuenta
      WHERE r.created_at > now() - (%(d)s * interval '1 day')
    ) ev
    WHERE quien IS NOT NULL AND quien <> ''
    ORDER BY fecha
    """
    try:
        filas = _filas(cur, sql, args)
    except Exception:
        c.rollback()
        return []
    por_persona = {}
    for r in filas:
        quien = (r["quien"] or "").strip() or "(sin dato)"
        if q and q.lower() not in quien.lower():
            continue
        por_persona.setdefault(quien, []).append(r)
    sesiones = []
    for quien, eventos in por_persona.items():
        eventos.sort(key=lambda r: r["fecha"])
        grupo = [eventos[0]]
        for ev in eventos[1:]:
            if ev["fecha"] - grupo[-1]["fecha"] > _SESION_CORTE:
                sesiones.append(_armar_sesion(quien, grupo))
                grupo = [ev]
            else:
                grupo.append(ev)
        sesiones.append(_armar_sesion(quien, grupo))
    sesiones.sort(key=lambda s: s["inicio"], reverse=True)
    for s in sesiones:
        s.pop("inicio", None)
    return sesiones[:_SESIONES_MAX]


def crear_blueprint(path, ips_propias, marcar_ip, buscar_init):
    bp = Blueprint("admin", __name__)

    @bp.route(path)
    def panel():
        if os.environ.get("ADMIN_PANEL") != "1":
            return Response("No disponible.", mimetype="text/plain"), 404
        if not _autorizado():
            return redirect(url_for("admin.entrar"))
        try:
            buscar_init()
        except Exception:
            pass

        filtros = _filtros(ips_propias())
        tarjeta_ip = False
        if request.args.get("marcar_ip") == "1":
            ip = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or (request.remote_addr or "")
            tarjeta_ip = bool(marcar_ip(ip))
            return redirect(url_for("admin.panel", tab="visitas"))

        tab = (request.args.get("tab") or "actividad").strip().lower()
        if tab not in ("actividad", "sesiones", "visitas", "navegadores"):
            tab = "actividad"

        ctx = {
            "tab": tab,
            "filtros": filtros,
            "tipos": _TIPOS,
            "rangos": {"7": "7 dias", "30": "30 dias", "90": "90 dias"},
            "tarjeta_ip": tarjeta_ip,
            "clave_configurada": bool(_CLAVE),
            "ip_actual": _ip_cliente(),
        }
        try:
            c = _conn()
        except Exception as e:
            ctx["error"] = str(e)[:200]
            return render_template("admin_panel.html", **ctx)

        try:
            _zona_uruguay(c)
            _asegurar(c)
            cur = c.cursor()
            try:
                import seguimiento as _seg
                ctx["baneos"] = _seg.lista_baneos()
                ctx["importaciones"] = _seg.lista_importaciones()
            except Exception:
                ctx["baneos"] = []
                ctx["importaciones"] = []
            if tab == "visitas":
                ctx["visitas"] = _visitas(c, filtros)
                ip_ficha = (request.args.get("ip") or "").strip()[:80]
                if ip_ficha:
                    ctx["ficha_ip"] = _ficha_ip(c, ip_ficha)
                    ctx["ficha_ip"]["propia"] = ip_ficha in ips_propias()
            elif tab == "sesiones":
                ctx["linea"] = _linea_usuarios(c)
            elif tab == "navegadores":
                ctx["navegadores"] = _navegadores(c, filtros["dias"])
            else:
                personas_visibles = _num(
                    cur, "SELECT count(DISTINCT cuenta_id) FROM perfiles_cuenta WHERE visibilidad='publico'")
                ctx["totales"] = [
                    {"etiqueta": "Cuentas", "valor": _num(cur, "SELECT count(*) FROM cuentas"),
                     "ayuda": "Cuentas registradas, con o sin perfil."},
                    {"etiqueta": "Con perfil", "valor": _num(cur, "SELECT count(DISTINCT cuenta_id) FROM perfiles_cuenta"),
                     "ayuda": "Cuentas que crearon al menos un perfil."},
                    {"etiqueta": "Personas visibles", "valor": personas_visibles,
                     "ayuda": "Cuentas con al menos un perfil publico en Buscar personas."},
                    {"etiqueta": "Perfiles", "valor": _num(cur, "SELECT count(*) FROM perfiles_cuenta"),
                     "ayuda": "Filas de perfil creadas. Una misma persona puede tener varios perfiles."},
                    {"etiqueta": "Sesiones activas", "valor": _num(cur, "SELECT count(*) FROM sesiones WHERE expira > now()"),
                     "ayuda": "Sesiones con cookie vigente en este momento."},
                    {"etiqueta": "Mensajes", "valor": _num(cur, "SELECT count(*) FROM buscar_mensajes"),
                     "ayuda": "Mensajes enviados en el chat."},
                    {"etiqueta": "Sin leer", "valor": _num(cur, "SELECT count(*) FROM buscar_mensajes WHERE leido_at IS NULL"),
                     "ayuda": "Mensajes que el destinatario todavia no abrio. La lista esta debajo."},
                    {"etiqueta": "Votos", "valor": _num(cur, "SELECT count(*) FROM buscar_votos"),
                     "ayuda": "Votos = (me interesa) y X (descartar) emitidos."},
                    {"etiqueta": "Matches", "valor": _num(cur,
                        "SELECT count(*) FROM buscar_votos v WHERE v.valor='=' AND EXISTS "
                        "(SELECT 1 FROM buscar_votos w WHERE w.de_cuenta=v.a_cuenta "
                        "AND w.de_nombre=v.a_nombre AND w.a_nombre=v.de_nombre AND w.valor='=')") // 2,
                     "ayuda": "Pares de nombres que se votaron = mutuamente."},
                    {"etiqueta": "Bloqueos", "valor": _num(cur, "SELECT count(*) FROM buscar_bloqueos"),
                     "ayuda": "Bloqueos vigentes entre cuentas. La lista esta debajo."},
                    {"etiqueta": "Reportes", "valor": _num(cur, "SELECT count(*) FROM buscar_reportes"),
                     "ayuda": "Reportes enviados por usuarios. La lista esta debajo."},
                ]
                ctx["linea"] = _linea_usuarios(c)
                ctx["resumen"] = _resumen(cur, filtros["dias"], filtros)
                ctx["ritmo"] = _ritmo(cur)
                ctx["indices"] = _indices_plataformas()
                ctx["serie"] = _serie(cur, filtros["dias"])
                ctx["sin_leer"] = _sin_leer(c)
                ctx["matches"] = _matches(c)
                ctx["bloqueos"] = _bloqueos(c)
                ctx["reportes"] = _reportes(c)
                eventos, total, error = _eventos(c, filtros)
                ctx["eventos"] = eventos
                ctx["total_eventos"] = total
                ctx["paginas"] = max(1, (total + _POR_PAGINA - 1) // _POR_PAGINA)
                ctx["error"] = error
            cur.close()
        except Exception as e:
            ctx["error"] = str(e)[:200]
        finally:
            try:
                c.close()
            except Exception:
                pass
        return render_template("admin_panel.html", **ctx)

    @bp.route(path + "/entrar", methods=["GET", "POST"])
    def entrar():
        if os.environ.get("ADMIN_PANEL") != "1":
            return Response("No disponible.", mimetype="text/plain"), 404
        if request.args.get("salir") == "1":
            resp = redirect(url_for("admin.entrar"))
            resp.delete_cookie(_COOKIE_PANEL)
            return resp
        ip = _ip_cliente()
        error = ""
        if request.method == "POST":
            clave = (request.form.get("clave") or "").strip()
            if _CLAVE and hmac.compare_digest(clave, _CLAVE):
                _INTENTOS.pop(ip, None)
                resp = redirect(url_for("admin.panel", tab="actividad"))
                resp.set_cookie(_COOKIE_PANEL, _firma(_CLAVE), max_age=8 * 3600,
                                httponly=True, samesite="Strict",
                                secure=bool(request.is_secure or os.environ.get("RENDER")))
                return resp
            if _marcar_fallo(ip):
                try:
                    import seguimiento as _seg
                    _seg.banear(ip, "Intentos fallidos en el panel", _BAN_MINUTOS)
                except Exception:
                    pass
                return render_template(
                    "admin_entrar.html",
                    error="Demasiados intentos. Esta IP quedo bloqueada por 30 minutos.",
                    clave_configurada=bool(_CLAVE)), 403
            error = "Clave incorrecta."
        elif _autorizado() and _CLAVE:
            return redirect(url_for("admin.panel", tab="actividad"))
        return render_template("admin_entrar.html", error=error, clave_configurada=bool(_CLAVE))

    @bp.route(path + "/baneos", methods=["POST"])
    def baneos():
        if os.environ.get("ADMIN_PANEL") != "1":
            return Response("No disponible.", mimetype="text/plain"), 404
        if not _autorizado():
            return redirect(url_for("admin.entrar"))
        accion = (request.form.get("accion") or "").strip()
        ip = (request.form.get("ip") or "").strip()[:80]
        motivo = (request.form.get("motivo") or "").strip()[:200]
        try:
            horas = int(request.form.get("horas") or 24)
        except (TypeError, ValueError):
            horas = 24
        try:
            import seguimiento as _seg
            if accion == "banear" and ip:
                _seg.banear(ip, motivo or "Bloqueo manual desde el panel", horas)
            elif accion == "liberar" and ip:
                _seg.liberar(ip)
        except Exception:
            pass
        desde = (request.form.get("desde") or "").strip()[:80]
        if desde:
            return redirect(url_for("admin.panel", tab="visitas", ip=desde))
        return redirect(url_for("admin.panel", tab="actividad"))

    return bp
