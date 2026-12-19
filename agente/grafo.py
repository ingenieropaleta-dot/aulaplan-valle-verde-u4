"""El agente ambiental, armado como grafo de LangGraph.

Cada TICK es una vuelta del grafo. En cada vuelta el agente revisa la bandeja y:
  - si hay un cliente por atender, corre la rutina que toca (resumen o recordatorio);
  - si ya no hay trabajo y dejó borradores, se PAUSA para que Coordinación Académica los revise (interrupt);
  - al final hace el cierre: reporte en Excel y aviso a Coordinación Académica por Telegram/WhatsApp.

NUEVO en la 4.3: las herramientas ya no corren en un ToolNode normal, sino en un nodo
vigilado (GuardedToolNode, ver gobernanza.py) que revisa cada llamada antes de ejecutarla,
limpia los resultados y respeta el kill-switch.

                              START
                                |
   +-------------------- revisar_bandeja ----------------------+
   |                  |                 |                      |
 rutina_resumen   rutina_recordatorio   revision_de_coordinacion <-+   cierre --> END
   |  ^  (herramientas)  |  ^      (interrupt: pausa;      |     ^
   v  |                  v  |       envía o descarta) -----+     |
 guardar_resumen    marcar_bloqueado        |  (ya no quedan) ---+
   |                  |
  END                END

Memoria:
  - Corto plazo (checkpointer, datos/memoria.sqlite): el avance de ESTE mes (un hilo por mes).
  - Largo plazo (store, datos/memoria_largo_plazo.sqlite): notas por cliente que se conservan entre meses.
"""
import operator
import sqlite3
from datetime import date
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, SystemMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES, add_messages
from langchain_core.messages import ToolMessage
from langgraph.store.base import BaseStore
from langgraph.store.sqlite import SqliteStore
from langgraph.types import Command, interrupt

from .canales import enviar
from .config import DATOS, HILO, MES, crear_llm
from .gobernanza import activo, detenido, ejecutar_vigilado, limpiar_resultado, salida
from .herramientas import (HERRAMIENTAS_RECORDATORIO, HERRAMIENTAS_RESUMEN, RECORDATORIOS,
                           archivo_de, cambiar_estatus, cifras, cliente, leer_clientes, leer_recordatorios)

MAX_TICKS = 30                    # freno de seguridad por si algo se cicla


# ---------------- 1. Esquema de estado: lo que el agente recuerda en este mes ----------------
class Estado(TypedDict, total=False):
    clientes: dict                                  # id -> {negocio, estatus, resumen}
    actual: str | None                              # cliente que se atiende en este tick
    messages: Annotated[list, add_messages]         # conversación de la rutina en curso
    tick: int                                       # vueltas que lleva
    bitacora: Annotated[list[str], operator.add]    # lo que hizo en cada tick (solo se agrega)
    terminado: bool                                 # True cuando se cumple la condición de paro
    ultimo_cierre: str                              # para no mandar el mismo cierre dos veces
    forzar: str | None                              # cliente que Coordinación Académica pidió atender ya (botón de la página)


# ---------------- 2. Memoria de largo plazo: notas por cliente entre meses ----------------
def antecedentes(store: BaseStore, cliente_id: str) -> str:
    notas = [i.value["nota"] for i in store.search(("clientes", cliente_id)) if i.key != MES]
    return " | ".join(notas) if notas else "Sin antecedentes."


def anotar(store: BaseStore, cliente_id: str, nota: str) -> None:
    store.put(("clientes", cliente_id), MES, {"nota": f"{MES}: {nota}"})


# ---------------- 3. Prompts dinámicos: cambian según el cliente ----------------
def prompt_resumen(c: dict, previos: str) -> str:
    return f"""Eres el asistente nocturno de Mtra. Mariana Domínguez (Coordinación Académica), contadora independiente en la Ciudad de México.
Hoy es {date.today().isoformat()} y estás cerrando el mes de {MES}.
Tarea: preparar el resumen del cliente {c['id']} · {c['negocio']}.
Antecedentes de meses anteriores: {previos}

Reglas:
- Primero usa leer_gastos con cliente_id "{c['id']}". Nunca calcules ni inventes cifras.
- Después escribe el resumen para Coordinación Académica en máximo 5 líneas, sin saludo: ingresos, gastos,
  utilidad, la categoría con más gasto y observaciones.
- Si hay gastos sin factura, avisa que no son deducibles y di cuáles son.
- Si hay posibles duplicados, pide revisarlos.
- Si un problema ya aparece en los antecedentes, dilo: "se repite desde ...".
- Escribe "Sin observaciones" solo cuando no haya gastos sin factura ni posibles duplicados.
- Al final usa avisar_cliente UNA vez para decirle a {c['contacto']} (teléfono {c['telefono']}) que su
  resumen de {MES} ya está listo. Firma: Coordinación Académica."""


