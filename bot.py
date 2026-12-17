import asyncio
import os
import re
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

# --- CONFIGURACIÓN ---
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Error: Falta el secreto TELEGRAM_BOT_TOKEN en GitHub")

# Tiempo que el bot permanece encendido por ejecución (segundos)
# 17000 s = ~4h 43m. El cron se dispara cada 5 horas.
RUN_DURATION_SECONDS = int(os.environ.get("RUN_DURATION_SECONDS", "17000"))

CARPETA_DESCARGAS = "descargas"
TAMANO_PARTE = 45 * 1024 * 1024  # 45 MB (límite bot normal: 50 MB)

os.makedirs(CARPETA_DESCARGAS, exist_ok=True)


def limpiar_nombre(nombre: str) -> str:
    nombre = unquote(nombre).strip() or "archivo_descargado"
    nombre = re.sub(r'[\\/*?:"<>|\r\n]', "_", nombre)
    return nombre[:180]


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


def descargar(url: str):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    with requests.get(url, stream=True, headers=headers, timeout=(15, 60)) as r:
        r.raise_for_status()
        nombre = obtener_nombre(url, r.headers)
        ruta = os.path.join(CARPETA_DESCARGAS, nombre)
        with open(ruta, "wb") as f:
            for bloque in r.iter_content(chunk_size=1024 * 1024):
                if bloque:
                    f.write(bloque)
    return nombre, ruta


def partir_archivo(ruta: str, nombre: str):
    partes = []
    with open(ruta, "rb") as original:
        indice = 1
        while True:
            bloque = original.read(TAMANO_PARTE)
            if not bloque:
                break
            nombre_parte = f"{nombre}.part{indice:03d}"
            ruta_parte = os.path.join(CARPETA_DESCARGAS, nombre_parte)
            with open(ruta_parte, "wb") as parte:
                parte.write(bloque)
            partes.append((nombre_parte, ruta_parte))
            indice += 1
    return partes


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "¡Hola! Soy @wichy_bot. Envíame un enlace (http:// o https://) y descargaré el archivo.\n"
        "Si supera 45 MB, lo enviaré dividido en partes."
    )


async def manejar_enlace(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = (update.message.text or "").strip()
    if not re.match(r"^https?://", url):
        await update.message.reply_text(
            "❌ Eso no parece un enlace válido. Debe empezar con http:// o https://"
        )
        return

    estado = await update.message.reply_text("⏳ Descargando archivo...")
    ruta = None
    partes = []

    try:
        nombre, ruta = await asyncio.to_thread(descargar, url)
        tamano = os.path.getsize(ruta)
        tamano_mb = tamano / (1024 * 1024)
        await estado.edit_text(f"✅ Descargado: {nombre} ({tamano_mb:.1f} MB)")

        if tamano <= TAMANO_PARTE:
            await update.message.reply_text("📤 Enviando archivo completo...")
            with open(ruta, "rb") as archivo:
                await update.message.reply_document(
                    document=archivo,
                    filename=nombre,
                    caption=f"Archivo: {nombre}",
                    write_timeout=600,
                )
        else:
            await update.message.reply_text(
                f"📦 Pesa {tamano_mb:.1f} MB. Lo divido en partes de 45 MB..."
            )
            partes = await asyncio.to_thread(partir_archivo, ruta, nombre)
            total = len(partes)

            for i, (nombre_parte, ruta_parte) in enumerate(partes, 1):
                await update.message.reply_text(
                    f"📤 Enviando parte {i}/{total}: {nombre_parte}"
                )
                with open(ruta_parte, "rb") as archivo_parte:
                    await update.message.reply_document(
                        document=archivo_parte,
                        filename=nombre_parte,
                        caption=f"Parte {i}/{total} de {nombre}",
                        write_timeout=600,
                    )

            await update.message.reply_text(
                f"✅ ¡Listo! Enviadas {total} partes.\n\n"
                f"Para unirlas en Linux:\ncat '{nombre}.part'* > '{nombre}'\n\n"
                f"En Windows (CMD):\ncopy /b \"{nombre}.part*\" \"{nombre}\""
            )

    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")
    finally:
        if ruta and os.path.exists(ruta):
            try:
                os.remove(ruta)
            except OSError:
                pass
        for _, ruta_parte in partes:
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
        .read_timeout(120)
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
    print(
        f"Bot @wichy_bot iniciado. Se detendrá automáticamente en {RUN_DURATION_SECONDS} segundos.",
        flush=True,
    )

    try:
        await asyncio.sleep(RUN_DURATION_SECONDS)
    finally:      
        print("Deteniendo bot limpiamente...", flush=True)
        await app.updater.stop()
        await app.stop()
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
