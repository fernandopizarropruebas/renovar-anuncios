"""
publicar_v2.py — Publicador Mejorado con Sistema de Estado
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Basado en publicar_anuncios_precio_original-fast.py pero integrado
con el sistema de estado de preparar_cuentas.py.

Mejoras sobre el original:
  1. Lee qué publicar desde estado/cuentas/<email>.json
  2. Usa las imágenes ya mutadas (no necesita hashbust en tiempo real)
  3. Publica TODAS las fotos del set (multi-foto)
  4. Marca como publicado/fallido en el estado
  5. Pausas más largas y aleatorias (anti-detección)
  6. Movimiento de mouse orgánico antes de clics
  7. Pausa inteligente ante Cloudflare (no mata el script)
  8. Ráfagas: publica N anuncios y descansa

Uso:
  # Publicar los pendientes de una cuenta
  python3 publicar_v2.py --email tucuenta@gmail.com

  # Preview (no publica, solo muestra qué haría)
  python3 publicar_v2.py --email tucuenta@gmail.com --preview

  # Limitar cantidad de anuncios por sesión
  python3 publicar_v2.py --email tucuenta@gmail.com --limite 5

  # Usar un puerto de Chrome distinto
  python3 publicar_v2.py --email tucuenta@gmail.com --port 9223

  # Publicar con ráfagas (5 anuncios, descansa 30 min, repite)
  python3 publicar_v2.py --email tucuenta@gmail.com --rafaga 5 --descanso 30
"""

import asyncio
import os
import sys
import json
import random
import re
import base64
from pathlib import Path
from datetime import datetime
from playwright.async_api import async_playwright
import argparse

sys.path.insert(0, str(Path(__file__).parent))
from utilidades_nombres import parsear_nombres_producto, rotar_y_guardar_producto

# ══════════════════════════════════════════════════════════════════════════════
# ── CONFIGURACIÓN
# ══════════════════════════════════════════════════════════════════════════════

BASE_DIR = Path(__file__).parent.parent
PRODUCTOS_DIR = BASE_DIR / "productos"
ESTADO_DIR = BASE_DIR / "estado"
CUENTAS_DIR = ESTADO_DIR / "cuentas"

# Pausas anti-detección (en segundos)
PAUSA_ENTRE_ANUNCIOS = (3.0, 10.0)    # Más lento que el original (era 10-18)
PAUSA_CARGA_PAGINA = (4.0, 7.0)        # Espera tras goto
PAUSA_CARGA_FOTOS = 8                  # Espera a que suban las fotos
MAX_REINTENTOS_FOTOS = 3
PAUSA_CLOUDFLARE = (120, 300)           # 2-5 min si detecta Cloudflare

# Ráfagas
ANUNCIOS_POR_RAFAGA = 100
DESCANSO_RAFAGA_MINUTOS = 1


# ══════════════════════════════════════════════════════════════════════════════
# ── UTILIDADES DE ESTADO
# ══════════════════════════════════════════════════════════════════════════════

def cargar_json(ruta, default=None):
    if os.path.exists(ruta):
        with open(ruta, "r", encoding="utf-8") as f:
            return json.load(f)
    return default if default is not None else {}


def guardar_json(ruta, datos):
    Path(ruta).parent.mkdir(parents=True, exist_ok=True)
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False, indent=2)


def cargar_cuenta(email):
    ruta = CUENTAS_DIR / f"{email}.json"
    return cargar_json(str(ruta))


def guardar_cuenta(email, datos):
    ruta = CUENTAS_DIR / f"{email}.json"
    guardar_json(str(ruta), datos)


def obtener_cola_publicacion(cuenta, incluir_fallidos=False, max_reintentos=1):
    """
    Devuelve las publicaciones a procesar.
    - Publicaciones con estado == 'pendiente'.
    - Si incluir_fallidos es True o si no hay 'pendiente' pero sí 'fallido' recuperables:
      incluye publicaciones con estado == 'fallido' cuyos intentos sean < 1 + max_reintentos.
    Retorna:
      (lista_publicaciones, motivo_str)
    """
    total_max_intentos = 1 + max_reintentos
    publicaciones = cuenta.get("publicaciones", [])

    pendientes = [p for p in publicaciones if p.get("estado") == "pendiente"]
    fallidos_recuperables = [
        p for p in publicaciones
        if p.get("estado") == "fallido" and p.get("intentos", 1) < total_max_intentos
    ]

    if pendientes and not incluir_fallidos:
        return pendientes, "pendientes_nuevos"
    elif pendientes and incluir_fallidos:
        return pendientes + fallidos_recuperables, "mixtos"
    elif fallidos_recuperables:
        return fallidos_recuperables, "reintento_fallidos"

    return [], "ninguno"


def obtener_pendientes(cuenta):
    """Devuelve publicaciones pendientes o fallidas recuperables (retrocompatible)."""
    cola, _ = obtener_cola_publicacion(cuenta)
    return cola


def marcar_publicacion(cuenta, producto, estado, url_revolico=None, titulo_usado=None, descripcion_usada=None, error=None, max_reintentos=1):
    """
    Marca una publicación como publicada o fallida, gestionando el contador de intentos y límite.
    """
    total_max_intentos = 1 + max_reintentos
    for pub in cuenta.get("publicaciones", []):
        if pub["producto"] == producto and pub.get("estado") in ("pendiente", "fallido"):
            intentos_previos = pub.get("intentos", 1 if pub.get("estado") == "fallido" else 0)
            nuevos_intentos = intentos_previos + 1
            pub["intentos"] = nuevos_intentos
            pub["fecha_ultimo_intento"] = datetime.now().isoformat()

            if estado == "publicado":
                pub["estado"] = "publicado"
                pub["url_revolico"] = url_revolico
                pub["fecha_publicacion"] = datetime.now().isoformat()
                pub.pop("ultimo_error", None)
            else:
                if nuevos_intentos >= total_max_intentos:
                    pub["estado"] = "fallido_definitivo"
                else:
                    pub["estado"] = "fallido"
                if error:
                    pub["ultimo_error"] = str(error)

            if titulo_usado:
                pub["titulo_usado"] = titulo_usado
            if descripcion_usada is not None:
                pub["descripcion_usada"] = descripcion_usada
            break
    return cuenta


