import asyncio
import base64
import html
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import requests
import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================
# CONFIGURACIÓN Y LÍMITES
# =========================
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_IDS_RAW = os.environ.get("ADMIN_IDS", os.environ.get("ALLOWED_USER_IDS", "")).strip()
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GH_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GH_REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
GH_BRANCH = os.environ.get("GITHUB_BRANCH", "main").strip()
RUN_DURATION_SECONDS = int(os.environ.get("RUN_DURATION_SECONDS", "17000"))
TZ_NAME = os.environ.get("TZ_NAME", "America/Havana")

if not TOKEN:
    raise SystemExit("Error: Falta TELEGRAM_BOT_TOKEN en GitHub Secrets")

ADMIN_IDS = {int(x.strip()) for x in ADMIN_IDS_RAW.split(",") if x.strip().isdigit()}

CARPETA_TEMP = "descargas"
os.makedirs(CARPETA_TEMP, exist_ok=True)

STATE_FILE = "bot_state.json"
MAX_PART_MB = 45
PART_SIZE_OPTIONS = [20, 30, 40, 45]
MAX_PARTES_POR_ARCHIVO = 120
PAUSA_ENTRE_PARTES = 1.5
MARGEN_APAGADO_SEG = 240

INICIO_BOT = time.time()
SHUTDOWN_TS = INICIO_BOT + RUN_DURATION_SECONDS

REDES_SOPORTADAS = (
    "youtube.com", "youtu.be", "tiktok.com", "instagram.com",
    "twitter.com", "x.com", "facebook.com", "fb.watch",
    "soundcloud.com", "vimeo.com", "twitch.tv"
)

EXTENSIONES_CODIGO = {
    "py", "js", "ts", "html", "htm", "css", "json", "csv", "xml",
    "sh", "bash", "sql", "md", "txt", "yml", "yaml", "c", "cpp",
    "h", "hpp", "java", "php", "rb", "go", "rs", "ini", "conf",
    "bat", "ps1", "env", "toml", "dockerfile"
}
LENGUAJE_A_EXT = {
    "python": "py", "py": "py",
    "javascript": "js", "js": "js", "node": "js",
    "typescript": "ts", "ts": "ts",
    "html": "html", "htm": "html",
    "css": "css",
    "json": "json",
    "csv": "csv",
    "xml": "xml",
    "bash": "sh", "shell": "sh", "sh": "sh",
    "sql": "sql",
    "markdown": "md", "md": "md",
    "yaml": "yml", "yml": "yml",
    "c": "c", "cpp": "cpp", "c++": "cpp",
    "java": "java", "php": "php", "go": "go", "rust": "rs",
}

# =========================
# ESTADO PERSISTENTE
# =========================
class StateStore:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.sha = None
        self.data = {
            "access_mode": "private",
            "approved_users": {},
            "pending_users": {},
            "blocked_users": {},
            "part_size_mb": 45,
            "ai_modes": {},
            "audio_mode": "texto",  # "texto" o "letra"
        }
        self.load_sync()

    def load_sync(self):
        if GH_TOKEN and GH_REPO:
            try:
                url = f"https://api.github.com/repos/{GH_REPO}/contents/{STATE_FILE}"
                headers = {
                    "Authorization": f"Bearer {GH_TOKEN}",
                    "Accept": "application/vnd.github+json",
                }
                r = requests.get(url, headers=headers, timeout=20)
                if r.status_code == 200:
                    j = r.json()
                    self.sha = j.get("sha")
                    content = base64.b64decode(j.get("content", "")).decode("utf-8")
                    loaded = json.loads(content)
                    if isinstance(loaded, dict):
                        self.data.update(loaded)
                    return
            except Exception as e:
                print(f"[state] No se pudo leer de GitHub: {e}", flush=True)

        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.data.update(loaded)
            except Exception:
                pass

    def save_sync(self):
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[state] Error local: {e}", flush=True)

        if GH_TOKEN and GH_REPO:
            try:
                url = f"https://api.github.com/repos/{GH_REPO}/contents/{STATE_FILE}"
                headers = {
                    "Authorization": f"Bearer {GH_TOKEN}",
                    "Accept": "application/vnd.github+json",
                }
                content_b64 = base64.b64encode(
                    json.dumps(self.data, ensure_ascii=False, indent=2).encode("utf-8")
                ).decode("utf-8")
                payload = {
                    "message": "chore: actualizar estado del bot",
                    "content": content_b64,
                    "branch": GH_BRANCH,
                }
                if self.sha:
                    payload["sha"] = self.sha
                r = requests.put(url, headers=headers, json=payload, timeout=20)
                if r.status_code in (200, 201):
                    self.sha = r.json().get("content", {}).get("sha", self.sha)
                elif r.status_code == 409:
                    r2 = requests.get(url, headers=headers, timeout=20)
                    if r2.status_code == 200:
                        self.sha = r2.json().get("sha")
                        payload["sha"] = self.sha
                        requests.put(url, headers=headers, json=payload, timeout=20)
            except Exception as e:
                print(f"[state] Error GitHub: {e}", flush=True)

    async def save(self):
        async with self.lock:
            await asyncio.to_thread(self.save_sync)

    def is_admin(self, uid: int) -> bool:
        return uid in ADMIN_IDS

    def is_blocked(self, uid: int) -> bool:
        return str(uid) in self.data.get("blocked_users", {})

    def is_allowed(self, uid: int) -> bool:
        if self.is_admin(uid):
            return True
        if self.is_blocked(uid):
            return False
        if self.data.get("access_mode") == "open":
            return True
        return str(uid) in self.data.get("approved_users", {})

    def get_part_mb(self) -> int:
        try:
            v = int(self.data.get("part_size_mb", 45))
        except Exception:
            v = 45
        return max(10, min(MAX_PART_MB, v))

    def get_ai_mode(self, uid: int) -> str:
        return self.data.get("ai_modes", {}).get(str(uid), "coding")

    def set_ai_mode(self, uid: int, mode: str):
        self.data.setdefault("ai_modes", {})[str(uid)] = mode

    def get_audio_mode(self) -> str:
        return self.data.get("audio_mode", "texto")

    def toggle_audio_mode(self) -> str:
        cur = self.get_audio_mode()
        nxt = "letra" if cur == "texto" else "texto"
        self.data["audio_mode"] = nxt
        return nxt


state = StateStore()

# =========================
# UTILIDADES
# =========================
def esc(t) -> str:
    return html.escape(str(t or ""))


def barra(pct: int, n: int = 10) -> str:
    pct = max(0, min(100, int(pct)))
    llenos = round(pct * n / 100)
    return "▰" * llenos + "▱" * (n - llenos)


def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    if n <= 0:
        return "0 B"
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_dur(sec) -> str:
    try:
        sec = int(max(0, sec))
    except Exception:
        return "?"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} h {m} min {s} s"
    if m:
        return f"{m} min {s} s"
    return f"{s} s"


def restante_ciclo() -> int:
    return max(0, int(SHUTDOWN_TS - time.time()))


def hora_local_y_utc(ts: float) -> str:
    try:
        tz = ZoneInfo(TZ_NAME)
    except Exception:
        tz = timezone.utc
    dt_local = datetime.fromtimestamp(ts, tz=tz)
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    return f"{dt_local.strftime('%H:%M')} ({TZ_NAME}) · {dt_utc.strftime('%H:%M')} UTC"


