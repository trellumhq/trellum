"""The versioned marker for an initialized Trellum project."""

import yaml

FILENAME = "trellum.yaml"
INITIAL_MANIFEST = "schema_version: 1\n"
MAX_MANIFEST_BYTES = 16_384


def valid_manifest(text: str, *, reports_dir: str = "reports") -> bool:
    """Identify a supported manifest without using filenames as evidence."""
    if len(text.encode("utf-8")) > MAX_MANIFEST_BYTES:
        return False
    try:
        # Inspect the values as scalar nodes without constructing nested objects.
        document = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return False
    if not isinstance(document, yaml.MappingNode) or document.tag != "tag:yaml.org,2002:map":
        return False
    versions = [
        value for key, value in document.value
        if isinstance(key, yaml.ScalarNode) and key.value == "schema_version"
    ]
    paths = [
        value for key, value in document.value
        if isinstance(key, yaml.ScalarNode) and key.value == "reports_path"
    ]
    path_matches = not paths and reports_dir == "reports"
    if len(paths) == 1 and isinstance(paths[0], yaml.ScalarNode):
        path_matches = paths[0].tag == "tag:yaml.org,2002:str" and paths[0].value == reports_dir
    return (
        path_matches
        and len(versions) == 1
        and isinstance(versions[0], yaml.ScalarNode)
        and versions[0].tag == "tag:yaml.org,2002:int"
        and versions[0].value == "1"
    )
