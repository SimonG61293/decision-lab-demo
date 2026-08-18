"""
Generadores de datos sinteticos para DEMO_MODE (ver meta_connector.DEMO_MODE).

Reemplazan, en el mismo punto de entrada, a las funciones de meta_connector
que pegan a la API real de Meta -- devuelven estructuras con la MISMA forma
exacta que esas funciones, para que analysis.py (la logica real de
priorizacion/scoring) corra sin cambios sobre datos falsos.

Todo es determinista dentro del mismo dia (semilla = identificador + fecha
de hoy), asi que refrescar la pagina no hace "saltar" los numeros, pero de
un dia a otro si varian -- se siente como una fuente de datos viva.

get_campaign_quality (mas abajo) mockea ademas el cruce con el CRM: sin
credenciales reales no hay forma de tener datos genuinos, asi que se
simulan por nombre de campana/conjunto (y por ID de anuncio) para que la
columna "Comercial" del dashboard no quede vacia en la demo.
"""
import hashlib
import random
from datetime import date, timedelta

BANDS = {
    "leads": {"low": 2.5, "high": 9.0},
    "messaging": {"low": 0.5, "high": 2.0},
}

CAMPAIGN_SUFFIXES = [
    "Prospectos", "Retargeting", "Audiencia Amplia",
    "Lookalike", "Geo Segmentada", "Formulario Corto",
]
ADSET_NAMES = [
    "Interés amplio", "Remarketing 30d", "Lookalike 1%", "Geo Capital",
    "Creativo Video", "Creativo Carrusel", "Audiencia Fría", "Audiencia Cálida",
]
AD_NAMES = [
    "Creatividad A", "Creatividad B", "Video testimonial",
    "Carrusel producto", "Imagen estática", "UGC 1", "UGC 2",
]


def _seed_int(*parts):
    key = "||".join(str(p) for p in parts)
    return int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:16], 16)


def _rng(*parts):
    return random.Random(_seed_int(*parts, date.today().isoformat()))


def _base_cpl(account_id, objective_type):
    band = BANDS.get(objective_type, BANDS["leads"])
    rng = random.Random(_seed_int("base_cpl", account_id, objective_type))
    return round(rng.uniform(band["low"], band["high"]), 2)


def _bucket_for_index(rng, index, total):
    forced = ["healthy", "watch", "critical"]
    if total >= 3 and index < 3:
        return forced[index]
    return rng.choices(["healthy", "watch", "critical"], weights=[55, 30, 15])[0]


def _cpl_for_bucket(rng, bucket, base_cpl):
    if bucket == "healthy":
        return round(base_cpl * rng.uniform(0.55, 0.95), 2)
    if bucket == "watch":
        return round(base_cpl * rng.uniform(1.02, 1.22), 2)
    return round(base_cpl * rng.uniform(1.3, 2.2), 2)


def _jitter(rng, value, spread=0.35):
    if value is None:
        return None
    return max(round(value * (1 + rng.uniform(-spread, spread)), 2), 0)


def _jitter_int(rng, value, spread=0.35):
    if value is None:
        return None
    return max(round(value * (1 + rng.uniform(-spread, spread))), 0)


def _mtd_days_elapsed():
    today = date.today()
    yesterday = today - timedelta(days=1)
    month_start = today.replace(day=1)
    if yesterday < month_start:
        return 0
    return (yesterday - month_start).days + 1


def validate_ad_account(account_id):
    return {
        "valid": True,
        "name": f"Cuenta Demo ({account_id})",
        "account_status": 1,
    }


def get_ad_id_map(account_id):
    mapping = {}
    for i in range(5):
        ad_id = f"demo_ad_{account_id}_{i}"
        mapping[ad_id] = {
            "campaign_name": f"DEMO - Campaña {i % 3}",
            "adset_name": f"Conjunto {i % 2}",
        }
    return mapping


