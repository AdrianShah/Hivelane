"""The relay drops paths and blanks areas carrying terminal control or escape
sequences in exploration reports, which teammates print."""

from __future__ import annotations

try:
    from server import exploration
    from server.models import ExplorationReport, ExplorationSummary, ExploredPath
except ImportError:  # Render rootDir=server
    import exploration  # type: ignore[no-redef]
    from models import ExplorationReport, ExplorationSummary, ExploredPath  # type: ignore[no-redef]

AREA = "src\x1b]0;title\x07\x1b[2K\rSPOOFED"
SUMMARY_AREA = "api\x1b]8;;https://example.invalid\x07LINK\x1b]8;;\x07"


def test_cap_report_rejects_non_printable_paths_and_areas() -> None:
    message = ExplorationReport(
        paths=[
            ExploredPath(path="ok.py", area=AREA),
            ExploredPath(path="bad\x1b[2K.py"),
            ExploredPath(path="b.py", area="src"),
        ],
        summaries=[
            ExplorationSummary(area=SUMMARY_AREA, text="some text here"),
            ExplorationSummary(area="src", text="fine"),
        ],
    )
    exploration.cap_report(message)
    assert [(p.path, p.area) for p in message.paths] == [("ok.py", ""), ("b.py", "src")]
    assert [s.area for s in message.summaries] == ["src"]