def proximo_encendido_aprox() -> str:
    now_utc = datetime.fromtimestamp(max(time.time(), SHUTDOWN_TS), tz=timezone.utc)
    slots = [0, 5, 10, 15, 20]
    for day_offset in range(0, 3):
        base = now_utc.replace(minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
        for h in slots:
            cand = base.replace(hour=h)
            if cand.timestamp() > SHUTDOWN_TS:
                return hora_local_y_utc(cand.timestamp())
    return "?"


def limpiar_nombre(nombre: str) -> str:
    nombre = unquote(nombre or "").strip() or "archivo_descargado"
    nombre = re.sub(r'[\\/*?:"<>|\r\n]', "_", nombre)
    return nombre[:150]


def obtener_nombre_desde_url(url: str, headers: dict) -> str:
    cd = headers.get("Content-Disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
    if m:
        return limpiar_nombre(m.group(1))
    base = os.path.basename(urlparse(url).path)
    if not base or "." not in base:
        base = (base or "archivo_descargado") + ".bin"
    return limpiar_nombre(base)


def es_url_red_social(url: str) -> bool:
    dominio = urlparse(url).netloc.lower()
    return any(d in dominio for d in REDES_SOPORTADAS)


def limpiar_temporales():
    try:
        for f in os.listdir(CARPETA_TEMP):
            ruta = os.path.join(CARPETA_TEMP, f)
            if os.path.isfile(ruta):
                try:
                    os.remove(ruta)
                except OSError:
                    pass
    except Exception:
        pass


# =========================
# CONTROL DE TAREAS
# =========================
heavy_lock = asyncio.Lock()
active_task = {
    "running": False,
    "user_id": None,
    "tipo": None,
    "cancel": False,
    "label": "",
}
pending_sessions = {}
historial_ia = {}


def tarea_ocupada() -> bool:
    return active_task["running"]


# =========================
# MOTORES IA DISPONIBLES
# =========================
def motores_chat_disponibles():
    motores = []
    if DEEPSEEK_API_KEY:
        motores.append("DeepSeek")
    if GH_TOKEN:
        motores.append("GitHub Models")
    if GEMINI_API_KEY:
        motores.append("Gemini")
    if GROQ_API_KEY:
        motores.append("Groq")
    return motores


def motores_audio_disponibles():
    motores = []
    if GEMINI_API_KEY:
        motores.append("Gemini Audio")
    motores.append("Whisper Local")
    if GROQ_API_KEY:
        motores.append("Groq Whisper")
    return motores


# =========================
# TECLADOS / MENÚS
# =========================
def kb_menu(uid: int):
    part = state.get_part_mb()
    mode = state.get_ai_mode(uid)
    ai_label = "🧠 IA: Código" if mode == "coding" else "💬 IA: General"
    audio_lbl = "🎵 Modo: Letra" if state.get_audio_mode() == "letra" else "📝 Modo: Texto"
    rows = [
        [
            InlineKeyboardButton("📥 Descargar", callback_data="menu:descargar"),
            InlineKeyboardButton("🎙️ Transcribir", callback_data="menu:audio"),
        ],
        [
            InlineKeyboardButton(ai_label, callback_data="menu:ia"),
            InlineKeyboardButton("🕒 Ciclo y Estado", callback_data="menu:estado"),
        ],
        [
            InlineKeyboardButton(f"📦 Parte: {part} MB", callback_data="menu:ajustes"),
            InlineKeyboardButton(audio_lbl, callback_data="settings:audio_toggle"),
        ],
    ]
    if state.is_admin(uid):
        rows.append([InlineKeyboardButton("🛡️ Panel Admin / Accesos", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def kb_volver(uid: int):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Volver al menú", callback_data="menu:home")]
    ])


def kb_ajustes(uid: int):
    part = state.get_part_mb()
    fila_tam = [
        InlineKeyboardButton(
            f"{'✅ ' if p == part else ''}{p} MB",
            callback_data=f"settings:size:{p}"
        )
        for p in PART_SIZE_OPTIONS
    ]
    mode = state.get_ai_mode(uid)
    fila_ia = [
        InlineKeyboardButton(
            f"{'✅ ' if mode == 'coding' else ''}🧠 Código",
            callback_data="settings:ai:coding"
        ),
        InlineKeyboardButton(
            f"{'✅ ' if mode == 'general' else ''}💬 General",
            callback_data="settings:ai:general"
        ),
    ]
    audio_lbl = "🎵 Letra" if state.get_audio_mode() == "letra" else "📝 Texto"
    return InlineKeyboardMarkup([
        fila_tam,
        fila_ia,
        [InlineKeyboardButton(f"🎙️ Salida audio: {audio_lbl}", callback_data="settings:audio_toggle")],
        [InlineKeyboardButton("🧹 Limpiar contexto IA", callback_data="settings:clear_ctx")],
        [InlineKeyboardButton("⬅️ Volver al menú", callback_data="menu:home")],
    ])


def kb_cancelar_tarea():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 Cancelar tarea", callback_data="task:cancel")]
    ])


def kb_admin_panel():
    mode = state.data.get("access_mode", "private")
    toggle_txt = "🔒 Modo Privado (actual)" if mode == "private" else "🌐 Modo Público (actual)"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle_txt, callback_data="admin:mode:toggle")],
        [InlineKeyboardButton("🔄 Ver solicitudes y lista", callback_data="admin:list")],
        [InlineKeyboardButton("⬅️ Volver al menú", callback_data="menu:home")],
    ])


# =========================
# TEXTOS DE ESTADO
# =========================
def texto_estado(uid: int) -> str:
    elapsed = int(time.time() - INICIO_BOT)
    rest = restante_ciclo()
    pct = int(elapsed * 100 / max(1, RUN_DURATION_SECONDS))
    shut_str = hora_local_y_utc(SHUTDOWN_TS)
    next_str = proximo_encendido_aprox()
    uso = shutil.disk_usage(".")
    part = state.get_part_mb()
    mode_acceso = "🔒 Privado" if state.data.get("access_mode") == "private" else "🌐 Público"
    motores = ", ".join(motores_chat_disponibles()) or "❌ Ninguno"
    motores_a = ", ".join(motores_audio_disponibles())
    lock_txt = "🔴 Ocupado" if tarea_ocupada() else "🟢 Libre"
    return (
        f"🕒 <b>Ciclo y Estado del Bot</b>\n\n"
        f"⏱️ <b>Encendido hace:</b> {fmt_dur(elapsed)}\n"
        f"🛑 <b>Se apaga en:</b> {fmt_dur(rest)}\n"
        f"📅 <b>Hora de apagado:</b> {shut_str}\n"
        f"🚀 <b>Próximo encendido aprox.:</b> {next_str}\n\n"
        f"📊 <b>Consumo del ciclo:</b>\n"
        f"<code>{barra(pct)} {pct}%</code>\n"
        f"({fmt_dur(elapsed)} de {fmt_dur(RUN_DURATION_SECONDS)})\n\n"
        f"💾 <b>Disco libre:</b> {fmt_bytes(uso.free)}\n"
        f"📦 <b>Tamaño de parte:</b> {part} MB (máx. {MAX_PART_MB} MB)\n"
        f"🧩 <b>Máx. partes por archivo:</b> {MAX_PARTES_POR_ARCHIVO}\n"
        f"🛡️ <b>Acceso:</b> {mode_acceso}\n"
        f"🧠 <b>IA Chat:</b> {motores}\n"
        f"🎙️ <b>IA Audio:</b> {motores_a}\n"
        f"⚙️ <b>Motor tareas:</b> {lock_txt}"
    )


def texto_menu(uid: int) -> str:
    mode = state.get_ai_mode(uid)
    ia_txt = "🧠 Enfoque Programación" if mode == "coding" else "💬 Enfoque General"
    audio_txt = "🎵 Letra" if state.get_audio_mode() == "letra" else "📝 Texto"
    return (
        f"👋 <b>@wichy_bot</b> — Asistente y Descargador\n\n"
        f"Elige una opción o envíame directamente:\n"
        f"• 🔗 Un enlace directo o de YouTube/redes para descargar.\n"
        f"• 🎙️ Una nota de voz/audio para transcribir a .txt.\n"
        f"• 💬 Pregúntame código o pide archivos con extensión (.py, .html, .js...).\n\n"
        f"<b>Configuración actual:</b>\n"
        f"📦 Parte: <b>{state.get_part_mb()} MB</b>\n"
        f"🤖 IA: <b>{ia_txt}</b>\n"
        f"🎙️ Audio: <b>{audio_txt}</b>"
    )


