/*
 * Captura de Persona 1 a PNG.
 *
 * Se carga después de app_main.js y reutiliza sus funciones globales de
 * render. Carga cada persona por el mismo evento del selector, captura el SVG
 * vivo tal como se ve y lo convierte a PNG en el navegador.
 */
(function () {
    'use strict';

    var modal = document.getElementById('modal-export-svg');
    var btnAbrir = document.getElementById('btn-export-svg');
    if (!modal || !btnAbrir) return;

    var lista = document.getElementById('modal-export-lista');
    var contador = document.getElementById('modal-export-contador');
    var estado = document.getElementById('modal-export-estado');
    var rutaEl = document.getElementById('modal-export-ruta');
    var btnTodos = document.getElementById('modal-export-todos');
    var btnNinguno = document.getElementById('modal-export-ninguno');
    var btnCancelar = document.getElementById('modal-export-cancelar');
    var btnGuardar = document.getElementById('modal-export-guardar');
    var btnDatos = document.getElementById('modal-export-datos');

    var rutaBase = '';
    var exportando = false;

    function selectorP1() {
        return document.getElementById('selector-persona-a');
    }

    function personasDisponibles() {
        var sel = selectorP1();
        if (!sel) return [];
        return Array.prototype.slice.call(sel.options)
            .map(function (o) { return String(o.value || '').trim(); })
            .filter(function (v) { return !!v; });
    }

    function rutaMostrada() {
        return rutaBase || 'calculando…';
    }

    function pintarRuta() {
        if (rutaEl) rutaEl.textContent = rutaMostrada();
    }

    function actualizarContador() {
        if (!contador) return;
        var marcadas = lista ? lista.querySelectorAll('input[type="checkbox"]:checked').length : 0;
        var total = lista ? lista.querySelectorAll('input[type="checkbox"]').length : 0;
        contador.textContent = marcadas + ' de ' + total + ' seleccionadas';
    }

    function cargarRuta() {
        return fetch('/api/exportar_png', { cache: 'no-store' })
            .then(function (r) { return r.json(); })
            .then(function (j) {
                if (j && j.carpeta) rutaBase = j.carpeta;
                pintarRuta();
            })
            .catch(function () {
                if (rutaEl) rutaEl.textContent = 'No se pudo obtener la ruta del servidor';
            });
    }

    function llenarLista() {
        if (!lista) return;
        lista.innerHTML = '';
        var personas = personasDisponibles();
        var actual = (selectorP1() && selectorP1().value) || '';
        personas.forEach(function (nombre) {
            var label = document.createElement('label');
            var cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.value = nombre;
            cb.checked = (nombre === actual);
            cb.addEventListener('change', actualizarContador);
            label.appendChild(cb);
            label.appendChild(document.createTextNode(nombre));
            lista.appendChild(label);
        });
        actualizarContador();
    }

    function abrir() {
        if (exportando) return;
        if (!personasDisponibles().length) {
            alert('No hay personas cargadas en el selector de Persona 1.');
            return;
        }
        estado.textContent = '';
        llenarLista();
        pintarRuta();
        modal.style.display = 'flex';
        cargarRuta();
    }

    function cerrar() {
        if (exportando) return;
        modal.style.display = 'none';
    }

    function marcarTodos(valor) {
        if (!lista) return;
        lista.querySelectorAll('input[type="checkbox"]').forEach(function (cb) { cb.checked = valor; });
        actualizarContador();
    }

    // Copia los estilos calculados al SVG clonado para que la imagen se vea
    // exactamente como en pantalla, sin depender de hojas de estilo externas.
    var ESTILOS_SVG = [
        'fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-width', 'stroke-opacity',
        'stroke-dasharray', 'stroke-dashoffset', 'stroke-linecap', 'stroke-linejoin',
        'stroke-miterlimit', 'opacity', 'visibility', 'display', 'font-family', 'font-size',
        'font-weight', 'font-style', 'text-anchor', 'dominant-baseline', 'alignment-baseline',
        'color', 'stop-color', 'stop-opacity', 'clip-path', 'clip-rule', 'shape-rendering',
        'paint-order', 'vector-effect', 'letter-spacing', 'filter'
    ];

    function aplanarEstilos(original, clone) {
        var origen = original.querySelectorAll('*');
        var destino = clone.querySelectorAll('*');
        var n = Math.min(origen.length, destino.length);
        for (var i = 0; i < n; i++) {
            var cs = window.getComputedStyle(origen[i]);
            var partes = [];
            // Conserva lo que el gráfico lleva escrito en línea (brillo dorado
            // S/NS, márgenes, etc.): al reescribir el atributo style se perdería.
            var enLinea = (destino[i].getAttribute('style') || '').trim();
            if (enLinea) partes.push(enLinea.replace(/;\s*$/, ''));
            for (var j = 0; j < ESTILOS_SVG.length; j++) {
                var prop = ESTILOS_SVG[j];
                var valor = cs.getPropertyValue(prop);
                if (!valor) continue;
                if (prop === 'filter' && valor === 'none') continue;
                partes.push(prop + ':' + valor);
            }
            destino[i].setAttribute('style', partes.join(';'));
        }
        clone.querySelectorAll('style').forEach(function (el) { el.remove(); });
    }

    // La foto pública se sirve por HTTP; al cargar el SVG como imagen, el
    // navegador bloquea recursos externos. La convertimos a data: URL.
    async function inlinearFoto(clone) {
        var imgs = Array.prototype.slice.call(clone.querySelectorAll('image'));
        for (var i = 0; i < imgs.length; i++) {
            var img = imgs[i];
            var href = img.getAttribute('href') || img.getAttribute('xlink:href') || '';
            if (!href || /^(data:|blob:)/i.test(href)) continue;
            if (!/^(https?:\/\/|\/)/i.test(href)) continue;
            try {
                var r = await fetch(href, { cache: 'no-store' });
                if (!r.ok) continue;
                var blob = await r.blob();
                var dataUrl = await new Promise(function (resolve, reject) {
                    var fr = new FileReader();
                    fr.onload = function () { resolve(fr.result); };
                    fr.onerror = reject;
                    fr.readAsDataURL(blob);
                });
                img.setAttribute('href', dataUrl);
                img.setAttribute('xlink:href', dataUrl);
            } catch (e) {}
        }
    }

    async function serializarParaCaptura(svg) {
        var clone = svg.cloneNode(true);
        await inlinearFoto(clone);
        aplanarEstilos(svg, clone);
        clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
        if (!clone.getAttribute('xmlns:xlink')) {
            clone.setAttribute('xmlns:xlink', 'http://www.w3.org/1999/xlink');
        }
        var vb = (clone.getAttribute('viewBox') || '').trim().split(/[\s,]+/);
        if (vb.length === 4) {
            clone.setAttribute('width', vb[2]);
            clone.setAttribute('height', vb[3]);
        }
        return new XMLSerializer().serializeToString(clone);
    }

    async function capturarPng(svg) {
        var texto = await serializarParaCaptura(svg);
        // La política de seguridad de la app permite data: pero no blob:.
        var url = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(texto);
        var img = new Image();
        img.decoding = 'sync';
        await new Promise(function (resolve, reject) {
            img.onload = resolve;
            img.onerror = function () { reject(new Error('No se pudo renderizar el gráfico')); };
            img.src = url;
        });
        var rect = svg.getBoundingClientRect();
        var w = Math.max(1, Math.round(rect.width || svg.clientWidth || 380));
        var h = Math.max(1, Math.round(rect.height || svg.clientHeight || 774));

        // Encabezado: nombre, tipo, autoridad, perfil y filtro, tal como se ve
        // encima del gráfico en la tarjeta de Persona 1.
        var titulo = document.getElementById('titulo-grafico-a');
        var subtitulo = document.getElementById('subtitulo-grafico-a');
        var padTop = 2;
        var altoTitulo = 0, altoSub = 0, interlineaSub = 14;
        var fuenteSub = '', colorSub = '#000';
        var lineasSub = [];
        if (titulo && titulo.textContent.trim()) {
            altoTitulo = padTop + Math.max(1, Math.round(titulo.getBoundingClientRect().height)) + 2;
        }
        if (subtitulo) {
            var csSub = window.getComputedStyle(subtitulo);
            lineasSub = (subtitulo.innerHTML || '').split(/<br\s*\/?>/i).map(function (parte) {
                var div = document.createElement('div');
                div.innerHTML = parte;
                return (div.textContent || '').trim();
            }).filter(function (x) { return !!x; });
            if (lineasSub.length) {
                fuenteSub = csSub.fontStyle + ' ' + csSub.fontWeight + ' ' + csSub.fontSize + ' ' + csSub.fontFamily;
                colorSub = csSub.color || '#000';
                interlineaSub = parseFloat(csSub.lineHeight) || (parseFloat(csSub.fontSize) * 1.2) || 14;
                altoSub = Math.round(interlineaSub * lineasSub.length) + 6;
            }
        }
        var cabecera = altoTitulo + altoSub;

        var escala = 2;
        var canvas = document.createElement('canvas');
        canvas.width = w * escala;
        canvas.height = (cabecera + h) * escala;
        var ctx = canvas.getContext('2d');
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.textAlign = 'center';
        ctx.textBaseline = 'top';
        if (titulo && titulo.textContent.trim()) {
            var csTit = window.getComputedStyle(titulo);
            ctx.font = csTit.fontStyle + ' ' + csTit.fontWeight + ' ' + csTit.fontSize + ' ' + csTit.fontFamily;
            ctx.fillStyle = csTit.color || '#000';
            ctx.fillText(titulo.textContent.trim(), (w * escala) / 2, padTop * escala);
        }
        if (lineasSub.length) {
            ctx.font = fuenteSub;
            ctx.fillStyle = colorSub;
            for (var li = 0; li < lineasSub.length; li++) {
                ctx.fillText(lineasSub[li], (w * escala) / 2, (altoTitulo + li * interlineaSub) * escala);
            }
        }

        var vb = svg.viewBox && svg.viewBox.baseVal;
        var iw = img.naturalWidth || (vb && vb.width) || w;
        var ih = img.naturalHeight || (vb && vb.height) || h;
        var ar = iw / ih;
        var target = w / h;
        var dw, dh, dx, dy;
        if (target > ar) {
            dh = h; dw = h * ar; dx = (w - dw) / 2; dy = 0;
        } else {
            dw = w; dh = w / ar; dx = 0; dy = (h - dh) / 2;
        }
        ctx.drawImage(img, dx * escala, (cabecera + dy) * escala, dw * escala, dh * escala);
        return canvas.toDataURL('image/png');
    }

    function esperar(ms) {
        return new Promise(function (resolve) { setTimeout(resolve, ms); });
    }

    // Carga una persona usando el MISMO evento que usa el selector de la pantalla.
    async function cargarEnP1(nombre) {
        var sel = selectorP1();
        if (!sel) throw new Error('No está el selector de Persona 1');
        var sub = document.getElementById('subtitulo-grafico-a');
        if (sub) sub.textContent = '…';
        sel.value = nombre;
        sel.dispatchEvent(new Event('change', { bubbles: true }));
        var inicio = Date.now();
        while (true) {
            await esperar(60);
            var titulo = document.getElementById('titulo-grafico-a');
            var listo = titulo && titulo.textContent.trim() === nombre &&
                sub && sub.textContent.trim() !== '' && sub.textContent.trim() !== '…';
            if (listo) {
                await esperar(80);
                return;
            }
            if (Date.now() - inicio > 20000) {
                throw new Error('No se pudo cargar ' + nombre + ' en Persona 1');
            }
        }
    }

    async function exportarUna(nombre) {
        await cargarEnP1(nombre);
        if (typeof window.aplicarEmojisSN === 'function') window.aplicarEmojisSN();
        if (typeof aplicarInflu === 'function') aplicarInflu();
        await esperar(400);
        var svg = svgContainerA && svgContainerA.querySelector ? svgContainerA.querySelector('svg') : null;
        if (!svg) throw new Error('No se encontró el SVG de Persona 1');
        var png = await capturarPng(svg);
        var resp = await fetch('/api/exportar_png', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ nombre: nombre, png: png })
        });
        var salida = await resp.json();
        if (!resp.ok || !salida || salida.error) {
            throw new Error((salida && salida.error) || 'No se pudo guardar');
        }
        return salida;
    }

    async function guardar() {
        if (exportando || !lista) return;
        var marcadas = Array.prototype.slice.call(lista.querySelectorAll('input[type="checkbox"]:checked'))
            .map(function (cb) { return cb.value; });
        if (!marcadas.length) {
            estado.textContent = 'Marcá al menos una persona.';
            return;
        }
        var sel = selectorP1();
        var original = sel ? sel.value : '';
        exportando = true;
        btnGuardar.disabled = true;
        btnDatos.disabled = true;
        btnCancelar.disabled = true;
        btnTodos.disabled = true;
        btnNinguno.disabled = true;
        var errores = [];
        var guardados = 0;
        var ultimaCarpeta = '';
        var ultimoArchivo = '';
        try {
            for (var i = 0; i < marcadas.length; i++) {
                var nombre = marcadas[i];
                estado.textContent = 'Capturando ' + (i + 1) + ' de ' + marcadas.length + ': ' + nombre + '…';
                try {
                    var salida = await exportarUna(nombre);
                    guardados++;
                    if (salida && salida.carpeta) {
                        ultimaCarpeta = salida.carpeta;
                        rutaBase = salida.carpeta;
                    }
                    if (salida && salida.archivo) ultimoArchivo = salida.archivo;
                } catch (e) {
                    errores.push(nombre + ': ' + (e && e.message ? e.message : e));
                }
            }
        } finally {
            if (sel && original) {
                try { await cargarEnP1(original); } catch (e) {}
            } else if (sel) {
                sel.value = '';
                sel.dispatchEvent(new Event('change', { bubbles: true }));
                await esperar(200);
            }
            exportando = false;
            btnGuardar.disabled = false;
            btnDatos.disabled = false;
            btnCancelar.disabled = false;
            btnTodos.disabled = false;
            btnNinguno.disabled = false;
            pintarRuta();
        }
        var resumen = 'Guardados ' + guardados + ' de ' + marcadas.length +
            (ultimoArchivo ? ': ' + ultimoArchivo : '') + ' en ' + (ultimaCarpeta || rutaMostrada());
        if (errores.length) {
            resumen += '. Errores: ' + errores.slice(0, 4).join(' | ');
            if (errores.length > 4) resumen += '…';
        }
        estado.textContent = resumen;
    }

    // Exporta las personas marcadas a datos_exportador.csv (formato datos.csv),
    // el mismo que importan Alma y AuraHumana (Nombre;Puerta;Linea;C/I).
    async function exportarDatos() {
        if (exportando || !lista) return;
        var marcadas = Array.prototype.slice.call(lista.querySelectorAll('input[type="checkbox"]:checked'))
            .map(function (cb) { return cb.value; });
        if (!marcadas.length) {
            estado.textContent = 'Marcá al menos una persona.';
            return;
        }
        exportando = true;
        btnDatos.disabled = true;
        btnGuardar.disabled = true;
        estado.textContent = 'Exportando ' + marcadas.length + ' persona(s)…';
        try {
            var resp = await fetch('/api/exportar_datos', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ personas: marcadas })
            });
            var salida = await resp.json();
            if (!resp.ok || !salida || salida.error) {
                throw new Error((salida && salida.error) || 'No se pudo exportar');
            }
            var texto = 'Exportadas ' + salida.personas + ' de ' + marcadas.length +
                ' personas (' + salida.filas + ' filas) a ' + salida.ruta;
            if (salida.faltan && salida.faltan.length) {
                texto += '. Sin datos: ' + salida.faltan.slice(0, 4).join(', ');
            }
            estado.textContent = texto;
        } catch (e) {
            estado.textContent = 'Error al exportar: ' + (e && e.message ? e.message : e);
        } finally {
            exportando = false;
            btnDatos.disabled = false;
            btnGuardar.disabled = false;
        }
    }

    btnAbrir.addEventListener('click', abrir);
    btnCancelar.addEventListener('click', cerrar);
    btnGuardar.addEventListener('click', guardar);
    btnDatos.addEventListener('click', exportarDatos);
    btnTodos.addEventListener('click', function () { marcarTodos(true); });
    btnNinguno.addEventListener('click', function () { marcarTodos(false); });
    modal.addEventListener('click', function (e) {
        if (e.target === modal) cerrar();
    });
})();
