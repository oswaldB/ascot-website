# Ascot Formations static snapshot

This repository contains a crawler for making a local snapshot of the public site at https://ascot-formations.com/.

This is a reconstruction from the published website, not Ascot's original authoring source. Public HTML pages and same-origin assets are fetched into a static folder. Forms and external services may not work in the snapshot.

## Run locally

Requires Python 3.10+.

```powershell
python scrape_site.py --output ascot-site-copy
```

Open `ascot-site-copy/index.html` in a browser. The crawler stays on the Ascot domain, uses a short delay between requests, and writes a README with the captured page/resource counts and any failures.

A GitHub Actions workflow also builds a downloadable ZIP on pushes to `main` and on manual workflow runs.
