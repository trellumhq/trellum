"""Common safeguards for administrator downloads."""
from django.http import JsonResponse


def csv_cell(value) -> str:
    """Keep spreadsheet software from interpreting text as a formula."""
    text = "" if value is None else str(value)
    if text.startswith(("\t", "\r", "\n")) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def unaudited_export():
    return JsonResponse(
        {"error": "Export unavailable because the audit event could not be recorded."},
        status=503, headers={"Cache-Control": "private, no-store"},
    )
