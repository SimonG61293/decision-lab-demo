import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from crm_connector import CRMError, get_campaign_quality, resolve_positive_label
from meta_connector import (
    DEFAULT_OBJECTIVE_TYPE,
    get_ad_id_map,
    get_adset_ads_mtd,
    get_campaign_adsets_mtd,
    get_campaigns,
    get_campaigns_mtd_totals,
    get_previous_month_range,
    get_recent_days,
)


def cpl(spend, results):
    return round(spend / results, 2) if results else None


def daily_target_from_monthly(monthly_leads):
    today = date.today()
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    return round(monthly_leads / days_in_month, 1)


def commercial_summary(
    spend, leads, opportunities, positive_label=None, category_breakdown=None
):
    return {
        "spend": spend,
        "leads": leads,
        "opportunities": opportunities,
        "positive_label": positive_label,
        "category_breakdown": category_breakdown or [],
        # Sin un unico valor real detras de "positivo" este periodo, no hay
        # forma honesta de prorratear gasto/leads entre valores distintos
        # (ver resolve_positive_label) -- se omite la division.
        "cost_per_opportunity": (
            round(spend / opportunities, 2)
            if opportunities and positive_label
            else None
        ),
        "leads_per_opportunity": (
            round(leads / opportunities, 1)
            if opportunities and positive_label
            else None
        ),
    }


def trend(current, previous):
    if current is None or previous is None:
        return None

    if current > previous:
        return "up"

    if current < previous:
        return "down"

    return "flat"


def status(value, max_cpl):
    if value is None:
        return "watch"

    if value <= max_cpl:
        return "healthy"

    if value <= max_cpl * 1.25:
        return "watch"

    return "critical"


def volume_score(ratio):
    if ratio is None:
        return 2

    if ratio >= 90:
        return 3

    if ratio >= 80:
        return 2

    return 1


def cpl_ratio_score(ratio):
    if ratio is None:
        return 2

    if ratio <= 105:
        return 3

    if ratio <= 115:
        return 2

    return 1


def client_status_from_score(final_score):
    if final_score > 2.5:
        return "healthy"

    if final_score >= 2:
        return "watch"

    return "critical"


def priority_score(analysis, max_monthly_budget):
    client = analysis["client"]
    summary = analysis["summary"]
    campaigns = analysis["campaigns"]

    daily_target = client["daily_target"]

    deficit_ratio = (
        min(summary["deficit"] / daily_target, 1)
        if daily_target
        else 0
    )

    total_campaigns = len(campaigns)
    critical_count = sum(
        1 for c in campaigns if c["status"] == "critical"
    )
    watch_count = sum(
        1 for c in campaigns if c["status"] == "watch"
    )

    critical_ratio = (
        (critical_count + 0.5 * watch_count) / total_campaigns
        if total_campaigns
        else 0
    )

    yesterday_cpl = summary["yesterday_cpl"]
    seven_cpl = summary["seven_cpl"]

    worsening_ratio = 0
    if yesterday_cpl and seven_cpl:
        worsening_ratio = min(
            max((yesterday_cpl - seven_cpl) / seven_cpl, 0),
            1,
        )

    budget_ratio = (
        client["monthly_budget"] / max_monthly_budget
        if max_monthly_budget
        else 0
    )

    score = round(
        40 * deficit_ratio
        + 35 * critical_ratio
        + 15 * worsening_ratio
        + 10 * budget_ratio,
        1,
    )

    return {
        "score": score,
        "deficit_ratio": round(deficit_ratio * 100, 1),
        "critical_count": critical_count,
        "watch_count": watch_count,
        "critical_ratio": round(critical_ratio * 100, 1),
        "worsening_ratio": round(worsening_ratio * 100, 1),
        "budget_ratio": round(budget_ratio * 100, 1),
    }


