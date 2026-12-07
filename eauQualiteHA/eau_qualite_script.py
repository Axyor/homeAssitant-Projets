import argparse
import datetime
import gzip
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler

BASE_URL = "https://hubeau.eaufrance.fr/api/v1/qualite_eau_potable/resultats_dis"
COMMUNES_UDI_URL = "https://hubeau.eaufrance.fr/api/v1/qualite_eau_potable/communes_udi"
USER_AGENT = "HomeAssistant-EauQualite-Integration/2.0"

SCHEMA_VERSION = 2

# Cohérent avec command_timeout: 30 dans HA (budget global <= 25 s)
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT = 7
RETRY_DELAY = 2
TOTAL_BUDGET_SECONDS = 25

# Taille de page pour un prélèvement complet (P2/RP jusqu'à ~450 paramètres, max Hub'Eau = 20 000)
SAMPLE_PAGE_SIZE = 2000
MAX_SAMPLE_PAGES = 3
LATEST_LOOKBACK_DAYS = 540

# Budget JSON sous la limite de 16 384 octets des attributs Recorder HA
MAX_PAYLOAD_BYTES = 14_500

LATEST_FIELDS = "code_prelevement,date_prelevement"
SAMPLE_FIELDS = ",".join(
    (
        "code_prelevement",
        "date_prelevement",
        "code_commune",
        "nom_commune",
        "code_reseau",
        "nom_reseau",
        "nom_uge",
        "nom_distributeur",
        "conclusion_conformite_prelevement",
        "conformite_limites_bact_prelevement",
        "conformite_limites_pc_prelevement",
        "conformite_references_bact_prelevement",
        "conformite_references_pc_prelevement",
        "code_parametre",
        "libelle_parametre",
        "resultat_alphanumerique",
        "resultat_numerique",
        "libelle_unite",
        "reference_qualite_parametre",
        "limite_qualite_parametre",
    )
)

# Codes SANDRE officiels des paramètres clés (SISE-Eaux + SANDRE)
SANDRE_PH_CODES = {"1302"}
SANDRE_NITRATES_CODES = {"1340"}
SANDRE_HARDNESS_CODES = {"7972", "1345"}

CORE_PARAM_KEYWORDS = (
    "bact",
    "coliforme",
    "entérocoque",
    "enterocoque",
    "escherichia",
    "clostridium",
    "spore",
    "chlore",
    "aspect",
    "couleur",
    "coloration",
    "odeur",
    "saveur",
    "turbidit",
    "température",
    "temperature",
    "titre",
    "conductivit",
    "carbonate",
    "chlorure",
    "sulfate",
    "calcium",
    "magnésium",
    "sodium",
    "potassium",
    "nitrate",
    "nitrite",
    "ammonium",
    "fer ",
    "fer total",
    "aluminium",
    "plomb",
    "cuivre",
    "carbone organique",
    "pfas",
)

_PLAIN_NUMBER_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")

logger = logging.getLogger("eau_qualite")


