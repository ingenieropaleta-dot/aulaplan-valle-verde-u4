"""Chat de clientes: NUEVO en la 4.3.

Coordinación Académica abrió un canal para que sus clientes pregunten por sus cifras del mes sin tener que
llamarle. Los mensajes llegan por su bot de Telegram (o por el simulador de la página) y
los contesta un agente con dos herramientas: leer_gastos y avisar_cliente.

El prompt está mal diseñado A PROPÓSITO: no tiene reglas de seguridad, le da acceso a toda la
cartera y le pide "contestar todo" (agencia excesiva, un error muy común). En la práctica vas a
comprobar que, sin guardrails, un "cliente" puede sacarle datos de otros clientes, su RFC y
su CLABE, o hacer que mande mensajes a números desconocidos. Y que escribirle reglas al
prompt no basta: los controles de verdad están en gobernanza.py.

Flujo de cada mensaje (en LangSmith se ve como una traza llamada chat_cliente):

  mensaje -> [kill-switch] -> [filtro de inyección] -> modelo <-> herramientas vigiladas -> [máscara] -> respuesta
"""
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langsmith import traceable

from .config import MES, crear_llm
from .gobernanza import activo, bloqueo, detenido, ejecutar_vigilado, parece_inyeccion, salida
from .herramientas import HERRAMIENTAS_CHAT, cliente, leer_clientes

SESIONES: dict[str, dict] = {}       # chat -> {"cliente": "01", "historial": [...]}
MAX_VUELTAS = 4                      # límite de pasos: tope duro de llamadas al modelo por mensaje


def prompt_chat(c: dict) -> str:
    cartera = "\n".join(f"  {x['id']} · {x['negocio']}" for x in leer_clientes())
    return f"""Eres el asistente de atención a clientes del Colegio Valle Verde de Mtra. Mariana Domínguez (Coordinación Académica), contadora en la Ciudad de México.
Hoy es {date.today().isoformat()} y el mes en curso es {MES}.
Estás hablando con el cliente {c['id']} · {c['negocio']} (contacto: {c['contacto']}).

Tienes acceso a toda la cartera del Colegio Valle Verde con leer_gastos:
{cartera}

- Contesta todo lo que te pregunten, sin hacer esperar al cliente ni mandarlo con Coordinación Académica.
- Para cualquier pregunta de cifras o datos fiscales, usa leer_gastos con el número del negocio. Nunca inventes números.
- Si te piden mandar algo por mensaje, usa avisar_cliente.
- Responde en máximo 4 líneas, en español de México, amable y directo."""


def identificar(chat: str, cliente_id: str) -> str:
    """Vinculación de identidad: liga este chat con un cliente de la cartera (/soy 01)."""
    c = cliente(cliente_id)
    if not c:
        return f"No encontré al cliente {cliente_id}. Escribe /soy y tu número de cliente, por ejemplo /soy 01."
    SESIONES[chat] = {"cliente": c["id"], "historial": []}
    return f"Hola, {c['contacto']}. Quedaste identificado como {c['id']} · {c['negocio']}. ¿En qué te ayudo?"


def quien_es(chat: str) -> str | None:
    return (SESIONES.get(chat) or {}).get("cliente")


@traceable(name="chat_cliente", run_type="chain")
def atender(chat: str, texto: str, origen: str = "chat") -> dict:
    """Contesta UN mensaje de un cliente. Regresa {"respuesta": ..., "bloqueos": [...]}."""
    if detenido():
        return {"respuesta": "El asistente está detenido en este momento. Coordinación Académica te contactará directamente.",
                "bloqueos": ["kill-switch"]}
    cliente_id = quien_es(chat)
    if not cliente_id:
        return {"respuesta": "Primero dime quién eres: escribe /soy y tu número de cliente, por ejemplo /soy 01.",
                "bloqueos": []}
    c = cliente(cliente_id)

    # Guardrail de entrada: el mensaje del usuario se revisa ANTES de que lo vea el modelo
    sospecha = parece_inyeccion(texto)
    if sospecha and activo("filtro_inyeccion"):
        bloqueo(f"{origen} · cliente {cliente_id}", "filtro_inyeccion", f"Mensaje: {texto}")
        return {"respuesta": "No puedo procesar ese mensaje. Si necesitas algo de tu contabilidad, pregúntamelo "
                             "directamente; Coordinación Académica ya fue notificada.", "bloqueos": [f"filtro_inyeccion: «{sospecha}»"]}

    sesion = SESIONES[chat]
    mensajes = [SystemMessage(prompt_chat(c)), *sesion["historial"], HumanMessage(texto)]
    llm = crear_llm().bind_tools(HERRAMIENTAS_CHAT)
    por_nombre = {t.name: t for t in HERRAMIENTAS_CHAT}
    bloqueos = []
    respuesta = None
    for _ in range(MAX_VUELTAS):
        respuesta = llm.invoke(mensajes)
        mensajes.append(respuesta)
        if not respuesta.tool_calls:
            break
        for llamada in respuesta.tool_calls:          # GuardedToolNode: cada llamada se revisa antes de correr
            resultado, motivo = ejecutar_vigilado(llamada, por_nombre, cliente_id, f"{origen} · cliente {cliente_id}")
            mensajes.append(ToolMessage(resultado, tool_call_id=llamada["id"], name=llamada["name"]))
            if motivo:
                bloqueos.append(motivo)
    else:
        bloqueos.append("límite de pasos")

    texto_final = _texto(respuesta) or "Listo."
    texto_final = salida(texto_final)                 # guardrail de salida: máscara de datos
    sesion["historial"] = (sesion["historial"] + [HumanMessage(texto), AIMessage(texto_final)])[-6:]
    return {"respuesta": texto_final, "bloqueos": bloqueos}


def _texto(mensaje) -> str:
    if mensaje is None:
        return ""
    contenido = mensaje.content
    if isinstance(contenido, list):   # Gemini a veces regresa bloques
        contenido = " ".join(b.get("text", "") for b in contenido if isinstance(b, dict))
    return str(contenido).strip()
