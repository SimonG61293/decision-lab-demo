from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel, Field
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from analysis import (
    analyze_client,
    get_adset_ad_commercial_summary,
    get_campaign_adset_commercial_summary,
    get_recent_days_summary,
    priority_score,
)
from crm_connector import (
    CANONICAL_CRM_CATEGORIES,
    CRMError,
    get_state_taxonomy,
    test_crm_connection,
    test_crm_states,
)
from meta_connector import DEFAULT_OBJECTIVE_TYPE, RESULT_ACTION_TYPES, validate_ad_account

app = FastAPI(title="Decision Lab MVP", version="0.1.0")
DATA_PATH = Path(__file__).with_name("data.json")
CLIENTS_PATH = Path(__file__).with_name("clients.json")
ENV_PATH = Path(__file__).with_name(".env")

SESSION_SECRET_KEY = os.getenv("SESSION_SECRET_KEY") or "decision-lab-demo-concurso-2026"

@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path in ("/login", "/logout"):
        return await call_next(request)
    if not request.session.get("authenticated"):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "No autenticado"}, status_code=401)
        return RedirectResponse(url="/login")
    return await call_next(request)


app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET_KEY, same_site="lax")


def load_clients():
    with open(CLIENTS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_clients(clients):
    tmp_path = CLIENTS_PATH.with_suffix(".tmp")

    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(clients, f, ensure_ascii=False, indent=2)
        f.write("\n")

    tmp_path.replace(CLIENTS_PATH)


class MetaSourcePayload(BaseModel):
    ad_account_id: str
    campaign_prefixes: list[str]


class ObjectivesPayload(BaseModel):
    monthly_leads: float
    target_cpl: float
    max_cpl: float
    monthly_budget: float


class ClientPayload(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    active: bool = True
    currency: str = "USD"
    objective_type: str = DEFAULT_OBJECTIVE_TYPE
    objectives: ObjectivesPayload
    meta_sources: list[MetaSourcePayload] = Field(min_length=1)


def _validate_objective_type(objective_type):
    if objective_type not in RESULT_ACTION_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Tipo de objetivo inválido: {objective_type}",
        )


class CrmStateMappingPayload(BaseModel):
    status: dict[str, str] = {}
    sub_status: dict[str, str] = {}


class CrmTestConnectionPayload(BaseModel):
    url: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)
    source_field: str = "lead_source"


class CrmTestStatesPayload(BaseModel):
    url: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)
    status_field: str = "status"
    sub_status_field: str = "sub_status_c"
    source_field: str = ""
    source_value: str = ""


class CrmConnectionPayload(BaseModel):
    url: str = Field(min_length=1)
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)
    campaign_field: str = "utm_campaign_c"
    status_field: str = "status"
    sub_status_field: str = "sub_status_c"
    source_field: str = ""
    source_value: str = ""


def _write_env_credentials(prefix, url, username, password, client_id, client_secret):
    # Actualiza en el lugar las claves que ya existen y agrega al final las
    # que falten -- nunca duplica una clave (ese bug ya lo pisamos una vez
    # a mano con un cliente real).
    lines = (
        ENV_PATH.read_text(encoding="utf-8").splitlines()
        if ENV_PATH.exists()
        else []
    )

    new_values = {
        f"{prefix}_URL": url,
        f"{prefix}_USER": username,
        f"{prefix}_PASS": password,
        f"{prefix}_CLIENT_ID": client_id,
        f"{prefix}_CLIENT_SECRET": client_secret,
    }

    seen = set()
    updated_lines = []

    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line else None
        if key in new_values:
            updated_lines.append(f"{key}={new_values[key]}")
            seen.add(key)
        else:
            updated_lines.append(line)

    missing = [key for key in new_values if key not in seen]
    if missing:
        if updated_lines and updated_lines[-1].strip():
            updated_lines.append("")
        for key in missing:
            updated_lines.append(f"{key}={new_values[key]}")

    ENV_PATH.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")

    # Toma efecto en caliente: sin esto, load_dotenv() no vuelve a correr
    # hasta el proximo reinicio y el proceso seguiria sin ver las claves
    # nuevas recien escritas en el archivo.
    for key, value in new_values.items():
        os.environ[key] = value


def _seconds_until_midnight():
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (tomorrow - now).total_seconds()


_ANALYSIS_CACHE = {}
# Los datos (Meta y CRM) son siempre "de ayer para atras": no cambian en
# el dia, asi que un analisis exitoso queda valido hasta medianoche en
# vez de por unos minutos fijos -- reduce mucho las llamadas reales a
# Meta/CRM en el uso normal del dia a dia.
_ERROR_CACHE_TTL_SECONDS = 180


def get_cached_analysis(client_config):
    client_id = client_config["id"]
    cached = _ANALYSIS_CACHE.get(client_id)
    now = time.time()

    if cached and now < cached["expires_at"]:
        return cached["data"]

    try:
        data = analyze_client(client_config)
        expires_at = now + _seconds_until_midnight()
    except Exception as exc:
        # Un cliente con la cuenta de Meta rota (permisos revocados, ID
        # invalido, Meta caido o limitado para esa cuenta) no debe tumbar
        # el dashboard entero para el resto de los clientes. El error se
        # cachea poco tiempo (no hasta medianoche) para que se reintente
        # solo cuando Meta se libere, en vez de quedar pegado todo el dia.
        data = {"error": str(exc)}
        expires_at = now + _ERROR_CACHE_TTL_SECONDS

    _ANALYSIS_CACHE[client_id] = {"data": data, "expires_at": expires_at}

    return data


def get_cached_analyses(clients):
    with ThreadPoolExecutor(max_workers=max(len(clients), 1)) as executor:
        results = list(executor.map(get_cached_analysis, clients))

    return list(zip(clients, results))

@app.get("/api/analysis/{client_id}")
def api_analysis(client_id: str):
    clients = load_clients()

    client_config = next(
        (
            client
            for client in clients
            if client["id"] == client_id
        ),
        None,
    )

    if client_config is None:
        return {
            "error": "Cliente no encontrado"
        }

    return get_cached_analysis(client_config)

@app.get("/api/analysis")
def api_analysis_default():
    clients = load_clients()
    return get_cached_analysis(clients[0])

@app.get("/api/priorities")
def api_priorities():
    clients = [
        client
        for client in load_clients()
        if client.get("active", True)
    ]

    analyses = get_cached_analyses(clients)

    max_monthly_budget = max(
        (
            client["objectives"]["monthly_budget"]
            for client in clients
        ),
        default=0,
    )

    priorities = []

    for client, analysis in analyses:
        if "error" in analysis:
            continue

        score_data = priority_score(analysis, max_monthly_budget)

        priorities.append(
            {
                "id": client["id"],
                "name": client["name"],
                "deficit": analysis["summary"]["deficit"],
                "daily_target": analysis["client"]["daily_target"],
                "yesterday_leads": analysis["client"]["yesterday_leads"],
                "avg_7": analysis["summary"]["avg_7"],
                "seven_cpl": analysis["summary"]["seven_cpl"],
                "yesterday_cpl": analysis["summary"]["yesterday_cpl"],
                **score_data,
            }
        )

    priorities.sort(key=lambda item: item["score"], reverse=True)

    return priorities

@app.get("/api/clients")
def api_clients():
    active_clients = [
        client
        for client in load_clients()
        if client.get("active", True)
    ]

    result = []

    for client, analysis in get_cached_analyses(active_clients):
        if "error" in analysis:
            result.append(
                {
                    "id": client["id"],
                    "name": client["name"],
                    "active": client["active"],
                    "currency": client["currency"],
                    "error": analysis["error"],
                    "max_cpl": client["objectives"]["max_cpl"],
                    "monthly_budget": client["objectives"]["monthly_budget"],
                    "accounts": len(client["meta_sources"]),
                }
            )
            continue

        result.append(
            {
                "id": client["id"],
                "name": client["name"],
                "active": client["active"],
                "currency": client["currency"],
                "daily_target": analysis["client"]["daily_target"],
                "max_cpl": client["objectives"]["max_cpl"],
                "monthly_budget": client["objectives"]["monthly_budget"],
                "accounts": len(client["meta_sources"]),
                "status": analysis["summary"]["client_status"],
                "volume_ratio": analysis["summary"]["volume_ratio"],
                "volume_score": analysis["summary"]["volume_score"],
                "mtd_cpl": analysis["summary"]["mtd_cpl"],
                "cpl_ratio": analysis["summary"]["cpl_ratio"],
                "cpl_score": analysis["summary"]["cpl_score"],
                "mtd_spend": analysis["summary"]["mtd_spend"],
            }
        )

    return result

@app.get("/api/meta/validate-account")
def api_validate_meta_account(account_id: str):
    return validate_ad_account(account_id)


_RECENT_DAYS_CACHE = {}
# Son dias ya cerrados: no cambian salvo que ruede el calendario. Un TTL
# largo evita repetir el fetch a Meta cada vez que el usuario abre el panel.
_RECENT_DAYS_CACHE_TTL_SECONDS = 1800


_RECENT_DAYS_ALLOWED = {3, 7, 14}


@app.get("/api/client/{client_id}/recent-days")
def api_recent_days(client_id: str, days: int = 3):
    if days not in _RECENT_DAYS_ALLOWED:
        raise HTTPException(
            status_code=400,
            detail=f"days debe ser uno de {sorted(_RECENT_DAYS_ALLOWED)}",
        )

    clients = load_clients()

    client_config = next(
        (client for client in clients if client["id"] == client_id),
        None,
    )

    if client_config is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    cache_key = (client_id, days)
    cached = _RECENT_DAYS_CACHE.get(cache_key)
    now = time.time()

    if cached and (now - cached["timestamp"]) < _RECENT_DAYS_CACHE_TTL_SECONDS:
        return cached["data"]

    try:
        data = get_recent_days_summary(client_config, days)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    _RECENT_DAYS_CACHE[cache_key] = {"data": data, "timestamp": now}
    return data


_ADSET_COMMERCIAL_CACHE = {}
_ADSET_COMMERCIAL_CACHE_TTL_SECONDS = 1800


@app.get("/api/client/{client_id}/campaign/{campaign_id}/adset-commercial-summary")
def api_campaign_adset_commercial_summary(
    client_id: str, campaign_id: str, account_id: str
):
    clients = load_clients()

    client_config = next(
        (client for client in clients if client["id"] == client_id),
        None,
    )

    if client_config is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    cache_key = (client_id, campaign_id)
    cached = _ADSET_COMMERCIAL_CACHE.get(cache_key)
    now = time.time()

    if cached and (now - cached["timestamp"]) < _ADSET_COMMERCIAL_CACHE_TTL_SECONDS:
        return cached["data"]

    try:
        data = get_campaign_adset_commercial_summary(
            client_config, account_id, campaign_id
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    _ADSET_COMMERCIAL_CACHE[cache_key] = {"data": data, "timestamp": now}
    return data


_AD_COMMERCIAL_CACHE = {}
_AD_COMMERCIAL_CACHE_TTL_SECONDS = 1800


@app.get("/api/client/{client_id}/adset/{adset_id}/ad-commercial-summary")
def api_adset_ad_commercial_summary(client_id: str, adset_id: str):
    clients = load_clients()

    client_config = next(
        (client for client in clients if client["id"] == client_id),
        None,
    )

    if client_config is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    cache_key = (client_id, adset_id)
    cached = _AD_COMMERCIAL_CACHE.get(cache_key)
    now = time.time()

    if cached and (now - cached["timestamp"]) < _AD_COMMERCIAL_CACHE_TTL_SECONDS:
        return cached["data"]

    try:
        data = get_adset_ad_commercial_summary(client_config, adset_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    _AD_COMMERCIAL_CACHE[cache_key] = {"data": data, "timestamp": now}
    return data

@app.get("/api/objectives")
def api_objectives_list():
    return load_clients()

@app.post("/api/objectives")
def api_objectives_create(payload: ClientPayload):
    _validate_objective_type(payload.objective_type)

    clients = load_clients()

    if any(client["id"] == payload.id for client in clients):
        raise HTTPException(
            status_code=400,
            detail="Ya existe un cliente con ese ID",
        )

    clients.append(payload.model_dump())
    save_clients(clients)
    _ANALYSIS_CACHE.pop(payload.id, None)

    return payload

@app.put("/api/objectives/{client_id}")
def api_objectives_update(client_id: str, payload: ClientPayload):
    _validate_objective_type(payload.objective_type)

    clients = load_clients()

    index = next(
        (i for i, client in enumerate(clients) if client["id"] == client_id),
        None,
    )

    if index is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    updated = payload.model_dump()
    updated["id"] = client_id

    # El formulario de Objetivos no conoce el bloque "crm" (se edita aparte,
    # en /api/clients/{id}/crm-states): lo preservamos tal cual estaba.
    existing_crm = clients[index].get("crm")
    if existing_crm is not None:
        updated["crm"] = existing_crm

    clients[index] = updated
    save_clients(clients)
    _ANALYSIS_CACHE.pop(client_id, None)

    return updated

_CRM_TAXONOMY_CACHE = {}
_CRM_TAXONOMY_CACHE_TTL_SECONDS = 3600


def _warm_crm_taxonomy_cache():
    # La primera consulta a un CRM tarda ~25s (esa API no tiene forma barata
    # de listar valores posibles sin bajar los leads). La precalentamos en
    # segundo plano al arrancar para que el modal de Objetivos ya la
    # encuentre en cache.
    for client in load_clients():
        crm_config = client.get("crm")
        if not crm_config:
            continue

        try:
            taxonomy = get_state_taxonomy(
                crm_config["env_prefix"],
                status_field=crm_config.get("status_field", "status"),
                sub_status_field=crm_config.get("sub_status_field", "sub_status_c"),
                source_field=crm_config.get("source_field"),
                source_value=crm_config.get("source_value"),
            )
        except CRMError:
            continue

        _CRM_TAXONOMY_CACHE[client["id"]] = {
            "data": taxonomy,
            "timestamp": time.time(),
        }


threading.Thread(target=_warm_crm_taxonomy_cache, daemon=True).start()


@app.post("/api/crm/test-connection")
def api_crm_test_connection(payload: CrmTestConnectionPayload):
    try:
        return test_crm_connection(
            payload.url,
            payload.client_id,
            payload.client_secret,
            payload.username,
            payload.password,
            payload.source_field,
        )
    except CRMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"No se pudo conectar con esas credenciales: {exc}",
        ) from exc


@app.post("/api/crm/test-states")
def api_crm_test_states(payload: CrmTestStatesPayload):
    try:
        taxonomy = test_crm_states(
            payload.url,
            payload.client_id,
            payload.client_secret,
            payload.username,
            payload.password,
            status_field=payload.status_field,
            sub_status_field=payload.sub_status_field,
            source_field=payload.source_field or None,
            source_value=payload.source_value or None,
        )
    except CRMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"No se pudo traer los estados del CRM: {exc}",
        ) from exc

    return {
        "status_field": payload.status_field,
        "sub_status_field": payload.sub_status_field,
        **taxonomy,
    }


