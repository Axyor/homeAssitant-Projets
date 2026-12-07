import gzip
import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "eauQualiteHA"))
import eau_qualite_script as script


def _mock_http_response(payload, compress=False):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {}
    if compress:
        raw = gzip.compress(raw)
        headers["Content-Encoding"] = "gzip"
    resp = MagicMock()
    resp.read.return_value = raw
    resp.headers = headers
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


SAMPLE_CACHE_V2 = {
    "schema_version": script.SCHEMA_VERSION,
    "compliant": True,
    "reference_compliant": True,
    "stale": False,
    "sampling_date": "2026-09-11T07:33:00Z",
    "sample_code": "05900349999",
    "commune_name": "LAMBERSART",
    "conclusion": "Eau d'alimentation conforme aux exigences de qualité en vigueur.",
    "network": "MÉTROPOLE EUROPÉENNE LILLE - ILÉO",
    "network_code": "059000123",
    "network_name": "LILLE METROPOLE",
    "bact_compliance": "C",
    "pc_compliance": "C",
    "bact_ref_compliance": "C",
    "pc_ref_compliance": "C",
    "hardness": "32,76 °f",
    "hardness_value": 32.76,
    "hardness_date": "2026-09-11T07:33:00Z",
    "nitrates": "22,00 mg/L",
    "nitrates_value": 22.0,
    "nitrates_date": "2026-09-11T07:33:00Z",
    "ph": "7,2 unité pH",
    "ph_value": 7.2,
    "ph_date": "2026-09-11T07:33:00Z",
    "parameters": [],
    "total_parameters": 0,
    "truncated": False,
    "last_update": "2026-09-15T10:00:00",
    "last_check": "2026-09-15T10:00:00",
}


class BaseEauTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.tmpdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self.tmpdir.cleanup()

    def _cache_path(self, suffix="59328"):
        return os.path.join(self.tmpdir.name, f"eau_qualite_{suffix}_cache.json")

    def _write_cache(self, data, suffix="59328"):
        path = self._cache_path(suffix)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return path

    def _patch_script_dir(self):
        return patch("eau_qualite_script.os.path.dirname", return_value=self.tmpdir.name)