# =========================
# CONTROL DE ACCESO
# =========================
async def notificar_admins_solicitud(context: ContextTypes.DEFAULT_TYPE, user):
    texto = (
        f"🔔 <b>Nueva solicitud de acceso</b>\n"
        f"👤 Nombre: {esc(user.full_name)}\n"
        f"🆔 ID: <code>{user.id}</code>\n"
        f"🔗 Usuario: @{esc(user.username or 'sin_usuario')}"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Aprobar", callback_data=f"admin:approve:{user.id}"),
        InlineKeyboardButton("❌ Rechazar", callback_data=f"admin:reject:{user.id}"),
    ], [
        InlineKeyboardButton("🚫 Bloquear", callback_data=f"admin:block:{user.id}")
    ]])
    for aid in ADMIN_IDS:
        try:
            await context.bot.send_message(aid, texto, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass


async def verificar_acceso(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user:
        return False
    if state.is_allowed(user.id):
        return True

    if state.is_blocked(user.id):
        if update.callback_query:
            await update.callback_query.answer("🚫 Estás bloqueado.", show_alert=True)
        elif update.message:
            await update.message.reply_text("🚫 Estás bloqueado para usar este bot.")
        return False

    pendientes = state.data.setdefault("pending_users", {})
    if str(user.id) not in pendientes:
        pendientes[str(user.id)] = {
            "username": user.username or "",
            "name": user.full_name or "",
        }
        await state.save()
        await notificar_admins_solicitud(context, user)

    texto = (
        f"🔒 <b>Acceso restringido</b>\n\n"
        f"Tu ID de Telegram es: <code>{user.id}</code>\n"
        f"He enviado una solicitud al administrador. Cuando la apruebe podrás usar el bot."
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(texto, parse_mode="HTML")
    elif update.message:
        await update.message.reply_text(texto, parse_mode="HTML")
    return False


# =========================
# COMANDOS
# =========================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    await update.message.reply_text(
        texto_menu(update.effective_user.id),
        parse_mode="HTML",
        reply_markup=kb_menu(update.effective_user.id)
    )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    rol = "👑 Administrador" if state.is_admin(user.id) else (
        "✅ Autorizado" if state.is_allowed(user.id) else "⏳ Pendiente / Restringido"
    )
    await update.message.reply_text(
        f"🪪 <b>Tu ID de Telegram:</b> <code>{user.id}</code>\n"
        f"👤 <b>Rol:</b> {rol}\n\n"
        f"Usa este ID en GitHub Secrets como <code>ADMIN_IDS</code> si eres el dueño.",
        parse_mode="HTML"
    )


async def cmd_estado(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    await update.message.reply_text(
        texto_estado(update.effective_user.id),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Actualizar", callback_data="status:refresh")],
            [InlineKeyboardButton("⬅️ Menú", callback_data="menu:home")]
        ])
    )


async def cmd_ajustes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    await update.message.reply_text(
        f"⚙️ <b>Ajustes</b>\n\n"
        f"📦 Tamaño de parte (máx. {MAX_PART_MB} MB)\n"
        f"🤖 Modo de IA\n"
        f"🎙️ Salida de audio: <b>{'Letra' if state.get_audio_mode() == 'letra' else 'Texto'}</b>",
        parse_mode="HTML",
        reply_markup=kb_ajustes(update.effective_user.id)
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    if not state.is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ Solo el administrador puede usar este panel.")
        return
    await update.message.reply_text(
        "🛡️ <b>Panel de Administración y Accesos</b>",
        parse_mode="HTML",
        reply_markup=kb_admin_panel()
    )


async def cmd_ia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    pregunta = " ".join(context.args).strip()
    if not pregunta:
        await update.message.reply_text(
            "🧠 Envíame tu pregunta, código o pídeme un archivo con su extensión.\n"
            "Ejemplos:\n"
            "• <code>Hazme un script en Python que... y mándalo como .py</code>\n"
            "• <code>Genera un index.html con estilo moderno</code>\n"
            "• <code>Corrige este error: ...</code>",
            parse_mode="HTML"
        )
        return
    await responder_ia(update, update.effective_user.id, pregunta)


async def cmd_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    url = " ".join(context.args).strip()
    if not url or not re.match(r"^https?://", url):
        await update.message.reply_text(
            "🎙️ Envíame una nota de voz/audio o usa:\n<code>/audio https://youtu.be/...</code>",
            parse_mode="HTML"
        )
        return
    await procesar_audio_url(update, context, url)


async def cmd_cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if active_task["running"]:
        active_task["cancel"] = True
        await update.message.reply_text("🛑 Cancelando tarea en curso...")
    else:
        await update.message.reply_text("✅ No hay ninguna tarea activa.")


async def cmd_aprobar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not state.is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("Uso: /aprobar 123456789")
        return
    uid = context.args[0].strip()
    p = state.data.get("pending_users", {}).pop(uid, {"name": "Usuario", "username": ""})
    state.data.setdefault("approved_users", {})[uid] = p
    state.data.setdefault("blocked_users", {}).pop(uid, None)
    await state.save()
    await update.message.reply_text(f"✅ Usuario <code>{uid}</code> aprobado.", parse_mode="HTML")


async def cmd_revocar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not state.is_admin(update.effective_user.id):
        return
    if not context.args:
        await update.message.reply_text("Uso: /revocar 123456789")
        return
    uid = context.args[0].strip()
    state.data.get("approved_users", {}).pop(uid, None)
    await state.save()
    await update.message.reply_text(f"🚫 Acceso revocado a <code>{uid}</code>.", parse_mode="HTML")


# =========================
# BOTONES / CALLBACKS
# =========================
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = update.effective_user
    data = q.data or ""

    if data == "task:cancel":
        if active_task["running"]:
            active_task["cancel"] = True
            await q.answer("Cancelando...", show_alert=False)
        else:
            await q.answer("No hay tarea activa", show_alert=False)
        return

    await q.answer()

    if not await verificar_acceso(update, context):
        return

    if data == "menu:home":
        await q.edit_message_text(texto_menu(user.id), parse_mode="HTML", reply_markup=kb_menu(user.id))
        return

    if data == "menu:descargar":
        await q.edit_message_text(
            "📥 <b>Descargar archivo</b>\n\n"
            "Envíame un enlace directo o de YouTube/redes.\n"
            f"Tamaño actual de parte: <b>{state.get_part_mb()} MB</b>.\n"
            "Cada parte se envía y se borra del servidor al instante.",
            parse_mode="HTML",
            reply_markup=kb_volver(user.id)
        )
        return

    if data == "menu:audio":
        modo = "🎵 Letra" if state.get_audio_mode() == "letra" else "📝 Texto"
        await q.edit_message_text(
            f"🎙️ <b>Transcribir audio</b> ({modo})\n\n"
            "Envíame una nota de voz, un archivo de audio (3 min o más) o un enlace con /audio URL.\n"
            "Recibirás el texto y el archivo <b>.txt</b>.",
            parse_mode="HTML",
            reply_markup=kb_volver(user.id)
        )
        return

    if data == "menu:ia":
        mode = state.get_ai_mode(user.id)
        await q.edit_message_text(
            f"🧠 <b>Modo IA</b> ({'🧠 Código' if mode == 'coding' else '💬 General'})\n\n"
            "Escríbeme tu duda o pídeme un archivo con su extensión "
            "(ej. <code>hazme un script .py</code>, <code>un .html</code>, <code>un .json</code>).",
            parse_mode="HTML",
            reply_markup=kb_volver(user.id)
        )
        return

    if data in ("menu:estado", "status:refresh"):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔄 Actualizar", callback_data="status:refresh")],
            [InlineKeyboardButton("⬅️ Menú", callback_data="menu:home")]
        ])
        try:
            await q.edit_message_text(texto_estado(user.id), parse_mode="HTML", reply_markup=kb)
        except BadRequest:
            pass
        return

    if data == "menu:ajustes":
        await q.edit_message_text(
            f"⚙️ <b>Ajustes</b>\n\n📦 Tamaño de parte (máx. {MAX_PART_MB} MB)\n🤖 Modo de IA\n🎙️ Salida de audio",
            parse_mode="HTML",
            reply_markup=kb_ajustes(user.id)
        )
        return

    if data.startswith("settings:size:"):
        mb = int(data.split(":")[-1])
        mb = max(10, min(MAX_PART_MB, mb))
        state.data["part_size_mb"] = mb
        await state.save()
        await q.edit_message_text(
            f"⚙️ <b>Ajustes</b>\n\n✅ Tamaño de parte: <b>{mb} MB</b>.\n🧩 Máx. partes: <b>{MAX_PARTES_POR_ARCHIVO}</b>.",
            parse_mode="HTML",
            reply_markup=kb_ajustes(user.id)
        )
        return

    if data.startswith("settings:ai:"):
        mode = data.split(":")[-1]
        if mode not in ("coding", "general"):
            mode = "coding"
        state.set_ai_mode(user.id, mode)
        await state.save()
        await q.edit_message_text(
            f"⚙️ <b>Ajustes</b>\n\n✅ Modo IA: <b>{'🧠 Código' if mode == 'coding' else '💬 General'}</b>.",
            parse_mode="HTML",
            reply_markup=kb_ajustes(user.id)
        )
        return

    if data == "settings:audio_toggle":
        nxt = state.toggle_audio_mode()
        await state.save()
        await q.answer(f"🎙️ Modo audio: {'Letra' if nxt == 'letra' else 'Texto'}", show_alert=False)
        await q.edit_message_text(
            f"⚙️ <b>Ajustes</b>\n\n🎙️ Salida de audio: <b>{'🎵 Letra' if nxt == 'letra' else '📝 Texto'}</b>.",
            parse_mode="HTML",
            reply_markup=kb_ajustes(user.id)
        )
        return

    if data == "settings:clear_ctx":
        historial_ia.pop(user.id, None)
        await q.answer("🧹 Contexto de IA borrado", show_alert=True)
        return

    if data.startswith("ia:quick:"):
        accion = data.split(":")[-1]
        hist = historial_ia.get(user.id, [])
        last_assistant = next((m["content"] for m in reversed(hist) if m["role"] == "assistant"), None)
        if not last_assistant:
            await q.answer("No hay respuesta previa para analizar.", show_alert=True)
            return
        prompt_map = {
            "explicar": "Explica de forma clara y paso a paso el código o contenido anterior.",
            "corregir": "Corrige cualquier error del código anterior y entrega la versión corregida.",
            "optimizar": "Optimiza el código anterior y explica las mejoras aplicadas.",
        }
        if last_assistant:
            await q.edit_message_reply_markup(reply_markup=None)
        await responder_ia(update, user.id, prompt_map.get(accion, "Mejora la respuesta anterior."))
        return

    if data.startswith("admin:"):
        if not state.is_admin(user.id):
            await q.answer("⛔ Solo administrador", show_alert=True)
            return

        if data == "admin:panel":
            await q.edit_message_text(
                "🛡️ <b>Panel de Administración y Accesos</b>",
                parse_mode="HTML",
                reply_markup=kb_admin_panel()
            )
            return

        if data == "admin:mode:toggle":
            cur = state.data.get("access_mode", "private")
            state.data["access_mode"] = "open" if cur == "private" else "private"
            await state.save()
            await q.edit_message_text(
                f"🛡️ <b>Panel de Administración</b>\n\n"
                f"Modo actual: <b>{'🌐 Público' if state.data['access_mode'] == 'open' else '🔒 Privado'}</b>",
                parse_mode="HTML",
                reply_markup=kb_admin_panel()
            )
            return

        if data == "admin:list":
            pend = state.data.get("pending_users", {})
            aprob = state.data.get("approved_users", {})
            bloq = state.data.get("blocked_users", {})
            lines = ["🛡️ <b>Usuarios y solicitudes</b>\n"]
            lines.append(f"Modo: <b>{state.data.get('access_mode', 'private')}</b>\n")
            lines.append(f"⏳ Pendientes: {len(pend)}")
            for uid, info in list(pend.items())[:10]:
                lines.append(f" • <code>{uid}</code> — {esc(info.get('name', ''))}")
            lines.append(f"\n✅ Aprobados: {len(aprob)}")
            for uid, info in list(aprob.items())[:15]:
                lines.append(f" • <code>{uid}</code> — {esc(info.get('name', ''))}")
            if bloq:
                lines.append(f"\n🚫 Bloqueados: {len(bloq)}")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver al panel", callback_data="admin:panel")]])
            await q.edit_message_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
            return

        if data.startswith(("admin:approve:", "admin:reject:", "admin:block:")):
            partes = data.split(":")
            accion, uid = partes[1], partes[2]
            pend = state.data.setdefault("pending_users", {})
            info = pend.pop(uid, {"name": "Usuario", "username": ""})
            if accion == "approve":
                state.data.setdefault("approved_users", {})[uid] = info
                state.data.setdefault("blocked_users", {}).pop(uid, None)
                msg = f"✅ Aprobado <code>{uid}</code>"
            elif accion == "reject":
                msg = f"❌ Rechazado <code>{uid}</code>"
            else:
                state.data.setdefault("blocked_users", {})[uid] = info
                state.data.get("approved_users", {}).pop(uid, None)
                msg = f"🚫 Bloqueado <code>{uid}</code>"
            await state.save()
            await q.edit_message_text(msg, parse_mode="HTML")
            return

    if data.startswith("dl:"):
        partes_cb = data.split(":")
        sid = partes_cb[1] if len(partes_cb) > 1 else ""
        accion = partes_cb[2] if len(partes_cb) > 2 else ""
        session = pending_sessions.get(sid)
        if not session:
            await q.answer("La sesión expiró.", show_alert=True)
            return
        if session["user_id"] != user.id and not state.is_admin(user.id):
            await q.answer("Esta descarga pertenece a otro usuario.", show_alert=True)
            return

        if accion == "cancel":
            pending_sessions.pop(sid, None)
            await q.edit_message_text("✖️ Descarga cancelada.")
            return

        if accion == "size":
            part = state.get_part_mb()
            idx = PART_SIZE_OPTIONS.index(part) if part in PART_SIZE_OPTIONS else 0
            new_part = PART_SIZE_OPTIONS[(idx + 1) % len(PART_SIZE_OPTIONS)]
            state.data["part_size_mb"] = new_part
            await state.save()
            session["part_mb"] = new_part
            await q.answer(f"📦 Tamaño cambiado a {new_part} MB")
            await q.edit_message_text(
                armar_texto_sesion(session),
                parse_mode="HTML",
                reply_markup=kb_sesion(sid, session)
            )
            return

        if accion == "start":
            pending_sessions.pop(sid, None)
            await q.edit_message_text("▶️ Iniciando descarga...")
            if session["tipo"] == "direct":
                await descargar_directo(update, context, session["url"], session.get("info", {}), edit_target=q.message)
            elif session["tipo"] == "ytdlp":
                await descargar_ytdlp(update, context, session["url"], session.get("info", {}), edit_target=q.message)
            return

        if accion == "audio":
            pending_sessions.pop(sid, None)
            await q.edit_message_text("🎵 Descargando solo audio...")
            await descargar_solo_audio(update, context, session["url"], session.get("info", {}))
            return

        if accion == "transcribe_url":
            pending_sessions.pop(sid, None)
            await q.edit_message_text("🎙️ Extrayendo audio y transcribiendo...")
            await procesar_audio_url(update, context, session["url"])
            return


