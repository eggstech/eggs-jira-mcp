"""Server-rendered HTML for the metrics dashboard (Vietnamese, no JS)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import escape
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .aggregate import (
    UNKNOWN_USER,
    DeadTools,
    ErrorRow,
    FunnelRow,
    LatencyRow,
    Overview,
    PersonRow,
    ToolRow,
)
from .store import CallRow

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
UNKNOWN_LINK = "-"

_CSS = """
body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:12px;
color:#1f2933;background:#f7f8fa;line-height:1.45}
h1{font-size:1.4rem;margin:.2rem 0}h2{font-size:1.1rem;margin:1.6rem 0 .4rem}
.wrap{overflow-x:auto;background:#fff;border:1px solid #dde1e6;border-radius:6px}
table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #eceff2;
white-space:nowrap;vertical-align:top}
th{background:#eef1f5}td.msg{white-space:normal;min-width:14rem}
.note{color:#5f6b7a;font-size:.85rem;margin:.3rem 0}
.warn{color:#9a3412}nav a{margin-right:12px}
a{color:#0b5cad}
"""


@dataclass(frozen=True)
class DashboardData:
    overview: Overview
    funnel: list[FunnelRow]
    errors: list[ErrorRow]
    latency: list[LatencyRow]
    dead: DeadTools
    people: list[PersonRow]
    tools: list[ToolRow]
    truncated: bool = False


def _e(value: object) -> str:
    return escape(str(value), quote=True)


def _pct(rate: float | None) -> str:
    return "–" if rate is None else f"{rate * 100:.0f}%"


def _ms(value: int | None, n: int) -> str:
    return f"{value} ms" if value is not None else f"ít dữ liệu (n={n})"


def _table(headers: list[str], rows: list[list[str]], empty: str) -> str:
    if not rows:
        return f'<p class="note">{_e(empty)}</p>'
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(r) + "</tr>" for r in rows)
    return (
        f'<div class="wrap"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _td(value: object, cls: str = "") -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<td{attr}>{_e(value)}</td>"


def _counts(d: dict[str, int]) -> str:
    return ", ".join(f"{k}: {v}" for k, v in d.items()) or "–"


def _fmt_date(dt: datetime | None) -> str:
    return dt.astimezone(VN_TZ).strftime("%d/%m/%Y") if dt else "–"


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="vi"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex">'
        f"<title>{_e(title)}</title><style>{_CSS}</style></head>"
        f"<body>{body}</body></html>"
    )


def person_href(username: str) -> str:
    value = UNKNOWN_LINK if username == UNKNOWN_USER else username
    return f"metrics/user/{quote(value, safe='')}"


def render_dashboard(data: DashboardData, days: int) -> str:
    ov = data.overview
    other = 30 if days == 7 else 7
    parts = [
        "<h1>Metrics /eggs</h1>",
        f"<nav><strong>{days} ngày gần nhất</strong> · "
        f'<a href="metrics?days={other}">Xem {other} ngày</a></nav>',
        f'<p class="note">Ghi từ {_e(_fmt_date(ov.started_at))}. '
        "Ngày tính theo giờ Việt Nam.</p>",
    ]
    if data.truncated:
        parts.append(
            '<p class="warn">Dữ liệu quá nhiều: phễu, người dùng và công cụ '
            "chỉ tính trên các lượt gần nhất.</p>"
        )
    if ov.dropped:
        parts.append(
            f'<p class="warn">Đã bỏ {_e(ov.dropped)} lượt ghi vì hàng đợi đầy.</p>'
        )

    # 1. Người dùng
    other_n = ov.by_client.get("khác", 0)
    parts.append("<h2>Người dùng</h2>")
    parts.append(
        f"<p>Người dùng hoạt động: <strong>{_e(ov.active_users)}</strong> "
        f"· tổng {_e(ov.total_calls)} lượt gọi "
        f"({_e(ov.unknown_user_calls)} lượt không rõ người gọi)</p>"
    )
    parts.append(
        f"<p>Theo vai trò: {_e(_counts(ov.by_role))}<br>"
        f"Theo công cụ: {_e(_counts(ov.by_client))}</p>"
    )
    if other_n:
        parts.append(
            f'<p class="note">{_e(other_n)} người dùng công cụ "khác" '
            "(chưa cập nhật kit hoặc không nhận ra).</p>"
        )

    # 2. Phễu
    parts.append("<h2>Phễu chạy thử → ghi thật</h2>")
    parts.append(
        '<p class="note">Bỏ ngang = chạy thử nhưng không ghi thật trong 30 phút. '
        "Lượt chạy thử trong 30 phút gần nhất chưa tính.</p>"
    )
    parts.append(
        _table(
            ["Tool", "Chạy thử (n)", "Ghi thật", "Bỏ ngang", "Tỷ lệ bỏ ngang"],
            [
                [
                    _td(r.tool),
                    _td(r.dry_runs),
                    _td(r.confirmed),
                    _td(r.abandoned),
                    _td(_pct(r.abandon_rate)),
                ]
                for r in data.funnel
            ],
            "Chưa có lượt chạy thử nào.",
        )
    )

    # 3. Lỗi
    parts.append("<h2>Lỗi theo tool</h2>")
    parts.append(
        _table(
            ["Tool", "Lượt gọi (n)", "Loại lỗi", "Thông điệp thường gặp"],
            [
                [
                    _td(r.tool),
                    _td(r.calls),
                    _td(_counts(r.errors_by_outcome)),
                    '<td class="msg">'
                    + (
                        "<br>".join(f"{_e(m)} (×{_e(c)})" for m, c in r.top_messages)
                        or "–"
                    )
                    + "</td>",
                ]
                for r in data.errors
            ],
            "Không có lỗi nào.",
        )
    )

    # 4. Tốc độ
    parts.append("<h2>Tốc độ</h2>")
    parts.append('<p class="note">p50/p95 chỉ hiện khi có từ 20 lượt trở lên.</p>')
    parts.append(
        _table(
            ["Tool", "Lượt (n)", "p50", "p95", "Kết quả TB (ký tự)"],
            [
                [
                    _td(r.tool),
                    _td(r.n),
                    _td(_ms(r.p50_ms, r.n)),
                    _td(_ms(r.p95_ms, r.n)),
                    _td(f"{r.avg_chars:.0f}"),
                ]
                for r in data.latency
            ],
            "Chưa có dữ liệu.",
        )
    )

    # 5. Dead tools
    parts.append("<h2>Tool không ai gọi</h2>")
    if not data.dead.enough_data:
        parts.append(
            "<p>chưa đủ dữ liệu (bắt đầu ghi từ "
            f"{_e(_fmt_date(data.dead.started_at))})</p>"
        )
    elif not data.dead.tools:
        parts.append('<p class="note">Mọi tool đều có người gọi trong 14 ngày.</p>')
    else:
        parts.append(
            "<p>0 lượt trong 14 ngày: "
            + ", ".join(_e(t) for t in data.dead.tools)
            + "</p>"
        )

    # Theo từng người
    parts.append("<h2>Theo từng người</h2>")
    parts.append(
        _table(
            [
                "Người dùng",
                "Vai trò",
                "Lượt gọi",
                "Ngày hoạt động",
                "Công cụ",
                "Chạy thử",
                "Bỏ ngang",
                "Lỗi",
                "Gọi lặp",
            ],
            [
                [
                    f'<td><a href="{_e(person_href(p.username))}">'
                    f"{_e(p.username)}</a></td>",
                    _td(p.role or "–"),
                    _td(p.calls),
                    _td(p.active_days),
                    _td(", ".join(p.clients)),
                    _td(p.dry_runs),
                    _td(f"{p.abandoned} ({_pct(p.abandon_rate)})"),
                    _td(p.errors),
                    _td(p.repeats),
                ]
                for p in data.people
            ],
            "Chưa có lượt gọi nào.",
        )
    )

    # Theo từng tool
    parts.append("<h2>Theo từng tool</h2>")
    parts.append(
        _table(
            ["Tool", "Lượt (n)", "Người dùng", "Tỷ lệ lỗi", "p95", "Bỏ ngang"],
            [
                [
                    _td(t.tool),
                    _td(t.calls),
                    _td(t.users),
                    _td(_pct(t.error_rate)),
                    _td(_ms(t.p95_ms, t.calls)),
                    _td(_pct(t.abandon_rate)),
                ]
                for t in data.tools
            ],
            "Chưa có lượt gọi nào.",
        )
    )
    return _page("Metrics /eggs", "".join(parts))


def render_person(username: str, rows: list[CallRow]) -> str:
    parts = [
        '<nav><a href="../../metrics">← Về trang tổng quan</a></nav>',
        f"<h1>{_e(username)}</h1>",
        f'<p class="note">{_e(len(rows))} lượt gọi gần nhất (giờ Việt Nam).</p>',
        _table(
            [
                "Giờ",
                "Tool",
                "Mã issue",
                "Chạy thử / ghi thật",
                "Kết quả",
                "Thời gian xử lý",
            ],
            [
                [
                    _td(r.ts.astimezone(VN_TZ).strftime("%d/%m %H:%M:%S")),
                    _td(r.tool),
                    _td(r.issue_key or "–"),
                    _td(
                        "–"
                        if r.dry_run is None
                        else ("chạy thử" if r.dry_run else "ghi thật")
                    ),
                    _td(r.outcome),
                    _td(f"{r.duration_ms} ms"),
                ]
                for r in rows
            ],
            "Chưa có lượt gọi nào.",
        ),
    ]
    return _page(f"{username} · Metrics /eggs", "".join(parts))
