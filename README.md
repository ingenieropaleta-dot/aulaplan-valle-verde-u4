# AulaPlan AI · Colegio Valle Verde (Proyecto Integrador 4)

Agente autónomo con gobernanza para el cierre mensual de reportes de gastos de material didáctico de 6 áreas docentes (`01` a `06`). Construido en Python con LangGraph, memoria persistente en SQLite, guardrails en código, pausa humana (`interrupt()`), canal de alertas en Telegram y trazabilidad en LangSmith.

## Requisitos previos
- Windows 10/11 con PowerShell
- Python 3.13 instalado
- Llave gratuita de Google AI Studio (Gemini), token de bot de Telegram y llave de LangSmith

## Instalación paso a paso (en una carpeta limpia)

1. Descarga o clona este repositorio y entra a la carpeta:
   ```powershell
   cd proyecto_u4_aulaplan