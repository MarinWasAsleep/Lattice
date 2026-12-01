# Mécaniques réutilisables de MECANIQUES.md — décisions du 2026-12-01

Initié par : « décompose le projet et dis-moi comment, par vague, ajouter le plus de choses sur
Lattice le plus efficacement possible ».
Artefact de référence : `04-lattice/MECANIQUES.md` (extraction du 24/11/2026) et le plan par vagues
proposé le 2026-12-01, grillé en mode B.

## Ce que le code répond déjà

- Les 32 algorithmes de dither suivent `fn(img, palette, params) -> indices` (`lattice/registry.py`,
  `lattice/pipeline.py:237`) : un placement d'instances n'entre pas dans cette signature.
- `renderer.style` est du JSON libre dans le preset v3 (`lattice/preset.py:51`,
  `_default_renderer`) : les réglages de placement n'exigent aucun changement de schéma.
- Le sélecteur de renderer n'existe que dans Glyph (`lattice/modes/glyph/renderer_panel.py:49`,
  alimenté par `lattice/modes/glyph/options.py`). Ni Dither ni Glitch ne l'ont.
- Un effet enregistré apparaît seul dans les menus (`modes/dither/ui/effects_panel.py:175`,
  `modes/glitch/effects_panel.py`), avec formulaire généré depuis `ParamSpec` ; les masques sont
  appliqués au niveau du mode (`modes/glitch/document.py:140`).
- Une clé i18n absente retombe sur l'anglais (`modes/dither/i18n/__init__.py:32-41`).
- Gates existants : `ruff` (100 col), `pytest` (2335 verts, 2 skipped, 69 s),
  `tools/check_contract.py` (formes 37×23, 64×64, 1×5), `tools/contact_sheet.py`,
  `tests/test_cli_parity.py`, images de référence `tests/data/baseline/`,
  digests algorithmes×palettes `tests/data/strength_baseline.json`.
- `MECANIQUES.md` fournit des chiffres déjà mesurés (spirale : 529 instances, 13,3 tours,
  r final 499,95 ; espacements 30,9 / 36,6 / 39,0 ; brique −40 / −20 px) : ils peuvent servir de
  test avant le code.

## Décisions

### D1 — Critère de réussite : visible en fenêtre **et** reproductible par preset/CLI

- **Question** : à quoi reconnaîtra-t-on que le lot est réussi ?
- **Réponse** : chaque mécanique livrée est cliquable dans la fenêtre, reproductible par un preset
  et une commande, et couverte par un test chiffré.
- **Conséquence** : le Dither doit gagner le panneau Renderer, sinon la moitié des mécaniques
  n'atteint pas le critère. La vague 4 existe à cause de cette décision.
- **Fichiers** : `lattice/modes/dither/ui/main_window.py`, `lattice/ui/`, `presets/`.
- **Réversible ?** oui — coût nul : retirer le panneau d'une fenêtre ne touche pas le moteur.

### D2 — Périmètre : 5 priorités du document + 4 mécaniques gratuites

- **Question** : quel est le périmètre du premier lot, et qu'est-ce qui en sort ?
- **Réponse** : spirale d'Archimède, ombrage de cylindre par bandes, echo, déplacement par carte
  dérivée, wipe + tuile miroir, **plus** brique décalée, tissage, phyllotaxie, pose sur courbe.
  Neuf mécaniques, dix modules (wipe et tuile comptent pour une dans le document, deux ici).
- **Conséquence** : `placement.py` porte cinq géométries, pas une ; la volute (A.10) sort du lot
  avec Picture Frame, et ne doit pas être codée « puisqu'elle est dans le même fichier ».
- **Fichiers** : `lattice/placement.py`, `lattice/renderers/`, `lattice/effects/`.
- **Réversible ?** oui — une géométrie non livrée n'existe pas.

### D3 — Contrat : zéro changement de schéma

- **Question** : qu'est-ce qui ne doit pas casser ?
- **Réponse** : aucun champ ajouté à `PipelineSpec`, pas de preset v4, pas de nouvelle étape de
  pipeline. Les réglages de placement voyagent dans `renderer.style`, les nouveaux effets dans le
  registre. Presets v1/v2/v3 restent lisibles, les 2335 tests restent verts.
- **Conséquence** : toute tentation de « champ proprement nommé dans le spec » est refusée à la
  revue. Un besoin qui ne rentre pas devient une option de renderer ou un effet, ou il attend.
