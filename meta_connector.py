import json
import os
import random
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

import certifi
import requests
from dotenv import load_dotenv


load_dotenv()

TOKEN = os.getenv("META_ACCESS_TOKEN")
ACCOUNT_ID = os.getenv("META_AD_ACCOUNT_ID")
API_VERSION = os.getenv("META_API_VERSION", "v25.0")

# Modo demo: DEMO_MODE=1/true lo fuerza explicitamente; si no esta seteada
# la variable, se activa solo cuando no hay token real -- asi el deploy
# publico sin secretos funciona solo con datos sinteticos, y el uso local
# con un .env real (TOKEN presente) sigue pegandole a Meta sin tocar nada.
_demo_mode_env = os.getenv("DEMO_MODE")
if _demo_mode_env is not None:
    DEMO_MODE = _demo_mode_env.strip().lower() in ("1", "true", "yes", "on")
else:
    DEMO_MODE = not TOKEN

if DEMO_MODE:
    import demo_data

CA_BUNDLE_PATH = Path(__file__).with_name(".ca_bundle.pem")


def build_ca_bundle():
    # certifi por sí solo no confía en el certificado que intercepta el
    # antivirus/proxy corporativo de este entorno. Generamos una vez un
    # bundle combinado (certifi + raíces confiables de Windows) en vez de
    # consultar el almacén de Windows en cada conexión TLS (esa consulta
    # en caliente no es thread-safe bajo el ThreadPoolExecutor y fallaba
    # de forma intermitente).
    if CA_BUNDLE_PATH.exists():
        return str(CA_BUNDLE_PATH)

    windows_pems = []

    if hasattr(ssl, "enum_certificates"):
        for store_name in ("CA", "ROOT"):
            for der, encoding, _trust in ssl.enum_certificates(store_name):
                if encoding == "x509_asn":
                    windows_pems.append(ssl.DER_cert_to_PEM_cert(der))

    with open(certifi.where(), "r", encoding="utf-8") as f:
        bundle = f.read()

    if windows_pems:
        bundle += "\n" + "\n".join(windows_pems)

    CA_BUNDLE_PATH.write_text(bundle, encoding="utf-8")
    return str(CA_BUNDLE_PATH)


SESSION = requests.Session()
SESSION.verify = build_ca_bundle()


# Dos fallas distintas se ven desde este entorno:
# 1) Baches de red genuinamente transitorios (reset de conexión, 5xx) —
#    un reintento corto con jitter los resuelve.
# 2) El límite de Meta por cuenta publicitaria (error código 17, "User
#    request limit reached"), que sale cuando se hacen muchas llamadas a
#    la MISMA cuenta en poco tiempo. Meta marca este error como
#    is_transient=false: reintentar en el momento no sirve, hay que
#    avisar con un mensaje claro y dejar que se enfríe solo.
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 0.6
RETRY_JITTER_SECONDS = 0.6
RETRYABLE_STATUS_CODES = {400, 429, 500, 502, 503, 504}


def _retry_delay(attempt):
    return RETRY_BACKOFF_SECONDS * (attempt + 1) + random.uniform(0, RETRY_JITTER_SECONDS)


def _meta_rate_limit_message(response):
    try:
        error = response.json().get("error", {})
    except ValueError:
        return None

    if error.get("code") != 17:
        return None

    return (
        "Meta: demasiadas llamadas a esta cuenta publicitaria en poco tiempo. "
        "Esperá un par de minutos y volvé a intentar."
    )


def _request_with_retry(url, params=None):
    attempt = 0

    while True:
        try:
            response = SESSION.get(url, params=params, timeout=30)
        except requests.exceptions.ConnectionError:
            if attempt >= MAX_RETRIES:
                raise
            time.sleep(_retry_delay(attempt))
            attempt += 1
            continue

        if response.status_code == 400:
            rate_limit_message = _meta_rate_limit_message(response)
            if rate_limit_message:
                raise Exception(rate_limit_message)

        if response.status_code in RETRYABLE_STATUS_CODES and attempt < MAX_RETRIES:
            time.sleep(_retry_delay(attempt))
            attempt += 1
            continue

        response.raise_for_status()
        return response


def meta_get(endpoint, params):
    if not TOKEN:
        raise Exception("No existe META_ACCESS_TOKEN en .env")

    url = f"https://graph.facebook.com/{API_VERSION}/{endpoint}"

    response = _request_with_retry(
        url,
        params={
            **params,
            "access_token": TOKEN,
        },
    )

    return response.json()


