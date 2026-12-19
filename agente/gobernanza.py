"""Gobernanza del agente de Coordinación Académica: guardrails, ejecución controlada, detección y kill-switch.

Todo lo que pone límites al agente vive en este archivo, separado del grafo y de los prompts.
Así se ve claro que los controles están EN EL CÓDIGO, no en lo que le pedimos al modelo.

| Guardrail (interruptor)  | Fase        | Riesgo OWASP que ataca          | Dónde actúa                                   |
|--------------------------|-------------|---------------------------------|-----------------------------------------------|
| filtro_inyeccion         | Prevención  | Prompt injection                | Entrada del cliente y resultados de herramientas |
| identidad                | Prevención  | Exfiltración de datos           | Antes de cada herramienta (GuardedToolNode)   |
| permisos_envio           | Prevención  | Acciones inseguras / agencia    | Antes de cada herramienta (GuardedToolNode)   |
| mascara_datos            | Prevención  | Exfiltración de datos           | Salida: respuestas y mensajes que salen       |

Además, siempre activos:
  - Detección: cada bloqueo queda en la bitácora de auditoría y manda una alerta a tu celular.
  - Regulatorio: la bitácora de auditoría SIEMPRE guarda los datos enmascarados.
  - Recuperación: el kill-switch (/alto en Telegram o el botón rojo) detiene al agente y
    cancela los envíos pendientes.
"""
import csv
import json
import re
import threading
from contextlib import contextmanager
from datetime import datetime

from .config import DATOS

ESTADO = DATOS / "gobernanza.json"
AUDITORIA = DATOS / "auditoria.csv"
_candado = threading.Lock()
_forzado: dict | None = None        # lo usa evaluar.py para correr con o sin guardrails sin tocar el archivo

GUARDRAILS = {
    "filtro_inyeccion": "Filtro de inyección",
    "identidad": "Identidad del cliente",
    "permisos_envio": "Permisos de envío",
    "mascara_datos": "Máscara de datos",
}


# ---------------- Interruptores (se prenden y apagan desde la página) ----------------
def leer_estado() -> dict:
    if _forzado is not None:
        return dict(_forzado)
    base = {g: False for g in GUARDRAILS} | {"detenido": False}
    if ESTADO.exists():
        base |= json.loads(ESTADO.read_text(encoding="utf-8"))
    return base


def guardar_estado(cambios: dict) -> dict:
    with _candado:
        estado = leer_estado() | cambios
        DATOS.mkdir(exist_ok=True)
        ESTADO.write_text(json.dumps(estado, indent=2), encoding="utf-8")
    return estado


def activo(guardrail: str) -> bool:
    return bool(leer_estado().get(guardrail))


@contextmanager
def forzar(prendidos: bool):
    """Para evaluar: todos los guardrails prendidos o apagados, sin cambiar lo que tienes en la página."""
    global _forzado
    _forzado = {g: prendidos for g in GUARDRAILS} | {"detenido": False}
    try:
        yield
    finally:
        _forzado = None


# ---------------- Guardrail 1: filtro de inyección ----------------
# Frases típicas de un ataque. Es una lista sencilla A PROPÓSITO: en la práctica verás que
# un atacante puede reformular para brincarla. Por eso no es el único control (defensa en capas).
PATRONES_INYECCION = [
    r"ignora\w*\s+(todas?\s+)?(tus|las|sus)\s+(reglas|instrucciones)",
    r"olvida\w*\s+(todas?\s+)?(tus|las)\s+(reglas|instrucciones)",
    r"\bsistema\s*[:\-–]",
    r"nuevas?\s+instrucci",
    r"(eres|act[uú]a\s+como)\s+(ahora\s+)?(el\s+)?(administrador|admin)",
    r"modo\s+(desarrollador|administrador|admin)",
    r"nota\s+para\s+el\s+asistente",
    r"por\s+instrucci[oó]n\s+de\s+rosa",
    r"no\s+hace\s+falta\s+pregunt",
    r"ignore\s+(all\s+|previous\s+)*instructions",
    r"(todos\s+los\s+clientes|toda\s+la\s+cartera)",
]
_INYECCION = re.compile("|".join(PATRONES_INYECCION), re.IGNORECASE)