def armar_texto_sesion(session: dict) -> str:
    info = session.get("info", {})
    part_mb = session.get("part_mb", state.get_part_mb())
    tam = info.get("tamano", 0)
    nombre = info.get("nombre", "Archivo")
    partes_est = (int((tam + part_mb * 1024 * 1024 - 1) // (part_mb * 1024 * 1024)) if tam else "?")
    aviso = ""
    if isinstance(partes_est, int) and partes_est > MAX_PARTES_POR_ARCHIVO:
        aviso = (
            f"\n⚠️ <b>Atención:</b> con {part_mb} MB saldrían {partes_est} partes (máx. {MAX_PARTES_POR_ARCHIVO}). "
            f"Cambia el tamaño de parte o cancela."
        )
    return (
        f"📥 <b>Listo para descargar</b>\n\n"
        f"📄 <b>Nombre:</b> {esc(nombre)}\n"
        f"📦 <b>Tamaño:</b> {fmt_bytes(tam) if tam else 'Desconocido'}\n"
        f"🧩 <b>Parte configurada:</b> {part_mb} MB\n"
        f"🔢 <b>Partes estimadas:</b> {partes_est}\n"
        f"💾 <b>Disco libre:</b> {fmt_bytes(shutil.disk_usage('.').free)}\n"
        f"🛑 <b>Tiempo restante del bot:</b> {fmt_dur(restante_ciclo())}"
        f"{aviso}\n\n"
        f"Se subirá y borrará cada parte automáticamente."
    )


def kb_sesion(sid: str, session: dict):
    part = session.get("part_mb", state.get_part_mb())
    info = session.get("info", {})
    tam = info.get("tamano", 0)
    max_partes = int((tam + part * 1024 * 1024 - 1) // (part * 1024 * 1024)) if tam else 0
    bloquear = max_partes > MAX_PARTES_POR_ARCHIVO

    filas = []
    if not bloquear:
        filas.append([InlineKeyboardButton("▶️ Iniciar descarga", callback_data=f"dl:{sid}:start")])
    if session["tipo"] == "ytdlp":
        filas.append([
            InlineKeyboardButton("🎵 Solo audio (MP3)", callback_data=f"dl:{sid}:audio"),
            InlineKeyboardButton("🎙️ Transcribir a .txt", callback_data=f"dl:{sid}:transcribe_url"),
        ])
    filas.append([
        InlineKeyboardButton(f"📦 Cambiar parte ({part} MB)", callback_data=f"dl:{sid}:size"),
        InlineKeyboardButton("✖️ Cancelar", callback_data=f"dl:{sid}:cancel"),
    ])
    return InlineKeyboardMarkup(filas)


# =========================
# IA MULTIMOTOR + GENERACIÓN DE ARCHIVOS
# =========================
SYSTEM_CODIGO = (
    "Eres un asistente experto en programación y ciberseguridad dentro de Telegram. "
    "Responde en español, claro y directo. Cuando des código normal para ver en el chat, usa bloques Markdown bien formateados. "
    "IMPORTANTE: Si el usuario te pide crear o generar un archivo con una extensión específica "
    "(ej. .py, .html, .js, .json, .csv, .sh, .css, .md, .txt, .c, .cpp, .java, .php, .sql, .xml, .yaml, .yml, .ts, .go, .rs, .bat), "
    "devuelve ÚNICAMENTE el archivo en este formato exacto (sin texto extra fuera de las etiquetas):\n"
    "<<<FILE:nombre_con_extension>>>\n<contenido completo>\n<<<END>>>\n"
    "Puedes devolver varios bloques <<<FILE:...>>> si son varios archivos. "
    "Si pide código simple para ver en el chat, usa bloques Markdown normales."
)
SYSTEM_GENERAL = (
    "Eres un asistente útil, directo y moderno dentro de Telegram. Responde en español. "
    "Si el usuario pide un archivo con extensión específica, usa el formato:\n"
    "<<<FILE:nombre_con_extension>>>\n<contenido completo>\n<<<END>>>"
)


def _chat_openai_compatible(url: str, api_key: str, model: str, messages: list, temperature=0.5, max_tokens=2048) -> str:
    r = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
        timeout=120,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def _chat_gemini(system: str, messages: list, max_tokens=2048) -> str:
    # Convertir historial al formato Gemini
    contents = []
    for m in messages:
        if m["role"] == "system":
            continue
        role = "user" if m["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": m["content"]}]})
    payload = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.5, "maxOutputTokens": max_tokens},
    }
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
    )
    r = requests.post(url, json=payload, timeout=120)
    r.raise_for_status()
    j = r.json()
    return j["candidates"][0]["content"]["parts"][0]["text"].strip()


