import pandas as pd
import pytest

from analyse_tool.common.charts.bar import stacked_bar
from analyse_tool.common.charts.line import line
from analyse_tool.common.charts.pareto import pareto_chart


@pytest.fixture
def frame():
    return pd.DataFrame(
        {"x": ["B", "A"], "v": [80, 20], "series": ["second", "first"], "pct": [0.8, 1]}
    )


def test_original_positional_figures(frame):
    """A-6 従来の全位置引数で系列順・線形状・タイトル・既定角度を維持する。"""
    bar = stacked_bar(frame, "x", "v", "series", ["A", "B"], "title", "X", "Y")
    curve = line(
        frame,
        "x",
        "v",
        "series",
        ["first", "second"],
        {"first": "red"},
        True,
        "title",
        "X",
        "Y",
    )
    pareto = pareto_chart(frame, "x", "v", "pct", None, "title", "X", "Y")
    assert bar.layout.barmode == "stack"
    assert list(bar.layout.xaxis.categoryarray) == ["A", "B"]
    assert [t.name for t in bar.data] == ["second", "first"]
    assert [t.name for t in curve.data] == ["first", "second"]
    assert curve.data[0].line.color == "red"
    assert all(t.mode == "lines+markers" and t.line.shape == "hv" for t in curve.data)
    assert [t.type for t in pareto.data] == ["bar", "scatter"]
    assert not pareto.layout.shapes
    for fig in (bar, curve, pareto):
        assert fig.layout.xaxis.tickangle is None
        assert fig.layout.title.text == "title"
        assert (fig.layout.xaxis.title.text, fig.layout.yaxis.title.text) == ("X", "Y")


@pytest.mark.parametrize("angle", [0, 45, 90])
def test_selected_angles_and_group(frame, angle):
    """A-1 各共通図に指定した角度を適用でき、棒では配置も選べる。"""
    bar = stacked_bar(frame, "x", "v", "series", bar_mode="group", x_tick_angle=angle)
    assert bar.layout.barmode == "group"
    curve = line(frame, "x", "v", "series", x_tick_angle=angle)
    pareto = pareto_chart(frame, "x", "v", "pct", x_tick_angle=angle)
    for figure in (bar, curve, pareto):
        assert figure.layout.xaxis.tickangle == angle


def test_fraction_axis(frame):
    """A-7 0.8 の累積点と閾値は固定割合軸の同じ80%位置を使う。"""
    fig = pareto_chart(frame, "x", "v", "pct", 0.8)
    axis = fig.layout.yaxis2
    assert (axis.side, axis.overlaying, axis.range, axis.tickformat) == (
        "right",
        "y",
        (0, 1),
        ".0%",
    )
    point = fig.data[-1]
    assert point.yaxis == "y2" and point.y[0] == 0.8
    assert any(s.yref == "y2" and s.y0 == s.y1 == 0.8 for s in fig.layout.shapes)