class TestRetryAndStaleFallback(BaseEauTest):
    def test_stale_fallback_on_url_error(self):
        """3 URLError consécutives -> données cache avec stale=True et 2 retries."""
        self._write_cache(SAMPLE_CACHE_V2)
        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=urllib.error.URLError("network down"),
            ):
                with patch("eau_qualite_script.time.sleep") as mock_sleep:
                    result = script.fetch_water_quality("59328")

        self.assertTrue(result["stale"])
        self.assertIn("stale_since", result)
        self.assertNotIn("error", result)
        self.assertEqual(result["commune_name"], "LAMBERSART")
        self.assertEqual(mock_sleep.call_count, 2)

    def test_retry_and_stale_fallback_on_timeout_error(self):
        """TimeoutError (Python 3.12 read timeout) est bien retenté avant le fallback stale."""
        self._write_cache(SAMPLE_CACHE_V2)
        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=TimeoutError("The read operation timed out"),
            ):
                with patch("eau_qualite_script.time.sleep") as mock_sleep:
                    result = script.fetch_water_quality("59328")

        self.assertTrue(result["stale"])
        self.assertIn("stale_since", result)
        self.assertEqual(mock_sleep.call_count, 2)

    def test_stale_since_persists_across_consecutive_failures(self):
        """stale_since conserve la date du premier échec lors des pannes consécutives."""
        first_failure = "2026-12-04T15:00:00"
        stale_cache = dict(SAMPLE_CACHE_V2, stale_since=first_failure)
        self._write_cache(stale_cache)

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=TimeoutError("timeout"),
            ):
                with patch("eau_qualite_script.time.sleep"):
                    result = script.fetch_water_quality("59328")

        self.assertTrue(result["stale"])
        self.assertEqual(result["stale_since"], first_failure)

    def test_no_retry_on_4xx(self):
        """HTTP 400 -> pas de sleep, retour d'erreur sans stale même si un cache existe."""
        self._write_cache(SAMPLE_CACHE_V2)
        http_400 = urllib.error.HTTPError(
            url="", code=400, msg="Bad Request", hdrs={}, fp=None
        )
        with self._patch_script_dir():
            with patch("eau_qualite_script.urllib.request.urlopen", side_effect=http_400):
                with patch("eau_qualite_script.time.sleep") as mock_sleep:
                    result = script.fetch_water_quality("INVALID")

        mock_sleep.assert_not_called()
        self.assertFalse(result.get("stale"))
        self.assertIn("error", result)

    def test_retry_on_429_rate_limit(self):
        """HTTP 429 -> retenté puis succès au 2e essai."""
        self._write_cache(SAMPLE_CACHE_V2)
        http_429 = urllib.error.HTTPError(
            url="", code=429, msg="Too Many Requests", hdrs={}, fp=None
        )
        ok_latest = _mock_http_response(
            {"data": [{"code_prelevement": SAMPLE_CACHE_V2["sample_code"], "date_prelevement": SAMPLE_CACHE_V2["sampling_date"]}]}
        )
        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[http_429, ok_latest],
            ):
                with patch("eau_qualite_script.time.sleep") as mock_sleep:
                    result = script.fetch_water_quality("59328")

        self.assertEqual(mock_sleep.call_count, 1)
        self.assertFalse(result["stale"])
        self.assertNotIn("stale_since", result)
        self.assertIn("last_check", result)

    def test_no_cache_on_total_failure(self):
        """3 erreurs 503 sans cache -> retour d'erreur avec stale=False."""
        http_503 = urllib.error.HTTPError(
            url="", code=503, msg="Service Unavailable", hdrs={}, fp=None
        )
        with self._patch_script_dir():
            with patch("eau_qualite_script.urllib.request.urlopen", side_effect=http_503):
                with patch("eau_qualite_script.time.sleep"):
                    result = script.fetch_water_quality("59328")

        self.assertFalse(result.get("stale"))
        self.assertIn("error", result)
        self.assertFalse(result["compliant"])


