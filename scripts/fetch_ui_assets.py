"""Download the page styling (Bootstrap + icons) into web/static/vendor so the portal looks right offline.
Run once while you have internet:  python scripts/fetch_ui_assets.py
After that the templates use the local copies automatically. Commit web/static/vendor so teammates get them too."""
import pathlib
import urllib.request

VENDOR = pathlib.Path(__file__).resolve().parent.parent / "web" / "static" / "vendor"
FILES = {
    "bootstrap.min.css": "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css",
    "bootstrap.bundle.min.js": "https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js",
    "bootstrap-icons.min.css": "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css",
    "fonts/bootstrap-icons.woff2": "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff2",
    "fonts/bootstrap-icons.woff": "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/fonts/bootstrap-icons.woff",
}

for name, url in FILES.items():
    target = VENDOR / name
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=60) as r:
        target.write_bytes(r.read())
    print(f"saved {target.relative_to(VENDOR.parent.parent.parent)} ({target.stat().st_size // 1024} KB)")
print("Done. The portal now works without internet.")