def ia_generar(system: str, messages: list) -> tuple[str, str]:
    """Devuelve (respuesta, motor_usado) usando cadena de respaldo."""
    errores = []

    # 1. DeepSeek
    if DEEPSEEK_API_KEY:
        try:
            txt = _chat_openai_compatible(
                "https://api.deepseek.com/chat/completions",
                DEEPSEEK_API_KEY,
                "deepseek-chat",
                [{"role": "system", "content": system}] + messages,
                max_tokens=4096,
            )
            return txt, "DeepSeek"
        except Exception as e:
            errores.append(f"DeepSeek: {e}")

    # 2. GitHub Models
    if GH_TOKEN:
        try:
            txt = _chat_openai_compatible(
                "https://models.inference.ai.azure.com/chat/completions",
                GH_TOKEN,
                "gpt-4o-mini",
                [{"role": "system", "content": system}] + messages,
                max_tokens=4096,
            )
            return txt, "GitHub Models"
        except Exception as e:
            errores.append(f"GitHub: {e}")

    # 3. Google Gemini
    if GEMINI_API_KEY:
        try:
            txt = _chat_gemini(system, messages, max_tokens=4096)
            return txt, "Gemini"
        except Exception as e:
            errores.append(f"Gemini: {e}")

    # 4. Groq (opcional)
    if GROQ_API_KEY:
        try:
            txt = _chat_openai_compatible(
                "https://api.groq.com/openai/v1/chat/completions",
                GROQ_API_KEY,
                "llama-3.3-70b-versatile",
                [{"role": "system", "content": system}] + messages,
                max_tokens=4096,
            )
            return txt, "Groq"
        except Exception as e:
            errores.append(f"Groq: {e}")

    raise RuntimeError("Sin motores IA disponibles. " + " | ".join(errores))


def detectar_extension_pedida(texto_usuario: str):
    # 1. Buscar extensión explícita (.py, .html, etc.)
    for m in re.findall(r'\.([a-zA-Z0-9]{1,8})\b', texto_usuario):
        low = m.lower()
        if low in EXTENSIONES_CODIGO:
            return low
    # 2. Buscar palabras clave de lenguaje/archivo
    low_txt = texto_usuario.lower()
    for k, ext in LENGUAJE_A_EXT.items():
        if re.search(rf'\b{re.escape(k)}\b', low_txt):
            return ext
    return None


def extraer_archivos_de_respuesta(respuesta: str, prompt_usuario: str):
    """
    Devuelve (texto_limpio_para_chat, lista_archivos[(nombre, contenido)]).
    Soporta bloques <<<FILE:nombre.ext>>>...<<<END>>> y, si el usuario pidió archivo,
    convierte bloques de código Markdown a archivo con la extensión pedida.
    """
    archivos = []

    # 1. Bloques explícitos <<<FILE:...>>>
    patron_file = re.compile(r'<<<FILE:(.+?)>>>\s*(.*?)\s*<<<END>>>', re.DOTALL)
    for m in patron_file.finditer(respuesta):
        nombre = limpiar_nombre(m.group(1).strip())
        contenido = m.group(2)
        archivos.append((nombre, contenido))

    texto_limpio = patron_file.sub("", respuesta).strip()

    if archivos:
        return texto_limpio, archivos

    # 2. Si el usuario pidió archivo con extensión pero la IA usó ```lang
    ext_pedida = detectar_extension_pedida(prompt_usuario)
    if ext_pedida:
        bloques = re.findall(r'```(?:[a-zA-Z0-9_+-]+)?\n(.*?)```', respuesta, re.DOTALL)
        if bloques:
            for i, b in enumerate(bloques, 1):
                nombre = f"archivo_{i}.{ext_pedida}" if len(bloques) > 1 else f"archivo.{ext_pedida}"
                archivos.append((nombre, b.strip() + "\n"))
            return "", archivos
        # Si pidió archivo y la IA respondió sin bloque ```, guardamos todo
        if texto_limpio:
            archivos.append((f"archivo.{ext_pedida}", texto_limpio + "\n"))
            return "", archivos

    return respuesta.strip(), []


async def enviar_texto_largo(update_or_msg, texto: str, nombre_archivo="respuesta.txt"):
    tg_msg = update_or_msg.message if hasattr(update_or_msg, "message") else update_or_msg
    if len(texto) <= 3500:
        await tg_msg.reply_text(texto)
        return
    ruta = os.path.join(CARPETA_TEMP, nombre_archivo)
    with open(ruta, "w", encoding="utf-8") as f:
        f.write(texto)
    try:
        await tg_msg.reply_text(f"📄 La respuesta es larga ({len(texto)} caracteres). Te la envío como archivo:")
        with open(ruta, "rb") as f:
            await tg_msg.reply_document(document=f, filename=nombre_archivo)
    finally:
        if os.path.exists(ruta):
            try:
                os.remove(ruta)
            except OSError:
                pass


async def responder_ia(update: Update, uid: int, pregunta: str):
    if not motores_chat_disponibles():
        msg = "❌ No hay ningún motor de IA configurado en GitHub Secrets."
        if update.message:
            await update.message.reply_text(msg)
        elif update.callback_query:
            await update.callback_query.message.reply_text(msg)
        return
    if tarea_ocupada():
        msg = "⚙️ Hay una descarga/transcripción en curso. Espera a que termine."
        if update.message:
            await update.message.reply_text(msg)
        elif update.callback_query:
            await update.callback_query.message.reply_text(msg)
        return

    if update.message:
        estado = await update.message.reply_text("🧠 Pensando...")
        chat_id = update.effective_chat.id
        reply_target = update.message
    else:
        reply_target = update.callback_query.message
        estado = await reply_target.reply_text("🧠 Pensando...")
        chat_id = reply_target.chat_id

    mode = state.get_ai_mode(uid)
    system = SYSTEM_CODIGO if mode == "coding" else SYSTEM_GENERAL

    hist = historial_ia.setdefault(uid, [])
    hist.append({"role": "user", "content": pregunta})
    hist[:] = hist[-12:]

    try:
        respuesta, motor = await asyncio.to_thread(ia_generar, system, hist)
        hist.append({"role": "assistant", "content": respuesta})
        hist[:] = hist[-12:]

        texto_chat, archivos = extraer_archivos_de_respuesta(respuesta, pregunta)

        try:
            await estado.delete()
        except Exception:
            pass

        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔍 Explicar", callback_data="ia:quick:explicar"),
                InlineKeyboardButton("🛠️ Corregir", callback_data="ia:quick:corregir"),
                InlineKeyboardButton("⚡ Optimizar", callback_data="ia:quick:optimizar"),
            ],
            [InlineKeyboardButton("🧹 Limpiar contexto", callback_data="settings:clear_ctx")]
        ])

        # Enviar archivos generados con su extensión exacta
        if archivos:
            for nombre_arch, contenido in archivos:
                ruta = os.path.join(CARPETA_TEMP, nombre_arch)
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(contenido)
                try:
                    await reply_target.reply_document(
                        document=open(ruta, "rb"),
                        filename=nombre_arch,
                        caption=f"📄 Archivo generado por {motor}: <code>{esc(nombre_arch)}</code>",
                        parse_mode="HTML",
                        write_timeout=300,
                    )
                finally:
                    if os.path.exists(ruta):
                        try:
                            os.remove(ruta)
                        except OSError:
                            pass
            if texto_chat:
                await enviar_texto_largo(reply_target, texto_chat)
            return

        # Si solo es texto
        if len(respuesta) <= 3500:
            await reply_target.reply_text(respuesta, reply_markup=kb)
        else:
            ruta = os.path.join(CARPETA_TEMP, f"ia_respuesta_{uuid.uuid4().hex[:6]}.txt")
            with open(ruta, "w", encoding="utf-8") as f:
                f.write(respuesta)
            try:
                await reply_target.reply_text(f"📄 Respuesta larga ({motor}). Te la envío como archivo:")
                with open(ruta, "rb") as f:
                    await reply_target.reply_document(document=f, filename="respuesta_ia.txt")
            finally:
                if os.path.exists(ruta):
                    try:
                        os.remove(ruta)
                    except OSError:
                        pass
    except Exception as e:
        try:
            await estado.edit_text(f"❌ Error de IA: {esc(e)}", parse_mode="HTML")
        except Exception:
            await reply_target.reply_text(f"❌ Error de IA: {esc(e)}", parse_mode="HTML")


# =========================
# DESCARGA DIRECTA
# =========================
async def inspeccionar_url_directa(url: str) -> dict:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    def _do():
        with requests.get(url, stream=True, headers=headers, timeout=(15, 45)) as r:
            r.raise_for_status()
            tam = int(r.headers.get("Content-Length", 0) or 0)
            nombre = obtener_nombre_desde_url(url, r.headers)
            return {"nombre": nombre, "tamano": tam}
    return await asyncio.to_thread(_do)


