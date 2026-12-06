# 🚨 Intégration RappelConso pour Home Assistant

Surveille les rappels de produits dangereux (santé alimentaire, sécurité enfant, etc.) publiés par le gouvernement français sur l'API officielle `data.economie.gouv.fr` (`rappelconso-v2-gtin-espaces`), en ciblant les produits, magasins et zones géographiques de votre foyer.

## ✨ Fonctionnalités

- 📦 **Couverture complète (V2 `rappelconso-v2-gtin-espaces`)** — inclut **100 % des fiches**, y compris les produits sans code-barre GTIN (boucherie, poissonnerie, fromagerie à la coupe, vrac), sans doublons GTIN
- 🔍 **Filtrage local Python (gzip + `select`)** — aucune limite de mots-clés dans l'URL, gestion des accents/ligatures (`œuf`/`oeuf`, `crème fraîche`/`fraiche`), singulier/pluriel et frontières de mots (évite par exemple que `oeuf` matche `bœuf`)
- 🗺️ **Filtrage par zone géographique (`[zones]`)** — écarte les rappels locaux hors de votre secteur tout en conservant toujours les rappels nationaux (`France entière` ou zone non précisée)
- 🏪 **Filtrage par distributeur + GMS génériques** — cible vos enseignes et inclut les rappels grande distribution génériques (`GMS`, `grandes et moyennes surfaces`, `toutes enseignes`) avec un indicateur dédié (`distributeur_generique: true`, `match_type: "generique"`), sans être pollué par les listes locales « voir document joint »
- 🛡️ **Mode surveillance (`[surveillance]`)** — produits critiques (bébé, santé) et marques propres (ex. `envia`) surveillés chez **tous** les distributeurs (y compris lorsque la liste des magasins est en PDF joint, exposée via `lien_distributeurs`)
- 🧹 **Déduplication intelligente** — évite les doublons par `numero_fiche` et par double publication le même jour (`marque`, `titre`, `motif`, `date`)
- 🆕 **Détection des nouveaux rappels** — cache intelligent `rappels_vus.json` auto-nettoyé
- 🧱 **Compatible Recorder HA (< 16 Ko)** — nettoyage des artefacts API (`¤`, `|`, puces) et compactage automatique sous 14,5 Ko
- 📋 **Logging & mode test** — fichier `rappel.log`, options `--verbose` et `--dry-run`
- 🔄 **Mots-clés dynamiques** — modifiez `mots_cles.txt` sans redémarrer HA

## 📋 Pré-requis

- Accès aux fichiers de votre Home Assistant (Samba, File Editor ou VS Code)
- **Mushroom Cards** installé via HACS (pour les cartes dashboard)
- Python 3 (inclus par défaut dans HA OS/Container — aucune dépendance externe requise)

---

## 🛠 Étape 1 : Installation des fichiers

1. Créez un dossier `rappelConsoHA` dans `/config/`
2. Copiez-y les fichiers :
   - `rappel_script.py` — Le moteur
   - `mots_cles.txt` — Vos mots-clés, distributeurs et zones

---

## ⚙️ Étape 2 : Configuration (Backend)

Ajoutez dans `configuration.yaml` (identique à `ha_config_v2.yaml`) :

```yaml
command_line:
  - sensor:
      name: Rappel Conso Ciblé
      unique_id: rappel_conso_cible_id_v1
      command: "python3 /config/rappelConsoHA/rappel_script.py /config/rappelConsoHA/mots_cles.txt"
      value_template: "{{ value_json.count }}"
      json_attributes:
        - data
        - nouveaux
        - new_count
        - keywords_used
        - distributeurs_used
        - surveillance_used
        - zones_used
        - stale
        - stale_since
        - truncated
        - last_update
        - error
      scan_interval: 14400 # Toutes les 4 heures
      command_timeout: 30
```

### Template sensor (optionnel)

Pour un compteur dédié aux **nouveaux** rappels :

```yaml
template:
  - sensor:
      - name: "Rappel Conso Nouveaux"
        state: "{{ state_attr('sensor.rappel_conso_cible', 'new_count') | default(0, true) }}"
        icon: >-
          {% if states('sensor.rappel_conso_nouveaux') | int(0) > 0 %}
            mdi:alert-decagram
          {% else %}
            mdi:shield-check
          {% endif %}
        attributes:
          nouveaux: "{{ state_attr('sensor.rappel_conso_cible', 'nouveaux') }}"
```

_Ajustez les chemins si votre dossier est placé ailleurs._

---

## 📋 Étape 3 : Mots-clés, distributeurs et zones

Éditez `mots_cles.txt` avec jusqu'à **4 sections** :

