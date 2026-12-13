# Revue de performance : pourquoi l'application ralentit avec le temps, et quoi faire

Revue du 13/12/2026, sur le commit `1783ada`. Tout le code a été relu (backend, job de synchronisation, client) ; les
causes ont ensuite été **mesurées** sur des jeux de données fabriqués pour représenter le premier jour et le troisième
mois d'utilisation. Les §§ 1 à 7 sont la revue telle qu'elle a été rendue (constats, mesures, plan) ; le **§ 8 dit ce
qui a été fait** le même jour, action par action, avec les mesures après correction.

## 1. Ce qu'il faut retenir

1. **La cause principale est certaine et se lit dans le code** : presque toutes les routes reconstruisent, **à chaque
   requête**, le jeu de données complet à partir des tables de faits ERP entières (`erp_dataset`, une boucle Python sur
   chaque ligne de chaque table, même quand un seul article est demandé et même quand le calcul est en cache). Le
   temps de réponse de l'application est donc **proportionnel au nombre de lignes du miroir ERP**, et ce nombre grandit
   chaque jour : snapshots de stock (une ligne par article, entrepôt et jour, 400 jours gardés), réceptions,
   consommation réelle.
2. **Trois multiplicateurs** transforment ce coût en lenteur visible : chaque écriture (une cellule saisie, par
   n'importe qui) et chaque synchronisation horaire **vident tout le cache** des deux processus ; le navigateur
   **relance toutes ses requêtes** après chaque écriture (environ neuf lectures pour une cellule) ; et la fenêtre de
   calcul du moteur **part du point zéro** et s'allonge d'un jour par jour.
3. **Quatre corrections simples enlèvent l'essentiel**, mesuré sur le jeu « 3 mois » : construire le jeu de données une
   fois par version des données ramène les lectures de **2,1 s à 10–30 ms** ; vectoriser une boucle du moteur enlève
   **43 %** du temps de calcul ; ignorer les refus de proposition expirés enlève **45 %** de plus sur les articles
   concernés ; compresser les réponses divise leur taille par **8**. Les deux corrections du moteur donnent des
   résultats strictement identiques.
4. **Les ordres de grandeur réels dépendent de vos volumes**, que je ne vois pas d'ici. Les cinq requêtes du § 6 les
   donnent en deux minutes et disent laquelle des causes domine chez vous.

## 2. Méthode et limites

Deux scripts ajoutés au dépôt reproduisent tout :

```bash
python scripts/perf_aged_data.py /tmp/A --k 25 --init-age 7                       # jour 1
python scripts/perf_aged_data.py /tmp/C --k 25 --init-age 91 --extra-items 3000   # 3 mois, extraction ERP complète
python scripts/perf_aged_bench.py /tmp/C [--age-app]                              # latences, requêtes SQL, tailles
```

Le jeu de démonstration est répliqué 25 fois (400 articles, cinq portefeuilles de 75 à 80 articles). Les quatre jeux
ont le même « aujourd'hui » et le même futur ; seuls changent l'âge du point zéro et le volume des tables de faits.

| Jeu | Point zéro | Lignes de faits | dont snapshots de stock |
|---|---|---:|---:|
| A · jour 1 | 7 jours | 90 000 | 3 800 |
| B · 3 mois, articles du référentiel seuls | 91 jours | 135 000 | 48 600 |
| A2 · jour 1, extraction ERP complète | 7 jours | 619 000 | 32 000 |
| C · 3 mois, extraction ERP complète | 91 jours | 998 000 | 411 000 |

« Extraction ERP complète » = les tables sources contiennent aussi 3 000 articles hors référentiel (les requêtes du
job ne filtrent pas sur les articles de l'application). **Limites** : base SQLite locale (aucune latence réseau, alors
que chaque requête SQL vers Lakebase coûte un aller-retour : le nombre de requêtes par appel est donc relevé à part) ;
un seul utilisateur ; volumes supposés. Les chiffres comparent des situations, ce ne sont pas ceux de la production.

## 3. Mesures

Temps médians en millisecondes, cache du calcul **chaud** sauf mention.

| Route | A · jour 1 | B · 3 mois | A2 · jour 1, ERP complet | C · 3 mois, ERP complet |
|---|---:|---:|---:|---:|
| `erp_dataset` complet (appelé par presque toutes les routes) | 422 | 497 | 1 573 | 2 252 |
| `/api/config` (premier appel de chaque page) | 342 | 516 | 1 647 | 2 311 |
| Tableau de bord, cache froid | 877 | 992 | 2 138 | 2 831 |
| Tableau de bord, cache chaud | 58 | 56 | 70 | 51 |
| Tableau d'approvisionnement, page de 20 | 372 | 507 | 1 608 | 2 195 |
| Fiche article jamais ouverte | 678 | 729 | 3 317 | 4 220 |
| Fiche article déjà ouverte | 361 | 453 | 1 596 | 2 231 |
| Flux du jour | 243 | 305 | 1 497 | 2 021 |
| Planning transport | 437 | 517 | 1 539 | 2 201 |
| **Saisie d'une cellule + relecture du tableau** | **1 408** | **1 930** | **5 048** | **6 712** |
| Taille d'une page du tableau | 973 ko | 1 271 ko | 974 ko | 1 272 ko |

Lecture :

* Le **tableau de bord à chaud** reste à 50–70 ms dans tous les cas : c'est la seule route qui ne reconstruit pas le
  jeu de données. Toutes les autres suivent le nombre de lignes de faits, cache chaud ou non.
* De A à C, une **saisie** passe de 1,4 s à 6,7 s. Le navigateur ajoute `/api/config`, le calendrier et le journal
  des actions à chaque saisie : en C, une cellule tapée représente environ 11 s de calcul côté serveur, sur deux
  processus.
* **Moteur seul** : 6,7 ms par article avec une fenêtre de 372 jours (A), 8,3 ms avec 456 jours (B), soit +22 % en
  trois mois, et cela continue (à douze mois du point zéro la fenêtre fait 729 jours).
* **Tables applicatives vieillies** (jeu B + 9 750 lignes de journal, 2 600 cellules passées, 650 marques, 1 625
  camions passés) : tableau 507 → 656 ms (les camions passés), tableau de bord froid 992 → 1 448 ms (les refus
  expirés), saisie 1 930 → 2 462 ms.
* **Refus de proposition expirés** : avec un refus daté du mois dernier sur chaque article, le moteur passe de 610 à
  1 106 ms pour 80 articles, **propositions identiques**. Les cellules de plan passées, elles, ne coûtent rien au
  moteur (612 ms avec 29 cellules passées par article).
* **Journal annuler / rétablir** (`GET /api/actions`, monté sur toutes les pages, relu après chaque écriture) : une
  requête SQL **par action des sept derniers jours** : 57 requêtes après 50 saisies, 607 après 600.
* **Rechargement du miroir ERP** par l'application (toutes les 5 minutes, dans chaque processus) : 4,1 s pour le jeu C
  sur une base locale.
* **Première lecture du planning transport** après un déploiement à vide : 1 019 requêtes SQL (création des camions de
  trois semaines) ; ensuite 7 à 23.

Effet mesuré de deux corrections, essayées hors dépôt sur le jeu C :

| Correction | Avant | Après |
|---|---:|---:|
| Jeu de données construit une fois par version : `/api/config` | 2 116 ms | 9 ms |
| idem : tableau d'approvisionnement | 2 166 ms | 32 ms |
| idem : fiche article | 2 130 ms | 20 ms |
| idem : flux du jour | 1 921 ms | 16 ms |
| idem : planning transport | 2 056 ms | 19 ms |
| Somme courante du manque vectorisée (moteur, 80 articles) | 614 ms | 351 ms |
| Refus expirés ignorés (moteur, 80 articles ayant chacun un refus passé) | 1 106 ms | 610 ms |
| Compression gzip d'une page du tableau | 1 270 ko | 162 ko |
| Compression gzip du tableau de bord | 557 ko | 28 ko |

La somme vectorisée donne des résultats strictement identiques (écart nul, mêmes propositions).

## 4. Les causes, classées

### 4.1 Ce qui grandit avec le temps

**C1. Le jeu de données est reconstruit à chaque requête, sur toutes les lignes.**
`backend/appro/data/assembler.py:140` convertit chaque table en liste de dictionnaires (`to_dict("records")`) puis
filtre en Python : demander un article coûte autant que demander tout le portefeuille. Appels par requête, sans cache
et souvent sans filtre : `api/routers/mrp.py:91` et `:127` (fiche article et tableau, uniquement pour lire les
fournisseurs), `api/routers/reference.py:80` (`/api/config`), `:391`, `:397`, `services/data_service.py:106`
(calendrier) et `:145`, `api/routers/flows.py:35` et `:48`, `api/routers/transports.py:71` (jusqu'à trois fois par
lecture du planning), `api/routers/data.py:75`, `api/routers/pdp.py:36` et `:218`, `api/routers/portal.py:36`,
`api/routers/performance.py:30`. Dans `services/mrp_service.py:276`, dès qu'un fournisseur a une heure limite de
commande, le jeu complet est reconstruit **avant** la lecture du cache, donc à chaque appel du calcul.

**C2. Le miroir ERP contient plus que nécessaire et grossit chaque jour.**
* `data/erp_sql.py:140` : les snapshots de stock couvrent tous les articles des entrepôts, sur 400 jours
  (`stock_history_days`, porté de 30 à 400 fin octobre). Le moteur ne lit que ceux des articles du référentiel
  postérieurs au point zéro (`engine/runner.py:36`).
* Commandes, réceptions et consommation sont copiées sans filtre d'article ni de date.
* `data/sources.py:172` : l'application relit **toutes** les tables `erp_*` toutes les 300 s dans chaque processus,
  que le job ait tourné ou non, sans verrou (plusieurs requêtes simultanées relisent chacune la table), puis
  `data/schemas.py:305` (`coerce`) retraite chaque cellule en Python.

**C3. La fenêtre du moteur part du point zéro.**
`engine/runner.py:110` : `start = init_date`. Tous les tableaux par jour, toutes les boucles par jour et le rejeu des
réceptions, consommations et ajustements s'allongent d'un jour par jour tant que le stock de référence n'est pas
recalé. La liste `erp_snapshots` (un dictionnaire par jour depuis le point zéro) part **entière** dans chaque article
de chaque page du tableau : 19 ko par article à 91 jours, un quart de la réponse (`api/presenters.py`, `grid_out`).

**C4. Des tables applicatives lues en entier.**
* `services/mrp_service.py:226-234` : toutes les cellules de plan, tous les ajustements et toutes les marques, à
  chaque calcul, sans filtre de date (une cellule passée a expiré mais reste lue).
* `api/routers/entries.py:50`, `:118`, `:238` : les trois listes envoyées au navigateur sans filtre, à chaque écriture.
* `services/transports.py:199` (`transports_by_order`) : tous les camions prévus depuis le premier jour, avec leurs
  commandes et leurs lignes, à chaque lecture du tableau ou d'une fiche article.
* `api/routers/transports.py:73` : toutes les marques « commande ignorée », sans date.
* `api/presenters.py:279-309` (flux) : DESADV en erreur, réceptions à valider et retards sans borne de date ;
  `api/routers/flows.py:48` (recherche) construit toutes les lignes de l'historique avant d'appliquer la limite ;
  `api/routers/portal.py:44` renvoie toutes les réceptions du fournisseur.
* `api/routers/pdp.py:179-194` : chaque enregistrement du PDP recopie toutes les lignes de la version active dans une
  nouvelle version.
* `app_audit_log` n'a pas de rétention (lecture bornée et indexée : coût de stockage seulement).

**C4 bis. Un refus de proposition expiré double le calcul de l'article, pour toujours.**
`engine/supply.py:314` (`blocked_days`) retient tous les refus de l'article, y compris ceux datés dans le passé, et
`engine/runner.py:235` relance alors une seconde fois la génération des propositions (la partie la plus chère du
moteur) pour lister les propositions « ignorées ». Un refus passé ne peut plus correspondre à aucune proposition :
le second passage ne change rien au résultat. Chaque article sur lequel un approvisionneur a refusé une proposition,
même il y a trois mois, coûte 1,8 fois plus cher à chaque recalcul.

**C5. Le job réécrit tout, toutes les heures.**
`jobs/sync_erp_to_lakebase.py:181` : `DELETE` puis `COPY` de chaque table entière, 24 fois par jour, puis incrément de
la version même si rien n'a changé. Conséquences : cache vidé dans les deux processus toutes les heures, et lignes
mortes dans PostgreSQL à hauteur du volume réécrit (table et lectures qui gonflent si le nettoyage automatique ne
suit pas ; à vérifier avec la requête 2 du § 6).

**C6. L'OTD est recalculé sur tout l'historique après chaque écriture.**
`api/routers/performance.py:44` : la clé du cache contient la version applicative, qu'une cellule saisie incrémente,
alors que l'OTD ne dépend que des faits ERP et de quelques règles.

### 4.2 Ce qui multiplie le coût (présent depuis le début)

**M1. Invalidation totale côté serveur.** `services/context.py:100-117` : toute écriture incrémente un compteur
unique et vide le cache des calculs **et** celui des tables de référence, dans tous les processus. Une cellule saisie
sur un article fait recalculer tout le portefeuille (0,5 à 3 s), relire les tables de référence et reconstruire
l'OTD. La clé du cache contient le périmètre (`services/mrp_service.py:264`) : chaque fiche article est un calcul
séparé (l'article seul), jamais repris du calcul du portefeuille déjà en cache.

**M2. Invalidation totale côté navigateur.** `client/src/lib/queries.ts:13` : `qc.invalidateQueries()` sans clé,
appelé par 42 écritures. Une cellule tapée dans le tableau relance environ neuf lectures (`/api/config`, `/api/grid`,
calendrier, périmètre, journal des actions, synchronisation, et les trois listes de saisies). Les saisies rapides ne
sont pas regroupées, et un clic sur une colonne semaine envoie une écriture par jour
(`client/src/components/SimulationGrid.tsx:147`). `client/src/main.tsx:11` ne fixe pas de `staleTime` : la plupart des
requêtes repartent à chaque montage de composant.

**M3. Le journal annuler / rétablir.** `services/actions.py:313` : pour chaque action des sept derniers jours de
l'utilisateur, une requête par ligne touchée, à chaque `GET /api/actions` ; `purge` (`:261`) charge puis supprime les
actions une par une, à chaque écriture et à chaque lecture.

**M4. Les droits résolus deux fois par requête, sur la boucle d'événements.** `api/main.py:84` : l'intergiciel
`supplier_gate` est asynchrone mais exécute du code bloquant (lecture de la version en base, tables de référence
rechargées après une écriture) ; pendant ce temps le processus ne sert personne d'autre. `services/access.py:194`
reconvertit tout `ref_articles` à chaque appel, et `api/deps.py:40` le refait pour la route.

**M5. Une boucle Python au cœur du moteur.** `engine/projection.py:52` (`shortage_running_sum`) : 60 % du temps du
moteur, appelée 59 fois par article, proportionnelle à la longueur de la fenêtre. Autres boucles par jour :
`engine/proposals.py:111` (`proposed_week`, quadratique avec un plafond hebdomadaire), `engine/demand.py:116` et
`:147`, `engine/calendar.py:95` (`working_days_between`, jour par jour), `api/presenters.py:83` (`dates.index`).

**M6. Réponses volumineuses, non compressées.** Aucun `GZipMiddleware` dans `api/main.py`. Une page du tableau pèse
1,3 Mo, dont 36 ko de propositions et 19 ko de snapshots par article.

**M7. Deux processus, deux caches.** `main.py:27` : `APPRO_WORKERS=2`, chacun recalcule de son côté après chaque
invalidation. Le calcul est du Python pur : deux requêtes lourdes occupent toute la capacité.

### 4.3 Un défaut de fraîcheur trouvé en passant

La source des faits se rafraîchit toutes les 300 s (`data/sources.py:59`), le cache des calculs se vide sur la
version. Après une synchronisation, un calcul peut donc être refait sur des tables vieilles de 5 minutes puis rester
en cache sous la nouvelle version jusqu'à l'écriture suivante. L'action 2.4 le corrige.

### 4.4 Ce qui n'est pas en cause

Les caches en mémoire sont bornés (budget de 256 Mo, pas de dictionnaire qui grossit) ; les tables applicatives sont
indexées sur leurs clés ; le journal d'audit n'est lu que par tranches ; le client est déjà découpé en morceaux
chargés à la demande ; la réconciliation des camions après une écriture ne coûte que 23 requêtes.

## 5. Plan d'actions

Gains indiqués : mesurés sur le jeu C quand un chiffre est donné, estimés sinon.

### Lot 0 · Confirmer en production (une demi-heure, aucun code)

| # | Action |
|---|---|
| 0.1 | Lancer les cinq requêtes du § 6 dans l'éditeur SQL Lakebase et relever `/api/health` (`cache.entries`, `cache.bytes`). |
| 0.2 | Chronométrer dans le navigateur (onglet Réseau) `/api/config`, `/api/grid`, `/api/actions` et une saisie : c'est la référence avant correction. |

### Lot 1 · Gains immédiats, sans changement de règle (2 à 3 jours)

| # | Action | Où | Gain |
|---|---|---|---|
| 1.1 | **Construire le jeu de données une fois** par génération des données (version du référentiel + dernière synchronisation) et le garder en mémoire ; les routes qui ne veulent que les fournisseurs ou les articles lisent les tables de référence. | `data/assembler.py`, `services/context.py`, appels listés en C1 | lectures 2,1 s → 10–30 ms |
| 1.2 | Indexer les faits par article au chargement (un dictionnaire article → lignes) : un périmètre ne coûte plus que ses propres lignes. | `data/assembler.py`, `data/sources.py` | fiche article à froid 4,2 s → moins de 0,1 s (estimé) |
| 1.3 | **Vectoriser `shortage_running_sum`.** | `engine/projection.py:52` | moteur −43 %, résultat identique |
| 1.4 | **Ne retenir que les refus datés d'aujourd'hui ou après** pour le second passage des propositions. | `engine/supply.py:314`, `engine/runner.py:228-244` | moteur −45 % sur les articles concernés, résultat identique |
| 1.5 | `transports_by_order` : filtrer sur la fenêtre affichée et ne lire que deux colonnes. | `services/transports.py:199` | −150 ms par lecture à 3 mois, ne grossit plus |
| 1.6 | Journal des actions : conflits calculés pour les seules actions affichées, par lots ; purge par un `DELETE` daté, hors des lectures. | `services/actions.py:255-266`, `:313` | N requêtes → 3 |
| 1.7 | Cellules, ajustements, marques : filtrer en SQL sur les articles du périmètre (calcul) et de la page (listes du navigateur), et sur la fenêtre affichée pour les cellules et les marques. | `services/mrp_service.py:226`, `api/routers/entries.py:50`, `:118`, `:238` | ne grossit plus |
| 1.8 | **Compresser les réponses** (`GZipMiddleware`, seuil 1 ko). | `api/main.py` | 1 270 ko → 162 ko |
| 1.9 | Alléger la page du tableau : snapshots ERP limités à la fenêtre affichée (l'historique complet reste dans l'onglet Stock ERP de la fiche), propositions réduites aux champs affichés. | `api/presenters.py` | −40 % de la réponse (estimé) |
| 1.10 | Droits : un calcul par requête, gardé par utilisateur et version du référentiel ; intergiciel hors de la boucle d'événements. | `api/main.py:84`, `api/deps.py:40`, `services/access.py:194` | débit sous charge |
| 1.11 | Navigateur : invalider les seules clés concernées (tableau, fiche, saisies), regrouper les saisies rapprochées, `staleTime` de 30 s par défaut, un seul appel pour un clic sur une colonne semaine. | `client/src/lib/queries.ts:13`, `client/src/main.tsx:11`, `SimulationGrid.tsx:147` | 9 lectures → 2 ou 3 par saisie |

### Lot 2 · Ne plus relire ni réécrire ce qui n'a pas changé (2 à 4 jours)

| # | Action | Où | Gain |
|---|---|---|---|
| 2.1 | Job : ne copier que les **articles du référentiel** (et les sources de consommation dérivée), les snapshots postérieurs au point zéro, les réceptions et la consommation utiles à l'historique affiché. L'écran Orphelins a besoin d'un résumé par article hors référentiel : le job le calcule dans une petite table à part. | `data/erp_sql.py`, `jobs/sync_erp_to_lakebase.py` | miroir 5 à 10 fois plus petit |
| 2.2 | Job : comparer avant d'écrire (nombre de lignes + empreinte) ; ne réécrire que les tables modifiées et n'incrémenter la version que dans ce cas ; snapshots de stock en ajout du seul jour nouveau. | `jobs/sync_erp_to_lakebase.py:181`, `:228` | cache conservé d'une heure à l'autre |
| 2.3 | Job : remplacer `DELETE` par `TRUNCATE` dans la même transaction (ou table de préparation puis échange) ; vérifier le nettoyage automatique. | idem | plus de lignes mortes |
| 2.4 | Application : recharger une table du miroir **quand le job l'a réécrite** (`erp_sync_log.run_id`), plus toutes les 5 minutes ; un seul chargement à la fois ; `coerce` vectorisé. Corrige aussi le défaut du § 4.3. | `data/sources.py:53-69`, `:172`, `data/schemas.py:305` | −4 s toutes les 5 min par processus |
| 2.5 | Planifier le job aux heures utiles (6 h–20 h, jours ouvrés) et préchauffer le calcul des portefeuilles après chaque synchronisation. | `resources/appro_sync.job.yml:25` | premier écran du matin immédiat |
| 2.6 | OTD : clé de cache sur la génération des faits et les règles OTD, plus sur la version applicative. | `api/routers/performance.py:44` | plus de reconstruction après une saisie |

### Lot 3 · Invalidation ciblée (1 à 2 semaines)

| # | Action | Où | Gain |
|---|---|---|---|
| 3.1 | **Cache par article** : un résultat par article, assemblé par portefeuille ; une saisie ne recalcule que l'article touché (7 ms au lieu de 0,5 à 3 s) ; la fiche article reprend le résultat du portefeuille. | `services/mrp_service.py:264-292`, `engine/runner.py` | saisie + relecture sous 100 ms |
| 3.2 | Versions séparées : faits, référentiel, saisies, transports. Une écriture transport ne vide plus le calcul ; une cellule ne vide plus le référentiel ni l'OTD. | `services/context.py:71-117`, `data/store.py:815` | moins de recalculs croisés |
| 3.3 | Dimensionnement : mesurer la mémoire par processus, puis passer `APPRO_WORKERS` à 4 si la taille de l'application le permet. | `main.py:27`, `app.yaml` | débit à plusieurs approvisionneurs |

### Lot 4 · Empêcher la dérive (3 à 5 jours, une décision métier)

| # | Action | Où |
|---|---|---|
| 4.1 | **Borner la fenêtre du moteur** : soit une procédure de recalage du point zéro (inventaire mensuel ou trimestriel), soit un point de reprise automatique (stock projeté figé à J−N semaines, le moteur repart de là). À décider avec le métier : c'est la seule action qui touche une règle. | `engine/runner.py:110`, `docs/regles_metier.md` § 1 |
| 4.2 | Rétention : journal d'audit (12 mois), camions passés (hors des lectures courantes au-delà de 8 semaines), versions de PDP (ne plus recopier toutes les lignes à chaque enregistrement), fenêtres de date sur les flux, la recherche et l'espace fournisseur. | `api/routers/pdp.py:179`, `api/presenters.py:279`, `api/routers/flows.py:48`, `api/routers/portal.py:44` |
| 4.3 | **Mesure continue** : durée de chaque requête journalisée au-delà d'un seuil (route, durée, nombre de requêtes SQL), p95 exposé par `/api/health` ; `scripts/perf_aged_bench.py` relancé avant chaque livraison, avec un budget par route. | `api/main.py`, `scripts/check.sh` |

### Lot 5 · Finitions

| # | Action | Où |
|---|---|---|
| 5.1 | Moteur : `proposed_week` par dictionnaire de semaines, `explode_demand` et `apply_profile` vectorisés, jours ouvrés par cumul, `dates.index` remplacé par `index.offset`. | `engine/proposals.py:111`, `engine/demand.py:116`, `:147`, `engine/calendar.py:95`, `api/presenters.py:83` |
| 5.2 | Client : infobulles du tableau calculées au survol, index des ordres par colonne, table du tableau de bord virtualisée, filtre article de la page Performance temporisé, compteurs de la liste Fournisseurs servis par le serveur. | `SimulationGrid.tsx:490-530`, `DataTable.tsx:216`, `PerformancePage.tsx:87`, `SuppliersPage.tsx:17` |
| 5.3 | Référentiel : comptages par `count(*)`, contrôles d'une ligne sans relire toute la table, import en bloc. | `data/reference.py`, `api/routers/reference.py:193` |

### Ordre conseillé

Lot 0, puis 1.1, 1.3, 1.4, 1.8 et 1.11 (un à deux jours, l'essentiel du gain), le reste du lot 1, le lot 2, et la
décision 4.1 en parallèle. Le lot 3 se juge après une nouvelle mesure : avec les lots 1 et 2, une saisie devrait déjà revenir sous
la seconde pour un portefeuille de 80 articles.

## 6. Requêtes de diagnostic (Lakebase, schéma `appro`)

```sql
-- 1. volumes du miroir ERP et heure de la dernière copie
SELECT table_name, row_count, synced_at FROM appro.erp_sync_log ORDER BY row_count DESC;

-- 2. taille réelle et lignes mortes (DELETE + COPY horaire)
SELECT relname, n_live_tup, n_dead_tup, pg_size_pretty(pg_total_relation_size(relid)) AS taille, last_autovacuum
FROM pg_stat_user_tables WHERE schemaname = 'appro' ORDER BY pg_total_relation_size(relid) DESC;

-- 3. part du miroir réellement utilisée (articles du référentiel) et profondeur d'historique
SELECT 'stock_snapshot' AS t, count(*) AS total, count(*) FILTER (WHERE article_id IN (SELECT article_id FROM appro.ref_articles)) AS utiles,
       min(snapshot_date) AS debut, max(snapshot_date) AS fin FROM appro.erp_stock_snapshot
UNION ALL SELECT 'receipts', count(*), count(*) FILTER (WHERE article_id IN (SELECT article_id FROM appro.ref_articles)),
       min(receipt_date), max(receipt_date) FROM appro.erp_receipts
UNION ALL SELECT 'purchase_orders', count(*), count(*) FILTER (WHERE article_id IN (SELECT article_id FROM appro.ref_articles)),
       min(expected_date), max(expected_date) FROM appro.erp_purchase_orders
UNION ALL SELECT 'consumption_actual', count(*), count(*) FILTER (WHERE article_id IN (SELECT article_id FROM appro.ref_articles)),
       min(date), max(date) FROM appro.erp_consumption_actual;

-- 4. âge du point zéro et taille du référentiel
SELECT (SELECT max(snapshot_date) FROM appro.fct_stock) AS point_zero,
       (SELECT count(*) FROM appro.ref_articles WHERE active) AS articles_actifs,
       (SELECT count(*) FROM appro.ref_suppliers WHERE coalesce(cutoff_time, '') <> '') AS fournisseurs_avec_heure_limite;

-- 5. tables applicatives
SELECT 'app_audit_log' AS t, count(*) FROM appro.app_audit_log
UNION ALL SELECT 'app_actions', count(*) FROM appro.app_actions
UNION ALL SELECT 'app_plan_cells', count(*) FROM appro.app_plan_cells
UNION ALL SELECT 'app_cell_flags', count(*) FROM appro.app_cell_flags
UNION ALL SELECT 'app_adjustments', count(*) FROM appro.app_adjustments
UNION ALL SELECT 'app_transports', count(*) FROM appro.app_transports
UNION ALL SELECT 'app_transport_orders', count(*) FROM appro.app_transport_orders
UNION ALL SELECT 'app_pdp_versions', count(*) FROM appro.app_pdp_versions
UNION ALL SELECT 'app_pdp_lines', count(*) FROM appro.app_pdp_lines;
```

Lecture des résultats :

* Requête 3, `total` très supérieur à `utiles` : l'action 2.1 est la plus rentable après 1.1.
* Requête 2, `n_dead_tup` du même ordre que `n_live_tup` ou taille très supérieure au volume : action 2.3.
* Requête 4, une heure limite renseignée : le jeu de données complet est reconstruit à chaque appel du calcul
  (`services/mrp_service.py:276`), ce qui double le coût mesuré au § 3.
* Somme des `row_count` de la requête 1 : compter environ 2,3 s de calcul par million de lignes et par requête tant
  que 1.1 n'est pas fait.

## 7. Recalage sur les volumes réels (relevé du 13/12/2026)

Résultat des cinq requêtes du § 6 en production, et ce qu'il change.

| Relevé | Valeur | Conséquence |
|---|---|---|
| Miroir ERP | 166 000 lignes, dont 85 % sur des articles du référentiel | six fois moins que le jeu C : la production ressemble au jeu B. L'action 2.1 (filtrer le job) ne rapporte presque rien : **retirée**. |
| Lignes mortes | 0 sur toutes les tables `erp_*` | le nettoyage automatique suit : action 2.3 **retirée**. |
| Snapshots de stock | 56 000 lignes depuis le 21/08, un tiers du miroir | seule table qui grossit vite : environ 200 000 lignes quand les 400 jours seront atteints. |
| Heure limite de commande | aucun fournisseur | pas de reconstruction supplémentaire à chaque calcul. |
| Point zéro | 12/09/2026, 180 articles actifs | fenêtre de calcul de 456 jours aujourd'hui. |
| Journal des actions | 1 125 actions sur 7 jours | `GET /api/actions` exécute une requête SQL par action de l'utilisateur, à chaque page et après chaque écriture : action 1.6 **remontée**. |
| Marques | 1 106 pour 180 articles | la plupart des articles portent probablement un refus expiré (cause C4 bis) : à confirmer par la requête ci-dessous. |
| Versions de PDP | 45 versions, 60 000 lignes | lecture bornée à la version active : sans effet mesurable aujourd'hui. |
| Commandes | dates de 2005 à 2088 | essayé : aucun effet sur les temps de réponse ; à regarder côté données (un ordre ferme de 2005 encore ouvert reste « en retard »). |

Mesures sur un jeu **calibré sur ces volumes** (176 articles, 204 000 lignes, point zéro à 92 jours, réceptions
depuis 2022, 19 000 DESADV, tables applicatives vieillies), machine de développement :

| Route | Aujourd'hui | Jeu de données construit une fois (1.1) |
|---|---:|---:|
| `/api/config` | 764 ms | 9 ms |
| Tableau d'approvisionnement, cache chaud | 730 ms | 33 ms |
| Fiche article, cache chaud | 756 ms | 17 ms |
| Flux du jour | 605 ms | 54 ms |
| Calendrier | 672 ms | 10 ms |
| Planning transport | 670 ms | 23 ms |
| Saisie d'une cellule + relecture du tableau | 2 661 ms | non mesuré |

La cause principale est donc confirmée à votre échelle, avec un coût de 0,6 à 0,8 s par lecture au lieu de 2 s. Ce
qui fait la lenteur ressentie est la **répétition** : une cellule saisie déclenche quatre à cinq de ces lectures, et
chaque écriture de l'un des approvisionneurs vide le cache de tous les autres.

Deux requêtes complémentaires :

```sql
-- refus expirés : combien d'articles sont calculés deux fois
SELECT kind, count(*) AS marques, count(DISTINCT article_id) AS articles, count(*) FILTER (WHERE date < current_date) AS passees
FROM appro.app_cell_flags GROUP BY kind;
-- taille du journal par personne (une requête SQL par action à chaque page)
SELECT "user", count(*) FROM appro.app_actions WHERE state <> 'discarded' GROUP BY 1 ORDER BY 2 DESC;
```

### Fenêtre du moteur de calcul : effet mesuré et proposition

Le « moteur » est le moteur de calcul de l'application (`backend/appro/engine`) : il part du stock de référence du
point zéro, rejoue chaque jour passé (consommation, réceptions, ajustements) jusqu'à aujourd'hui, puis projette 52
semaines. Le nombre de jours calculés par article vaut donc « jours depuis le point zéro + 364 » et augmente d'un par
jour. Temps du moteur pour 176 articles, chacun portant un refus expiré :

| Âge du point zéro | Fenêtre | Aujourd'hui | Après les actions 1.3 et 1.4 |
|---|---:|---:|---:|
| 7 jours | 372 j | 2 179 ms | 791 ms |
| 92 jours (votre situation) | 457 j | 2 497 ms | 788 ms |
| 1 an | 730 j | 3 601 ms | 999 ms |
| 2 ans | 1 095 j | 4 749 ms | 1 490 ms |

Proposition :

1. **Ne pas toucher à la règle maintenant.** Une fois les actions 1.3 et 1.4 faites, l'âge du point zéro ne coûte
   presque plus rien la première année (788 ms à 92 jours, 999 ms à un an, pour tout le référentiel).
2. **Limiter ce qui part au navigateur** (action 1.9) : la liste des snapshots ERP jointe à chaque article grandit avec
   le point zéro, jusqu'à 400 entrées par article.
3. **Recaler le point zéro une fois par an, à l'inventaire**, par une action guidée de l'administrateur : charger le
   stock compté à sa date et archiver les ajustements antérieurs. L'archivage est indispensable : aujourd'hui un
   ajustement daté avant le point zéro s'ajoute au stock de référence (`engine/runner.py:191-203`), il serait donc
   compté une seconde fois dans un stock qui l'intègre déjà.

Effet d'un recalage pour les utilisateurs : rien n'existe avant le nouveau point zéro dans le tableau
d'approvisionnement et la fiche article (courbe de stock, comparaison au stock ERP, feuille PDP et adhérence
repartent de cette date ; la détection de dérive demande de nouveau ses trois snapshots). L'OTD, les délais
observés, les transports et le journal ne changent pas. Le point de reprise automatique évoqué en 4.1 est écarté : à
180 articles son gain ne justifie pas sa complexité.

### Ordre révisé

1.1, 1.3, 1.4, 1.6, 1.8, 1.11, puis le reste du lot 1 ; lot 2 réduit à 2.2, 2.4, 2.5 et 2.6 ; lot 3 à rejuger après
mesure (le recalcul complet du référentiel tomberait sous la seconde) ; 4.1 remplacé par le recalage annuel
ci-dessus.

## 8. Mise en œuvre (13/12/2026)

Chaque étape a été vérifiée de deux façons : les tests (189, dont 22 nouveaux dans `backend/tests/test_performance.py`,
un par action), et un **enregistrement de 285 réponses de l'API** (lectures, écritures, annulations, sur le jeu calibré
du § 7) pris avant toute modification puis rejoué après chaque étape : réponses identiques, hors les deux changements
voulus (snapshots ERP de la page du tableau, CSV transport).

### Mesures après correction

Jeu calibré sur les volumes réels (176 articles, 204 000 lignes de faits, point zéro à 92 jours, tables applicatives
vieillies), machine de développement, base locale :

| Route | Avant | Après |
|---|---:|---:|
| `/api/config` | 676 ms | 7 ms |
| Tableau de bord, cache froid | 1 076 ms | 301 ms |
| Tableau d'approvisionnement, page de 20 | 967 ms | 36 ms |
| Fiche article jamais ouverte | 1 385 ms | 43 ms |
| Fiche article déjà ouverte | 880 ms | 11 ms |
| Flux du jour | 550 ms | 57 ms |
| File d'exceptions | 601 ms | 30 ms |
| Planning transport | 684 ms | 28 ms |
| **Saisie d'une cellule + relecture du tableau** | **2 661 ms** | **128 ms** |
| Moteur, par article | 8,2 ms | 5,5 ms |
| Journal des actions, 600 actions sur 7 jours | 607 requêtes SQL | 7 |
| Page du tableau sur le réseau | 1 226 ko | 981 ko avant compression, dix fois moins une fois compressée (883 → 72 ko mesurés sur le jeu de démonstration) |

Sur le jeu C (400 articles, un million de lignes) : saisie + relecture 6 712 → 155 ms, tableau 2 195 → 40 ms.
Dans le navigateur, une cellule saisie dans le tableau déclenche **6 requêtes au lieu de 11** (l'écriture, le journal,
la page du tableau et ses trois listes de saisies ; plus `/api/config`, la synchronisation, le périmètre, le
calendrier ni le second appel du journal).

Ce qui reste proportionnel au volume : la **reconstruction du jeu de données** (0,6 s pour 204 000 lignes), faite une
fois par changement réel des données ERP ou du référentiel, en arrière-plan ; et la relecture du miroir quand le job
l'a réécrit.

### Ce qui a été fait

| # | Action | État |
|---|---|---|
| 1.1 | Jeu de données construit une fois par état des tables lues (`AppContext.dataset`), toutes les routes passent par lui | fait |
| 1.2 | Vue par périmètre du jeu complet, index par article pour la fiche article (`assembler.perimeter_view`) | fait |
| 1.3 | `shortage_running_sum` vectorisée | fait |
| 1.4 | Refus expirés hors du second passage des propositions | fait |
| 1.5 | Marques des camions lues pour les articles affichés, deux colonnes | fait |
| 1.6 | Journal : lignes lues par nature, conflits des seules actions listées, purge groupée hors des lectures | fait |
| 1.7 | Saisies chargées pour les articles du périmètre ; cellules de plan expirées non lues ; listes du navigateur filtrées par articles et par date | fait |
| 1.8 | Compression gzip des réponses | fait |
| 1.9 | Page du tableau : snapshots ERP de la fenêtre affichée | fait ; les propositions gardent tous leurs champs (la fiche article et le tableau partagent le même composant, la compression rend le gain marginal) |
| 1.10 | Droits résolus une fois par requête, hors de la boucle d'événements, gardés par utilisateur | fait |
| 1.11 | Navigateur : invalidation limitée aux requêtes concernées, une fois par rafale ; `staleTime` de 15 s ; une requête pour une colonne semaine | fait |
| 2.1 | Filtrer le job sur les articles du référentiel | retirée au § 7 (85 % des lignes sont déjà utiles) |
| 2.2 | Job : empreinte du contenu, table inchangée laissée telle quelle, version incrémentée seulement si une table est écrite | fait (job et notebook) ; pas d'ajout incrémental des snapshots, l'empreinte suffit |
| 2.3 | `TRUNCATE` à la place de `DELETE` | retirée au § 7 (aucune ligne morte) |
| 2.4 | Miroir relu quand le job l'a réécrit, un seul chargement à la fois ; défaut de fraîcheur du § 4.3 corrigé | fait ; `coerce` non vectorisé : il ne tourne plus qu'à un changement réel des données, le risque d'un écart de conversion ne valait pas le gain |
| 2.5 | Préchauffage du jeu de données en arrière-plan après chaque changement | fait (`APPRO_PREWARM`) ; **planification du job inchangée** : avec 2.2 une exécution sans changement ne coûte plus rien à l'application, et restreindre les heures priverait les utilisateurs du soir et du week-end de données fraîches |
| 2.6 | OTD adressé par l'état des tables qu'il lit | fait |
| 3.1 | Un résultat par article, adressé par l'empreinte de ses entrées | fait (`mrp_service.article_keys`) |
| 3.2 | Invalidation séparée par nature de donnée | fait autrement : plus de compteurs séparés à tenir, chaque cache est adressé par le contenu de ce qu'il lit (empreinte des tables de référence, génération des tables de faits, saisies de l'article) |
| 3.3 | Nombre de processus | inchangé (`APPRO_WORKERS=2`) : à juger sur la mémoire réelle de l'application, `/api/health` donne maintenant les temps par route |
| 4.1 | Recalage annuel du point zéro, avec archivage des ajustements antérieurs | fait (`docs/regles_metier.md` § 1) |
| 4.2 | Rétention du journal d'audit (`APPRO_AUDIT_RETENTION_DAYS`, 400 jours) ; index des lignes de PDP par semaine ; statistiques des versions en une requête | fait ; les versions de PDP restent des copies complètes (le plan effectif des semaines passées lit « la version connue ce lundi-là ») ; flux, recherche et espace fournisseur gardent leur historique complet (le bouton *Tout afficher* et les filtres de dates en dépendent), compressé |
| 4.3 | Durée et requêtes SQL de chaque appel (`Server-Timing`), appels lents journalisés, centiles par route dans `/api/health` | fait ; le banc `scripts/perf_aged_bench.py` reste à lancer à la main (plusieurs minutes), il n'est pas ajouté à `scripts/check.sh` |
| 5.1 | Moteur : semaines indexées pour les plafonds, validité de nomenclature vectorisée, jours ouvrés mémorisés, position d'aujourd'hui sans recherche | fait ; `apply_profile` inchangé (une boucle par semaine, hors des points chauds mesurés) |
| 5.2 | Client : infobulles indexées par colonne, filtre article de la page Performance temporisé | fait ; table du tableau de bord non virtualisée et compteurs de la liste Fournisseurs inchangés (180 lignes, et le calcul qu'ils lisent est désormais en cache) |
| 5.3 | Référentiel : comptage par `count(*)` | fait ; contrôles d'une ligne et import en bloc inchangés (écritures rares) |

### À savoir avant de déployer

1. **Déployer l'application avant de relancer le job** : c'est elle qui crée la colonne `erp_sync_log.content_hash` et
   l'index des lignes de PDP à son démarrage. Un job lancé avant copie tout, comme aujourd'hui.
2. **Premier passage du job après déploiement** : toutes les tables sont copiées une fois (aucune empreinte encore
   connue) ; les passages suivants ne copient que ce qui a changé.
3. **Mémoire** : chaque processus garde le jeu de données complet en objets, en plus des tables : 18 Mo mesurés pour
   204 000 lignes de faits (une variante avec les jours fériés de la configuration, une sans).
4. **Fraîcheur dans le navigateur** : une page revisitée dans les 15 secondes réutilise sa dernière réponse ; une
   écriture de l'utilisateur rafraîchit toujours ce qu'elle touche.
5. **Recalage du point zéro** : le remplacement du stock de référence par un stock daté plus tard archive maintenant
   les ajustements antérieurs ; le message de confirmation de l'import le rappelle.
6. **Somme courante du manque** : identique à l'unité près ; sur des quantités décimales, une somme reprise après un
   retour du stock au-dessus de zéro peut différer au-delà de la neuvième décimale.