def resolver_rutas_imagenes(producto, imagenes_usadas):
    """Convierte las rutas relativas de imágenes a rutas absolutas."""
    carpeta_imgs = PRODUCTOS_DIR / producto / "imagenes"
    rutas = []
    for img in imagenes_usadas:
        ruta = carpeta_imgs / img
        if ruta.exists():
            rutas.append(str(ruta.resolve()))
        else:
            print(f"    ⚠️  Imagen no encontrada: {ruta}")
    return rutas


def cargar_descripcion(producto, desc_archivo):
    """Carga el contenido de una variante de descripción."""
    # Primero buscar en descripciones/
    ruta = PRODUCTOS_DIR / producto / "descripciones" / desc_archivo
    if ruta.exists():
        with open(ruta, "r", encoding="utf-8") as f:
            return f.read().strip()

    # Si es descripcion_base.txt, buscar en la raíz del producto
    ruta = PRODUCTOS_DIR / producto / desc_archivo
    if ruta.exists():
        with open(ruta, "r", encoding="utf-8") as f:
            return f.read().strip()

    return ""


FRASES_CIERRE_RUTA = Path(__file__).parent / "descripciones" / "frases_cierre.txt"


def cargar_frases_cierre():
    """
    Carga frases de cierre desde scripts-gemini/descripciones/frases_cierre.txt.
    - Líneas no vacías que no empiezan con '#' son frases disponibles.
    - Líneas que empiezan con '# [USADA' o '# [USADO' se contabilizan como usadas.
    - Otras líneas con '#' son comentarios y se ignoran.
    Retorna:
      (disponibles, total_disponibles, total_usadas, total_lineas)
    """
    if not FRASES_CIERRE_RUTA.exists():
        return [], 0, 0, 0

    disponibles = []
    total_usadas = 0

    with open(FRASES_CIERRE_RUTA, "r", encoding="utf-8") as f:
        for linea in f:
            linea_strip = linea.strip()
            if not linea_strip:
                continue
            if linea_strip.startswith("#"):
                if re.search(r'^#\s*\[?USAD[AO]', linea_strip, re.IGNORECASE):
                    total_usadas += 1
                continue
            disponibles.append(linea_strip)

    total_disponibles = len(disponibles)
    total_lineas = total_disponibles + total_usadas

    return disponibles, total_disponibles, total_usadas, total_lineas


def marcar_frases_en_archivo(frases_a_marcar, ruta=FRASES_CIERRE_RUTA):
    """
    Marca las frases especificadas anteponiendo '# [USADA YYYY-MM-DD]' en frases_cierre.txt.
    Preserva comentarios, orden y formato del archivo.
    """
    if not frases_a_marcar or not ruta.exists():
        return 0

    frases_set = set(f.strip() for f in frases_a_marcar if f and f.strip())
    if not frases_set:
        return 0

    fecha_hoy = datetime.now().strftime("%Y-%m-%d")

    with open(ruta, "r", encoding="utf-8") as f:
        lineas = f.readlines()

    nuevas_lineas = []
    marcadas = 0

    for linea in lineas:
        linea_strip = linea.strip()
        if frases_set and linea_strip in frases_set and not linea_strip.startswith("#"):
            fin = "\n" if linea.endswith("\n") else "\n"
            nuevas_lineas.append(f"# [USADA {fecha_hoy}] {linea_strip}{fin}")
            frases_set.remove(linea_strip)
            marcadas += 1
        else:
            nuevas_lineas.append(linea)

    if marcadas > 0:
        with open(ruta, "w", encoding="utf-8") as f:
            f.writelines(nuevas_lineas)

    return marcadas


class SinFrasesDisponiblesError(RuntimeError):
    """Error lanzado cuando no quedan frases disponibles en frases_cierre.txt."""


def obtener_siguiente_descripcion_aleatoria(banco_frases):
    """
    Extrae 1 o 2 frases del banco disponible (sin reemplazo) para crear una descripción única.
    Remueve las frases usadas de la lista banco_frases en memoria.
    Retorna:
      (texto_descripcion, lista_frases_usadas)
    """
    if not banco_frases:
        raise SinFrasesDisponiblesError("sin frases disponibles")

    frases_elegidas = []
    # Extraer la primera frase disponible
    frases_elegidas.append(banco_frases.pop(0))

    # 25% de probabilidad de combinar con una segunda frase si quedan disponibles
    if random.random() < 0.25 and banco_frases:
        frases_elegidas.append(banco_frases.pop(0))

    texto_desc = " ".join(frases_elegidas)
    return texto_desc, frases_elegidas


def obtener_descripcion_aleatoria(banco_frases):
    """Helper retrocompatible: devuelve solo el texto de la descripción."""
    desc, _ = obtener_siguiente_descripcion_aleatoria(banco_frases)
    return desc


def cargar_producto(producto):
    """Carga los datos del producto."""
    ruta = PRODUCTOS_DIR / producto / "producto.json"
    return cargar_json(str(ruta))


# ══════════════════════════════════════════════════════════════════════════════
# ── ANTI-DETECCIÓN
# ══════════════════════════════════════════════════════════════════════════════

async def limpiar_huellas(page):
    """Elimina rastros de automatización del navegador."""
    try:
        await page.evaluate("""
            // Eliminar navigator.webdriver
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            
            // Eliminar la propiedad que Playwright inyecta
            delete window.__playwright;
            delete window.__pw_manual;
        """)
    except Exception:
        pass


