"""SVG chart helpers."""

from decimal import Decimal

from app import charts


def test_ticks_and_money_labels():
    assert charts.nice_ticks(0, 306500) == [0, 100000, 200000, 300000, 400000]
    assert charts.compact_money(306500) == "$307K"
    assert charts.compact_money(-1260) == "−$1.3K"
    assert charts.compact_money(2_000_000) == "$2M"
    assert charts.full_money(Decimal("-766.25"), signed=True) == "−$766.25"


def test_line_chart_escapes_labels_and_has_hover_targets():
    svg = str(charts.line_chart(["Q1 26", "Q2 26"], [
        charts.Series("<b>Value</b>", charts.SERIES[0], [Decimal(100), Decimal(150)]),
        charts.Series("Gifts", charts.SERIES[1], [Decimal(100), None]),
    ], "Value"))
    assert "<b>Value</b>" not in svg and "&lt;b&gt;Value&lt;/b&gt;" in svg
    assert svg.count('class="hit"') == 2
    assert 'class="legend"' in svg


def test_stacked_columns_split_up_and_down():
    svg = str(charts.stacked_columns(["Q1"], [
        charts.Series("Gifts", charts.SERIES[0], [Decimal(1000)]),
        charts.Series("Fees", charts.SERIES[1], [Decimal(-50)]),
    ], "Change"))
    assert svg.count("<path") == 2
    assert "Change in value" in svg.replace("&quot;", '"') or "Net change" in svg.replace("&quot;", '"')


def test_segmented_bar_folds_past_the_palette_without_reusing_colors():
    parts = [(f"Fund {i}", 100 - i) for i in range(10)]
    html = str(charts.segmented_bar(parts, "Mix"))
    assert "Other" in html
    assert html.count('class="seg hit"') == 8
    assert charts.SERIES[0] in html and charts.OTHER in html


def test_empty_data_says_so():
    assert "Not enough data" in str(charts.line_chart([], [], "x"))
    assert "Nothing to show" in str(charts.segmented_bar([], "x"))


def _change(filterable):
    return str(charts.stacked_columns(["Q1"], [
        charts.Series("Gifts", charts.SERIES[0], [Decimal(100000)]),
        charts.Series("Gain", charts.SERIES[1], [Decimal(4000)]),
        charts.Series("Fees", charts.SERIES[2], [Decimal(-50)]),
    ], "Change", filterable=filterable))


def test_filterable_columns_carry_an_only_and_a_hide_view_per_series():
    assert "<template" not in _change(False) and "<button" not in _change(False)
    html = _change(True)
    views = {v.split('"', 1)[0]: v.split("</template>")[0] for v in html.split('<template data-view="')[1:]}
    assert set(views) == {f"{m}-{k}" for m in ("only", "hide") for k in range(3)}
    fees = views["only-2"]
    # Only the fees are drawn, on their own scale, and the hover still gives the full change.
    assert fees.count("<g data-series=") == 1 and '<g data-series="2">' in fees
    assert "−$60" in fees and "$100K" not in fees
    assert "Change, all colors" not in fees and "Net change, all colors" in fees and "+$103,950.00" in fees
    assert "Total shown" not in fees
    no_gifts = views["hide-0"]
    assert '<g data-series="0">' not in no_gifts and no_gifts.count("<g data-series=") == 2
    assert "Total shown" in no_gifts and "+$3,950.00" in no_gifts and "+$103,950.00" in no_gifts
