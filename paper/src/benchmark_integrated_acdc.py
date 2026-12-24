"""Run the experimental integrated NLP on the bundled Brazilian cases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
from integrated_acdc import solve_integrated


def best_result(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Prefer the fastest converged result with voltage and timing measurements."""
    converged = [result for result in results if result.get("converged", False)]
    if not converged:
        return results[-1]
    timed = [result for result in converged if "optimization_seconds" in result]
    complete = [
        result for result in timed if "min_voltage_pu" in result and "max_voltage_pu" in result
    ]
    candidates = complete or timed
    if not candidates:
        return converged[-1]
    if len({result["optimization_time_basis"] for result in candidates}) != 1:
        raise ValueError("Cannot compare optimization times with different time bases")
    if len({result.get("shunt_deadband_relaxed") for result in candidates}) != 1:
        raise ValueError("Cannot compare results with different shunt-deadband formulations")
    if len({result.get("formulation", "integrated") for result in candidates}) != 1:
        raise ValueError("Cannot compare results with different formulations")
    if candidates[0].get("formulation") == "adaptive_tap_feasibility":
        if any("released_ltc_controls" not in result for result in candidates):
            raise ValueError("Cannot compare adaptive results with missing released LTC controls")
        released = {
            tuple(
                sorted(
                    (control["index"], control["controlled_bus"])
                    for control in result["released_ltc_controls"]
                )
            )
            for result in candidates
        }
        if len(released) != 1:
            raise ValueError("Cannot compare adaptive results with different released LTC controls")
    for setting in ("balance_tolerance_pu", "ltc_voltage_band_pu"):
        if len({result.get(setting) for result in candidates}) != 1:
            raise ValueError(f"Cannot compare results with different or missing {setting}")
    return min(candidates, key=lambda result: result["optimization_seconds"])


def write_summary(path: Path, cases: list[dict[str, Any]]) -> None:
    """Write one best result per case."""
    converged = sum(bool(case["results"].get("converged", False)) for case in cases)
    summary = {
        "timing": ("optimization_seconds is reported by Ipopt and excludes preprocessing."),
        "case_count": len(cases),
        "converged_count": converged,
        "failed_count": len(cases) - converged,
        "cases": cases,
    }
    path.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cases",
        nargs="*",
        type=Path,
        default=sorted((root / "tests" / "data" / "br-data").glob("CASO*-FLOW.dat")),
    )
    parser.add_argument("--max-cpu-time", type=float, default=600.0)
    parser.add_argument("--max-iterations", type=int, default=1000)
    parser.add_argument("--cold-start", action="store_true")
    parser.add_argument(
        "--fixed-tap-feasibility",
        action="store_true",
        help="Initially fix LTC taps, releasing inconsistent controls as needed",
    )
    parser.add_argument("--append", action="store_true", help="Update a previous summary")
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    if args.output is None:
        name = (
            "benchmark_feasibility_results.json"
            if args.fixed_tap_feasibility
            else ("benchmark_results.json")
        )
        args.output = Path(__file__).with_name(name)
    if not args.cases:
        parser.error("No cases found")
    loaded: list[dict[str, Any]] = (
        json.loads(args.output.read_text(encoding="utf-8"))["cases"] if args.append else []
    )
    cases = [
        {
            "case": case["case"],
            "results": best_result(case["attempts"]) if "attempts" in case else case["results"],
        }
        for case in loaded
    ]
    existing = {case["case"]: case for case in cases}
    if len(existing) != len(cases):
        raise ValueError("Benchmark summary contains duplicate cases")
    failed = False
    for path in args.cases:
        attempt: dict[str, Any] = {
            "max_cpu_time": args.max_cpu_time,
            "max_iterations": args.max_iterations,
            "warm_start": not args.cold_start,
            "formulation": (
                "adaptive_tap_feasibility" if args.fixed_tap_feasibility else "integrated"
            ),
        }
        try:
            result = solve_integrated(
                path,
                warm_start=not args.cold_start,
                max_cpu_time=args.max_cpu_time,
                max_iterations=args.max_iterations,
                fixed_tap_feasibility=args.fixed_tap_feasibility,
            )
            voltages = np.abs(result.voltage)
            if voltages.size == 0 or not np.isfinite(voltages).all():
                raise ValueError("Solved bus voltages must be finite and nonempty")
            attempt.update(
                {
                    "converged": result.converged,
                    "termination": result.termination,
                    "iterations": result.iterations,
                    "optimization_seconds": result.optimization_seconds,
                    "optimization_time_basis": result.optimization_time_basis,
                    "min_voltage_pu": float(np.min(voltages)),
                    "max_voltage_pu": float(np.max(voltages)),
                    "max_balance_pu": result.max_balance_pu,
                    "max_constraint_violation": result.max_constraint_violation,
                    "objective": result.objective,
                    "shunt_deadband_relaxed": result.shunt_deadband_relaxed,
                    "hard_shunt_termination": result.hard_shunt_termination,
                    "max_shunt_deadband_slack_pu": result.max_shunt_deadband_slack_pu,
                    "balance_tolerance_pu": result.balance_tolerance_pu,
                    "ltc_voltage_band_pu": result.ltc_voltage_band_pu,
                    "released_ltc_controls": [
                        {"index": i, "controlled_bus": bus, "reason": reason}
                        for i, bus, reason in result.released_ltc_controls
                    ],
                    "ltc_control_retries": result.ltc_control_retries,
                }
            )
        except Exception as exc:
            attempt.update({"converged": False, "error": f"{type(exc).__name__}: {exc}"})
        failed |= not attempt["converged"]
        if path.name not in existing:
            existing[path.name] = {"case": path.name, "results": attempt}
            cases.append(existing[path.name])
        else:
            existing[path.name]["results"] = best_result([existing[path.name]["results"], attempt])
        write_summary(args.output, cases)
        print(json.dumps({"case": path.name, "results": attempt}, allow_nan=False), flush=True)
    if failed or any(not case["results"].get("converged", False) for case in cases):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
