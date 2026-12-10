# Panel secreto admin + tics de lectura reales

## Objetivo
Que el usuario (administrador) pueda ver en un panel web secreto la actividad de la APK Alma (usuarios, matches, mensajes, bloqueos, reportes) y que los tics de lectura del chat sean reales (doble check azul solo cuando el otro usuario leyó el mensaje).

## Problema
Hoy no hay panel admin (solo Neon crudo) y los tics azules del chat están hardcodeados en la app sin backend real: todos los mensajes propios muestran ✓✓ azul aunque el destinatario nunca los haya abierto.

## Pedido textual
> 1.
> y los tics azules no son reales

## Alcance
- Incluye: migración `leido_at` en `buscar_mensajes`, marcado de leído al abrir el chat, campo `leido` por mensaje en la API, tics reales en la APK (✓ gris = enviado, ✓✓ azul = leído), ruta web secreta larga `/admin/alma-.../panel` con dashboard HTML inline (totales, actividad reciente, últimas cuentas/mensajes/reportes/bloqueos), compilación e instalación de la APK en el celular, push de RAVE para despliegue en Render.
- No incluye: notificaciones push de mensajes, editar/borrar mensajes, fotos en el chat, protección con login en el panel (solo URL secreta, como eligió el usuario).

## Restricciones
- RAVE: `app.py` local en `C:\Mis Documentos\_superacion\Codex\DisenioHumano - para prueba OpenCode`; despliegue por push a `origin` (GitHub `DouglasAdvaita/aurahumana`) → Render.
- Alma: APK Kotlin en `C:\Users\jorge\AndroidStudioProjects\Alma`; `ChatScreen.kt` muestra hoy ✓✓ hardcodeado en `m.mio`.
- Panel sin login, solo URL larga secreta; cabecera `X-Robots-Tag: noindex`.

## Tareas
- [x] T1 — Backend: columna `leido_at` en `buscar_mensajes` (schema + `ALTER TABLE ... IF NOT EXISTS`) · criterio: existe en Neon tras el primer llamado.
- [x] T2 — Backend: `GET /api/buscar/mensajes` marca como leídos los mensajes dirigidos a mí y devuelve `leido` por mensaje · criterio: al abrir el chat, el otro usuario recibe `leido:true`.
- [x] T3 — Alma: `Mensaje.leido`, parseo y tics reales (✓ gris vs ✓✓ azul) · criterio: sin leer = 1 check, leído = 2 azules.
- [x] T4 — Ruta secreta `/admin/dh-9f3a7c1e5b2d4f6a8c0e/panel` con dashboard · criterio: abre en navegador con totales y tablas recientes.
- [ ] T5 — Compilar APK, instalar en el celular y push de RAVE · criterio: `assembleDebug` OK, `adb install Success`, push hecho.
- [ ] T6 — Verificación funcional: prueba de lectura con dos cuentas · criterio: evidencia observada.

## Evidencia
- `python -c "ast.parse(app.py)"` → app.py OK.
- Panel local con el cliente de pruebas: `GET /admin/.../panel` → status 200, 5438 bytes, cabecera noindex, totales [4 cuentas, 4 con perfiles, 492 perfiles públicos, 11 sesiones, 1 match, 13 mensajes, 1 mensaje 24 h, 13 sin leer, 35 votos, 1 bloqueo, 0 reportes].
- Neon: `SELECT count(*), count(leido_at) FROM buscar_mensajes` → (13, 0); `UPDATE ... SET leido_at=now() WHERE a_cuenta=0 AND de_cuenta=0` → 0 filas sin error (columna operativa).
- `gradlew assembleDebug` → BUILD SUCCESSFUL in 3m 8s.
- `adb install -r app-debug.apk` → Success.
- Ampliación 10/12/2026: `python -m py_compile panel_admin.py app.py` → sin errores; `_indices_plataformas()` sin claves → Neon y Render «no configurado» sin romper; Jinja de `templates/admin_panel.html` → parsea OK; simulación Neon (50 CU-h y 2,5 GB al día 16 de 31) → 103 % rojo, agotamiento 31/12; simulación Render (2 GB de 5 GB al día 16) → 83 % amarillo; `git diff` de sondeos → Alma 30 s con pausa en segundo plano, Buscar chat 60 s, posteos con pausa en segundo plano.
- Ficha de IP 10/12/2026: `py_compile` y Jinja OK; simulación de 100 visitas cada 30 s a la misma ruta → señales «misma ruta 100 %» e «intervalos casi idénticos cada ~30 segundos»; la ráfaga de 21 visitas en 10 minutos dejó de marcarse tras subir el umbral a 40.

