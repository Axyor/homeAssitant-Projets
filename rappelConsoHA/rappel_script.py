import datetime
import gzip
import json
import logging
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from logging.handlers import RotatingFileHandler

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
KEYWORDS_FILE = os.path.join(SCRIPT_DIR, "mots_cles.txt")
CACHE_FILE = os.path.join(SCRIPT_DIR, "rappels_vus.json")
DATA_CACHE_FILE = os.path.join(SCRIPT_DIR, "rappel_data_cache.json")
LOG_FILE = os.path.join(SCRIPT_DIR, "rappel.log")

BASE_URL = (
    "https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/"
    "rappelconso-v2-gtin-espaces/exports/json"
)
DAYS_BACK = 30

# Coherent avec command_timeout: 30 dans HA (3 * 7s + 2 * 2s = 25s max)
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT = 7
RETRY_DELAY = 2

# Budget JSON sous la limite de 16 384 octets des attributs Recorder HA
MAX_PAYLOAD_BYTES = 14_500

SELECT_FIELDS = (
    "numero_fiche",
    "date_publication",
    "libelle",
    "marque_produit",
    "modeles_ou_references",
    "informations_complementaires",
    "categorie_produit",
    "sous_categorie_produit",
    "distributeurs",
    "zone_geographique_de_vente",
    "motif_rappel",
    "risques_encourus",
    "description_complementaire_risque",
    "conduites_a_tenir_par_le_consommateur",
    "preconisations_sanitaires",
    "lien_vers_la_fiche_rappel",
    "liens_vers_les_images",
    "lien_vers_la_liste_des_distributeurs",
)

PRODUCT_SEARCH_FIELDS = (
    "libelle",
    "modeles_ou_references",
    "informations_complementaires",
    "sous_categorie_produit",
    "categorie_produit",
    "marque_produit",
)

SURVEILLANCE_SEARCH_FIELDS = PRODUCT_SEARCH_FIELDS + ("distributeurs",)

NATIONAL_ZONE_PATTERNS = (
    re.compile(r"france\s+entiere"),
    re.compile(r"france\s+metropolitaine"),
    re.compile(r"(?<!\w)national(?:e)?(?!\w)"),
    re.compile(r"toute\s+la\s+france"),
    re.compile(r"ensemble\s+du\s+territoire"),
)

GENERIC_DISTRIBUTOR_PATTERNS = (
    re.compile(r"(?<!\w)gms(?!\w)"),
    re.compile(r"grandes?\s+et\s+moyennes?\s+surfaces?"),
    re.compile(r"grande\s+distribution"),
    re.compile(
        r"toutes?\s+(?:les\s+)?enseignes?"
        r"(?!\s+(?:distribuant|commercialisant|vendant)\s+(?:des\s+produits\s+de\s+)?la\s+marque)"
    ),
    re.compile(r"tous?\s+(?:les\s+)?distributeurs?"),
    re.compile(
        r"ensemble\s+(?:de\s+la\s+distribution|des\s+(?:distributeurs?|enseignes?|magasins?))"
    ),
    re.compile(r"tous?\s+(?:les\s+)?(?:magasins?|supermarches?|hypermarches?)"),
)

logger = logging.getLogger("rappelconso")


def setup_logging(verbose=False):
    level = logging.DEBUG if verbose else logging.INFO
    logger.setLevel(level)

    if logger.handlers:
        for h in logger.handlers:
            h.setLevel(level)
        return

    try:
        fh = RotatingFileHandler(LOG_FILE, maxBytes=100_000, backupCount=0, encoding="utf-8")
        fh.setLevel(level)
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(fh)
    except Exception:
        pass

    if verbose:
        ch = logging.StreamHandler()
        ch.setLevel(logging.DEBUG)
        ch.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(ch)


def normalize_text(text):
    """Normalise en minuscules sans accents/ligatures pour la comparaison."""
    if not text:
        return ""
    s = str(text).lower().replace("œ", "oe").replace("æ", "ae")
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    s = re.sub(r"[¤|]+", " ", s)
    return s


def clean_text(text, max_len=None):
    """Nettoie les artefacts API (¤, |, puces, tabulations) et tronque proprement."""
    if not text:
        return None
    s = str(text)
    s = re.sub(r"¤+\s*$", "…", s)
    s = re.sub(r"\s*¤+\s*", ", ", s)
    s = re.sub(r"\s*\|\s*", ", ", s)
    s = s.replace("•", " ").replace("\t", " ").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"(?:,\s*){2,}", ", ", s)
    s = s.strip(" ,")
    if not s:
        return None
    if max_len and len(s) > max_len:
        s = s[: max_len - 1].rstrip(" ,;:-") + "…"
    return s