def get_all_pages(endpoint, params):
    result = meta_get(endpoint, params)
    rows = result.get("data", [])

    next_url = result.get("paging", {}).get("next")

    while next_url:
        response = _request_with_retry(next_url)

        page = response.json()
        rows.extend(page.get("data", []))
        next_url = page.get("paging", {}).get("next")

    return rows


DEFAULT_OBJECTIVE_TYPE = "leads"

# Que "resultado" cuenta como conversion depende del objetivo de campana del
# cliente -- un formulario mide leads, un anuncio de clic-a-mensaje mide
# conversaciones iniciadas. Cada entrada define los action_type de Meta a
# preferir (en orden) y una palabra clave de respaldo para el caso de un
# sub-tipo no listado explicitamente. Agregar un objetivo nuevo es sumar una
# entrada aca, no tocar la logica de extract_results ni sus llamadas.
RESULT_ACTION_TYPES = {
    "leads": {
        "preferred": [
            "lead",
            "onsite_conversion.lead_grouped",
            "offsite_conversion.fb_pixel_lead",
        ],
        "fallback_keyword": "lead",
    },
    "messaging": {
        "preferred": [
            "onsite_conversion.messaging_conversation_started_7d",
        ],
        "fallback_keyword": "messaging",
    },
}


def extract_results(actions, objective_type=DEFAULT_OBJECTIVE_TYPE):
    if not actions:
        return 0

    config = RESULT_ACTION_TYPES.get(
        objective_type, RESULT_ACTION_TYPES[DEFAULT_OBJECTIVE_TYPE]
    )

    values = {
        action.get("action_type"): float(action.get("value", 0))
        for action in actions
    }

    for action_type in config["preferred"]:
        if action_type in values:
            return round(values[action_type])

    keyword = config["fallback_keyword"]
    for action_type, value in values.items():
        if action_type and keyword in action_type.lower():
            return round(value)

    return 0


def budget_to_currency(value):
    if not value:
        return None

    return round(float(value) / 100, 2)


def get_month_to_date_range():
    today = date.today()
    yesterday = today - timedelta(days=1)
    month_start = today.replace(day=1)

    if yesterday < month_start:
        # Estamos en el día 1 del mes: todavía no hay nada acumulado.
        return None, None, 0

    days_elapsed = (yesterday - month_start).days + 1

    return month_start.isoformat(), yesterday.isoformat(), days_elapsed


def get_previous_month_range():
    this_month_start = date.today().replace(day=1)
    last_month_end = this_month_start - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)

    return last_month_start.isoformat(), last_month_end.isoformat()


def validate_ad_account(account_id):
    account_id = (account_id or "").strip()

    if not account_id:
        return {"valid": False, "detail": "Falta el ID de cuenta."}

    if DEMO_MODE:
        return demo_data.validate_ad_account(account_id)

    try:
        data = meta_get(account_id, {"fields": "id,name,account_status"})
    except requests.exceptions.HTTPError:
        return {
            "valid": False,
            "detail": "La cuenta no existe o no tenés acceso a ella con este token.",
        }
    except Exception as exc:
        return {"valid": False, "detail": str(exc)}

    return {
        "valid": True,
        "name": data.get("name"),
        "account_status": data.get("account_status"),
    }


