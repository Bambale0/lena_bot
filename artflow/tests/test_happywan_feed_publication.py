import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from db.models import GenerationStatus
from api.happywan_feed import source_recipe


def source(**extra):
    recipe = dict(model="happywan", scenario="reference", duration=5, resolution="720p",
                  prompt="secret", image_urls=["https://private.example/test.jpg"])
    return SimpleNamespace(model="happywan", status=GenerationStatus.done, result_url="output",
                           user_id=7, input_params=json.dumps(dict(happywan_recipe=recipe, **extra)))


def test_projection():
    recipe = source_recipe(source(), 7)
    assert recipe.public()["slots"][0]["replaceable"]
    assert "secret" not in str(recipe.public())
    assert "private" not in str(recipe.model_dump())


@pytest.mark.parametrize("record,actor", [(source(), 8), (source(hidden_prompt=True), 7),
                                          (source(happywan_curated={}), 7)])
def test_no_implicit_grant(record, actor):
    with pytest.raises(HTTPException):
        source_recipe(record, actor)
