# Intégration Home Assistant - Qualité de l'eau potable (Hub'Eau)

Ce projet permet d'afficher la qualité de l'eau potable de votre commune directement dans Home Assistant, grâce aux données ouvertes de l'API Hub'Eau (data.gouv.fr).

## Prérequis

- Un accès aux dossiers de configuration de votre Home Assistant (ex: via le module complémentaire File editor ou SSH).
- Python 3 installé sur l'environnement d'exécution (inclus par défaut sur Home Assistant OS, aucune dépendance externe).
- Connaître le code INSEE de votre commune (différent du code postal). [Recherchez votre code INSEE ici](https://www.insee.fr/fr/information/2028040).

## Installation

### 1. Mise en place du script Python

- Allez dans le dossier racine de votre configuration Home Assistant (souvent `/config` ou `/homeassistant`).
- Créez un dossier dédié nommé `eauQualiteHA`.
- Placez-y le fichier `eau_qualite_script.py`. Le chemin complet est donc : `/config/eauQualiteHA/eau_qualite_script.py`.
- Le script génère automatiquement un fichier cache local (ex: `eau_qualite_59328_cache.json`) ainsi qu'un fichier de log rotatif (`eau_qualite.log`) dans ce même dossier afin d'éviter un second appel API lorsque le prélèvement n'a pas changé.

#### Optionnel : découvrir les réseaux (UDI) de votre commune

Si votre commune est desservie par plusieurs unités de distribution (UDI), listez-les via l'endpoint `communes_udi` :

```bash
python3 eau_qualite_script.py --commune 59328 --list-reseaux
```

Options CLI disponibles :
- `--commune <CODE_INSEE>` : code INSEE de la commune (obligatoire).
- `--reseau <CODE_UDI>` : filtre sur un réseau SISE-Eaux précis.
- `--list-reseaux` : liste les réseaux (UDI) de la commune et quitte.
- `--dry-run` : exécute le script sans écrire le cache sur disque.
- `--verbose` : affiche les logs `DEBUG` sur `stderr`.

### 2. Configuration du capteur (Sensor)

- Ouvrez votre fichier `configuration.yaml` (ou le fichier dédié si votre configuration est splittée).
- Copiez le contenu de `ha_config.yaml`.
- Remplacez le code INSEE (`59328`) par celui de votre commune (et ajoutez `--reseau <code_reseau>` si nécessaire).

### 3. Redémarrage

- Vérifiez la syntaxe de votre configuration dans les Outils de développement Home Assistant.
- Rechargez `command_line` (ou redémarrez Home Assistant) pour faire apparaître `sensor.water_quality`.

## Cartes Dashboard

Deux templates YAML prêts à l'emploi pour les vues **Sections** (Home Assistant 2026.5+ et [Mushroom Cards v5+](https://github.com/piitaya/lovelace-mushroom)) sont fournis :

- **`dashboard_card.yaml`** : section de synthèse (statut conformité + indicateur mode hors-ligne/erreur + réseau, grille 2×3 d'indicateurs colorés — bactériologie, physico-chimie, nitrates NO₃, calcaire qualifié, pH, ancienneté du prélèvement — et raccourcis vers les analyses détaillées et le portail ARS).
- **`dashboard_details_card.yaml`** : sous-vue complète (`subview: true`) classant automatiquement tous les paramètres de `parameters` en 4 thématiques (*Bactériologie*, *Désinfection & Organoleptique*, *Minéraux & Calcaire*, *Nitrates, Azote & Autres*) avec bandeau d'alerte si mode cache ou troncature 16 Ko.

Pensez à adapter `navigation_path` et `back_path` si l'URL de votre dashboard diffère de `/securite-alimentaire/`.

## Données fournies par le capteur (`sensor.water_quality`)

État principal : `Compliant`, `Non Compliant` ou `Error` (en cas d'erreur technique sans cache).

Attributs exposés :

- `sampling_date` / `sample_code` : date et identifiant officiel SISE-Eaux du dernier prélèvement.
- `conclusion` : conclusion sanitaire officielle textuelle.
- `network` / `network_code` / `network_name` : UGE/distributeur et identifiant/nom du réseau (UDI).
- `bact_compliance` / `pc_compliance` : conformité aux **limites** de qualité (`C` = Conforme, `N` = Non conforme, `D` = Dérogation, `S` = Sans objet).
- `bact_ref_compliance` / `pc_ref_compliance` / `reference_compliant` : conformité aux **références** de qualité.
- `hardness` / `hardness_value` / `hardness_date` : dureté (code SANDRE `7972` / `1345`), valeur flottante (°f) et date de mesure.
- `nitrates` / `nitrates_value` / `nitrates_date` : nitrates en NO₃ (code SANDRE `1340`), valeur flottante (mg/L) et date de mesure.
- `ph` / `ph_value` / `ph_date` : pH (code SANDRE `1302`), valeur flottante et date de mesure.
  - *Prélèvements partiels* : si le dernier prélèvement (ex. contrôle bactériologique de routine) ne mesure pas le calcaire, les nitrates ou le pH, la dernière valeur connue est conservée avec sa date d'origine (`*_date`).
- `parameters` / `total_parameters` / `truncated` : liste des mesures effectuées. Pour respecter la limite de **16 Ko** du Recorder Home Assistant (notamment lors d'analyses complètes P2/RP de 300+ paramètres avec pesticides/PFAS), un garde-fou compacte le JSON sous 14,5 Ko en conservant en priorité les paramètres essentiels et les substances effectivement quantifiées avant les résultats sous seuil (`<seuil`).
- `last_update` / `last_check` : date du dernier changement de prélèvement et date de la dernière vérification API réussie.

## Résilience & comportement hors-ligne

Le script est dimensionné pour rester sous le `command_timeout: 30` de Home Assistant (**3 tentatives**, timeout unitaire **7 s**, pause **2 s**, budget global borné à **25 s**) et utilise la compression HTTP `gzip` ainsi que le filtre `fields` de Hub'Eau.

| Type d'erreur | Comportement |
|---|---|
| Timeout lecture (`TimeoutError`), réseau coupé (`URLError` / `OSError`) | Retry |
| Erreur serveur 5xx ou HTTP 429 | Retry |
| Erreur client 4xx (hors 429) | Pas de retry (paramètre invalide) |
| Réponse JSON / gzip invalide | Retry |

En cas d'échec total, le capteur retourne les **dernières données valides** issues du cache local (écrit de façon atomique), enrichies de deux attributs :

| Attribut | Type | Description |
|---|---|---|
| `stale` | `bool` | `true` si les données proviennent du cache de secours |
| `stale_since` | `string` (ISO 8601) | Horodatage persistant du premier échec ayant déclenché le mode dégradé |

Si aucun cache n'est disponible (première exécution), le capteur passe en état `Error` avec l'attribut `error` renseigné et `stale: false`.