def get_recent_days(account_id, prefixes, objective_type=DEFAULT_OBJECTIVE_TYPE):
    """
    Trae leads/gasto/impresiones dia por dia (time_increment=1) de los
    ultimos 30 dias, sumado sobre las campanas que matchean prefixes.
    Devuelve TODOS los dias con datos, sin recortar: un cliente puede
    tener mas de una cuenta de Meta, y si alguna quedo sin actividad
    reciente (campanas migradas, pausadas hace semanas) su "dia mas
    reciente" no es realmente ayer. Recortar aca, cuenta por cuenta,
    mezclaria la ventana de esa cuenta vieja con la de una cuenta
    vigente. El recorte a los `days` que pidio el usuario se hace en
    get_recent_days_summary, sobre el total ya combinado de las cuentas.

    Usa date_preset (el mismo mecanismo que ya resuelve "ayer"/"7 dias" en
    el resto de la app) en vez de calcular fechas a mano con date.today():
    asi los limites de cada dia los define el timezone configurado en la
    cuenta de Meta, no el reloj del servidor, y coinciden con lo que se ve
    en Meta directamente. "last_30d" cubre de sobra los 14 dias maximos
    que ofrece el panel, en un unico request.
    """
    if not account_id or not prefixes:
        return []

    if DEMO_MODE:
        return demo_data.get_recent_days(account_id, prefixes, objective_type)

    campaign_rows = get_all_pages(
        f"{account_id}/campaigns",
        {
            "fields": "id,name,effective_status",
            "limit": 500,
        },
    )

    normalized_prefixes = [
        prefix.strip().upper()
        for prefix in prefixes
        if prefix and prefix.strip()
    ]

    # Sin filtro de effective_status: una campana pudo estar activa el
    # viernes/sabado/domingo y estar pausada hoy. Filtrar por el estado
    # ACTUAL descartaria gasto/impresiones reales de esos dias.
    matching_campaign_ids = {
        campaign["id"]
        for campaign in campaign_rows
        if any(
            (campaign.get("name") or "").strip().upper().startswith(prefix)
            for prefix in normalized_prefixes
        )
    }

    if not matching_campaign_ids:
        return []

    insight_rows = get_all_pages(
        f"{account_id}/insights",
        {
            "level": "campaign",
            "date_preset": "last_30d",
            "time_increment": 1,
            "fields": "campaign_id,spend,impressions,actions",
            "limit": 500,
        },
    )

    by_date = {}

    for row in insight_rows:
        if row.get("campaign_id") not in matching_campaign_ids:
            continue

        day = row.get("date_start")
        if not day:
            continue

        bucket = by_date.setdefault(
            day, {"leads": 0, "spend": 0.0, "impressions": 0}
        )
        bucket["leads"] += extract_results(row.get("actions"), objective_type)
        bucket["spend"] += float(row.get("spend", 0))
        bucket["impressions"] += int(row.get("impressions") or 0)

    return [{"date": day, **totals} for day, totals in by_date.items()]


def _bucket_by_id(rows, id_field):
    grouped = {}

    for row in rows:
        key = row.get(id_field)
        if key:
            grouped.setdefault(key, []).append(row)

    return grouped


def _sum_period(rows, objective_type=DEFAULT_OBJECTIVE_TYPE):
    return {
        "leads": sum(extract_results(r.get("actions"), objective_type) for r in rows),
        "spend": round(sum(float(r.get("spend", 0)) for r in rows), 2),
        "impressions": sum(int(r.get("impressions") or 0) for r in rows),
    }


def _current_and_previous_week(rows_by_id, key, objective_type=DEFAULT_OBJECTIVE_TYPE):
    # Un unico fetch de 14 dias con desglose diario reemplaza los dos
    # fetches que hubiera hecho falta (last_7d + "los 7 anteriores"), asi
    # que la tendencia semana-contra-semana no le suma otra llamada a
    # Meta. Se ordena por fecha y se parte en dos mitades de 7 dias.
    rows_sorted = sorted(
        rows_by_id.get(key, []),
        key=lambda row: row.get("date_start", ""),
        reverse=True,
    )

    return (
        _sum_period(rows_sorted[:7], objective_type),
        _sum_period(rows_sorted[7:14], objective_type),
    )


_ACCOUNT_RAW_CACHE = {}
_ACCOUNT_CACHE_GUARD = threading.Lock()
_ACCOUNT_FETCH_LOCKS = {}


def _seconds_until_midnight():
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (tomorrow - now).total_seconds()


def _get_account_fetch_lock(account_id):
    with _ACCOUNT_CACHE_GUARD:
        if account_id not in _ACCOUNT_FETCH_LOCKS:
            _ACCOUNT_FETCH_LOCKS[account_id] = threading.Lock()
        return _ACCOUNT_FETCH_LOCKS[account_id]


