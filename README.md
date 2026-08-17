# Decision Lab MVP v0.1

## Ejecutar

1. Instalar Python 3.11 o superior.
2. Abrir una terminal en esta carpeta.
3. Ejecutar:

```bash
pip install -r requirements.txt
uvicorn app:app --reload
```

4. Abrir `http://127.0.0.1:8000`

## Alcance

- Clientes de demo con datos ficticios (`clients.json`).
- Priorización por objetivo, volumen y CPL.
- Campañas críticas, en observación y dentro del objetivo.
- Análisis de conjuntos y anuncios.
- Decisiones: pausar, mantener o esperar.
- Plan de intervención.

No se conecta todavía con OpenAI.

## Modo demo

Si no hay `META_ACCESS_TOKEN` en `.env` (o si se setea `DEMO_MODE=1` explícitamente),
la app sirve datos de Meta simulados (ver `demo_data.py`) con la misma forma que la
API real, para poder mostrar el dashboard sin credenciales. La integración con el
CRM ya se degrada sola sin credenciales (queda en "sin datos de CRM"), así que no
necesita un mock aparte. Con un `.env` real (`META_ACCESS_TOKEN` presente y sin
`DEMO_MODE=1`) la app vuelve a pegarle a Meta en vivo, sin tocar código.

## Deploy a Render (gratis)

1. Subí este repo a GitHub (repo nuevo, puede ser público o privado).
2. En [render.com](https://render.com), "New +" → "Blueprint" → conectá el repo.
   Render detecta `render.yaml` solo y configura build/start command y
   `DEMO_MODE=true`.
3. Alternativa manual (sin blueprint): "New +" → "Web Service", runtime
   Python, build command `pip install -r requirements.txt`, start command
   `uvicorn app:app --host 0.0.0.0 --port $PORT`, plan Free, variable de
   entorno `DEMO_MODE=true`.
4. El plan free "duerme" tras ~15 min de inactividad: el primer request
   después de eso tarda ~30-60s en responder mientras arranca de nuevo.