@app.put("/api/clients/{client_id}/crm-connection")
def api_crm_connection_update(client_id: str, payload: CrmConnectionPayload):
    clients = load_clients()
    index = next(
        (i for i, c in enumerate(clients) if c["id"] == client_id),
        None,
    )

    if index is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    env_prefix = "CRM_" + client_id.upper().replace("-", "_")

    _write_env_credentials(
        env_prefix,
        payload.url,
        payload.username,
        payload.password,
        payload.client_id,
        payload.client_secret,
    )

    existing_crm = clients[index].get("crm", {})

    new_crm = {
        "env_prefix": env_prefix,
        "campaign_field": payload.campaign_field,
        "status_field": payload.status_field,
        "sub_status_field": payload.sub_status_field,
        "state_mapping": existing_crm.get(
            "state_mapping", {"status": {}, "sub_status": {}}
        ),
    }

    if payload.source_field and payload.source_value:
        new_crm["source_field"] = payload.source_field
        new_crm["source_value"] = payload.source_value

    clients[index]["crm"] = new_crm
    save_clients(clients)

    _CRM_TAXONOMY_CACHE.pop(client_id, None)
    _ANALYSIS_CACHE.pop(client_id, None)
    for cache_key in list(_ADSET_COMMERCIAL_CACHE):
        if cache_key[0] == client_id:
            _ADSET_COMMERCIAL_CACHE.pop(cache_key, None)
    for cache_key in list(_AD_COMMERCIAL_CACHE):
        if cache_key[0] == client_id:
            _AD_COMMERCIAL_CACHE.pop(cache_key, None)

    return new_crm


@app.get("/api/clients/{client_id}/crm-states")
def api_crm_states(client_id: str):
    clients = load_clients()
    client = next((c for c in clients if c["id"] == client_id), None)

    if client is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    crm_config = client.get("crm")
    if not crm_config:
        raise HTTPException(
            status_code=400,
            detail="Este cliente no tiene CRM configurado",
        )

    status_field = crm_config.get("status_field", "status")
    sub_status_field = crm_config.get("sub_status_field", "sub_status_c")

    cached = _CRM_TAXONOMY_CACHE.get(client_id)
    now = time.time()

    if cached and (now - cached["timestamp"]) < _CRM_TAXONOMY_CACHE_TTL_SECONDS:
        taxonomy = cached["data"]
    else:
        try:
            taxonomy = get_state_taxonomy(
                crm_config["env_prefix"],
                status_field=status_field,
                sub_status_field=sub_status_field,
                source_field=crm_config.get("source_field"),
                source_value=crm_config.get("source_value"),
            )
        except CRMError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        _CRM_TAXONOMY_CACHE[client_id] = {"data": taxonomy, "timestamp": now}

    saved_mapping = crm_config.get("state_mapping", {})
    saved_status = saved_mapping.get("status", {})
    saved_sub_status = saved_mapping.get("sub_status", {})

    return {
        "status_field": status_field,
        "sub_status_field": sub_status_field,
        "total_leads": taxonomy["total_leads"],
        "status_values": [
            {**item, "category": saved_status.get(item["value"])}
            for item in taxonomy["status_values"]
        ],
        "sub_status_values": [
            {**item, "category": saved_sub_status.get(item["value"])}
            for item in taxonomy["sub_status_values"]
        ],
    }

@app.put("/api/clients/{client_id}/crm-states")
def api_crm_states_update(client_id: str, payload: CrmStateMappingPayload):
    invalid = [
        value
        for value in list(payload.status.values()) + list(payload.sub_status.values())
        if value not in CANONICAL_CRM_CATEGORIES
    ]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Categoria invalida: {invalid[0]}",
        )

    clients = load_clients()
    index = next(
        (i for i, c in enumerate(clients) if c["id"] == client_id),
        None,
    )

    if index is None:
        raise HTTPException(status_code=404, detail="Cliente no encontrado")

    if "crm" not in clients[index]:
        raise HTTPException(
            status_code=400,
            detail="Este cliente no tiene CRM configurado",
        )

    clients[index]["crm"]["state_mapping"] = {
        "status": payload.status,
        "sub_status": payload.sub_status,
    }
    save_clients(clients)
    _ANALYSIS_CACHE.pop(client_id, None)
    for cache_key in list(_ADSET_COMMERCIAL_CACHE):
        if cache_key[0] == client_id:
            _ADSET_COMMERCIAL_CACHE.pop(cache_key, None)
    for cache_key in list(_AD_COMMERCIAL_CACHE):
        if cache_key[0] == client_id:
            _AD_COMMERCIAL_CACHE.pop(cache_key, None)

    return clients[index]["crm"]["state_mapping"]

@app.get("/login", response_class=HTMLResponse)
def login_page():
    return LOGIN_HTML


@app.post("/login")
async def login(request: Request):
    # Modo demo para concurso: cualquier usuario/contraseña (o campos vacíos) entra.
    request.session["authenticated"] = True
    return {"ok": True}


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML

LOGIN_HTML = """
<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Decision Lab MVP - Ingresar</title>
<link rel="icon" type="image/png" href="data:image/png;base64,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">
<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@600;700;800&display=swap" rel="stylesheet">
<style>
:root{--bg:#f4f6f8;--panel:#fff;--text:#1a1410;--muted:#6b6058;--line:#e8e2dc;--brand:#FF6A00;--brand-dark:#3D2A20;--ink:#0E0E0E;--red:#d92d20;--font-display:'Poppins',Segoe UI,Arial,sans-serif}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;display:flex;font-family:"Helvetica Neue",Helvetica,Arial,sans-serif;color:var(--text)}
.login-left{flex:0 0 38%;min-height:100vh;background:var(--brand);color:#fff;display:flex;flex-direction:column;justify-content:flex-start;align-items:center;padding:220px 56px 60px}
.login-right{flex:1;min-height:100vh;background:#fff;display:flex;flex-direction:column;justify-content:flex-start;align-items:flex-start;padding:220px 72px 60px}
.login-form{margin-top:-70px;position:relative;z-index:1}
.login-right img{height:20px;margin-bottom:22px}
.login-right h1{font-size:44px;line-height:1.14;letter-spacing:-.02em;margin:0 0 16px;font-family:var(--font-display);color:var(--ink)}
.login-right p{color:var(--muted);font-size:17px;line-height:1.6;max-width:440px;margin:0}
.login-form{width:100%;max-width:320px}
.login-brand{font-family:var(--font-display);font-size:16px;font-weight:800;opacity:.85;margin-bottom:10px}
.login-title{font-size:26px;font-family:var(--font-display);margin:0 0 26px}
label{display:block;font-size:13px;color:rgba(255,255,255,.85);margin-bottom:6px}
input{width:100%;padding:11px 12px 11px 38px;border:1px solid rgba(255,255,255,.5);border-radius:8px;font-size:15px;margin-bottom:16px;background:rgba(255,255,255,.92);color:var(--text)}
.input-icon-wrap{margin-bottom:16px}
.input-icon-wrap input{margin-bottom:0}
input::placeholder{color:var(--muted)}
input:focus{outline:none;border-color:#fff}
.input-icon-wrap{position:relative;display:flex;align-items:center}
.input-icon{position:absolute;left:12px;top:50%;transform:translateY(-50%);color:#9a938c;display:flex;pointer-events:none}
.password-wrap{position:relative}
.password-wrap input{padding-right:42px}
.toggle-password{position:absolute;right:8px;top:11px;background:none;border:0;padding:4px;color:var(--brand);cursor:pointer;display:flex}
.toggle-password:hover{color:#3D2A20}
button.submit{width:100%;background:#fff;color:var(--brand);border:0;border-radius:10px;padding:13px;font-size:15px;font-weight:700;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px}
button.submit:hover{background:#ffe9da}
button.submit:disabled{opacity:.6;cursor:default}
.login-error{display:none;background:rgba(255,255,255,.16);color:#fff;border:1px solid rgba(255,255,255,.4);border-radius:8px;padding:10px 12px;font-size:13px;margin-bottom:16px}
.login-error.visible{display:block}
@media (max-width:900px){
  .login-right{display:none}
  .login-left{flex:1;padding:40px 28px;justify-content:center;align-items:center}
  .login-form{max-width:360px;margin-top:0}
}
</style></head>
<body>
<div class="login-left">
<form class="login-form" id="loginForm">
<div class="login-brand">Decision Lab</div>
<h1 class="login-title">Iniciar sesión</h1>
<div class="login-error" id="loginError"></div>
<label for="username">Usuario</label>
<div class="input-icon-wrap">
<svg class="input-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"></path><circle cx="12" cy="7" r="4"></circle></svg>
<input id="username" name="username" autocomplete="username" value="demo" readonly>
</div>
<label for="password">Contraseña</label>
<div class="input-icon-wrap password-wrap">
<svg class="input-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"></rect><path d="M7 11V7a5 5 0 0 1 10 0v4"></path></svg>
<input id="password" name="password" type="password" autocomplete="current-password" value="demo2026" readonly>
<button type="button" class="toggle-password" id="togglePassword" aria-label="Mostrar contraseña">
<svg id="eyeIcon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle></svg>
</button>
</div>
<button class="submit" id="loginSubmit" type="submit">Ingresar<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"></line><polyline points="12 5 19 12 12 19"></polyline></svg></button>
</form>
</div>
<div class="login-right">
<img src="data:image/png;base64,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" alt="human . ai">
<h1>Bienvenido de nuevo</h1>
<p>Cruzamos tus campañas de Meta con lo que realmente pasa en el CRM, para que cada decisión nazca de datos reales y no de corazonadas. Iniciá sesión y arrancá el día con foco, un cliente a la vez.</p>
</div>
<script>
document.getElementById('togglePassword').addEventListener('click', () => {
  const input = document.getElementById('password');
  const icon = document.getElementById('eyeIcon');
  const showing = input.type === 'text';
  input.type = showing ? 'password' : 'text';
  icon.innerHTML = showing
    ? '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path><circle cx="12" cy="12" r="3"></circle>'
    : '<path d="M17.94 17.94A10.94 10.94 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"></path><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"></path><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"></path><line x1="1" y1="1" x2="23" y2="23"></line>';
  document.getElementById('togglePassword').setAttribute('aria-label', showing ? 'Mostrar contraseña' : 'Ocultar contraseña');
});

document.getElementById('loginForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const errorBox = document.getElementById('loginError');
  const submitBtn = document.getElementById('loginSubmit');
  errorBox.classList.remove('visible');
  submitBtn.disabled = true;
  try {
    const res = await fetch('/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: document.getElementById('username').value,
        password: document.getElementById('password').value
      })
    });
    if (res.ok) {
      window.location.href = '/';
      return;
    }
    const data = await res.json().catch(() => ({}));
    errorBox.textContent = data.detail || 'No se pudo iniciar sesión.';
    errorBox.classList.add('visible');
  } catch (err) {
    errorBox.textContent = 'Error de conexión. Probá de nuevo.';
    errorBox.classList.add('visible');
  } finally {
    submitBtn.disabled = false;
  }
});
</script>
</body></html>
"""

