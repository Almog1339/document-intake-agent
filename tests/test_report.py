from scripts.report import REPORT, render


def test_report_shows_the_saved_results():
    text = REPORT.read_text()
    assert render(text) == text, "run `uv run python -m scripts.report`"