- **Fichiers** : `lattice/pipeline.py` (inchangé), `lattice/preset.py` (inchangé).
- **Réversible ?** oui à coût nul, puisque rien n'est ajouté.

### D4 — Extension : un module de géométrie et deux renderers

- **Question** : où s'accrochent les neuf mécaniques ?
- **Réponse** : `lattice/placement.py` (géométrie pure, sans rendu) alimente deux renderers —
  `placed` (instances : spirale, brique, tissage, phyllotaxie, courbe) et `stroke` (ruban et tube
  ombré par bandes). Un algorithme de dither est exclu : il choisit un index par pixel.
- **Conséquence** : les six mécaniques de placement partagent un fichier de rendu et un jeu
  d'options ; l'ombrage de cylindre a le sien. `modes/glyph/options.py` doit descendre au niveau
  partagé, sinon le Dither ne peut pas construire les mêmes réglages.
- **Fichiers** : `lattice/placement.py` (créé), `lattice/renderers/placed.py` (créé),
  `lattice/renderers/stroke.py` (créé), `lattice/renderers/options.py` (créé).
- **Réversible ?** cher — déplacer la géométrie dans une étape de pipeline plus tard oblige à
  reprendre le rendu, les options et les presets. C'est le seul choix du lot qui mérite d'être
  écrit dans le dépôt (voir « ADR » plus bas).

### D5 — Interface : le panneau Renderer partagé, dans les trois fenêtres

- **Question** : comment la fenêtre Dither expose-t-elle le renderer et ses réglages ?
- **Réponse** : déplacer le panneau et la table d'options vers le partagé, puis le brancher dans
  Dither et Glitch. Un seul panneau à maintenir.
- **Conséquence** : la vague 4 touche les tests UI de Glyph ; en échange, les trois modes gagnent
  le choix du renderer et aucun formulaire n'est dupliqué.
- **Fichiers** : `lattice/ui/renderer_panel.py` (créé), `lattice/renderers/options.py` (créé),
  `lattice/modes/glyph/renderer_panel.py` (supprimé — aucun module de compatibilité interne),
  `modes/glitch/window.py`, `modes/dither/ui/main_window.py`.
- **Réversible ?** oui — coût faible : un ré-export et un dock retiré.

### D6 — Preuve : chiffres du document + digests + parité CLI/fenêtre

- **Question** : quel test rend une mécanique « finie » ?
- **Réponse** : les nombres déjà vérifiés de `MECANIQUES.md` pour la géométrie, un digest de rendu
  par (renderer, géométrie, palette), et la parité CLI/fenêtre. Aucune image de référence nouvelle.
- **Conséquence** : `strength_baseline.json` ne couvre que les algorithmes × palettes — il faut un
  fichier **neuf** `tests/data/render_baseline.json` ; ne pas prétendre réutiliser l'existant.
- **Fichiers** : `tests/test_placement.py`, `tests/data/render_baseline.json`,
  `tests/test_cli_parity.py` (étendu).
