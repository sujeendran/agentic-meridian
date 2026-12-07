"""Write the app's OpenAPI schema (input for openapi-typescript).

    python -m meridian_app.api.openapi_dump [meridian_app/frontend/openapi.json]
"""
import json
import sys
from pathlib import Path

from meridian_app import settings

DEFAULT_OUT = settings.APP_DIR / "frontend" / "openapi.json"


def dump(out: Path = DEFAULT_OUT) -> Path:
    from meridian_app.api.main import create_app
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(create_app().openapi(), indent=2) + "\n")
    return out


if __name__ == "__main__":
    print(dump(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT))