def setup_logging(verbose=False):
    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)

    if logger.handlers:
        for handler in logger.handlers:
            handler.setLevel(level)
        return

    script_dir = os.path.dirname(os.path.abspath(__file__))
    log_file = os.path.join(script_dir, "eau_qualite.log")
    try:
        file_handler = RotatingFileHandler(
            log_file, maxBytes=1_048_576, backupCount=1, encoding="utf-8"
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        logger.addHandler(file_handler)
    except OSError:
        pass

    if verbose:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(logging.DEBUG)
        stream_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(stream_handler)


def _read_json_response(response):
    raw_bytes = response.read()
    headers = getattr(response, "headers", None)
    is_gzip = (headers is not None and headers.get("Content-Encoding") == "gzip") or (
        len(raw_bytes) >= 2 and raw_bytes[:2] == b"\x1f\x8b"
    )
    if is_gzip:
        raw_bytes = gzip.decompress(raw_bytes)
    return json.loads(raw_bytes.decode("utf-8"))


def _fetch_json_with_retry(url, deadline=None, label="API"):
    """Effectue une requête GET JSON avec retry borné et gestion explicite de TimeoutError."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "gzip",
        },
    )

    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        timeout = REQUEST_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                last_error = last_error or "Global timeout budget exhausted"
                logger.warning(f"{label}: global timeout budget reached before attempt {attempt + 1}")
                break
            timeout = min(REQUEST_TIMEOUT, remaining)

        try:
            logger.debug(f"{label} GET (attempt {attempt + 1}/{MAX_ATTEMPTS}, timeout={timeout:.1f}s): {url}")
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return _read_json_response(response), None, False
        except urllib.error.HTTPError as e:
            last_error = f"HTTP {e.code}: {e.reason}"
            if 400 <= e.code < 500 and e.code != 429:
                logger.error(f"{label} HTTP {e.code} error (not retrying): {e.reason}")
                return None, last_error, True
            logger.warning(f"{label} attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", str(e))
            last_error = f"{type(e).__name__}: {reason}"
            logger.warning(f"{label} attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except (json.JSONDecodeError, gzip.BadGzipFile, UnicodeDecodeError) as e:
            last_error = f"Invalid API response: {e}"
            logger.warning(f"{label} attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except Exception as e:
            last_error = str(e)
            logger.error(f"{label} unexpected error on attempt {attempt + 1}/{MAX_ATTEMPTS}", exc_info=True)
            break

        if attempt < MAX_ATTEMPTS - 1:
            delay = RETRY_DELAY
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 1.5:
                    logger.warning(f"{label}: insufficient budget remaining ({remaining:.1f}s), stopping retries")
                    break
                delay = min(RETRY_DELAY, max(0.0, remaining - 1.5))
            if delay > 0:
                logger.info(f"Retrying in {delay:.1f}s...")
                time.sleep(delay)

    return None, last_error or "Unknown error", False


def _parse_numeric_value(val_num, val_alpha):
    """Extrait une valeur numérique propre (None si résultat censuré '<seuil' ou qualitatif)."""
    if val_alpha is not None:
        alpha_str = str(val_alpha).strip()
        if alpha_str.startswith(("<", ">")):
            return None
        if _PLAIN_NUMBER_RE.match(alpha_str):
            return float(alpha_str.replace(",", "."))
    if isinstance(val_num, (int, float)) and not isinstance(val_num, bool):
        return float(val_num)
    return None


def _determine_compliance(info, conclusion):
    """Évalue la conformité réglementaire en combinant indicateurs structurés et conclusion."""
    bact = info.get("conformite_limites_bact_prelevement")
    pc = info.get("conformite_limites_pc_prelevement")
    bact_str = str(bact).strip().upper() if bact is not None else "N/A"
    pc_str = str(pc).strip().upper() if pc is not None else "N/A"

    bact_ref = info.get("conformite_references_bact_prelevement")
    pc_ref = info.get("conformite_references_pc_prelevement")
    bact_ref_str = str(bact_ref).strip().upper() if bact_ref is not None else "N/A"
    pc_ref_str = str(pc_ref).strip().upper() if pc_ref is not None else "N/A"

    conclusion_lower = conclusion.lower()
    has_negative_text = (
        "non conforme" in conclusion_lower
        or "ne satisfait pas" in conclusion_lower
        or "restriction" in conclusion_lower
    )

    if bact_str in ("N", "D") or pc_str in ("N", "D") or has_negative_text:
        is_compliant = False
    elif bact_str == "C" or pc_str == "C" or "conforme" in conclusion_lower:
        is_compliant = True
    else:
        is_compliant = False

    if bact_ref_str == "N" or pc_ref_str == "N":
        ref_compliant = False
    elif bact_ref_str in ("C", "S") or pc_ref_str in ("C", "S"):
        ref_compliant = True
    else:
        ref_compliant = None

    return {
        "compliant": is_compliant,
        "bact_compliance": bact_str,
        "pc_compliance": pc_str,
        "bact_ref_compliance": bact_ref_str,
        "pc_ref_compliance": pc_ref_str,
        "reference_compliant": ref_compliant,
    }


def _match_key_metric(code_param, name_lower):
    """Identifie les 3 indicateurs clés via code SANDRE prioritaire, sinon libellé exact."""
    code = str(code_param).strip() if code_param is not None else ""
    if code in SANDRE_HARDNESS_CODES:
        return "hardness"
    if code in SANDRE_NITRATES_CODES:
        return "nitrates"
    if code in SANDRE_PH_CODES:
        return "ph"

    if "titre hydrotimétrique" in name_lower:
        return "hardness"
    if name_lower in ("nitrates (en no3)", "nitrates"):
        return "nitrates"
    if name_lower == "ph" or "potentiel en hydrogène" in name_lower:
        return "ph"
    return None


def _is_core_parameter(param):
    name_lower = param.get("name", "").lower()
    if name_lower == "ph":
        return True
    code = str(param.get("code", "")).strip()
    if code in SANDRE_PH_CODES or code in SANDRE_NITRATES_CODES or code in SANDRE_HARDNESS_CODES:
        return True
    return any(kw in name_lower for kw in CORE_PARAM_KEYWORDS)


def _flatten_field(val):
    """Normalise un champ Hub'Eau pouvant être retourné sous forme de liste (ex. code_reseau, nom_reseau)."""
    if val is None:
        return None
    if isinstance(val, list):
        items = [str(v).strip() for v in val if v is not None and str(v).strip()]
        return ", ".join(items) if items else None
    text = str(val).strip()
    return text or None


def _is_quantified(param):
    val = str(param.get("value", "")).strip()
    if not val or val == "N/A" or val.startswith("<"):
        return False
    if _PLAIN_NUMBER_RE.match(val):
        return float(val.replace(",", ".")) > 0.0
    return True


def _payload_size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def enforce_payload_budget(output, max_bytes=MAX_PAYLOAD_BYTES):
    """Garantit que le JSON final reste sous la limite de 16 Ko du Recorder Home Assistant."""
    output.setdefault("truncated", False)
    params = output.get("parameters", [])
    output.setdefault("total_parameters", len(params))

    if _payload_size(output) <= max_bytes:
        return output

    logger.warning(
        f"Payload size ({_payload_size(output)} bytes) exceeds {max_bytes} bytes, compacting..."
    )

    # Passe 1 : retirer le code SANDRE interne et les valeurs par défaut verbeuses
    for p in params:
        p.pop("code", None)
        if p.get("unit") == "SANS OBJET":
            p["unit"] = ""
        if p.get("reference") == "N/A":
            p["reference"] = ""

    if _payload_size(output) <= max_bytes:
        return output

    # Passe 2 : prioriser les paramètres essentiels et quantifiés (ex. pesticides/PFAS détectés)
    # avant les paramètres sous seuil de quantification (<seuil)
    core_items = []
    quantified_other = []
    below_threshold_other = []
    for p in params:
        if _is_core_parameter(p):
            core_items.append(p)
        elif _is_quantified(p):
            quantified_other.append(p)
        else:
            below_threshold_other.append(p)

    prioritized = core_items + quantified_other + below_threshold_other
    kept = []
    output["parameters"] = kept

    for p in prioritized:
        kept.append(p)
        if _payload_size(output) > max_bytes:
            kept.pop()
            output["truncated"] = True
            break

    kept.sort(key=lambda x: x.get("name", ""))
    omitted = output["total_parameters"] - len(kept)
    if omitted > 0:
        output["truncated"] = True
        logger.warning(
            f"Payload truncated to {len(kept)}/{output['total_parameters']} parameters "
            f"({_payload_size(output)} bytes)"
        )
    return output


def _load_cache(cache_file):
    try:
        if os.path.exists(cache_file):
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                logger.info(f"Loaded cache from {os.path.basename(cache_file)}")
                return data
    except Exception as e:
        logger.warning(f"Failed to read cache: {e}")
    return None


def _save_cache_atomic(cache_file, data):
    tmp_file = f"{cache_file}.tmp"
    try:
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, cache_file)
    except OSError as e:
        logger.error(f"Failed to save cache file: {e}")
        try:
            if os.path.exists(tmp_file):
                os.remove(tmp_file)
        except OSError:
            pass


