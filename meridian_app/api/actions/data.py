"""Data actions: recipes and data packages."""
from collections import Counter

from pydantic import BaseModel, Field

from meridian_app.api.actions.jobs import submit_job
from meridian_app.api.registry import ActionContext, ActionError, JobHandle, action
from meridian_app.store.models import PackageStatusOut
from meridian_app.core.datapkg import (
    DataPackage,
    PackageMeta,
    ValidationReport,
    VariableDef,
)


def _recipes(ctx: ActionContext) -> dict:
    """The recipes this project may use (client-specific ones are opt-in; see recipes.available)."""
    from meridian_app import recipes, settings  # imported lazily: recipes pull in pandas readers
    used = {m.recipe for m in ctx.store.list_packages(ctx.require_project()) if m.recipe}
    return recipes.available(used, settings.enabled_recipes(), getattr(recipes, "RECIPES", {}))


class RecipeOut(BaseModel):
    name: str
    description: str = ""
    inputs: list[str] = Field(default_factory=list, description="File roles the recipe needs")


class RecipeFile(BaseModel):
    role: str = Field(description="Recipe input role, e.g. 'model_data'")
    file_id: int = Field(description="Uploaded file id (list_files)")


class RunRecipeIn(BaseModel):
    recipe: str
    files: list[RecipeFile]


class PackageSummary(PackageMeta):
    roles: dict[str, int] = Field(default_factory=dict, description="Variable count per role")
    n_errors: int = 0
    n_warnings: int = 0
    status: str = Field("approved", description="draft | approved | rejected (drafts need the "
                        "user's approval before configs can use them)")
    source: str = Field("legacy", description="recipe | import | agent | edit | legacy")
    reproducible: bool | None = None


class GetPackageIn(BaseModel):
    package_id: str
    include_dictionary: bool = True
    include_validation: bool = True


class PackageDetail(BaseModel):
    summary: PackageSummary
    validation_ok: bool
    dictionary: list[VariableDef] | None = None
    validation: ValidationReport | None = None


def package_summary(pkg: DataPackage, status: PackageStatusOut | None = None) -> PackageSummary:
    issues = Counter(i.severity for i in pkg.validation.issues)
    st = status or PackageStatusOut(package_id=pkg.meta.id)
    return PackageSummary(**pkg.meta.model_dump(),
                          roles=dict(Counter(v.role for v in pkg.dictionary)),
                          n_errors=issues["error"], n_warnings=issues["warning"],
                          status=st.status, source=st.source, reproducible=st.reproducible)


def require_usable(ctx: ActionContext, package_id: str) -> None:
    """ActionError unless the package is approved (drafts and rejected packages can't be used)."""
    st = ctx.store.package_status(ctx.require_project(), package_id)
    if st.status == "draft":
        raise ActionError(f"package {package_id} is a draft: the user must approve it first "
                          "(approve_package, or Approve in the Data view)")
    if st.status == "rejected":
        raise ActionError(f"package {package_id} was rejected" + (f": {st.note}" if st.note else ""))


@action()
def list_recipes(ctx: ActionContext) -> list[RecipeOut]:
    """List the data-prep recipes this project can use and the file roles each one needs.
    Usually empty: most data comes in through the import wizard or the data-prep agent."""
    return [RecipeOut(name=name, description=r.description, inputs=list(r.inputs))
            for name, r in _recipes(ctx).items()]


@action(mode="job")
def run_recipe(ctx: ActionContext, inp: RunRecipeIn) -> JobHandle:
    """Build data packages from uploaded files with a recipe (background CPU job).

    `files` maps each recipe input role to an uploaded file id.
    """
    pid = ctx.require_project()
    recipe = _recipes(ctx).get(inp.recipe)
    if recipe is None:
        raise ActionError(f"unknown recipe {inp.recipe!r} for this project; see list_recipes", 404)
    roles = [f.role for f in inp.files]
    unknown = sorted(set(roles) - set(recipe.inputs))
    missing = [r for r in recipe.inputs if r not in roles]
    if unknown or missing or len(roles) != len(set(roles)):
        raise ActionError(f"recipe {inp.recipe} needs exactly one file per role "
                          f"{list(recipe.inputs)} (missing {missing}, unknown {unknown})")
    files = {f.role: ctx.store.get_file(pid, f.file_id).path for f in inp.files}
    return submit_job(ctx, "recipe", {"recipe": inp.recipe, "files": files,
                                      "packages_dir": str(ctx.store.packages_dir(pid))})


@action()
def list_packages(ctx: ActionContext) -> list[PackageSummary]:
    """List the project's data packages with variable counts and validation issue counts."""
    pid = ctx.require_project()
    statuses = ctx.store.package_statuses(pid)
    return [package_summary(ctx.store.get_package(pid, m.id), statuses.get(m.id))
            for m in ctx.store.list_packages(pid)]


@action()
def get_package(ctx: ActionContext, inp: GetPackageIn) -> PackageDetail:
    """Get a data package: summary, and optionally its dictionary and validation report."""
    pid = ctx.require_project()
    pkg = ctx.store.get_package(pid, inp.package_id)
    return PackageDetail(summary=package_summary(pkg, ctx.store.package_status(pid, pkg.meta.id)), validation_ok=pkg.validation.ok,
                         dictionary=pkg.dictionary if inp.include_dictionary else None,
                         validation=pkg.validation if inp.include_validation else None)