## Progreso
- 08/11/2026: T1–T4 hechos y probados; APK compilada e instalada. Falta el push de RAVE (hay cambios propios sin commitear en app.py, así que se decidió no empujar a ciegas) y la prueba con dos cuentas.
- 08/11/2026: corregido el envío de comentarios (asunto y cuerpo ahora van dentro del `mailto`) y el resaltado del botón inferior (sincronizado con la hoja y visible en violeta).
- 10/12/2026: ampliación hecha y probada con simulaciones (T7 y T8); falta que el usuario cree y cargue las claves de solo lectura (T9) y el push de publicación.

## Próximo paso
Decidir si se hace push de RAVE para publicar el panel en Render, y probar la lectura con dos cuentas.

---

# Ampliación: proyección de uso de Render y Neon + sondeos menos exigentes (10/12/2026)

## Objetivo
Que el panel muestre dos índices de proyección (Render y Neon) donde 100 % significa llegar justo al fin del ciclo y más de 100 % quedarse corto antes, con semáforo y fecha estimada de agotamiento; y que los sondeos del navegador no mantengan despiertos a Render y Neon con pestañas en segundo plano.

## Pedido textual
> hay forma de que el dashboard pueda ir indicando el uso de render y neon para saber si proyectivamente estaría cerca del limite de uso? no un simple porcentaje sino una proyeccion de uso que indique si me quedaré corto. En todo caso un par de indices (neon y render) que indique 100% si llegaria justo al fin del ciclo y ese sea el momento de cambiar algo (reducir prestaciones o datos) tanto para render como para neon.
> pero si varios usuarios dejan la sesion abierta no puede pasarse de las 750 hrs? a eso me refiero. lo mimo con neon. En que momento o como puedo darme cuenta de que tengo que hacer ajustes o limitar algo antes de que se corte el servicio y usuarios queden fuera?
> b)

## Alcance
- Incluye: índices proyectados Neon (cómputo 100 CU-h y transferencia 5 GB) y Render (ancho de banda) con semáforo verde/amarillo/rojo y fecha de agotamiento; pausa de sondeos en segundo plano: Alma 7 s → 30 s con guarda de visibilidad, Buscar chat 30 s → 60 s (ya pausaba en segundo plano), panel de posteos pausa en segundo plano.
- No incluye: apagar sondeos con pestaña visible, tocar el sondeo local de 3 s del prompt de informe (no usa red), claves reales de las plataformas (las crea el usuario).

## Tareas
- [x] T7 — Índices en `panel_admin.py` (APIs oficiales de Neon y Render, caché de 1 h, degradación sin claves) · criterio: `py_compile` OK y el bloque se ve en el panel; sin claves muestra «no configurado» sin romper la página.
- [x] T8 — Sondeos: Alma, Buscar y panel de posteos · criterio: `git diff` muestra pausas e intervalos nuevos.
- [ ] T9 — Pendiente del usuario: crear claves de solo lectura y cargarlas (`NEON_API_KEY`, `NEON_PROJECT_ID`, `RENDER_API_KEY`, `RENDER_BW_LIMITE_GB` con el monto de su Billing) en Render y en el `.env` local · criterio: el panel muestra índices reales en vez de «no configurado».
- [x] T10 — Ficha de IP en la pestaña de visitas: baneos con estado e historial, actividad completa (resumen, serie, rutas, cuentas, descargas y últimas 50 visitas) y señales de patrón sospechoso o reiterativo (ráfaga, repetición de ruta, ritmo mecánico, escaneo de rutas, navegadores cambiantes), accesible desde el listado de visitas y desde las IPs bloqueadas · criterio: `py_compile` y Jinja OK; simulación repetitiva dispara repetición y ritmo.
- [x] T11 — Peso estimado de tráfico por IP como participación en las visitas de 30 días, aclarando que es cota baja porque los sondeos no se registran como visitas y que el tráfico real se lee de la API de Neon en los índices · criterio: texto visible en la ficha.

## Próximo paso
El usuario crea las claves de solo lectura en Neon y Render y las carga; después, push para publicar en Render.
