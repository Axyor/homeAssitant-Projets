import gzip
import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "rappelConsoHA"))
import rappel_script as script

SAMPLE_CONFIG = {
    "distributeurs": ["lidl", "auchan"],
    "zones": ["nord", "59", "hauts-de-france"],
    "produits": ["fromage", "crème fraiche", "lardons", "oeuf"],
    "surveillance": ["lait infantile", "compote", "envia"],
}

SAMPLE_DATA_CACHE = {
    "count": 1,
    "new_count": 0,
    "stale": False,
    "last_update": "2026-12-01T10:00:00",
    "keywords_used": ["fromage", "oeuf"],
    "distributeurs_used": ["lidl", "auchan"],
    "surveillance_used": ["lait infantile"],
    "zones_used": ["nord", "59", "hauts-de-france"],
    "data": [{"titre": "fromage fondu", "marque": "test", "numero_fiche": "2026-12-0001"}],
    "nouveaux": [],
}


def _make_record(**overrides):
    base = {
        "numero_fiche": "2026-12-0001",
        "date_publication": "2026-12-04T10:00:00+00:00",
        "libelle": "fromage au lait cru",
        "marque_produit": "ma marque",
        "modeles_ou_references": None,
        "informations_complementaires": None,
        "categorie_produit": "alimentation",
        "sous_categorie_produit": "lait et produits laitiers",
        "distributeurs": "auchan france",
        "zone_geographique_de_vente": "france entière",
        "motif_rappel": "présence de listeria",
        "risques_encourus": "listeria monocytogenes",
        "description_complementaire_risque": None,
        "conduites_a_tenir_par_le_consommateur": "ne plus consommer|rapporter le produit",
        "preconisations_sanitaires": "consulter un médecin en cas de fièvre",
        "lien_vers_la_fiche_rappel": "https://rappel.conso.gouv.fr/fiche-rappel/1/interne",
        "liens_vers_les_images": "https://rappel.conso.gouv.fr/image/1.jpg|https://rappel.conso.gouv.fr/image/2.jpg",
        "lien_vers_la_liste_des_distributeurs": None,
    }
    base.update(overrides)
    return base


def _mock_response(payload, compress=False):
    raw = json.dumps(payload).encode("utf-8")
    headers = {}
    if compress:
        raw = gzip.compress(raw)
        headers["Content-Encoding"] = "gzip"
    mock_resp = MagicMock()
    mock_resp.read.return_value = raw
    mock_resp.headers = headers
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)
    return mock_resp