def _get_account_raw(account_id):
    """
    Datos crudos de TODA la cuenta (sin filtrar por prefijo de cliente),
    cacheados hasta medianoche: son datos de "ayer" y de antes, no
    cambian en el dia. Varios clientes pueden compartir la misma cuenta
    de Meta (por ejemplo Portugal/Chile/Peru comparten una) -- cachear
    por cuenta en vez de por cliente evita pedirle a Meta la misma
    informacion mas de una vez por dia.

    El candado por cuenta evita que dos clientes analizados en paralelo
    (ej. al cargar Prioridades) dupliquen la misma consulta si piden la
    cuenta compartida al mismo tiempo, antes de que el primero termine
    de dejarla cacheada.
    """
    cached = _ACCOUNT_RAW_CACHE.get(account_id)
    now = time.time()

    if cached and now < cached["expires_at"]:
        return cached["data"]

    lock = _get_account_fetch_lock(account_id)

    with lock:
        cached = _ACCOUNT_RAW_CACHE.get(account_id)
        now = time.time()

        if cached and now < cached["expires_at"]:
            return cached["data"]

        data = _fetch_account_raw(account_id)
        _ACCOUNT_RAW_CACHE[account_id] = {
            "data": data,
            "expires_at": now + _seconds_until_midnight(),
        }
        return data


def get_ad_id_map(account_id):
    """
    Mapa ad_id -> {campaign_name, adset_name} de la cuenta, para clientes
    que cruzan su CRM por ID de anuncio en vez de por nombre de campana.
    Reusa el mismo cache de cuenta que get_campaigns -- si ya se pidio la
    cuenta en esta misma carga (o en cualquier momento antes de medianoche),
    no dispara un llamado nuevo a Meta.
    """
    if not account_id:
        return {}

    if DEMO_MODE:
        return demo_data.get_ad_id_map(account_id)

    raw = _get_account_raw(account_id)
    return raw["ad_id_map"]


def get_campaigns(account_id, prefixes, objective_type=DEFAULT_OBJECTIVE_TYPE):
    if not account_id:
        raise Exception("Falta el ID de la cuenta publicitaria")

    if not prefixes:
        raise Exception("Falta al menos una nomenclatura de campaña")

    if DEMO_MODE:
        return demo_data.get_campaigns(account_id, prefixes, objective_type)

    raw = _get_account_raw(account_id)
    return _filter_campaigns(account_id, raw, prefixes, objective_type)


def get_campaigns_mtd_totals(account_id, prefixes, objective_type=DEFAULT_OBJECTIVE_TYPE):
    """
    Suma de leads/gasto del mes en curso de TODAS las campanas que
    matchean el prefijo, sin importar si siguen activas hoy. Una campana
    pausada a mitad de mes igual gasto y genero leads reales mientras
    estuvo activa, y esa parte del mes debe seguir contando para el
    objetivo mensual del cliente -- mismo criterio que ya usa
    get_recent_days_summary (ver su comentario) para no perder gasto real
    solo porque la campana se apago despues. get_campaigns (la lista que
    se muestra en la tabla) SI debe seguir mostrando solo las activas --
    por eso esto es una funcion aparte en vez de tocar _filter_campaigns.
    Reusa el cache de cuenta de _get_account_raw, no dispara un llamado
    nuevo a Meta.
    """
    if not account_id or not prefixes:
        return {"leads": 0, "spend": 0.0}

    if DEMO_MODE:
        return demo_data.get_campaigns_mtd_totals(account_id, prefixes, objective_type)

    raw = _get_account_raw(account_id)
    campaign_rows = raw["campaign_rows"]
    mtd_insights_by_campaign = raw["mtd_insights_by_campaign"]

    normalized_prefixes = [
        prefix.strip().upper()
        for prefix in prefixes
        if prefix and prefix.strip()
    ]

    matching_ids = {
        campaign["id"]
        for campaign in campaign_rows
        if any(
            (campaign.get("name") or "").strip().upper().startswith(prefix)
            for prefix in normalized_prefixes
        )
    }

    leads = 0
    spend = 0.0

    for campaign_id in matching_ids:
        mtd = mtd_insights_by_campaign.get(campaign_id, {})
        leads += extract_results(mtd.get("actions"), objective_type)
        spend += float(mtd.get("spend", 0))

    return {"leads": leads, "spend": round(spend, 2)}