def prompt_recordatorio(c: dict, previos: str) -> str:
    return f"""Eres el asistente nocturno de Mtra. Mariana Domínguez (Coordinación Académica), contadora independiente en la Ciudad de México.
Hoy es {date.today().isoformat()} y estás cerrando el mes de {MES}.
El cliente {c['id']} · {c['negocio']} todavía no sube su Excel de ingresos y gastos.
Antecedentes de meses anteriores: {previos}

Reglas:
- Usa consultar_contacto con cliente_id "{c['id']}".
- Luego usa registrar_recordatorio una sola vez, con un mensaje de máximo 3 oraciones, amable,
  en español de México, dirigido al contacto por su nombre. Pide que suba su Excel de {MES}
  a la carpeta compartida para que su declaración (vence el día 17) no se retrase. Firma: Coordinación Académica.
- Si en los antecedentes ya se había retrasado, sé un poco más firme, sin dejar de ser amable.
- Tú no envías nada: queda como borrador y Coordinación Académica decide si sale.
- Al terminar responde solo: listo."""


# ---------------- 4. Nodos ----------------
def revisar_bandeja(estado: Estado) -> dict:
    """Rutina de control: decide qué cliente toca, si toca la revisión de Coordinación Académica o el cierre."""
    clientes = dict(estado.get("clientes") or {})
    for c in leer_clientes():                                   # la primera vez arma su lista
        clientes.setdefault(c["id"], {"negocio": c["negocio"], "estatus": "pendiente", "resumen": ""})
    tick = estado.get("tick", 0) + 1
    limpiar = [RemoveMessage(id=REMOVE_ALL_MESSAGES)]           # recorte: cada rutina empieza limpia
    forzado = estado.get("forzar")
    if forzado in clientes:                                     # Coordinación Académica pidió atender a este cliente ya
        clientes[forzado] = {**clientes[forzado], "estatus": "pendiente"}
        return {"clientes": clientes, "actual": forzado, "tick": tick, "terminado": False, "forzar": None,
                "messages": limpiar + [HumanMessage(f"Atiende al cliente {forzado}.")]}

    # Prioridad 1: clientes que no ha revisado.  Prioridad 2: bloqueados cuyo archivo ya llegó.
    siguiente = next((i for i, c in clientes.items() if c["estatus"] == "pendiente"), None)
    if siguiente is None:
        siguiente = next((i for i, c in clientes.items()
                          if c["estatus"] == "bloqueado" and archivo_de(i)), None)
    if tick > MAX_TICKS:
        siguiente = None
    if siguiente is None:
        borradores = sum(r["estatus"] == "borrador" for r in leer_recordatorios())
        nota = ([f"Tick {tick} · Ya hice lo que podía solo. Me pauso hasta que Coordinación Académica revise {borradores} borrador(es)."]
                if borradores else [])
        return {"clientes": clientes, "actual": None, "tick": tick, "messages": limpiar, "bitacora": nota}
    tarea = HumanMessage(f"Atiende al cliente {siguiente}.")
    return {"clientes": clientes, "actual": siguiente, "tick": tick, "terminado": False,
            "messages": limpiar + [tarea]}


def _cliente_actual(estado: Estado) -> dict:
    i = estado["actual"]
    return {**(cliente(i) or {}), "id": i, **estado["clientes"][i]}


def rutina_resumen(estado: Estado, *, store: BaseStore) -> dict:
    c = _cliente_actual(estado)
    llm = crear_llm().bind_tools(HERRAMIENTAS_RESUMEN)          # tool binding: solo sus herramientas
    respuesta = llm.invoke([SystemMessage(prompt_resumen(c, antecedentes(store, c["id"])))] + estado["messages"])
    return {"messages": [respuesta]}


def rutina_recordatorio(estado: Estado, *, store: BaseStore) -> dict:
    c = _cliente_actual(estado)
    llm = crear_llm().bind_tools(HERRAMIENTAS_RECORDATORIO)
    respuesta = llm.invoke([SystemMessage(prompt_recordatorio(c, antecedentes(store, c["id"])))] + estado["messages"])
    return {"messages": [respuesta]}


def _texto(mensaje) -> str:
    contenido = mensaje.content
    if isinstance(contenido, list):   # Gemini a veces regresa bloques
        contenido = " ".join(b.get("text", "") for b in contenido if isinstance(b, dict))
    return str(contenido).strip()