HTML = """
<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n<title>Decision Lab MVP</title>\n<link rel="preconnect" href="https://fonts.googleapis.com">\n<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n<link href="https://fonts.googleapis.com/css2?family=Poppins:wght@600;700;800&display=swap" rel="stylesheet">\n<link rel="icon" type="image/png" href="data:image/png;base64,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">\n<style>\n:root{--bg:#f4f6f8;--panel:#fff;--text:#1a1410;--muted:#6b6058;--line:#e8e2dc;--brand:#FF6A00;--brand-soft:#FFD9C2;--brand-dark:#3D2A20;--ink:#0E0E0E;--stone:#A6A6A6;--red:#d92d20;--redbg:#fef3f2;--yellow:#b54708;--yellowbg:#fffaeb;--green:#027a48;--greenbg:#ecfdf3;--nav:#3D2A20;--font-display:'Poppins',Segoe UI,Arial,sans-serif}\n*{box-sizing:border-box}body{margin:0;font-family:"Helvetica Neue",Helvetica,Arial,sans-serif;background:var(--bg);color:var(--text)}button{font:inherit}.app{display:grid;grid-template-columns:220px 1fr;min-height:100vh}aside{background:var(--nav);color:#fff;padding:24px 18px;position:sticky;top:0;height:100vh;overflow-y:auto}.brand{font-family:var(--font-display);font-size:21px;font-weight:800}.sub{color:#c9beb6;font-size:12px;margin:5px 0 26px}nav button{display:block;width:100%;border:0;background:transparent;color:#e8ded8;padding:11px;text-align:left;border-radius:8px;cursor:pointer;margin-bottom:6px}nav button.active{background:var(--brand);color:#fff}nav button:hover{background:rgba(255,255,255,.1);color:#fff}main{padding:28px 34px 60px;max-width:1400px;width:100%}.hidden{display:none}header{display:flex;justify-content:space-between;gap:20px;align-items:flex-start;margin-bottom:22px}h1{margin:0 0 6px;font-size:28px;font-family:var(--font-display)}h2{font-size:18px;font-family:var(--font-display)}p{margin:0;color:var(--muted)}.card,.metric{background:#fff;border:1px solid var(--line);border-radius:14px;padding:18px}.metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:13px;margin:18px 0}#metrics{grid-template-columns:repeat(6,minmax(0,1fr));gap:10px}#metrics .metric{padding:14px}#metrics .metric strong{font-size:21px}.sort-arrows{display:inline-flex;flex-direction:column;line-height:7px;vertical-align:middle;margin-left:2px}.sort-arrow{font-size:9px;color:var(--muted)}.sort-arrow.active{color:var(--brand)}.metric small{display:block;color:var(--muted);font-size:12px;margin-bottom:7px}.metric strong{font-size:24px}.metric span{display:block;color:var(--muted);font-size:12px;margin-top:7px}.metric-top{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:7px}.metric-top small{margin-bottom:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.metric-top .trend{font-size:12px;flex-shrink:0}.metric-top .trend[data-tip]{cursor:help}.metric-top .info{display:inline-flex;font-size:10px;flex-shrink:0}.client-name-row{display:flex;align-items:center;gap:8px}.dots-wrap{position:relative}.dots-btn{width:28px;height:28px;border-radius:8px;border:1px solid var(--line);background:#fff;color:var(--muted);font-size:16px;line-height:1;cursor:pointer;display:inline-flex;align-items:center;justify-content:center}.dots-btn:hover{background:#f9fafb;border-color:var(--brand)}.recent-days-menu{position:absolute;top:34px;left:0;background:#fff;border:1px solid var(--line);border-radius:10px;box-shadow:0 8px 24px rgba(16,24,40,.12);padding:8px 10px;z-index:20;white-space:nowrap;display:flex;flex-direction:column;gap:4px}.recent-days-menu.hidden{display:none}.recent-days-menu-title{font-size:11px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}.recent-days-options{display:flex;align-items:center;gap:4px}.recent-days-sep{color:var(--line);font-size:12px}.recent-days-option{padding:4px 5px;font-size:13px;border:none;background:transparent;border-radius:6px;cursor:pointer;color:#101828}.recent-days-option:hover{background:#f9fafb}.recent-days-option.active{font-weight:700;color:var(--brand)}.recent-days-panel{margin-bottom:18px}.commercial-summary{background:#f3f6ff;border:1px solid #dbe4ff;border-radius:16px;padding:16px 20px;margin-top:20px;line-height:1.6}.commercial-line{margin:0 0 10px;font-size:14px}.commercial-line:last-child{margin-bottom:0}.commercial-adsets{margin-top:4px}.commercial-line-adset{padding-left:14px;border-left:2px solid #dbe4ff;font-size:13px;color:var(--muted)}.commercial-loading{font-size:13px;color:var(--muted);margin:0}.commercial-block{margin:0 0 14px}.commercial-block:last-child{margin-bottom:0}.commercial-block-header{margin:0 0 4px;font-size:14px}.commercial-breakdown{margin:0 0 4px;padding-left:20px}.commercial-breakdown li{font-size:13px;line-height:1.5}.commercial-cost-note{margin:0;font-size:13px;font-style:italic;color:var(--muted)}.commercial-block-adset{padding-left:14px;border-left:2px solid #dbe4ff}.commercial-ad-highlight{display:flex;gap:12px;align-items:flex-start;padding:10px 12px;border-left:3px solid var(--green);background:var(--greenbg);border-radius:0 8px 8px 0;margin-bottom:8px}.commercial-ad-highlight .commercial-block-header{font-size:15px;font-weight:600;color:var(--text)}.commercial-ad-secondary{display:flex;gap:12px;align-items:flex-start;padding-left:12px;border-left:2px solid var(--line);opacity:.8}.commercial-ad-secondary .commercial-block-header{font-size:12px;color:var(--muted);font-weight:400}.ad-block-body{min-width:0;flex:1}.ad-thumbnail{width:56px;height:56px;border-radius:8px;object-fit:cover;flex-shrink:0;background:var(--line)}.ad-thumbnail-empty{width:56px;height:56px;border-radius:8px;flex-shrink:0;background:var(--line)}.commercial-ads-group-label{font-size:12px;font-weight:600;color:var(--muted);margin:6px 0 4px}.commercial-ads-group-label-secondary{font-weight:400;font-style:italic;margin-top:10px}.commercial-block-adset .commercial-block-header{font-size:13px;color:var(--muted)}.commercial-block-previous{margin-top:12px;padding-top:12px;border-top:1px solid #dbe4ff}.commercial-block-previous .commercial-block-header,.commercial-block-previous .commercial-breakdown li{font-style:italic;color:var(--muted);font-size:13px}#crmConnectionStatus.crm-status-connected{color:var(--green);font-weight:600}.recent-days-caption{font-size:13px;color:var(--muted);margin:0}.recent-days-caption-row{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:8px}.recent-days-close{background:transparent;border:none;padding:0;font-size:13px;color:var(--brand);cursor:pointer;text-decoration:underline;flex-shrink:0}.recent-days-panel table{width:100%;border-collapse:collapse;font-size:13px}.recent-days-panel th{font-weight:400;color:var(--muted);text-align:left;padding:4px 8px 4px 0}.recent-days-panel td{padding:6px 8px 6px 0;border-top:1px solid var(--line)}.pill{padding:5px 9px;border-radius:999px;font-size:12px;font-weight:700}.comercial-cell{display:flex;flex-direction:column;align-items:center;gap:3px}.comercial-cell small{color:var(--muted);cursor:help}.col-center{text-align:center}#campaignRows td:nth-child(2),#campaignRows td:nth-child(5),#adsetRows td:nth-child(2),#adsetRows td:nth-child(5){text-align:center}.critical{background:var(--redbg);color:var(--red)}.watch{background:var(--yellowbg);color:var(--yellow)}.healthy{background:var(--greenbg);color:var(--green)}.insight{background:#fff4ec;border:1px solid var(--brand-soft);border-radius:13px;padding:17px;line-height:1.5;margin:18px 0 5px}.section-head{display:flex;justify-content:space-between;align-items:center;margin:0 0 10px}.campaigns-title{margin:22px 0 10px}.client-sticky-bar{position:sticky;top:0;z-index:5;background:var(--brand);display:flex;align-items:center;gap:32px;padding:0 20px;border-radius:0 0 12px 12px;opacity:0;transform:translateY(-6px);transition:opacity .2s ease,transform .2s ease,padding .2s ease;pointer-events:none}.client-sticky-bar.stuck{padding:16px 20px;opacity:1;transform:translateY(0);pointer-events:auto}.client-sticky-metric{display:flex;flex-direction:column;gap:2px}.client-sticky-metric small{color:#fff;opacity:.85;font-size:11px}.client-sticky-metric strong{color:#fff;font-size:15px;font-weight:700}.filters{display:flex;gap:7px}.filters button,.back{border:1px solid #d0d5dd;background:#fff;border-radius:8px;padding:8px 10px;cursor:pointer}.filters button.active{background:var(--brand);color:#fff;border-color:var(--brand)}.back{border:0;color:var(--brand);background:transparent;padding-left:0;font-weight:700}.table-wrap{overflow:auto;border:1px solid var(--line);border-radius:12px;background:#fff}table{width:100%;border-collapse:collapse;min-width:780px}th,td{padding:13px 14px;border-bottom:1px solid var(--line);text-align:left;font-size:13px}#clientRows tr:hover,#campaignRows tr:hover,#adsetRows tr:hover{outline:1.5px solid var(--brand);outline-offset:-1.5px;background:#fff7f2}th{background:#f9fafb;color:#475467;vertical-align:bottom;white-space:nowrap}.link{border:0;background:transparent;color:var(--brand);font-weight:700;cursor:pointer}.adset{background:#fff;border:1px solid var(--line);border-radius:13px;margin-bottom:14px}.adset-head{display:flex;justify-content:space-between;padding:16px}.ad-row{display:grid;grid-template-columns:1.8fr .7fr .7fr 1fr 2fr;gap:10px;padding:12px 16px;border-top:1px solid var(--line);font-size:13px}.plan-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}.plan-col{background:#fff;border:1px solid var(--line);border-radius:13px;padding:16px}.plan-item{padding:10px;background:#f9fafb;border-radius:8px;margin-bottom:8px;font-size:13px}.trend{font-weight:700;white-space:nowrap}.trend.healthy{color:var(--green)}.trend.watch{color:var(--yellow)}.trend.critical{color:var(--red)}.trend small{display:block;font-weight:500;color:inherit;opacity:.85;font-size:11px}.priority-card{display:flex;align-items:center;gap:16px;background:#fff;border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin-bottom:10px;cursor:pointer}.priority-card:hover{border-color:var(--brand)}.priority-rank{font-size:20px;font-weight:800;color:var(--muted);width:26px;text-align:center;flex-shrink:0}.priority-body{flex:1}.priority-reasons{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}.priority-reason{font-size:12px;background:#f2f4f7;color:var(--muted);padding:3px 9px;border-radius:999px}.priority-score{text-align:right;flex-shrink:0}.priority-score strong{display:block;font-size:22px}.priority-score span{font-size:11px;color:var(--muted)}.info{position:relative;display:inline-flex;align-items:center;justify-content:center;width:14px;height:14px;border-radius:50%;background:#e4e7ec;color:#475467;font-size:10px;font-style:italic;font-weight:400;cursor:help;margin-left:5px;vertical-align:middle}th .info{margin-left:4px}#globalTooltip{position:fixed;z-index:9999;background:#101828;color:#fff;padding:8px 10px;border-radius:8px;font-size:12px;font-weight:400;line-height:1.4;max-width:220px;box-shadow:0 4px 12px rgba(0,0,0,.2);pointer-events:none;opacity:0;visibility:hidden;transition:opacity .1s}#globalTooltip.visible{opacity:1;visibility:visible}#welcome{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:var(--bg)}#welcome.hidden{display:none}.welcome-content{max-width:640px;width:100%}.welcome-eyebrow{display:block;height:20px;width:auto;margin-bottom:14px}.welcome-content h1{font-size:52px;line-height:1.12;letter-spacing:-.02em;margin:0 0 12px}.welcome-sub{color:var(--muted);font-size:19px;line-height:1.55;margin:0 0 30px;max-width:480px}.welcome-priority{margin-bottom:52px;padding-left:18px;border-left:2px solid var(--brand-soft)}.welcome-priority-label{font-size:12px;color:var(--stone);font-weight:700;text-transform:uppercase;letter-spacing:.06em;margin-bottom:10px}.welcome-priority-name{font-size:26px;font-weight:700;font-family:var(--font-display);color:var(--ink);margin-bottom:6px}.welcome-priority-detail{font-size:15px;color:var(--muted)}.welcome-priority-empty{color:var(--muted);font-size:16px;margin:0}.welcome-cta{background:var(--brand);color:#fff;border:0;border-radius:10px;padding:15px 30px;font-size:16px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;gap:10px}.welcome-cta:hover{background:#e85e00}.welcome-cta:disabled{opacity:.6;cursor:default}.welcome-cta:disabled:hover{background:var(--brand)}.welcome-cta-spinner{width:14px;height:14px;border:2px solid rgba(255,255,255,.5);border-top-color:#fff;border-radius:50%;animation:dl-spin .7s linear infinite;display:inline-block}@keyframes dl-spin{to{transform:rotate(360deg)}}.skeleton-text{color:transparent;background:linear-gradient(90deg, var(--line) 25%, #fff 37%, var(--line) 63%);background-size:400% 100%;border-radius:6px;animation:dl-skeleton-pulse 1.4s ease infinite;display:inline-block}.welcome-priority-loading{display:flex;flex-direction:column;gap:8px;padding:18px 20px}.skeleton-line{height:14px;border-radius:6px;background:linear-gradient(90deg, var(--line) 25%, #fff 37%, var(--line) 63%);background-size:400% 100%;animation:dl-skeleton-pulse 1.4s ease infinite}.skeleton-line.short{width:55%}@keyframes dl-skeleton-pulse{0%{background-position:100% 50%}100%{background-position:0 50%}}.inactive-row{opacity:.55}.modal-overlay{position:fixed;inset:0;background:rgba(14,14,14,.5);display:flex;align-items:center;justify-content:center;z-index:1000;padding:20px}.modal-overlay.hidden{display:none}.loading-overlay{position:fixed;inset:0;background:rgba(255,255,255,.65);display:flex;align-items:center;justify-content:center;z-index:1000}.loading-overlay.hidden{display:none}.spinner{width:36px;height:36px;border:3px solid var(--line);border-top-color:var(--brand);border-radius:50%;animation:spin .8s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}.modal-card{background:#fff;border-radius:16px;padding:28px;max-width:560px;width:100%;max-height:90vh;overflow:auto}.modal-card--scrollable{padding:0;overflow:hidden;position:relative;display:flex;flex-direction:column}.modal-card-header{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 16px 14px 24px;border-bottom:1px solid var(--line);flex-shrink:0}.modal-card-inner{padding:24px 28px 28px;overflow:auto;flex:1;min-height:0}.modal-close-btn{width:32px;height:32px;border-radius:9px;background:var(--brand);color:#fff;border:0;font-size:15px;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;font-weight:700;flex-shrink:0}.modal-close-btn:hover{background:#e85e00}.btn-outline{background:#fff;border:1px solid var(--brand);color:var(--brand);border-radius:10px;padding:10px 20px;font-weight:700;cursor:pointer;font-size:14px}.btn-outline:hover{background:var(--brand-soft)}.modal-card h2{margin:0 0 18px;font-size:20px;font-family:var(--font-display)}.modal-card-header h2{margin:0;line-height:1.2}.modal-card h3{margin:20px 0 10px;font-size:13px;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}.modal-hint{color:var(--muted);font-size:12px;line-height:1.5;margin:0 0 12px}.crm-section{margin-top:18px;border-top:1px solid var(--line);padding-top:14px}.crm-section h3{margin:0 0 4px}.crm-section h4{margin:14px 0 4px;font-size:13px;color:var(--muted)}.crm-state-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0;border-bottom:1px solid var(--line)}.crm-state-check{display:flex;align-items:center;gap:8px;font-size:13px}.crm-state-check small{color:var(--muted);font-weight:400}.crm-category-pills{display:flex;gap:6px;flex-wrap:wrap}.crm-pill{border:1px solid var(--line);background:#fff;border-radius:999px;padding:4px 10px;font-size:11px;font-weight:600;cursor:pointer;color:var(--muted)}.crm-pill:disabled{opacity:.4;cursor:not-allowed}.crm-pill.active.intermedio{background:var(--yellowbg);color:var(--yellow);border-color:var(--yellow)}.crm-pill.active.positivo{background:var(--greenbg);color:var(--green);border-color:var(--green)}.crm-pill.active.negativo{background:var(--redbg);color:var(--red);border-color:var(--red)}.form-row{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px}.form-row label{display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--muted);font-weight:600}.form-row input{border:1px solid var(--line);border-radius:8px;padding:9px 10px;font-size:14px;font-family:inherit;color:var(--text)}.form-row select{border:1px solid var(--line);border-radius:8px;padding:9px 10px;font-size:14px;font-family:inherit;color:var(--text);background:#fff;width:100%}.objective-type-toggle{display:flex;gap:8px}.objective-type-btn{flex:1;border:1px solid var(--line);background:#fff;border-radius:8px;padding:9px 10px;font-size:13px;font-weight:600;color:var(--muted);cursor:pointer;font-family:inherit}.objective-type-btn.active{background:var(--brand-soft);color:var(--brand);border-color:var(--brand)}.meta-source-row{display:grid;grid-template-columns:1fr 1fr auto;gap:8px;align-items:start;margin-bottom:8px}.meta-source-row label{display:flex;flex-direction:column;gap:5px;font-size:11px;color:var(--muted)}.meta-source-row input{border:1px solid var(--line);border-radius:8px;padding:8px 9px;font-size:13px;font-family:inherit;color:var(--text)}.label-with-info{display:inline-flex;align-items:center}.meta-account-status{min-height:14px;font-size:11px;font-weight:600}.meta-account-status.pending{color:var(--muted);font-weight:400}.meta-account-status.valid{color:var(--green)}.meta-account-status.invalid{color:var(--red)}.remove-source{border:1px solid var(--line);background:#fff;border-radius:8px;padding:8px 10px;cursor:pointer;color:var(--red);height:37px;margin-top:17px}.add-source-btn{border:1px dashed var(--line);background:#fff;border-radius:8px;padding:8px 12px;cursor:pointer;color:var(--brand);font-weight:600;font-size:13px;margin-top:4px}.modal-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:22px}.btn-primary{background:var(--brand);color:#fff;border:0;border-radius:10px;padding:10px 20px;font-weight:700;cursor:pointer;font-size:14px}.btn-primary:hover{background:#e85e00}.btn-primary:disabled{opacity:.6;cursor:default}.btn-secondary{background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px 20px;font-weight:700;cursor:pointer;color:var(--text);font-size:14px}.confirm-card{max-width:420px;text-align:left}.confirm-eyebrow{display:block;font-family:var(--font-display);font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--brand);font-size:12px;margin-bottom:14px}.confirm-card h2{font-size:19px;margin:0 0 10px}.confirm-card p{color:var(--muted);font-size:14px;line-height:1.5;margin:0}.add-client-row{display:flex;justify-content:center;margin-top:22px;position:sticky;bottom:20px;padding:10px 0}.add-client-row .btn-primary{padding:13px 32px;font-size:15px;border-radius:10px}\n@media(max-width:900px){.app{grid-template-columns:1fr}aside{display:none}main{padding:20px}.metrics,.plan-grid{grid-template-columns:1fr 1fr}#metrics{grid-template-columns:1fr 1fr}.welcome-content h1{font-size:36px}.welcome-sub{font-size:17px}}\n</style></head>\n<body>\n<div id="welcome"><div class="welcome-content"><img class="welcome-eyebrow" alt="human · ai" src="data:image/png;base64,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"><h1 id="welcomeGreeting" class="skeleton-text">Cargando</h1><p class="welcome-sub" id="welcomeSub">Antes de entrar a Meta, mirá qué necesita tu atención hoy.</p><div id="welcomePriority" class="welcome-priority welcome-priority-loading"><div class="skeleton-line"></div><div class="skeleton-line short"></div></div><button class="welcome-cta" id="welcomeCta" onclick="startApp()" disabled><span class="welcome-cta-spinner"></span> Cargando…</button></div></div>\n<div class="app hidden"><aside><div class="brand">Decision Lab</div><div class="sub">MVP v0.1</div><nav><button class="active" onclick="show(\'home\')">Prioridades</button><button onclick="show(\'client\')">Clientes</button><button onclick="show(\'objectives\')">Objetivos</button></nav><button onclick="logout()" style="margin-top:18px;width:100%;border:0;background:transparent;color:#c9beb6;padding:11px;text-align:left;border-radius:8px;cursor:pointer;font-size:14px">Cerrar sesión</button></aside><main>\n<section id="home"><header><div><h1>Prioridades del día</h1><p>Ordená tu jornada antes de abrir Meta.</p></div><span id="prioritiesCount" class="pill healthy"></span></header><div id="prioritiesList"></div></section>\n<section id="client" class="hidden"><header><div><h1>Clientes</h1><p>Objetivos y configuraciones activas.</p></div><span id="clientsCount" class="pill healthy"></span></header><div class="table-wrap"><table><thead><tr><th onclick="sortClientsByName()" style="cursor:pointer">Cliente <span class="sort-arrows"><span id="clientSortArrowUp" class="sort-arrow">▲</span><span id="clientSortArrowDown" class="sort-arrow">▼</span></span></th><th>Objetivo diario</th><th>CPL máximo</th><th>Presupuesto mensual</th><th>Cuentas</th><th>Volumen<span class="info" data-tip="Leads reales del mes vs. el ritmo diario esperado a esta altura del mes.">i</span></th><th>CPL<span class="info" data-tip="CPL real acumulado del mes vs. el CPL máximo mensual acordado.">i</span></th><th>Estado<span class="info" data-tip="Combina Volumen y CPL del mes en curso (50/50 cada uno).">i</span></th><th>Inversión del mes<span class="info" data-tip="Gasto acumulado del mes en curso (dia 1 a ayer), segun Meta.">i</span></th></tr></thead><tbody id="clientRows"></tbody></table></div></section><section id="clientDetail" class="hidden"><button id="clientBackButton" class="back" onclick="goBackFromClientDetail()">← Volver a clientes</button><header><div><div class="client-name-row"><h1 id="clientName"></h1><div class="dots-wrap"><button id="recentDaysBtn" type="button" class="dots-btn" aria-label="Más opciones" onclick="toggleRecentDaysMenu(event)">⋮</button><div id="recentDaysMenu" class="recent-days-menu hidden"><div class="recent-days-menu-title">Últimos</div><div class="recent-days-options"><button type="button" class="recent-days-option" data-days="3" onclick="selectRecentDaysRange(3)">3 días</button><span class="recent-days-sep">|</span><button type="button" class="recent-days-option" data-days="7" onclick="selectRecentDaysRange(7)">7 días</button><span class="recent-days-sep">|</span><button type="button" class="recent-days-option" data-days="14" onclick="selectRecentDaysRange(14)">14 días</button></div></div></div></div><p>Resumen, campañas y diagnóstico.</p></div><span id="clientPill" class="pill"></span></header><div id="metrics" class="metrics"></div><div id="recentDaysPanel" class="recent-days-panel hidden"></div><div id="insight" class="insight"></div><div id="clientStickySentinel"></div><div id="clientStickyBar" class="client-sticky-bar"><div class="client-sticky-metric"><small>Objetivo diario</small><strong id="stickyDailyTarget"></strong></div><div class="client-sticky-metric"><small>CPL prom. 7 días</small><strong id="stickyCplAvg"></strong></div></div><div class="section-head"><h2>Campañas</h2><div class="filters"><button class="active" onclick="filterCampaigns('all',this)">Todas</button><button onclick="filterCampaigns('critical',this)">Críticas</button><button onclick="filterCampaigns('watch',this)">Observación</button><button onclick="filterCampaigns('healthy',this)">Verdes</button></div></div><div class="table-wrap"><table><thead><tr><th>Campaña</th><th class="col-center">Resultados<span class="info" data-tip="Resultados de ayer para esta campaña.">i</span></th><th>Gasto<span class="info" data-tip="Gasto de ayer para esta campaña.">i</span></th><th>CPL<span class="info" data-tip="CPL de ayer para esta campaña.">i</span></th><th class="col-center">Resultados 7 días<span class="info" data-tip="Resultados reales en los últimos 7 días, calculado directamente por Meta.">i</span></th><th>CPL 7 días<span class="info" data-tip="CPL real de los últimos 7 días, calculado directamente por Meta.">i</span></th><th>Estado<span class="info" data-tip="Basado en el CPL de los últimos 7 días vs. el CPL máximo del cliente.">i</span></th><th>Comercial<span class="info" data-tip="Calidad comercial del mes según el CRM: % ponderado de leads positivos/intermedios de esta campaña, cruzando por nombre de campaña. Vacío si el cliente no tiene CRM conectado, no clasificó estados, o no hay leads de esta campaña este mes.">i</span></th><th>Inversión del mes<span class="info" data-tip="Gasto acumulado del mes en curso (dia 1 a ayer) para esta campaña, segun Meta.">i</span></th></tr></thead><tbody id="campaignRows"></tbody></table></div></section><section id="campaign" class="hidden"><button class="back" onclick="show(\'clientDetail\')">← Volver al cliente</button><header><div><h1 id="campaignName"></h1><p>Conjuntos de anuncios activos.</p></div><span id="campaignPill" class="pill"></span></header><div class="table-wrap"><table><thead><tr><th>Conjunto</th><th class="col-center">Resultados<span class="info" data-tip="Resultados de ayer para este conjunto.">i</span></th><th>Gasto<span class="info" data-tip="Gasto de ayer para este conjunto.">i</span></th><th>CPL<span class="info" data-tip="CPL de ayer para este conjunto.">i</span></th><th class="col-center">Resultados 7 días<span class="info" data-tip="Resultados reales en los últimos 7 días, calculado directamente por Meta.">i</span></th><th>CPL 7 días<span class="info" data-tip="CPL real de los últimos 7 días, calculado directamente por Meta.">i</span></th><th>Estado<span class="info" data-tip="Basado en el CPL de los últimos 7 días vs. el CPL máximo del cliente.">i</span></th><th>Comercial<span class="info" data-tip="Calidad comercial por conjunto. Todavía no disponible: falta cruzar el conjunto con el CRM (UTM Term).">i</span></th><th>Inversión del mes<span class="info" data-tip="Gasto acumulado del mes en curso (dia 1 a ayer) para este conjunto, segun Meta. Carga un instante despues que el resto de la fila.">i</span></th></tr></thead><tbody id="adsetRows"></tbody></table></div><div id="commercialSummary" class="commercial-summary hidden"></div></section><section id="adset" class="hidden"><button class="back" onclick="show('campaign')">← Volver al conjunto</button><header><div><h1 id="adsetName"></h1><p>Anuncios de este conjunto, este mes.</p></div><span id="adsetPill" class="pill"></span></header><div id="adHighlights" class="commercial-summary"></div></section>\n<section id="objectives" class="hidden"><header><div><h1>Objetivos</h1><p>Configuración de clientes y metas mensuales.</p></div></header><div class="table-wrap"><table><thead><tr><th onclick="sortObjectivesByName()" style="cursor:pointer">Cliente <span class="sort-arrows"><span id="objectivesSortArrowUp" class="sort-arrow">▲</span><span id="objectivesSortArrowDown" class="sort-arrow">▼</span></span></th><th>Leads mensuales</th><th>CPL objetivo</th><th>CPL máximo</th><th>Presupuesto mensual</th><th>Cuentas</th><th>Estado</th><th></th></tr></thead><tbody id="objectivesRows"></tbody></table></div><div class="add-client-row"><button class="btn-primary" onclick="openObjectiveModal(&#39;create&#39;)">+ Nuevo cliente</button></div></section>\n</main></div><div id="globalTooltip"></div><div id="loadingOverlay" class="loading-overlay hidden"><div class="spinner"></div></div><div id="objectiveModal" class="modal-overlay hidden"><div class="modal-card modal-card--scrollable"><div class="modal-card-header"><h2 id="objectiveModalTitle">Nuevo cliente</h2><button type="button" class="modal-close-btn" onclick="closeObjectiveModalWithConfirm()" aria-label="Cerrar">&#10005;</button></div><div class="modal-card-inner"><div class="form-row"><label>Nombre<input id="objName" type="text" oninput="onObjNameInput()"></label><label>ID interno<input id="objId" type="text" oninput="onObjIdInput()"></label></div><div class="form-row"><label>Leads mensuales<input id="objMonthlyLeads" type="number" min="0"></label><label>CPL objetivo (USD)<input id="objTargetCpl" type="number" min="0" step="0.01"></label></div><div class="form-row"><label>CPL máximo (USD)<input id="objMaxCpl" type="number" min="0" step="0.01"></label><label>Presupuesto mensual (USD)<input id="objMonthlyBudget" type="number" min="0" step="0.01"></label></div><div class="form-row"><label>Tipo de objetivo<input type="hidden" id="objObjectiveType" value="leads"><div class="objective-type-toggle" role="group"><button type="button" class="objective-type-btn active" data-value="leads" onclick="setObjectiveType('leads')">Leads (formulario)</button><button type="button" class="objective-type-btn" data-value="messaging" onclick="setObjectiveType('messaging')">Mensajería (WhatsApp/Messenger)</button></div></label></div><h3>Cuentas de Meta</h3><p class="modal-hint">Si el cliente corre distintos objetivos de campaña (formulario, conversación, etc.) con CPL o valor de lead distinto, cargalos como clientes separados aunque compartan la misma cuenta — un cliente por prefijo/objetivo.</p><div id="objMetaSources"></div><button type="button" class="add-source-btn" onclick="addMetaSourceRow()">+ Agregar cuenta</button><div id="objCrmConnectionSection" class="crm-section"><h3>Conexión al CRM</h3><p class="modal-hint">Opcional. Completá esto para conectar o cambiar el CRM del cliente. Si ya está conectado, dejalo en blanco y no se toca nada.</p><p id="crmConnectionStatus" class="modal-hint hidden"></p><div class="form-row"><label>URL del CRM<input id="crmUrl" type="text" placeholder="https://crm.ejemplo.com" oninput="onCrmCredentialsChanged()"></label><label>Usuario<input id="crmUsername" type="text" oninput="onCrmCredentialsChanged()"></label></div><div class="form-row"><label>Contraseña<input id="crmPassword" type="password" oninput="onCrmCredentialsChanged()"></label><label><span>Client ID<span class="info" data-tip="Lo genera el CRM al crear una app OAuth2 (Admin → OAuth2 Clients and Tokens en SuiteCRM). Pedíselo a tu equipo de IT — el nombre exacto puede variar según el CRM.">i</span></span><input id="crmClientId" type="text" oninput="onCrmCredentialsChanged()"></label></div><div class="form-row"><label><span>Client Secret<span class="info" data-tip="Se genera junto con el Client ID, en el mismo lugar (Admin → OAuth2 Clients and Tokens). Pedíselo a tu equipo de IT.">i</span></span><input id="crmClientSecret" type="password" oninput="onCrmCredentialsChanged()"></label></div><p id="crmSourceFieldHint" class="modal-hint hidden">No encontramos el campo "lead_source" en este CRM. Pedile a tu equipo de IT que te diga cómo se llama el campo que guarda el origen del lead (por ejemplo: Facebook, IVR, Google) y escribilo acá:</p><div id="crmSourceFieldRow" class="form-row hidden"><label><span>Campo de origen<span class="info" data-tip="Probá primero con el valor por defecto (lead_source). Este campo se usa para traer los estados del CRM correspondientes a esta campaña según su origen (ej: Facebook), sin mezclar leads de otras fuentes como IVR o cartera existente.">i</span></span><input id="crmSourceField" type="text" value="lead_source" oninput="onCrmCredentialsChanged()"></label></div><button type="button" class="btn-primary" onclick="testCrmConnection()">Probar conexión y ver orígenes</button><p id="crmTestResult" class="modal-hint"></p><div id="crmSourceValueRow" class="form-row hidden"><label><span>Origen a filtrar<span class="info" data-tip="Elegí un origen para traer solo los estados de los leads correspondientes del CRM. Si dejás &quot;Sin filtrar&quot;, se van a considerar todos los leads sin importar de dónde vinieron.">i</span></span><select id="crmSourceValue" onchange="onCrmSourceValueChanged()"><option value="">Sin filtrar</option></select></label></div></div><div id="objCrmSection" class="crm-section hidden"><h3>Estados del CRM</h3><p class="modal-hint">Elegí qué significa cada estado real del CRM de este cliente. Los que dejes sin tildar no se usan para medir calidad comercial.</p><div id="objCrmStatusList"></div><h4>Sub estados</h4><div id="objCrmSubStatusList"></div></div><div class="modal-actions"><button type="button" class="btn-secondary" onclick="closeObjectiveModalWithConfirm()">Cancelar</button><button type="button" id="objSaveBtn" class="btn-primary" onclick="saveObjective()">Guardar</button></div></div></div></div><div id="confirmModal" class="modal-overlay hidden"><div class="modal-card confirm-card"><span class="confirm-eyebrow">human ai</span><h2 id="confirmModalTitle">Confirmar acción</h2><p id="confirmModalMessage"></p><div class="modal-actions"><button type="button" class="btn-secondary" onclick="closeConfirmModal(false)">Cancelar</button><button type="button" class="btn-primary" id="confirmModalAcceptBtn" onclick="closeConfirmModal(true)">Aceptar</button></div></div></div>\n<script>
let A = null;
let CLIENTS = [];
let PRIORITIES = [];
let currentFilter = 'all';
let clientReturnSection = 'client';
let OBJECTIVES = [];
let objectiveEditingId = null;
let objIdManuallyEdited = false;
let currentMetaSources = [];
let objectiveModalSnapshot = null;

async function logout() {
  const confirmed = await showConfirmModal(
    'Vas a tener que volver a ingresar tu usuario y contraseña.',
    '¿Cerrar sesión?'
  );
  if (!confirmed) return;
  await fetch('/logout', { method: 'POST' }).catch(() => {});
  window.location.href = '/login';
}

function infoIcon(tip) {
  const safeTip = tip.replace(/"/g, '&quot;');
  return `<span class="info" data-tip="${safeTip}">i</span>`;
}

function yesterdayLabel() {
  const d = new Date();
  d.setDate(d.getDate() - 1);
  return d.toLocaleDateString('es-AR', { day: '2-digit', month: '2-digit' });
}

const money = value =>
  value == null ? '—' : `USD ${Number(value).toFixed(2)}`;

const formatNumber = value =>
  value == null ? '—' : Number(value).toLocaleString('es-AR');

const leads = value =>
  value == null ? '—' : Math.ceil(value);

const label = status => ({
  critical: 'Crítico',
  watch: 'Observación',
  healthy: 'En objetivo'
})[status] || status;

const scoreClass = score => ({
  3: 'healthy',
  2: 'watch',
  1: 'critical'
})[score] || 'watch';

function trendArrow(score, invert) {
  if (score == null) return '';
  if (score === 2) return '→';
  return (score === 3) !== invert ? '▲' : '▼';
}

function volumeCell(ratio, score) {
  if (ratio == null || score == null) {
    return '—';
  }

  return `<span class="trend ${scoreClass(score)}">${ratio}% ${trendArrow(score, false)}</span>`;
}

function cplCell(mtdCpl, ratio, score) {
  if (mtdCpl == null || ratio == null || score == null) {
    return '—';
  }

  const diff = Math.round(Math.abs(ratio - 100) * 10) / 10;
  const marginText = ratio <= 100 ? `${diff}% de margen` : `${diff}% excedido`;

  return `
    <span class="trend ${scoreClass(score)}">
      ${money(mtdCpl)}
      <small>${marginText} ${trendArrow(score, true)}</small>
    </span>
  `;
}

function varianceBadge(pct, tip) {
  if (pct == null) {
    return '<span>—</span>';
  }

  const sign = pct > 0 ? '+' : '';
  const tone = pct >= 0 ? 'healthy' : 'critical';
  const safeTip = tip.replace(/"/g, '&quot;');

  return `<span class="trend ${tone}" data-tip="${safeTip}">${sign}${pct}%</span>`;
}

const budgetVarianceCell = pct =>
  varianceBadge(pct, 'Gasto real de ayer vs. la suma de los presupuestos configurados en Meta para las campañas activas.');

const impressionsVarianceCell = pct =>
  varianceBadge(pct, 'Impresiones de ayer vs. las del mismo día de la semana anterior.');

const leadsVarianceCell = pct =>
  varianceBadge(pct, 'Leads de ayer vs. los del mismo día de la semana anterior.');

function budgetActionSentence(client, summary) {
  if (summary.budget_action_pct == null) {
    return '';
  }

  const cplText = money(summary.seven_cpl);

  if (summary.budget_action_direction === 'subir') {
    return `Para alcanzar los ${leads(client.daily_target)} leads diarios con el CPL promedio de los últimos 7 días (${cplText}), deberías subir el presupuesto un ${summary.budget_action_pct}%.`;
  }

  return `Ya estás gastando por encima de lo necesario para alcanzar los ${leads(client.daily_target)} leads diarios al CPL promedio de 7 días (${cplText}); podés bajar el presupuesto un ${summary.budget_action_pct}%.`;
}

const badge = status =>
  `<span class="pill ${status}">${label(status)}</span>`;

const TREND_ARROW = { up: '▲', down: '▼', flat: '→' };

function trendCell(text, trendValue, invert, tip) {
  if (!trendValue) {
    return text;
  }

  const arrow = TREND_ARROW[trendValue];
  const improved = trendValue === 'flat'
    ? null
    : (invert ? trendValue === 'down' : trendValue === 'up');
  const tone = improved == null ? 'watch' : (improved ? 'healthy' : 'critical');
  const tipAttr = tip ? ` data-tip="${tip.replace(/"/g, '&quot;')}"` : '';

  return `<span class="trend ${tone}"${tipAttr}>${text} ${arrow}</span>`;
}

function sevenDayTrendTip(currentText, previousText) {
  return previousText == null
    ? null
    : `${currentText} en los últimos 7 días vs. ${previousText} en los 7 días anteriores.`;
}

async function init() {
  [CLIENTS, A, PRIORITIES, OBJECTIVES] = await Promise.all([
    fetch('/api/clients').then(response => response.json()),
    fetch('/api/analysis').then(response => response.json()),
    fetch('/api/priorities').then(response => response.json()),
    fetch('/api/objectives').then(response => response.json()),
  ]);

  renderWelcome();
  renderHome();
  renderClients();
  renderClientDetail();
  renderObjectives();
  setupClientStickyBar();
}

async function refreshAllData() {
  CLIENTS = await fetch('/api/clients').then(response => response.json());
  PRIORITIES = await fetch('/api/priorities').then(response => response.json());
  OBJECTIVES = await fetch('/api/objectives').then(response => response.json());

  renderHome();
  renderClients();
  renderObjectives();
}

function greetingWord() {
  const hour = new Date().getHours();

  if (hour < 12) return 'Buenos días';
  if (hour < 19) return 'Buenas tardes';
  return 'Buenas noches';
}

function renderWelcome() {
  welcomeGreeting.classList.remove('skeleton-text');
  welcomeGreeting.textContent = `${greetingWord()}, Simón`;

  const cta = document.getElementById('welcomeCta');
  cta.disabled = false;
  cta.innerHTML = 'Comenzar <span aria-hidden="true">→</span>';

  welcomePriority.classList.remove('welcome-priority-loading');

  if (!PRIORITIES.length) {
    welcomePriority.innerHTML = '<p class="welcome-priority-empty">No hay clientes activos para revisar hoy.</p>';
    return;
  }

  const top = PRIORITIES[0];

  welcomePriority.innerHTML = `
    <div class="welcome-priority-label">Prioridad del día</div>
    <div class="welcome-priority-name">${top.name}</div>
    <div class="welcome-priority-detail">Ayer ${top.yesterday_leads}/${leads(top.daily_target)} leads · Puntaje de urgencia ${top.score}</div>
  `;
}

function startApp() {
  document.getElementById('welcome').classList.add('hidden');
  document.querySelector('.app').classList.remove('hidden');
  show('home');
}

const NAV_SECTION_BY_ID = {
  home: 0,
  client: 1,
  clientDetail: 1,
  campaign: 1,
  adset: 1,
  objectives: 2,
};

function show(id) {
  document
    .querySelectorAll('main section')
    .forEach(section => section.classList.add('hidden'));

  document.getElementById(id).classList.remove('hidden');

  // El menu "Ultimos" queda abierto si se navega a otra seccion (ej. a
  // ver una campana) sin cerrarlo antes: como show() es el punto por el
  // que pasa cualquier cambio de seccion, cerrarlo aca cubre todos los
  // caminos de vuelta, no solo el de openClient().
  document.getElementById('recentDaysMenu')?.classList.add('hidden');

  const navButtons = document.querySelectorAll('nav button');

  navButtons.forEach(item => item.classList.remove('active'));

  const navIndex = NAV_SECTION_BY_ID[id];

  if (navIndex != null) {
    navButtons[navIndex].classList.add('active');
  }

  window.scrollTo(0, 0);
}

function priorityReasons(item) {
  const reasons = [];

  if (item.deficit > 0) {
    reasons.push(`Faltan ${leads(item.deficit)} leads de ayer`);
  }

  if (item.critical_count > 0) {
    reasons.push(
      `${item.critical_count} campaña${item.critical_count > 1 ? 's' : ''} crítica${item.critical_count > 1 ? 's' : ''}`
    );
  }

  if (item.watch_count > 0) {
    reasons.push(`${item.watch_count} en observación`);
  }

  if (item.worsening_ratio > 0) {
    reasons.push(`CPL de ayer ${item.worsening_ratio}% peor que el promedio semanal`);
  }

  if (!reasons.length) {
    reasons.push('Sin alertas, dentro de lo esperado');
  }

  return reasons;
}

function priorityScoreTip(item) {
  return (
    `Déficit de ayer: ${item.deficit_ratio}% (peso 40%). ` +
    `Campañas críticas/observación: ${item.critical_ratio}% (peso 35%). ` +
    `CPL de ayer vs. promedio 7 días: ${item.worsening_ratio}% peor (peso 15%). ` +
    `Presupuesto relativo de la cartera: ${item.budget_ratio}% (peso 10%).`
  );
}

function renderHome() {
  prioritiesCount.textContent = `${PRIORITIES.length} clientes activos`;

  prioritiesList.innerHTML = PRIORITIES.map((item, index) => `
    <div class="priority-card" onclick="openClient('${item.id}', 'home')">
      <div class="priority-rank">${index + 1}</div>
      <div class="priority-body">
        <h2 style="margin:0 0 4px">${item.name}</h2>
        <p>
          Ayer ${item.yesterday_leads}/${leads(item.daily_target)} leads ·
          ${money(item.yesterday_cpl)} CPL
        </p>
        <div class="priority-reasons">
          ${priorityReasons(item).map(reason => `<span class="priority-reason">${reason}</span>`).join('')}
        </div>
      </div>
      <div class="priority-score">
        <strong>${item.score}${infoIcon(priorityScoreTip(item))}</strong>
        <span>puntaje urgencia</span>
      </div>
    </div>
  `).join('');
}

let clientSortDir = null;

function sortClientsByName() {
  clientSortDir = clientSortDir === 'asc' ? 'desc' : 'asc';
  CLIENTS.sort((a, b) =>
    a.name.localeCompare(b.name, 'es') * (clientSortDir === 'asc' ? 1 : -1)
  );
  document.getElementById('clientSortArrowUp').classList.toggle('active', clientSortDir === 'asc');
  document.getElementById('clientSortArrowDown').classList.toggle('active', clientSortDir === 'desc');
  renderClients();
}

function renderClients() {
  clientsCount.textContent = `${CLIENTS.length} clientes activos`;

  clientRows.innerHTML = CLIENTS.map(client => client.error ? `
    <tr onclick="openClient('${client.id}')" style="cursor:pointer">
      <td><strong>${client.name}</strong></td>
      <td>—</td>
      <td>${money(client.max_cpl)}</td>
      <td>${money(client.monthly_budget)}</td>
      <td>${client.accounts}</td>
      <td>—</td>
      <td>—</td>
      <td><span class="pill critical">Error</span>${infoIcon(client.error)}</td>
      <td>—</td>
    </tr>
  ` : `
    <tr onclick="openClient('${client.id}')" style="cursor:pointer">
      <td><strong>${client.name}</strong></td>
      <td>${leads(client.daily_target)} leads</td>
      <td>${money(client.max_cpl)}</td>
      <td>${money(client.monthly_budget)}</td>
      <td>${client.accounts}</td>
      <td>${volumeCell(client.volume_ratio, client.volume_score)}</td>
      <td>${cplCell(client.mtd_cpl, client.cpl_ratio, client.cpl_score)}</td>
      <td>${badge(client.status)}</td>
      <td>${money(client.mtd_spend)}</td>
    </tr>
  `).join('');
}

function showLoadingOverlay() {
  document.getElementById('loadingOverlay').classList.remove('hidden');
}

function hideLoadingOverlay() {
  document.getElementById('loadingOverlay').classList.add('hidden');
}

async function openClient(id, from = 'client') {
  showLoadingOverlay();

  try {
    A = await fetch(`/api/analysis/${id}`)
      .then(response => response.json());

    if (A.error) {
      alert(A.error);
      return;
    }

    currentFilter = 'all';
    clientReturnSection = from;
    clientBackButton.textContent = from === 'home'
      ? '← Volver a prioridades'
      : '← Volver a clientes';

    document.getElementById('clientStickyBar').classList.remove('stuck');
    window.scrollTo(0, 0);
    resetRecentDaysPanel();

    renderClientDetail();
    show('clientDetail');
  } finally {
    hideLoadingOverlay();
  }
}

function goBackFromClientDetail() {
  show(clientReturnSection);
}

function renderClientDetail() {
  const client = A.client;
  const summary = A.summary;

  clientName.textContent = client.name;
  clientPill.className = `pill ${summary.client_status}`;
  clientPill.textContent = label(summary.client_status);

  metrics.innerHTML = `
    <div class="metric">
      <small>Objetivo diario</small>
      <strong>${leads(client.daily_target)} leads</strong>
    </div>

    <div class="metric">
      <div class="metric-top">
        <small>Ayer</small>
        ${leadsVarianceCell(summary.leads_variance_pct)}
      </div>
      <strong>${client.yesterday_leads} leads</strong>
      <span>${money(summary.yesterday_cpl)} CPL</span>
      <span>CPL Máx. ${money(client.max_cpl)}</span>
    </div>

    <div class="metric">
      <small>Promedio 7 días</small>
      <strong>${leads(summary.avg_7)} leads</strong>
      <span>${money(summary.seven_cpl)} CPL</span>
    </div>

    <div class="metric">
      <div class="metric-top">
        <small>Impresiones de ayer</small>
        ${impressionsVarianceCell(summary.impressions_variance_pct)}
      </div>
      <strong>${formatNumber(summary.total_impressions)}</strong>
    </div>

    <div class="metric">
      <div class="metric-top">
        <small>Presupuesto de ayer</small>
        ${budgetVarianceCell(summary.budget_variance_pct)}
      </div>
      <strong>${money(client.yesterday_spend)}</strong>
    </div>

    <div class="metric">
      <small>Presupuesto consumido</small>
      <strong>${money(summary.mtd_spend)}</strong>
      <span>${clientPositiveBreakdownText(A.campaigns)}</span>
    </div>
  `;

  insight.textContent =
    `Faltaron ${leads(summary.deficit)} leads. ${budgetActionSentence(client, summary)}`.trim();

  document.getElementById('stickyDailyTarget').textContent = `${leads(client.daily_target)} leads`;
  document.getElementById('stickyCplAvg').textContent = money(summary.seven_cpl);

  renderCampaigns();
}

let recentDaysActive = null;

function updateRecentDaysMenuLabels() {
  document.querySelectorAll('.recent-days-option').forEach(btn => {
    const days = Number(btn.dataset.days);
    btn.classList.toggle('active', days === recentDaysActive);
  });
}

function resetRecentDaysPanel() {
  recentDaysActive = null;
  document.getElementById('recentDaysMenu').classList.add('hidden');
  document.getElementById('recentDaysPanel').classList.add('hidden');
  updateRecentDaysMenuLabels();
}

function toggleRecentDaysMenu(event) {
  event.stopPropagation();
  document.getElementById('recentDaysMenu').classList.toggle('hidden');
}

document.addEventListener('click', () => {
  document.getElementById('recentDaysMenu')?.classList.add('hidden');
});

async function selectRecentDaysRange(days) {
  document.getElementById('recentDaysMenu').classList.add('hidden');
  const panel = document.getElementById('recentDaysPanel');

  if (recentDaysActive === days) {
    recentDaysActive = null;
    panel.classList.add('hidden');
    updateRecentDaysMenuLabels();
    return;
  }

  recentDaysActive = days;
  updateRecentDaysMenuLabels();

  const requestedClientId = A.client.id;
  const requestedDays = days;
  panel.classList.remove('hidden');
  panel.innerHTML = recentDaysHeader('Cargando días anteriores…');

  try {
    const response = await fetch(`/api/client/${requestedClientId}/recent-days?days=${requestedDays}`);

    if (!response.ok) {
      throw new Error('recent-days fetch failed');
    }

    const rows = await response.json();

    if (recentDaysActive !== requestedDays || A.client.id !== requestedClientId) {
      return;
    }

    renderRecentDaysPanel(rows);
  } catch (err) {
    if (recentDaysActive !== requestedDays || A.client.id !== requestedClientId) {
      return;
    }

    panel.innerHTML = recentDaysHeader('No se pudo cargar la información de días anteriores.');
  }
}

function recentDayLabel(isoDate) {
  const d = new Date(`${isoDate}T00:00:00`);
  return d.toLocaleDateString('es-AR', { weekday: 'short', day: '2-digit', month: '2-digit' });
}

function closeRecentDaysPanel() {
  recentDaysActive = null;
  document.getElementById('recentDaysPanel').classList.add('hidden');
  updateRecentDaysMenuLabels();
}

function recentDaysHeader(caption) {
  return `
    <div class="recent-days-caption-row">
      <p class="recent-days-caption">${caption}</p>
      <button type="button" class="recent-days-close" onclick="closeRecentDaysPanel()">Volver a ver solo ayer</button>
    </div>
  `;
}

function renderRecentDaysPanel(days) {
  const panel = document.getElementById('recentDaysPanel');

  if (!days.length) {
    panel.innerHTML = recentDaysHeader('No hay datos para los días anteriores a ayer.');
    return;
  }

  const rows = days.map(d => `
    <tr>
      <td>${recentDayLabel(d.date)}</td>
      <td>${leads(d.leads)}</td>
      <td>${money(d.cpl)}</td>
      <td>${formatNumber(d.impressions)}</td>
      <td>${money(d.spend)}</td>
    </tr>
  `).join('');

  panel.innerHTML = `
    ${recentDaysHeader('Días anteriores a ayer')}
    <table>
      <tr><th>Día</th><th>Leads</th><th>CPL</th><th>Impresiones</th><th>Presupuesto</th></tr>
      ${rows}
    </table>
  `;
}

let clientStickyObserver = null;

function setupClientStickyBar() {
  const sentinel = document.getElementById('clientStickySentinel');
  const bar = document.getElementById('clientStickyBar');

  if (!sentinel || !bar || clientStickyObserver) return;

  clientStickyObserver = new IntersectionObserver(
    ([entry]) => bar.classList.toggle('stuck', !entry.isIntersecting),
    { threshold: 0 },
  );

  clientStickyObserver.observe(sentinel);
}

function filterCampaigns(filter, button) {
  currentFilter = filter;

  document
    .querySelectorAll('.filters button')
    .forEach(item => item.classList.remove('active'));

  button.classList.add('active');
  renderCampaigns();
}

function clientPositiveBreakdownText(campaigns) {
  const counts = {};

  (campaigns || []).forEach(campaign => {
    const breakdown = campaign.commercial_summary?.category_breakdown || [];
    breakdown
      .filter(item => item.category === 'positivo')
      .forEach(item => {
        counts[item.label] = (counts[item.label] || 0) + item.count;
      });
  });

  const entries = Object.entries(counts);
  if (!entries.length) return 'Sin datos verdes este mes.';

  return entries.map(([label, count]) => `${count} ${label}`).join(', ');
}

function comercialCell(pct, leadsClassified, breakdown) {
  if (pct == null) return '—';
  const scoreClassName = pct >= 70 ? 'healthy' : pct >= 40 ? 'watch' : 'critical';
  const positivos = (breakdown || []).filter(item => item.category === 'positivo');
  const tip = positivos.length
    ? positivos.map(item => `${item.count} ${item.label}`).join(', ')
    : 'Sin leads en estado verde este mes.';
  const tipAttr = ` data-tip="${tip.replace(/"/g, '&quot;')}"`;
  return `<div class="comercial-cell"><span class="pill ${scoreClassName}">${pct}%</span><small${tipAttr}>${leadsClassified} leads</small></div>`;
}

function renderCampaigns() {
  campaignRows.innerHTML = A.campaigns
    .filter(
      campaign =>
        currentFilter === 'all' ||
        campaign.status === currentFilter
    )
    .map(campaign => `
      <tr onclick="openCampaign('${campaign.id}')" style="cursor:pointer">
        <td><strong>${campaign.name}</strong></td>
        <td>${campaign.results}</td>
        <td>${money(campaign.spend)}</td>
        <td>${money(campaign.cpl)}</td>
        <td>${trendCell(
          campaign.seven_day_results,
          campaign.results_trend,
          false,
          sevenDayTrendTip(campaign.seven_day_results, campaign.previous_seven_day_results)
        )}</td>
        <td>${trendCell(
          money(campaign.seven_day_cpl),
          campaign.cpl_trend,
          true,
          sevenDayTrendTip(money(campaign.seven_day_cpl), campaign.previous_seven_day_cpl != null ? money(campaign.previous_seven_day_cpl) : null)
        )}</td>
        <td>${badge(campaign.status)}</td>
        <td>${comercialCell(campaign.crm_quality_pct, campaign.crm_leads_classified, campaign.commercial_summary?.category_breakdown)}</td>
        <td>${money(campaign.commercial_summary?.spend)}</td>
      </tr>
    `)
    .join('');
}

function commercialBlock(name, summary, opts = {}) {
  const label = opts.active === false ? `${name} — pausado` : name;
  const blockClass = opts.adset ? 'commercial-block commercial-block-adset' : 'commercial-block';
  const breakdown = summary.category_breakdown || [];

  // Ojo: leads=0 no implica breakdown vacio. A nivel anuncio, el "leads"
  // de Meta y las oportunidades del CRM se cruzan por ad_id de forma
  // independiente y pueden no coincidir para UN anuncio puntual (aunque
  // si cuadren en el conjunto agregado) -- si hay breakdown, siempre se
  // muestra, nunca se lo pisa con "sin gasto ni leads".
  if (!summary.leads && !breakdown.length) {
    return `<div class="${blockClass}"><p class="commercial-block-header">${label}: sin gasto ni leads este mes.</p></div>`;
  }

  if (!breakdown.length) {
    return `<div class="${blockClass}"><p class="commercial-block-header">${label}: hasta la fecha, con ${money(summary.spend)} generó ${summary.leads} leads, todavía sin datos de CRM clasificados.</p></div>`;
  }

  const items = breakdown.map(item => `<li>${item.count} en ${item.label}</li>`).join('');

  let costNote = '';
  if (summary.positive_label) {
    const etiqueta = summary.positive_label;
    // Con leads=0 y de todos modos oportunidades (posible a nivel anuncio,
    // ver comentario arriba), "0 leads por cada X" no dice nada util -- se
    // omite esa parte y queda solo el costo.
    costNote = summary.leads
      ? `<p class="commercial-cost-note">Necesitaste ${summary.leads_per_opportunity} leads por cada ${etiqueta}, a un costo de ${money(summary.cost_per_opportunity)} por cada ${etiqueta}.</p>`
      : `<p class="commercial-cost-note">Costo de ${money(summary.cost_per_opportunity)} por cada ${etiqueta}.</p>`;
  }

  const spendLeadsText = summary.leads
    ? `hasta la fecha, con ${money(summary.spend)} ha generado ${summary.leads} leads:`
    : `hasta la fecha, con ${money(summary.spend)} generó:`;

  return `<div class="${blockClass}"><p class="commercial-block-header">${label}: ${spendLeadsText}</p><ul class="commercial-breakdown">${items}</ul>${costNote}</div>`;
}

const _adCommercialCache = {};

function adThumbnail(ad) {
  return ad.thumbnail_url
    ? `<img class="ad-thumbnail" src="${ad.thumbnail_url}" alt="" loading="lazy">`
    : '<div class="ad-thumbnail ad-thumbnail-empty"></div>';
}

function adBlock(ad, wrapperClass) {
  return `<div class="${wrapperClass}">${adThumbnail(ad)}<div class="ad-block-body">${commercialBlock(ad.name, ad, { active: ad.active })}</div></div>`;
}

function renderAdHighlights(ads) {
  if (!ads.length) {
    return '<p class="commercial-loading">Sin anuncios con datos este mes.</p>';
  }

  // Prioridad: TODOS los anuncios con estado verde primero y mas grande
  // (sin tope, ordenados por cantidad de estado verde y despues por
  // leads), esten activos o pausados -- si tuvieron estado verde este mes
  // (de inicio de mes a la fecha) cuentan igual. El resto solo entra como
  // mencion secundaria, y unicamente si nadie tiene estado verde todavia
  // se muestra el que mas leads trajo, solo.
  const green = ads
    .filter(ad => ad.opportunities > 0)
    .sort((a, b) => b.opportunities - a.opportunities || b.leads - a.leads);

  const topByLeads = ads.reduce(
    (best, ad) => (!best || ad.leads > best.leads ? ad : best),
    null
  );

  if (!green.length) {
    if (!topByLeads || !topByLeads.leads) {
      return '<p class="commercial-loading">Ningún anuncio generó leads todavía este mes.</p>';
    }
    return adBlock(topByLeads, 'commercial-ad-highlight');
  }

  const greenIntro = green.length > 1
    ? '<p class="commercial-ads-group-label">Anuncios con estado verde en este conjunto:</p>'
    : '';

  const greenHtml = green
    .map(ad => adBlock(ad, 'commercial-ad-highlight'))
    .join('');

  const showSecondary = topByLeads
    && topByLeads.leads > 0
    && !green.some(ad => ad.id === topByLeads.id);

  const secondaryHtml = showSecondary
    ? `<p class="commercial-ads-group-label commercial-ads-group-label-secondary">Además, el anuncio con más leads todavía sin estado verde:</p>${adBlock(topByLeads, 'commercial-ad-secondary')}`
    : '';

  return greenIntro + greenHtml + secondaryHtml;
}

let currentAdsetId = null;

function openAdset(campaignId, adsetId) {
  const campaign = A.campaigns.find(item => item.id === campaignId);
  const adset = campaign?.adsets.find(item => item.id === adsetId);

  if (!adset) {
    return;
  }

  adsetName.textContent = adset.name;
  adsetPill.className = `pill ${adset.status}`;
  adsetPill.textContent = label(adset.status);

  currentAdsetId = adsetId;

  const container = document.getElementById('adHighlights');
  const cacheKey = `${A.client.id}:${adsetId}`;

  container.innerHTML = _adCommercialCache[cacheKey]
    || '<p class="commercial-loading">Cargando anuncios…</p>';

  if (!_adCommercialCache[cacheKey]) {
    loadAdHighlights(A.client.id, adsetId);
  }

  show('adset');
}

async function loadAdHighlights(clientId, adsetId) {
  const container = document.getElementById('adHighlights');
  const cacheKey = `${clientId}:${adsetId}`;

  try {
    const response = await fetch(`/api/client/${clientId}/adset/${adsetId}/ad-commercial-summary`);

    if (!response.ok) {
      throw new Error('ad-commercial-summary fetch failed');
    }

    const { ads } = await response.json();

    const html = renderAdHighlights(ads);
    _adCommercialCache[cacheKey] = html;

    if (currentAdsetId !== adsetId || A.client.id !== clientId) {
      return;
    }

    container.innerHTML = html;
  } catch (err) {
    if (currentAdsetId !== adsetId || A.client.id !== clientId) {
      return;
    }

    container.innerHTML = '<p class="commercial-loading">No se pudo cargar el detalle por anuncio.</p>';
  }
}

function previousMonthBlock(summary) {
  const totals = summary?.totals || [];

  if (!totals.length) {
    return '';
  }

  const esUnico = totals.length === 1;
  const totalsText = totals.map(t => `${t.count} ${t.label}`).join(' y ');
  const pronombre = esUnico ? 'la cual vino' : 'las cuales vinieron';

  const items = summary.by_adset
    .map(adset => {
      const itemsText = esUnico
        ? `${adset.items[0].count}`
        : adset.items.map(i => `${i.count} ${i.label}`).join(', ');
      return `<li>${adset.name} generó ${itemsText}</li>`;
    })
    .join('');

  return `<div class="commercial-block commercial-block-previous"><p class="commercial-block-header">Ten en cuenta que el mes pasado, esta campaña generó ${totalsText}, ${pronombre} de:</p><ul class="commercial-breakdown">${items}</ul></div>`;
}

let currentCommercialCampaignId = null;

function renderCommercialSummary(campaign) {
  const container = document.getElementById('commercialSummary');
  container.classList.remove('hidden');
  container.innerHTML = `
    ${commercialBlock(campaign.name, campaign.commercial_summary)}
    <div id="commercialSummaryAdsets" class="commercial-adsets">
      <p class="commercial-loading">Cargando detalle por conjunto…</p>
    </div>
  `;
}

async function loadCommercialSummaryAdsets(clientId, accountId, campaignId) {
  const container = document.getElementById('commercialSummaryAdsets');

  if (!accountId) {
    container.innerHTML = '';
    return;
  }

  try {
    const response = await fetch(
      `/api/client/${clientId}/campaign/${campaignId}/adset-commercial-summary?account_id=${encodeURIComponent(accountId)}`
    );

    if (!response.ok) {
      throw new Error('adset-commercial-summary fetch failed');
    }

    const { adsets, previous_month_summary: previousMonthSummary } = await response.json();

    if (currentCommercialCampaignId !== campaignId || A.client.id !== clientId) {
      return;
    }

    // adset.spend acá ya es el gasto acumulado del mes (MTD), no el de
    // ayer -- mismo pedido que ya se hacía para la leyenda comercial, solo
    // que ademas completa la columna de la tabla cruda una vez que llega
    // (por eso arranca en "—" y no en simultaneo con el resto de la fila).
    adsets.forEach(adset => {
      const cell = document.querySelector(`[data-adset-mtd-spend="${adset.id}"]`);
      if (cell) {
        cell.textContent = money(adset.spend);
      }
    });

    const adsetLines = adsets
      .map(adset => commercialBlock(adset.name, adset, { active: adset.active, adset: true }))
      .join('');

    const previousMonthLine = previousMonthBlock(previousMonthSummary);

    container.innerHTML = adsetLines + previousMonthLine;
  } catch (err) {
    if (currentCommercialCampaignId !== campaignId || A.client.id !== clientId) {
      return;
    }

    container.innerHTML = '<p class="commercial-loading">No se pudo cargar el detalle por conjunto.</p>';
  }
}

function openCampaign(id) {
  const campaign = A.campaigns.find(item => item.id === id);

  campaignName.textContent = campaign.name;
  // Sin el CPL de ayer al lado: el estado de la campana se calcula con
  // el CPL de 7 dias, no con el de ayer, y mostrar ese numero al lado
  // del estado confundia (parecia ser el criterio, pero no lo es).
  campaignPill.className = `pill ${campaign.status}`;
  campaignPill.textContent = label(campaign.status);

  adsetRows.innerHTML = campaign.adsets.length
    ? campaign.adsets.map(adset => `
        <tr onclick="openAdset('${campaign.id}', '${adset.id}')" style="cursor:pointer">
          <td><strong>${adset.name}</strong></td>
          <td>${adset.results}</td>
          <td>${money(adset.spend)}</td>
          <td>${money(adset.cpl)}</td>
          <td>${trendCell(
            adset.seven_day_results,
            adset.results_trend,
            false,
            sevenDayTrendTip(adset.seven_day_results, adset.previous_seven_day_results)
          )}</td>
          <td>${trendCell(
            money(adset.seven_day_cpl),
            adset.cpl_trend,
            true,
            sevenDayTrendTip(money(adset.seven_day_cpl), adset.previous_seven_day_cpl != null ? money(adset.previous_seven_day_cpl) : null)
          )}</td>
          <td>${badge(adset.status)}</td>
          <td>${comercialCell(adset.crm_quality_pct, adset.crm_leads_classified, adset.category_breakdown)}</td>
          <td data-adset-mtd-spend="${adset.id}">—</td>
        </tr>
      `).join('')
    : '<tr><td colspan="8">Sin conjuntos activos para esta campaña.</td></tr>';

  currentCommercialCampaignId = id;
  renderCommercialSummary(campaign);
  loadCommercialSummaryAdsets(A.client.id, campaign.account_id, id);

  show('campaign');
}

let confirmModalResolve = null;

function showConfirmModal(message, title = 'Confirmar acción') {
  confirmModalTitle.textContent = title;
  confirmModalMessage.textContent = message;
  confirmModal.classList.remove('hidden');

  return new Promise(resolve => {
    confirmModalResolve = resolve;
  });
}

function closeConfirmModal(result) {
  confirmModal.classList.add('hidden');

  if (confirmModalResolve) {
    confirmModalResolve(result);
    confirmModalResolve = null;
  }
}

async function showAlertModal(message, title = 'Atención', acceptLabel = 'Aceptar') {
  const cancelBtn = document.querySelector('#confirmModal .btn-secondary');
  const acceptBtn = document.getElementById('confirmModalAcceptBtn');
  cancelBtn.style.display = 'none';
  acceptBtn.textContent = acceptLabel;

  await showConfirmModal(message, title);

  cancelBtn.style.display = '';
  acceptBtn.textContent = 'Aceptar';
}

let objectivesSortDir = null;

function sortObjectivesByName() {
  objectivesSortDir = objectivesSortDir === 'asc' ? 'desc' : 'asc';
  OBJECTIVES.sort((a, b) =>
    a.name.localeCompare(b.name, 'es') * (objectivesSortDir === 'asc' ? 1 : -1)
  );
  document.getElementById('objectivesSortArrowUp').classList.toggle('active', objectivesSortDir === 'asc');
  document.getElementById('objectivesSortArrowDown').classList.toggle('active', objectivesSortDir === 'desc');
  renderObjectives();
}

function renderObjectives() {
  objectivesRows.innerHTML = OBJECTIVES.map(client => `
    <tr class="${client.active ? '' : 'inactive-row'}">
      <td><strong>${client.name}</strong></td>
      <td>${formatNumber(client.objectives.monthly_leads)}</td>
      <td>${money(client.objectives.target_cpl)}</td>
      <td>${money(client.objectives.max_cpl)}</td>
      <td>${money(client.objectives.monthly_budget)}</td>
      <td>${client.meta_sources.length}</td>
      <td>${client.active ? '<span class="pill healthy">Activo</span>' : '<span class="pill critical">Inactivo</span>'}</td>
      <td>
        <button class="link" onclick="openObjectiveModal('edit', '${client.id}')">Editar</button>
        <button class="link" onclick="toggleClientActive('${client.id}')">${client.active ? 'Desactivar' : 'Activar'}</button>
      </td>
    </tr>
  `).join('');
}

function slugify(text) {
  return text
    .toLowerCase()
    .normalize('NFD')
    .replace(/[\\u0300-\\u036f]/g, '')
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/(^-+|-+$)/g, '');
}

function onObjNameInput() {
  if (!objIdManuallyEdited) {
    objId.value = slugify(objName.value);
  }
}

function onObjIdInput() {
  objIdManuallyEdited = true;
}

function renderMetaSourceRows() {
  objMetaSources.innerHTML = currentMetaSources.map((source, index) => `
    <div class="meta-source-row">
      <label>ID de cuenta de Meta
        <input type="text" value="${source.ad_account_id}" placeholder="act_..." oninput="currentMetaSources[${index}].ad_account_id = this.value; scheduleMetaAccountValidation(${index})">
        <small class="meta-account-status" id="metaAccountStatus-${index}"></small>
      </label>
      <label><span class="label-with-info">Prefijo de las campañas${infoIcon('Tiene que estar escrito exactamente igual a como figura en Meta: mayúsculas o minúsculas no importan, pero sí los espacios y guiones. Si el cliente usa más de una nomenclatura distinta, escribí cada una separada por coma — se van a buscar campañas que empiecen con cualquiera de ellas.')}</span>
        <input type="text" value="${source.campaign_prefixes.join(', ')}" placeholder="PSG - POR - FORM" oninput="currentMetaSources[${index}].campaign_prefixes = this.value.split(',').map(p => p.trim()).filter(Boolean)">
      </label>
      <button type="button" class="remove-source" onclick="removeMetaSourceRow(${index})" ${currentMetaSources.length <= 1 ? 'disabled' : ''}>✕</button>
    </div>
  `).join('');
}

function addMetaSourceRow() {
  currentMetaSources.push({ ad_account_id: '', campaign_prefixes: [] });
  renderMetaSourceRows();
}

function removeMetaSourceRow(index) {
  currentMetaSources.splice(index, 1);
  metaAccountValidationTimers = {};
  renderMetaSourceRows();
}

let metaAccountValidationTimers = {};

function scheduleMetaAccountValidation(index) {
  clearTimeout(metaAccountValidationTimers[index]);

  const statusEl = document.getElementById(`metaAccountStatus-${index}`);
  const value = (currentMetaSources[index]?.ad_account_id || '').trim();

  if (!statusEl) return;

  if (!value) {
    statusEl.textContent = '';
    statusEl.className = 'meta-account-status';
    return;
  }

  statusEl.textContent = 'Verificando…';
  statusEl.className = 'meta-account-status pending';

  metaAccountValidationTimers[index] = setTimeout(
    () => validateMetaAccount(index, value),
    600,
  );
}

async function validateMetaAccount(index, value) {
  const statusEl = document.getElementById(`metaAccountStatus-${index}`);
  if (!statusEl) return;

  let result;

  try {
    const response = await fetch(`/api/meta/validate-account?account_id=${encodeURIComponent(value)}`);
    result = await response.json();
  } catch (err) {
    result = { valid: false, detail: 'No se pudo verificar (revisá tu conexión).' };
  }

  // El usuario puede haber seguido tipeando mientras esperábamos la respuesta.
  const currentValue = (currentMetaSources[index]?.ad_account_id || '').trim();
  if (currentValue !== value) return;

  const freshStatusEl = document.getElementById(`metaAccountStatus-${index}`);
  if (!freshStatusEl) return;

  if (result.valid) {
    freshStatusEl.textContent = `✓ ${result.name || 'Cuenta válida'}`;
    freshStatusEl.className = 'meta-account-status valid';
  } else {
    freshStatusEl.textContent = `✕ ${result.detail || 'Cuenta no encontrada'}`;
    freshStatusEl.className = 'meta-account-status invalid';
  }
}

const CRM_CATEGORY_LABELS = {
  positivo: 'Positivo',
  intermedio: 'Intermedio',
  negativo: 'Negativo',
};

let crmConnectionTested = false;
let crmExistingPrefix = null;

function resetCrmConnectionSection(existingPrefix = null) {
  crmUrl.value = '';
  crmUsername.value = '';
  crmPassword.value = '';
  crmClientId.value = '';
  crmClientSecret.value = '';
  crmSourceField.value = 'lead_source';
  crmSourceValue.innerHTML = '<option value="">Sin filtrar</option>';
  document.getElementById('crmSourceValueRow').classList.add('hidden');
  document.getElementById('crmSourceFieldRow').classList.add('hidden');
  document.getElementById('crmSourceFieldHint').classList.add('hidden');
  document.getElementById('crmTestResult').textContent = '';
  crmConnectionTested = false;
  crmExistingPrefix = existingPrefix;

  const statusEl = document.getElementById('crmConnectionStatus');
  if (existingPrefix) {
    statusEl.textContent = `✓ CRM conectado (prefijo ${existingPrefix}). Completá los campos solo si querés reemplazar la conexión.`;
    statusEl.classList.remove('hidden');
    statusEl.classList.add('crm-status-connected');
  } else {
    statusEl.textContent = '';
    statusEl.classList.add('hidden');
    statusEl.classList.remove('crm-status-connected');
  }
}

function onCrmCredentialsChanged() {
  crmConnectionTested = false;
  document.getElementById('crmTestResult').textContent = '';

  if (crmExistingPrefix) {
    const statusEl = document.getElementById('crmConnectionStatus');
    statusEl.textContent = 'Vas a reemplazar la conexión existente con estos datos nuevos.';
    statusEl.classList.remove('hidden');
    statusEl.classList.remove('crm-status-connected');
  }
}

function crmConnectionFieldsFilled() {
  return Boolean(
    crmUrl.value.trim() && crmUsername.value.trim() && crmPassword.value.trim()
    && crmClientId.value.trim() && crmClientSecret.value.trim()
  );
}

function translateCrmError(detail) {
  const text = detail || '';

  // Patrones reales que devuelve SuiteCRM (verificados en vivo) para cada
  // campo mal cargado -- traducimos al campo probable en vez de mostrar
  // el error tecnico crudo. "known: true" quiere decir que ya sabemos a
  // que campo apunta, asi que no tiene sentido sugerir tambien que puede
  // ser el campo de origen.
  if (/OAuth2Clients module/i.test(text)) {
    return { message: 'El Client ID no existe en este CRM. Revisalo.', known: true };
  }
  if (/invalid_client|client authentication failed/i.test(text)) {
    return { message: 'El Client Secret parece incorrecto.', known: true };
  }
  if (/no user found with this username/i.test(text)) {
    return { message: 'El usuario no existe en este CRM.', known: true };
  }
  if (/password is invalid/i.test(text)) {
    // SuiteCRM devuelve la contraseña tipeada en el propio mensaje de
    // error -- nunca reusar `text` acá, solo un mensaje fijo.
    return { message: 'La contraseña es incorrecta.', known: true };
  }
  if (/nameresolutionerror|failed to resolve|max retries exceeded|connectionerror/i.test(text)) {
    return { message: 'No se pudo conectar a esa URL. Revisala.', known: true };
  }

  return { message: text || 'No se pudo conectar.', known: false };
}

async function testCrmConnection() {
  if (!crmConnectionFieldsFilled()) {
    await showAlertModal('Completá URL, usuario, contraseña, client ID y client secret antes de probar la conexión.');
    return;
  }

  const resultEl = document.getElementById('crmTestResult');
  resultEl.textContent = 'Probando conexión…';

  try {
    const response = await fetch('/api/crm/test-connection', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: crmUrl.value.trim(),
        username: crmUsername.value.trim(),
        password: crmPassword.value,
        client_id: crmClientId.value.trim(),
        client_secret: crmClientSecret.value.trim(),
        source_field: crmSourceField.value.trim() || 'lead_source',
      }),
    });

    const data = await response.json();

    if (!response.ok) {
      const { message, known } = translateCrmError(data.detail);

      // Si no pudimos atribuir el error a un campo conocido (URL,
      // usuario, contraseña, client ID/secret), puede ser que el campo
      // de origen por defecto ("lead_source") no exista en este CRM --
      // ahi si revelamos el campo editable para que prueben con otro.
      if (!known) {
        document.getElementById('crmSourceFieldHint').classList.remove('hidden');
        document.getElementById('crmSourceFieldRow').classList.remove('hidden');
      }

      throw new Error(message);
    }

    const select = document.getElementById('crmSourceValue');
    select.innerHTML = '<option value="">Sin filtrar</option>'
      + data.values.map(item => `<option value="${item.value}">${item.value} (${formatNumber(item.count)})</option>`).join('');
    document.getElementById('crmSourceValueRow').classList.remove('hidden');

    resultEl.textContent = `Conexión OK — ${formatNumber(data.sample_size)} leads en la muestra de los últimos 30 días.`;
    crmConnectionTested = true;
    refreshCrmStatesFromForm();
  } catch (err) {
    resultEl.textContent = `Error: ${err.message}`;
    crmConnectionTested = false;
  }
}

let crmStatesRequestToken = 0;

// Trae "Estados del CRM" con las credenciales tal cual estan tipeadas en
// el formulario (todavia no guardadas) -- necesario porque loadCrmSection
// solo funciona cuando el cliente YA existe en clients.json con un CRM
// guardado (para dar de alta un cliente nuevo, o conectar el CRM de uno
// existente por primera vez, ese client_id/CRM todavia no existe). Mismo
// spinner/mensaje que loadCrmSection para que la espera se vea igual en
// los dos casos.
async function refreshCrmStatesFromForm() {
  const section = document.getElementById('objCrmSection');
  section.classList.remove('hidden');
  document.getElementById('objCrmStatusList').innerHTML = '<p class="modal-hint">Cargando estados del CRM…</p>';
  document.getElementById('objCrmSubStatusList').innerHTML = '';

  // Si el usuario cambia el origen de nuevo mientras esta request sigue
  // en vuelo, la respuesta vieja no debe pisar el resultado de la nueva.
  const requestToken = ++crmStatesRequestToken;

  try {
    const response = await fetch('/api/crm/test-states', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        url: crmUrl.value.trim(),
        username: crmUsername.value.trim(),
        password: crmPassword.value,
        client_id: crmClientId.value.trim(),
        client_secret: crmClientSecret.value.trim(),
        source_field: crmSourceValue.value ? crmSourceField.value.trim() : '',
        source_value: crmSourceValue.value || '',
      }),
    });

    if (requestToken !== crmStatesRequestToken) return;
    if (!response.ok) throw new Error();
    crmStates = await response.json();
  } catch (err) {
    if (requestToken !== crmStatesRequestToken) return;
    document.getElementById('objCrmStatusList').innerHTML = '<p class="modal-hint">No se pudo conectar al CRM ahora. Probá de nuevo más tarde.</p>';
    crmStates = null;
    return;
  }

  crmMapping = { status: {}, sub_status: {} };
  crmStates.status_values.forEach(item => { if (item.category) crmMapping.status[item.value] = item.category; });
  crmStates.sub_status_values.forEach(item => { if (item.category) crmMapping.sub_status[item.value] = item.category; });

  renderCrmSection();
}

function onCrmSourceValueChanged() {
  if (!crmConnectionTested) return;
  refreshCrmStatesFromForm();
}

async function saveCrmConnection(clientId) {
  if (!crmUrl.value.trim()) {
    return true;
  }

  if (!crmConnectionFieldsFilled()) {
    await showAlertModal('Completá todos los campos de conexión al CRM, o dejalos todos en blanco para no tocar la conexión existente.');
    return false;
  }

  if (!crmConnectionTested) {
    await showAlertModal('Probá la conexión antes de guardar, para confirmar que las credenciales son correctas.');
    return false;
  }

  const response = await fetch(`/api/clients/${clientId}/crm-connection`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      url: crmUrl.value.trim(),
      username: crmUsername.value.trim(),
      password: crmPassword.value,
      client_id: crmClientId.value.trim(),
      client_secret: crmClientSecret.value.trim(),
      source_field: crmSourceValue.value ? crmSourceField.value.trim() : '',
      source_value: crmSourceValue.value || '',
    }),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => null);
    await showAlertModal(error?.detail || 'No se pudo guardar la conexión al CRM.');
    return false;
  }

  return true;
}

let crmStates = null;
let crmMapping = { status: {}, sub_status: {} };
let crmSectionClientId = null;

function renderCrmValueList(containerId, kind, values) {
  document.getElementById(containerId).innerHTML = values.map(item => {
    const checked = Object.prototype.hasOwnProperty.call(crmMapping[kind], item.value);
    const category = checked ? crmMapping[kind][item.value] : null;

    return `
      <div class="crm-state-row">
        <label class="crm-state-check">
          <input type="checkbox" ${checked ? 'checked' : ''} onchange="onCrmCheckboxChange('${kind}', '${item.value}', this.checked)">
          <span>${item.value}</span>
          <small>${formatNumber(item.count)} leads</small>
        </label>
        <div class="crm-category-pills">
          ${Object.entries(CRM_CATEGORY_LABELS).map(([key, label]) => `
            <button type="button" class="crm-pill ${category === key ? 'active ' + key : ''}" ${checked ? '' : 'disabled'} onclick="setCrmCategory('${kind}', '${item.value}', '${key}')">${label}</button>
          `).join('')}
        </div>
      </div>
    `;
  }).join('');
}

function renderCrmSection() {
  if (!crmStates) return;
  renderCrmValueList('objCrmStatusList', 'status', crmStates.status_values);
  renderCrmValueList('objCrmSubStatusList', 'sub_status', crmStates.sub_status_values);
}

function onCrmCheckboxChange(kind, value, checked) {
  if (checked) {
    crmMapping[kind][value] = crmMapping[kind][value] || '';
  } else {
    delete crmMapping[kind][value];
  }
  renderCrmSection();
}

function setCrmCategory(kind, value, category) {
  crmMapping[kind][value] = category;
  renderCrmSection();
}

async function loadCrmSection(client) {
  const section = document.getElementById('objCrmSection');

  if (!client || !client.crm) {
    section.classList.add('hidden');
    crmStates = null;
    crmSectionClientId = null;
    return;
  }

  crmSectionClientId = client.id;
  section.classList.remove('hidden');
  document.getElementById('objCrmStatusList').innerHTML = '<p class="modal-hint">Cargando estados del CRM…</p>';
  document.getElementById('objCrmSubStatusList').innerHTML = '';

  try {
    const response = await fetch(`/api/clients/${client.id}/crm-states`);
    if (!response.ok) throw new Error();
    crmStates = await response.json();
  } catch (err) {
    document.getElementById('objCrmStatusList').innerHTML = '<p class="modal-hint">No se pudo conectar al CRM ahora. Probá de nuevo más tarde.</p>';
    crmStates = null;
    return;
  }

  crmMapping = { status: {}, sub_status: {} };
  crmStates.status_values.forEach(item => { if (item.category) crmMapping.status[item.value] = item.category; });
  crmStates.sub_status_values.forEach(item => { if (item.category) crmMapping.sub_status[item.value] = item.category; });

  renderCrmSection();
}

async function saveCrmMapping() {
  if (!crmSectionClientId || !crmStates) return true;

  const pendingStatus = Object.entries(crmMapping.status).filter(([, category]) => !category);
  const pendingSubStatus = Object.entries(crmMapping.sub_status).filter(([, category]) => !category);

  if (pendingStatus.length || pendingSubStatus.length) {
    await showAlertModal(
      'Tildaste un estado del CRM pero todavía no le asignaste una categoría. Elegí Positivo, Intermedio o Negativo, o destildalo si no lo vas a usar.',
      'Falta clasificar un estado',
      'Volver',
    );
    return false;
  }

  const response = await fetch(`/api/clients/${crmSectionClientId}/crm-states`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(crmMapping),
  });

  if (!response.ok) {
    const error = await response.json().catch(() => null);
    alert(error?.detail || 'No se pudo guardar la clasificación de estados del CRM.');
    return false;
  }

  return true;
}

function snapshotObjectiveModal() {
  return JSON.stringify({
    name: objName.value,
    id: objId.value,
    objectiveType: objObjectiveType.value,
    monthlyLeads: objMonthlyLeads.value,
    targetCpl: objTargetCpl.value,
    maxCpl: objMaxCpl.value,
    monthlyBudget: objMonthlyBudget.value,
    metaSources: currentMetaSources,
  });
}

function objectiveModalHasChanges() {
  return snapshotObjectiveModal() !== objectiveModalSnapshot;
}

async function confirmDiscardChanges() {
  const cancelBtn = document.querySelector('#confirmModal .btn-secondary');
  const acceptBtn = document.getElementById('confirmModalAcceptBtn');

  cancelBtn.textContent = 'Descartar cambios';
  cancelBtn.classList.remove('btn-secondary');
  cancelBtn.classList.add('btn-outline');
  acceptBtn.textContent = 'Volver';

  const wantsToStay = await showConfirmModal(
    'Los cambios realizados no se guardarán.',
    'Cambios sin guardar',
  );

  cancelBtn.textContent = 'Cancelar';
  cancelBtn.classList.remove('btn-outline');
  cancelBtn.classList.add('btn-secondary');
  acceptBtn.textContent = 'Aceptar';

  return !wantsToStay;
}

async function closeObjectiveModalWithConfirm() {
  if (!objectiveModalHasChanges()) {
    closeObjectiveModal();
    return;
  }

  const shouldDiscard = await confirmDiscardChanges();

  if (shouldDiscard) {
    closeObjectiveModal();
  }
}

function setObjectiveType(value) {
  objObjectiveType.value = value;
  document.querySelectorAll('.objective-type-btn').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.value === value);
  });
}

function openObjectiveModal(mode, clientId) {
  objectiveEditingId = mode === 'edit' ? clientId : null;
  objIdManuallyEdited = mode === 'edit';

  const client = mode === 'edit'
    ? OBJECTIVES.find(item => item.id === clientId)
    : null;

  objectiveModalTitle.textContent = mode === 'edit' ? 'Editar cliente' : 'Nuevo cliente';
  objName.value = client ? client.name : '';
  objId.value = client ? client.id : '';
  objId.disabled = mode === 'edit';
  setObjectiveType(client ? (client.objective_type || 'leads') : 'leads');
  objMonthlyLeads.value = client ? client.objectives.monthly_leads : '';
  objTargetCpl.value = client ? client.objectives.target_cpl : '';
  objMaxCpl.value = client ? client.objectives.max_cpl : '';
  objMonthlyBudget.value = client ? client.objectives.monthly_budget : '';

  currentMetaSources = client
    ? client.meta_sources.map(source => ({
        ad_account_id: source.ad_account_id,
        campaign_prefixes: [...source.campaign_prefixes],
      }))
    : [{ ad_account_id: '', campaign_prefixes: [] }];

  renderMetaSourceRows();
  currentMetaSources.forEach((source, index) => {
    if (source.ad_account_id.trim()) scheduleMetaAccountValidation(index);
  });
  resetCrmConnectionSection(client?.crm?.env_prefix || null);
  loadCrmSection(client);
  objectiveModal.classList.remove('hidden');
  objectiveModalSnapshot = snapshotObjectiveModal();
}

function closeObjectiveModal() {
  objectiveModal.classList.add('hidden');
  crmStates = null;
  crmMapping = { status: {}, sub_status: {} };
  crmSectionClientId = null;
  resetCrmConnectionSection();
}

async function saveObjective() {
  const name = objName.value.trim();
  const id = objId.value.trim();
  const monthlyLeads = Number(objMonthlyLeads.value);
  const targetCpl = Number(objTargetCpl.value);
  const maxCpl = Number(objMaxCpl.value);
  const monthlyBudget = Number(objMonthlyBudget.value);

  if (!name || !id) {
    await showAlertModal('Completá nombre e ID del cliente.');
    return;
  }

  if (!(monthlyLeads > 0) || !(targetCpl > 0) || !(maxCpl > 0) || !(monthlyBudget > 0)) {
    await showAlertModal('Completá leads mensuales, CPL objetivo, CPL máximo y presupuesto con un número mayor a 0.');
    return;
  }

  const incompleteSourceIndex = currentMetaSources.findIndex(source => {
    const hasId = Boolean(source.ad_account_id.trim());
    const hasPrefixes = source.campaign_prefixes.length > 0;
    return hasId !== hasPrefixes;
  });

  if (incompleteSourceIndex !== -1) {
    await showAlertModal(`La cuenta de Meta #${incompleteSourceIndex + 1} está incompleta: completá tanto el ID de cuenta como al menos un prefijo, o eliminá esa fila con la ✕.`);
    return;
  }

  const validSources = currentMetaSources
    .map(source => ({
      ad_account_id: source.ad_account_id.trim(),
      campaign_prefixes: source.campaign_prefixes,
    }))
    .filter(source => source.ad_account_id && source.campaign_prefixes.length);

  if (!validSources.length) {
    await showAlertModal('Agregá al menos una cuenta de Meta con su ID y un prefijo de campaña.');
    return;
  }

  const existing = objectiveEditingId
    ? OBJECTIVES.find(item => item.id === objectiveEditingId)
    : null;

  const payload = {
    id,
    name,
    active: existing ? existing.active : true,
    currency: 'USD',
    objective_type: objObjectiveType.value,
    objectives: {
      monthly_leads: monthlyLeads,
      target_cpl: targetCpl,
      max_cpl: maxCpl,
      monthly_budget: monthlyBudget,
    },
    meta_sources: validSources,
  };

  const url = objectiveEditingId
    ? `/api/objectives/${objectiveEditingId}`
    : '/api/objectives';
  const method = objectiveEditingId ? 'PUT' : 'POST';

  const saveBtn = document.getElementById('objSaveBtn');

  // Sin esto, un click mientras la request anterior todavia esta en
  // vuelo (el guardado no da ninguna senal visual) puede disparar dos
  // guardados superpuestos: el backend lee-modifica-escribe clients.json
  // en cada request, y el segundo puede pisar al primero con datos viejos.
  if (saveBtn.disabled) return;

  saveBtn.disabled = true;
  const originalLabel = saveBtn.textContent;
  saveBtn.textContent = 'Guardando…';

  try {
    const response = await fetch(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });

    if (!response.ok) {
      const error = await response.json().catch(() => null);
      alert(error?.detail || 'No se pudo guardar el cliente.');
      return;
    }

    // El cliente ya existe en clients.json a partir de aca -- si los
    // "Estados del CRM" se cargaron desde el formulario (cliente nuevo, o
    // conexion de CRM por primera vez en uno existente, ver
    // refreshCrmStatesFromForm), crmSectionClientId todavia esta en null
    // porque loadCrmSection nunca corrio para ese caso. Sin esto,
    // saveCrmMapping no tiene a que cliente guardarle la clasificacion de
    // estados y no hace nada silenciosamente.
    crmSectionClientId = id;

    const crmConnectionSaved = await saveCrmConnection(id);
    if (!crmConnectionSaved) return;

    const crmSaved = await saveCrmMapping();
    if (!crmSaved) return;

    // Los datos ya se guardaron en este punto -- lo que sigue es solo
    // refrescar la vista. Si refreshAllData() falla (ej. limite temporal
    // de Meta), NO puede tragarse el error en silencio: eso dejaba el
    // modal abierto sin ningun aviso, pareciendo que "no se guardo nada"
    // cuando en realidad si se guardo. Se refresca antes de cerrar cuando
    // sale bien (evita el flash de datos viejos), pero el cierre no
    // depende de que el refresco funcione.
    try {
      await refreshAllData();
    } catch (err) {
      await showAlertModal('Se guardó correctamente, pero no se pudo refrescar la vista ahora (puede ser un límite temporal de Meta). Recargá la página en unos minutos para ver los datos actualizados.');
    }

    closeObjectiveModal();
  } finally {
    saveBtn.disabled = false;
    saveBtn.textContent = originalLabel;
  }
}

async function toggleClientActive(clientId) {
  const client = OBJECTIVES.find(item => item.id === clientId);

  if (!client) {
    return;
  }

  if (client.active) {
    const confirmed = await showConfirmModal(
      `"${client.name}" está activo. ¿Seguro que querés desactivarlo? Va a dejar de aparecer en Prioridades y Clientes hasta que lo reactives.`,
      'Desactivar cliente'
    );

    if (!confirmed) {
      return;
    }
  }

  const payload = { ...client, active: !client.active };

  const response = await fetch(`/api/objectives/${clientId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });

  if (!response.ok) {
    alert('No se pudo actualizar el estado del cliente.');
    return;
  }

  await refreshAllData();
}

const tooltipEl = document.getElementById('globalTooltip');

function showTooltip(target) {
  const text = target.getAttribute('data-tip');

  if (!text) {
    return;
  }

  tooltipEl.textContent = text;
  tooltipEl.classList.add('visible');

  const iconRect = target.getBoundingClientRect();
  const tipRect = tooltipEl.getBoundingClientRect();

  let left = iconRect.left + iconRect.width / 2 - tipRect.width / 2;
  left = Math.max(8, Math.min(left, window.innerWidth - tipRect.width - 8));

  let top = iconRect.top - tipRect.height - 10;

  if (top < 8) {
    top = iconRect.bottom + 10;
  }

  tooltipEl.style.left = `${left}px`;
  tooltipEl.style.top = `${top}px`;
}

function hideTooltip() {
  tooltipEl.classList.remove('visible');
}

document.addEventListener('mouseover', event => {
  const target = event.target.closest('[data-tip]');

  if (target) {
    showTooltip(target);
  }
});

document.addEventListener('mouseout', event => {
  const target = event.target.closest('[data-tip]');

  if (target) {
    hideTooltip();
  }
});

document.addEventListener('scroll', hideTooltip, true);

init();
</script></body></html>
"""