def get_campaign_adset_commercial_summary(client_config, account_id, campaign_id):
    """
    Resumen comercial del mes (MTD) por conjunto de anuncios de UNA
    campana, cruzando gasto/leads reales de Meta (incluidos conjuntos
    pausados) contra oportunidades del CRM. Un conjunto pausado solo se
    incluye si genero al menos una oportunidad este mes -- si no genero
    nada, no aporta nada al analisis comercial y se omite.

    Ademas devuelve, por separado, los nombres de conjuntos de ESTA
    campana que generaron una oportunidad el MES ANTERIOR (sin recalcular
    gasto/leads de ese mes) -- solo para avisar que "esto genero algo el
    mes pasado", pensado para detectar oportunidades que maduraron con
    retraso en el CRM.
    """
    objective_type = client_config.get("objective_type", DEFAULT_OBJECTIVE_TYPE)
    adsets_mtd = get_campaign_adsets_mtd(account_id, campaign_id, objective_type)

    if not adsets_mtd:
        return {"adsets": [], "previous_month_summary": {"totals": [], "by_adset": []}}

    crm_config = client_config.get("crm")
    crm_quality_by_adset = {}
    previous_month_quality_by_adset = {}

    if crm_config:
        ad_id_map = get_ad_id_map(account_id) if objective_type == "messaging" else None

        try:
            crm_quality_by_adset = get_campaign_quality(
                crm_config, ad_id_map=ad_id_map
            )["by_adset"]
        except CRMError:
            crm_quality_by_adset = {}

        try:
            previous_month_quality_by_adset = get_campaign_quality(
                crm_config, date_range=get_previous_month_range(), ad_id_map=ad_id_map
            )["by_adset"]
        except CRMError:
            previous_month_quality_by_adset = {}

    result = []

    for adset in adsets_mtd:
        crm_quality = crm_quality_by_adset.get(adset["name"], {})
        opportunities = crm_quality.get("opportunities", 0)

        if not adset["active"] and not opportunities:
            continue

        category_breakdown = crm_quality.get("category_breakdown") or []

        result.append(
            {
                "id": adset["id"],
                "name": adset["name"],
                "active": adset["active"],
                **commercial_summary(
                    adset["mtd_spend"], adset["mtd_leads"], opportunities,
                    resolve_positive_label(category_breakdown), category_breakdown,
                ),
            }
        )

    # Resumen de "estado verde" del mes anterior, a nivel CAMPANA (totales
    # por nombre real de estado, sumando todos los conjuntos) y a nivel
    # conjunto (para el detalle) -- nunca un generico tipo "oportunidad",
    # siempre el nombre real (Venta, Flujo_Completo, etc.) con su cantidad.
    previous_month_totals = {}
    previous_month_by_adset = []

    for adset in adsets_mtd:
        quality = previous_month_quality_by_adset.get(adset["name"], {})
        breakdown = quality.get("category_breakdown") or []
        positivos = [item for item in breakdown if item["category"] == "positivo"]

        if not positivos:
            continue

        for item in positivos:
            previous_month_totals[item["label"]] = (
                previous_month_totals.get(item["label"], 0) + item["count"]
            )

        previous_month_by_adset.append(
            {
                "name": adset["name"],
                "items": [
                    {"label": item["label"], "count": item["count"]}
                    for item in positivos
                ],
            }
        )

    previous_month_by_adset.sort(key=lambda entry: entry["name"])
    previous_month_totals_list = sorted(
        ({"label": label, "count": count} for label, count in previous_month_totals.items()),
        key=lambda item: item["count"],
        reverse=True,
    )

    return {
        "adsets": result,
        "previous_month_summary": {
            "totals": previous_month_totals_list,
            "by_adset": previous_month_by_adset,
        },
    }


def get_adset_ad_commercial_summary(client_config, adset_id):
    """
    Resumen comercial del mes (MTD) por anuncio de UN conjunto, cruzando
    gasto/leads reales de Meta (incluidos anuncios pausados) contra
    oportunidades del CRM -- mismo patron que
    get_campaign_adset_commercial_summary, un nivel mas abajo (conjunto ->
    anuncio en vez de campana -> conjunto).

    El cruce con el CRM va directo por ad_id (get_campaign_quality ya arma
    un balde "by_ad" con el ID crudo de Meta, ver su docstring): a
    diferencia del cruce por campana/conjunto, aca no hace falta
    ad_id_map -- ese mapa solo resuelve NOMBRES para clientes de mensajeria,
    pero el ID de anuncio en si ya coincide 1 a 1 entre CRM y Meta.
    """
    objective_type = client_config.get("objective_type", DEFAULT_OBJECTIVE_TYPE)
    ads_mtd = get_adset_ads_mtd(adset_id, objective_type)

    if not ads_mtd:
        return {"ads": []}

    crm_config = client_config.get("crm")
    crm_quality_by_ad = {}

    if crm_config:
        try:
            crm_quality_by_ad = get_campaign_quality(crm_config)["by_ad"]
        except CRMError:
            crm_quality_by_ad = {}

    result = []

    for ad in ads_mtd:
        crm_quality = crm_quality_by_ad.get(ad["id"], {})
        opportunities = crm_quality.get("opportunities", 0)

        if not ad["active"] and not opportunities:
            continue

        category_breakdown = crm_quality.get("category_breakdown") or []

        result.append(
            {
                "id": ad["id"],
                "name": ad["name"],
                "active": ad["active"],
                "thumbnail_url": ad.get("thumbnail_url"),
                **commercial_summary(
                    ad["mtd_spend"], ad["mtd_leads"], opportunities,
                    resolve_positive_label(category_breakdown), category_breakdown,
                ),
            }
        )

    return {"ads": result}


