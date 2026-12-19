"""Canales para enviar mensajes al celular: Telegram y WhatsApp.

En el .env eliges el canal con CANAL:
    CANAL=ninguno    -> no envía nada; solo lo anota en PowerShell (para practicar sin cuentas)
    CANAL=telegram   -> bot de Telegram (BotFather)
    CANAL=whatsapp   -> WhatsApp Cloud API de Meta (número de prueba)
    CANAL=ambos      -> los dos

Todo se envía a TU celular: en la práctica tú haces de cliente y de Coordinación Académica.
Solo usa la librería estándar de Python (urllib), no hay que instalar nada más.

NUEVO en la 4.3: el agente también ESCUCHA tu bot de Telegram. Lo que le escribas llega
al chat de clientes (tú haces de cliente o de atacante) y los comandos /alto y /reanudar
son el kill-switch desde tu celular. WhatsApp se queda para los avisos que salen: para
recibir mensajes de WhatsApp haría falta un servidor público (webhook).
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

SIMULAR = {"activo": False}     # evaluar.py lo prende para no mandar mensajes mientras evalúa


def _var(nombre: str, default: str = "") -> str:
    return os.getenv(nombre, default).strip()


def _post(url: str, datos: dict, encabezados: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=json.dumps(datos).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", **(encabezados or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"HTTP {e.code}: {detalle}") from None


def enviar_telegram(texto: str) -> str:
    token, chat = _var("TELEGRAM_TOKEN"), _var("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return "Telegram: falta TELEGRAM_TOKEN o TELEGRAM_CHAT_ID en el .env"
    _post(f"https://api.telegram.org/bot{token}/sendMessage", {"chat_id": chat, "text": texto})
    return "Telegram: enviado"


def enviar_whatsapp(texto: str) -> str:
    token, numero_id, para = _var("WHATSAPP_TOKEN"), _var("WHATSAPP_PHONE_ID"), _var("WHATSAPP_PARA")
    if not token or not numero_id or not para:
        return "WhatsApp: falta WHATSAPP_TOKEN, WHATSAPP_PHONE_ID o WHATSAPP_PARA en el .env"
    version = _var("WHATSAPP_VERSION", "v25.0")
    _post(f"https://graph.facebook.com/{version}/{numero_id}/messages",
          {"messaging_product": "whatsapp", "to": para, "type": "text", "text": {"body": texto}},
          {"Authorization": f"Bearer {token}"})
    return "WhatsApp: enviado"


def enviar(texto: str) -> list[str]:
    """Envía el texto por el canal elegido en el .env. Regresa qué pasó en cada canal."""
    canal = "ninguno" if SIMULAR["activo"] else _var("CANAL", "ninguno").lower()
    elegidos = {"telegram": ["telegram"], "whatsapp": ["whatsapp"],
                "ambos": ["telegram", "whatsapp"]}.get(canal, [])
    if not elegidos:
        return ["simulado (CANAL=ninguno)"]
    resultados = []
    for c in elegidos:
        try:
            resultados.append(enviar_telegram(texto) if c == "telegram" else enviar_whatsapp(texto))
        except Exception as e:   # sin internet, llave mal pegada, ventana de 24 h cerrada, etc.
            resultados.append(f"{c}: ERROR {e}")
    return resultados


def ver_chat_id_telegram() -> None:
    """Imprime el chat_id de quien le escribió al bot (python runner.py --telegram-id)."""
    token = _var("TELEGRAM_TOKEN")
    if not token:
        print("Falta TELEGRAM_TOKEN en el .env")
        return
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20) as r:
        datos = json.loads(r.read().decode("utf-8"))
    chats = {(u.get("message") or {}).get("chat", {}).get("id"): (u.get("message") or {}).get("chat", {}).get("first_name")
             for u in datos.get("result", []) if u.get("message")}
    if not chats:
        print("Todavía no hay mensajes. Abre tu bot en Telegram, presiona Iniciar (o escribe /start) y repite.")
    for chat_id, nombre in chats.items():
        print(f"  {nombre}: TELEGRAM_CHAT_ID={chat_id}")


# ---------------- Escuchar el bot de Telegram (chat de clientes y kill-switch) ----------------
def responder_telegram(chat_id, texto: str) -> None:
    token = _var("TELEGRAM_TOKEN")
    if token and not SIMULAR["activo"]:
        _post(f"https://api.telegram.org/bot{token}/sendMessage", {"chat_id": chat_id, "text": texto[:4000]})


def escuchar_telegram(al_recibir) -> None:
    """Revisa cada pocos segundos si le escribieron al bot (long polling con getUpdates).
    al_recibir(chat_id, nombre, texto) decide qué contestar. Corre en un hilo aparte."""
    token = _var("TELEGRAM_TOKEN")
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    arranque, desde = time.time(), 0
    while True:
        try:
            params = {"timeout": 25, "offset": desde}
            with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=35) as r:
                datos = json.loads(r.read().decode("utf-8"))
            for u in datos.get("result", []):
                desde = u["update_id"] + 1
                m = u.get("message") or {}
                if m.get("date", 0) < arranque - 5:
                    continue        # mensajes de antes de arrancar el agente: se ignoran
                if m.get("text"):
                    chat = m["chat"]
                    al_recibir(chat["id"], chat.get("first_name", ""), m["text"])
        except Exception as e:      # sin internet, token mal pegado, etc.
            print(f"  [Telegram] {type(e).__name__}: {e}")
            time.sleep(10)
