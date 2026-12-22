"""Publish optional Langfuse blocks and resolve exact versions for experiments."""
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from .prompts import PROMPT_BLOCKS


class _PinnedPrompt(BaseModel):
    model_config = ConfigDict(strict=True)
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    version: int = Field(ge=1)


_PROMPT_MANIFEST = TypeAdapter(Annotated[dict[str, _PinnedPrompt], Field(min_length=1)])


def prompt_block_hashes(overrides=None):
    return {name: sha256(body.encode()).hexdigest()
            for name, body in sorted((PROMPT_BLOCKS | (overrides or {})).items())}


def load_prompt_manifest(path, *, client=None):
    if path is None:
        return {}, {}
    entries = _PROMPT_MANIFEST.validate_json(Path(path).read_bytes())
    if not entries.keys() <= PROMPT_BLOCKS.keys():
        raise ValueError("The manifest must map known Restoka blocks to Langfuse versions")
    if client is None:
        from langfuse import Langfuse

        client = Langfuse(tracing_enabled=False)
    overrides = {}
    versions = {}
    for block, entry in sorted(entries.items()):
        prompt = client.get_prompt(entry.name, version=entry.version, type="text")
        if prompt.version != entry.version or not isinstance(prompt.prompt, str) or not prompt.prompt.strip():
            raise ValueError(f"Langfuse returned an unexpected prompt for {block}")
        overrides[block] = prompt.prompt
        versions[block] = entry.model_dump()
    hashes = prompt_block_hashes(overrides)
    fingerprint = sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    return overrides, {"version": f"langfuse:{fingerprint}", "versions": versions, "block_sha256": hashes}


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Загрузить блоки Restoka в настроенный проект Langfuse")
    parser.add_argument("--publish", type=Path, required=True, help="Новый файл с версиями блоков")
    parser.add_argument("--prefix", default="restoka")
    args = parser.parse_args()
    if args.publish.exists():
        parser.error("Файл версий уже существует")
    from langfuse import Langfuse

    client = Langfuse(tracing_enabled=False)
    manifest = {}
    for key, body in PROMPT_BLOCKS.items():
        name = f"{args.prefix}/{key}"
        prompt = client.create_prompt(name=name, type="text", prompt=body, labels=[])
        manifest[key] = {"name": name, "version": prompt.version}
    with args.publish.open("x", encoding="utf-8") as output:
        json.dump(manifest, output, ensure_ascii=False, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()
