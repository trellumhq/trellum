"""Bounded data-only report manifest validation; never imports generators."""
from .analysis_backend import AnalysisError, Code, require


def report_config(content):
    """Bound YAML construction before untrusted source reaches a worker."""
    import yaml

    require(len(content.encode('utf-8')) <= (64 * 1024), Code.LIMIT)
    depth = 0
    try:
        for count, event in enumerate(yaml.parse(content, Loader=yaml.SafeLoader)):
            require(count < 5000, Code.LIMIT)
            require(getattr(event, 'anchor', None) is None, Code.INVALID)
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
                require(depth <= 12, Code.LIMIT)
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
        config = yaml.safe_load(content)
    except (yaml.YAMLError, ValueError, RecursionError):
        raise AnalysisError(Code.INVALID) from None
    require(isinstance(config, dict) and config.get('kind', 'report') == 'report'
            and not config.get('disabled'), Code.INVALID)
    return config
