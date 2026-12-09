"""Verify shipped JS assets match the declared runtime and review module lists."""

from __future__ import annotations


def test_every_shipped_js_module_is_actually_loaded():
    """An asset nobody loads is dead code that looks live.

    The runtime and the review overlay both name their modules in an explicit
    tuple, because concatenation order is execution order. That makes it
    possible to add a file to the directory and never load it -- which reads,
    from the outside, exactly like a file that runs.
    """
    from trellum.assets import js_dir
    from trellum.rendering.js_runtime import RUNTIME_MODULES
    from trellum.review.inject import REVIEW_MODULES

    for subdir, declared in (("runtime", RUNTIME_MODULES),
                             ("review", REVIEW_MODULES)):
        on_disk = {p.stem for p in js_dir(subdir).glob("*.js")}
        assert on_disk == set(declared), (
            f"static/js/{subdir}/ and its module list disagree: "
            f"on disk only {sorted(on_disk - set(declared))}, "
            f"declared only {sorted(set(declared) - on_disk)}"
        )
