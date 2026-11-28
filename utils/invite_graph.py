import io
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Tuple, Dict, Any

os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

import matplotlib
matplotlib.use('Agg')
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
import matplotlib.dates as mdates
import matplotlib.ticker as ticker
import discord

MAX_GRAPH_DAYS: int = 1825  # 5 years max span
MAX_GRAPH_HOURS: int = MAX_GRAPH_DAYS * 24


def parse_graph_duration(duration_str: Optional[str]) -> Tuple[Optional[datetime], str, str]:
    """
    Parse flexible natural/shorthand duration string into (since_datetime, label, bucket_mode).
    Supported formats:
    - '7d', '14d', '30d', '90d', '180d', '365d'
    - '1w', '2w', '4w'
    - '1mo', '3mo', '6mo', '1y'
    - '24h', '48h'
    - 'all', 'all-time', 'max'
    Default: (now - 30 days, '30 Days', 'day')
    """
    now = datetime.now(timezone.utc)
    if not duration_str:
        return now - timedelta(days=30), "30 Days", "day"

    clean = duration_str.strip().lower()
    if clean in ("all", "all-time", "max", "forever"):
        return None, "All-Time", "day"

    # Match hours
    h_match = re.match(r"^(\d+)\s*(?:h|hrs|hours?)$", clean)
    if h_match:
        hrs = min(MAX_GRAPH_HOURS, max(1, int(h_match.group(1))))
        return now - timedelta(hours=hrs), f"{hrs} Hours", "hour"

    # Match days
    d_match = re.match(r"^(\d+)\s*(?:d|days?)$", clean)
    if d_match:
        days = min(MAX_GRAPH_DAYS, max(1, int(d_match.group(1))))
        bucket = "hour" if days <= 7 else "day"
        return now - timedelta(days=days), f"{days} Days", bucket

    # Match weeks
    w_match = re.match(r"^(\d+)\s*(?:w|wks|weeks?)$", clean)
    if w_match:
        wks = min(MAX_GRAPH_DAYS // 7, max(1, int(w_match.group(1))))
        days = wks * 7
        return now - timedelta(days=days), f"{wks} Week{'s' if wks > 1 else ''}", "day"

    # Match months
    m_match = re.match(r"^(\d+)\s*(?:m|mo|mos|months?)$", clean)
    if m_match:
        mos = min(MAX_GRAPH_DAYS // 30, max(1, int(m_match.group(1))))
        days = mos * 30
        return now - timedelta(days=days), f"{mos} Month{'s' if mos > 1 else ''}", "day"

    # Match years
    y_match = re.match(r"^(\d+)\s*(?:y|yrs|years?)$", clean)
    if y_match:
        yrs = min(5, max(1, int(y_match.group(1))))
        days = yrs * 365
        return now - timedelta(days=days), f"{yrs} Year{'s' if yrs > 1 else ''}", "day"

    # Compound regex fallback (e.g., "1w 3d", "2d 12h")
    pattern = re.compile(
        r"^(?:(\d+)\s*w(?:eeks?)?)?\s*(?:(\d+)\s*d(?:ays?)?)?\s*(?:(\d+)\s*h(?:ours?)?)?$",
        re.IGNORECASE,
    )
    match = pattern.match(clean)
    if match and any(match.groups()):
        w, d, h = (int(g) if g else 0 for g in match.groups())
        tot_hours = min(MAX_GRAPH_HOURS, (w * 7 * 24) + (d * 24) + h)
        if tot_hours > 0:
            bucket = "hour" if tot_hours <= 168 else "day"
            label_parts = []
            if w > 0:
                label_parts.append(f"{w}w")
            if d > 0:
                label_parts.append(f"{d}d")
            if h > 0:
                label_parts.append(f"{h}h")
            return now - timedelta(hours=tot_hours), " ".join(label_parts), bucket

    # Default fallback
    return now - timedelta(days=30), "30 Days", "day"


def _setup_custom_dark_theme(fig: Figure, ax: Any) -> None:
    """Apply Dexel Custom Black Theme styling to Matplotlib figure and axes."""
    bg_color = "#0e0e10"
    ax_bg = "#131316"
    grid_color = "#242429"
    text_color = "#e6e6e6"
    muted_text = "#8e8e99"

    fig.patch.set_facecolor(bg_color)
    ax.set_facecolor(ax_bg)

    # Spines (borders)
    for spine in ax.spines.values():
        spine.set_color("#2d2d34")
        spine.set_linewidth(1.0)

    # Grid
    ax.grid(True, linestyle="--", linewidth=0.7, color=grid_color, alpha=0.8)
    ax.set_axisbelow(True)

    # Tick styling
    ax.tick_params(axis="both", which="both", colors=muted_text, labelsize=9, width=0.8)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_color(text_color)


def generate_server_members_graph(
    guild: discord.Guild,
    history_records: List[Any],
    since_dt: Optional[datetime],
    duration_label: str,
) -> io.BytesIO:
    """
    Generate a high-resolution custom black theme line graph of total server members over time.
    Thread-safe implementation using standalone Figure and FigureCanvasAgg.
    """
    now = datetime.now(timezone.utc)
    start_time = since_dt if since_dt else (now - timedelta(days=30))

    # Prepare timeline points
    time_points: List[datetime] = []
    member_points: List[int] = []

    if history_records:
        for rec in history_records:
            t = rec["recorded_at"]
            if hasattr(t, "tzinfo") and t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            time_points.append(t)
            member_points.append(int(rec["member_count"]))

    # If records are empty or single point, anchor start & current count
    if not time_points:
        time_points = [start_time, now]
        member_points = [guild.member_count, guild.member_count]
    elif len(time_points) == 1:
        time_points.insert(0, start_time)
        member_points.insert(0, member_points[0])

    # Ensure latest timestamp is anchored to current time
    if time_points[-1] < (now - timedelta(minutes=5)):
        time_points.append(now)
        member_points.append(guild.member_count)

    # Create figure (thread-safe, decoupled from pyplot global state)
    fig = Figure(figsize=(10, 4.8), dpi=220)
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    _setup_custom_dark_theme(fig, ax)

    # Primary member count line (Blurple / Electric Blue)
    line_color = "#5865F2"
    ax.plot(
        time_points,
        member_points,
        drawstyle="steps-post",  # stored rows are changes: a count holds until the next one
        color=line_color,
        linewidth=2.4,
        solid_capstyle="round",
        zorder=4,
        label=f"{guild.name} Members",
    )

    # Gradient-like area fill beneath curve
    ax.fill_between(
        time_points,
        member_points,
        min(member_points) - max(1, int(max(member_points) * 0.02)),
        step="post",
        color=line_color,
        alpha=0.18,
        zorder=3,
    )

    # Formatting axes
    ax.set_title(
        f"Server Member Growth — {guild.name} ({duration_label})",
        color="#ffffff",
        fontsize=13,
        fontweight="bold",
        pad=14,
    )
    ax.set_xlabel("Timeline (UTC)", color="#9e9ea8", fontsize=9, labelpad=8)
    ax.set_ylabel("Total Members", color="#9e9ea8", fontsize=9, labelpad=8)

    # Date formatting on X-axis
    span_days = (time_points[-1] - time_points[0]).total_seconds() / 86400.0
    if span_days <= 2:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M"))
    elif span_days <= 30:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))

    fig.autofmt_xdate(rotation=25, ha="right")

    # Integer Y-axis formatter
    ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=6, integer=True))

    # Legend
    legend = ax.legend(
        loc="upper left",
        facecolor="#18181c",
        edgecolor="#2c2c34",
        fontsize=9,
        labelcolor="#e0e0e0",
    )
    legend.get_frame().set_alpha(0.9)

    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor=fig.get_facecolor(), dpi=220)
    buf.seek(0)

    return buf