def _error_payload(message, conclusion="Error"):
    return {
        "compliant": False,
        "stale": False,
        "error": message,
        "conclusion": conclusion,
        "commune_name": "Unknown",
        "hardness": "N/A",
        "hardness_value": None,
        "nitrates": "N/A",
        "nitrates_value": None,
        "ph": "N/A",
        "ph_value": None,
        "parameters": [],
        "total_parameters": 0,
        "truncated": False,
        "schema_version": SCHEMA_VERSION,
    }


def _apply_partial_sample_fallback(result_data, cached_data):
    """Conserve la dernière mesure connue (et sa date) si le prélèvement courant est partiel."""
    if not cached_data or cached_data.get("schema_version") != SCHEMA_VERSION:
        return

    for key in ("hardness", "nitrates", "ph"):
        val_key = f"{key}_value"
        date_key = f"{key}_date"
        if result_data.get(key) == "N/A" and cached_data.get(key) not in (None, "", "N/A"):
            result_data[key] = cached_data[key]
            result_data[val_key] = cached_data.get(val_key)
            result_data[date_key] = cached_data.get(date_key) or cached_data.get("sampling_date")
            logger.info(
                f"Partial sample: preserved previous {key}={result_data[key]} "
                f"(from {result_data[date_key]})"
            )


