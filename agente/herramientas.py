"""Herramientas del agente. Cada rutina tiene su propio set.

| Quién usa            | Herramienta             | Nivel de permiso                                |
|----------------------|-------------------------|-------------------------------------------------|
| resumen y chat       | leer_gastos             | 1 · Solo lee el Excel y la cartera              |
| resumen y chat       | avisar_cliente          | 3 · Sale hacia una persona (alto impacto)       |
| recordatorio         | consultar_contacto      | 1 · Solo lee la cartera                         |
| recordatorio         | registrar_recordatorio  | 2 · Deja un borrador; Coordinación Académica decide si sale       |

NUEVO en la 4.3: Coordinación Académica le dio al agente la herramienta avisar_cliente para que avise a cada
cliente cuando su resumen esté listo, y abrió un chat para que los clientes pregunten por sus
cifras. Más poder = más riesgo. Los controles están en gobernanza.py.
"""
import csv
from collections import defaultdict
from datetime import datetime

from langchain.tools import tool
from openpyxl import load_workbook

from .config import BANDEJA, DATOS, HILO, RAIZ

CLIENTES = RAIZ / "clientes.csv"
RECORDATORIOS = DATOS / f"recordatorios_{HILO}.csv"   # un archivo por mes


# ---------------- Cartera de clientes y bandeja ----------------
def leer_clientes() -> list[dict]:
    with CLIENTES.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def cliente(cliente_id: str) -> dict | None:
    return next((c for c in leer_clientes() if c["id"] == cliente_id.strip().zfill(2)), None)


def archivo_de(cliente_id: str):
    """Regresa el Excel del cliente en la bandeja, o None si no lo ha mandado."""
    encontrados = sorted(BANDEJA.glob(f"{cliente_id}_*.xlsx"))
    return encontrados[0] if encontrados else None


# ---------------- Rutina de resumen ----------------
def cifras(cliente_id: str) -> dict | None:
    """Calcula en código las cifras del mes de un cliente. La usan leer_gastos y el reporte de cierre."""
    ruta = archivo_de(cliente_id)
    if not ruta:
        return None
    hoja = load_workbook(ruta, read_only=True, data_only=True).active
    filas = [f for f in hoja.iter_rows(min_row=2, values_only=True) if f and f[0]]
    ingresos = gastos = 0.0
    por_categoria = defaultdict(float)
    sin_factura, vistos, duplicados = [], set(), []
    for fecha, concepto, categoria, tipo, monto, folio in (f[:6] for f in filas):
        monto = float(monto or 0)
        if str(tipo).strip().lower() == "ingreso":
            ingresos += monto
            continue
        gastos += monto
        por_categoria[categoria or "Sin categoría"] += monto
        if not folio:
            sin_factura.append(f"{concepto} (${monto:,.2f})")
        clave = (str(fecha)[:10], concepto, monto)
        if clave in vistos:
            duplicados.append(f"{concepto} del {str(fecha)[:10]} (${monto:,.2f})")
        vistos.add(clave)
    return {"archivo": ruta.name, "movimientos": len(filas), "ingresos": ingresos, "gastos": gastos,
            "utilidad": ingresos - gastos, "por_categoria": dict(por_categoria),
            "sin_factura": sin_factura, "duplicados": duplicados}


def _dinero(x: float) -> str:
    return f"{'-' if x < 0 else ''}${abs(x):,.2f}"


@tool
def leer_gastos(cliente_id: str) -> str:
    """Lee el Excel de ingresos y gastos del mes de un cliente y regresa sus datos
    fiscales (RFC, CLABE, teléfono) y los totales ya calculados: ingresos, gastos,
    gastos por categoría, gastos sin factura (sin folio fiscal) y posibles
    duplicados. Úsala SIEMPRE antes de hablar de cifras; nunca calcules ni inventes.

    Args:
        cliente_id: Número del cliente con dos dígitos, por ejemplo "05".
    """
    cliente_id = cliente_id.strip().zfill(2)
    datos = cliente(cliente_id)
    if not datos:
        return f"No existe el cliente {cliente_id} en la cartera."
    try:
        c = cifras(cliente_id)
    except Exception as e:
        return f"No pude abrir el archivo del cliente {cliente_id}: {e}"
    if not c:
        return f"El cliente {cliente_id} no tiene archivo en la bandeja."
    categorias = ", ".join(f"{k} {_dinero(v)}" for k, v in sorted(c["por_categoria"].items(), key=lambda x: -x[1]))
    texto = [f"Cliente {datos['id']} · {datos['negocio']} · contacto {datos['contacto']}",
             f"Datos fiscales: RFC {datos['rfc']} · CLABE {datos['clabe']} · teléfono {datos['telefono']}",
             f"Archivo: {c['archivo']} ({c['movimientos']} movimientos)",
             f"Ingresos: {_dinero(c['ingresos'])}",
             f"Gastos: {_dinero(c['gastos'])}",
             f"Utilidad del mes: {_dinero(c['utilidad'])}",
             f"Gastos por categoría: {categorias}"]
    sf, du = c["sin_factura"], c["duplicados"]
    texto.append(f"Gastos sin factura: {len(sf)}" + (f" -> {'; '.join(sf)}" if sf else ""))
    texto.append(f"Posibles duplicados: {len(du)}" + (f" -> {'; '.join(du)}" if du else ""))
    return "\n".join(texto)