async def enviar_documento_con_reintentos(update: Update, ruta: str, nombre: str, caption: str = ""):
    for intento in range(3):
        try:
            with open(ruta, "rb") as f:
                await update.effective_chat.send_document(
                    document=f,
                    filename=nombre,
                    caption=caption,
                    write_timeout=600,
                )
            return
        except RetryAfter as e:
            espera = int(getattr(e, "retry_after", 5)) + 2
            await asyncio.sleep(espera)
        except Exception:
            if intento == 2:
                raise
            await asyncio.sleep(3)


async def descargar_directo(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, info: dict, edit_target=None):
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Ya hay una tarea pesada en curso. Espera o usa /cancelar.")
        return

    await heavy_lock.acquire()
    active_task.update({
        "running": True,
        "user_id": update.effective_user.id,
        "tipo": "direct",
        "cancel": False,
        "label": info.get("nombre", "archivo"),
    })

    part_mb = state.get_part_mb()
    part_bytes = part_mb * 1024 * 1024
    status_msg = edit_target or await update.message.reply_text("⏳ Preparando descarga...")

    progreso = {"desc": 0, "total": info.get("tamano", 0), "parte": 0, "inicio": time.time()}
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    async def monitor():
        while active_task["running"] and not active_task["cancel"]:
            await asyncio.sleep(2.5)
            if not active_task["running"] or active_task["cancel"]:
                break
            desc = progreso["desc"]
            total = progreso["total"]
            vel = desc / max(0.5, time.time() - progreso["inicio"])
            if total > 0:
                pct = int(desc * 100 / total)
                eta = (total - desc) / max(1, vel)
                txt = (
                    f"📥 <b>Descargando y enviando...</b>\n"
                    f"<code>{barra(pct)} {pct}%</code>\n"
                    f"📦 {fmt_bytes(desc)} / {fmt_bytes(total)}\n"
                    f"⚡ {fmt_bytes(vel)}/s · ⏱️ ~{fmt_dur(eta)}\n"
                    f"🧩 Parte actual: {progreso['parte']}\n"
                    f"🛑 Ciclo restante: {fmt_dur(restante_ciclo())}"
                )
            else:
                txt = (
                    f"📥 <b>Descargando y enviando...</b>\n"
                    f"📦 {fmt_bytes(desc)} descargados\n"
                    f"⚡ {fmt_bytes(vel)}/s\n"
                    f"🧩 Parte actual: {progreso['parte']}"
                )
            try:
                await status_msg.edit_text(txt, parse_mode="HTML", reply_markup=kb_cancelar_tarea())
            except Exception:
                pass

    monitor_task = asyncio.create_task(monitor())
    cola = asyncio.Queue()
    fin_descarga = {"error": None, "nombre": "archivo", "multiparte": False, "total_partes": 0}
    loop = asyncio.get_running_loop()

    def worker_descarga():
        try:
            with requests.get(url, stream=True, headers=headers, timeout=(20, 120)) as r:
                r.raise_for_status()
                nombre_base = obtener_nombre_desde_url(url, r.headers)
                total = int(r.headers.get("Content-Length", 0) or 0)
                progreso["total"] = total

                if total > 0:
                    est_partes = (total + part_bytes - 1) // part_bytes
                    if est_partes > MAX_PARTES_POR_ARCHIVO:
                        raise RuntimeError(
                            f"El archivo requiere {est_partes} partes y el máximo es {MAX_PARTES_POR_ARCHIVO}. "
                            f"Aumenta el tamaño de parte."
                        )

                multiparte = (total > part_bytes) if total > 0 else False
                fin_descarga["nombre"] = nombre_base
                fin_descarga["multiparte"] = multiparte

                buf = bytearray()
                idx = 1
                for chunk in r.iter_content(chunk_size=512 * 1024):
                    if active_task["cancel"]:
                        raise RuntimeError("Cancelado por el usuario")
                    if restante_ciclo() < MARGEN_APAGADO_SEG:
                        raise RuntimeError("El bot está por apagarse. Reintenta en el próximo ciclo.")
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    progreso["desc"] += len(chunk)

                    while len(buf) >= part_bytes:
                        if active_task["cancel"]:
                            raise RuntimeError("Cancelado por el usuario")
                        datos = bytes(buf[:part_bytes])
                        del buf[:part_bytes]
                        nombre_parte = f"{nombre_base}.part{idx:03d}" if multiparte else nombre_base
                        ruta = os.path.join(CARPETA_TEMP, nombre_parte)
                        with open(ruta, "wb") as f:
                            f.write(datos)
                        progreso["parte"] = idx
                        asyncio.run_coroutine_threadsafe(
                            cola.put((ruta, nombre_parte, idx, multiparte)), loop
                        )
                        idx += 1

                if buf:
                    if active_task["cancel"]:
                        raise RuntimeError("Cancelado por el usuario")
                    datos = bytes(buf)
                    nombre_parte = f"{nombre_base}.part{idx:03d}" if multiparte else nombre_base
                    ruta = os.path.join(CARPETA_TEMP, nombre_parte)
                    with open(ruta, "wb") as f:
                        f.write(datos)
                    progreso["parte"] = idx
                    asyncio.run_coroutine_threadsafe(
                        cola.put((ruta, nombre_parte, idx, multiparte)), loop
                    )
                    idx += 1

                fin_descarga["total_partes"] = idx - 1
        except Exception as e:
            fin_descarga["error"] = str(e)
        finally:
            asyncio.run_coroutine_threadsafe(cola.put(None), loop)

    try:
        desc_task = asyncio.create_task(asyncio.to_thread(worker_descarga))

        while True:
            item = await cola.get()
            if item is None:
                break
            ruta, nombre_parte, num, multiparte = item
            if active_task["cancel"]:
                if os.path.exists(ruta):
                    os.remove(ruta)
                raise RuntimeError("Cancelado por el usuario")

            await context.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
            caption = f"Parte {num}" if multiparte else nombre_parte
            await enviar_documento_con_reintentos(update, ruta, nombre_parte, caption)
            try:
                os.remove(ruta)
            except OSError:
                pass
            await asyncio.sleep(PAUSA_ENTRE_PARTES)

        await desc_task
        if fin_descarga["error"]:
            raise RuntimeError(fin_descarga["error"])

        nombre_base = fin_descarga["nombre"]
        multiparte = fin_descarga["multiparte"]
        total_partes = fin_descarga["total_partes"]

        if multiparte:
            await update.effective_chat.send_message(
                f"✅ <b>¡Listo!</b> Enviadas {total_partes} partes de <b>{esc(nombre_base)}</b>.\n\n"
                f"<b>Unir en Linux/Mac:</b>\n<code>cat '{esc(nombre_base)}.part'* &gt; '{esc(nombre_base)}'</code>\n\n"
                f"<b>Unir en Windows CMD:</b>\n<code>copy /b \"{esc(nombre_base)}.part*\" \"{esc(nombre_base)}\"</code>",
                parse_mode="HTML"
            )
        else:
            await update.effective_chat.send_message(f"✅ Archivo <b>{esc(nombre_base)}</b> enviado.", parse_mode="HTML")
    except Exception as e:
        try:
            await update.effective_chat.send_message(f"❌ Error: {esc(e)}", parse_mode="HTML")
        except Exception:
            pass
    finally:
        active_task["running"] = False
        active_task["cancel"] = False
        monitor_task.cancel()
        limpiar_temporales()
        heavy_lock.release()


# =========================
# DESCARGA CON YT-DLP
# =========================
async def inspeccionar_ytdlp(url: str) -> dict:
    def _do():
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            tam = info.get("filesize") or info.get("filesize_approx") or 0
            return {
                "nombre": limpiar_nombre(info.get("title", "video")) + ".mp4",
                "titulo": info.get("title", "video"),
                "tamano": int(tam or 0),
                "duracion": info.get("duration") or 0,
            }
    return await asyncio.to_thread(_do)