def get_campaigns(account_id, prefixes, objective_type="leads"):
    prefix = (prefixes[0] if prefixes else "DEMO").strip()
    base_cpl = _base_cpl(account_id, objective_type)
    rng = _rng("campaigns", account_id, tuple(prefixes))
    n = rng.randint(3, 5)
    mtd_days_elapsed = _mtd_days_elapsed()

    campaigns = []

    for i in range(n):
        suffix = CAMPAIGN_SUFFIXES[i % len(CAMPAIGN_SUFFIXES)]
        name = f"{prefix} - {suffix}"
        campaign_id = f"demo_c_{_seed_int(account_id, prefix, name) % 10 ** 12}"
        bucket = _bucket_for_index(rng, i, n)

        seven_day_cpl = _cpl_for_bucket(rng, bucket, base_cpl)
        seven_day_leads = rng.randint(10, 60)
        seven_day_spend = round(seven_day_cpl * seven_day_leads, 2)

        previous_seven_day_leads = _jitter_int(rng, seven_day_leads)
        previous_seven_day_cpl = _jitter(rng, seven_day_cpl)

        yesterday_leads = max(round(seven_day_leads / 7 * rng.uniform(0.6, 1.4)), 0)
        yesterday_spend = round(seven_day_cpl * yesterday_leads * rng.uniform(0.9, 1.1), 2)
        yesterday_cpl = round(yesterday_spend / yesterday_leads, 2) if yesterday_leads else None

        impressions = max(round(yesterday_spend / max(rng.uniform(4, 14), 1) * 1000), 0)
        same_weekday_impressions = _jitter_int(rng, impressions) or 0
        same_weekday_leads = _jitter_int(rng, yesterday_leads) or 0

        mtd_leads = max(round(seven_day_leads / 7 * mtd_days_elapsed * rng.uniform(0.85, 1.15)), 0)
        mtd_spend = round(seven_day_cpl * mtd_leads * rng.uniform(0.95, 1.05), 2)

        budget = round(seven_day_spend / 7 * rng.uniform(0.9, 1.3), 2)

        adsets = []
        adset_count = rng.randint(2, 4)

        for j in range(adset_count):
            adset_name = ADSET_NAMES[(i * 3 + j) % len(ADSET_NAMES)]
            adset_id = f"demo_as_{_seed_int(campaign_id, adset_name) % 10 ** 12}"
            adset_bucket = _bucket_for_index(rng, j, adset_count)
            adset_cpl = _cpl_for_bucket(rng, adset_bucket, base_cpl)
            adset_leads = rng.randint(2, 20)
            adset_spend = round(adset_cpl * adset_leads, 2)

            adsets.append(
                {
                    "id": adset_id,
                    "name": adset_name,
                    "results": adset_leads,
                    "spend": adset_spend,
                    "cpl": adset_cpl,
                    "seven_day_results": adset_leads,
                    "seven_day_cpl": adset_cpl,
                    "previous_seven_day_results": _jitter_int(rng, adset_leads),
                    "previous_seven_day_cpl": _jitter(rng, adset_cpl),
                }
            )

        campaigns.append(
            {
                "id": campaign_id,
                "account_id": account_id,
                "name": name,
                "status": "ACTIVE",
                "effective_status": "ACTIVE",
                "budget": budget,
                "budget_type": "daily",
                "leads": yesterday_leads,
                "spend": yesterday_spend,
                "cpl": yesterday_cpl,
                "cpm": round(rng.uniform(4, 14), 2),
                "impressions": impressions,
                "seven_day_leads": seven_day_leads,
                "seven_day_spend": seven_day_spend,
                "seven_day_cpl": seven_day_cpl,
                "previous_seven_day_leads": previous_seven_day_leads,
                "previous_seven_day_cpl": previous_seven_day_cpl,
                "mtd_leads": mtd_leads,
                "mtd_spend": mtd_spend,
                "mtd_days_elapsed": mtd_days_elapsed,
                "same_weekday_last_week_impressions": same_weekday_impressions,
                "same_weekday_last_week_leads": same_weekday_leads,
                "adsets": adsets,
            }
        )

    campaigns.sort(key=lambda c: c["spend"], reverse=True)
    return campaigns


def get_campaigns_mtd_totals(account_id, prefixes, objective_type="leads"):
    campaigns = get_campaigns(account_id, prefixes, objective_type)
    return {
        "leads": sum(c["mtd_leads"] for c in campaigns),
        "spend": round(sum(c["mtd_spend"] for c in campaigns), 2),
    }