- **Rectificatif du 2026-12-01, après le premier passage en CI** : le digest n'est pas un sha256
  des octets mais d'une copie quantifiée à 4/255. Un rendu ombré dépend de la libm de la
  plateforme (`sin`, `pow` diffèrent d'un bit entre glibc), et un sha exact a échoué en CI sur
  `stroke|-|gameboy` alors que l'image n'avait pas bougé. Le quantum garde tout écart visible
  (un pas de palette vaut 255) et jette le bruit de dernier bit.
- **Réversible ?** oui — un digest se régénère, à condition de savoir pourquoi il a changé.

### D7 — Livraison : 1.1.0, un commit par vague, aucun tag sans accord

- **Question** : comment le lot est-il livré ?
- **Réponse** : un commit par vague sur `master`, version 1.1.0 à la fin, README, docs et planche
  contact mis à jour, FR au fil des vagues. Aucun binaire publié, aucun tag, sans accord explicite.
- **Conséquence** : une vague ratée s'annule par un commit, pas par une archéologie.
- **Fichiers** : `pyproject.toml`, `lattice/__init__.py`, `README.md`, `docs/`, `CHANGELOG`.
- **Réversible ?** oui pour les commits ; non pour une publication, d'où l'interdiction de taguer.

### D8 — La spirale de `MECANIQUES.md` se contredit ; on retient la lecture « + »

- **Question** : la formule imprimée en §A.3 ne reproduit pas les chiffres que le même document a
  mesurés. Laquelle croire ?
- **Réponse** : la lecture `360 / (2π · (|r| + H/2) / (W + patternOffset))`. Mesuré le 2026-12-01,
  W = H = 40, ringOffset = 0 : 529 instances, r final 499,999, écarts moyens 30,78 / 36,55 / 39,02 px
  avec les bornes imprimées (26,6–33,1 / 35,3–37,3 / 38,5–39,4 contre 27,3–33,1 / 35,4–37,4 /
  38,5–39,4). La lecture imprimée (`r − H/2`) donne 452 instances et des écarts de 64,4 / 47,0 /
  43,3 px, c'est-à-dire l'inverse de la prose du document (« se resserre près du centre »).
- **Conséquence** : deux chiffres du document sont abandonnés : le pas angulaire initial de 241°
  (qui appartient à la lecture écartée) et « 13,3 tours » (12,3 tours complets, 13,3 anneaux). Les
  tests portent la lecture retenue et disent pourquoi, en citant les deux mesures.
- **Fichiers** : `lattice/placement.py`, `tests/test_placement.py`.
- **Réversible ?** oui — une ligne, si le corpus d'origine est rouvert.

### D9 — Aucun axe d'animation nouveau : `param` suffit

- **Question** : les mécaniques qui s'animent (progression du wipe, phase de la tuile, `cells` du déplacement)
  demandent-elles des axes `progress` et `phase` dans `lattice/axes.py` ?
- **Réponse** : non. L'axe `param` fait déjà varier n'importe quel paramètre numérique d'effet de A à B puis
  retour, ce qui couvre les trois cas. Un axe dédié à un paramètre nommé serait un doublon, et `axes.py` existe
  parce qu'une liste dupliquée avait déjà perdu `param` entre le moteur et deux interfaces.
- **Conséquence** : `axes.py` ne change pas. La tâche 7.1 de l'arbre se réduit à vérifier que la CLI expose bien
  `param` pour un effet arbitraire, et à le prouver par une boucle réelle.
- **Fichiers** : `lattice/axes.py` (inchangé), `lattice/modes/glitch/cli.py` (vérification).
- **Réversible ?** oui — ajouter un axe plus tard ne casse aucun preset, puisque le style de boucle n'est pas
  sérialisé.

## Hypothèses prises sans réponse

| Hypothèse | Pourquoi | Comment la contester |
|---|---|---|
| Les nouveaux presets vont dans `presets/placement/`, pas dans `presets/starter/` | le README annonce « 12 presets, quatre par mode » ; en ajouter neuf le rendrait faux | dire « mets-les dans starter » : coût = README + `tests/test_presets.py` |
| `stroke` prend le chemin implicite du contour d'encre de l'image | le pipeline ne fournit aucune courbe ; une source de chemin serait un changement de schéma (D3) | fournir un SVG de chemin en entrée, ce qui rouvre D3 |
| Aucun ADR n'est écrit | D3 est réversible à coût nul ; D4 se refactore | demander un ADR sur D4, qui est le seul choix coûteux à inverser |
| Budget de performance = celui de l'aperçu actuel | aucune mesure de référence fournie | fixer un seuil chiffré (ex. < 2 s pour 1200×900) et l'ajouter aux critères |
| Le panneau Renderer prend un dock à droite, pas un onglet de plus | la fenêtre Dither tient déjà sur un écran de portable (commit `f6508d1`) | demander un onglet dédié |

## Explicitement hors périmètre

- Picture Frame et sa volute (A.10) — 7 610 nombres de formes.
- Les 33 groupes de symétrie (A.6) — un mode entier, pas une mécanique.
- Tree, Flame, PYRO — code C++ fermé.
- Warp / WRPMESH — déformation globale, moins utile qu'un déplacement local.
- Wave Warp, Grid/Checkerboard, dégradé 4 points, recettes PSD `C.1`/`C.2` — reportés après ce lot.
- Toute nouvelle étape de pipeline, tout preset v4, tout champ ajouté à `PipelineSpec`.

## ADR

Aucun. D3 est réversible à coût nul, D4 est refactorable sans migration de données : les trois
conditions d'un ADR ne sont pas réunies. Si D4 se révèle coûteux à inverser en vague 5, il faudra
l'écrire à ce moment-là, pas rétroactivement.