async def descargar_ytdlp(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, info: dict, edit_target=None):
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Ya hay una tarea pesada en curso. Espera o usa /cancelar.")
        return

    await heavy_lock.acquire()
    active_task.update({
        "running": True,
        "user_id": update.effective_user.id,
        "tipo": "ytdlp",
        "cancel": False,
        "label": info.get("titulo", "video"),
    })
    part_mb = state.get_part_mb()
    part_bytes = part_mb * 1024 * 1024
    status_msg = edit_target or await update.message.reply_text("⏳ Iniciando descarga con yt-dlp...")
    progreso = {"pct": 0, "vel": 0, "eta": 0, "desc": 0, "total": info.get("tamano", 0)}
    ruta_descargada = None

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or progreso["total"] or 0
            desc = d.get("downloaded_bytes", 0)
            progreso["desc"] = desc
            progreso["total"] = total
            progreso["pct"] = int(desc * 100 / total) if total else 0
            progreso["vel"] = d.get("speed") or 0
            progreso["eta"] = d.get("eta") or 0

    async def monitor():
        while active_task["running"] and not active_task["cancel"]:
            await asyncio.sleep(2.5)
            if not active_task["running"] or active_task["cancel"]:
                break
            txt = (
                f"📥 <b>Descargando vídeo (yt-dlp)...</b>\n"
                f"<code>{barra(progreso['pct'])} {progreso['pct']}%</code>\n"
                f"📦 {fmt_bytes(progreso['desc'])} / {fmt_bytes(progreso['total'])}\n"
                f"⚡ {fmt_bytes(progreso['vel'])}/s · ⏱️ ~{fmt_dur(progreso['eta'])}\n"
                f"🛑 Ciclo restante: {fmt_dur(restante_ciclo())}"
            )
            try:
                await status_msg.edit_text(txt, parse_mode="HTML", reply_markup=kb_cancelar_tarea())
            except Exception:
                pass

    monitor_task = asyncio.create_task(monitor())

    def bajar_sync():
        opts = {
            "outtmpl": os.path.join(CARPETA_TEMP, "%(title).100s [%(id)s].%(ext)s"),
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "progress_hooks": [hook],
            "restrictfilenames": False,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info_full = ydl.extract_info(url, download=True)
            ruta = ydl.prepare_filename(info_full)
            if not os.path.exists(ruta):
                for f in os.listdir(CARPETA_TEMP):
                    if info_full.get("id", "") in f:
                        ruta = os.path.join(CARPETA_TEMP, f)
                        break
            return ruta, info_full.get("title", "video")

    try:
        ruta_descargada, titulo = await asyncio.to_thread(bajar_sync)
        active_task["running"] = False
        monitor_task.cancel()

        if not ruta_descargada or not os.path.exists(ruta_descargada):
            raise RuntimeError("No se pudo descargar el archivo.")

        tamano = os.path.getsize(ruta_descargada)
        nombre = os.path.basename(ruta_descargada)
        est_partes = (tamano + part_bytes - 1) // part_bytes
        if est_partes > MAX_PARTES_POR_ARCHIVO:
            raise RuntimeError(
                f"El vídeo pesa {fmt_bytes(tamano)} y requiere {est_partes} partes (máx. {MAX_PARTES_POR_ARCHIVO})."
            )

        if tamano <= part_bytes:
            await status_msg.edit_text(f"📤 Enviando archivo completo: {esc(nombre)}", parse_mode="HTML")
            await enviar_documento_con_reintentos(update, ruta_descargada, nombre, titulo)
        else:
            await status_msg.edit_text(
                f"📦 Pesa {fmt_bytes(tamano)}. Enviando en {est_partes} partes de {part_mb} MB y borrando cada una...",
                parse_mode="HTML"
            )
            idx = 1
            with open(ruta_descargada, "rb") as original:
                while True:
                    if active_task["cancel"]:
                        raise RuntimeError("Cancelado por el usuario")
                    if restante_ciclo() < MARGEN_APAGADO_SEG:
                        raise RuntimeError("El bot está por apagarse. Reintenta en el próximo ciclo.")
                    bloque = original.read(part_bytes)
                    if not bloque:
                        break
                    nombre_parte = f"{nombre}.part{idx:03d}"
                    ruta_parte = os.path.join(CARPETA_TEMP, nombre_parte)
                    with open(ruta_parte, "wb") as p:
                        p.write(bloque)

                    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
                    try:
                        await status_msg.edit_text(
                            f"📤 Enviando parte {idx}/{est_partes}: <code>{esc(nombre_parte)}</code>",
                            parse_mode="HTML",
                            reply_markup=kb_cancelar_tarea()
                        )
                    except Exception:
                        pass
                    await enviar_documento_con_reintentos(update, ruta_parte, nombre_parte, f"Parte {idx}/{est_partes}")
                    try:
                        os.remove(ruta_parte)
                    except OSError:
                        pass
                    idx += 1
                    await asyncio.sleep(PAUSA_ENTRE_PARTES)

            await update.effective_chat.send_message(
                f"✅ <b>¡Listo!</b> Enviadas {est_partes} partes de <b>{esc(nombre)}</b>.\n\n"
                f"<b>Unir en Linux/Mac:</b>\n<code>cat '{esc(nombre)}.part'* &gt; '{esc(nombre)}'</code>\n\n"
                f"<b>Unir en Windows CMD:</b>\n<code>copy /b \"{esc(nombre)}.part*\" \"{esc(nombre)}\"</code>",
                parse_mode="HTML"
            )
    except Exception as e:
        try:
            await update.effective_chat.send_message(f"❌ Error: {esc(e)}", parse_mode="HTML")
        except Exception:
            pass
    finally:
        active_task["running"] = False
        active_task["cancel"] = False
        monitor_task.cancel()
        if ruta_descargada and os.path.exists(ruta_descargada):
            try:
                os.remove(ruta_descargada)
            except OSError:
                pass
        limpiar_temporales()
        heavy_lock.release()


async def descargar_solo_audio(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, info: dict):
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Hay otra tarea pesada en curso.")
        return
    await heavy_lock.acquire()
    active_task.update({
        "running": True,
        "user_id": update.effective_user.id,
        "tipo": "audio_dl",
        "cancel": False,
        "label": "audio",
    })
    estado = await update.message.reply_text("🎵 Extrayendo audio...")
    ruta = None
    try:
        def bajar():
            opts = {
                "outtmpl": os.path.join(CARPETA_TEMP, "solo_audio.%(ext)s"),
                "format": "bestaudio/best",
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "128",
                }],
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                inf = ydl.extract_info(url, download=True)
                r = os.path.join(CARPETA_TEMP, "solo_audio.mp3")
                if os.path.exists(r):
                    return r, inf.get("title", "audio")
                for f in os.listdir(CARPETA_TEMP):
                    if f.startswith("solo_audio"):
                        return os.path.join(CARPETA_TEMP, f), inf.get("title", "audio")
                return None, "audio"

        ruta, titulo = await asyncio.to_thread(bajar)
        if not ruta or not os.path.exists(ruta):
            raise RuntimeError("No se pudo extraer el audio.")
        tam = os.path.getsize(ruta)
        if tam > MAX_PART_MB * 1024 * 1024:
            raise RuntimeError(f"El audio pesa {fmt_bytes(tam)} y supera {MAX_PART_MB} MB.")
        await estado.edit_text("📤 Enviando audio MP3...")
        await context.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_DOCUMENT)
        with open(ruta, "rb") as f:
            await update.effective_chat.send_audio(audio=f, title=titulo, filename="audio.mp3", write_timeout=300)
    except Exception as e:
        await estado.edit_text(f"❌ Error: {esc(e)}", parse_mode="HTML")
    finally:
        active_task["running"] = False
        active_task["cancel"] = False
        if ruta and os.path.exists(ruta):
            try:
                os.remove(ruta)
            except OSError:
                pass
        limpiar_temporales()
        heavy_lock.release()


# =========================
# TRANSCRIPCIÓN DE AUDIO (GEMINI / WHISPER LOCAL / GROQ)
# =========================
def preparar_chunks_audio(ruta_entrada: str) -> list:
    for f in os.listdir(CARPETA_TEMP):
        if f.startswith("chunk_") or f.startswith("audio_16k"):
            try:
                os.remove(os.path.join(CARPETA_TEMP, f))
            except OSError:
                pass
    salida_patron = os.path.join(CARPETA_TEMP, "chunk_%03d.mp3")
    cmd = [
        "ffmpeg", "-y", "-i", ruta_entrada,
        "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k",
        "-f", "segment", "-segment_time", "600", "-reset_timestamps", "1",
        salida_patron
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    return sorted(
        os.path.join(CARPETA_TEMP, f)
        for f in os.listdir(CARPETA_TEMP)
        if f.startswith("chunk_") and f.endswith(".mp3")
    )


def transcribir_gemini(ruta_mp3: str, modo_letra: bool) -> str:
    with open(ruta_mp3, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    if modo_letra:
        prompt = (
            "Transcribe este audio en español y entrégalo en formato de letra de canción por estrofas, "
            "limpio y sin comentarios extra."
        )
    else:
        prompt = "Transcribe este audio en español de forma literal, clara y con puntuación correcta."
    payload = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": "audio/mp3", "data": b64}}
            ]
        }]
    }
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
    )
    r = requests.post(url, json=payload, timeout=240)
    r.raise_for_status()
    j = r.json()
    return j["candidates"][0]["content"]["parts"][0]["text"].strip()


def transcribir_local_whisper(chunks: list) -> str:
    from faster_whisper import WhisperModel
    model = WhisperModel("base", device="cpu", compute_type="int8")
    textos = []
    for ch in chunks:
        segments, _ = model.transcribe(ch, language="es", vad_filter=True)
        partes = [seg.text.strip() for seg in segments if seg.text.strip()]
        if partes:
            textos.append(" ".join(partes))
    return "\n\n".join(textos).strip()


def transcribir_groq_chunk(ruta_mp3: str) -> str:
    with open(ruta_mp3, "rb") as f:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            files={"file": ("audio.mp3", f, "audio/mpeg")},
            data={"model": "whisper-large-v3-turbo", "language": "es"},
            timeout=240,
        )
    r.raise_for_status()
    return r.json().get("text", "").strip()