def _fetch_latest_sample_meta(commune_code, reseau_code, deadline):
    """Récupère l'identifiant du dernier prélèvement (d'abord sur 18 mois, puis sans borne si vide)."""
    date_min = (datetime.date.today() - datetime.timedelta(days=LATEST_LOOKBACK_DAYS)).isoformat()
    base_query = {
        "code_commune": commune_code,
        "size": 1,
        "sort": "desc",
        "fields": LATEST_FIELDS,
    }
    if reseau_code:
        base_query["code_reseau"] = reseau_code

    query_recent = dict(base_query)
    query_recent["date_min_prelevement"] = date_min
    url_recent = f"{BASE_URL}?{urllib.parse.urlencode(query_recent)}"

    raw_data, err, client_err = _fetch_json_with_retry(url_recent, deadline=deadline, label="latest_sample")
    if err is not None:
        return None, err, client_err

    results = raw_data.get("data", []) if isinstance(raw_data, dict) else []
    if results:
        return results, None, False

    # Fallback sans date_min pour les communes très rarement prélevées
    logger.info("No sample found in lookback window, retrying without date_min_prelevement...")
    url_all_time = f"{BASE_URL}?{urllib.parse.urlencode(base_query)}"
    raw_data, err, client_err = _fetch_json_with_retry(url_all_time, deadline=deadline, label="latest_sample_all")
    if err is not None:
        return None, err, client_err

    results = raw_data.get("data", []) if isinstance(raw_data, dict) else []
    return results, None, False


def _fetch_sample_parameters(commune_code, reseau_code, sample_code, deadline):
    """Récupère l'ensemble des paramètres d'un prélèvement (avec suivi de pagination si besoin)."""
    query = {
        "code_commune": commune_code,
        "code_prelevement": sample_code,
        "size": SAMPLE_PAGE_SIZE,
        "fields": SAMPLE_FIELDS,
    }
    if reseau_code:
        query["code_reseau"] = reseau_code

    next_url = f"{BASE_URL}?{urllib.parse.urlencode(query)}"
    all_tests = []

    for page_idx in range(MAX_SAMPLE_PAGES):
        raw_data, err, client_err = _fetch_json_with_retry(
            next_url, deadline=deadline, label=f"sample_params_p{page_idx + 1}"
        )
        if err is not None:
            return None, err, client_err

        page_data = raw_data.get("data", []) if isinstance(raw_data, dict) else []
        all_tests.extend(page_data)

        next_url = raw_data.get("next") if isinstance(raw_data, dict) else None
        if not next_url or not page_data:
            break
        logger.info(f"Sample {sample_code} spans multiple pages, fetching page {page_idx + 2}...")

    return all_tests, None, False


def list_networks(commune_code):
    """Interroge /communes_udi pour lister les réseaux (UDI) desservant une commune."""
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    query = urllib.parse.urlencode({"code_commune": commune_code, "size": 500, "sort": "desc"})
    url = f"{COMMUNES_UDI_URL}?{query}"

    raw_data, err, _ = _fetch_json_with_retry(url, deadline=deadline, label="communes_udi")
    if err is not None:
        return {"commune": commune_code, "error": err, "networks": []}

    rows = raw_data.get("data", []) if isinstance(raw_data, dict) else []
    by_code = {}
    for row in rows:
        code = row.get("code_reseau")
        if not code:
            continue
        annee = row.get("annee")
        existing = by_code.get(code)
        if existing is None or str(annee or "") > str(existing.get("annee") or ""):
            by_code[code] = {
                "code_reseau": code,
                "nom_reseau": row.get("nom_reseau"),
                "nom_quartier": row.get("nom_quartier"),
                "nom_commune": row.get("nom_commune"),
                "annee": annee,
            }

    networks = sorted(by_code.values(), key=lambda x: (str(x.get("annee") or ""), x["code_reseau"]), reverse=True)
    return {"commune": commune_code, "count": len(networks), "networks": networks}