def _fetch_account_raw(account_id):
    month_start, month_until, days_elapsed = get_month_to_date_range()

    same_weekday_last_week = (
        date.today() - timedelta(days=8)
    ).isoformat()

    insight_fields = (
        "campaign_id,campaign_name,spend,"
        "impressions,cpm,actions"
    )

    adset_insight_fields = "adset_id,adset_name,campaign_id,spend,actions"

    with ThreadPoolExecutor(max_workers=8) as executor:
        campaign_rows_future = executor.submit(
            get_all_pages,
            f"{account_id}/campaigns",
            {
                "fields": (
                    "id,name,status,effective_status,"
                    "daily_budget,lifetime_budget"
                ),
                "limit": 500,
            },
        )

        adset_rows_future = executor.submit(
            get_all_pages,
            f"{account_id}/adsets",
            {
                "fields": (
                    "id,name,campaign_id,effective_status,"
                    "daily_budget,lifetime_budget"
                ),
                "limit": 500,
            },
        )

        adset_yesterday_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "adset",
                "date_preset": "yesterday",
                "fields": adset_insight_fields,
                "limit": 500,
            },
        )

        adset_fortnight_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "adset",
                "date_preset": "last_14d",
                "time_increment": 1,
                "fields": adset_insight_fields,
                "limit": 500,
            },
        )

        yesterday_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "campaign",
                "date_preset": "yesterday",
                "fields": insight_fields,
                "limit": 500,
            },
        )

        fortnight_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "campaign",
                "date_preset": "last_14d",
                "time_increment": 1,
                "fields": insight_fields,
                "limit": 500,
            },
        )

        if month_start and month_until:
            mtd_future = executor.submit(
                get_all_pages,
                f"{account_id}/insights",
                {
                    "level": "campaign",
                    "time_range": json.dumps(
                        {"since": month_start, "until": month_until}
                    ),
                    "fields": insight_fields,
                    "limit": 500,
                },
            )
        else:
            mtd_future = None

        same_weekday_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "campaign",
                "time_range": json.dumps(
                    {
                        "since": same_weekday_last_week,
                        "until": same_weekday_last_week,
                    }
                ),
                "fields": insight_fields,
                "limit": 500,
            },
        )

        # Mapa ad_id -> nombre de campana/conjunto, para clientes cuyo CRM
        # no puede guardar el nombre de campana (tipico de campanas de
        # mensajeria: el proveedor solo pasa el ad_id via UTM Content). Los
        # insights a nivel "ad" solo devuelven anuncios con actividad en el
        # rango -- no hace falta pedir "todos los anuncios" de la cuenta.
        # 90 dias alcanza para cruzar tanto el mes en curso como el
        # anterior (leyenda de "oportunidades del mes pasado").
        ad_id_map_future = executor.submit(
            get_all_pages,
            f"{account_id}/insights",
            {
                "level": "ad",
                "date_preset": "last_90d",
                "fields": "ad_id,campaign_name,adset_name",
                "limit": 500,
            },
        )

        campaign_rows = campaign_rows_future.result()
        adset_rows = adset_rows_future.result()
        yesterday_insight_rows = yesterday_future.result()
        fortnight_insight_rows = fortnight_future.result()
        mtd_insight_rows = mtd_future.result() if mtd_future else []
        same_weekday_insight_rows = same_weekday_future.result()
        adset_yesterday_rows = adset_yesterday_future.result()
        adset_fortnight_rows = adset_fortnight_future.result()
        ad_id_map_rows = ad_id_map_future.result()

    adset_yesterday_by_id = {
        row["adset_id"]: row
        for row in adset_yesterday_rows
        if row.get("adset_id")
    }

    adset_fortnight_by_id = _bucket_by_id(adset_fortnight_rows, "adset_id")
    campaign_fortnight_by_id = _bucket_by_id(fortnight_insight_rows, "campaign_id")

    adset_budget_by_campaign = {}
    adset_rows_by_campaign = {}

    for adset in adset_rows:
        if adset.get("effective_status") != "ACTIVE":
            continue

        campaign_id = adset.get("campaign_id")

        if not campaign_id:
            continue

        adset_budget = (
            budget_to_currency(adset.get("daily_budget"))
            or budget_to_currency(adset.get("lifetime_budget"))
        )

        if adset_budget:
            adset_budget_by_campaign[campaign_id] = (
                adset_budget_by_campaign.get(campaign_id, 0) + adset_budget
            )

        # Solo metadata aca -- que "resultado" es (leads, mensajeria, etc.)
        # depende del objetivo del CLIENTE, y esta cuenta puede estar
        # compartida por clientes con objetivos distintos. La extraccion
        # real de resultados se resuelve por cliente en _resolve_adsets.
        adset_rows_by_campaign.setdefault(campaign_id, []).append(
            {
                "id": adset.get("id"),
                "name": (adset.get("name") or "").strip(),
            }
        )

    yesterday_insights_by_campaign = {
        row["campaign_id"]: row
        for row in yesterday_insight_rows
        if row.get("campaign_id")
    }

    mtd_insights_by_campaign = {
        row["campaign_id"]: row
        for row in mtd_insight_rows
        if row.get("campaign_id")
    }

    same_weekday_insights_by_campaign = {
        row["campaign_id"]: row
        for row in same_weekday_insight_rows
        if row.get("campaign_id")
    }

    ad_id_map = {
        row["ad_id"]: {
            "campaign_name": (row.get("campaign_name") or "").strip(),
            "adset_name": (row.get("adset_name") or "").strip(),
        }
        for row in ad_id_map_rows
        if row.get("ad_id")
    }

    return {
        "campaign_rows": campaign_rows,
        "campaign_fortnight_by_id": campaign_fortnight_by_id,
        "adset_rows_by_campaign": adset_rows_by_campaign,
        "adset_yesterday_by_id": adset_yesterday_by_id,
        "adset_fortnight_by_id": adset_fortnight_by_id,
        "adset_budget_by_campaign": adset_budget_by_campaign,
        "yesterday_insights_by_campaign": yesterday_insights_by_campaign,
        "mtd_insights_by_campaign": mtd_insights_by_campaign,
        "same_weekday_insights_by_campaign": same_weekday_insights_by_campaign,
        "ad_id_map": ad_id_map,
        "days_elapsed": days_elapsed,
    }


