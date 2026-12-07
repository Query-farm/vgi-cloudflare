"""Prose-only enums survive generation, publish choices, and retain the unset default."""

from typing import get_type_hints

import pytest

from tools.generate_resources import QUERY_CHOICES, Spec, build_descriptor
from vgi_cloudflare.generated import GENERATED_RESOURCES
from vgi_cloudflare.runtime import make_lateral_list_function


@pytest.mark.parametrize("key, choices", QUERY_CHOICES.items())
def test_documented_query_choices(key: tuple[str, str], choices: tuple[str, ...]) -> None:
    path, name = key
    operation = {
        "parameters": [{"in": "query", "name": name, "schema": {"type": "string"}}],
        "responses": {
            "200": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "result": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {"id": {"type": "string"}},
                                    },
                                }
                            },
                        }
                    }
                }
            }
        },
    }
    generated = build_descriptor(Spec({}), path, operation)
    assert generated is not None
    assert generated["query_params"][0]["choices"] == list(choices)

    # An explicit enum in a future upstream spec supersedes the curated fallback.
    operation["parameters"][0]["schema"]["enum"] = ["future"]
    regenerated = build_descriptor(Spec({}), path, operation)
    assert regenerated is not None
    assert regenerated["query_params"][0]["choices"] == ["future"]

    descriptor = next(d for d in GENERATED_RESOURCES if d.path == path)
    fn = make_lateral_list_function(descriptor)
    arg = get_type_hints(fn.FunctionArguments, include_extras=True)[name].__metadata__[0]
    assert arg.choices == [*choices, ""]
    assert arg.default == ""