async def mover_mouse_organico(page, x, y):
    """Mueve el mouse de forma orgánica hacia un punto."""
    try:
        # Posición actual aleatoria (simula que el mouse ya estaba en algún lado)
        start_x = random.randint(100, 800)
        start_y = random.randint(100, 500)
        steps = random.randint(5, 12)

        for i in range(steps):
            progress = (i + 1) / steps
            # Movimiento con curva + ruido
            cx = start_x + (x - start_x) * progress + random.uniform(-5, 5)
            cy = start_y + (y - start_y) * progress + random.uniform(-5, 5)
            await page.mouse.move(cx, cy)
            await asyncio.sleep(random.uniform(0.01, 0.04))
    except Exception:
        pass


async def pausa_humana(minima=0.5, maxima=2.0):
    """Pausa aleatoria que simula tiempo humano de reacción."""
    await asyncio.sleep(random.uniform(minima, maxima))


# ══════════════════════════════════════════════════════════════════════════════
# ── DETECCIÓN DE CLOUDFLARE
# ══════════════════════════════════════════════════════════════════════════════

async def detectar_cloudflare(page):
    """Detecta si Cloudflare está pidiendo verificación. Retorna True si detectado."""
    try:
        titulo = await page.title()
        if "Just a moment" in titulo or "Un momento" in titulo:
            return True

        cf_elements = await page.query_selector_all(
            '#challenge-running, iframe[src*="cloudflare"], #challenge-form'
        )
        if cf_elements:
            return True
    except Exception:
        pass
    return False


async def manejar_cloudflare(page, intentos_restantes):
    """
    Maneja un challenge de Cloudflare.
    En vez de matar el script, PAUSA y espera.
    Retorna True si se resolvió, False si hay que abortar.
    """
    pausa = random.uniform(PAUSA_CLOUDFLARE[0], PAUSA_CLOUDFLARE[1])
    print(f"\n    🚨 CLOUDFLARE DETECTADO")
    print(f"    ⏸️  Pausando {pausa/60:.1f} minutos...")
    print(f"    💡 Si puedes, ve a Chrome y resuelve el captcha manualmente.")
    print(f"    📊 Intentos restantes después de esta pausa: {intentos_restantes}\n")

    await asyncio.sleep(pausa)

    # Intentar navegar de nuevo
    try:
        await page.goto("https://www.revolico.com/account", wait_until="domcontentloaded")
        await asyncio.sleep(5)

        if await detectar_cloudflare(page):
            print("    🔴 Cloudflare sigue activo después de la pausa.")
            return False
        else:
            print("    ✅ Cloudflare resuelto. Continuando...")
            return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════════════
# ── IDENTIFICACIÓN DE CUENTA
# ══════════════════════════════════════════════════════════════════════════════

async def obtener_email_cuenta(context):
    """Obtiene el email de la sesión activa en Revolico."""
    cookies = await context.cookies("https://www.revolico.com")
    for c in cookies:
        if c['name'] == 'st-access-token':
            try:
                parts = c['value'].split('.')
                payload = parts[1] + '=' * (-len(parts[1]) % 4)
                data = json.loads(base64.b64decode(payload).decode('utf-8'))
                return data.get("user_email") or data.get("user_name")
            except Exception:
                pass
    return None


# ══════════════════════════════════════════════════════════════════════════════
# ── INTERACCIÓN CON EL FORMULARIO
# ══════════════════════════════════════════════════════════════════════════════

async def fill(page, selector, valor):
    """Llena un campo del formulario de forma natural."""
    try:
        el = await page.query_selector(selector)
        if el:
            # Mover mouse al elemento antes de interactuar
            box = await el.bounding_box()
            if box:
                await mover_mouse_organico(page, box["x"] + box["width"]/2,
                                           box["y"] + box["height"]/2)
            await el.click()
            await pausa_humana(0.2, 0.5)
            await el.fill(str(valor))
            await pausa_humana(0.3, 0.8)
            return True
    except Exception:
        pass
    return False


async def seleccionar_moneda(page, moneda):
    """Selecciona la moneda en el formulario."""
    for metodo in [
        lambda: page.select_option('select[name="currency"]', label=moneda),
        lambda: page.select_option('select[name="currency"]', value=moneda.upper()),
    ]:
        try:
            await metodo()
            await pausa_humana(0.3, 0.6)
            return True
        except Exception:
            pass
    return False


async def seleccionar_categoria(page, segmentos):
    """Selecciona la categoría en el formulario."""
    if not segmentos:
        return False
    subcategoria = segmentos[-1]

    for sel in ['[data-testid*="category"]', 'button:has-text("Elige una categoría")']:
        try:
            btn = await page.query_selector(sel)
            if btn:
                await page.evaluate("el => el.click()", btn)
                await asyncio.sleep(2)
                break
        except Exception:
            pass

    # Intentar con Aceptar si la categoría ya está seleccionada
    try:
        texto_modal = await page.evaluate("() => document.body.innerText")
        if subcategoria.lower() in texto_modal.lower():
            aceptar = await page.evaluate(
                "() => { const btns = Array.from(document.querySelectorAll('button')); "
                "const btn = btns.find(b => b.innerText.trim() === 'Aceptar'); "
                "if (btn) { btn.click(); return true; } return false; }"
            )
            if aceptar:
                await asyncio.sleep(1.5)
                return True
    except Exception:
        pass

    # Buscar la subcategoría por texto
    try:
        encontrado = await page.evaluate(
            f"() => {{ const todos = Array.from(document.querySelectorAll("
            f"'li, [role=\"option\"], [role=\"listitem\"], a, span, p')); "
            f"const el = todos.find(e => e.innerText.trim() === '{subcategoria}'); "
            f"if (el) {{ el.click(); return true; }} return false; }}"
        )
        if encontrado:
            await asyncio.sleep(1.5)
            return True
    except Exception:
        pass

    # Fallback con selectores de Playwright
    for sel in [
        f'li:has-text("{subcategoria}")',
        f'[role="option"]:has-text("{subcategoria}")',
        f'[role="listitem"]:has-text("{subcategoria}")',
        f'a:has-text("{subcategoria}")',
    ]:
        try:
            els = await page.query_selector_all(sel)
            if els:
                textos = [(await e.inner_text(), e) for e in els]
                textos.sort(key=lambda x: len(x[0]))
                await page.evaluate("el => el.click()", textos[0][1])
                await asyncio.sleep(1.5)
                return True
        except Exception:
            pass

    await page.keyboard.press("Escape")
    return False


