import asyncio
import os
import re
import time
from urllib.parse import unquote, urlparse

import requests
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Error: Falta el secreto TELEGRAM_BOT_TOKEN en GitHub")

# Tiempo encendido por ejecución (17000 s ≈ 4h 43m; GitHub corta a las 6h)
RUN_DURATION_SECONDS = int(os.environ.get("RUN_DURATION_SECONDS", "17000"))

CARPETA_TEMP = "descargas"
TAMANO_PARTE = 45 * 1024 * 1024  # 45 MB
os.makedirs(CARPETA_TEMP, exist_ok=True)

# Espera entre partes para evitar FloodWait de Telegram
PAUSA_ENTRE_PARTES = 1.5


def limpiar_nombre(nombre: str) -> str:
    nombre = unquote(nombre).strip() or "archivo_descargado"
    nombre = re.sub(r'[\\/*?:"<>|\r\n]', "_", nombre)
    return nombre[:150]


def obtener_nombre(url: str, headers: dict) -> str:
    cd = headers.get("Content-Disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
    if m:
        return limpiar_nombre(m.group(1))
    ruta = urlparse(url).path
    base = os.path.basename(ruta)
    if not base or "." not in base:
        base = (base or "archivo_descargado") + ".bin"
    return limpiar_nombre(base)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "¡Hola! Soy @wichy_bot. Envíame un enlace (http:// o https://) y descargaré el archivo.\n"
        "Si supera 45 MB, lo enviaré dividido en partes (.part001, .part002...)."
    )


async def manejar_enlace(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = (update.message.text or "").strip()
    if not re.match(r"^https?://", url):
        await update.message.reply_text(
            "❌ Eso no parece un enlace válido. Debe empezar con http:// o https://"
        )
        return

    estado = await update.message.reply_text("⏳ Conectando con el enlace...")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    inicio = time.time()
    total_enviado = 0
    indice = 1

    try:
        with requests.get(url, stream=True, headers=headers, timeout=(20, 120)) as r:
            r.raise_for_status()
            nombre_base = obtener_nombre(url, r.headers)
            tamano_total = int(r.headers.get("Content-Length", 0) or 0)
            tamano_mb = f"{tamano_total / (1024*1024):.1f} MB" if tamano_total else "desconocido"
            await estado.edit_text(f"⬇️ Descargando: {nombre_base} ({tamano_mb})...")

            buffer = bytearray()
            for bloque in r.iter_content(chunk_size=1024 * 512):  # bloques de 512 KB
                if not bloque:
                    continue
                buffer.extend(bloque)

                while len(buffer) >= TAMANO_PARTE:
                    parte_bytes = bytes(buffer[:TAMANO_PARTE])
                    del buffer[:TAMANO_PARTE]
                    await enviar_parte(
                        update, nombre_base, indice, parte_bytes,
                        tamano_total, total_enviado
                    )
                    total_enviado += len(parte_bytes)
                    indice += 1
                    await asyncio.sleep(PAUSA_ENTRE_PARTES)

                    # Si el bot está por apagarse, avisar
                    if time.time() - inicio > RUN_DURATION_SECONDS - 60:
                        await update.message.reply_text(
                            "⚠️ El bot está por apagarse en este ciclo. Envía el enlace de nuevo cuando vuelva a estar activo para continuar."
                        )
                        return

            # Enviar el resto final (última parte)
            if buffer:
                parte_bytes = bytes(buffer)
                buffer.clear()
                await enviar_parte(
                    update, nombre_base, indice, parte_bytes,
                    tamano_total, total_enviado
                )
                total_enviado += len(parte_bytes)
                indice += 1

        if indice == 2:
            await update.message.reply_text("✅ Archivo enviado completo.")
        else:
            total_partes = indice - 1
            await update.message.reply_text(
                f"✅ ¡Listo! Enviadas {total_partes} partes de {nombre_base}.\n\n"
                f"Para unirlas en Linux/Mac (dentro de la carpeta):\n"
                f"cat '{nombre_base}.part'* > '{nombre_base}'\n\n"
                f"En Windows (CMD):\n"
                f"copy /b \"{nombre_base}.part*\" \"{nombre_base}\""
            )

    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def enviar_parte(update, nombre_base, indice, datos: bytes, tamano_total, enviado_antes):
    nombre_parte = f"{nombre_base}.part{indice:03d}"
    ruta_parte = os.path.join(CARPETA_TEMP, nombre_parte)

    with open(ruta_parte, "wb") as f:
        f.write(datos)

    try:
        if tamano_total:
            porcentaje = int(((enviado_antes + len(datos)) / tamano_total) * 100)
            texto = f"📤 Enviando {nombre_parte} ({porcentaje}%)..."
        else:
            texto = f"📤 Enviando {nombre_parte}..."
        await update.message.reply_text(texto)

        with open(ruta_parte, "rb") as archivo:
            await update.message.reply_document(
                document=archivo,
                filename=nombre_parte,
                caption=f"{nombre_parte}",
                write_timeout=600,
            )
    finally:
        if os.path.exists(ruta_parte):
            try:
                os.remove(ruta_parte)
            except OSError:
                pass


async def main():
    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(180)
        .write_timeout(600)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, manejar_enlace))

    await app.initialize()
    await app.start()
    if app.updater is None:
        raise RuntimeError("Updater no inicializado")

    await app.updater.start_polling(drop_pending_updates=False)
    print(f"Bot @wichy_bot iniciado. Se detendrá en {RUN_DURATION_SECONDS} s.", flush=True)

    try:
        await asyncio.sleep(RUN_DURATION_SECONDS)
    finally:
        print("Deteniendo bot limpiamente...", flush=True)
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