class TestParsingAndMetrics(BaseEauTest):
    def _build_api_sample(self, rows):
        base_meta = {
            "code_prelevement": "05900350001",
            "date_prelevement": "2026-10-12T08:15:00Z",
            "nom_commune": "LAMBERSART",
            "code_reseau": ["059004195"],
            "nom_reseau": ["LAMBERSART"],
            "nom_uge": "MÉTROPOLE EUROPÉENNE LILLE - ILÉO",
            "conclusion_conformite_prelevement": "Eau d'alimentation conforme aux exigences de qualité en vigueur.",
            "conformite_limites_bact_prelevement": "C",
            "conformite_limites_pc_prelevement": "C",
            "conformite_references_bact_prelevement": "C",
            "conformite_references_pc_prelevement": "C",
        }
        return [dict(base_meta, **r) for r in rows]

    def test_nitrates_not_overwritten_by_nitrates_nitrites_ratio(self):
        """Régression : 'Nitrates/50 + Nitrites/3' ne doit jamais écraser 'Nitrates (en NO3)'."""
        latest_resp = _mock_http_response(
            {"data": [{"code_prelevement": "05900350001", "date_prelevement": "2026-10-12T08:15:00Z"}]}
        )
        sample_rows = self._build_api_sample(
            [
                {
                    "code_parametre": "1340",
                    "libelle_parametre": "Nitrates (en NO3)",
                    "resultat_alphanumerique": "22,00",
                    "resultat_numerique": 22.0,
                    "libelle_unite": "mg/L",
                    "limite_qualite_parametre": "<=50 mg/L",
                },
                {
                    "code_parametre": "6374",
                    "libelle_parametre": "Nitrates/50 + Nitrites/3",
                    "resultat_alphanumerique": "0,44",
                    "resultat_numerique": 0.44,
                    "libelle_unite": "mg/L",
                    "limite_qualite_parametre": "<=1 mg/L",
                },
                {
                    "code_parametre": "7972",
                    "libelle_parametre": "Titre hydrotimétrique",
                    "resultat_alphanumerique": "32,76",
                    "resultat_numerique": 32.76,
                    "libelle_unite": "°f",
                },
                {
                    "code_parametre": "1347",
                    "libelle_parametre": "Titre alcalimétrique complet",
                    "resultat_alphanumerique": "25,40",
                    "resultat_numerique": 25.4,
                    "libelle_unite": "°f",
                },
                {
                    "code_parametre": "1302",
                    "libelle_parametre": "pH",
                    "resultat_alphanumerique": "7,2",
                    "resultat_numerique": 7.2,
                    "libelle_unite": "unité pH",
                    "reference_qualite_parametre": ">=6,5 et <=9 unité pH",
                },
            ]
        )
        sample_resp = _mock_http_response({"data": sample_rows}, compress=True)

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[latest_resp, sample_resp],
            ):
                result = script.fetch_water_quality("59328")

        self.assertEqual(result["nitrates"], "22,00 mg/L")
        self.assertEqual(result["nitrates_value"], 22.0)
        self.assertEqual(result["hardness"], "32,76 °f")
        self.assertEqual(result["hardness_value"], 32.76)
        self.assertEqual(result["ph"], "7,2 unité pH")
        self.assertEqual(result["ph_value"], 7.2)
        self.assertEqual(result["network_code"], "059004195")
        self.assertEqual(result["network_name"], "LAMBERSART")
        self.assertEqual(result["bact_ref_compliance"], "C")
        self.assertTrue(result["reference_compliant"])
        self.assertTrue(os.path.exists(self._cache_path()))

    def test_nitrates_label_fallback_without_sandre_code(self):
        """Même sans code_parametre, 'Nitrates/50 + Nitrites/3' ne matche pas nitrates."""
        self.assertEqual(script._match_key_metric(None, "nitrates (en no3)"), "nitrates")
        self.assertIsNone(script._match_key_metric(None, "nitrates/50 + nitrites/3"))
        self.assertIsNone(script._match_key_metric(None, "nitrites (en no2)"))

    def test_censored_value_returns_none_numeric(self):
        """Une valeur sous seuil '<1' ne doit pas être convertie en 1.0."""
        self.assertIsNone(script._parse_numeric_value(1.0, "<1"))
        self.assertIsNone(script._parse_numeric_value(0.01, "<0,01"))
        self.assertEqual(script._parse_numeric_value(22.0, "22,00"), 22.0)

    def test_v1_cache_invalidated_to_heal_old_schema(self):
        """Un cache v1 (sans schema_version) force un rafraîchissement complet."""
        old_v1_cache = {
            "compliant": True,
            "stale": False,
            "sample_code": "05900350001",
            "nitrates": "0,44 mg/L",
            "parameters": [],
        }
        self._write_cache(old_v1_cache)

        latest_resp = _mock_http_response(
            {"data": [{"code_prelevement": "05900350001", "date_prelevement": "2026-10-12T08:15:00Z"}]}
        )
        sample_resp = _mock_http_response(
            {
                "data": self._build_api_sample(
                    [
                        {
                            "code_parametre": "1340",
                            "libelle_parametre": "Nitrates (en NO3)",
                            "resultat_alphanumerique": "22,00",
                            "resultat_numerique": 22.0,
                            "libelle_unite": "mg/L",
                        }
                    ]
                )
            }
        )

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[latest_resp, sample_resp],
            ) as mock_open:
                result = script.fetch_water_quality("59328")

        self.assertEqual(mock_open.call_count, 2)
        self.assertEqual(result["nitrates"], "22,00 mg/L")
        self.assertEqual(result["schema_version"], script.SCHEMA_VERSION)

    def test_partial_sample_preserves_previous_hardness_and_nitrates(self):
        """Un prélèvement bactério seul conserve calcaire et nitrates du cache v2 avec leur date."""
        self._write_cache(SAMPLE_CACHE_V2)

        latest_resp = _mock_http_response(
            {"data": [{"code_prelevement": "05900350099", "date_prelevement": "2026-11-02T09:00:00Z"}]}
        )
        sample_resp = _mock_http_response(
            {
                "data": self._build_api_sample(
                    [
                        {
                            "code_prelevement": "05900350099",
                            "date_prelevement": "2026-11-02T09:00:00Z",
                            "code_parametre": "1302",
                            "libelle_parametre": "pH",
                            "resultat_alphanumerique": "7,5",
                            "resultat_numerique": 7.5,
                            "libelle_unite": "unité pH",
                        },
                        {
                            "code_prelevement": "05900350099",
                            "date_prelevement": "2026-11-02T09:00:00Z",
                            "code_parametre": "1449",
                            "libelle_parametre": "Escherichia coli /100ml - MF",
                            "resultat_alphanumerique": "<1",
                            "libelle_unite": "n/(100mL)",
                        },
                    ]
                )
            }
        )

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[latest_resp, sample_resp],
            ):
                result = script.fetch_water_quality("59328")

        self.assertEqual(result["ph"], "7,5 unité pH")
        self.assertEqual(result["ph_date"], "2026-11-02T09:00:00Z")
        self.assertEqual(result["hardness"], "32,76 °f")
        self.assertEqual(result["hardness_value"], 32.76)
        self.assertEqual(result["hardness_date"], "2026-09-11T07:33:00Z")
        self.assertEqual(result["nitrates"], "22,00 mg/L")
        self.assertEqual(result["nitrates_date"], "2026-09-11T07:33:00Z")

    def test_lookback_empty_falls_back_to_all_time(self):
        """Si la fenêtre 18 mois est vide, une 2e requête sans date_min_prelevement est tentée."""
        empty_recent = _mock_http_response({"data": []})
        older_latest = _mock_http_response(
            {"data": [{"code_prelevement": SAMPLE_CACHE_V2["sample_code"], "date_prelevement": "2024-01-01T10:00:00Z"}]}
        )
        self._write_cache(SAMPLE_CACHE_V2)

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[empty_recent, older_latest],
            ) as mock_open:
                result = script.fetch_water_quality("59328")

        self.assertEqual(mock_open.call_count, 2)
        self.assertEqual(result["sample_code"], SAMPLE_CACHE_V2["sample_code"])

    def test_multi_page_sample_parameters_followed(self):
        """La pagination 'next' est suivie pour ne pas tronquer un prélèvement > 1 page."""
        latest_resp = _mock_http_response(
            {"data": [{"code_prelevement": "05900350001", "date_prelevement": "2026-10-12T08:15:00Z"}]}
        )
        page1 = _mock_http_response(
            {
                "data": self._build_api_sample(
                    [
                        {
                            "code_parametre": "1302",
                            "libelle_parametre": "pH",
                            "resultat_alphanumerique": "7,3",
                            "libelle_unite": "unité pH",
                        }
                    ]
                ),
                "next": "https://hubeau.eaufrance.fr/api/v1/qualite_eau_potable/resultats_dis?page=2",
            }
        )
        page2 = _mock_http_response(
            {
                "data": self._build_api_sample(
                    [
                        {
                            "code_parametre": "1340",
                            "libelle_parametre": "Nitrates (en NO3)",
                            "resultat_alphanumerique": "18,5",
                            "libelle_unite": "mg/L",
                        }
                    ]
                ),
                "next": None,
            }
        )

        with self._patch_script_dir():
            with patch(
                "eau_qualite_script.urllib.request.urlopen",
                side_effect=[latest_resp, page1, page2],
            ):
                result = script.fetch_water_quality("59328", dry_run=True)

        self.assertEqual(result["total_parameters"], 2)
        self.assertEqual(result["nitrates_value"], 18.5)
        self.assertEqual(result["ph_value"], 7.3)
        self.assertFalse(os.path.exists(self._cache_path()))