def get_recent_days_summary(client_config, days=3):
    meta_sources = client_config["meta_sources"]
    objective_type = client_config.get("objective_type", DEFAULT_OBJECTIVE_TYPE)

    with ThreadPoolExecutor(max_workers=max(len(meta_sources), 1)) as executor:
        source_futures = [
            executor.submit(
                get_recent_days,
                source["ad_account_id"],
                source["campaign_prefixes"],
                objective_type,
            )
            for source in meta_sources
        ]

        per_source_days = [future.result() for future in source_futures]

    combined = {}

    for source_days in per_source_days:
        for day in source_days:
            bucket = combined.setdefault(
                day["date"], {"leads": 0, "spend": 0.0, "impressions": 0}
            )
            bucket["leads"] += day["leads"]
            bucket["spend"] += day["spend"]
            bucket["impressions"] += day["impressions"]

    # "Ayer" se determina UNA sola vez sobre el total ya combinado de
    # todas las cuentas del cliente, no cuenta por cuenta: si una cuenta
    # quedo sin actividad reciente (campanas migradas o pausadas hace
    # semanas), su propio "dia mas reciente" no es ayer de verdad, y
    # recortar con esa referencia mezclaria su ventana vieja con la de
    # una cuenta vigente.
    sorted_days = sorted(combined.items(), key=lambda item: item[0], reverse=True)
    recent_days = reversed(sorted_days[1:1 + days])

    result = []

    for day, totals in recent_days:
        spend_total = round(totals["spend"], 2)
        result.append(
            {
                "date": day,
                "leads": totals["leads"],
                "spend": spend_total,
                "cpl": cpl(spend_total, totals["leads"]),
                "impressions": totals["impressions"],
            }
        )

    return result


