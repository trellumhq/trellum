"""Bounded data-only report manifest validation; never imports generators."""
from .analysis_backend import AnalysisError, Code, require


def report_config(content):
    """Bound YAML construction before untrusted source reaches a worker."""
    from trellum.preview.analysis_document import parse_bounded_yaml

    require(isinstance(content, str), Code.INVALID)
    require(len(content.encode('utf-8')) <= (64 * 1024), Code.LIMIT)
    try:
        config = parse_bounded_yaml(content, max_bytes=64 * 1024, max_events=5000, max_depth=12)
    except ValueError as exc:
        code = Code.LIMIT if 'exceeds' in str(exc) else Code.INVALID
        raise AnalysisError(code) from None
    require(isinstance(config, dict) and config.get('kind', 'report') == 'report'
            and not config.get('disabled'), Code.INVALID)
    return config