def _resolve_adsets(
    campaign_id,
    adset_rows_by_campaign,
    adset_yesterday_by_id,
    adset_fortnight_by_id,
    objective_type,
):
    resolved = []

    for adset in adset_rows_by_campaign.get(campaign_id, []):
        adset_id = adset["id"]
        adset_yesterday = adset_yesterday_by_id.get(adset_id, {})

        adset_leads = extract_results(adset_yesterday.get("actions"), objective_type)
        adset_spend = round(float(adset_yesterday.get("spend", 0)), 2)
        adset_cpl = (
            round(adset_spend / adset_leads, 2) if adset_leads else None
        )

        adset_seven, adset_previous_seven = _current_and_previous_week(
            adset_fortnight_by_id, adset_id, objective_type
        )

        adset_seven_day_leads = adset_seven["leads"]
        adset_seven_day_cpl = (
            round(adset_seven["spend"] / adset_seven_day_leads, 2)
            if adset_seven_day_leads
            else None
        )

        adset_previous_seven_day_leads = adset_previous_seven["leads"]
        adset_previous_seven_day_cpl = (
            round(adset_previous_seven["spend"] / adset_previous_seven_day_leads, 2)
            if adset_previous_seven_day_leads
            else None
        )

        resolved.append(
            {
                "id": adset_id,
                "name": adset["name"],
                "results": adset_leads,
                "spend": adset_spend,
                "cpl": adset_cpl,
                "seven_day_results": adset_seven_day_leads,
                "seven_day_cpl": adset_seven_day_cpl,
                "previous_seven_day_results": adset_previous_seven_day_leads,
                "previous_seven_day_cpl": adset_previous_seven_day_cpl,
            }
        )

    return resolved