def _stale_fallback(cached_data, cache_file, last_error, dry_run=False):
    now_iso = datetime.datetime.now().isoformat()
    stale_since = cached_data.get("stale_since") or now_iso
    logger.warning(f"All attempts failed, returning stale cache (since {stale_since}). Last error: {last_error}")

    stale_result = dict(cached_data)
    stale_result["stale"] = True
    stale_result["stale_since"] = stale_since
    stale_result.pop("error", None)

    if not dry_run and not cached_data.get("stale_since"):
        # Persiste stale_since dès le premier échec afin de ne pas l'écraser aux exécutions suivantes
        updated_cache = dict(cached_data)
        updated_cache["stale_since"] = stale_since
        _save_cache_atomic(cache_file, updated_cache)

    return enforce_payload_budget(stale_result)


def fetch_water_quality(commune_code, reseau_code=None, dry_run=False):
    target_desc = f"commune {commune_code}" + (f" (réseau {reseau_code})" if reseau_code else "")
    logger.info(f"Starting water quality fetch for {target_desc}")

    script_dir = os.path.dirname(os.path.abspath(__file__))
    cache_suffix = f"{commune_code}_{reseau_code}" if reseau_code else str(commune_code)
    cache_file = os.path.join(script_dir, f"eau_qualite_{cache_suffix}_cache.json")
    cached_data = _load_cache(cache_file)

    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS

    results_latest, err, client_err = _fetch_latest_sample_meta(commune_code, reseau_code, deadline)
    if err is not None:
        if not client_err and cached_data:
            return _stale_fallback(cached_data, cache_file, err, dry_run=dry_run)
        logger.error(f"Latest sample fetch failed ({'client error' if client_err else 'no cache'}): {err}")
        return _error_payload(err)

    if not results_latest:
        logger.warning(f"No data found for {target_desc}.")
        return _error_payload("No data found for this municipality.", conclusion="No data")

    latest_code = results_latest[0].get("code_prelevement")
    latest_date_str = results_latest[0].get("date_prelevement")

    if latest_code is None:
        logger.error("Missing sample code in the returned data.")
        return _error_payload("Missing sample code in data.")

    logger.info(f"Found latest sample ID: {latest_code} (date: {latest_date_str})")

    if (
        cached_data
        and cached_data.get("sample_code") == latest_code
        and cached_data.get("schema_version") == SCHEMA_VERSION
    ):
        logger.info(f"Data for sample ID {latest_code} is already cached. Skipping second API call.")
        fresh_cached = dict(cached_data)
        fresh_cached["stale"] = False
        fresh_cached.pop("stale_since", None)
        fresh_cached.pop("error", None)
        fresh_cached["last_check"] = datetime.datetime.now().isoformat()
        if not dry_run:
            _save_cache_atomic(cache_file, fresh_cached)
        return enforce_payload_budget(fresh_cached)

    logger.info(f"Fetching all parameters for sample ID {latest_code}...")
    latest_tests, err, client_err = _fetch_sample_parameters(
        commune_code, reseau_code, latest_code, deadline
    )
    if err is not None:
        if not client_err and cached_data:
            return _stale_fallback(cached_data, cache_file, err, dry_run=dry_run)
        logger.error(f"Sample parameters fetch failed: {err}")
        return _error_payload(err)

    if not latest_tests:
        logger.error("No test parameters returned for the found sample ID.")
        return _error_payload("Analysis parameters problem.")

    info = latest_tests[0]
    latest_date = info.get("date_prelevement")
    latest_date = str(latest_date) if latest_date is not None else "Unknown date"

    commune_name = info.get("nom_commune")
    commune_name = str(commune_name) if commune_name is not None else "Unknown"

    conclusion = info.get("conclusion_conformite_prelevement")
    conclusion = str(conclusion) if conclusion is not None else "No conclusion transmitted."

    parameters = []
    metrics = {
        "hardness": "N/A",
        "hardness_value": None,
        "hardness_date": None,
        "nitrates": "N/A",
        "nitrates_value": None,
        "nitrates_date": None,
        "ph": "N/A",
        "ph_value": None,
        "ph_date": None,
    }

    for test in latest_tests:
        name = test.get("libelle_parametre")
        name = str(name) if name is not None else "Unknown"

        val_alpha = test.get("resultat_alphanumerique")
        val_num = test.get("resultat_numerique")
        val_raw = val_alpha if val_alpha is not None else val_num
        val = str(val_raw).strip() if val_raw is not None else "N/A"

        unit_raw = test.get("libelle_unite")
        unit = str(unit_raw).strip() if unit_raw is not None else ""

        ref_qual = test.get("reference_qualite_parametre")
        lim_qual = test.get("limite_qualite_parametre")
        ref = (
            str(ref_qual).strip()
            if ref_qual is not None
            else (str(lim_qual).strip() if lim_qual is not None else "N/A")
        )

        code_param = test.get("code_parametre")
        param_entry = {"name": name, "value": val, "unit": unit, "reference": ref}
        if code_param is not None:
            param_entry["code"] = str(code_param).strip()
        parameters.append(param_entry)

        metric_key = _match_key_metric(code_param, name.lower())
        if metric_key is not None:
            metric_str = f"{val} {unit}".strip() if val != "N/A" else "N/A"
            metrics[metric_key] = metric_str
            metrics[f"{metric_key}_value"] = _parse_numeric_value(val_num, val_alpha)
            metrics[f"{metric_key}_date"] = latest_date

    parameters.sort(key=lambda x: x["name"])

    compliance_info = _determine_compliance(info, conclusion)

    network_code = _flatten_field(info.get("code_reseau"))
    network_name = _flatten_field(info.get("nom_reseau"))
    network = _flatten_field(info.get("nom_uge")) or network_name or _flatten_field(info.get("nom_distributeur"))
    network = network if network is not None else "Unknown"

    now_iso = datetime.datetime.now().isoformat()
    result_data = {
        "schema_version": SCHEMA_VERSION,
        "compliant": compliance_info["compliant"],
        "reference_compliant": compliance_info["reference_compliant"],
        "stale": False,
        "sampling_date": latest_date,
        "sample_code": latest_code,
        "commune_name": commune_name,
        "conclusion": conclusion,
        "network": network,
        "network_code": network_code,
        "network_name": network_name,
        "bact_compliance": compliance_info["bact_compliance"],
        "pc_compliance": compliance_info["pc_compliance"],
        "bact_ref_compliance": compliance_info["bact_ref_compliance"],
        "pc_ref_compliance": compliance_info["pc_ref_compliance"],
        "hardness": metrics["hardness"],
        "hardness_value": metrics["hardness_value"],
        "hardness_date": metrics["hardness_date"],
        "nitrates": metrics["nitrates"],
        "nitrates_value": metrics["nitrates_value"],
        "nitrates_date": metrics["nitrates_date"],
        "ph": metrics["ph"],
        "ph_value": metrics["ph_value"],
        "ph_date": metrics["ph_date"],
        "parameters": parameters,
        "total_parameters": len(parameters),
        "truncated": False,
        "last_update": now_iso,
        "last_check": now_iso,
    }

    _apply_partial_sample_fallback(result_data, cached_data)
    result_data = enforce_payload_budget(result_data)

    logger.info(
        f"Successfully fetched {result_data['total_parameters']} parameters "
        f"({len(result_data['parameters'])} kept) for {commune_name}. "
        f"Compliant: {result_data['compliant']}"
    )

    if not dry_run:
        _save_cache_atomic(cache_file, result_data)
        logger.info(f"Saved new data to cache for sample ID {latest_code}")

    return result_data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Retrieves drinking water quality via Hub'Eau.")
    parser.add_argument("--commune", required=True, help="INSEE code of the municipality (e.g., 59328)")
    parser.add_argument(
        "--reseau",
        required=False,
        default=None,
        help="Optional SISE-Eaux network code (e.g., 059004195)",
    )
    parser.add_argument(
        "--list-reseaux",
        action="store_true",
        help="List available SISE-Eaux distribution networks (UDI) for the municipality and exit",
    )
    parser.add_argument("--dry-run", action="store_true", help="Do not write cache file")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose debug logging on stderr")
    args = parser.parse_args()

    setup_logging(verbose=args.verbose)

    if args.list_reseaux:
        result = list_networks(args.commune)
    else:
        result = fetch_water_quality(args.commune, args.reseau, dry_run=args.dry_run)

    print(json.dumps(result, ensure_ascii=False, indent=2))