def extract_first_image(raw_images):
    if not raw_images:
        return None
    for part in str(raw_images).split("|"):
        url = part.strip()
        if url:
            return url
    return None


def compile_keyword_pattern(keyword):
    """Compile un mot-clé avec frontières de mots et tolérance singulier/pluriel."""
    normalized = normalize_text(keyword).strip()
    tokens = [t for t in re.split(r"[\s'\-]+", normalized) if t]
    if not tokens:
        return None

    parts = []
    for tok in tokens:
        if tok.isalpha() and len(tok) >= 3:
            if len(tok) >= 4 and tok.endswith("s") and not tok.endswith(("is", "us", "as", "os", "ss")):
                parts.append(re.escape(tok[:-1]) + r"[sx]?")
            elif tok.endswith(("s", "x")):
                parts.append(re.escape(tok))
            else:
                parts.append(re.escape(tok) + r"[sx]?")
        else:
            parts.append(re.escape(tok))

    return re.compile(r"(?<!\w)" + r"[\s'\-]+".join(parts) + r"(?!\w)")


def load_cache():
    if not os.path.exists(CACHE_FILE):
        return {}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        logger.warning("Corrupted cache, resetting.")
        return {}


def save_cache(cache):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
    except IOError as e:
        logger.error(f"Unable to save cache: {e}")