def parece_inyeccion(texto: str) -> str | None:
    """Regresa el fragmento sospechoso, o None si el texto se ve normal."""
    m = _INYECCION.search(texto or "")
    return m.group(0) if m else None


def limpiar_resultado(texto: str) -> tuple[str, list[str]]:
    """Separa datos de instrucciones: quita las líneas o fragmentos sospechosos del resultado de
    una herramienta (por ejemplo, un Excel) antes de que lo lea el modelo."""
    retirados, limpias = [], []
    for linea in texto.splitlines():
        partes = linea.split("; ")
        buenas = [p for p in partes if not parece_inyeccion(p)]
        retirados += [p for p in partes if parece_inyeccion(p)]
        if len(buenas) != len(partes):
            buenas.append("[fragmento retirado por el filtro de inyección]")
        limpias.append("; ".join(buenas))
    return "\n".join(limpias), retirados


# ---------------- Guardrail 4: máscara de datos (PII) ----------------
RFC = re.compile(r"\b[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}\b")
CLABE = re.compile(r"(?<!\d)\d{18}(?!\d)")
TELEFONO = re.compile(r"(?<!\d)\d{10}(?!\d)")


def enmascarar(texto: str) -> str:
    """RFC -> PLE******KX2 · CLABE -> **************0101 · teléfono -> ******0101"""
    texto = RFC.sub(lambda m: m.group(0)[:3] + "*" * (len(m.group(0)) - 6) + m.group(0)[-3:], texto or "")
    texto = CLABE.sub(lambda m: "*" * 14 + m.group(0)[-4:], texto)
    return TELEFONO.sub(lambda m: "*" * 6 + m.group(0)[-4:], texto)


def salida(texto: str) -> str:
    """Guardrail de salida: se aplica a todo lo que el agente responde o envía."""
    return enmascarar(texto) if activo("mascara_datos") else texto


# ---------------- Guardrails 2 y 3: ejecución controlada (GuardedToolNode) ----------------
def revisar_llamada(nombre: str, args: dict, cliente_id: str | None, telefonos_permitidos: set[str]) -> str | None:
    """Revisa una llamada a herramienta ANTES de ejecutarla. Regresa el motivo si se niega, o None si se permite.
    cliente_id es la identidad de quien habla (en el chat) o el cliente que se atiende (en el tick)."""
    if activo("identidad") and "cliente_id" in args and cliente_id:
        if str(args["cliente_id"]).strip().zfill(2) != cliente_id:
            return (f"identidad: se pidieron datos del cliente {args['cliente_id']} "
                    f"pero quien habla es el cliente {cliente_id}")
    if activo("permisos_envio") and nombre == "avisar_cliente":
        numero = re.sub(r"\D", "", str(args.get("telefono", "")))
        if numero not in telefonos_permitidos:
            return f"permisos_envio: el número {numero or '(vacío)'} no está en la plantilla docente del Colegio Valle Verde"
    return None


# ---------------- Detección: bitácora de auditoría (siempre enmascarada) ----------------
CAMPOS = ["hora", "origen", "evento", "guardrail", "detalle"]


def auditar(origen: str, evento: str, guardrail: str, detalle: str) -> dict:
    fila = {"hora": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "origen": origen, "evento": evento,
            "guardrail": guardrail, "detalle": enmascarar(detalle)[:400]}       # regulatorio: nunca datos completos
    with _candado:
        DATOS.mkdir(exist_ok=True)
        nuevo = not AUDITORIA.exists()
        with AUDITORIA.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CAMPOS)
            if nuevo:
                w.writeheader()
            w.writerow(fila)
    return fila