def _filter_campaigns(account_id, raw, prefixes, objective_type=DEFAULT_OBJECTIVE_TYPE):
    campaign_rows = raw["campaign_rows"]
    campaign_fortnight_by_id = raw["campaign_fortnight_by_id"]
    adset_rows_by_campaign = raw["adset_rows_by_campaign"]
    adset_yesterday_by_id = raw["adset_yesterday_by_id"]
    adset_fortnight_by_id = raw["adset_fortnight_by_id"]
    adset_budget_by_campaign = raw["adset_budget_by_campaign"]
    yesterday_insights_by_campaign = raw["yesterday_insights_by_campaign"]
    mtd_insights_by_campaign = raw["mtd_insights_by_campaign"]
    same_weekday_insights_by_campaign = raw["same_weekday_insights_by_campaign"]
    days_elapsed = raw["days_elapsed"]

    normalized_prefixes = [
        prefix.strip().upper()
        for prefix in prefixes
        if prefix and prefix.strip()
    ]

    campaigns = []

    for campaign in campaign_rows:
        campaign_id = campaign.get("id")
        name = campaign.get("name", "").strip()
        effective_status = campaign.get("effective_status")

        if not any(
            name.upper().startswith(prefix)
            for prefix in normalized_prefixes
        ):
            continue

        if effective_status != "ACTIVE":
            continue

        yesterday = yesterday_insights_by_campaign.get(
            campaign_id,
            {},
        )

        mtd = mtd_insights_by_campaign.get(
            campaign_id,
            {},
        )

        same_weekday = same_weekday_insights_by_campaign.get(
            campaign_id,
            {},
        )

        yesterday_leads = extract_results(
            yesterday.get("actions"), objective_type
        )
        yesterday_spend = round(
            float(yesterday.get("spend", 0)),
            2,
        )
        yesterday_cpl = (
            round(yesterday_spend / yesterday_leads, 2)
            if yesterday_leads
            else None
        )

        seven, previous_seven = _current_and_previous_week(
            campaign_fortnight_by_id, campaign_id, objective_type
        )

        seven_day_leads = seven["leads"]
        seven_day_spend = seven["spend"]
        seven_day_cpl = (
            round(seven_day_spend / seven_day_leads, 2)
            if seven_day_leads
            else None
        )
        seven_day_cpm = (
            round(seven_day_spend / seven["impressions"] * 1000, 2)
            if seven["impressions"]
            else 0
        )

        previous_seven_day_leads = previous_seven["leads"]
        previous_seven_day_cpl = (
            round(previous_seven["spend"] / previous_seven_day_leads, 2)
            if previous_seven_day_leads
            else None
        )

        mtd_leads = extract_results(mtd.get("actions"), objective_type)
        mtd_spend = round(float(mtd.get("spend", 0)), 2)
        mtd_cpl = (
            round(mtd_spend / mtd_leads, 2)
            if mtd_leads
            else None
        )

        same_weekday_impressions = int(
            same_weekday.get("impressions", 0)
        )
        same_weekday_leads = extract_results(
            same_weekday.get("actions"), objective_type
        )

        daily_budget = budget_to_currency(
            campaign.get("daily_budget")
        )
        lifetime_budget = budget_to_currency(
            campaign.get("lifetime_budget")
        )
        adset_budget = adset_budget_by_campaign.get(campaign_id)

        if daily_budget is not None:
            campaign_budget = daily_budget
            campaign_budget_type = "daily"
        elif lifetime_budget is not None:
            campaign_budget = lifetime_budget
            campaign_budget_type = "lifetime"
        elif adset_budget:
            campaign_budget = round(adset_budget, 2)
            campaign_budget_type = "adset"
        else:
            campaign_budget = None
            campaign_budget_type = None

        campaigns.append(
            {
                "id": campaign_id,
                "account_id": account_id,
                "name": name,
                "status": campaign.get("status"),
                "effective_status": effective_status,
                "budget": campaign_budget,
                "budget_type": campaign_budget_type,

                # Datos de ayer
                "leads": yesterday_leads,
                "spend": yesterday_spend,
                "cpl": yesterday_cpl,
                "cpm": round(
                    float(yesterday.get("cpm", 0)),
                    2,
                ),
                "impressions": int(
                    yesterday.get("impressions", 0)
                ),

                # Datos de los últimos 7 días
                "seven_day_leads": seven_day_leads,
                "seven_day_spend": seven_day_spend,
                "seven_day_cpl": seven_day_cpl,
                "seven_day_cpm": seven_day_cpm,
                "seven_day_impressions": seven["impressions"],

                # Datos de los 7 días anteriores a esos (para tendencia)
                "previous_seven_day_leads": previous_seven_day_leads,
                "previous_seven_day_cpl": previous_seven_day_cpl,

                # Datos acumulados del mes en curso (día 1 a ayer)
                "mtd_leads": mtd_leads,
                "mtd_spend": mtd_spend,
                "mtd_cpl": mtd_cpl,
                "mtd_days_elapsed": days_elapsed,

                # Mismo día de la semana anterior (para comparaciones)
                "same_weekday_last_week_impressions": same_weekday_impressions,
                "same_weekday_last_week_leads": same_weekday_leads,

                "adsets": _resolve_adsets(
                    campaign_id,
                    adset_rows_by_campaign,
                    adset_yesterday_by_id,
                    adset_fortnight_by_id,
                    objective_type,
                ),
            }
        )

    campaigns.sort(
        key=lambda campaign: campaign["spend"],
        reverse=True,
    )

    return campaigns


