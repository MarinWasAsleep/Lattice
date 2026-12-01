# Mécaniques réutilisables — arbre de tâches

**État au 2026-12-01 : huit vagues livrées, version 1.1.0, aucun tag ni binaire (D7).**

| Vague | Commit | Preuve |
|---|---|---|
| 1 — socle partagé | `6e80d6c` | table et panneau sortis de Glyph, 2341 tests |
| 2 — géométrie | `cfe0a25` | 20 tests chiffrés contre `MECANIQUES.md`, D8 consigne la contradiction |
| 3 — renderer `placed` | `3651365` | 5 presets, 24 tests, palette tenue (NEAREST) |
| 6 — quatre effets | `3546dc1` | 40 tests, i18n FR, 21 effets au registre |
| 4 — panneau dans les fenêtres | `e0beae9` | 8 tests UI, fenêtre mesurée à 1280×800 |
| 5 — renderer `stroke` | `cca6781` | rampe 0,20 → 1,157, pic bande 33, 78 tests |
| 7 — documentation | `c22d639` | README, 2 GIF reproductibles, D9 prouvée |
| 8 — livraison | `00827dd` | 1.1.0, reçu, smoke test réparé |

Dernier état des gates : `ruff` propre, **2537 passed, 2 skipped**, `contract OK`,
`unchanged: 17 digests`, `VERSION CHECK OK`, `SMOKE OK`.

Reste à décider par l'utilisateur : taguer, construire et publier des binaires 1.1.0 (D7 l'interdit
sans accord), et les mécaniques hors périmètre (Picture Frame, 33 groupes de symétrie, recettes PSD
`C.1`/`C.2`).

Décisions : `docs/grill/2026-12-01-lattice-mecaniques.md`. Vocabulaire : `docs/grill/GLOSSAIRE.md`.

Règle de vague : une vague se termine livrable — suite verte, `ruff`, `tools/check_contract.py`,
preset vérifiable à la main, un commit. Aucun tag, aucun binaire, sans accord explicite.

