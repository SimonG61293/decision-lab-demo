import collections
import datetime as dt
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

from meta_connector import DEMO_MODE, build_ca_bundle, get_month_to_date_range

if DEMO_MODE:
    import demo_data

load_dotenv()

CA_BUNDLE_PATH = Path(__file__).with_name(".ca_bundle.pem")

SESSION = requests.Session()
SESSION.verify = build_ca_bundle()

# El CRM de este cliente no expone /Api/V8/... (falta el rewrite en el
# servidor); hay que pasar por index.php.
API_PREFIX = "Api/index.php"

# Categorias canonicas para clasificar leads del CRM, con su peso en el
# calculo de calidad comercial por campana (ver get_campaign_quality).
CANONICAL_CRM_CATEGORIES = {"positivo", "intermedio", "negativo"}
CRM_CATEGORY_WEIGHTS = {"positivo": 1.0, "intermedio": 0.5, "negativo": 0.0}

CAMPOS_MARKETING = [
    "id",
    "date_entered",
    "date_modified",
    "lead_source",
    "utm_source_c",
    "utm_campaign_c",
    "status",
    "sub_status_c",
    "assigned_user_name",
]

# Cache de tokens en memoria, uno por cliente (env_prefix -> token/vencimiento).
_TOKENS = {}


class CRMError(Exception):
    pass


def _env(prefix, suffix):
    return os.getenv(f"{prefix}_{suffix}", "")


def _get_token(env_prefix):
    cached = _TOKENS.get(env_prefix)
    margen = dt.timedelta(seconds=60)

    if cached and dt.datetime.now(dt.timezone.utc) + margen < cached["vence"]:
        return cached["token"]

    base_url = _env(env_prefix, "URL").rstrip("/")
    usuario = _env(env_prefix, "USER")
    password = _env(env_prefix, "PASS")
    client_id = _env(env_prefix, "CLIENT_ID")
    client_secret = _env(env_prefix, "CLIENT_SECRET")

    faltan = [
        nombre
        for nombre, valor in [
            ("URL", base_url), ("USER", usuario), ("PASS", password),
            ("CLIENT_ID", client_id), ("CLIENT_SECRET", client_secret),
        ]
        if not valor
    ]
    if faltan:
        raise CRMError(
            f"Faltan variables de entorno para {env_prefix}: "
            + ", ".join(f"{env_prefix}_{n}" for n in faltan)
        )

    response = SESSION.post(
        f"{base_url}/{API_PREFIX}/access_token",
        json={
            "grant_type": "password",
            "client_id": client_id,
            "client_secret": client_secret,
            "username": usuario,
            "password": password,
        },
        timeout=30,
    )
    response.raise_for_status()
    datos = response.json()

    if "access_token" not in datos:
        raise CRMError(f"El CRM no devolvio token: {datos}")

    token = datos["access_token"]
    vence = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
        seconds=int(datos.get("expires_in", 3600))
    )
    _TOKENS[env_prefix] = {"token": token, "vence": vence}
    return token