def get_recent_days(account_id, prefixes, objective_type="leads"):
    base_cpl = _base_cpl(account_id, objective_type)
    base_rng = _rng("recent_days", account_id, tuple(prefixes))
    base_leads = base_rng.uniform(15, 45)
    today = date.today()
    days = []

    for offset in range(1, 15):
        day = today - timedelta(days=offset)
        day_rng = random.Random(_seed_int("recent_day", account_id, tuple(prefixes), day.isoformat()))
        leads = max(round(base_leads * day_rng.uniform(0.6, 1.4)), 0)
        bucket = day_rng.choices(["healthy", "watch", "critical"], weights=[60, 30, 10])[0]
        cpl_value = _cpl_for_bucket(day_rng, bucket, base_cpl)
        spend = round(leads * cpl_value, 2)
        impressions = max(round(spend / max(day_rng.uniform(4, 14), 1) * 1000), 0)

        days.append(
            {
                "date": day.isoformat(),
                "leads": leads,
                "spend": spend,
                "impressions": impressions,
            }
        )

    return days


def get_campaign_adsets_mtd(account_id, campaign_id, objective_type="leads"):
    base_cpl = _base_cpl(account_id, objective_type)
    rng = _rng("campaign_adsets_mtd", campaign_id)
    count = rng.randint(2, 5)
    days_elapsed = _mtd_days_elapsed() or 1

    result = []

    for i in range(count):
        name = ADSET_NAMES[i % len(ADSET_NAMES)]
        adset_id = f"demo_as_{_seed_int(campaign_id, name) % 10 ** 12}"
        bucket = _bucket_for_index(rng, i, count)
        cpl_value = _cpl_for_bucket(rng, bucket, base_cpl)
        daily_leads = rng.uniform(0.5, 4)
        mtd_leads = max(round(daily_leads * days_elapsed), 0)
        mtd_spend = round(cpl_value * mtd_leads, 2)

        result.append(
            {
                "id": adset_id,
                "name": name,
                "active": rng.random() > 0.15,
                "mtd_leads": mtd_leads,
                "mtd_spend": mtd_spend,
            }
        )

    return result


CRM_POSITIVE_LABELS = ["Venta", "Oportunidad"]
CRM_INTERMEDIATE_LABELS = ["En seguimiento", "Cotización enviada"]
CRM_NEGATIVE_LABELS = ["No contesta", "Descartado"]

# Perfiles comerciales fijos por nombre real (no al azar), para que la demo
# siempre muestre variedad: campanas en verde puro, otras en verde con
# algunos conjuntos en amarillo, otras en amarillo y otras en rojo (ver
# comercialCell en el HTML: pct>=70 verde, >=40 amarillo, si no rojo).
# CAMPAIGN_SUFFIXES se recorre desde el indice 0 y get_campaigns siempre
# genera al menos 3 campanas (randint(3, 5)), asi que los primeros 3
# sufijos (verde/amarillo/rojo) siempre estan presentes.
CAMPAIGN_COMMERCIAL_PROFILES = {
    "Prospectos": "green",
    "Retargeting": "yellow",
    "Audiencia Amplia": "red",
    "Lookalike": "green",
    "Geo Segmentada": "yellow",
    "Formulario Corto": "green",
}
ADSET_COMMERCIAL_PROFILES = {
    "Interés amplio": "green",
    "Remarketing 30d": "green",
    "Lookalike 1%": "yellow",
    "Geo Capital": "green",
    "Creativo Video": "yellow",
    "Creativo Carrusel": "red",
    "Audiencia Fría": "red",
    "Audiencia Cálida": "green",
}
AD_COMMERCIAL_PROFILES = ("green", "yellow", "red")

# Margen de sobra respecto a los cortes de comercialCell (70/40) para que
# el redondeo de los conteos enteros nunca empuje el resultado al balde
# vecino.
CRM_PROFILE_PCT_RANGE = {
    "green": (80, 96),
    "yellow": (48, 64),
    "red": (8, 32),
}


