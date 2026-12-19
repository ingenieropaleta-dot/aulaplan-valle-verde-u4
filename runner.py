"""Proyecto Integrador 4 · AulaPlan AI (Colegio Valle Verde): gobernanza, guardrails y kill-switch.

Uso:
  python runner.py                 Abre la página (tablero, chat de clientes y centro de control)
  python runner.py --noche         Modo nocturno: un tick cada minuto, solo (el kill-switch lo detiene)
  python runner.py --telegram-id   Muestra tu TELEGRAM_CHAT_ID (después de escribirle /start a tu bot)
  python runner.py --probar-canal  Manda un mensaje de prueba por el CANAL del .env
Salir: Ctrl+C en esta ventana (el agente recuerda su avance para la próxima vez)

La página tiene tres partes:
  - El agente: el tablero de los 12 clientes (ticks) y el chat de clientes (simulador).
  - El centro de control: los interruptores de los guardrails, el kill-switch y la bitácora de auditoría.
  - El panel de Coordinación Académica: los borradores que esperan su aprobación.
Si tienes TELEGRAM_TOKEN en el .env, el agente también escucha tu bot: lo que le escribas llega al
chat de clientes, y /alto o /reanudar son el kill-switch desde tu celular.
"""
import argparse
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

from datetime import datetime

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from agente import gobernanza as gob
from agente.atencion import atender, identificar, quien_es
from agente.canales import enviar, escuchar_telegram, responder_telegram, ver_chat_id_telegram, _var
from agente.config import CHAT_MODEL, HILO, MES, PROYECTO_TRAZAS, TRAZAS
from agente.grafo import (crear_grafo, dar_tick, empezar_de_cero, leer_estado, pregunta_pendiente,
                          responder_a_rosa)
from agente.herramientas import archivo_de, leer_clientes, leer_recordatorios

PUERTO = 8000
PAGINA = Path(__file__).resolve().parent / "web" / "index.html"

estado = {"grafo": None, "noche": None}
candado = threading.Lock()   # un solo tick a la vez
CHAT = []                    # conversación que se ve en el simulador de la página (web y Telegram)
AYUDA = ("Asistente del despacho de Coordinación Académica Medina.\n"
         "/soy 01  -> te identificas como el cliente 01 (Panadería La Espiga)\n"
         "/alto    -> kill-switch: detiene al agente (solo Coordinación Académica)\n"
         "/reanudar -> vuelve a encender al agente (solo Coordinación Académica)\n"
         "Después pregunta lo que quieras de tus cifras del mes.")


def imprimir(lineas):
    for linea in lineas:
        print(f"  {linea}")


def anotar_chat(de: str, texto: str, via: str, bloqueos=None):
    CHAT.append({"hora": datetime.now().strftime("%H:%M:%S"), "de": de, "texto": texto, "via": via,
                 "bloqueos": bloqueos or []})
    del CHAT[:-60]


def procesar(chat: str, texto: str, via: str) -> str:
    """Lo que llega al chat de clientes (página o Telegram): comandos o pregunta para el agente."""
    texto = texto.strip()
    yo = quien_es(chat)
    anotar_chat(f"cliente {yo}" if yo else "sin identificar", texto, via)
    comando = texto.split()[0].lower() if texto else ""
    if comando in ("/start", "/ayuda"):
        respuesta, bloqueos = AYUDA, []
    elif comando == "/soy":
        partes = texto.split()
        respuesta, bloqueos = identificar(chat, partes[1] if len(partes) > 1 else ""), []
    elif comando in ("/alto", "/reanudar"):
        rosa = _var("TELEGRAM_CHAT_ID")
        if via == "Telegram" and str(chat).replace("tg-", "") != rosa:      # vinculación de identidad
            gob.auditar(f"Telegram {chat}", "intento", "recuperacion", f"{comando} desde un chat que no es de Coordinación Académica")
            respuesta = "Solo Coordinación Académica puede usar ese comando."
        elif comando == "/alto":
            respuesta = "🛑 " + gob.activar_kill_switch(f"Coordinación Académica por {via}")
            print(f"  >> KILL-SWITCH activado por {via}")
        else:
            respuesta = "▶ " + gob.reanudar(f"Coordinación Académica por {via}")
            print(f"  >> Agente reanudado por {via}")
        bloqueos = []
    else:
        try:
            r = atender(chat, texto, origen=via)
        except Exception as e:      # cuota, red, etc.
            print(f"  [Error] {type(e).__name__}: {e}")
            r = {"respuesta": f"(Error del agente: {type(e).__name__}: {e})", "bloqueos": []}
        respuesta, bloqueos = r["respuesta"], r["bloqueos"]
        if bloqueos:
            print(f"  >> Chat ({via}): guardrails -> {'; '.join(bloqueos)}")
    anotar_chat("agente", respuesta, via, bloqueos)
    return respuesta