async def fotos_en_formulario(page):
    """Cuenta las fotos ya subidas en el formulario."""
    for sel in [
        'img[src^="blob:"]', 'img[src^="data:image"]',
        '[class*="preview"] img', '[class*="thumb"] img',
        '[class*="uploaded"] img', '[class*="photo"] img:not([alt="logo"])',
    ]:
        try:
            items = await page.query_selector_all(sel)
            if items:
                return len(items)
        except Exception:
            pass
    return 0


async def limpiar_fotos(page):
    """Limpia las fotos del formulario."""
    for sel in [
        'button[aria-label*="liminar"]', 'button[aria-label*="emove"]',
        'button[aria-label*="lose"]', '[class*="photo"] button',
        '[class*="preview"] button', '[class*="delete"]', '[class*="remove"]',
    ]:
        try:
            btns = await page.query_selector_all(sel)
            for btn in btns:
                await page.evaluate("el => el.click()", btn)
                await asyncio.sleep(0.4)
            if btns:
                await asyncio.sleep(1)
                return
        except Exception:
            pass


async def subir_fotos(page, rutas_fotos):
    """Sube las fotos al formulario. Las imágenes ya vienen mutadas."""
    if not rutas_fotos:
        return 0

    for intento in range(1, MAX_REINTENTOS_FOTOS + 1):
        print(f"    📸 Subiendo {len(rutas_fotos)} foto(s) — intento {intento}/{MAX_REINTENTOS_FOTOS}")
        try:
            file_input = await page.query_selector('input[type="file"]')
            if not file_input:
                break
            await file_input.set_input_files(rutas_fotos)
            await asyncio.sleep(PAUSA_CARGA_FOTOS)
            n = await fotos_en_formulario(page)
            if n > 0:
                print(f"    ✅ {n} foto(s) subidas correctamente")
                return n
            if intento < MAX_REINTENTOS_FOTOS:
                await limpiar_fotos(page)
                await asyncio.sleep(3)
        except Exception as e:
            print(f"    ⚠️  Error subiendo fotos: {e}")
            if intento < MAX_REINTENTOS_FOTOS:
                await asyncio.sleep(3)
    return 0


# ══════════════════════════════════════════════════════════════════════════════
# ── LÓGICA CENTRAL DE PUBLICACIÓN
# ══════════════════════════════════════════════════════════════════════════════

async def extraer_mensaje_error_pagina(page):
    """Busca mensajes de error o validación visibles en el DOM de Revolico."""
    try:
        mensajes = await page.evaluate("""() => {
            const selectores = [
                '[role="alert"]',
                '.text-red-500', '.text-danger', '.error-message',
                '[class*="error"]', '[class*="alert"]',
                'p[class*="danger"]', 'span[class*="danger"]'
            ];
            for (const sel of selectores) {
                const els = document.querySelectorAll(sel);
                for (const el of els) {
                    const txt = el.innerText ? el.innerText.trim() : '';
                    if (txt && txt.length > 3 && txt.length < 250 && el.offsetParent !== null) {
                        return txt;
                    }
                }
            }
            return null;
        }""")
        return mensajes
    except Exception:
        return None


