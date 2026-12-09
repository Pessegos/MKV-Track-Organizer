from __future__ import annotations

import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


import pytest


@pytest.fixture(autouse=True)
def _fresh_subtitle_analysis_cache():
    import mkv_track_organizer

    mkv_track_organizer.clear_subtitle_analysis_cache()
    yield
    mkv_track_organizer.clear_subtitle_analysis_cache()