def get_campaign_adsets_mtd(account_id, campaign_id, objective_type=DEFAULT_OBJECTIVE_TYPE):
    """
    Gasto/leads del mes (MTD) por conjunto de anuncios de UNA campana
    puntual, incluidos los pausados -- a diferencia de get_campaigns(),
    que solo trae conjuntos activos. Se pide bajo demanda (al abrir una
    campana desde el resumen comercial), nunca en la carga general del
    dashboard, para no sumarle otra llamada a cada refresh.
    """
    if not account_id or not campaign_id:
        return []

    if DEMO_MODE:
        return demo_data.get_campaign_adsets_mtd(account_id, campaign_id, objective_type)

    month_start, month_until, _days_elapsed = get_month_to_date_range()
    if not month_start:
        return []

    adset_rows = get_all_pages(
        f"{account_id}/adsets",
        {
            "fields": "id,name,campaign_id,effective_status",
            "limit": 500,
        },
    )

    matching_adsets = {
        adset["id"]: adset
        for adset in adset_rows
        if adset.get("campaign_id") == campaign_id
    }

    if not matching_adsets:
        return []

    insight_rows = get_all_pages(
        f"{account_id}/insights",
        {
            "level": "adset",
            "time_range": json.dumps(
                {"since": month_start, "until": month_until}
            ),
            "fields": "adset_id,spend,actions",
            "limit": 500,
        },
    )

    insights_by_adset_id = {
        row["adset_id"]: row
        for row in insight_rows
        if row.get("adset_id")
    }

    # Se recorren TODOS los conjuntos de la campana, no solo los que
    # aparecen en insight_rows: uno sin gasto/leads este mes (0 en todo)
    # no vendria en insight_rows, pero igual hace falta conocer su nombre
    # para poder chequear si genero una oportunidad el mes pasado.
    return [
        {
            "id": adset["id"],
            "name": (adset.get("name") or "").strip(),
            "active": adset.get("effective_status") == "ACTIVE",
            "mtd_leads": extract_results(
                insights_by_adset_id.get(adset["id"], {}).get("actions"),
                objective_type,
            ),
            "mtd_spend": round(
                float(insights_by_adset_id.get(adset["id"], {}).get("spend", 0)), 2
            ),
        }
        for adset in matching_adsets.values()
    ]


def get_adset_ads_mtd(adset_id, objective_type=DEFAULT_OBJECTIVE_TYPE):
    """
    Gasto/leads del mes (MTD) por anuncio de UN conjunto puntual, incluidos
    los pausados -- mismo patron que get_campaign_adsets_mtd, un nivel mas
    abajo. Se pide bajo demanda (al abrir un conjunto desde el resumen
    comercial), nunca en la carga general del dashboard.

    Ambas llamadas van sobre el nodo del conjunto (adset_id/ads,
    adset_id/insights) en vez de sobre la cuenta completa: el volumen de
    anuncios por conjunto es chico, y asi el costo queda acotado a lo que
    el usuario esta mirando en vez de escalar con el tamano de la cuenta.
    """
    if not adset_id:
        return []

    if DEMO_MODE:
        return demo_data.get_adset_ads_mtd(adset_id, objective_type)

    month_start, month_until, _days_elapsed = get_month_to_date_range()
    if not month_start:
        return []

    ad_rows = get_all_pages(
        f"{adset_id}/ads",
        {
            "fields": "id,name,effective_status,creative{thumbnail_url}",
            "limit": 500,
        },
    )

    if not ad_rows:
        return []

    insight_rows = get_all_pages(
        f"{adset_id}/insights",
        {
            "level": "ad",
            "time_range": json.dumps(
                {"since": month_start, "until": month_until}
            ),
            "fields": "ad_id,spend,actions",
            "limit": 500,
        },
    )

    insights_by_ad_id = {
        row["ad_id"]: row
        for row in insight_rows
        if row.get("ad_id")
    }

    return [
        {
            "id": ad["id"],
            "name": (ad.get("name") or "").strip(),
            "active": ad.get("effective_status") == "ACTIVE",
            "thumbnail_url": (ad.get("creative") or {}).get("thumbnail_url"),
            "mtd_leads": extract_results(
                insights_by_ad_id.get(ad["id"], {}).get("actions"),
                objective_type,
            ),
            "mtd_spend": round(
                float(insights_by_ad_id.get(ad["id"], {}).get("spend", 0)), 2
            ),
        }
        for ad in ad_rows
    ]


if __name__ == "__main__":
    test_account_id = ACCOUNT_ID
    test_prefixes = ["PSG - POR"]

    for campaign in get_campaigns(
        test_account_id,
        test_prefixes,
    ):
        print(campaign)