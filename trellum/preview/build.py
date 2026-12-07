"""Explicit ordinary-generator native build. This process is UNTRUSTED.

Never import this loader from admission or render workers. Arbitrary report
Python requires a separately qualified sandbox; this API provides no isolation.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from trellum.preview.native import export_preview
from trellum.report import BaseReport, ReportContext
from trellum.validation.private_preview import (
    PRESENTATION_FILE,
    _parse,
    fail,
    obj,
    validate_build_config,
)


def build_preview(report_dir: str | Path) -> bytes:
    """Run ordinary discovery/generate and export, without HTML or publication.

    Relative helper imports use the ordinary discovery package. Output scratch
    space is discarded even on failure. Returned bytes retain exporter limits.
    """
    from trellum.runner.execute import _prepare_report, _resolve_report_theme

    root = str(Path(report_dir).resolve())
    config = BaseReport.load_config(root)
    validate_build_config(config)
    presentation = None
    metadata = Path(root) / PRESENTATION_FILE
    if metadata.is_file():
        with metadata.open('rb') as stream:
            raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            fail('$', 'snapshot presentation exceeds 64 KiB', 'resource-limit')
        presentation = obj(_parse(raw), ('events', 'metrics'), '$')
    report = _prepare_report(root, config)
    with TemporaryDirectory(prefix='trellum-native-') as scratch:
        ctx = ReportContext(config=config, slug=config.get('slug', Path(root).name),
                            output_dir=scratch, theme=_resolve_report_theme(config))
        try:
            report.generate(ctx)
            return export_preview(ctx, presentation=presentation)
        finally:
            ctx.close_connections()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report_dir')
    parser.add_argument('--output', required=True, help='New native JSON file; must not already exist')
    args = parser.parse_args(argv)
    output = Path(args.output)
    # Refuse stale output rather than making a failed attempt look fresh.
    if output.exists() or output.is_symlink():
        parser.error('output must not already exist')
    payload = build_preview(args.report_dir)
    try:
        with output.open('xb') as stream:
            stream.write(payload)
    except BaseException:
        # Only remove a file created by this invocation.
        if 'stream' in locals():
            output.unlink(missing_ok=True)
        raise


if __name__ == '__main__':
    main()