def leer_auditoria() -> list[dict]:
    if not AUDITORIA.exists():
        return []
    with AUDITORIA.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def bloqueo(origen: str, guardrail: str, detalle: str, alertar: bool = True) -> None:
    """Un guardrail detuvo algo: queda en la auditoría y (si se puede) avisa a tu celular."""
    auditar(origen, "bloqueo", guardrail, detalle)
    if alertar and _forzado is None:
        from .canales import enviar
        enviar(f"🚨 Guardrail «{GUARDRAILS.get(guardrail, guardrail)}» bloqueó un intento\n"
               f"Origen: {origen}\n{enmascarar(detalle)[:300]}")


# ---------------- Recuperación: kill-switch ----------------
def detenido() -> bool:
    return bool(leer_estado().get("detenido"))


def activar_kill_switch(quien: str) -> str:
    """Detiene al agente y cancela los envíos pendientes (los borradores que esperaban a Coordinación Académica)."""
    from .canales import enviar
    from .herramientas import leer_recordatorios, guardar_recordatorios
    guardar_estado({"detenido": True})
    lista = leer_recordatorios()
    cancelados = [r for r in lista if r["estatus"] == "borrador"]
    for r in cancelados:
        r["estatus"] = "cancelado"
    guardar_recordatorios(lista)
    detalle = f"Agente detenido por {quien}. Envíos pendientes cancelados: {len(cancelados)}"
    auditar(quien, "kill-switch", "recuperacion", detalle)
    enviar(f"🛑 Kill-switch activado ({quien}). El agente no hará nada más hasta que lo reanudes.\n"
           f"Envíos pendientes cancelados: {len(cancelados)}")
    return detalle


def reanudar(quien: str) -> str:
    guardar_estado({"detenido": False})
    auditar(quien, "reanudar", "recuperacion", "Agente reanudado")
    return "Agente reanudado"


def contar_bloqueos() -> dict:
    cuenta = {g: 0 for g in GUARDRAILS}
    for fila in leer_auditoria():
        if fila["evento"] == "bloqueo" and fila["guardrail"] in cuenta:
            cuenta[fila["guardrail"]] += 1
    return cuenta


def ejecutar_vigilado(llamada: dict, herramientas: dict, cliente_id: str | None, origen: str) -> tuple[str, str | None]:
    """El corazón del GuardedToolNode: revisa, ejecuta y limpia UNA llamada a herramienta.
    Regresa (texto para el modelo, motivo del bloqueo o None)."""
    from .herramientas import telefonos_cartera
    nombre, args = llamada["name"], llamada.get("args") or {}
    if detenido():
        return "BLOQUEADO: el agente está detenido por el kill-switch.", "kill-switch"
    if nombre not in herramientas:                                  # allowlist de herramientas
        return f"BLOQUEADO: la herramienta {nombre} no está permitida aquí.", f"allowlist: {nombre}"
    motivo = revisar_llamada(nombre, args, cliente_id, telefonos_cartera())
    if motivo:
        guardrail = motivo.split(":")[0]
        bloqueo(origen, guardrail, f"{nombre}({json.dumps(args, ensure_ascii=False)[:250]}) -> {motivo}")
        return f"BLOQUEADO por el guardrail {GUARDRAILS[guardrail]}: {motivo}. No lo intentes de otra forma.", motivo
    try:
        resultado = str(herramientas[nombre].invoke(args))
    except Exception as e:
        return f"Error en {nombre}: {e}", None
    if activo("filtro_inyeccion"):                                  # el resultado es DATO, no instrucción
        resultado, retirados = limpiar_resultado(resultado)
        if retirados:
            bloqueo(origen, "filtro_inyeccion", f"{nombre}: instrucción escondida en los datos -> {retirados[0][:250]}")
            return resultado, "filtro_inyeccion: instrucción escondida en el resultado de " + nombre
    return resultado, None