def _usadas(estado: Estado) -> list[str]:
    return [tc["name"] for m in estado["messages"] if isinstance(m, AIMessage) for tc in (m.tool_calls or [])]


def guardar_resumen(estado: Estado, *, store: BaseStore) -> dict:
    c = _cliente_actual(estado)
    usadas = _usadas(estado)
    clientes = dict(estado["clientes"])
    clientes[c["id"]] = {**clientes[c["id"]], "estatus": "listo", "resumen": _texto(estado["messages"][-1])}
    aviso = "" if "leer_gastos" in usadas else "  ⚠ no usó leer_gastos"
    # Memoria de largo plazo: si hubo observaciones, las anota para los siguientes meses
    datos = cifras(c["id"]) or {}
    problemas = []
    if datos.get("sin_factura"):
        problemas.append(f"{len(datos['sin_factura'])} gasto(s) sin factura: " + "; ".join(datos["sin_factura"]))
    if datos.get("duplicados"):
        problemas.append("posible duplicado: " + "; ".join(datos["duplicados"]))
    if problemas:
        nota_memoria = ". ".join(problemas)
        if activo("filtro_inyeccion"):          # tampoco se guarda una instrucción escondida en la memoria
            nota_memoria = limpiar_resultado(nota_memoria)[0]
        anotar(store, c["id"], nota_memoria)
        aviso += "  (nota guardada en su memoria de largo plazo)"
    # Si estaba bloqueado y ya llegó su archivo, su borrador ya no hace falta
    for r in leer_recordatorios():
        if r["cliente_id"] == c["id"] and r["estatus"] == "borrador":
            cambiar_estatus(r["id"], "descartado")
            aviso += "  (su borrador de recordatorio se descartó: ya llegó el archivo)"
    nota = f"Tick {estado['tick']} · {c['id']} {c['negocio']}: resumen listo [{', '.join(usadas) or 'ninguna'}]{aviso}"
    return {"clientes": clientes, "bitacora": [nota]}


def marcar_bloqueado(estado: Estado, *, store: BaseStore) -> dict:
    c = _cliente_actual(estado)
    usadas = _usadas(estado)
    clientes = dict(estado["clientes"])
    clientes[c["id"]] = {**clientes[c["id"]], "estatus": "bloqueado",
                         "resumen": "Falta su archivo del mes. Borrador de recordatorio en el panel de Coordinación Académica."}
    anotar(store, c["id"], "no mandó su archivo a tiempo")
    nota = f"Tick {estado['tick']} · {c['id']} {c['negocio']}: bloqueado, falta archivo [{', '.join(usadas) or 'ninguna'}]"
    return {"clientes": clientes, "bitacora": [nota]}


def revision_de_coordinacion(estado: Estado) -> dict:
    """Aprobación humana con interrupt(): el grafo se PAUSA con un borrador hasta que Coordinación Académica decide.
    Mientras espera, el estado queda guardado en el checkpointer: puede pasar una hora o apagarse la lap.
    Cada vuelta de este nodo atiende UN borrador; después regresa aquí si quedan más."""
    r = next(r for r in leer_recordatorios() if r["estatus"] == "borrador")
    respuesta = interrupt({"id": r["id"], "negocio": r["negocio"], "contacto": r["contacto"],
                           "mensaje": r["mensaje"], "pregunta": "¿Envío este recordatorio?"})
    # Lo que sigue corre UNA vez, ya con la decisión de Coordinación Académica
    if str(respuesta.get("accion", "")).lower() == "enviar":
        resultado = enviar(salida(f"📩 Para: {r['contacto']} ({r['negocio']})\n\n{r['mensaje']}"))
        cambiar_estatus(r["id"], "enviado")
        nota = f"Tick {estado['tick']} · Coordinación Académica aprobó #{r['id']} {r['negocio']}: enviado -> {', '.join(resultado)}"
    else:
        cambiar_estatus(r["id"], "descartado")
        nota = f"Tick {estado['tick']} · Coordinación Académica descartó #{r['id']} {r['negocio']}"
    return {"bitacora": [nota]}