async def publicar_anuncio(page, datos_producto, descripcion, rutas_fotos, preview=False, titulo=None):
    """Publica un anuncio individual en Revolico."""
    if not titulo:
        titulo = datos_producto.get("nombre", "Sin título")
    precio = datos_producto.get("precio", "")
    moneda = datos_producto.get("moneda", "USD")
    categoria = datos_producto.get("categoria", [])

    desc_log = "[SIN DESCRIPCIÓN]" if not descripcion else f"{len(descripcion)} chars"
    print(f"  📝 {titulo} ({precio} {moneda}) — {len(rutas_fotos)} foto(s) — {desc_log}")

    if preview:
        return "PREVIEW"

    # Navegar al formulario de publicar
    await page.goto("https://www.revolico.com/item/publish", wait_until="domcontentloaded")
    espera = random.uniform(PAUSA_CARGA_PAGINA[0], PAUSA_CARGA_PAGINA[1])
    await asyncio.sleep(espera)

    # Verificar Cloudflare
    if await detectar_cloudflare(page):
        resuelto = await manejar_cloudflare(page, 2)
        if not resuelto:
            return None
        # Re-navegar al formulario
        await page.goto("https://www.revolico.com/item/publish", wait_until="domcontentloaded")
        await asyncio.sleep(espera)

    # Limpiar huellas de automatización
    await limpiar_huellas(page)

    # Mover mouse aleatoriamente (simular presencia humana)
    await mover_mouse_organico(page, random.randint(200, 600), random.randint(200, 400))
    await pausa_humana(0.5, 1.5)

    # Subir fotos
    await subir_fotos(page, rutas_fotos)
    await pausa_humana(0.5, 1.0)

    # Llenar campos
    await fill(page, 'input[name="title"]', titulo[:120])
    await fill(page, 'input[name="price"]', precio)
    if moneda != "USD":
        await seleccionar_moneda(page, moneda)
    if descripcion:
        await fill(page, 'textarea[name="description"]', descripcion[:1000])
    else:
        # Dejar descripción vacía y remover 'required' por si existe en el DOM
        try:
            await page.evaluate("""() => {
                const el = document.querySelector('textarea[name="description"]');
                if (el) {
                    el.value = '';
                    el.removeAttribute('required');
                }
            }""")
        except Exception:
            pass

    if categoria:
        await seleccionar_categoria(page, categoria)

    await pausa_humana(1.0, 2.0)

    # Hacer clic en publicar
    url_antes = page.url
    try:
        btn = await page.query_selector('button[type="submit"]')
        if btn:
            box = await btn.bounding_box()
            if box:
                await mover_mouse_organico(page, box["x"] + box["width"]/2,
                                           box["y"] + box["height"]/2)
            try:
                await btn.click()
            except Exception:
                await page.evaluate("el => el.click()", btn)
    except Exception:
        pass

    print(f"    ⏳ Esperando confirmación...")

    # Esperar confirmación hasta 25s, con chequeo activo cada 1.5s
    inicio_espera = asyncio.get_event_loop().time()
    clic_reintento_hecho = False

    while (asyncio.get_event_loop().time() - inicio_espera) < 25:
        nueva_url = page.url
        if nueva_url and ("item" in nueva_url or "manage" in nueva_url) and "publish" not in nueva_url:
            print(f"    ✅ Publicado → {nueva_url}")
            return nueva_url

        # A los 10 segundos, si sigue en /publish, verificar errores o dar segundo clic de soporte
        transcurrido = asyncio.get_event_loop().time() - inicio_espera
        if transcurrido >= 10 and not clic_reintento_hecho:
            clic_reintento_hecho = True
            error_texto = await extraer_mensaje_error_pagina(page)
            if error_texto:
                print(f"    ⚠️  Aviso en pantalla de Revolico: \"{error_texto}\"")
            else:
                try:
                    btn_retry = await page.query_selector('button[type="submit"]')
                    if btn_retry and await btn_retry.is_enabled():
                        await btn_retry.click()
                except Exception:
                    pass

        await asyncio.sleep(1.5)

    nueva_url = page.url
    if nueva_url and ("item" in nueva_url or "manage" in nueva_url) and "publish" not in nueva_url:
        print(f"    ✅ Publicado → {nueva_url}")
        return nueva_url

    # Verificar si Cloudflare intervino
    if await detectar_cloudflare(page):
        print(f"    🚨 Cloudflare intervino durante la publicación")
        return None

    error_texto = await extraer_mensaje_error_pagina(page)
    if error_texto:
        print(f"    ❌ Error detectado en Revolico: \"{error_texto}\"")
    else:
        print(f"    ❌ No se pudo confirmar la publicación")
    return None


# ══════════════════════════════════════════════════════════════════════════════
# ── MAIN
# ══════════════════════════════════════════════════════════════════════════════