def _campaign_commercial_profile(name):
    suffix = name.rsplit(" - ", 1)[-1] if " - " in name else name
    return CAMPAIGN_COMMERCIAL_PROFILES.get(suffix, "green")


def _adset_commercial_profile(name):
    return ADSET_COMMERCIAL_PROFILES.get(name, "yellow")


def _ad_commercial_profile(ad_id):
    return AD_COMMERCIAL_PROFILES[_seed_int("ad_commercial_profile", ad_id) % 3]


def _synth_category_counts(rng, target_pct, total):
    intermedio = min(round(total * rng.uniform(0.15, 0.45)), total)
    remaining = total - intermedio
    positivo = round(target_pct * total / 100 - intermedio * 0.5)
    positivo = max(0, min(positivo, remaining))
    negativo = total - positivo - intermedio
    return positivo, intermedio, negativo


def _synth_quality(kind, key, profile, period):
    rng = _rng("crm_quality", kind, key, profile, period or "current")
    total = rng.randint(9, 22)
    low, high = CRM_PROFILE_PCT_RANGE[profile]
    target_pct = rng.uniform(low, high)
    positivo, intermedio, negativo = _synth_category_counts(rng, target_pct, total)

    breakdown = []
    if positivo:
        breakdown.append({
            "category": "positivo", "count": positivo,
            "label": rng.choice(CRM_POSITIVE_LABELS),
        })
    if intermedio:
        breakdown.append({
            "category": "intermedio", "count": intermedio,
            "label": rng.choice(CRM_INTERMEDIATE_LABELS),
        })
    if negativo:
        breakdown.append({
            "category": "negativo", "count": negativo,
            "label": rng.choice(CRM_NEGATIVE_LABELS),
        })

    return {
        "leads_classified": total,
        "quality_pct": round((positivo + intermedio * 0.5) / total * 100, 1),
        "opportunities": positivo,
        "category_breakdown": breakdown,
    }


class _DemoQualityBucket(dict):
    """
    Dict "vago": el resultado por campana/conjunto/anuncio se genera y
    cachea recien la primera vez que se pide (via .get, el unico metodo
    que usa analysis.py sobre estos baldes) en vez de precalcular todo el
    universo posible de nombres -- asi no hace falta conocer de antemano
    que campanas/conjuntos va a pedir cada cliente.
    """

    def __init__(self, kind, profile_resolver, period):
        super().__init__()
        self._kind = kind
        self._profile_resolver = profile_resolver
        self._period = period

    def get(self, key, default=None):
        if key not in self:
            profile = self._profile_resolver(key)
            self[key] = _synth_quality(self._kind, key, profile, self._period)
        return dict.get(self, key, default)


def get_campaign_quality(period=None):
    return {
        "by_campaign": _DemoQualityBucket("campaign", _campaign_commercial_profile, period),
        "by_adset": _DemoQualityBucket("adset", _adset_commercial_profile, period),
        "by_ad": _DemoQualityBucket("ad", _ad_commercial_profile, period),
    }


def get_adset_ads_mtd(adset_id, objective_type="leads"):
    band = BANDS.get(objective_type, BANDS["leads"])
    rng = _rng("adset_ads_mtd", adset_id)
    base_cpl = round(rng.uniform(band["low"], band["high"]), 2)
    count = rng.randint(1, 4)
    days_elapsed = _mtd_days_elapsed() or 1

    result = []

    for i in range(count):
        name = AD_NAMES[i % len(AD_NAMES)]
        ad_id = f"demo_ad_{_seed_int(adset_id, name) % 10 ** 12}"
        bucket = _bucket_for_index(rng, i, count)
        cpl_value = _cpl_for_bucket(rng, bucket, base_cpl)
        daily_leads = rng.uniform(0.2, 2.5)
        mtd_leads = max(round(daily_leads * days_elapsed), 0)
        mtd_spend = round(cpl_value * mtd_leads, 2)

        result.append(
            {
                "id": ad_id,
                "name": name,
                "active": rng.random() > 0.15,
                "thumbnail_url": None,
                "mtd_leads": mtd_leads,
                "mtd_spend": mtd_spend,
            }
        )

    return result
