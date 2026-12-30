"""The versioned marker for an initialized Trellum project."""

import yaml

FILENAME = "trellum.yaml"
INITIAL_MANIFEST = "schema_version: 1\n"
MAX_MANIFEST_BYTES = 16_384


def valid_manifest(text: str) -> bool:
    """Identify a supported manifest without using filenames as evidence."""
    if len(text.encode("utf-8")) > MAX_MANIFEST_BYTES:
        return False
    try:
        # The format is flat. Read the values as scalar nodes rather than
        # constructing arbitrary nested structures or resolving aliases.
        document = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return False
    if not isinstance(document, yaml.MappingNode):
        return False
    versions = [
        value for key, value in document.value
        if isinstance(key, yaml.ScalarNode) and key.value == "schema_version"
    ]
    return (
        len(versions) == 1
        and isinstance(versions[0], yaml.ScalarNode)
        and versions[0].tag == "tag:yaml.org,2002:int"
        and versions[0].value == "1"
    )
