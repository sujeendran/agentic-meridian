"""Recipe registry: deterministic scripts that turn uploaded files into DataPackages.

A recipe's `fn(files, *, project_id, packages_dir)` gets the uploaded files by input
role (see `RecipeDef.inputs`), writes packages with `core.datapkg.save_package` and
returns them. Recipes run in the CPU job worker, never on the event loop.

Recipes written for one client's files (`client` set) are opt-in: a project sees one only
when it already has packages built with it, or when this install lists it in
MERIDIAN_APP_RECIPES (see `available`). New projects never get another client's recipe.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from meridian_app.core.datapkg import DataPackage

RecipeFn = Callable[..., list[DataPackage]]  # (files: dict[str, Path], *, project_id, packages_dir)


@dataclass(frozen=True)
class RecipeDef:
    name: str
    description: str
    inputs: list[str]  # file roles the recipe needs, e.g. ["model_data", "dictionary"]
    fn: RecipeFn
    client: str | None = None  # set for recipes written for one client's files: opt-in

    def run(self, files: dict[str, Path], *, project_id: str, packages_dir: Path) -> list[DataPackage]:
        missing = [r for r in self.inputs if r not in files]
        if missing:
            raise ValueError(f"recipe {self.name} needs files for: {', '.join(missing)}")
        return self.fn({k: Path(v) for k, v in files.items()}, project_id=project_id,
                       packages_dir=Path(packages_dir))


RECIPES: dict[str, RecipeDef] = {}


def available(used: set[str], enabled: set[str], recipes: dict | None = None) -> dict:
    """The recipes a project may use: general ones, plus client recipes it already used
    (`used`: recipe names on its packages) or that this install enables (`enabled`)."""
    pool = RECIPES if recipes is None else recipes
    return {name: r for name, r in pool.items()
            if getattr(r, "client", None) is None or name in used or name in enabled}