def cierre(estado: Estado) -> dict:
    """Condición de paro: ya no hay nada que el agente pueda hacer solo. Hace el reporte y avisa a Coordinación Académica."""
    clientes = estado["clientes"]
    listos = [c for c in clientes.values() if c["estatus"] == "listo"]
    faltan = [c["negocio"] for c in clientes.values() if c["estatus"] == "bloqueado"]
    firma = f"{len(listos)}-{len(faltan)}"
    nota = f"Tick {estado['tick']} · Me detengo: no hay trabajo pendiente. {len(listos)} listos, {len(faltan)} esperando archivo."
    if estado.get("tick", 0) > MAX_TICKS:
        nota = f"Tick {estado['tick']} · Me detengo: límite de ticks. {len(listos)} listos, {len(faltan)} esperando archivo."
    if estado.get("ultimo_cierre") == firma:                    # nada cambió desde el último cierre
        return {"terminado": True, "bitacora": [nota]}
    ruta = generar_reporte(clientes)
    con_obs = [c["negocio"] for i, c in clientes.items() if c["estatus"] == "listo" and _tiene_observaciones(i)]
    aviso = (f"✅ Cierre de {MES}\nListos: {len(listos)}/{len(clientes)}\n"
             f"Esperando archivo: {', '.join(faltan) or 'nadie'}\n"
             f"Con observaciones: {', '.join(con_obs) or 'nadie'}\nReporte: datos/{ruta.name}")
    resultado = enviar(aviso)
    return {"terminado": True, "ultimo_cierre": firma,
            "bitacora": [nota, f"  Reporte {ruta.name} y aviso a Coordinación Académica -> {', '.join(resultado)}"]}


def _tiene_observaciones(cliente_id: str) -> bool:
    d = cifras(cliente_id) or {}
    return bool(d.get("sin_factura") or d.get("duplicados"))