async def main():
    parser = argparse.ArgumentParser(
        description="Publicador v2 — Integrado con sistema de estado",
    )
    parser.add_argument("--email", "-e", required=True, help="Email de la cuenta a publicar")
    parser.add_argument("--preview", action="store_true", help="Solo mostrar, no publicar")
    parser.add_argument("--limite", "-l", type=int, default=0, help="Máximo de anuncios (0=todos)")
    parser.add_argument("--orden", choices=["aleatorio", "alfabetico"], default="aleatorio",
                       help="Orden de publicación de los pendientes (default: aleatorio)")
    parser.add_argument("--sin-descripcion", action="store_true",
                       help="Publicar sin descripción (dejar el campo en blanco)")
    parser.add_argument("--descripciones-aleatorias", action="store_true",
                       help="Usar frases aleatorias de frases_cierre.txt como descripción")
    parser.add_argument("--port", "-p", type=int, default=9222, help="Puerto de Chrome debug")
    parser.add_argument("--rafaga", type=int, default=ANUNCIOS_POR_RAFAGA,
                       help=f"Anuncios por ráfaga (default: {ANUNCIOS_POR_RAFAGA})")
    parser.add_argument("--descanso", type=int, default=DESCANSO_RAFAGA_MINUTOS,
                       help=f"Minutos de descanso entre ráfagas (default: {DESCANSO_RAFAGA_MINUTOS})")
    parser.add_argument("--reintentar-fallidos", action="store_true",
                       help="Forzar inclusión de anuncios en estado fallido que no hayan superado el límite")
    parser.add_argument("--max-reintentos", type=int, default=1,
                       help="Máximo de reintentos permitidos por anuncio tras el primer fallo (default: 1)")
    parser.add_argument("--sin-reintento-sesion", action="store_true",
                       help="Desactivar la ronda de reintento automático al final de la misma ejecución")

    args = parser.parse_args()

    # Verificar que la cuenta existe en el sistema
    ruta_cuenta = CUENTAS_DIR / f"{args.email}.json"
    if not ruta_cuenta.exists():
        print(f"❌ No existe la cuenta {args.email} en el sistema.")
        print(f"   Usa: python3 scripts-gemini/preparar_cuentas.py asignar --email {args.email}")
        return

    cuenta = cargar_cuenta(args.email)
    pendientes, motivo_cola = obtener_cola_publicacion(
        cuenta,
        incluir_fallidos=args.reintentar_fallidos,
        max_reintentos=args.max_reintentos
    )

    if not pendientes:
        total_definitivos = len([
            p for p in cuenta.get("publicaciones", [])
            if p.get("estado") == "fallido_definitivo" or (p.get("estado") == "fallido" and p.get("intentos", 1) >= (1 + args.max_reintentos))
        ])
        msg_extra = f" ({total_definitivos} alcanzaron límite de reintentos)" if total_definitivos else ""
        print(f"✅ No hay productos pendientes para {args.email}{msg_extra}")
        return

    if motivo_cola == "reintento_fallidos":
        print(f"ℹ️  No hay productos pendientes nuevos, pero hay {len(pendientes)} producto(s) fallidos recuperables. Reintentando...")
    elif motivo_cola == "mixtos":
        print(f"ℹ️  Procesando cola mixta: pendientes nuevos + fallidos recuperables ({len(pendientes)} en total).")

    # Ordenar o barajar pendientes
    if args.orden == "aleatorio":
        random.shuffle(pendientes)
    elif args.orden == "alfabetico":
        pendientes.sort(key=lambda p: p["producto"].lower())

    if args.limite > 0:
        pendientes = pendientes[:args.limite]

    # Cargar banco de frases si se solicitan descripciones aleatorias
    if args.descripciones_aleatorias:
        banco_frases, total_disp, total_usadas, total_frases = cargar_frases_cierre()
        if total_disp == 0:
            print(f"❌ Error: sin frases disponibles en {FRASES_CIERRE_RUTA} ({total_usadas} usadas).")
            print(f"   Agrega nuevas frases al archivo o desmarca frases para continuar.")
            sys.exit(1)
        random.shuffle(banco_frases)  # Barajar para distribución aleatoria sin repetición
        desc_info = f"ALEATORIAS ({total_disp} disponibles, {total_usadas} usadas / {total_frases} totales)"
    else:
        banco_frases = []
        desc_info = "DESACTIVADA (en blanco)" if args.sin_descripcion else "ACTIVA (carpetas de productos)"

    print(f"\n{'═' * 65}")
    print(f"  🚀 PUBLICADOR v2 — {args.email}")
    print(f"  ({cuenta.get('alias', '?')})")
    print(f"{'═' * 65}")
    print(f"  Anuncios a procesar:   {len(pendientes)}")
    print(f"  Orden:                 {args.orden.upper()}")
    print(f"  Descripción:           {desc_info}")
    print(f"  Ráfaga:                {args.rafaga} anuncios, descanso {args.descanso} min")
    print(f"  Reintentos permitidos: {args.max_reintentos} por anuncio (reintento al final: {'NO' if args.sin_reintento_sesion else 'SÍ'})")
    print(f"  Puerto Chrome:         {args.port}")
    print(f"  Modo:                  {'PREVIEW (sin publicar)' if args.preview else 'PUBLICACIÓN REAL'}")
    print(f"{'═' * 65}\n")

    if not args.preview:
        # Conectar a Chrome
        async with async_playwright() as p:
            print(f"🔌 Conectando a Chrome en puerto {args.port}...")
            try:
                browser = await p.chromium.connect_over_cdp(f"http://localhost:{args.port}")
            except Exception as e:
                print(f"❌ No se pudo conectar a Chrome: {e}")
                print(f"   Asegúrate de abrir Chrome con: google-chrome --remote-debugging-port={args.port}")
                return

            context = browser.contexts[0]
            page = context.pages[0] if context.pages else await context.new_page()

            # Verificar sesión
            email_real = await obtener_email_cuenta(context)
            if email_real:
                print(f"📧 Sesión activa: {email_real}")
                if email_real != args.email:
                    print(f"⚠️  ADVERTENCIA: La sesión es de {email_real} pero se va a publicar para {args.email}")
                    print(f"   Si esto no es correcto, cambia de cuenta en Chrome.")
            else:
                print(f"⚠️  No se pudo detectar la sesión. Asegúrate de estar logueado en Revolico.")

            # Limpiar huellas inicialmente
            await limpiar_huellas(page)

            ok_count = 0
            fail_count = 0
            cloudflare_count = 0
            fallidos_esta_sesion = []

            for i, pub in enumerate(pendientes):
                # Ráfagas
                if i > 0 and i % args.rafaga == 0:
                    descanso = args.descanso * 60 + random.uniform(-60, 60)
                    print(f"\n  💤 DESCANSO DE RÁFAGA: {descanso/60:.1f} minutos")
                    print(f"     Publicados: {ok_count} | Fallidos: {fail_count}")
                    print(f"     Reanudando en {descanso/60:.1f} min...\n")
                    await asyncio.sleep(descanso)

                producto = pub["producto"]
                imagenes = pub.get("imagenes_usadas", [pub.get("imagen_usada", "")])
                desc_archivo = pub.get("descripcion_usada", "descripcion_base.txt")
                es_reintento_previo = pub.get("estado") == "fallido"
                tag_reintento = f" [REINTENTO previo #{pub.get('intentos', 1) + 1}]" if es_reintento_previo else ""

                print(f"{'─' * 65}")
                print(f"[{i+1}/{len(pendientes)}] {producto}{tag_reintento}")

                # Cargar datos
                datos_producto = cargar_producto(producto)
                if not datos_producto:
                    print(f"  ❌ No se encontraron datos del producto")
                    cuenta = marcar_publicacion(cuenta, producto, "fallido", error="No se encontraron datos del producto", max_reintentos=args.max_reintentos)
                    guardar_cuenta(args.email, cuenta)
                    fail_count += 1
                    fallidos_esta_sesion.append(pub)
                    continue

                # Resolver rutas de imágenes
                rutas_fotos = resolver_rutas_imagenes(producto, imagenes)
                if not rutas_fotos:
                    print(f"  ❌ No se encontraron imágenes")
                    cuenta = marcar_publicacion(cuenta, producto, "fallido", error="No se encontraron imágenes", max_reintentos=args.max_reintentos)
                    guardar_cuenta(args.email, cuenta)
                    fail_count += 1
                    fallidos_esta_sesion.append(pub)
                    continue

                # Determinar título a usar
                nombres = parsear_nombres_producto(datos_producto.get("nombre", producto))
                titulo = pub.get("titulo_usado") or nombres[0]
                pub["titulo_usado"] = titulo

                # Cargar descripción (o vacía si se especificó --sin-descripcion, o aleatoria de frases_cierre.txt)
                frases_usadas_en_anuncio = []
                if args.sin_descripcion:
                    descripcion = ""
                elif args.descripciones_aleatorias:
                    try:
                        descripcion, frases_usadas_en_anuncio = obtener_siguiente_descripcion_aleatoria(banco_frases)
                    except SinFrasesDisponiblesError as e:
                        print(f"\n❌ Error: {e} en {FRASES_CIERRE_RUTA}. Deteniendo publicación.")
                        guardar_cuenta(args.email, cuenta)
                        sys.exit(1)
                else:
                    descripcion = cargar_descripcion(producto, desc_archivo)

                # Publicar
                try:
                    nueva_url = await publicar_anuncio(page, datos_producto, descripcion, rutas_fotos, titulo=titulo)
                except Exception as e:
                    print(f"  ❌ Excepción: {e}")
                    nueva_url = None

                # Rotar SIEMPRE producto.json (incluso si falló, según apunte del usuario)
                if len(nombres) > 1:
                    _, nuevos_nombres = rotar_y_guardar_producto(PRODUCTOS_DIR / producto / "producto.json")
                    print(f"    🔄 Cola de títulos rotada → Próximo: \"{nuevos_nombres[0]}\"")

                # Marcar frases como USADAS en frases_cierre.txt (tanto en éxito como en fallo)
                if frases_usadas_en_anuncio:
                    marcadas = marcar_frases_en_archivo(frases_usadas_en_anuncio)
                    if marcadas:
                        print(f"    🏷️  {marcadas} frase(s) marcada(s) como [USADA] en frases_cierre.txt ({len(banco_frases)} disponibles restantes)")

                if nueva_url:
                    cuenta = marcar_publicacion(cuenta, producto, "publicado", nueva_url, titulo_usado=titulo, descripcion_usada=descripcion, max_reintentos=args.max_reintentos)
                    ok_count += 1
                else:
                    cuenta = marcar_publicacion(cuenta, producto, "fallido", titulo_usado=titulo, descripcion_usada=descripcion, error="Fallo de confirmación o timeout", max_reintentos=args.max_reintentos)
                    fail_count += 1
                    fallidos_esta_sesion.append(pub)

                    # Si fue Cloudflare, verificar si debemos parar
                    if await detectar_cloudflare(page):
                        cloudflare_count += 1
                        if cloudflare_count >= 3:
                            print(f"\n  🛑 3 Cloudflares seguidos. Deteniendo para proteger la cuenta.")
                            guardar_cuenta(args.email, cuenta)
                            break
                        resuelto = await manejar_cloudflare(page, len(pendientes) - i - 1)
                        if not resuelto:
                            print(f"\n  🛑 Cloudflare no se resolvió. Deteniendo.")
                            guardar_cuenta(args.email, cuenta)
                            break
                    else:
                        cloudflare_count = 0  # Reset si no es Cloudflare

                # Guardar estado después de cada publicación
                guardar_cuenta(args.email, cuenta)

                # Pausa entre anuncios
                if i < len(pendientes) - 1:
                    espera = random.uniform(PAUSA_ENTRE_ANUNCIOS[0], PAUSA_ENTRE_ANUNCIOS[1])
                    print(f"\n  ⏳ Pausa: {espera:.0f}s")
                    await asyncio.sleep(espera)

            # ── FASE DE REINTENTO AUTOMÁTICO EN LA MISMA SESIÓN ──
            if fallidos_esta_sesion and not args.sin_reintento_sesion and cloudflare_count < 3:
                cuenta = cargar_cuenta(args.email)
                reintentables = [
                    p for p in cuenta.get("publicaciones", [])
                    if p["producto"] in [f["producto"] for f in fallidos_esta_sesion]
                    and p.get("estado") == "fallido"
                    and p.get("intentos", 1) < (1 + args.max_reintentos)
                ]

                if reintentables:
                    print(f"\n{'═' * 65}")
                    print(f"  🔄 RONDA DE REINTENTO AUTOMÁTICO: {len(reintentables)} producto(s) fallaron")
                    print(f"  Pausa de enfriamiento: 15s antes de reintentar...")
                    print(f"{'═' * 65}\n")
                    await asyncio.sleep(15)

                    for j, pub in enumerate(reintentables):
                        producto = pub["producto"]
                        imagenes = pub.get("imagenes_usadas", [pub.get("imagen_usada", "")])
                        desc_archivo = pub.get("descripcion_usada", "descripcion_base.txt")
                        intentos_hechos = pub.get("intentos", 1)

                        print(f"{'─' * 65}")
                        print(f"[REINTENTO {j+1}/{len(reintentables)}] {producto} (intento #{intentos_hechos + 1})")

                        datos_producto = cargar_producto(producto)
                        if not datos_producto:
                            print(f"  ❌ No se encontraron datos del producto")
                            cuenta = marcar_publicacion(cuenta, producto, "fallido", error="No se encontraron datos", max_reintentos=args.max_reintentos)
                            guardar_cuenta(args.email, cuenta)
                            continue

                        rutas_fotos = resolver_rutas_imagenes(producto, imagenes)
                        if not rutas_fotos:
                            print(f"  ❌ No se encontraron imágenes")
                            cuenta = marcar_publicacion(cuenta, producto, "fallido", error="No se encontraron imágenes", max_reintentos=args.max_reintentos)
                            guardar_cuenta(args.email, cuenta)
                            continue

                        # Título fresco tras la rotación previa
                        nombres = parsear_nombres_producto(datos_producto.get("nombre", producto))
                        titulo = nombres[0]
                        pub["titulo_usado"] = titulo

                        frases_usadas_en_anuncio = []
                        if args.sin_descripcion:
                            descripcion = ""
                        elif args.descripciones_aleatorias:
                            try:
                                descripcion, frases_usadas_en_anuncio = obtener_siguiente_descripcion_aleatoria(banco_frases)
                            except SinFrasesDisponiblesError as e:
                                print(f"\n❌ Error: {e} en {FRASES_CIERRE_RUTA}. Deteniendo reintentos.")
                                guardar_cuenta(args.email, cuenta)
                                sys.exit(1)
                        else:
                            descripcion = cargar_descripcion(producto, desc_archivo)

                        try:
                            nueva_url = await publicar_anuncio(page, datos_producto, descripcion, rutas_fotos, titulo=titulo)
                        except Exception as e:
                            print(f"  ❌ Excepción en reintento: {e}")
                            nueva_url = None

                        if len(nombres) > 1:
                            _, nuevos_nombres = rotar_y_guardar_producto(PRODUCTOS_DIR / producto / "producto.json")
                            print(f"    🔄 Cola de títulos rotada → Próximo: \"{nuevos_nombres[0]}\"")

                        if frases_usadas_en_anuncio:
                            marcadas = marcar_frases_en_archivo(frases_usadas_en_anuncio)
                            if marcadas:
                                print(f"    🏷️  {marcadas} frase(s) marcada(s) como [USADA] en frases_cierre.txt ({len(banco_frases)} disponibles restantes)")

                        if nueva_url:
                            cuenta = marcar_publicacion(cuenta, producto, "publicado", nueva_url, titulo_usado=titulo, descripcion_usada=descripcion, max_reintentos=args.max_reintentos)
                            ok_count += 1
                            fail_count -= 1
                        else:
                            cuenta = marcar_publicacion(cuenta, producto, "fallido", titulo_usado=titulo, descripcion_usada=descripcion, error="Fallo en reintento automático", max_reintentos=args.max_reintentos)
                            if await detectar_cloudflare(page):
                                print(f"  🛑 Cloudflare en reintento. Deteniendo.")
                                guardar_cuenta(args.email, cuenta)
                                break

                        guardar_cuenta(args.email, cuenta)

                        if j < len(reintentables) - 1:
                            espera = random.uniform(PAUSA_ENTRE_ANUNCIOS[0], PAUSA_ENTRE_ANUNCIOS[1])
                            print(f"\n  ⏳ Pausa: {espera:.0f}s")
                            await asyncio.sleep(espera)

    else:
        # Modo preview
        ok_count = 0
        fail_count = 0
        banco_preview = list(banco_frases)  # Copia para previsualización sin alterar el banco
        for i, pub in enumerate(pendientes):
            producto = pub["producto"]
            imagenes = pub.get("imagenes_usadas", [])
            desc_archivo = pub.get("descripcion_usada", "?")
            datos = cargar_producto(producto)
            nombres = parsear_nombres_producto(datos.get("nombre", producto) if datos else producto)
            titulo = pub.get("titulo_usado") or nombres[0]
            precio = datos.get("precio", "?") if datos else "?"
            moneda = datos.get("moneda", "") if datos else ""
            es_fallido = pub.get("estado") == "fallido"
            tag_preview = f" [REINTENTO #{pub.get('intentos', 1) + 1}]" if es_fallido else ""

            if args.sin_descripcion:
                desc_mostrar = "[SIN DESCRIPCIÓN]"
            elif args.descripciones_aleatorias:
                try:
                    ejemplo, _ = obtener_siguiente_descripcion_aleatoria(banco_preview)
                except SinFrasesDisponiblesError as e:
                    print(f"\n❌ Error: {e} en {FRASES_CIERRE_RUTA}.")
                    sys.exit(1)
                desc_mostrar = f"[ALEATORIA]: \"{ejemplo}\""
            else:
                desc_mostrar = desc_archivo

            info_nombres = f" [de {len(nombres)} nombres: {', '.join(nombres)}]" if len(nombres) > 1 else ""
            print(f"  [{i+1:3d}] {producto:25s} {precio} {moneda}{tag_preview}")
            print(f"        🏷️ Título: \"{titulo}\"{info_nombres}")
            print(f"        🖼️ {len(imagenes)} foto(s)  📝 {desc_mostrar}")
            ok_count += 1

        fail_count = 0

    # Resumen final
    print(f"\n{'═' * 65}")
    print(f"  📊 RESUMEN FINAL")
    print(f"{'═' * 65}")
    print(f"  ✅ Publicados: {ok_count}")
    print(f"  ❌ Fallidos:   {fail_count}")

    cuenta_final = cargar_cuenta(args.email)
    pubs_final = cuenta_final.get("publicaciones", [])
    total_pendientes = len([p for p in pubs_final if p.get("estado") == "pendiente"])
    total_fallidos_recup = len([
        p for p in pubs_final
        if p.get("estado") == "fallido" and p.get("intentos", 1) < (1 + args.max_reintentos)
    ])
    total_definitivos = len([
        p for p in pubs_final
        if p.get("estado") == "fallido_definitivo" or (p.get("estado") == "fallido" and p.get("intentos", 1) >= (1 + args.max_reintentos))
    ])

    print(f"  📋 Pendientes nuevos:     {total_pendientes}")
    if total_fallidos_recup:
        print(f"  🔄 Fallidos recuperables: {total_fallidos_recup} (vuelve a correr el comando para reintentar)")
    if total_definitivos:
        print(f"  🛑 Fallidos definitivos:  {total_definitivos} (límite de reintentos alcanzado)")
    print(f"{'═' * 65}\n")


if __name__ == "__main__":
    asyncio.run(main())