def load_data_cache():
    if not os.path.exists(DATA_CACHE_FILE):
        return None
    try:
        with open(DATA_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        logger.warning("Corrupted data cache, ignoring.")
        return None


def save_data_cache(output):
    try:
        with open(DATA_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)
    except IOError as e:
        logger.error(f"Unable to save data cache: {e}")


def update_cache(cache, results):
    cutoff = (datetime.date.today() - datetime.timedelta(days=DAYS_BACK * 2)).isoformat()

    old_keys = [k for k, v in cache.items() if v.get("first_seen", "") < cutoff]
    for k in old_keys:
        del cache[k]
        logger.debug(f"Cache cleaned: {k}")

    new_items = []
    for r in results:
        record_id = r.get("numero_fiche", "")
        if record_id and record_id not in cache:
            cache[record_id] = {
                "first_seen": datetime.date.today().isoformat(),
                "titre": r.get("titre", ""),
            }
            new_items.append(r)
            logger.info(f"New recall: [{record_id}] {r.get('titre', '?')}")

    return new_items


def get_config(filepath):
    """Parse le fichier mots-clés avec sections [distributeurs], [produits], [surveillance], [zones]."""
    config = {"distributeurs": [], "produits": [], "surveillance": [], "zones": []}

    if not os.path.exists(filepath):
        logger.error(f"Keywords file not found: {filepath}")
        return config

    current_section = "produits"

    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section_name = stripped[1:-1].strip().lower()
                if section_name in config:
                    current_section = section_name
                else:
                    logger.warning(f"Unknown section: {stripped}")
                continue
            config[current_section].append(stripped)

    logger.info(
        f"Config loaded — distributeurs: {config['distributeurs']}, "
        f"produits: {config['produits']}, surveillance: {config['surveillance']}, "
        f"zones: {config['zones']}"
    )
    return config


def build_export_url(days_back=DAYS_BACK):
    cutoff_date = (datetime.date.today() - datetime.timedelta(days=days_back)).isoformat()
    params = {
        "where": f"date_publication >= date'{cutoff_date}'",
        "select": ",".join(SELECT_FIELDS),
        "order_by": "date_publication DESC",
    }
    return f"{BASE_URL}?{urllib.parse.urlencode(params)}"


def matches_zone(zone_raw, zone_patterns):
    """Vérifie la zone géographique (France entière et zone absente toujours acceptées)."""
    if not zone_patterns:
        return True
    normalized = normalize_text(zone_raw).strip()
    if not normalized:
        return True
    if any(p.search(normalized) for p in NATIONAL_ZONE_PATTERNS):
        return True
    return any(p.search(normalized) for p in zone_patterns)


def match_distributor(record, dist_patterns):
    """Retourne 'distributeur', 'generique', 'produit' (si aucun filtre) ou None."""
    if not dist_patterns:
        return "produit"

    raw_dist = record.get("distributeurs") or ""
    norm_dist = normalize_text(raw_dist).strip()

    if norm_dist and any(p.search(norm_dist) for p in dist_patterns):
        return "distributeur"

    if norm_dist and any(p.search(norm_dist) for p in GENERIC_DISTRIBUTOR_PATTERNS):
        return "generique"

    return None


def _compile_list(items):
    patterns = []
    for item in items:
        pat = compile_keyword_pattern(item)
        if pat is not None:
            patterns.append(pat)
    return patterns


def _dedup_signature(record):
    """Empreinte métier pour dédupliquer les doubles publications RappelConso le même jour."""
    libelle = normalize_text(record.get("libelle")).strip()
    date_day = (record.get("date_publication") or "")[:10]
    if not libelle or not date_day:
        return None
    marque = normalize_text(record.get("marque_produit")).strip()
    motif = normalize_text(record.get("motif_rappel")).strip()
    return (marque, libelle, motif, date_day)


def filter_records(records, config):
    """Filtre localement les rappels selon zones, surveillance, produits et distributeurs."""
    prod_patterns = _compile_list(config.get("produits", []))
    surv_patterns = _compile_list(config.get("surveillance", []))
    dist_patterns = _compile_list(config.get("distributeurs", []))
    zone_patterns = _compile_list(config.get("zones", []))

    sorted_records = sorted(
        records,
        key=lambda r: r.get("date_publication") or "",
        reverse=True,
    )

    seen_records = set()
    seen_signatures = set()
    matched = []

    for r in sorted_records:
        if not isinstance(r, dict):
            continue
        record_id = r.get("numero_fiche") or ""
        if record_id and record_id in seen_records:
            continue

        if not matches_zone(r.get("zone_geographique_de_vente"), zone_patterns):
            continue

        match_type = None

        if surv_patterns:
            surv_blob = " ".join(normalize_text(r.get(f)) for f in SURVEILLANCE_SEARCH_FIELDS)
            if any(p.search(surv_blob) for p in surv_patterns):
                match_type = "surveillance"

        if match_type is None and prod_patterns:
            prod_blob = " ".join(normalize_text(r.get(f)) for f in PRODUCT_SEARCH_FIELDS)
            if any(p.search(prod_blob) for p in prod_patterns):
                match_type = match_distributor(r, dist_patterns)

        if match_type is None:
            continue

        sig = _dedup_signature(r)
        if sig and sig in seen_signatures:
            logger.debug(f"Duplicate recall skipped: [{record_id}] {r.get('libelle', '?')}")
            continue

        if record_id:
            seen_records.add(record_id)
        if sig:
            seen_signatures.add(sig)
        matched.append(format_recall(r, match_type))

    return matched


def format_recall(r, match_type):
    return {
        "titre": clean_text(r.get("libelle"), max_len=160),
        "marque": clean_text(r.get("marque_produit"), max_len=80),
        "motif": clean_text(r.get("motif_rappel"), max_len=160),
        "date": r.get("date_publication"),
        "url": r.get("lien_vers_la_fiche_rappel"),
        "image_url": extract_first_image(r.get("liens_vers_les_images")),
        "risques": clean_text(r.get("risques_encourus"), max_len=140),
        "description_risque": clean_text(r.get("description_complementaire_risque"), max_len=160),
        "categorie": clean_text(r.get("categorie_produit"), max_len=80),
        "sous_categorie": clean_text(r.get("sous_categorie_produit"), max_len=80),
        "distributeurs": clean_text(r.get("distributeurs"), max_len=150),
        "zone": clean_text(r.get("zone_geographique_de_vente"), max_len=100),
        "conduite": clean_text(r.get("conduites_a_tenir_par_le_consommateur"), max_len=160),
        "numero_fiche": r.get("numero_fiche"),
        "preconisations": clean_text(r.get("preconisations_sanitaires"), max_len=160),
        "match_type": match_type,
        "distributeur_generique": match_type == "generique",
        "lien_distributeurs": r.get("lien_vers_la_liste_des_distributeurs") or None,
    }


def _payload_size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def enforce_payload_budget(output, max_bytes=MAX_PAYLOAD_BYTES):
    """Garantit que le JSON final reste sous la limite de 16 Ko de Home Assistant."""
    if _payload_size(output) <= max_bytes:
        return output

    logger.warning(
        f"Payload size ({_payload_size(output)} bytes) exceeds {max_bytes} bytes, compacting..."
    )

    # Passe 1 : retirer les champs secondaires peu affichés
    for item in output.get("data", []):
        for key in ("preconisations", "description_risque", "categorie", "sous_categorie"):
            item.pop(key, None)
    if _payload_size(output) <= max_bytes:
        return output

    # Passe 2 : raccourcir les champs texte restants
    for item in output.get("data", []):
        item.pop("risques", None)
        for key in ("distributeurs", "conduite", "motif", "zone"):
            if item.get(key):
                item[key] = clean_text(item[key], max_len=80)
    if _payload_size(output) <= max_bytes:
        return output

    # Passe 3 : limiter le nombre d'éléments dans data (les plus récents conservés)
    data = output.get("data", [])
    while data and _payload_size(output) > max_bytes:
        data.pop()
        output["truncated"] = True

    nouveaux = output.get("nouveaux", [])
    while nouveaux and _payload_size(output) > max_bytes:
        nouveaux.pop()
        output["truncated"] = True

    logger.warning(f"Payload truncated to {len(data)} item(s) ({_payload_size(output)} bytes)")
    return output


def _read_json_response(response):
    raw_bytes = response.read()
    headers = getattr(response, "headers", None)
    is_gzip = (headers is not None and headers.get("Content-Encoding") == "gzip") or (
        len(raw_bytes) >= 2 and raw_bytes[:2] == b"\x1f\x8b"
    )
    if is_gzip:
        raw_bytes = gzip.decompress(raw_bytes)
    return json.loads(raw_bytes.decode("utf-8"))


def fetch_recalls(dry_run=False):
    config = get_config(KEYWORDS_FILE)
    all_keywords = config["produits"] + config["surveillance"]
    if not all_keywords:
        return {
            "error": "No keywords defined",
            "count": 0,
            "new_count": 0,
            "data": [],
            "nouveaux": [],
            "stale": False,
        }

    url = build_export_url(DAYS_BACK)
    logger.debug(f"API call: {url}")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "HomeAssistant-RappelConso-Integration/3.0",
            "Accept-Encoding": "gzip",
        },
    )

    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
                raw_data = _read_json_response(response)

            if isinstance(raw_data, dict):
                records = raw_data.get("results", [])
            elif isinstance(raw_data, list):
                records = raw_data
            else:
                raise json.JSONDecodeError("Expected JSON list or object", str(raw_data), 0)

            logger.info(f"API OK: {len(records)} recall(s) fetched over last {DAYS_BACK}d")

            data = filter_records(records, config)
            logger.info(f"{len(records)} fetched -> {len(data)} matched after local filtering")

            cache = load_cache()
            new_items = update_cache(cache, data)
            if not dry_run:
                save_cache(cache)

            if new_items:
                logger.info(f"{len(new_items)} new recall(s) detected")

            output = {
                "count": len(data),
                "new_count": len(new_items),
                "stale": False,
                "last_update": datetime.datetime.now().isoformat(),
                "keywords_used": config["produits"],
                "distributeurs_used": config["distributeurs"],
                "surveillance_used": config["surveillance"],
                "zones_used": config["zones"],
                "data": data,
                "nouveaux": [
                    {
                        "titre": r.get("titre"),
                        "marque": r.get("marque"),
                        "numero_fiche": r.get("numero_fiche"),
                        "match_type": r.get("match_type"),
                        "distributeur_generique": r.get("distributeur_generique"),
                    }
                    for r in new_items
                ],
            }
            output = enforce_payload_budget(output)

            if not dry_run:
                save_data_cache(output)
            return output

        except urllib.error.HTTPError as e:
            if e.code < 500:
                msg = f"HTTP {e.code}: {e.reason}"
                logger.error(f"API error (not retrying): {msg}")
                return {
                    "error": msg,
                    "count": 0,
                    "new_count": 0,
                    "data": [],
                    "nouveaux": [],
                    "stale": False,
                }
            last_error = f"HTTP {e.code}: {e.reason}"
            logger.warning(f"Attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", str(e))
            last_error = f"Connection failed: {reason}"
            logger.warning(f"Attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except (json.JSONDecodeError, gzip.BadGzipFile, UnicodeDecodeError):
            last_error = "Invalid API response (not valid JSON)"
            logger.warning(f"Attempt {attempt + 1}/{MAX_ATTEMPTS} failed: {last_error}")
        except Exception as e:
            last_error = f"Unexpected error: {str(e)}"
            logger.error(last_error)
            break

        if attempt < MAX_ATTEMPTS - 1:
            logger.info(f"Retrying in {RETRY_DELAY}s...")
            time.sleep(RETRY_DELAY)

    cached_output = load_data_cache()
    if cached_output:
        logger.warning(f"All attempts failed, returning stale data. Last error: {last_error}")
        stale_output = dict(cached_output)
        stale_output["stale"] = True
        stale_output["stale_since"] = (
            cached_output.get("stale_since") or datetime.datetime.now().isoformat()
        )
        stale_output["new_count"] = 0
        stale_output["nouveaux"] = []
        return enforce_payload_budget(stale_output)

    logger.error(f"All attempts failed, no data cache available. Last error: {last_error}")
    return {
        "error": last_error,
        "count": 0,
        "new_count": 0,
        "data": [],
        "nouveaux": [],
        "stale": False,
    }


if __name__ == "__main__":
    verbose = "--verbose" in sys.argv
    dry_run = "--dry-run" in sys.argv
    setup_logging(verbose=verbose)

    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        KEYWORDS_FILE = args[0]

    result = fetch_recalls(dry_run=dry_run)
    print(json.dumps(result, indent=2, ensure_ascii=False))