def _get(env_prefix, ruta, params):
    base_url = _env(env_prefix, "URL").rstrip("/")
    token = _get_token(env_prefix)

    response = SESSION.get(
        f"{base_url}/{API_PREFIX}/{ruta}",
        params=params,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def _params(modulo, campos, desde, hasta, filtros, orden, campo_fecha):
    p = {}
    if campos:
        p[f"fields[{modulo}]"] = ",".join(campos)
    if desde:
        p[f"filter[{campo_fecha}][GT]"] = desde
    if hasta:
        p[f"filter[{campo_fecha}][LT]"] = hasta
    for clave, valor in (filtros or {}).items():
        campo, _, op = clave.partition("__")
        p[f"filter[{campo}][{op or 'eq'}]"] = valor
    if orden:
        p["sort"] = orden
    return p


def get_leads(env_prefix, desde=None, hasta=None, campos=None, filtros=None,
              orden="-date_entered", campo_fecha="date_entered",
              tam_pagina=200, max_registros=None, modulo="Leads"):
    """
    Trae registros paginando hasta el final. Por defecto el modulo Leads,
    pero algunos clientes convierten el Lead en un Contact apenas cierran
    la venta (ver get_campaign_quality) -- para esos, modulo="Contacts"
    trae del modulo correspondiente en cambio (mismo esquema de paginado,
    Contacts en este CRM comparte los mismos campos UTM que Leads).

    desde/hasta: 'YYYY-MM-DD', ambos exclusivos (filtran sobre campo_fecha).
    """
    campos = campos or CAMPOS_MARKETING
    p = _params(modulo, campos, desde, hasta, filtros, orden, campo_fecha)
    p["page[size]"] = tam_pagina

    filas, pagina = [], 1
    while True:
        p["page[number]"] = pagina
        resp = _get(env_prefix, f"V8/module/{modulo}", p)
        # El "id" real del registro vive en el nivel superior del recurso
        # JSON:API, no dentro de "attributes" -- pedirlo en `campos` no lo
        # trae (no es un atributo real), asi que se inyecta siempre aca
        # para que fila["id"] funcione en quien lo necesite (ej. deduplicar
        # Leads convertidos contra el Contact que generaron).
        filas += [
            {**d.get("attributes", {}), "id": d.get("id")}
            for d in resp.get("data", [])
        ]

        total = resp.get("meta", {}).get("total-pages", pagina)
        if max_registros and len(filas) >= max_registros:
            return filas[:max_registros]
        if pagina >= total or not resp.get("data"):
            return filas
        pagina += 1


def get_state_taxonomy(env_prefix, status_field="status",
                        sub_status_field="sub_status_c", meses=6,
                        source_field=None, source_value=None):
    """
    Trae los valores reales (en vivo) que toman status/sub_status_c, con su
    conteo. Sirve para poblar la UI donde el usuario asigna una categoria
    canonica a cada valor. Se llama al abrir la configuracion del cliente,
    y ademas hay un hilo que la precalienta para TODOS los clientes con CRM
    en cada arranque del servidor -- por eso, acotada a `meses` (6 por
    defecto) en vez de traer el historico completo: en un cliente con anos
    de antiguedad y mucho volumen mensual, escanear todo puede ser pesado.

    source_field/source_value: algunos CRM comparten instancia con otras
    fuentes de leads ajenas a esta campana (ej. cartera de clientes
    existente, mucho mas grande que los leads de marketing) -- si se pasan,
    se filtra el escaneo a esa fuente puntual (ej. lead_source="Facebook"),
    lo que ademas de acotar el volumen evita mostrar estados que nunca
    aplican a los leads reales de esta campana.

    Si la ventana acotada viene vacia (cliente nuevo sin actividad
    reciente, o que estuvo apagado mas tiempo que `meses` y recien
    retoma), se reintenta una vez sin limite de fecha -- asi el caso
    normal es liviano y el caso raro no se queda sin datos.
    """
    desde = (
        (dt.date.today() - dt.timedelta(days=meses * 30)).isoformat()
        if meses
        else None
    )

    filtros = {source_field: source_value} if source_field and source_value else None

    filas = get_leads(
        env_prefix,
        desde=desde,
        campos=["id", status_field, sub_status_field],
        filtros=filtros,
        tam_pagina=500,
    )

    if not filas and desde:
        filas = get_leads(
            env_prefix,
            desde=None,
            campos=["id", status_field, sub_status_field],
            filtros=filtros,
            tam_pagina=500,
        )

    status_counts = collections.Counter(
        f.get(status_field) for f in filas if f.get(status_field)
    )
    sub_status_counts = collections.Counter(
        f.get(sub_status_field) for f in filas if f.get(sub_status_field)
    )

    return {
        "total_leads": len(filas),
        "status_values": [
            {"value": value, "count": count}
            for value, count in status_counts.most_common()
        ],
        "sub_status_values": [
            {"value": value, "count": count}
            for value, count in sub_status_counts.most_common()
        ],
    }


def resolve_positive_label(category_breakdown):
    """
    Nombre a usar en la frase de costo-por-conversion ("necesitaste X leads
    por cada {label}"), derivado del desglose REAL de ESTE periodo (no de
    la configuracion general del cliente): si "positivo" tuvo un unico
    valor real este periodo, se usa ese valor tal cual. Si tuvo mas de uno,
    no hay forma honesta de prorratear el gasto/leads entre distintos
    valores (no sabemos cuanto costo realmente una Venta vs. un
    Flujo_Completo), asi que se devuelve None -- quien arma la leyenda
    debe omitir esa frase y quedarse solo con el desglose por nombre real
    (que ya dice cuantos de cada uno hubo).
    """
    positivos = [item for item in category_breakdown if item["category"] == "positivo"]

    if len(positivos) == 1:
        return positivos[0]["label"]

    return None


CATEGORY_ORDER = ["positivo", "intermedio", "negativo"]


def resolve_category_breakdown(by_category):
    """
    Convierte {categoria: {valor_real: conteo}} en una lista lista para
    mostrar en la leyenda comercial: un item por cada VALOR REAL (nunca una
    etiqueta generica "estado verde/amarillo/rojo") -- recordar de memoria
    que color es cada categoria es propenso a error, el nombre real del
    estado no. Ordenado por categoria (positivo, intermedio, negativo) y,
    dentro de cada una, de mayor a menor conteo. Las categorias sin ningun
    lead este periodo se omiten.
    """
    breakdown = []

    for category in CATEGORY_ORDER:
        valores = by_category.get(category)
        if not valores:
            continue

        for valor, count in sorted(valores.items(), key=lambda item: item[1], reverse=True):
            breakdown.append({"category": category, "count": count, "label": valor})

    return breakdown


def _acumular(bucket_dict, key, category, peso, es_oportunidad, valor_real):
    bucket = bucket_dict.setdefault(
        key,
        {"weighted": 0.0, "classified": 0, "opportunities": 0, "by_category": {}},
    )
    bucket["weighted"] += peso
    bucket["classified"] += 1
    bucket["opportunities"] += es_oportunidad
    valores = bucket["by_category"].setdefault(category, {})
    valores[valor_real] = valores.get(valor_real, 0) + 1


def _procesar_filas(
    filas, status_field, sub_status_field, status_map, sub_status_map,
    campaign_field, adset_field, ad_id_field, ad_id_map,
    acumulado_campana, acumulado_conjunto, acumulado_ad,
    excluir_ids=None, contact_id_field=None, contact_ids_positivos=None,
    forzar_categoria_positiva=None, campaign_name_strip_suffix=None,
    campaign_name_replacements=None,
):
    for fila in filas:
        # Deduplicacion Lead->Contact: si este registro (tipicamente un
        # Contact) es el mismo que ya se conto como oportunidad del lado
        # Leads (ver contact_id_field/contact_ids_positivos abajo), se
        # saltea entero para no sumar la misma venta dos veces.
        if excluir_ids and fila.get("id") in excluir_ids:
            continue

        if forzar_categoria_positiva:
            # Algunos clientes consideran que la sola presencia del
            # registro (tipicamente en Contacts, ya filtrado por origen) YA
            # es una venta, sin importar en que etapa de fulfillment este
            # (instalacion pendiente, coordinada, completada, etc.) -- no
            # hay status/sub_status que clasificar, todo cuenta como
            # "positivo" con esta etiqueta fija.
            category = "positivo"
            valor_real = forzar_categoria_positiva
        else:
            sub_value = fila.get(sub_status_field)
            status_value = fila.get(status_field)

            # "El estado mas especifico gana": si hay sub-estado
            # clasificado, se usa esa categoria; si no, se cae al estado
            # general.
            if sub_value and sub_value in sub_status_map:
                category = sub_status_map[sub_value]
            elif status_value and status_value in status_map:
                category = status_map[status_value]
            else:
                continue

            # El valor real que gano la clasificacion (sub-estado o
            # estado): se guarda para poder desglosar la leyenda comercial
            # por valor real, no solo por categoria agregada.
            valor_real = sub_value if (sub_value and sub_value in sub_status_map) else status_value

        peso = CRM_CATEGORY_WEIGHTS.get(category, 0.0)
        es_oportunidad = category == "positivo"

        # Si esta fila es un Lead que ya conto como oportunidad y tiene un
        # Contact vinculado (conversion), se guarda ese contact_id para que
        # el pase por Contacts lo excluya -- "Venta cuenta apenas aparece,
        # Activada no suma de nuevo" (misma venta, dos registros).
        if es_oportunidad and contact_id_field and contact_ids_positivos is not None:
            linked_contact_id = (fila.get(contact_id_field) or "").strip()
            if linked_contact_id:
                contact_ids_positivos.add(linked_contact_id)

        # ad_id siempre se guarda con el ID crudo de Meta (utm_content_c u
        # otro campo configurado): ese ID matchea directo contra el "id" que
        # devuelve la API de Meta a nivel anuncio, sin necesitar ad_id_map
        # (que solo resuelve nombre de campana/conjunto para clientes de
        # mensajeria).
        ad_id = (fila.get(ad_id_field) or "").strip()

        if ad_id_map is not None:
            resolved = ad_id_map.get(ad_id)
            if not resolved:
                continue
            campaign_name = resolved["campaign_name"]
            adset_name = resolved["adset_name"]
        else:
            campaign_name = (fila.get(campaign_field) or "").strip()
            adset_name = (fila.get(adset_field) or "").strip()

            # Algunos equipos marcan a mano en el CRM que corrigieron la
            # campana de un lead agregando un sufijo fijo (ej. "modificado")
            # al campo -- el dato del CRM queda intacto, esto solo lo
            # ignora AL COMPARAR contra el nombre real de Meta, para que la
            # correccion manual no rompa la atribucion por campana. Se
            # compara sin el espacio inicial del sufijo configurado porque
            # algunos leads tienen el campo entero reducido a solo la
            # palabra (sin espacio adelante, ej. "modificado" a secas).
            suffix = (campaign_name_strip_suffix or "").strip()
            if suffix and campaign_name.lower().endswith(suffix.lower()):
                campaign_name = campaign_name[: -len(suffix)].strip()

            # Mismo espiritu que el strip de sufijo: algunos equipos
            # tipean a mano una parte del nombre de campana y se comen un
            # tramo fijo (ej. "ARG - FORM" en vez de "ARG - CCI - FORM").
            # Reemplazo literal solo para comparar, el dato del CRM no se
            # toca.
            for buscar, reemplazar in (campaign_name_replacements or []):
                campaign_name = campaign_name.replace(buscar, reemplazar)

        if campaign_name:
            _acumular(acumulado_campana, campaign_name, category, peso, es_oportunidad, valor_real)

        if adset_name:
            _acumular(acumulado_conjunto, adset_name, category, peso, es_oportunidad, valor_real)

        if ad_id:
            _acumular(acumulado_ad, ad_id, category, peso, es_oportunidad, valor_real)


def get_campaign_quality(crm_config, date_range=None, ad_id_map=None):
    """
    Calidad comercial por campana y por conjunto de anuncios: cruza los
    leads del CRM (clasificados segun el mapeo que el usuario guardo en
    clients.json) contra la campana/conjunto de Meta.

    Por defecto cruza por nombre (utm_campaign_c / utm_term_c contra el
    nombre real de la campana en Meta). Si se pasa ad_id_map (un dict
    ad_id -> {"campaign_name", "adset_name"}, ver meta_connector.get_ad_id_map),
    cruza en cambio por ID de anuncio: hay clientes (tipicamente campanas de
    mensajeria) cuyo proveedor no puede escribir el nombre de campana en el
    CRM, pero si el ad_id via UTM Content -- el nombre de campo real se
    configura con crm_config["ad_id_field"] (default "utm_content_c"). Un
    lead cuyo ad_id no aparece en el mapa (fuera de la ventana que cubre
    ad_id_map, o dato sucio) se descarta: no hay forma de atribuirlo.

    Por defecto acota al mes en curso (MTD). Se puede pasar
    date_range=(desde, hasta) en formato ISO para acotar a otro periodo
    (por ejemplo, el mes anterior, para detectar oportunidades que
    maduraron con retraso).

    Una sola consulta acotada al periodo, clasificacion en Python. El
    CRM solo combina filtros con AND (no hay OR), asi que pedir "un estado a
    la vez" no ahorra nada y multiplicaria las consultas por campana.

    Ademas siempre arma un tercer balde "by_ad", agrupado por el ad_id CRUDO
    de crm_config["ad_id_field"] -- ese ID ya coincide directo con el "id"
    que devuelve Meta a nivel anuncio, asi que no necesita ad_id_map (esa
    resolucion de nombres solo hace falta para campana/conjunto en clientes
    de mensajeria). Sirve para el drill-down bajo demanda conjunto->anuncio,
    sin sumarle una consulta extra al CRM: reusa las mismas filas.

    Si crm_config["contacts"] esta configurado, ADEMAS consulta el modulo
    Contacts y suma sus resultados a los MISMOS baldes: algunos clientes
    (tipicamente instaladoras, ej. ADT) convierten el Lead en un Contact
    apenas cierran la venta, asi que el Lead deja de reflejar el estado
    real y el ciclo de vida posterior (activacion/instalacion) vive en
    Contacts, con su PROPIO vocabulario de estados -- ni el campo "status"
    ni valores como "Venta" existen ahi necesariamente. "contacts" es un
    dict con su propio status_field/sub_status_field/state_mapping;
    campaign_field/adset_field/ad_id_field/source_field/source_value se
    heredan del bloque principal salvo que "contacts" los pise (confirmado
    empiricamente que Contacts comparte los mismos campos UTM que Leads en
    los clientes donde se probo esto).

    Deduplicacion Lead->Contact: la conversion NO borra ni cambia el status
    del Lead original (sigue mostrando "Venta" aunque ya se convirtio), asi
    que sin cuidado se contaria la MISMA venta dos veces (una por Leads, otra
    por Contacts). SuiteCRM guarda en el Lead un campo "contact_id" (default,
    configurable via crm_config["lead_contact_id_field"]) que apunta al
    Contact creado en la conversion -- confirmado con datos reales, incluso
    en un caso donde el nombre cambio entre el Lead y el Contact (dato mal
    cargado), el ID coincidio. Regla: "Venta cuenta apenas aparece, Activada
    no suma de nuevo" -- se recolectan los contact_id de los Leads que ya
    contaron como oportunidad este mes, y esos Contacts puntuales se
    excluyen del pase por Contacts. Un Contact cuyo id NO aparece entre esos
    (venta que nunca paso por Leads, o que su Lead vinculado no llego a
    convertirse a tiempo) se cuenta normalmente.

    Devuelve {"by_campaign": {nombre: {...}}, "by_adset": {nombre: {...}},
    "by_ad": {ad_id: {...}}}.
    """
    if DEMO_MODE:
        return demo_data.get_campaign_quality(period=date_range)

    state_mapping = crm_config.get("state_mapping", {})
    status_map = state_mapping.get("status", {})
    sub_status_map = state_mapping.get("sub_status", {})

    contacts_config = crm_config.get("contacts")
    empty = {"by_campaign": {}, "by_adset": {}, "by_ad": {}}

    if not status_map and not sub_status_map and not contacts_config:
        return empty

    campaign_field = crm_config.get("campaign_field", "utm_campaign_c")
    adset_field = crm_config.get("adset_field", "utm_term_c")
    ad_id_field = crm_config.get("ad_id_field", "utm_content_c")
    status_field = crm_config.get("status_field", "status")
    sub_status_field = crm_config.get("sub_status_field", "sub_status_c")
    campaign_name_strip_suffix = crm_config.get("campaign_name_strip_suffix")
    campaign_name_replacements = crm_config.get("campaign_name_replacements")

    if date_range:
        month_start, month_until = date_range
    else:
        month_start, month_until, _days_elapsed = get_month_to_date_range()

    if not month_start:
        return empty

    # filter[...][GT]/[LT] comparan contra la MEDIANOCHE de la fecha dada
    # (timestamp completo, no el dia entero): filter[GT]=month_start ya
    # incluye practicamente todo el dia de month_start (todo lo posterior a
    # las 00:00:00) y excluye correctamente el dia anterior -- NO hay que
    # restarle un dia (se probo restarlo y colaba leads del ultimo dia del
    # mes anterior, con date_entered de esa fecha pero cualquier hora
    # despues de medianoche). Para hasta si hace falta sumar un dia: LT
    # corta en la medianoche de esa fecha, y sin el +1 se pierde el dia de
    # month_until entero.
    desde = month_start
    hasta = (dt.date.fromisoformat(month_until) + dt.timedelta(days=1)).isoformat()

    source_field = crm_config.get("source_field")
    source_value = crm_config.get("source_value")
    filtros = {source_field: source_value} if source_field and source_value else None

    acumulado_campana = {}
    acumulado_conjunto = {}
    acumulado_ad = {}

    # Si hay Contacts configurado, se recolectan los contact_id de los
    # Leads que YA contaron como oportunidad este mes -- el pase por
    # Contacts los excluye para no sumar la misma venta dos veces (ver
    # docstring y _procesar_filas).
    lead_contact_id_field = crm_config.get("lead_contact_id_field", "contact_id")
    contact_ids_positivos = set() if contacts_config else None

    if status_map or sub_status_map:
        campos = ["id", status_field, sub_status_field, ad_id_field]
        if ad_id_map is None:
            campos += [campaign_field, adset_field]
        if contacts_config:
            campos.append(lead_contact_id_field)

        filas = get_leads(
            crm_config["env_prefix"],
            desde=desde,
            hasta=hasta,
            campos=campos,
            filtros=filtros,
            tam_pagina=500,
        )

        _procesar_filas(
            filas, status_field, sub_status_field, status_map, sub_status_map,
            campaign_field, adset_field, ad_id_field, ad_id_map,
            acumulado_campana, acumulado_conjunto, acumulado_ad,
            contact_id_field=lead_contact_id_field,
            contact_ids_positivos=contact_ids_positivos,
            campaign_name_strip_suffix=campaign_name_strip_suffix,
            campaign_name_replacements=campaign_name_replacements,
        )

    if contacts_config:
        # count_all_as: algunos clientes consideran que la sola presencia
        # del registro en Contacts (ya filtrado por origen) ES la venta --
        # no importa en que etapa de fulfillment este (instalacion
        # pendiente, coordinada, completada). En ese caso no hay
        # status/sub_status que mapear, todo lo que pasa el filtro de
        # origen cuenta como "positivo" con esta etiqueta fija. Si no esta
        # seteado, cae al modo anterior (mapear status_c/sub_status_c como
        # en Leads) para clientes donde SI hace falta distinguir por etapa.
        count_all_label = contacts_config.get("count_all_as")
        c_campaign_field = contacts_config.get("campaign_field", campaign_field)
        c_adset_field = contacts_config.get("adset_field", adset_field)
        c_ad_id_field = contacts_config.get("ad_id_field", ad_id_field)
        c_source_field = contacts_config.get("source_field", source_field)
        c_source_value = contacts_config.get("source_value", source_value)
        c_campaign_name_strip_suffix = contacts_config.get(
            "campaign_name_strip_suffix", campaign_name_strip_suffix
        )
        c_campaign_name_replacements = contacts_config.get(
            "campaign_name_replacements", campaign_name_replacements
        )
        c_filtros = (
            {c_source_field: c_source_value}
            if c_source_field and c_source_value
            else None
        )

        if count_all_label:
            c_campos = ["id", c_ad_id_field]
            if ad_id_map is None:
                c_campos += [c_campaign_field, c_adset_field]

            contact_filas = get_leads(
                crm_config["env_prefix"],
                desde=desde,
                hasta=hasta,
                campos=c_campos,
                filtros=c_filtros,
                tam_pagina=500,
                modulo="Contacts",
            )

            _procesar_filas(
                contact_filas, None, None, {}, {},
                c_campaign_field, c_adset_field, c_ad_id_field, ad_id_map,
                acumulado_campana, acumulado_conjunto, acumulado_ad,
                excluir_ids=contact_ids_positivos,
                forzar_categoria_positiva=count_all_label,
                campaign_name_strip_suffix=c_campaign_name_strip_suffix,
                campaign_name_replacements=c_campaign_name_replacements,
            )
        else:
            c_status_field = contacts_config.get("status_field", "status_c")
            c_sub_status_field = contacts_config.get("sub_status_field", sub_status_field)
            c_state_mapping = contacts_config.get("state_mapping", {})
            c_status_map = c_state_mapping.get("status", {})
            c_sub_status_map = c_state_mapping.get("sub_status", {})

            if c_status_map or c_sub_status_map:
                c_campos = ["id", c_status_field, c_sub_status_field, c_ad_id_field]
                if ad_id_map is None:
                    c_campos += [c_campaign_field, c_adset_field]

                contact_filas = get_leads(
                    crm_config["env_prefix"],
                    desde=desde,
                    hasta=hasta,
                    campos=c_campos,
                    filtros=c_filtros,
                    tam_pagina=500,
                    modulo="Contacts",
                )

                _procesar_filas(
                    contact_filas, c_status_field, c_sub_status_field, c_status_map, c_sub_status_map,
                    c_campaign_field, c_adset_field, c_ad_id_field, ad_id_map,
                    acumulado_campana, acumulado_conjunto, acumulado_ad,
                    excluir_ids=contact_ids_positivos,
                    campaign_name_strip_suffix=c_campaign_name_strip_suffix,
                    campaign_name_replacements=c_campaign_name_replacements,
                )

    def _resumen(acumulado):
        return {
            name: {
                "leads_classified": data["classified"],
                "quality_pct": round(
                    data["weighted"] / data["classified"] * 100, 1
                ),
                # Conteo crudo de leads "Positivo" (oportunidad real), a
                # diferencia de quality_pct que es un promedio ponderado.
                # Se usa para el resumen comercial por campana/conjunto.
                "opportunities": data["opportunities"],
                "category_breakdown": resolve_category_breakdown(data["by_category"]),
            }
            for name, data in acumulado.items()
        }

    return {
        "by_campaign": _resumen(acumulado_campana),
        "by_adset": _resumen(acumulado_conjunto),
        "by_ad": _resumen(acumulado_ad),
    }


def test_connection(env_prefix):
    resp = _get(env_prefix, "V8/current-user", {})
    return resp.get("data", {}).get("attributes", {})


def test_crm_connection(
    url, client_id, client_secret, username, password,
    source_field="lead_source", dias=30, max_registros=1000,
):
    """
    Prueba una conexion con credenciales sueltas (todavia NO guardadas en
    .env) y trae una muestra acotada de valores reales de `source_field`
    (ultimos `dias` dias, tope de `max_registros`), para poblar un
    desplegable al dar de alta el CRM de un cliente nuevo -- sin escanear
    meses de historico como hace get_state_taxonomy. No toca _TOKENS ni el
    resto del cache: es un chequeo de una sola vez, autocontenido.
    """
    base_url = url.rstrip("/")

    response = SESSION.post(
        f"{base_url}/{API_PREFIX}/access_token",
        json={
            "grant_type": "password",
            "client_id": client_id,
            "client_secret": client_secret,
            "username": username,
            "password": password,
        },
        timeout=30,
    )
    response.raise_for_status()
    datos = response.json()

    if "access_token" not in datos:
        raise CRMError(f"El CRM no devolvio token: {datos}")

    token = datos["access_token"]
    desde = (dt.date.today() - dt.timedelta(days=dias)).isoformat()

    params = {
        "fields[Leads]": source_field,
        "filter[date_entered][GT]": desde,
        "page[size]": 200,
        "page[number]": 1,
        "sort": "-date_entered",
    }

    filas = []
    pagina = 1

    while len(filas) < max_registros:
        params["page[number]"] = pagina
        resp = SESSION.get(
            f"{base_url}/{API_PREFIX}/V8/module/Leads",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        filas += [d.get("attributes", {}) for d in data.get("data", [])]

        total = data.get("meta", {}).get("total-pages", pagina)
        if not data.get("data") or pagina >= total:
            break
        pagina += 1

    counts = collections.Counter(
        f.get(source_field) for f in filas if f.get(source_field)
    )

    return {
        "source_field": source_field,
        "sample_size": len(filas),
        "values": [
            {"value": value, "count": count}
            for value, count in counts.most_common()
        ],
    }


def test_crm_states(
    url, client_id, client_secret, username, password,
    status_field="status", sub_status_field="sub_status_c",
    source_field=None, source_value=None, dias=180, max_registros=1500,
):
    """
    Version de get_state_taxonomy con credenciales sueltas (todavia NO
    guardadas en .env), mismo espiritu que test_crm_connection -- sirve
    para poblar la seccion "Estados del CRM" al dar de alta un cliente
    nuevo, o al conectar el CRM de uno existente por primera vez, en
    ambos casos ANTES de que exista un client_id guardado en clients.json
    contra el que llamar get_state_taxonomy (que requiere env_prefix, o
    sea, credenciales ya persistidas). Mismo shape de "status_values"/
    "sub_status_values" que esa, para que el frontend reuse el mismo
    render sin importar de donde vino el dato.
    """
    base_url = url.rstrip("/")

    response = SESSION.post(
        f"{base_url}/{API_PREFIX}/access_token",
        json={
            "grant_type": "password",
            "client_id": client_id,
            "client_secret": client_secret,
            "username": username,
            "password": password,
        },
        timeout=30,
    )
    response.raise_for_status()
    datos = response.json()

    if "access_token" not in datos:
        raise CRMError(f"El CRM no devolvio token: {datos}")

    token = datos["access_token"]
    desde = (dt.date.today() - dt.timedelta(days=dias)).isoformat()

    params = {
        "fields[Leads]": ",".join({status_field, sub_status_field}),
        "filter[date_entered][GT]": desde,
        "page[size]": 200,
        "page[number]": 1,
        "sort": "-date_entered",
    }
    if source_field and source_value:
        params[f"filter[{source_field}][eq]"] = source_value

    filas = []
    pagina = 1

    while len(filas) < max_registros:
        params["page[number]"] = pagina
        resp = SESSION.get(
            f"{base_url}/{API_PREFIX}/V8/module/Leads",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        filas += [d.get("attributes", {}) for d in data.get("data", [])]

        total = data.get("meta", {}).get("total-pages", pagina)
        if not data.get("data") or pagina >= total:
            break
        pagina += 1

    status_counts = collections.Counter(
        f.get(status_field) for f in filas if f.get(status_field)
    )
    sub_status_counts = collections.Counter(
        f.get(sub_status_field) for f in filas if f.get(sub_status_field)
    )

    return {
        "total_leads": len(filas),
        "status_values": [
            {"value": value, "count": count, "category": None}
            for value, count in status_counts.most_common()
        ],
        "sub_status_values": [
            {"value": value, "count": count, "category": None}
            for value, count in sub_status_counts.most_common()
        ],
    }


if __name__ == "__main__":
    info = test_connection("CRM_PROSEGUR_PORTUGAL")
    print(f"Conexion OK. Usuario: {info.get('user_name')} ({info.get('full_name')})")