def analyze_client(client_config):
    objectives = client_config["objectives"]

    client = {
        "id": client_config["id"],
        "name": client_config["name"],
        "currency": client_config["currency"],
        "daily_target": daily_target_from_monthly(objectives["monthly_leads"]),
        "monthly_target": objectives["monthly_leads"],
        "target_cpl": objectives["target_cpl"],
        "max_cpl": objectives["max_cpl"],
        "monthly_budget": objectives["monthly_budget"],
    }

    meta_campaigns = []

    meta_sources = client_config["meta_sources"]
    objective_type = client_config.get("objective_type", DEFAULT_OBJECTIVE_TYPE)

    with ThreadPoolExecutor(max_workers=max(len(meta_sources) * 2, 1)) as executor:
        source_futures = [
            executor.submit(
                get_campaigns,
                source["ad_account_id"],
                source["campaign_prefixes"],
                objective_type,
            )
            for source in meta_sources
        ]

        # Aparte de la lista de campanas activas (para la tabla), se suma
        # el gasto/leads del mes de TODAS las campanas que matchean el
        # prefijo sin importar su estado actual -- una campana pausada a
        # mitad de mes igual gasto y genero leads reales mientras estuvo
        # activa, y eso debe seguir contando para el objetivo mensual (ver
        # docstring de get_campaigns_mtd_totals). No dispara llamados
        # nuevos a Meta: reusa el mismo cache de cuenta que get_campaigns.
        mtd_totals_futures = [
            executor.submit(
                get_campaigns_mtd_totals,
                source["ad_account_id"],
                source["campaign_prefixes"],
                objective_type,
            )
            for source in meta_sources
        ]

        for future in source_futures:
            meta_campaigns.extend(future.result())

        mtd_leads_all_statuses = 0
        mtd_spend_all_statuses = 0
        for future in mtd_totals_futures:
            totals = future.result()
            mtd_leads_all_statuses += totals["leads"]
            mtd_spend_all_statuses += totals["spend"]

    crm_config = client_config.get("crm")
    crm_quality_by_campaign = {}
    crm_quality_by_adset = {}

    if crm_config:
        ad_id_map = None
        if objective_type == "messaging":
            ad_id_map = {}
            for source in meta_sources:
                ad_id_map.update(get_ad_id_map(source["ad_account_id"]))

        try:
            crm_quality = get_campaign_quality(crm_config, ad_id_map=ad_id_map)
            crm_quality_by_campaign = crm_quality["by_campaign"]
            crm_quality_by_adset = crm_quality["by_adset"]
        except CRMError:
            # El CRM puede estar caido o sin credenciales validas: no debe
            # tumbar el analisis de Meta, que sigue siendo util sin esto.
            crm_quality_by_campaign = {}
            crm_quality_by_adset = {}

    campaigns = []
    total_leads = 0
    total_spend = 0
    total_configured_budget = 0
    total_impressions = 0
    total_same_weekday_impressions = 0
    total_same_weekday_leads = 0
    seven_day_leads = 0
    seven_day_spend = 0
    mtd_leads = mtd_leads_all_statuses
    mtd_spend = mtd_spend_all_statuses
    mtd_days_elapsed = 0

    for campaign in meta_campaigns:
        leads = campaign.get("leads", 0)
        spend = campaign.get("spend", 0)
        campaign_cpl = campaign.get("cpl")
        campaign_seven_day_leads = campaign.get("seven_day_leads", 0)
        campaign_seven_day_spend = campaign.get("seven_day_spend", 0)
        campaign_seven_day_cpl = campaign.get("seven_day_cpl")

        total_leads += leads
        total_spend += spend
        total_configured_budget += campaign.get("budget") or 0
        total_impressions += campaign.get("impressions") or 0
        total_same_weekday_impressions += (
            campaign.get("same_weekday_last_week_impressions") or 0
        )
        total_same_weekday_leads += (
            campaign.get("same_weekday_last_week_leads") or 0
        )
        seven_day_leads += campaign_seven_day_leads
        seven_day_spend += campaign_seven_day_spend
        mtd_days_elapsed = campaign.get(
            "mtd_days_elapsed",
            mtd_days_elapsed,
        )

        campaign_name = (campaign.get("name") or "").strip()
        crm_quality = crm_quality_by_campaign.get(campaign_name, {})
        campaign_category_breakdown = crm_quality.get("category_breakdown") or []

        campaigns.append(
            {
                "id": campaign.get("id"),
                "account_id": campaign.get("account_id"),
                "name": campaign.get("name"),
                "results": leads,
                "spend": spend,
                "cpl": campaign_cpl,
                "seven_day_results": campaign_seven_day_leads,
                "seven_day_cpl": campaign_seven_day_cpl,
                "previous_seven_day_results": campaign.get("previous_seven_day_leads"),
                "previous_seven_day_cpl": campaign.get("previous_seven_day_cpl"),
                "results_trend": trend(
                    campaign_seven_day_leads,
                    campaign.get("previous_seven_day_leads"),
                ),
                "cpl_trend": trend(
                    campaign_seven_day_cpl,
                    campaign.get("previous_seven_day_cpl"),
                ),
                "cpm": campaign.get("cpm"),
                "impressions": campaign.get("impressions"),
                "budget": campaign.get("budget"),
                "meta_status": campaign.get("effective_status"),
                "status": status(
                    campaign_seven_day_cpl,
                    client["max_cpl"],
                ),
                "crm_quality_pct": crm_quality.get("quality_pct"),
                "crm_leads_classified": crm_quality.get("leads_classified"),
                "commercial_summary": commercial_summary(
                    campaign.get("mtd_spend") or 0,
                    campaign.get("mtd_leads") or 0,
                    crm_quality.get("opportunities", 0),
                    resolve_positive_label(campaign_category_breakdown),
                    campaign_category_breakdown,
                ),
                "adsets": [
                    {
                        **adset,
                        "status": status(
                            adset["seven_day_cpl"],
                            client["max_cpl"],
                        ),
                        "results_trend": trend(
                            adset.get("seven_day_results"),
                            adset.get("previous_seven_day_results"),
                        ),
                        "cpl_trend": trend(
                            adset.get("seven_day_cpl"),
                            adset.get("previous_seven_day_cpl"),
                        ),
                        "crm_quality_pct": crm_quality_by_adset.get(
                            adset["name"], {}
                        ).get("quality_pct"),
                        "crm_leads_classified": crm_quality_by_adset.get(
                            adset["name"], {}
                        ).get("leads_classified"),
                        "category_breakdown": crm_quality_by_adset.get(
                            adset["name"], {}
                        ).get("category_breakdown")
                        or [],
                    }
                    for adset in campaign.get("adsets", [])
                ],
            }
        )

    yesterday_cpl = cpl(total_spend, total_leads)
    seven_cpl = cpl(seven_day_spend, seven_day_leads)
    avg_7 = round(seven_day_leads / 7, 1)

    deficit = max(
        client["daily_target"] - total_leads,
        0,
    )

    recovery_budget = round(
        deficit * (
            yesterday_cpl
            or client["target_cpl"]
        ),
        2,
    )

    priority = "critical" if deficit > 0 else "healthy"

    required_daily_budget = (
        round(client["daily_target"] * seven_cpl, 2)
        if seven_cpl
        else None
    )

    budget_variance_pct = (
        round(
            (total_spend - total_configured_budget) / total_configured_budget * 100,
            1,
        )
        if total_configured_budget
        else None
    )

    impressions_variance_pct = (
        round(
            (total_impressions - total_same_weekday_impressions)
            / total_same_weekday_impressions * 100,
            1,
        )
        if total_same_weekday_impressions
        else None
    )

    leads_variance_pct = (
        round(
            (total_leads - total_same_weekday_leads)
            / total_same_weekday_leads * 100,
            1,
        )
        if total_same_weekday_leads
        else None
    )

    budget_action_pct = (
        round(
            abs(required_daily_budget - total_spend) / total_spend * 100,
            1,
        )
        if required_daily_budget and total_spend
        else None
    )

    budget_action_direction = (
        "subir"
        if required_daily_budget and required_daily_budget > total_spend
        else "bajar"
    )

    mtd_cpl = cpl(mtd_spend, mtd_leads)

    expected_leads_to_date = (
        client["daily_target"] * mtd_days_elapsed
        if mtd_days_elapsed
        else None
    )

    volume_ratio = (
        round(mtd_leads / expected_leads_to_date * 100, 1)
        if expected_leads_to_date
        else None
    )

    cpl_ratio = (
        round(mtd_cpl / client["max_cpl"] * 100, 1)
        if mtd_cpl
        else None
    )

    volume_ratio_score = volume_score(volume_ratio)
    cpl_ratio_score_value = cpl_ratio_score(cpl_ratio)

    client_score = round(
        (volume_ratio_score + cpl_ratio_score_value) / 2,
        2,
    )

    client_status = client_status_from_score(client_score)

    return {
        "client": {
            **client,
            "yesterday_leads": total_leads,
            "yesterday_spend": round(total_spend, 2),
        },
        "summary": {
            "yesterday_cpl": yesterday_cpl,
            "seven_cpl": seven_cpl,
            "avg_7": avg_7,
            "seven_day_leads": seven_day_leads,
            "seven_day_spend": round(seven_day_spend, 2),
            "deficit": deficit,
            "recovery_budget": recovery_budget,
            "required_daily_budget": required_daily_budget,
            "total_configured_budget": round(total_configured_budget, 2),
            "budget_variance_pct": budget_variance_pct,
            "budget_action_pct": budget_action_pct,
            "budget_action_direction": budget_action_direction,
            "total_impressions": total_impressions,
            "same_weekday_last_week_impressions": total_same_weekday_impressions,
            "impressions_variance_pct": impressions_variance_pct,
            "same_weekday_last_week_leads": total_same_weekday_leads,
            "leads_variance_pct": leads_variance_pct,
            "priority": priority,
            "mtd_leads": mtd_leads,
            "mtd_spend": round(mtd_spend, 2),
            "mtd_cpl": mtd_cpl,
            "mtd_days_elapsed": mtd_days_elapsed,
            "volume_ratio": volume_ratio,
            "cpl_ratio": cpl_ratio,
            "volume_score": volume_ratio_score,
            "cpl_score": cpl_ratio_score_value,
            "client_score": client_score,
            "client_status": client_status,
        },
        "campaigns": campaigns,
        "plan": {
            "pause": [],
            "wait": [],
            "maintain": [],
        },
    }