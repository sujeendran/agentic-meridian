"""Project-specific recipes are opt-in and remain available to projects that already use them."""
from types import SimpleNamespace

import pytest

from meridian_app import recipes
from meridian_app.recipes import RecipeDef
from meridian_app.tests.helpers import make_synthetic_package
from meridian_app.tests.live_server import live_server


@pytest.fixture
def client_recipe(monkeypatch):
    recipe = RecipeDef(name="example_recipe", description="Synthetic test recipe", inputs=[],
                       fn=lambda *args, **kwargs: [], client="Example org")
    monkeypatch.setattr(recipes, "RECIPES", {recipe.name: recipe})
    return recipe


def test_available_rule():
    pool = {"general": SimpleNamespace(client=None), "acme": SimpleNamespace(client="Acme")}
    assert set(recipes.available(set(), set(), pool)) == {"general"}
    assert set(recipes.available({"acme"}, set(), pool)) == {"general", "acme"}  # project built with it
    assert set(recipes.available(set(), {"acme"}, pool)) == {"general", "acme"}  # install enables it


def test_no_project_data_recipes_are_registered_by_default():
    assert recipes.RECIPES == {}


def test_new_project_does_not_see_project_recipe(monkeypatch, tmp_path, client_recipe):
    monkeypatch.delenv("MERIDIAN_APP_RECIPES", raising=False)
    with live_server(monkeypatch) as env:
        pid = env.action(None, "create_project", {"name": "fresh"})["id"]
        assert env.action(pid, "list_recipes") == []
        r = env.http.post(f"/api/projects/{pid}/actions/run_recipe",
                          json={"recipe": client_recipe.name, "files": []})
        assert r.status_code == 404 and "for this project" in r.text

        # A project whose packages came from the recipe keeps access to it.
        pkg = make_synthetic_package(tmp_path)
        pkg.meta.recipe = client_recipe.name
        env.app.state.store.register_package(pid, pkg)
        assert [x["name"] for x in env.action(pid, "list_recipes")] == [client_recipe.name]


def test_install_can_enable_project_recipe(monkeypatch, client_recipe):
    monkeypatch.setenv("MERIDIAN_APP_RECIPES", client_recipe.name)
    with live_server(monkeypatch) as env:
        pid = env.action(None, "create_project", {"name": "fresh"})["id"]
        assert [x["name"] for x in env.action(pid, "list_recipes")] == [client_recipe.name]