def generate_user_invites_graph(
    guild: discord.Guild,
    member: discord.Member,
    join_records: List[Any],
    since_dt: Optional[datetime],
    duration_label: str,
    user_stats: Dict[str, int],
) -> io.BytesIO:
    """
    Generate a high-resolution custom black theme line graph of a user's invite metrics:
    - Net Invites (Solid Blue)
    - Regular Invites (Solid Green)
    - Leaves (Dashed Red)
    - Fakes (Dotted Amber)
    Thread-safe implementation using standalone Figure and FigureCanvasAgg.
    """
    now = datetime.now(timezone.utc)
    start_time = since_dt if since_dt else (now - timedelta(days=30))

    # Build daily / hourly time intervals
    span_days = max(1, int((now - start_time).total_seconds() / 86400.0))
    step_count = min(60, max(7, span_days))
    step_delta = (now - start_time) / step_count

    time_buckets: List[datetime] = [start_time + (step_delta * i) for i in range(step_count + 1)]

    # Compute baseline counts prior to start_time so cumulative graph starts at true baseline
    if since_dt:
        window_reg = len(join_records)
        window_fake = sum(1 for r in join_records if r.get("is_fake"))
        window_leaves = sum(
            1 for r in join_records
            if r.get("is_left") and (
                not r.get("left_at") or (
                    (r["left_at"] if getattr(r["left_at"], "tzinfo", None) else r["left_at"].replace(tzinfo=timezone.utc)) >= start_time
                )
            )
        )
        base_reg = max(0, user_stats.get("regular", 0) - window_reg)
        base_fake = max(0, user_stats.get("fakes", 0) - window_fake)
        base_leave = max(0, user_stats.get("leaves", 0) - window_leaves)
    else:
        base_reg = 0
        base_fake = 0
        base_leave = 0

    # Cumulative series arrays initialized to baseline
    reg_series: List[int] = [base_reg] * len(time_buckets)
    fake_series: List[int] = [base_fake] * len(time_buckets)
    leave_series: List[int] = [base_leave] * len(time_buckets)
    net_series: List[int] = [0] * len(time_buckets)

    # Process join and leave events
    for rec in join_records:
        j_time = rec["joined_at"]
        if hasattr(j_time, "tzinfo") and j_time.tzinfo is None:
            j_time = j_time.replace(tzinfo=timezone.utc)

        is_fake = bool(rec["is_fake"])
        is_left = bool(rec["is_left"])
        l_time = rec.get("left_at")
        if l_time and hasattr(l_time, "tzinfo") and l_time.tzinfo is None:
            l_time = l_time.replace(tzinfo=timezone.utc)

        for idx, b_time in enumerate(time_buckets):
            if j_time <= b_time:
                reg_series[idx] += 1
                if is_fake:
                    fake_series[idx] += 1
            if is_left and l_time and l_time <= b_time:
                leave_series[idx] += 1

    for idx in range(len(time_buckets)):
        net_series[idx] = reg_series[idx] - leave_series[idx] - fake_series[idx]

    # If all series are zero, ensure current stats are reflected at the endpoint
    if sum(reg_series) == 0 and user_stats.get("regular", 0) > 0:
        reg_series[-1] = user_stats["regular"]
        leave_series[-1] = user_stats["leaves"]
        fake_series[-1] = user_stats["fakes"]
        net_series[-1] = user_stats["net"]

    # Thread-safe figure creation
    fig = Figure(figsize=(10, 4.8), dpi=220)
    canvas = FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    _setup_custom_dark_theme(fig, ax)

    # Plot 4 distinct metric lines
    # 1. Net Invites (Solid Blurple)
    ax.plot(
        time_buckets,
        net_series,
        color="#5865F2",
        linewidth=2.6,
        solid_capstyle="round",
        label=f"Net Invites ({net_series[-1]:+d})",
        zorder=6,
    )
    # 2. Regular Joins (Solid Green)
    ax.plot(
        time_buckets,
        reg_series,
        color="#57F287",
        linewidth=1.8,
        linestyle="-",
        label=f"Regular ({reg_series[-1]:,})",
        zorder=5,
    )
    # 3. Leaves (Dashed Coral Red)
    ax.plot(
        time_buckets,
        leave_series,
        color="#ED4245",
        linewidth=1.8,
        linestyle="--",
        label=f"Leaves ({leave_series[-1]:,})",
        zorder=4,
    )
    # 4. Fakes (Dotted Golden Amber)
    ax.plot(
        time_buckets,
        fake_series,
        color="#FEE75C",
        linewidth=1.8,
        linestyle=":",
        label=f"Fakes ({fake_series[-1]:,})",
        zorder=4,
    )

    # Area fill under Net curve
    ax.fill_between(
        time_buckets,
        net_series,
        min(min(net_series), 0),
        color="#5865F2",
        alpha=0.12,
        zorder=2,
    )

    ax.set_title(
        f"Invite Performance — {member.display_name} ({duration_label})",
        color="#ffffff",
        fontsize=13,
        fontweight="bold",
        pad=14,
    )
    ax.set_xlabel("Timeline (UTC)", color="#9e9ea8", fontsize=9, labelpad=8)
    ax.set_ylabel("Invite Count", color="#9e9ea8", fontsize=9, labelpad=8)

    if span_days <= 2:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M"))
    elif span_days <= 30:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d"))
    else:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %Y"))

    fig.autofmt_xdate(rotation=25, ha="right")
    ax.yaxis.set_major_locator(ticker.MaxNLocator(nbins=6, integer=True))

    legend = ax.legend(
        loc="upper left",
        facecolor="#18181c",
        edgecolor="#2c2c34",
        fontsize=9,
        labelcolor="#e0e0e0",
    )
    legend.get_frame().set_alpha(0.9)

    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor=fig.get_facecolor(), dpi=220)
    buf.seek(0)

    return buf
