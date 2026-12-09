"""Multi-file OpenAPI 3.0 YAML loader and $ref bundler."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

def _resolve_default_openapi_path() -> Path:
    """Locate `openapi/openapi.yaml` in editable repo checkout or installed wheel."""
    repo_candidate = Path(__file__).resolve().parents[2] / "openapi" / "openapi.yaml"
    if repo_candidate.is_file():
        return repo_candidate
    bundled_candidate = Path(__file__).resolve().parent / "openapi" / "openapi.yaml"
    if bundled_candidate.is_file():
        return bundled_candidate
    return repo_candidate


DEFAULT_OPENAPI_PATH = _resolve_default_openapi_path()

_COMPONENT_DIR_SECTIONS = {
    "schemas": "schemas",
    "parameters": "parameters",
    "responses": "responses",
    "requestBodies": "requestBodies",
    "headers": "headers",
    "examples": "examples",
    "securitySchemes": "securitySchemes",
}


def _infer_component_section(target_file: Path) -> str | None:
    """Infer the OpenAPI `components` subsection for an external component file."""
    for part in reversed(target_file.parts):
        if part in _COMPONENT_DIR_SECTIONS:
            return _COMPONENT_DIR_SECTIONS[part]
    return _COMPONENT_DIR_SECTIONS.get(target_file.stem)


def _decode_pointer_segment(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def _extract_fragment(doc: Any, fragment: str) -> Any:
    current = doc
    for raw_part in fragment.lstrip("/").split("/"):
        if not raw_part:
            continue
        part = _decode_pointer_segment(raw_part)
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list):
            current = current[int(part)]
        else:
            raise KeyError(f"JSON Pointer '#/{fragment.lstrip('/')}' not found")
    return current


def load_openapi_spec(entry_path: Path | str | None = None) -> dict[str, Any]:
    """Load a multi-file OpenAPI 3.0 YAML specification into a single self-contained dict.

    - Path-item file `$ref`s (e.g. `./paths/initACC.yaml`) are resolved inline.
    - Component `$ref`s (e.g. `../components/schemas/common.yaml#/SemesterInfo` or
      same-file `#/SelectedCourse` inside external schema files) are hoisted into
      the root `components` object and rewritten to `#/components/<section>/<name>`.
    """
    root_file = Path(entry_path or DEFAULT_OPENAPI_PATH).resolve()
    if not root_file.is_file():
        raise FileNotFoundError(f"OpenAPI entry file not found: {root_file}")

    file_cache: dict[Path, Any] = {}

    def read_yaml(path: Path) -> Any:
        resolved = path.resolve()
        if resolved not in file_cache:
            with resolved.open("r", encoding="utf-8") as fh:
                file_cache[resolved] = yaml.safe_load(fh)
        return file_cache[resolved]

    root_doc = deepcopy(read_yaml(root_file))
    if not isinstance(root_doc, dict):
        raise ValueError(f"OpenAPI entry document must be a mapping: {root_file}")

    components: dict[str, dict[str, Any]] = root_doc.setdefault("components", {})
    hoisted: set[tuple[str, str]] = set()

    def resolve_node(node: Any, current_file: Path) -> Any:
        if isinstance(node, list):
            return [resolve_node(item, current_file) for item in node]

        if not isinstance(node, dict):
            return node

        ref = node.get("$ref")
        if isinstance(ref, str):
            # Already an internal root reference (e.g. `#/components/...`)
            if ref.startswith("#/") and current_file == root_file:
                return dict(node)

            file_part, _, fragment = ref.partition("#")
            target_file = (
                (current_file.parent / file_part).resolve()
                if file_part
                else current_file
            )
            target_doc = read_yaml(target_file)

            # Whole-file reference (such as path items in `./paths/*.yaml`)
            if not fragment:
                return resolve_node(deepcopy(target_doc), target_file)

            target_value = _extract_fragment(target_doc, fragment)
            section = _infer_component_section(target_file)
            segments = [
                _decode_pointer_segment(seg)
                for seg in fragment.lstrip("/").split("/")
                if seg
            ]

            if section and len(segments) == 1:
                comp_name = segments[0]
                key = (section, comp_name)
                if key not in hoisted:
                    hoisted.add(key)
                    section_map = components.setdefault(section, {})
                    section_map[comp_name] = resolve_node(
                        deepcopy(target_value), target_file
                    )
                return {"$ref": f"#/components/{section}/{comp_name}"}

            return resolve_node(deepcopy(target_value), target_file)

        return {k: resolve_node(v, current_file) for k, v in node.items()}

    return resolve_node(root_doc, root_file)
