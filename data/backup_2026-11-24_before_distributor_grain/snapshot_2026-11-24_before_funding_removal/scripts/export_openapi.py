"""
Exports the API contract for the API team:

    docs/api/openapi.json   OpenAPI 3 spec (import into Postman, Insomnia, code generators)
    docs/api/swagger.html   stand-alone Swagger page (spec embedded; open in a browser, no server needed to read)

Run from the project root:  .venv\\Scripts\\python scripts\\export_openapi.py [server_url]
"Try it out" in the stand-alone page calls server_url (default http://localhost:8000). Opened as a local
file, the page's origin is "null": the server must allow it with CORS_ALLOW_ORIGINS=null in .env. The live
page http://<server>/docs needs no CORS setting.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.main import app  # noqa: E402  (building the spec does not start the app or touch the database)

SWAGGER_VERSION = "5.17.14"
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>AMD Sales Planning Chatbot API</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@{v}/swagger-ui.css">
<style>body{{margin:0;background:#fff}} .topbar{{display:none}}</style>
</head>
<body>
<div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@{v}/swagger-ui-bundle.js"></script>
<script>
const spec = {spec};
window.ui = SwaggerUIBundle({{spec, dom_id: "#swagger-ui", docExpansion: "list", defaultModelsExpandDepth: 0,
                             displayRequestDuration: true, tryItOutEnabled: true}});
</script>
</body>
</html>
"""


def main(server_url: str = "http://localhost:8000") -> None:
    spec = app.openapi()
    spec["servers"] = [{"url": "{server}", "description": "Orchestrator server (edit to point at your environment)",
                        "variables": {"server": {"default": server_url.rstrip("/")}}}]
    out = ROOT / "docs" / "api"
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(spec, indent=2, ensure_ascii=False)
    (out / "openapi.json").write_text(text, encoding="utf-8")
    (out / "swagger.html").write_text(PAGE.format(v=SWAGGER_VERSION, spec=text.replace("</", "<\\/")), encoding="utf-8")
    print(f"{len(spec['paths'])} paths -> {out / 'openapi.json'} and {out / 'swagger.html'}")


if __name__ == "__main__":
    main(*sys.argv[1:2])