class TestRappelResilience(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_timeout_budget_fits_ha_command_timeout(self):
        """Temps maximal des retries strictement inférieur au command_timeout HA (30s)."""
        worst_case = (
            script.MAX_ATTEMPTS * script.REQUEST_TIMEOUT
            + (script.MAX_ATTEMPTS - 1) * script.RETRY_DELAY
        )
        self.assertLess(worst_case, 30)

    def test_export_url_uses_gtin_espaces(self):
        """L'endpoint pointe sur rappelconso-v2-gtin-espaces/exports/json avec select compact."""
        url = script.build_export_url(30)
        self.assertIn("rappelconso-v2-gtin-espaces/exports/json", url)
        self.assertIn("date_publication", url)
        self.assertIn("select=", url)
        self.assertLess(len(url), 700)

    def test_stale_fallback_on_url_error(self):
        """3 URLError → retour du data cache avec stale=True, new_count=0."""
        with patch.object(script, "get_config", return_value=SAMPLE_CONFIG):
            with patch(
                "rappel_script.urllib.request.urlopen",
                side_effect=urllib.error.URLError("timeout"),
            ):
                with patch.object(script, "load_data_cache", return_value=SAMPLE_DATA_CACHE):
                    with patch("rappel_script.time.sleep") as mock_sleep:
                        result = script.fetch_recalls()

        self.assertTrue(result["stale"])
        self.assertIn("stale_since", result)
        self.assertEqual(result["new_count"], 0)
        self.assertEqual(result["nouveaux"], [])
        self.assertEqual(mock_sleep.call_count, 2)

    def test_retry_on_5xx_then_stale(self):
        """HTTP 503 → 3 tentatives puis bascule sur le cache stale."""
        http_503 = urllib.error.HTTPError(
            url="", code=503, msg="Service Unavailable", hdrs={}, fp=None
        )
        with patch.object(script, "get_config", return_value=SAMPLE_CONFIG):
            with patch("rappel_script.urllib.request.urlopen", side_effect=http_503):
                with patch.object(script, "load_data_cache", return_value=SAMPLE_DATA_CACHE):
                    with patch("rappel_script.time.sleep") as mock_sleep:
                        result = script.fetch_recalls()

        self.assertEqual(mock_sleep.call_count, 2)
        self.assertTrue(result["stale"])

    def test_no_retry_on_4xx(self):
        """HTTP 400 → pas de retry, retour d'erreur avec stale=False."""
        http_400 = urllib.error.HTTPError(
            url="", code=400, msg="Bad Request", hdrs={}, fp=None
        )
        with patch.object(script, "get_config", return_value=SAMPLE_CONFIG):
            with patch("rappel_script.urllib.request.urlopen", side_effect=http_400):
                with patch("rappel_script.time.sleep") as mock_sleep:
                    result = script.fetch_recalls()

        mock_sleep.assert_not_called()
        self.assertFalse(result.get("stale"))
        self.assertIn("error", result)

    def test_data_cache_saved_on_gzip_success(self):
        """Succès API gzip (/exports/json liste) → save_data_cache appelé avec stale=False."""
        mock_resp = _mock_response([_make_record()], compress=True)

        with patch.object(script, "get_config", return_value=SAMPLE_CONFIG):
            with patch("rappel_script.urllib.request.urlopen", return_value=mock_resp):
                with patch.object(script, "load_cache", return_value={}):
                    with patch.object(script, "save_cache") as mock_save_seen:
                        with patch.object(script, "save_data_cache") as mock_save_data:
                            result = script.fetch_recalls()

        mock_save_seen.assert_called_once()
        mock_save_data.assert_called_once()
        saved_arg = mock_save_data.call_args[0][0]
        self.assertFalse(saved_arg["stale"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["new_count"], 1)
        self.assertEqual(result["zones_used"], SAMPLE_CONFIG["zones"])

    def test_dry_run_skips_cache_writes(self):
        """--dry-run n'écrit ni rappels_vus.json ni rappel_data_cache.json."""
        mock_resp = _mock_response([_make_record()])

        with patch.object(script, "get_config", return_value=SAMPLE_CONFIG):
            with patch("rappel_script.urllib.request.urlopen", return_value=mock_resp):
                with patch.object(script, "load_cache", return_value={}):
                    with patch.object(script, "save_cache") as mock_save_seen:
                        with patch.object(script, "save_data_cache") as mock_save_data:
                            result = script.fetch_recalls(dry_run=True)

        mock_save_seen.assert_not_called()
        mock_save_data.assert_not_called()
        self.assertEqual(result["count"], 1)


class TestTextAndMatching(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_clean_text_removes_artifacts(self):
        raw = "•\tMagasin A¤Magasin B¤¤¤"
        self.assertEqual(script.clean_text(raw), "Magasin A, Magasin B…")
        self.assertEqual(
            script.clean_text("ne plus consommer|rapporter au point de vente"),
            "ne plus consommer, rapporter au point de vente",
        )
        self.assertEqual(script.clean_text("abcdef", max_len=5), "abcd…")
        self.assertIsNone(script.clean_text("   "))

    def test_accents_ligatures_plurals_and_word_boundaries(self):
        oeuf_pat = script.compile_keyword_pattern("oeuf")
        self.assertIsNotNone(oeuf_pat.search(script.normalize_text("Boîte de 6 œufs frais")))
        self.assertIsNotNone(oeuf_pat.search(script.normalize_text("Pâtes d'œuf")))
        self.assertIsNone(oeuf_pat.search(script.normalize_text("Steak haché de bœuf")))
        self.assertIsNone(oeuf_pat.search(script.normalize_text("Tripes de boeuf")))

        creme_pat = script.compile_keyword_pattern("crème fraiche")
        self.assertIsNotNone(
            creme_pat.search(script.normalize_text("Crème fraîche épaisse 30%"))
        )
        self.assertIsNotNone(
            creme_pat.search(script.normalize_text("Crèmes fraîches fermières"))
        )

        lardons_pat = script.compile_keyword_pattern("lardons")
        self.assertIsNotNone(lardons_pat.search(script.normalize_text("Lardon fumé 200g")))
        self.assertIsNotNone(lardons_pat.search(script.normalize_text("Lardons nature")))

    def test_zone_filtering(self):
        zone_pats = script._compile_list(["nord", "59", "hauts-de-france"])
        self.assertTrue(script.matches_zone("france entière", zone_pats))
        self.assertTrue(script.matches_zone("", zone_pats))
        self.assertTrue(script.matches_zone(None, zone_pats))
        self.assertTrue(script.matches_zone("nord (59)", zone_pats))
        self.assertTrue(
            script.matches_zone("grand-est|hauts-de-france|île-de-france", zone_pats)
        )
        self.assertFalse(script.matches_zone("haut-rhin (68)", zone_pats))
        self.assertFalse(script.matches_zone("hauts-de-seine (92)", zone_pats))
        self.assertFalse(script.matches_zone("zone 590", zone_pats))

        # Sans [zones] configurées, toutes les zones passent
        self.assertTrue(script.matches_zone("haut-rhin (68)", []))

    def test_distributor_and_generic_matching(self):
        dist_pats = script._compile_list(["lidl", "auchan", "chronodrive"])

        self.assertEqual(
            script.match_distributor(_make_record(distributeurs="Lidl France"), dist_pats),
            "distributeur",
        )
        self.assertEqual(
            script.match_distributor(
                _make_record(distributeurs="grossistes¤gms¤boucherie"), dist_pats
            ),
            "generique",
        )
        self.assertEqual(
            script.match_distributor(
                _make_record(distributeurs="Grandes et moyennes surfaces"), dist_pats
            ),
            "generique",
        )
        self.assertEqual(
            script.match_distributor(
                _make_record(distributeurs="Toutes enseignes"), dist_pats
            ),
            "generique",
        )
        # "voir document joint" / "cf listing" → exclu pour [produits] génériques (évite le bruit artisanal)
        self.assertIsNone(
            script.match_distributor(
                _make_record(
                    distributeurs="voir liste des magasins en pièce jointe",
                    lien_vers_la_liste_des_distributeurs="https://rappel.conso.gouv.fr/doc/1",
                ),
                dist_pats,
            )
        )
        self.assertIsNone(
            script.match_distributor(
                _make_record(
                    distributeurs="cf listing des points de vente ci joint",
                    lien_vers_la_liste_des_distributeurs="https://rappel.conso.gouv.fr/doc/1",
                ),
                dist_pats,
            )
        )
        # Autre enseigne explicite, même avec liste jointe → exclu
        self.assertIsNone(
            script.match_distributor(
                _make_record(
                    distributeurs="aldi france",
                    lien_vers_la_liste_des_distributeurs="https://rappel.conso.gouv.fr/doc/1",
                ),
                dist_pats,
            )
        )
        # "toute enseigne distribuant la marque carrefour" → pas générique
        self.assertIsNone(
            script.match_distributor(
                _make_record(
                    distributeurs="toute enseigne distribuant la marque carrefour"
                ),
                dist_pats,
            )
        )
        # "toute enseigne distribuant la marque auchan" → match distributeur direct
        self.assertEqual(
            script.match_distributor(
                _make_record(distributeurs="toute enseigne distribuant la marque auchan"),
                dist_pats,
            ),
            "distributeur",
        )

    def test_filter_records_end_to_end(self):
        records = [
            # 1. Rappel local hors zone (Auchan Haut-Rhin 68) → exclu
            _make_record(
                numero_fiche="2026-11-0206",
                libelle="fromage fermier",
                distributeurs="auchan st amarin",
                zone_geographique_de_vente="haut-rhin (68)",
            ),
            # 2. Marque propre en [surveillance] (envia) avec liste PDF → inclus (surveillance + lien PDF)
            _make_record(
                numero_fiche="2026-11-0089",
                libelle="yaourt aux fruits 0%",
                marque_produit="envia",
                distributeurs="voir liste des magasins en pièce jointe",
                lien_vers_la_liste_des_distributeurs="https://rappel.conso.gouv.fr/doc/envia",
                zone_geographique_de_vente="france entière",
            ),
            # 3. Petit producteur avec "voir document joint" sur produit courant → exclu
            _make_record(
                numero_fiche="2026-12-0035",
                libelle="fromage de ferme",
                marque_produit="la ferme locale",
                distributeurs="voir document joint",
                lien_vers_la_liste_des_distributeurs="https://rappel.conso.gouv.fr/doc/ferme",
                zone_geographique_de_vente="france entière",
            ),
            # 4. Produit courant en GMS générique → inclus comme generique
            _make_record(
                numero_fiche="2026-12-0050",
                libelle="fromage râpé",
                marque_produit="marque nationale",
                distributeurs="grandes et moyennes surfaces",
                zone_geographique_de_vente="france entière",
            ),
            # 5. Surveillance (lait infantile) chez un autre distributeur → inclus
            _make_record(
                numero_fiche="2026-12-0010",
                libelle="lait infantile 1er âge",
                distributeurs="pharmacies uniquement",
                zone_geographique_de_vente="france entière",
            ),
            # 6. Faux positif boeuf sur mot-clé oeuf → exclu
            _make_record(
                numero_fiche="2026-12-0011",
                libelle="tripes de bœuf",
                distributeurs="auchan",
                zone_geographique_de_vente="france entière",
            ),
        ]

        matched = script.filter_records(records, SAMPLE_CONFIG)
        by_id = {m["numero_fiche"]: m for m in matched}

        self.assertEqual(set(by_id.keys()), {"2026-11-0089", "2026-12-0050", "2026-12-0010"})
        self.assertEqual(by_id["2026-11-0089"]["match_type"], "surveillance")
        self.assertFalse(by_id["2026-11-0089"]["distributeur_generique"])
        self.assertEqual(
            by_id["2026-11-0089"]["lien_distributeurs"],
            "https://rappel.conso.gouv.fr/doc/envia",
        )
        self.assertEqual(by_id["2026-12-0050"]["match_type"], "generique")
        self.assertTrue(by_id["2026-12-0050"]["distributeur_generique"])
        self.assertEqual(by_id["2026-12-0010"]["match_type"], "surveillance")

    def test_deduplicates_same_day_double_publications(self):
        """Deux fiches RappelConso identiques publiées le même jour → une seule conservée (la plus récente)."""
        records = [
            _make_record(
                numero_fiche="2026-12-0011",
                date_publication="2026-12-02T14:18:05+00:00",
                marque_produit="la ferme de charlin",
                libelle="fromage fermier",
                motif_rappel="défaut d'appertisation",
                distributeurs="auchan",
            ),
            _make_record(
                numero_fiche="2026-12-0020",
                date_publication="2026-12-02T16:30:09+00:00",
                marque_produit="la ferme de charlin",
                libelle="fromage fermier",
                motif_rappel="défaut d'appertisation",
                distributeurs="auchan",
            ),
            _make_record(
                numero_fiche="2026-12-0021",
                date_publication="2026-12-02T16:35:00+00:00",
                marque_produit="la ferme de charlin",
                libelle="fromage affiné",
                motif_rappel="défaut d'appertisation",
                distributeurs="auchan",
            ),
        ]

        matched = script.filter_records(records, SAMPLE_CONFIG)
        ids = [m["numero_fiche"] for m in matched]
        self.assertEqual(ids, ["2026-12-0021", "2026-12-0020"])

    def test_get_config_parses_zones_and_legacy(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as f:
            f.write(
                "# Commentaire\n"
                "[distributeurs]\nlidl\n"
                "[zones]\nnord\n59\n"
                "[surveillance]\ncompote\n"
                "[produits]\nfromage\n"
            )
            path = f.name
        try:
            cfg = script.get_config(path)
            self.assertEqual(cfg["distributeurs"], ["lidl"])
            self.assertEqual(cfg["zones"], ["nord", "59"])
            self.assertEqual(cfg["surveillance"], ["compote"])
            self.assertEqual(cfg["produits"], ["fromage"])
        finally:
            os.unlink(path)

    def test_enforce_payload_budget_caps_under_16kb(self):
        items = [
            script.format_recall(
                _make_record(
                    numero_fiche=f"2026-12-{i:04d}",
                    libelle=f"Produit rappelé très long numéro {i} " + ("x" * 100),
                    distributeurs="Magasin " + ("A, " * 50),
                    motif_rappel="Présence bactérie " + ("y" * 100),
                    preconisations_sanitaires="Consulter un médecin " + ("z" * 120),
                ),
                "distributeur",
            )
            for i in range(60)
        ]
        output = {
            "count": len(items),
            "new_count": 0,
            "stale": False,
            "last_update": "2026-12-06T21:00:00",
            "keywords_used": SAMPLE_CONFIG["produits"],
            "distributeurs_used": SAMPLE_CONFIG["distributeurs"],
            "surveillance_used": SAMPLE_CONFIG["surveillance"],
            "zones_used": SAMPLE_CONFIG["zones"],
            "data": items,
            "nouveaux": [],
        }

        compacted = script.enforce_payload_budget(output)
        size = script._payload_size(compacted)
        self.assertLessEqual(size, script.MAX_PAYLOAD_BYTES)
        self.assertEqual(compacted["count"], 60)
        self.assertTrue(compacted.get("truncated"))
        self.assertLess(len(compacted["data"]), 60)


if __name__ == "__main__":
    unittest.main()
