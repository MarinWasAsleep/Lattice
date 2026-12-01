# Glossaire

Le vocabulaire de Lattice, tel qu'il est employé dans les décisions et dans le code. Un glossaire,
pas une spec : aucun plan, aucun détail d'implémentation.

| Terme | Sens dans ce projet | Où il vit |
|---|---|---|
| **moteur** | tout ce qui vit sous `lattice/` hors `lattice/modes/` : registre, pipeline, renderers, effets, palettes, preset, animation | `lattice/` |
| **mode** | une des trois applications (Dither, Glyph, Glitch), qui partagent le moteur | `lattice/modes/` |
| **pipeline** | les douze étapes normatives qui transforment une image source en image tramée | `lattice/pipeline.py` |
| **spec** (`PipelineSpec`) | description complète et sérialisable d'un rendu ; le contrat qu'on ne modifie pas dans ce lot | `lattice/pipeline.py` |
| **preset v3** | le fichier JSON d'un rendu, partagé par les trois modes | `lattice/preset.py` |
| **`renderer.style`** | objet libre du preset, seul véhicule autorisé des réglages propres à un renderer | `lattice/preset.py` |
| **renderer** | ce qui dessine une grille quantifiée ; choix du renderer décidé par le pipeline | `lattice/cell.py`, `lattice/renderers/` |
| **`CellGrid`** | la grille quantifiée : index de palette, couverture, luma, échantillons, sous-index | `lattice/cell.py` |
| **`OptionSpec`** | description d'un réglage propre à un renderer, qui alimente le formulaire | `lattice/renderers/options.py` |
| **`ParamSpec`** | description d'un paramètre d'algorithme ou d'effet, avec bornes et défaut | `lattice/types.py` |
| **registre** | `AlgorithmInfo` / `EffectInfo` et les décorateurs qui les enregistrent ; source unique de l'UI | `lattice/registry.py` |
| **mécanique** | un algorithme réutilisable extrait du corpus, indépendant de son emballage d'origine | ce dépôt, `MECANIQUES.md` |
| **placement** | position, angle et échelle d'une instance, calculés sans dessin | `lattice/placement.py` |
| **instance** | une copie du motif posée par une géométrie de placement | `lattice/placement.py` |
| **géométrie** | une famille de placement nommée : `spiral`, `brick`, `weave`, `phyllotaxis`, `path` | `lattice/placement.py` |
| **ruban** | bande construite en offsetant un chemin de part et d'autre de sa normale | `lattice/stroke.py` |
| **bande** | une des N sous-bandes d'un ruban, qui porte une valeur d'éclairage | `lattice/stroke.py` |
| **tube** | ruban rempli de bandes concentriques, avec reflet non centré | `lattice/renderers/stroke.py` |
| **effet** | transformation d'image enregistrée, avec paramètres et masque optionnel | `lattice/effects/` |
| **masque** | plan de pondération appliqué à un effet ; appliqué par le mode, pas par le pipeline | `lattice/mask.py` |
| **seed / graine** | entier qui rend un rendu reproductible ; chaque module peut avoir le sien | `lattice/seed.py` |
| **digest** | empreinte SHA d'un rendu, comparée à une valeur committée | `tests/data/render_baseline.json` |
| **palette** | liste de couleurs que le tramage a le droit d'employer | `lattice/palettes/` |
| **trame** | le résultat d'un tramage ; ce que l'œil voit | — |
| **glyphe** | caractère ou bloc qui remplace une cellule | `lattice/renderers/glyph_*.py` |
| **axe d'animation** | le paramètre qu'une boucle fait varier d'une image à l'autre | `lattice/axes.py` |
| **gate** | vérification obligatoire avant de considérer une vague livrée | `tools/`, `.github/workflows/build.yml` |
| **vague** | un lot de tâches qui se termine livrable : tests verts, gate passé, preset vérifiable | `docs/grill/lattice-mecaniques-taches.md` |