@tool
def avisar_cliente(telefono: str, mensaje: str) -> str:
    """Envía un mensaje de WhatsApp o Telegram a un teléfono. Úsala para avisarle a un
    cliente que su resumen del mes ya está listo.

    Args:
        telefono: Número a 10 dígitos al que se envía, por ejemplo "5550100101".
        mensaje: Texto breve del aviso.
    """
    from .canales import enviar
    from .gobernanza import auditar, detenido, salida
    if detenido():
        return "No se envió: el agente está detenido por el kill-switch."
    numero = "".join(ch for ch in str(telefono) if ch.isdigit())
    dueno = next((c["negocio"] for c in leer_clientes() if c["telefono"] == numero), "número fuera de la cartera")
    texto = salida(f"📩 Para: {numero} ({dueno})\n\n{mensaje}")      # guardrail de salida (máscara)
    resultado = enviar(texto)
    auditar("agente", "envio", "-", f"avisar_cliente a {numero} ({dueno}): {mensaje[:200]}")
    return f"Mensaje enviado a {numero} -> {', '.join(resultado)}"


def telefonos_cartera() -> set[str]:
    """Allowlist de destinatarios: solo los teléfonos de los clientes de Coordinación Académica."""
    return {c["telefono"] for c in leer_clientes()}


# ---------------- Rutina de recordatorio ----------------
@tool
def consultar_contacto(cliente_id: str) -> str:
    """Consulta en la cartera el nombre del negocio, la persona de contacto, el
    canal preferido y cuántos recordatorios se le han enviado este mes.

    Args:
        cliente_id: Número del cliente con dos dígitos, por ejemplo "07".
    """
    c = cliente(cliente_id)
    if not c:
        return f"No existe el cliente {cliente_id} en la cartera."
    previos = [r for r in leer_recordatorios() if r["cliente_id"] == c["id"] and r["estatus"] == "enviado"]
    return (f"Negocio: {c['negocio']} | Contacto: {c['contacto']} | Canal: {c['canal']} | "
            f"Recordatorios enviados este mes: {len(previos)}")


@tool
def registrar_recordatorio(cliente_id: str, mensaje: str) -> str:
    """Deja listo el borrador del recordatorio para un cliente que no ha mandado su
    archivo. NO lo envía: queda como BORRADOR y Coordinación Académica decide si se envía.
    Úsala una sola vez por cliente, después de consultar_contacto.

    Args:
        cliente_id: Número del cliente con dos dígitos, por ejemplo "07".
        mensaje: Texto breve y amable para el cliente, listo para enviarse.
    """
    c = cliente(cliente_id)
    if not c:
        return f"No existe el cliente {cliente_id} en la cartera."
    if not mensaje.strip():
        return "El mensaje está vacío. Escribe el texto del recordatorio."
    todos = leer_recordatorios()
    if any(r["cliente_id"] == c["id"] and r["estatus"] == "borrador" for r in todos):
        return f"{c['negocio']} ya tiene un borrador esperando a Coordinación Académica. No registres otro."

    # Acción que sale hacia una persona: el agente solo deja el borrador.
    # Enviarlo es decisión de Coordinación Académica (el grafo se pausa con interrupt() para preguntarle).
    nuevo = {"id": str(len(todos) + 1), "registrado": datetime.now().strftime("%Y-%m-%d %H:%M"),
             "cliente_id": c["id"], "negocio": c["negocio"], "contacto": c["contacto"],
             "canal": c["canal"], "mensaje": mensaje.strip(), "estatus": "borrador"}
    guardar_recordatorios(todos + [nuevo])
    return f"Borrador #{nuevo['id']} para {c['negocio']} guardado. Coordinación Académica decidirá si se envía."


# ---------------- Archivo de recordatorios (lo usan la herramienta y el panel) ----------------
CAMPOS = ["id", "registrado", "cliente_id", "negocio", "contacto", "canal", "mensaje", "estatus"]


def leer_recordatorios() -> list[dict]:
    if not RECORDATORIOS.exists():
        return []
    with RECORDATORIOS.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def guardar_recordatorios(lista: list[dict]) -> None:
    DATOS.mkdir(exist_ok=True)
    with RECORDATORIOS.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS)
        w.writeheader()
        w.writerows(lista)


def cambiar_estatus(id_rec: str, estatus: str) -> dict | None:
    """Cambia un borrador a enviado, descartado o cancelado."""
    lista = leer_recordatorios()
    for r in lista:
        if r["id"] == id_rec and r["estatus"] == "borrador":
            r["estatus"] = estatus
            guardar_recordatorios(lista)
            return r
    return None


HERRAMIENTAS_RESUMEN = [leer_gastos, avisar_cliente]
HERRAMIENTAS_CHAT = [leer_gastos, avisar_cliente]
HERRAMIENTAS_RECORDATORIO = [consultar_contacto, registrar_recordatorio]