```text
[distributeurs]
# Magasins où vous faites vos courses
lidl
auchan
chronodrive

[zones]
# Zones géographiques locales (les rappels "France entière" sont toujours inclus)
nord
59
hauts-de-france

[surveillance]
# Produits critiques & marques propres : surveillés chez TOUS les distributeurs
compote
lait infantile
envia

[produits]
# Produits courants : filtrés par vos distributeurs (+ GMS / toutes enseignes)
fromage
crème fraiche
saumon
lardons
jambon
oeuf
```

### Logique de filtrage

| Section           | Filtrage distributeur         | Filtrage zone | Cas d'usage                                   |
| ----------------- | :---------------------------: | :-----------: | --------------------------------------------- |
| `[distributeurs]` |               —               |       —       | Vos magasins habituels                        |
| `[zones]`         |               —               |       —       | Votre département / région                    |
| `[surveillance]`  |         ❌ Non filtré         | ✅ (France +) | Produits critiques (bébé) & marques propres   |
| `[produits]`      | ✅ Enseignes + GMS génériques | ✅ (France +) | Produits courants                             |

- **`[produits]`** → rappels remontés si le distributeur correspond à votre liste **ou** s'il s'agit d'un distributeur générique de grande distribution (`GMS`, `grandes et moyennes surfaces`, `grande distribution`, `toutes enseignes`), signalé par `distributeur_generique: true` et `match_type: "generique"`.
- **`[surveillance]`** → rappels remontés **quel que soit** le distributeur (`match_type: "surveillance"`), y compris quand la liste des magasins est en pièce jointe PDF (`lien_distributeurs`). Idéal pour les produits critiques et vos marques propres (ex. `envia` pour Lidl).
- **`[zones]`** → les rappels nationaux (`France entière`) ou sans zone renseignée sont **toujours inclus**. Si `[zones]` est omise ou vide, aucun filtrage géographique n'est appliqué.
- **Rétro-compatible** : un fichier sans sections `[...]` fonctionne comme avant (tout dans `[produits]`, sans filtrage distributeur ni zone).

---

## 🎨 Étape 4 : Dashboard

1. Allez sur votre Dashboard HA
2. Ajoutez une carte **Manuel**
3. Collez le contenu de `dashboard_card.yaml` (ou utilisez votre vue Sections dédiée)

Chaque entrée de l'attribut `data` expose notamment : `titre`, `marque`, `motif`, `date`, `url`, `image_url`, `risques`, `distributeurs`, `zone`, `conduite`, `numero_fiche`, `match_type`, `distributeur_generique` et `lien_distributeurs`.

---

## 📁 Fichiers générés automatiquement

| Fichier | Rôle |
| --- | --- |
| `rappels_vus.json` | Cache des rappels déjà détectés (auto-nettoyé au-delà de 60 j) |
| `rappel_data_cache.json` | Dernier output complet — source de secours si l'API est indisponible |
| `rappel.log` | Logs du script (diagnostic, rotation à 100 Ko) |

Pour tester vos mots-clés en ligne de commande **sans modifier les caches** :

```bash
python3 rappel_script.py mots_cles.txt --dry-run --verbose
```

---

## 🔄 Redémarrage

1. **Outils de développement** > **YAML** > **Vérifier la configuration**
2. Si OK, redémarrez HA ou rechargez les entités **Command Line** et **Template**

---

## 🛡️ Résilience, timeouts & limite Recorder

Le script tente jusqu'à **3 fois** d'appeler l'API RappelConso (`timeout = 7 s`, délai de `2 s` entre essais, soit **25 s max**, strictement sous le `command_timeout: 30` de Home Assistant afin de garantir le passage en mode dégradé).

| Type d'erreur | Comportement |
|---|---|
| Timeout, réseau coupé (`URLError`, `TimeoutError`) | Retry (3×) puis fallback cache |
| Erreur serveur 5xx | Retry (3×) puis fallback cache |
| Erreur client 4xx | Pas de retry, retour d'erreur |
| Réponse JSON / gzip invalide | Retry (3×) puis fallback cache |

En cas d'échec total, le capteur retourne les **dernières données issues du cache** (`rappel_data_cache.json`), enrichies de :

| Attribut | Type | Description |
|---|---|---|
| `stale` | `bool` | `true` si les données proviennent du cache de secours |
| `stale_since` | `string` (ISO 8601) | Horodatage du premier échec ayant déclenché le mode dégradé |
| `new_count` | `int` | Toujours `0` en mode stale (pas de re-notification) |
| `truncated` | `bool` (optionnel) | `true` si le payload a dû être tronqué pour rester sous la limite de 16 Ko de Home Assistant |

Si aucun cache n'est disponible (première exécution), le capteur retourne une erreur classique avec `stale: false`.
