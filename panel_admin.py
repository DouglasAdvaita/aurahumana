"""Panel privado de actividad de RAVE/Alma.

Se registra desde app.py con crear_blueprint(): recibe el path secreto y los
helpers de identidad del proceso principal, para no duplicar logica ni crear
imports circulares.

- Actividad: KPIs explicados, listas de mensajes sin leer, matches, bloqueos y
  reportes, serie diaria y una tabla unica de eventos con filtros y paginacion.
- Visitas: entradas web con pais y compania resueltos por IP, y descargas APK.
"""
import json
import os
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
}

_RANGOS = {"7": 7, "30": 30, "90": 90}

_POR_PAGINA = 50

_TZ_UY = timezone(timedelta(hours=-3))  # Uruguay: UTC-3 todo el año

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
       NULL::integer AS medida
FROM cuentas c
UNION ALL
SELECT p.created_at, 'perfil', c.email, p.nombre, p.visibilidad, NULL
FROM perfiles_cuenta p JOIN cuentas c ON c.id = p.cuenta_id
UNION ALL
SELECT m.created_at, 'mensaje', de.email || ' -> ' || a.email, left(m.texto, 140),
       CASE WHEN m.leido_at IS NULL THEN 'sin leer' ELSE 'leido' END, NULL
FROM buscar_mensajes m
JOIN cuentas de ON de.id = m.de_cuenta
JOIN cuentas a ON a.id = m.a_cuenta
UNION ALL
SELECT COALESCE(v.updated_at, now()), 'voto', de.email || ' -> ' || a.email,
       v.de_nombre || CASE WHEN v.valor = '=' THEN ' = ' ELSE ' X ' END || v.a_nombre,
       v.valor, NULL
FROM buscar_votos v
JOIN cuentas de ON de.id = v.de_cuenta
JOIN cuentas a ON a.id = v.a_cuenta
UNION ALL
SELECT b.created_at, 'bloqueo', de.email || ' -> ' || a.email, 'Bloqueo vigente', 'activo', NULL
FROM buscar_bloqueos b
JOIN cuentas de ON de.id = b.de_cuenta
JOIN cuentas a ON a.id = b.a_cuenta
UNION ALL
SELECT r.created_at, 'reporte', de.email || ' -> ' || a.email,
       left(COALESCE(r.motivo, ''), 140), 'reporte', NULL
FROM buscar_reportes r
JOIN cuentas de ON de.id = r.de_cuenta
JOIN cuentas a ON a.id = r.a_cuenta
UNION ALL
SELECT vi.created_at, 'visita', vi.ip, COALESCE(NULLIF(vi.path, ''), '/'), '', vi.duracion_seg
FROM visitas vi
WHERE left(vi.ip, 4) <> '127.' AND vi.ip <> '::1'
  AND NOT (%(ocultar)s AND (COALESCE(vi.es_propia, FALSE) OR vi.ip = ANY(%(ips)s::text[])))
UNION ALL
SELECT d.created_at, 'descarga', d.ip, COALESCE(d.apk, ''), '', NULL
FROM descargas_apk d
"""

_ETIQUETA_TIPO = {
    "cuenta": "Cuenta", "perfil": "Perfil", "mensaje": "Mensaje", "voto": "Voto",
    "bloqueo": "Bloqueo", "reporte": "Reporte", "visita": "Visita", "descarga": "Descarga",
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
            f"SELECT ev.fecha, ev.tipo, ev.actor, ev.detalle, ev.estado, ev.medida "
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
        r["medida_txt"] = _fmt_duracion(r["medida"]) if r.get("medida") is not None else ""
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


def _visitas(c, filtros):
    datos = {"tarjetas": [], "por_dia": [], "paths": [], "paises": [], "ultimas": [],
             "descargas_dia": [], "ips": 0, "error": ""}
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
            {"etiqueta": "Descargas APK", "valor": vis.descargas_totales(), "ayuda": "Descargas del archivo APK de Alma."},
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
            "es_propia FROM visitas ORDER BY id DESC LIMIT 40")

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
                "referer": f[5],
                "ua": f[6],
                "propia": bool(f[7]),
                "org": d.get("organizacion", ""),
            })
        datos["descargas_dia"] = [
            (r[0].strftime("%d/%m") if hasattr(r[0], "strftime") else str(r[0])[:10], r[1])
            for r in _filas_planas(
                cur,
                "SELECT created_at::date AS d, count(*) FROM descargas_apk "
                "WHERE created_at > now() - interval '14 days' "
                "GROUP BY d ORDER BY d DESC LIMIT 14")
        ]
        datos["ips"] = len(ips)
        cur.close()
    except Exception as e:
        datos["error"] = str(e)[:160]
    return datos


def crear_blueprint(path, ips_propias, marcar_ip, buscar_init):
    bp = Blueprint("admin", __name__)

    @bp.route(path)
    def panel():
        if os.environ.get("ADMIN_PANEL") != "1":
            return Response("No disponible.", mimetype="text/plain"), 404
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
        if tab not in ("actividad", "visitas"):
            tab = "actividad"

        ctx = {
            "tab": tab,
            "filtros": filtros,
            "tipos": _TIPOS,
            "rangos": {"7": "7 dias", "30": "30 dias", "90": "90 dias"},
            "tarjeta_ip": tarjeta_ip,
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
            if tab == "visitas":
                ctx["visitas"] = _visitas(c, filtros)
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
                ctx["ritmo"] = _ritmo(cur)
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

    return bp
