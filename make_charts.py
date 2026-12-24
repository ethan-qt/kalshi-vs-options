"""Draws the two charts in the README from the saved reports. Free, no key needed.

    python make_charts.py
"""

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

import backtest as bt
import data_check as dc

BLUE, INK, SOFT, GRID, AXIS = "#257de0", "#191919", "#666666", "#e7e7e7", "#c2c2c2"
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 11,
                     "text.color": INK, "axes.edgecolor": AXIS, "xtick.color": SOFT,
                     "ytick.color": SOFT, "axes.labelcolor": SOFT})


def frame(title, subtitle, size):
    figure, axes = plt.subplots(figsize=size, dpi=160)
    figure.text(0.02, 0.97, title, fontsize=14, fontweight="bold", va="top")
    figure.text(0.02, 0.97 - 0.33 / size[1], subtitle, fontsize=10.5, color=SOFT, va="top")
    axes.spines[["top", "right", "left"]].set_visible(False)
    axes.tick_params(length=0)
    axes.set_axisbelow(True)
    return figure, axes


def save(figure, name):
    folder = dc.ROOT / "charts"
    folder.mkdir(exist_ok=True)
    figure.savefig(folder / name, facecolor="white")
    plt.close(figure)
    print("Saved charts/" + name)


def profit_chart(table):
    profit, _, _ = bt.results(table)
    p = profit.set_index("test")
    rows = [("6 hours before (main test)", f"MAIN: {bt.MAIN_HOUR}h, futures hedge"),
            ("12 hours before", "12h, futures hedge"), ("3 hours before", "3h, futures hedge"),
            ("Simple rival, 6 hours before", "Rival: sell 5-20c")]
    figure, axes = frame("No clear profit after costs",
                         "Average profit per $1 contract in cents, with 95% range. Development days only.",
                         (8, 3.9))
    for y, (label, key) in enumerate(reversed(rows)):
        r = p.loc[key]
        axes.plot([r["low"], r["high"]], [y, y], color=BLUE, lw=2, solid_capstyle="round")
        axes.plot(r["avg_cents"], y, "o", ms=9, color=BLUE, mec="white", mew=2)
        axes.annotate(f"{r['avg_cents']:+.1f}", (r["avg_cents"], y), (0, 9),
                      textcoords="offset points", ha="center", fontsize=10.5)
    axes.axvline(0, color=INK, lw=1)
    axes.set_yticks(range(len(rows)), [label for label, _ in reversed(rows)], color=INK)
    axes.set_ylim(-0.5, len(rows) - 0.4)
    axes.grid(axis="x", color=GRID, lw=0.8)
    axes.set_xlabel("cents per $1 contract")
    figure.subplots_adjust(left=0.31, right=0.97, top=0.79, bottom=0.15)
    save(figure, "profit.png")


def gap_chart(table):
    rows = bt.tradable(table)
    rows = rows[rows["hours"] == bt.MAIN_HOUR]
    gap = ((rows["kalshi_bid"] + rows["kalshi_ask"]) / 2 - rows["fair"]) * 100
    daily = gap.groupby(rows["day"].astype(str)).mean()
    months = daily.groupby(daily.index.str[:7])
    stats = pd.DataFrame({m: bt.day_range(g) for m, g in months}, index=["avg", "low", "high"]).T
    figure, axes = frame("Kalshi's oil prices ran above the options, then the gap shrank",
                         "Average daily gap in cents, 6 hours before settlement, with 95% range. Development days only.",
                         (8, 4.2))
    x = range(len(stats))
    axes.vlines(x, stats["low"], stats["high"], color=BLUE, lw=2)
    axes.plot(x, stats["avg"], "o", ms=9, color=BLUE, mec="white", mew=2)
    for i, value in enumerate(stats["avg"]):
        axes.annotate(f"{value:.1f}", (i, value), (9, 0), textcoords="offset points",
                      va="center", fontsize=10.5)
    names = [pd.Timestamp(m + "-01").strftime("%b") for m in stats.index]
    axes.set_xticks(x, [f"{n}\n{len(g)} days" for n, (_, g) in zip(names, months)])
    axes.set_xlim(-0.5, len(stats) - 0.3)
    axes.axhline(0, color=INK, lw=1)
    axes.grid(axis="y", color=GRID, lw=0.8)
    axes.set_ylabel("cents Kalshi is above options")
    figure.subplots_adjust(left=0.09, right=0.98, top=0.81, bottom=0.14)
    save(figure, "oil_gap_by_month.png")


if __name__ == "__main__":
    strikes = pd.read_csv(dc.REPORTS / "backtest_strikes.csv")
    profit_chart(strikes)
    gap_chart(strikes)
