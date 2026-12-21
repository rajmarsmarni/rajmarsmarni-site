# rajmarsmarni-site

The pages of [rajmarsmarni.com](https://rajmarsmarni.com), and the Kubernetes manifests that serve them.

Author: Raj Mars Marni

| Path | What |
| --- | --- |
| `site/` | The pages, exactly as published |
| `MANIFEST`, `SHA256SUMS` | The version, and a checksum for every file in `site/` |
| `tools/render.py`, `tools/site.json` | Write `deploy/` from `site/`: plain manifests, no templating |
| `deploy/` | What runs: the namespace `rajmarsmarni`, the pages in ConfigMaps, nginx with its security headers, its Service and the routes for rajmarsmarni.com and www.rajmarsmarni.com |

`deploy/` is never edited by hand: `python3 tools/render.py` writes it, and `python3 tools/render.py --check` confirms it matches `site/`.
