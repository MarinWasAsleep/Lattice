# Livraison 1.1.0 — reçu

Version : **1.1.0**, épinglée dans `pyproject.toml`, `lattice/__init__.py`, les trois
`lattice/modes/*/__init__.py`, `tools/check_versions.py`, la constante de `tests/test_one_app.py` et les
deux fichiers de `build/manifests/`. `grep -rn "1\.0\.1" --include=*.py --include=*.toml --include=*.json .`
(hors `.venv`, `build/pyinstaller`, `dist`) ne rend plus rien : aucun reste, pas même historique.

## Gates, rejoués le 2026-12-01 depuis la racine

```
$ .venv/bin/python -m ruff check lattice tests
All checks passed!                                        exit 0

$ .venv/bin/python -m pytest -q
2537 passed, 2 skipped in 53.85s (0:00:53)                exit 0

$ .venv/bin/python tools/check_contract.py
contract OK                                               exit 0

$ .venv/bin/python tools/capture_render_baseline.py
unchanged: 17 digests                                     exit 0

$ .venv/bin/python tools/check_versions.py
lattice          1.1.0
fingerprint       17fd723b1c389991
VERSION CHECK OK                                          exit 0

$ .venv/bin/python tools/smoke_install.py
cli/gui/image x dither/glyph/glitch : 9 lignes OK
SMOKE OK                                                  exit 0
```

`tools/smoke_install.py` était cassé avant ce lot : il lançait encore `python -m
lattice_dither|glyph|glitch` et `lattice_<app>.window`, paquets supprimés par la réunification 6059277.
Il lit désormais les points d'entrée déclarés dans `pyproject.toml` et la table `build_mode_window` du
paquet, donc il ne redit plus la disposition du code. Réparé dans ce lot, et vérifié mordant : un
point d'entrée faux rend `SMOKE FAILED (3)`.

## Contenu de la release

- **Renderers** : `placed` (la trame sort de la grille, palette tenue) et `stroke` (ruban et tube,
  ombrage analytique par bandes) — 10 renderers au total.
- **Effets** : `echo`, `tile_mirror`, `wipe`, `cell_displace` — 21 effets au total.
- **Presets** : 5 de placement (`presets/placement/`), 2 de trait (`presets/stroke/`), 5 d'effet
  (`presets/effects/`), vérifiables à la main.
- **Interface** : la table d'options et le panneau Renderer quittent Glyph et servent les trois fenêtres.
- **Outillage** : `tools/capture_render_baseline.py` et son relevé `tests/data/render_baseline.json`
  (17 digests), plus les tests de placement, de trait, d'effets et de panneau.

## Ni tag ni binaire

Aucun tag et aucun binaire n'ont été produits : D7 exige l'accord explicite de l'utilisateur avant l'un
comme avant l'autre. Les deux manifests de `build/manifests/` portent 1.1.0 et l'empreinte de la source
1.1.0 : ils décrivent la version de code, pas un binaire neuf ; `dist/` garde les exécutables du
21 novembre, et `--emit-manifest` les remettra d'aplomb au premier vrai build.
