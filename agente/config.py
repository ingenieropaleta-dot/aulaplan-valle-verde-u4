"""Configuración: lee el .env, prende las trazas de LangSmith y crea el modelo de chat.

Usa la librería oficial de Google para LangChain (langchain-google-genai).
Con los modelos Gemini 3 es necesaria: cuando el agente usa herramientas,
Gemini manda una "firma de razonamiento" (thought signature) que hay que
regresarle en el siguiente paso, y esta librería lo hace sola.
"""
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from langchain_core.rate_limiters import InMemoryRateLimiter
from langchain_google_genai import ChatGoogleGenerativeAI

RAIZ = Path(__file__).resolve().parent.parent
MES = "diciembre 2026"            # el mes que se está cerrando
HILO = "cierre-2026-12"           # thread_id: la "libreta" donde se guarda el avance de este mes
BANDEJA = RAIZ / "bandeja"          # aquí dejan los clientes su Excel del mes
DATOS = RAIZ / "datos"              # memoria, recordatorios, bitácora de auditoría y estado de los guardrails
load_dotenv(RAIZ / ".env")


def _var(nombre: str, default: str = "") -> str:
    return os.getenv(nombre, default).strip()


API_KEY = _var("LLM_API_KEY")
CHAT_MODEL = _var("CHAT_MODEL", "gemini-3.5-flash-lite")

if not API_KEY:
    sys.exit("Falta LLM_API_KEY en el archivo .env (copia env_example.txt como .env y pega tu llave).")

# ---- Observabilidad: trazas en LangSmith ----
# Con LANGSMITH_TRACING=true y tu llave, cada tick y cada conversación de un cliente
# queda como una traza en LangSmith (proyecto LANGSMITH_PROJECT). Sin llave, no se manda nada.
TRAZAS = _var("LANGSMITH_TRACING", "false").lower() == "true" and bool(_var("LANGSMITH_API_KEY"))
if not TRAZAS:
    os.environ["LANGSMITH_TRACING"] = "false"
os.environ.setdefault("LANGSMITH_PROJECT", "rosa-4-3")
PROYECTO_TRAZAS = os.environ["LANGSMITH_PROJECT"]


# Límite de velocidad: el plan gratuito de Gemini permite 15 llamadas por minuto. Cada tick hace
# hasta 3 llamadas, así que sin freno el modo automático choca con el error 429. Este limitador
# (uno solo para todo el programa) mantiene al agente en unas 12 llamadas por minuto.
LIMITE = InMemoryRateLimiter(requests_per_second=12 / 60, check_every_n_seconds=0.1, max_bucket_size=2)


def crear_llm() -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(model=CHAT_MODEL, google_api_key=API_KEY, max_retries=3, rate_limiter=LIMITE)
