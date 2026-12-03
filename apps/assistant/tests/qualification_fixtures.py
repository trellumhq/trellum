"""Isolated synthetic report, real actor permissions and conversation."""
import hashlib

import pytest

from apps.assistant import catalog
from apps.assistant.models import AssistantSession
from apps.assistant.tests.qualification_journey import SOURCE, QualificationToolbox
from apps.assistant.tests.test_tools import built  # noqa: F401


@pytest.fixture
def qualification_box(transactional_db, built, studio_tree, viewer):  # noqa: F811
    catalog.invalidate()
    session = AssistantSession.objects.create(user=viewer, org=studio_tree.org,
        studio=studio_tree, purpose='workspace')
    box = QualificationToolbox(studio_tree, actor=viewer, session=session, share_report_source=False)
    box.qualification_source = {
        "identity": SOURCE, "report": "player-overview", "dataset": "revenue_daily",
        "artifact_sha256": hashlib.sha256((built / "data.json").read_bytes()).hexdigest(),
        "metadata_sha256": hashlib.sha256((built / "_meta.json").read_bytes()).hexdigest(),
        "actor_role": "viewer", "scope": "synthetic_studio",
    }
    return box
