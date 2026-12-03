"""Validate MCP Registry metadata against the official JSON Schema.

Also enforce consistency between server.json and the published Python package
manifest so registry metadata cannot silently drift from the installable artifact.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path
from urllib.request import urlopen

from jsonschema import Draft7Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_URL = (
    "https://static.modelcontextprotocol.io/schemas/"
    "2025-12-11/server.schema.json"
)


def main() -> None:
    metadata = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    with urlopen(SCHEMA_URL, timeout=20) as response:
        schema = json.load(response)

    validator = Draft7Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(metadata), key=lambda error: list(error.path))
    if errors:
        details = "\n".join(
            f"- {'/'.join(map(str, error.path)) or '<root>'}: {error.message}"
            for error in errors
        )
        raise SystemExit(f"server.json does not match the official MCP schema:\n{details}")

    with (ROOT / "sdk/python/pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]

    version = project["version"]
    package = metadata["packages"][0]
    assert metadata["version"] == version, "server.json version differs from pyproject.toml"
    assert package["version"] == version, "PyPI package version differs from project version"
    assert package["registryType"] == "pypi"
    assert package["identifier"] == project["name"]
    assert package["transport"]["type"] == "stdio"
    assert package["runtimeHint"] == "uvx"

    install_args = {
        item.get("name"): item.get("value")
        for item in package.get("runtimeArguments", [])
        if item.get("type") == "named"
    }
    assert install_args.get("--python") == "3.11"
    assert install_args.get("--from") == f"{project['name']}[mcp]=={version}"

    environment = {
        item["name"]: item for item in package.get("environmentVariables", [])
    }
    api_key = environment.get("SYNAPSE_API_KEY")
    assert api_key and api_key.get("isRequired") is True
    assert api_key.get("isSecret") is True

    print(
        f"Validated server.json against the official MCP schema; "
        f"PyPI package metadata is consistent at version {version}."
    )


if __name__ == "__main__":
    main()