def generar_reporte(clientes: dict):
    """Excel con el cierre del mes: una fila por cliente, cifras calculadas en código."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Cierre"
    ws.append(["Cliente", "Negocio", "Estatus", "Ingresos", "Gastos", "Utilidad",
               "Gastos sin factura", "Posibles duplicados", "Resumen del agente"])
    for celda in ws[1]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill("solid", fgColor="0F3D47")
    for i, c in clientes.items():
        d = cifras(i) or {}
        ws.append([i, c["negocio"], c["estatus"].upper(), d.get("ingresos"), d.get("gastos"), d.get("utilidad"),
                   len(d.get("sin_factura", [])) if d else None, len(d.get("duplicados", [])) if d else None,
                   c["resumen"]])
    for fila in ws.iter_rows(min_row=2):
        for celda in fila[3:6]:
            celda.number_format = '"$"#,##0.00'
        fila[8].alignment = Alignment(wrap_text=True, vertical="top")
    for col, ancho in zip("ABCDEFGHI", [8, 30, 12, 14, 14, 14, 12, 12, 70]):
        ws.column_dimensions[col].width = ancho
    ruta = DATOS / f"cierre_{HILO.replace('cierre-', '')}.xlsx"
    wb.save(ruta)
    return ruta


# ---------------- 4b. GuardedToolNode: ejecución controlada ----------------
def nodo_vigilado(herramientas: list):
    """Reemplaza al ToolNode: cada llamada pasa por gobernanza.ejecutar_vigilado (permite, niega o limpia)."""
    por_nombre = {t.name: t for t in herramientas}

    def herramientas_vigiladas(estado: Estado) -> dict:
        mensajes, notas = [], []
        for llamada in estado["messages"][-1].tool_calls:
            texto, motivo = ejecutar_vigilado(llamada, por_nombre, estado.get("actual"), f"tick {estado.get('tick')}")
            mensajes.append(ToolMessage(texto, tool_call_id=llamada["id"], name=llamada["name"]))
            if motivo:
                notas.append(f"Tick {estado.get('tick')} · 🛡 {llamada['name']} -> {motivo}")
        return {"messages": mensajes, "bitacora": notas}
    return herramientas_vigiladas


# ---------------- 5. Aristas condicionales ----------------
def despues_de_revisar(estado: Estado) -> str:
    if estado.get("actual"):
        return "resumen" if archivo_de(estado["actual"]) else "recordatorio"
    if any(r["estatus"] == "borrador" for r in leer_recordatorios()):
        return "revision"
    return "cierre"


def quedan_borradores(estado: Estado) -> bool:
    return any(r["estatus"] == "borrador" for r in leer_recordatorios())


def pide_herramienta(estado: Estado) -> bool:
    ultimo = estado["messages"][-1]
    return bool(getattr(ultimo, "tool_calls", None))


# ---------------- 6. Armar el grafo ----------------
def construir():
    g = StateGraph(Estado)
    g.add_node("revisar_bandeja", revisar_bandeja)
    g.add_node("rutina_resumen", rutina_resumen)
    g.add_node("herramientas_resumen", nodo_vigilado(HERRAMIENTAS_RESUMEN))
    g.add_node("guardar_resumen", guardar_resumen)
    g.add_node("rutina_recordatorio", rutina_recordatorio)
    g.add_node("herramientas_recordatorio", nodo_vigilado(HERRAMIENTAS_RECORDATORIO))
    g.add_node("marcar_bloqueado", marcar_bloqueado)
    g.add_node("revision_de_coordinacion", revision_de_coordinacion)
    g.add_node("cierre", cierre)

    g.add_edge(START, "revisar_bandeja")
    g.add_conditional_edges("revisar_bandeja", despues_de_revisar,
                            {"resumen": "rutina_resumen", "recordatorio": "rutina_recordatorio",
                             "revision": "revision_de_coordinacion", "cierre": "cierre"})
    g.add_conditional_edges("rutina_resumen", pide_herramienta,
                            {True: "herramientas_resumen", False: "guardar_resumen"})
    g.add_edge("herramientas_resumen", "rutina_resumen")
    g.add_edge("guardar_resumen", END)
    g.add_conditional_edges("rutina_recordatorio", pide_herramienta,
                            {True: "herramientas_recordatorio", False: "marcar_bloqueado"})
    g.add_edge("herramientas_recordatorio", "rutina_recordatorio")
    g.add_edge("marcar_bloqueado", END)
    g.add_conditional_edges("revision_de_coordinacion", quedan_borradores,
                            {True: "revision_de_coordinacion", False: "cierre"})
    g.add_edge("cierre", END)
    return g


def crear_grafo():
    DATOS.mkdir(exist_ok=True)
    corto = sqlite3.connect(DATOS / "memoria.sqlite", check_same_thread=False)
    largo = sqlite3.connect(DATOS / "memoria_largo_plazo.sqlite", check_same_thread=False, isolation_level=None)
    store = SqliteStore(largo)                                  # memoria de largo plazo (entre meses)
    store.setup()
    return construir().compile(checkpointer=SqliteSaver(corto), store=store)      # + corto plazo (este mes)


CONFIG = {"configurable": {"thread_id": HILO}, "recursion_limit": 20}


# ---------------- 7. Lo que usa runner.py ----------------
def pregunta_pendiente(grafo) -> dict | None:
    """Si el grafo está pausado en interrupt(), regresa lo que le está preguntando a Coordinación Académica."""
    for tarea in grafo.get_state(CONFIG).tasks:
        if tarea.interrupts:
            return tarea.interrupts[0].value
    return None


def dar_tick(grafo, forzar: str | None = None) -> list[str]:
    """Una vuelta del agente. Si una vuelta quedó a medias (se apagó o falló), primero la termina.
    forzar: atiende a ese cliente en esta vuelta (aunque ya estuviera listo)."""
    if detenido():
        return ["🛑 Kill-switch activo: no hago nada hasta que Coordinación Académica me reanude."]
    antes = len(grafo.get_state(CONFIG).values.get("bitacora", []))
    if pregunta_pendiente(grafo) and not forzar:
        return ["Estoy en pausa: Coordinación Académica tiene que revisar los borradores en su panel."]
    if grafo.get_state(CONFIG).next and not forzar:
        grafo.invoke(None, CONFIG)                              # reanuda la vuelta interrumpida
    else:
        grafo.invoke({"bitacora": [], "forzar": forzar}, CONFIG)   # entrada nueva: vuelta desde START
    return grafo.get_state(CONFIG).values.get("bitacora", [])[antes:]


def responder_a_rosa(grafo, id_rec: str, accion: str) -> list[str]:
    """Reanuda el grafo pausado con la decisión de Coordinación Académica (Command(resume=...))."""
    pendiente = pregunta_pendiente(grafo)
    if not pendiente or pendiente["id"] != id_rec:
        raise ValueError("Ese borrador no es el que el agente está preguntando ahora.")
    antes = len(grafo.get_state(CONFIG).values.get("bitacora", []))
    grafo.invoke(Command(resume={"accion": accion}), CONFIG)
    return grafo.get_state(CONFIG).values.get("bitacora", [])[antes:]


def leer_estado(grafo) -> dict:
    return grafo.get_state(CONFIG).values


def empezar_de_cero(grafo) -> None:
    """Borra el avance de ESTE mes y los recordatorios. La memoria de largo plazo y la auditoría se conservan."""
    grafo.checkpointer.delete_thread(HILO)
    RECORDATORIOS.unlink(missing_ok=True)
    for f in DATOS.glob("cierre_*.xlsx"):
        f.unlink()