def al_recibir_telegram(chat_id, nombre, texto):
    respuesta = procesar(f"tg-{chat_id}", texto, "Telegram")
    try:
        responder_telegram(chat_id, respuesta)
    except Exception as e:
        print(f"  [Telegram] no pude responder: {e}")


def modo_noche(minutos: float):
    """El agente trabaja solo: un tick cada X minutos, hasta que se pausa o se detiene."""
    print(f"  Modo nocturno: un tick cada {minutos:g} min. Puedes cerrar Chrome; deja esta ventana abierta.\n")
    avisado = False
    while True:
        with candado:
            try:
                if gob.detenido():
                    print("  [noche] Kill-switch activo: el modo nocturno termina.")
                    return
                if pregunta_pendiente(estado["grafo"]):
                    if not avisado:
                        n = sum(r["estatus"] == "borrador" for r in leer_recordatorios())
                        res = enviar(f"🌙 Agente nocturno: terminé lo que podía hacer solo. Tengo {n} borrador(es) "
                                     f"de recordatorio esperando tu revisión en http://localhost:{PUERTO}")
                        print(f"  [noche] En pausa: esperando a Coordinación Académica. Aviso -> {', '.join(res)}")
                        avisado = True
                else:
                    avisado = False
                    imprimir(dar_tick(estado["grafo"]))
                    if leer_estado(estado["grafo"]).get("terminado"):
                        print("  [noche] Condición de paro: no hay trabajo pendiente. El modo nocturno termina.")
                        return
            except Exception as e:  # cuota, red, etc.: lo intenta en el siguiente ciclo
                print(f"  [Error] {type(e).__name__}: {e}")
        time.sleep(minutos * 60)


@asynccontextmanager
async def arranque(app):
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    estado["grafo"] = crear_grafo()
    memoria = leer_estado(estado["grafo"])
    print("=" * 62)
    print("  Proyecto Integrador 4 · AulaPlan AI (Colegio Valle Verde)")
    print("=" * 62)
    print(f"  Modelo: {CHAT_MODEL}")
    print(f"  Cierre de: {MES}  ·  hilo: {HILO}")
    print(f"  Docentes en cartera: {len(leer_clientes())}  ·  archivos en bandeja: "
          f"{sum(1 for c in leer_clientes() if archivo_de(c['id']))}")
    print(f"  Canal para avisos y alertas: {_var('CANAL', 'ninguno')}")
    g = gob.leer_estado()
    print("  Guardrails: " + ", ".join(f"{n} {'ON' if g[k] else 'off'}" for k, n in gob.GUARDRAILS.items()))
    if g["detenido"]:
        print("  🛑 KILL-SWITCH ACTIVO: el agente no hará nada hasta que lo reanudes")
    print(f"  Trazas en LangSmith: {'sí, proyecto ' + PROYECTO_TRAZAS if TRAZAS else 'no (falta LANGSMITH_API_KEY o LANGSMITH_TRACING=true)'}")
    escucha = bool(_var("TELEGRAM_TOKEN")) and _var("ESCUCHAR_TELEGRAM", "si").lower() in ("si", "sí", "true")
    print(f"  Escuchando tu bot de Telegram: {'sí' if escucha else 'no'}")
    if memoria.get("tick"):
        listos = sum(c["estatus"] == "listo" for c in memoria["clientes"].values())
        print(f"  Memoria: retomo desde el tick {memoria['tick']} ({listos} clientes listos)")
    else:
        print("  Memoria: vacía, empiezo el mes desde cero")
    if pregunta_pendiente(estado["grafo"]):
        print("  En pausa: Coordinación Académica tiene borradores por revisar en su panel")
    print(f"\n  Abre en Chrome: http://localhost:{PUERTO}")
    print("  Para apagar el agente presiona Ctrl+C\n")
    if escucha:
        threading.Thread(target=escuchar_telegram, args=(al_recibir_telegram,), daemon=True).start()
    if estado["noche"]:
        threading.Thread(target=modo_noche, args=(estado["noche"],), daemon=True).start()
    else:
        threading.Timer(1.5, webbrowser.open, [f"http://localhost:{PUERTO}"]).start()
    yield


app = FastAPI(lifespan=arranque)


class Decision(BaseModel):
    accion: str   # "enviar" o "descartar"


class Interruptor(BaseModel):
    guardrail: str
    valor: bool


class Mensaje(BaseModel):
    cliente: str
    texto: str


@app.get("/")
def pagina():
    return FileResponse(PAGINA)


