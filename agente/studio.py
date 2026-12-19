"""Punto de entrada para LangGraph Studio (langgraph dev).

Studio pone su propia memoria (checkpointer y store), así que aquí se compila el
mismo grafo de grafo.py pero sin la memoria de SQLite. Los guardrails son los mismos
(se leen de datos/gobernanza.json, lo que prendas en la página).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # para que encuentre el paquete agente

from agente.grafo import construir  # noqa: E402

grafo = construir().compile()