Gates, à rejouer à la fin de **chaque** vague :

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
.venv/bin/python tools/check_contract.py
```

---

## Vague 1 — Points d'extension partagés

**Objectif** : rendre les options de renderer accessibles au Dither sans dupliquer la table.
**Critère de réussite** : suite verte, aucun rendu modifié (digests inchangés), `import
lattice.renderers.options` ne charge pas Qt.

### 1.1 Table d'options au niveau partagé · `lattice/renderers/options.py`

- Objectif : déplacer `OptionSpec`, `specs_for`, `defaults_for`, `clean`, `valid` depuis
  `modes/glyph/options.py`, sans changement de comportement.
- Fichiers : `lattice/renderers/options.py` (créé), `modes/glyph/options.py` (ré-export).
- Critères :
  - [ ] `.venv/bin/python -c "import lattice.renderers.options"` réussit et PySide6 n'est pas dans
        `sys.modules` ;
  - [ ] `specs_for(name)` renvoie la même chose qu'avant pour les 8 renderers (test de
        comparaison) ;
  - [ ] `.venv/bin/python -m pytest -q tests/test_glyph_app.py tests/test_ui_param_form.py` vert.
- Dépend de : —
- Coût : ~180 lignes déplacées, 2 fichiers
- Risque : faible (déplacement pur)

### 1.2 Panneau Renderer partagé · `lattice/ui/renderer_panel.py`

- Objectif : déplacer le widget Qt de `modes/glyph/renderer_panel.py` vers `lattice/ui/`.
- Fichiers : `lattice/ui/renderer_panel.py` (créé), `modes/glyph/renderer_panel.py` (supprimé, appelants repointés vers `lattice.ui`).
- Critères :
  - [ ] le panneau construit les widgets de 8 renderers en `QT_QPA_PLATFORM=offscreen` ;
  - [ ] `tests/test_ui_shared.py` étendu : le panneau s'importe depuis le partagé et depuis Glyph ;
  - [ ] aucun doublon de définition (`grep -rn "def _show" lattice/modes/glyph/` vide).
- Dépend de : 1.1
- Coût : ~180 lignes déplacées, 3 fichiers
- Risque : moyen — les tests UI de Glyph touchent ce panneau

---

## Vague 2 — Géométrie pure

**Objectif** : cinq géométries de placement, testées contre les chiffres du document, sans rendu.
**Critère de réussite** : `tests/test_placement.py` reproduit les nombres de `MECANIQUES.md`.

### 2.1 `lattice/placement.py`

- Objectif : `brick`, `weave`, `spiral`, `phyllotaxis`, `along_path`, chacune renvoyant un tableau
  de positions, angles, échelles ; graine déterministe `row·214013 + col·2531011`.
- Fichiers : `lattice/placement.py` (créé).
- Critères :
  - [ ] aucune dépendance Qt, PIL ou au registre (`import` du module seul) ;
  - [ ] spirale : `r_final ≈ 499,95` à ε = 1e-3 pour W = H = 40, `ring_offset = 0` ;
  - [ ] spirale : 529 instances et 13,3 tours (±0,1) sur la même configuration ;
  - [ ] espacements moyens 30,9 / 36,6 / 39,0 px sur les trois tranches de rayon du document ;
  - [ ] brique : `offset = 50`, `pattern_width = 40` → décalages alternés −40 / −20 px ;
  - [ ] phyllotaxie : pas angulaire 137,507764° ± 1e-6, rapport 1,01 sur 600 éléments.
- Dépend de : —
- Coût : ~250 lignes, 2 fichiers
- Risque : moyen — c'est ici que le document peut se tromper, et le test doit le dire

### 2.2 `tests/test_placement.py`

- Objectif : porter les critères ci-dessus en tests nommés, un par chiffre.
- Fichiers : `tests/test_placement.py` (créé).
- Critères :
  - [ ] un test par géométrie, chacun nommant le chiffre du document qu'il vérifie ;
  - [ ] un test de déterminisme : deux appels, mêmes tableaux.
- Dépend de : 2.1

---

## Vague 3 — Renderer `placed`

**Objectif** : les cinq géométries d'instances, visibles depuis un preset.
**Critère de réussite** : cinq presets rendent, le SVG contient les instances placées, digest
committé.

### 3.1 `lattice/renderers/placed.py`

- Objectif : renderer `placed`, consommant `index` et `luma` ; options `placement`, `shape`,
  `spacing`, `ring_offset`, `pattern_offset`, `jitter`, `keep_upright`, `margin` ; `layout()` pour
  l'export SVG.
- Fichiers : `lattice/renderers/placed.py` (créé), `lattice/renderers/__init__.py` (import).
- Critères :
  - [ ] `list_renderers()` contient `placed` ;
  - [ ] une image 64×64 en spirale ne perd aucune instance au bord (`margin` actif) ;
  - [ ] `layout()` renvoie autant d'entrées que d'instances posées.
- Dépend de : 1.1, 2.1
- Coût : ~220 lignes, 2 fichiers
- Risque : moyen — la compatibilité `layout()`/SVG est le point fragile

### 3.2 Options de placement · `lattice/renderers/options.py`

- Objectif : `OptionSpec` du renderer `placed`, bornes et défauts alignés sur le document
  (`ring_offset` −50…100, `pattern_offset` 0,3…1,5).
- Critères :
  - [ ] `specs_for("placed")` couvre les huit options ;
  - [ ] `clean("placed", ...)` rejette une valeur hors bornes.
- Dépend de : 3.1

### 3.3 Presets · `presets/placement/`

- Objectif : cinq presets — spirale, brique, tissage, phyllotaxie, courbe — réutilisant les
  palettes existantes (pico8, gameboy).
- Critères :
  - [ ] `.venv/bin/python -m lattice dither render --preset presets/placement/dither_10_spiral_pico8.json --in tests/data/baseline/source.png --out /tmp/spiral.png` écrit un PNG non vide ;
  - [ ] le même preset chargé en spec Python donne des octets identiques (parité CLI) ;
  - [ ] `presets/placement/README.md` décrit les cinq.
- Dépend de : 3.1
- Coût : 5 JSON, 1 README

### 3.4 Digest de rendu · `tests/data/render_baseline.json`

- Objectif : empreinte par (renderer, géométrie, palette), comparée à l'octet.
- Critères :
  - [ ] le fichier est **nouveau** (ne pas toucher `strength_baseline.json`, qui ne couvre que les
        algorithmes) ;
  - [ ] `tests/test_render_baseline.py` échoue avec un message nommant la mécanique si un digest
        change.
- Dépend de : 3.1

---

## Vague 4 — Panneau partagé dans les fenêtres

**Objectif** : le critère D1 est tenu — les mécaniques se choisissent à la souris.
**Critère de réussite** : changer de renderer dans la fenêtre change le rendu, et le preset
sauvegardé le conserve.

### 4.1 Dock Renderer dans Dither

- Objectif : brancher `lattice.ui.RendererPanel` dans `modes/dither/ui/main_window.py`, style
  persisté dans `spec.renderer_style`.
- Critères :
  - [ ] en offscreen, sélectionner `placed` change le rendu affiché ;
  - [ ] sauver puis recharger le preset restitue `renderer.name` et `renderer.style` ;
  - [ ] `tests/test_ui_no_duplicates.py` vert.
- Dépend de : 1.2, 3.1
- Risque : moyen — la fenêtre tient sur un écran de portable (commit `f6508d1`), le dock doit
  rester dans la limite

### 4.2 Sélecteur dans Glitch

- Objectif : exposer le même panneau, défaut `pixel`.
- Critères :
  - [ ] `tests/test_glitch_app.py` vert ;
  - [ ] un preset glitch existant se recharge avec `pixel` sans changement de rendu (digest).
- Dépend de : 4.1

### 4.3 `tests/test_ui_renderer_panel.py`

- Objectif : un test unique pour le panneau partagé, valable pour les trois fenêtres.
- Critères :
  - [ ] le test paramètre la fenêtre et le renderer, et vérifie les trois.

---

## Vague 5 — Renderer `stroke` (ruban et tube ombré)

**Objectif** : l'ombrage de cylindre du document, sur un ruban.
**Critère de réussite** : la rampe de bandes est reproduite au chiffre près et visible dans un
preset.

### 5.1 `lattice/stroke.py`

- Objectif : ruban (deux offsets perpendiculaires), profil de largeur (constante, linéaire,
  inverse), 7 types de trait dont zigzag et vague, 6 profils de point dont la sinusoïde surélevée,
  N bandes, éclairage `sin(atan2(dy,dx) + (180 − light)/180·π)`.
- Critères :
  - [ ] N = 40, `lightDirection` donné → rampe 0,20…1,16 avec le pic sur la bande 33 ;
  - [ ] `dotType 6` vaut `0,5 − 0,5·cos(2πx/L)` (test à trois abscisses) ;
  - [ ] aucune dépendance Qt.
- Dépend de : —
- Coût : ~200 lignes, 2 fichiers
- Risque : moyen — le pic non centré est le détail qui fait le volume, et le premier à rater

### 5.2 `lattice/renderers/stroke.py` + options + 2 presets

- Objectif : renderer `stroke` (tube et ligne décorative), options `bands`, `light_direction`,
  `pipe_color`, `blur_edge`, `reverse_color`.
- Critères :
  - [ ] `list_renderers()` contient `stroke` ;
  - [ ] un preset tube et un preset ligne rendent en CLI ;
  - [ ] digest ajouté au fichier de la tâche 3.4.
- Dépend de : 5.1, 3.4

---

## Vague 6 — Les quatre effets

**Objectif** : echo, tuile miroir, wipe et déplacement par carte dérivée.
**Critère de réussite** : les quatre apparaissent seuls dans les menus des fenêtres, avec masque et
seed, et passent `check_contract.py`.

Tâches parallélisables (fichiers distincts, aucun conflit) : 6.1, 6.2, 6.3, 6.4.

### 6.1 `lattice/effects/echo.py`
- Objectif : `alpha_i = (1 − decay)^i`, positions décalées, fondu vers la couleur de fond.
- Critères :
  - [ ] `count = 1` est l'identité ;
  - [ ] même seed → mêmes octets ;
  - [ ] `check_contract.py` vert.
- Coût : ~120 lignes

### 6.2 `lattice/effects/tile_mirror.py`
- Objectif : tuile avec miroir obligatoire et phase.
- Critères :
  - [ ] une image dont la période divise la taille est inchangée ;
  - [ ] `phase = 0` et `mirror = false` redonnent l'entrée.

### 6.3 `lattice/effects/wipe.py`
- Objectif : `alpha = clamp((progress − proj(x,y,θ))/feather, 0, 1)`.
- Critères :
  - [ ] `progress = 0` → image intacte, `progress = 1` → couleur partout (un fondu directionnel, pas une révélation : elle appartient à l'animation d'un changement de mode) ;
  - [ ] `feather = 0` donne un front net (test sur deux pixels voisins).

### 6.4 `lattice/effects/cell_displace.py`
- Objectif : quantifier en `cells`, dériver la luminance moyenne, déplacer par la carte.
- Critères :
  - [ ] `blend = 0` est l'identité exacte ;
  - [ ] `cells` décroissant de 200 à 1 réduit la déformation (test de monotonie sur deux valeurs).

### 6.5 Presets et digests
- Objectif : quatre presets glitch, quatre digests.
- Critères :
  - [ ] chaque preset se rend en CLI ;
  - [ ] chaque effet porte un masque dans un preset et le rendu change.

---

## Vague 7 — Boucle, doc, planche

**Objectif** : ce qui rend le lot présentable.
**Critère de réussite** : deux GIF lisibles, README à jour, planche contact régénérée.

### 7.1 Axes d'animation (si nécessaire)
- Objectif : ajouter `progress` et `phase` **seulement si** l'axe `param` ne suffit pas.
- Critères :
  - [ ] `axes.AXES` est la seule source, CLI et dialogue d'export comprises ;
  - [ ] `tests/test_animation_loop.py` couvre les nouveaux axes ;
  - [ ] palette stable sur la boucle (aucun scintillement).
- Dépend de : 6.x

### 7.2 Documentation
- Objectif : deux GIF dans `docs/`, README (sections mécaniques et placements), `presets/placement/README.md`.
- Critères :
  - [ ] la phrase « 12 presets, quatre par mode » reste vraie ou est corrigée ;
  - [ ] `tools/contact_sheet.py` régénéré et committé.

---

## Vague 8 — Livraison 1.1.0

- Objectif : version et preuve finale.
- Critères :
  - [ ] `pyproject.toml`, `lattice/__init__.py`, `tools/check_versions.py` et la constante de test
        disent 1.1.0 ;
  - [ ] `README.md` décrit l'état réel (pas l'état espéré) ;
  - [ ] suite complète verte, `ruff` propre, `check_contract.py` vert, `tools/smoke_install.py` vert ;
  - [ ] **aucun tag, aucun binaire** sans accord explicite.
- Dépend de : toutes
