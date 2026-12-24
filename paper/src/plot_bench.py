# /// script
# requires-python = ">=3.12"
# dependencies = ["matplotlib>=3.8"]
# ///
"""Plot optimization time and iteration counts from the benchmark summary."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.figure import Figure


def plot_benchmark(path: Path) -> Figure:
    data = json.loads(path.read_text(encoding="utf-8"))
    names = []
    times = []
    iterations = []
    time_bases = set()
    for case in data["cases"]:
        name = case["case"]
        result = case["results"]
        if not result["converged"]:
            raise ValueError(f"{name}: benchmark did not converge")
        seconds = result["optimization_seconds"]
        count = result["iterations"]
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not math.isfinite(seconds)
            or seconds < 0
        ):
            raise ValueError(f"{name}: invalid optimization time")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError(f"{name}: invalid iteration count")
        names.append(Path(name).stem.removesuffix("-FLOW"))
        times.append(seconds)
        iterations.append(count)
        time_bases.add(result["optimization_time_basis"])
    if not names:
        raise ValueError("Benchmark summary contains no cases")
    if len(time_bases) != 1:
        raise ValueError("Benchmark contains incomparable optimization time bases")

    fig, (time_plot, iteration_plot) = plt.subplots(2, 1, figsize=(12, 7), sharex=True)
    time_plot.bar(names, times)
    # time_plot.set_title("Optimization time")
    time_plot.set_ylabel(
        "CPU time (s)" if time_bases == {"ipopt_cpu_seconds"} else "Ipopt time (s)"
    )
    iteration_plot.bar(names, iterations)
    # iteration_plot.set_title("Iterations")
    iteration_plot.set_ylabel("Iterations")
    iteration_plot.set_xlabel("Power Flow Case")
    fig.tight_layout()
    return fig


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "summary", nargs="?", type=Path, default=Path(__file__).with_name("benchmark_results.json")
    )
    parser.add_argument("--output", type=Path, help="Save the plot instead of displaying it")
    args = parser.parse_args()

    figure = plot_benchmark(args.summary)
    if args.output is None:
        plt.show()
    else:
        figure.savefig(args.output, dpi=150)
        plt.close(figure)


if __name__ == "__main__":
    main()
