"""共通チャートの横軸の目盛りラベル設定。"""

import plotly.graph_objects as go


def set_tick_angle(fig: go.Figure, angle: int | None) -> None:
    if angle is None:
        return
    if type(angle) is not int or angle not in (0, 45, 90):
        raise ValueError("x_tick_angle は 0・45・90 のいずれかを指定してください")
    fig.update_xaxes(tickangle=angle)