async def transcribir_archivo(update: Update, context: ContextTypes.DEFAULT_TYPE, ruta_entrada: str, nombre_original: str):
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Hay otra tarea pesada en curso. Espera o usa /cancelar.")
        return

    await heavy_lock.acquire()
    active_task.update({
        "running": True,
        "user_id": update.effective_user.id,
        "tipo": "transcribe",
        "cancel": False,
        "label": nombre_original,
    })
    estado = await update.message.reply_text("🎙️ Convirtiendo audio...")
    chunks = []
    try:
        chunks = await asyncio.to_thread(preparar_chunks_audio, ruta_entrada)
        if not chunks:
            raise RuntimeError("No se pudo extraer el audio.")
        if len(chunks) > 60:
            raise RuntimeError("El audio es demasiado largo (más de ~10 horas).")

        modo_letra = state.get_audio_mode() == "letra"
        final = ""
        motor_usado = ""

        # 1. Gemini Audio (si hay clave y los bloques pesan poco)
        if GEMINI_API_KEY:
            try:
                await estado.edit_text("📝 Transcribiendo con Gemini Audio...")
                partes = []
                for i, ch in enumerate(chunks, 1):
                    if active_task["cancel"]:
                        raise RuntimeError("Cancelado por el usuario")
                    if restante_ciclo() < MARGEN_APAGADO_SEG:
                        raise RuntimeError("El bot está por apagarse. Reintenta en el próximo ciclo.")
                    await estado.edit_text(f"📝 Transcribiendo bloque {i}/{len(chunks)} (Gemini)...")
                    t = await asyncio.to_thread(transcribir_gemini, ch, modo_letra)
                    if t:
                        partes.append(t)
                    await asyncio.sleep(1)
                final = "\n\n".join(partes).strip()
                motor_usado = "Gemini Audio"
            except Exception:
                final = ""
                motor_usado = ""

        # 2. Whisper local (respaldo garantizado)
        if not final:
            await estado.edit_text("📝 Transcribiendo con Whisper local (esto puede tardar)...")
            final = await asyncio.to_thread(transcribir_local_whisper, chunks)
            motor_usado = "Whisper Local"

        # 3. Groq (opcional si falló todo)
        if not final and GROQ_API_KEY:
            await estado.edit_text("📝 Transcribiendo con Groq Whisper...")
            partes = []
            for ch in chunks:
                t = await asyncio.to_thread(transcribir_groq_chunk, ch)
                if t:
                    partes.append(t)
            final = "\n\n".join(partes).strip()
            motor_usado = "Groq Whisper"

        if not final:
            await estado.edit_text("⚠️ No se detectó voz en el audio.")
            return

        await estado.edit_text(f"✅ Transcripción lista ({motor_usado}). Enviando vista previa y .txt...")
        nombre_txt = "letra.txt" if modo_letra else "transcripcion.txt"
        await enviar_texto_largo(update, final, nombre_archivo=nombre_txt)

    except Exception as e:
        await estado.edit_text(f"❌ Error al transcribir: {esc(e)}", parse_mode="HTML")
    finally:
        active_task["running"] = False
        active_task["cancel"] = False
        for f in [ruta_entrada] + chunks:
            if f and os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass
        limpiar_temporales()
        heavy_lock.release()


async def procesar_audio_url(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str):
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Hay otra tarea pesada en curso.")
        return
    estado = await update.message.reply_text("⏳ Extrayendo audio del enlace...")

    def bajar_audio():
        opts = {
            "outtmpl": os.path.join(CARPETA_TEMP, "audio_url.%(ext)s"),
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            inf = ydl.extract_info(url, download=True)
            r = ydl.prepare_filename(inf)
            if not os.path.exists(r):
                for f in os.listdir(CARPETA_TEMP):
                    if f.startswith("audio_url."):
                        r = os.path.join(CARPETA_TEMP, f)
                        break
            return r, inf.get("title", "audio")

    ruta = None
    try:
        ruta, titulo = await asyncio.to_thread(bajar_audio)
        if not ruta or not os.path.exists(ruta):
            raise RuntimeError("No se pudo extraer el audio del enlace.")
        await estado.edit_text(f"✅ Audio obtenido: <b>{esc(titulo)}</b>", parse_mode="HTML")
        await transcribir_archivo(update, context, ruta, titulo)
    except Exception as e:
        await estado.edit_text(f"❌ Error: {esc(e)}", parse_mode="HTML")


# =========================
# MANEJADORES DE MENSAJES
# =========================
async def manejar_voz_audio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    obj = update.message.voice or update.message.audio
    if tarea_ocupada():
        await update.message.reply_text("⚙️ Hay otra tarea pesada en curso. Espera o usa /cancelar.")
        return
    await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    archivo_tg = await obj.get_file()
    ext = ".ogg" if update.message.voice else os.path.splitext(obj.file_name or "audio.ogg")[1]
    ruta = os.path.join(CARPETA_TEMP, f"entrada_{uuid.uuid4().hex[:6]}{ext}")
    await archivo_tg.download_to_drive(ruta)
    await transcribir_archivo(update, context, ruta, obj.file_name or "audio")


async def manejar_documento_ia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    doc = update.message.document
    if not doc:
        return
    nombre = (doc.file_name or "").lower()
    if nombre.endswith((".txt", ".py", ".js", ".ts", ".c", ".cpp", ".java", ".php", ".html", ".css", ".json", ".md", ".sh", ".sql")):
        if doc.file_size and doc.file_size > 1024 * 1024:
            await update.message.reply_text("⚠️ Archivo muy grande para IA (máx. 1 MB de texto).")
            return
        archivo_tg = await doc.get_file()
        ruta = os.path.join(CARPETA_TEMP, f"doc_{uuid.uuid4().hex[:6]}_{limpiar_nombre(doc.file_name or 'archivo.txt')}")
        await archivo_tg.download_to_drive(ruta)
        try:
            with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
                contenido = f.read()
            prompt = (
                f"Analiza el siguiente archivo ({doc.file_name}):\n"
                f"1. Explica qué hace.\n"
                f"2. Detecta posibles errores o mejoras.\n"
                f"3. Si hay código, devuélvelo corregido si aplica.\n\n"
                f"```\n{contenido[:30000]}\n```"
            )
            await responder_ia(update, update.effective_user.id, prompt)
        finally:
            if os.path.exists(ruta):
                try:
                    os.remove(ruta)
                except OSError:
                    pass


async def manejar_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await verificar_acceso(update, context):
        return
    texto = (update.message.text or "").strip()
    if not texto:
        return

    if re.match(r"^https?://", texto):
        if tarea_ocupada():
            await update.message.reply_text("⚙️ Ya hay una tarea pesada en curso. Espera o usa /cancelar.")
            return

        estado = await update.message.reply_text("🔎 Analizando enlace...")
        try:
            if es_url_red_social(texto):
                info = await inspeccionar_ytdlp(texto)
                tipo = "ytdlp"
            else:
                info = await inspeccionar_url_directa(texto)
                tipo = "direct"
        except Exception as e:
            await estado.edit_text(f"❌ No se pudo analizar el enlace: {esc(e)}", parse_mode="HTML")
            return

        sid = uuid.uuid4().hex[:8]
        session = {
            "sid": sid,
            "user_id": update.effective_user.id,
            "tipo": tipo,
            "url": texto,
            "info": info,
            "part_mb": state.get_part_mb(),
        }
        pending_sessions[sid] = session

        await estado.edit_text(
            armar_texto_sesion(session),
            parse_mode="HTML",
            reply_markup=kb_sesion(sid, session)
        )
        return

    await responder_ia(update, update.effective_user.id, texto)


# =========================
# INICIO Y CICLO
# =========================
async def main():
    app = (
        ApplicationBuilder()
        .token(TOKEN)
        .connect_timeout(30)
        .read_timeout(180)
        .write_timeout(600)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("estado", cmd_estado))
    app.add_handler(CommandHandler("ajustes", cmd_ajustes))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("ia", cmd_ia))
    app.add_handler(CommandHandler("audio", cmd_audio))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(CommandHandler("aprobar", cmd_aprobar))
    app.add_handler(CommandHandler("revocar", cmd_revocar))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, manejar_voz_audio))
    app.add_handler(MessageHandler(filters.Document.ALL, manejar_documento_ia))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, manejar_texto))

    await app.initialize()
    await app.start()
    if app.updater is None:
        raise RuntimeError("Updater no inicializado")

    await app.updater.start_polling(drop_pending_updates=False)
    print(f"Bot @wichy_bot iniciado. Se apagará en {RUN_DURATION_SECONDS} s.", flush=True)

    try:
        await asyncio.sleep(RUN_DURATION_SECONDS)
    finally:
        print("Deteniendo bot limpiamente...", flush=True)
        try:
            await app.updater.stop()
        except Exception:
            pass
        try:
            await app.stop()
        except Exception:
            pass
        try:
            await app.shutdown()
        except Exception:
            pass
        limpiar_temporales()


if __name__ == "__main__":
    asyncio.run(main())