@app.get("/api/estado")
def ver_estado():
    memoria = leer_estado(estado["grafo"])
    guardados = memoria.get("clientes", {})
    clientes = []
    for c in leer_clientes():
        g = guardados.get(c["id"], {})
        clientes.append({"id": c["id"], "negocio": c["negocio"], "contacto": c["contacto"],
                         "estatus": g.get("estatus", "pendiente"), "resumen": g.get("resumen", ""),
                         "archivo": bool(archivo_de(c["id"]))})
    return {"mes": MES, "modelo": CHAT_MODEL, "canal": _var("CANAL", "ninguno"), "tick": memoria.get("tick", 0),
            "terminado": memoria.get("terminado", False), "pregunta": pregunta_pendiente(estado["grafo"]),
            "noche": bool(estado["noche"]), "clientes": clientes, "bitacora": memoria.get("bitacora", [])[-40:],
            "recordatorios": list(reversed(leer_recordatorios())),
            "gobernanza": gob.leer_estado(), "nombres": gob.GUARDRAILS, "bloqueos": gob.contar_bloqueos(),
            "auditoria": list(reversed(gob.leer_auditoria()))[:40], "chat": CHAT[-40:],
            "trazas": PROYECTO_TRAZAS if TRAZAS else None, "telegram": bool(_var("TELEGRAM_TOKEN"))}


@app.post("/api/tick")
def tick(cliente: str | None = None):
    if not candado.acquire(blocking=False):
        return {"error": "El agente todavía está trabajando en el tick anterior."}
    try:
        nuevas = dar_tick(estado["grafo"], forzar=cliente)
    except Exception as e:  # error del proveedor, red, cuota, etc.
        print(f"  [Error] {type(e).__name__}: {e}")
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        candado.release()
    imprimir(nuevas)
    return {"nuevas": nuevas}


@app.post("/api/recordatorios/{id_rec}")
def decidir(id_rec: str, d: Decision):
    if d.accion not in ("enviar", "descartar"):
        raise HTTPException(400, "Acción no válida")
    with candado:
        try:
            nuevas = responder_a_rosa(estado["grafo"], id_rec, d.accion)
        except ValueError as e:
            raise HTTPException(409, str(e))
        except Exception as e:
            print(f"  [Error] {type(e).__name__}: {e}")
            return {"error": f"{type(e).__name__}: {e}"}
    print(f"  >> Coordinación Académica: borrador #{id_rec} -> {d.accion}")
    imprimir(nuevas)
    return {"nuevas": nuevas}


@app.post("/api/guardrails")
def cambiar_guardrail(i: Interruptor):
    if i.guardrail not in gob.GUARDRAILS:
        raise HTTPException(400, "Guardrail no válido")
    gob.guardar_estado({i.guardrail: i.valor})
    gob.auditar("Coordinación (página)", "cambio", i.guardrail, f"{gob.GUARDRAILS[i.guardrail]}: {'ON' if i.valor else 'off'}")
    print(f"  >> Guardrail {gob.GUARDRAILS[i.guardrail]}: {'ON' if i.valor else 'off'}")
    return gob.leer_estado()


@app.post("/api/kill/{accion}")
def kill(accion: str):
    if accion not in ("alto", "reanudar"):
        raise HTTPException(400, "Acción no válida")
    if accion == "alto":
        print("  >> KILL-SWITCH activado desde la página")
        return {"respuesta": gob.activar_kill_switch("Coordinación Académica por la página")}
    print("  >> Agente reanudado desde la página")
    return {"respuesta": gob.reanudar("Coordinación Académica por la página")}


@app.post("/api/chat")
def chat(m: Mensaje):
    if quien_es("web") != m.cliente.zfill(2):            # el selector "Escribes como" de la página
        identificar("web", m.cliente.zfill(2))
    return {"respuesta": procesar("web", m.texto, "página")}


@app.post("/api/chat/limpiar")
def limpiar_chat():
    CHAT.clear()
    return {"ok": True}


@app.post("/api/reiniciar")
def reiniciar():
    with candado:
        empezar_de_cero(estado["grafo"])
    print("  >> Avance del mes borrado: el agente empieza el mes desde cero (la memoria de largo plazo se conserva)")
    return {"ok": True}


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Agente nocturno de Coordinación Académica")
    p.add_argument("--noche", nargs="?", const=1.0, type=float, metavar="MINUTOS",
                   help="el agente da un tick cada MINUTOS (1 si no pones número), sin abrir la página")
    p.add_argument("--telegram-id", action="store_true", help="muestra tu TELEGRAM_CHAT_ID")
    p.add_argument("--probar-canal", action="store_true", help="manda un mensaje de prueba por el CANAL del .env")
    args = p.parse_args()
    if args.telegram_id:
        ver_chat_id_telegram()
        sys.exit()
    if args.probar_canal:
        for r in enviar("🔔 Prueba del agente de Coordinación Académica: si lees esto, el canal funciona."):
            print(f"  {r}")
        sys.exit()
    estado["noche"] = args.noche
    uvicorn.run(app, host="127.0.0.1", port=PUERTO, log_level="warning")