class TestComplianceAndPayloadGuard(BaseEauTest):
    def test_compliance_structured_fields(self):
        # Non conforme bactério même sans texte explicite
        c1 = script._determine_compliance(
            {"conformite_limites_bact_prelevement": "N", "conformite_limites_pc_prelevement": "C"},
            "No conclusion transmitted.",
        )
        self.assertFalse(c1["compliant"])

        # Dérogation -> vigilance (False)
        c2 = script._determine_compliance(
            {"conformite_limites_bact_prelevement": "C", "conformite_limites_pc_prelevement": "D"},
            "Eau bénéficiant d'une dérogation.",
        )
        self.assertFalse(c2["compliant"])

        # Conclusion manquante + aucun indicateur -> False (ne pas supposer conforme)
        c3 = script._determine_compliance({}, "No conclusion transmitted.")
        self.assertFalse(c3["compliant"])

        # Limites conformes mais référence physico-chimique non conforme
        c4 = script._determine_compliance(
            {
                "conformite_limites_bact_prelevement": "C",
                "conformite_limites_pc_prelevement": "C",
                "conformite_references_bact_prelevement": "C",
                "conformite_references_pc_prelevement": "N",
            },
            "Eau conforme aux limites de qualité mais ne satisfaisant pas à une référence.",
        )
        self.assertTrue(c4["compliant"])
        self.assertFalse(c4["reference_compliant"])

    def test_payload_budget_prioritizes_core_and_detected_molecules(self):
        """Sur 350 paramètres (scan pesticides/PFAS), reste <= 14 500 o en gardant essentiels + détectés."""
        params = [
            {"code": "1302", "name": "pH", "value": "7,4", "unit": "unité pH", "reference": ">=6,5 et <=9"},
            {"code": "1340", "name": "Nitrates (en NO3)", "value": "24,0", "unit": "mg/L", "reference": "<=50 mg/L"},
            {"code": "9999", "name": "Atrazine déséthyl détecté", "value": "0,035", "unit": "µg/L", "reference": "<=0,1 µg/L"},
        ]
        for i in range(347):
            params.append(
                {
                    "code": str(5000 + i),
                    "name": f"Pesticide molécule longue numéro {i:03d} (métabolite)",
                    "value": "<0,005",
                    "unit": "µg/L",
                    "reference": "<=0,1 µg/L",
                }
            )

        output = dict(SAMPLE_CACHE_V2)
        output["parameters"] = params
        output["total_parameters"] = len(params)
        output["truncated"] = False

        compacted = script.enforce_payload_budget(output)

        self.assertTrue(compacted["truncated"])
        self.assertEqual(compacted["total_parameters"], 350)
        self.assertLessEqual(script._payload_size(compacted), script.MAX_PAYLOAD_BYTES)

        kept_names = {p["name"] for p in compacted["parameters"]}
        self.assertIn("pH", kept_names)
        self.assertIn("Nitrates (en NO3)", kept_names)
        self.assertIn("Atrazine déséthyl détecté", kept_names)

    def test_list_networks_deduplicates_by_code(self):
        udi_resp = _mock_http_response(
            {
                "data": [
                    {"code_reseau": "059000123", "nom_reseau": "LILLE", "annee": 2024, "nom_commune": "LAMBERSART"},
                    {"code_reseau": "059000123", "nom_reseau": "LILLE", "annee": 2026, "nom_commune": "LAMBERSART"},
                    {"code_reseau": "059000456", "nom_reseau": "SUD", "annee": 2025, "nom_commune": "LAMBERSART"},
                ]
            }
        )
        with patch("eau_qualite_script.urllib.request.urlopen", return_value=udi_resp):
            res = script.list_networks("59328")

        self.assertEqual(res["count"], 2)
        self.assertEqual(res["networks"][0]["code_reseau"], "059000123")
        self.assertEqual(res["networks"][0]["annee"], 2026)


if __name__ == "__main__":
    unittest.main()
