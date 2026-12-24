from __future__ import annotations

import json
import math
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import benchmark_integrated_acdc
import integrated_acdc
import numpy as np
import pyomo.environ as pyo
import pytest
from integrated_acdc import (
    _build_ac_model,
    _define_pole_constraints,
    _define_pole_parameters,
    _define_pole_variables,
    _define_shunt_constraints,
    _define_shunt_variables,
    _finite_value,
    _initial_svc_outputs,
    _ipopt_time,
    _pole_controls,
    _prepare_poles,
    _shunt_controls,
    _terminal_power,
    solve_integrated,
)

from pf_tool.models.branch import Branch
from pf_tool.models.bus import BusType
from pf_tool.models.case import PowerFlowCase
from pf_tool.models.hvdc_lcc import HVDCLink
from pf_tool.models.network_reduction import reduce_low_impedance_branches
from pf_tool.models.svc import SVC
from pf_tool.models.transformer import ControlledBranch, TapControl, branch_stamps
from pf_tool.newton_raphson import NewtonRaphsonPowerFlow
from pf_tool.parser import Pwf2DatParser
from pf_tool.utils.network import build_ybus, calculate_power


def test_benchmark_summary_selects_fastest_converged_complete_result(tmp_path) -> None:
    path = tmp_path / "summary.json"
    slow = {
        "converged": True,
        "optimization_seconds": 2.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
    }
    fast = {**slow, "optimization_seconds": 1.0, "min_voltage_pu": 0.8}
    failed = {**fast, "converged": False, "optimization_seconds": 0.1}
    selected = benchmark_integrated_acdc.best_result([slow, failed, fast])
    cases = [{"case": "CASE.dat", "results": selected}]
    benchmark_integrated_acdc.write_summary(path, cases)
    summary = json.loads(path.read_text(encoding="utf-8"))
    assert summary["case_count"] == 1
    assert summary["converged_count"] == 1
    assert summary["failed_count"] == 0
    assert summary["cases"] == cases
    assert selected == fast


def test_benchmark_refuses_to_compare_different_optimization_time_bases() -> None:
    first = {
        "converged": True,
        "optimization_seconds": 1.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
    }
    second = {**first, "optimization_time_basis": "ipopt_total_seconds"}
    with pytest.raises(ValueError, match="different time bases"):
        benchmark_integrated_acdc.best_result([first, second])


def test_benchmark_refuses_to_compare_hard_and_relaxed_shunts() -> None:
    hard = {
        "converged": True,
        "optimization_seconds": 1.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
        "shunt_deadband_relaxed": False,
    }
    relaxed = {**hard, "shunt_deadband_relaxed": True}
    with pytest.raises(ValueError, match="different shunt-deadband formulations"):
        benchmark_integrated_acdc.best_result([hard, relaxed])


def test_benchmark_refuses_to_compare_feasibility_and_integrated_objectives() -> None:
    baseline = {
        "converged": True,
        "optimization_seconds": 1.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
        "shunt_deadband_relaxed": False,
    }
    alternative = {**baseline, "formulation": "fixed_tap_feasibility"}
    with pytest.raises(ValueError, match="different formulations"):
        benchmark_integrated_acdc.best_result([baseline, alternative])


def test_benchmark_refuses_to_compare_different_adaptive_tap_sets() -> None:
    result = {
        "converged": True,
        "optimization_seconds": 1.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
        "shunt_deadband_relaxed": False,
        "formulation": "adaptive_tap_feasibility",
        "released_ltc_controls": [{"index": 1, "controlled_bus": 101, "reason": "initial"}],
    }
    alternative = {
        **result,
        "released_ltc_controls": [{"index": 2, "controlled_bus": 102, "reason": "initial"}],
    }
    with pytest.raises(ValueError, match="different released LTC controls"):
        benchmark_integrated_acdc.best_result([result, alternative])


@pytest.mark.parametrize("setting", ["balance_tolerance_pu", "ltc_voltage_band_pu"])
def test_benchmark_refuses_to_compare_changed_case_settings(setting: str) -> None:
    result = {
        "converged": True,
        "optimization_seconds": 1.0,
        "optimization_time_basis": "ipopt_cpu_seconds",
        "min_voltage_pu": 0.9,
        "max_voltage_pu": 1.1,
        setting: 0.01,
    }
    with pytest.raises(ValueError, match="different or missing"):
        benchmark_integrated_acdc.best_result([result, {**result, setting: 0.02}])
    old = {key: value for key, value in result.items() if key != setting}
    with pytest.raises(ValueError, match="different or missing"):
        benchmark_integrated_acdc.best_result([result, old])


def test_benchmark_writes_summary_on_case_error(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "summary.json"

    def fail(*args, **kwargs):
        raise ValueError("invalid case")

    monkeypatch.setattr(benchmark_integrated_acdc, "solve_integrated", fail)
    monkeypatch.setattr(sys, "argv", ["benchmark", "bad.dat", "--output", str(path)])
    with pytest.raises(SystemExit) as exc:
        benchmark_integrated_acdc.main()
    assert exc.value.code == 1
    summary = json.loads(path.read_text(encoding="utf-8"))
    assert summary["failed_count"] == 1
    assert summary["cases"][0]["results"]["error"] == "ValueError: invalid case"


def test_benchmark_retains_completed_cases_if_interrupted(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "summary.json"

    def solve(case, **kwargs):
        if case.name == "second.dat":
            raise KeyboardInterrupt
        return SimpleNamespace(
            converged=True,
            termination="optimal",
            iterations=5,
            optimization_seconds=0.25,
            optimization_time_basis="ipopt_cpu_seconds",
            max_balance_pu=0.0,
            max_constraint_violation=0.0,
            objective=1.0,
            voltage=np.array([1.0 + 0j]),
            shunt_deadband_relaxed=False,
            hard_shunt_termination=None,
            max_shunt_deadband_slack_pu=0.0,
            balance_tolerance_pu=1e-4,
            ltc_voltage_band_pu=0.01,
            released_ltc_controls=(),
            ltc_control_retries=0,
        )

    monkeypatch.setattr(benchmark_integrated_acdc, "solve_integrated", solve)
    monkeypatch.setattr(
        sys, "argv", ["benchmark", "first.dat", "second.dat", "--output", str(path)]
    )
    with pytest.raises(KeyboardInterrupt):
        benchmark_integrated_acdc.main()
    summary = json.loads(path.read_text(encoding="utf-8"))
    assert summary["case_count"] == 1
    assert summary["cases"][0]["case"] == "first.dat"


def test_benchmark_append_replaces_legacy_attempts_with_complete_result(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "summary.json"
    previous = {"converged": True, "elapsed_seconds": 10.0}
    path.write_text(
        json.dumps({"cases": [{"case": "case.dat", "attempts": [previous]}]}), encoding="utf-8"
    )
    result = SimpleNamespace(
        converged=True,
        termination="optimal",
        iterations=5,
        optimization_seconds=0.25,
        optimization_time_basis="ipopt_cpu_seconds",
        max_balance_pu=0.0,
        max_constraint_violation=0.0,
        objective=1.0,
        voltage=np.array([0.9j, 1.05 + 0j]),
        shunt_deadband_relaxed=False,
        hard_shunt_termination=None,
        max_shunt_deadband_slack_pu=0.0,
        balance_tolerance_pu=1e-4,
        ltc_voltage_band_pu=0.01,
        released_ltc_controls=(),
        ltc_control_retries=0,
    )
    monkeypatch.setattr(
        benchmark_integrated_acdc, "solve_integrated", lambda *args, **kwargs: result
    )
    monkeypatch.setattr(sys, "argv", ["benchmark", "case.dat", "--output", str(path), "--append"])
    benchmark_integrated_acdc.main()
    case = json.loads(path.read_text(encoding="utf-8"))["cases"][0]
    assert "attempts" not in case
    assert case["results"]["optimization_seconds"] == 0.25
    assert case["results"]["optimization_time_basis"] == "ipopt_cpu_seconds"
    assert case["results"]["min_voltage_pu"] == pytest.approx(0.9)
    assert case["results"]["max_voltage_pu"] == pytest.approx(1.05)
    assert case["results"]["shunt_deadband_relaxed"] is False
    assert "elapsed_seconds" not in case["results"]


def test_benchmark_plot_uses_recorded_times_and_iterations(tmp_path) -> None:
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from plot_bench import plot_benchmark

    path = tmp_path / "summary.json"
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "case": f"CASO0{i}-FLOW.dat",
                        "results": {
                            "converged": True,
                            "optimization_seconds": time,
                            "optimization_time_basis": "ipopt_cpu_seconds",
                            "iterations": count,
                        },
                    }
                    for i, time, count in [(1, 1.5, 10), (2, 4.2, 30)]
                ]
            }
        ),
        encoding="utf-8",
    )
    figure = plot_benchmark(path)
    try:
        assert len(figure.axes) == 2
        assert [bar.get_height() for bar in figure.axes[0].patches] == [1.5, 4.2]
        assert [bar.get_height() for bar in figure.axes[1].patches] == [10, 30]
        assert figure.axes[0].get_ylabel() == "CPU time (s)"
    finally:
        plt.close(figure)


def test_benchmark_plot_rejects_mixed_time_bases(tmp_path) -> None:
    pytest.importorskip("matplotlib")
    from plot_bench import plot_benchmark

    path = tmp_path / "summary.json"
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "case": f"case{i}.dat",
                        "results": {
                            "converged": True,
                            "optimization_seconds": 1.0,
                            "optimization_time_basis": basis,
                            "iterations": 10,
                        },
                    }
                    for i, basis in enumerate(("ipopt_cpu_seconds", "ipopt_wall_seconds"))
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="incomparable"):
        plot_benchmark(path)


def test_controlled_branch_power_matches_network_stamps() -> None:
    branch = ControlledBranch(
        from_bus=1,
        to_bus=2,
        admittance=2.0 - 8.0j,
        charging_pu=0.1,
        base_tap=1.05,
        base_phase=0.1,
        tap=1.05,
        phase=0.1,
        original_index=0,
        from_scale=1.02 * np.exp(0.03j),
        to_scale=0.98 * np.exp(-0.02j),
    )
    model = pyo.ConcreteModel()
    model._case = SimpleNamespace(bus_index={1: 0, 2: 1})
    model.vm = pyo.Var([0, 1], initialize={0: 1.04, 1: 0.97})
    model.va = pyo.Var([0, 1], initialize={0: 0.12, 1: -0.07})
    values = np.array([pyo.value(x) for x in _terminal_power(model, branch, 1.05)])
    vf = branch.from_scale * 1.04 * np.exp(0.12j)
    vt = branch.to_scale * 0.97 * np.exp(-0.07j)
    yff, yft, ytf, ytt = branch_stamps(
        branch.admittance, branch.charging_pu, branch.tap, branch.phase
    )
    sf = vf * np.conj(yff * vf + yft * vt)
    st = vt * np.conj(ytf * vf + ytt * vt)
    assert values == pytest.approx([sf.real, sf.imag, st.real, st.imag], abs=1e-10)


def test_branch_flow_equations_reproduce_ybus_injections() -> None:
    case = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case
    reduction = reduce_low_impedance_branches(case)
    voltage = reduction.case.initial_voltage
    model = _build_ac_model(reduction, voltage)
    actual = np.array(
        [
            complex(pyo.value(model.p_calculated[i]), pyo.value(model.q_calculated[i]))
            for i in model.DBAR
        ]
    )
    assert actual == pytest.approx(calculate_power(build_ybus(reduction.case), voltage))
    assert not any(
        component.local_name in ("Pfr", "Qfr", "Pto", "Qto")
        for component in model.component_objects(pyo.Var)
    )
    ybus = build_ybus(reduction.case)
    for i, j in model.DLIN:
        forward = voltage[i] * np.conj(ybus[i, j] * voltage[j])
        reverse = voltage[j] * np.conj(ybus[j, i] * voltage[i])
        assert complex(pyo.value(model.Pfr[i, j]), pyo.value(model.Qfr[i, j])) == pytest.approx(
            forward
        )
        assert complex(pyo.value(model.Pto[i, j]), pyo.value(model.Qto[i, j])) == pytest.approx(
            reverse
        )
    for i, bus in enumerate(reduction.case.buses):
        assert model.pgen[i].fixed == (bus.bus_type != BusType.SLACK)
        assert model.qgen[i].fixed == (bus.bus_type == BusType.PQ)
        assert model.vm[i].fixed == (bus.bus_type != BusType.PQ)


def test_model_stages_keep_component_responsibilities_separate() -> None:
    case = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case
    reduction = reduce_low_impedance_branches(case)
    data = integrated_acdc._network_data(case, reduction, reduction.case.initial_voltage, [])
    model = pyo.ConcreteModel()
    model._case = case
    integrated_acdc.define_sets(model, data)
    assert not list(model.component_objects(pyo.Param))
    integrated_acdc.define_parameters(model, data)
    assert not list(model.component_objects(pyo.Var))
    integrated_acdc.define_variables(model, data)
    assert not list(model.component_objects(pyo.Expression))
    assert not list(model.component_objects(pyo.Constraint))
    integrated_acdc.define_expressions(model, data)
    assert not list(model.component_objects(pyo.Constraint))
    integrated_acdc.define_constraints(model, data)
    assert not list(model.component_objects(pyo.Objective))
    integrated_acdc.define_objective(model)
    assert list(model.component_objects(pyo.Objective)) == [model.objective]


def test_case_constants_configure_integrated_model_and_newton(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = Path("tests/data/IEEE9-FLOW.dat").read_text(encoding="utf-8")
    text = text.replace('"TEPA" 0.01', '"TEPA" 0.02')
    text = text.replace('"TLTC" 0.01', '"TLTC" 0.03')
    text = text.replace('"ACIT" 30', '"ACIT" 7')
    path = tmp_path / "case.dat"
    path.write_text(text, encoding="utf-8")
    iterations = []
    original_solve = NewtonRaphsonPowerFlow.solve

    def capture(solver):
        iterations.append(solver.max_iterations)
        return original_solve(solver)

    monkeypatch.setattr(NewtonRaphsonPowerFlow, "solve", capture)
    model, _ = integrated_acdc.build_integrated_model(path)
    assert iterations == [7]
    assert model._case_balance_tolerance == pytest.approx(0.0002)
    assert model._ltc_voltage_band == pytest.approx(0.03)


def test_ltc_variables_use_case_voltage_band() -> None:
    model = pyo.ConcreteModel()
    model.LTC = pyo.Set(initialize=[0])
    model.vm = pyo.Var([0], initialize=1.1)
    case = SimpleNamespace(bus_index={1: 0})
    control = SimpleNamespace(
        shift_min=-0.1, shift_max=0.1, shift=0.0, controlled_scale=1.0, controlled_bus=1,
        setpoint=1.0,
    )
    integrated_acdc._define_tap_variables(model, case, [control], 0.02)
    assert model.ltc_error[0].bounds == (-0.02, 0.02)
    assert pyo.value(model.ltc_error[0]) == pytest.approx(0.02)


def test_converted_pwf_options_reach_integrated_model(tmp_path: Path) -> None:
    source = Path("tests/data/pwf/d_9nodes.pwf").read_text(encoding="utf-8")
    source = source.replace("QLIM L CREM L", "STEP D QLIM L CREM L")
    source = source.replace("DBAR\n", "DCTE\nTEPA 0.02 TLTC 0.03 ACIT 7\n99999\nDBAR\n", 1)
    pwf = tmp_path / "case.pwf"
    pwf.write_text(source, encoding="utf-8")
    dat = Pwf2DatParser(pwf).convert(tmp_path / "case.dat")
    model, _ = integrated_acdc.build_integrated_model(dat, warm_start=False)
    assert model._case_balance_tolerance == pytest.approx(0.0002)
    assert model._ltc_voltage_band == pytest.approx(0.03)
    assert model._case.options["STEP"] == "D"


def test_disabled_step_keeps_shunts_out_of_optimization() -> None:
    case = SimpleNamespace(options={"STEP": "D"}, switched_shunts=[object()])
    assert _shunt_controls(case) == []


def test_svc_initialization_predicts_limit_regions_without_fixing_outputs() -> None:
    case = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case
    pq = next(bus for bus in case.buses if bus.bus_type == BusType.PQ)
    pv = next(bus for bus in case.buses if bus.bus_type == BusType.PV)
    pq.voltage_pu = pv.voltage_pu = 1.0
    case.svcs = [
        SVC(pq.number, pq.number, "P", 0.05, 10.0, -50.0, 50.0, 0.95),
        SVC(pq.number, pq.number, "P", 0.05, 10.0, -50.0, 50.0, 1.05),
        SVC(pq.number, pq.number, "P", 0.05, 10.0, -50.0, 50.0, 1.0),
        SVC(pv.number, pv.number, "P", 0.05, 10.0, -50.0, 50.0, 0.95),
    ]
    voltage = case.initial_voltage
    assert _initial_svc_outputs(case, voltage) == pytest.approx({0: -0.5, 1: 0.5, 2: 0.1})
    reduction = reduce_low_impedance_branches(case)
    model = _build_ac_model(reduction, reduction.case.initial_voltage)
    assert [pyo.value(model.qsvc[i]) for i in model.DCER] == pytest.approx([-0.5, 0.5, 0.1, 0.1])
    assert all(not model.qsvc[i].fixed for i in model.DCER)
    assert all(
        abs(pyo.value(model.svc_droop[i].body - model.svc_droop[i].lower)) < 1e-10
        for i in model.DCER
    )


@pytest.mark.parametrize("generation", [0.0, 50.0])
def test_disconnected_islands_have_independent_balancing_references(generation: float) -> None:
    seed = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case.buses[0]
    buses = [
        replace(
            seed,
            number=number,
            bus_type=kind,
            p_generation_mw=output,
            q_generation_mvar=0.0,
            p_load_mw=0.0,
            q_load_mvar=0.0,
            shunt_susceptance_pu=0.0,
            voltage_pu=1.0,
            angle_radians=0.0,
            q_min_mvar=None,
            q_max_mvar=None,
        )
        for number, kind, output in [
            (1, BusType.SLACK, 50.0),
            (2, BusType.PQ, 0.0),
            (3, BusType.PV, generation),
            (4, BusType.PQ, 0.0),
        ]
    ]
    case = PowerFlowCase(
        base_mva=100.0,
        buses=buses,
        branches=[
            Branch(1, 2, 1, 0.01, 0.1, 0.0),
            Branch(3, 4, 1, 0.01, 0.1, 0.0),
        ],
    )
    reduction = reduce_low_impedance_branches(case)
    model = _build_ac_model(reduction, reduction.case.initial_voltage)
    assert [i for i in model.DBAR if model.va[i].fixed] == [0, 2]
    assert not model.pgen[0].fixed
    assert not model.pgen[2].fixed
    assert model.pgen[1].fixed and model.pgen[3].fixed


def test_prepared_q_limited_pv_keeps_voltage_free_and_reactive_limit() -> None:
    case = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case
    bus = next(bus for bus in case.buses if bus.bus_type == BusType.PV)
    bus.bus_type = BusType.PQ
    bus.q_min_mvar = -10.0
    bus.q_max_mvar = 20.0
    bus.q_generation_mvar = bus.q_max_mvar
    reduction = reduce_low_impedance_branches(case)
    model = _build_ac_model(reduction, reduction.case.initial_voltage)
    index = reduction.case.bus_index[bus.number]
    assert not model.vm[index].fixed
    assert model.qgen[index].fixed
    assert pyo.value(model.qgen[index]) == pytest.approx(0.2)
    assert model.qgen[index].lb == pytest.approx(0.2)
    assert model.qgen[index].ub == pytest.approx(0.2)


def test_ltc_regularization_and_seeded_control_error() -> None:
    case = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case
    source = case.branches[0]
    controlled = ControlledBranch(
        from_bus=source.from_bus,
        to_bus=source.to_bus,
        admittance=1 / complex(source.resistance_pu, source.reactance_pu),
        charging_pu=source.charging_pu,
        base_tap=source.tap_ratio,
        base_phase=source.phase_shift_radians,
        tap=source.tap_ratio,
        phase=source.phase_shift_radians,
        original_index=0,
    )
    voltage = case.buses[case.bus_index[source.to_bus]].voltage_pu
    case.tap_controls = [
        TapControl(
            mode="V",
            branches=[controlled],
            controlled_bus=source.to_bus,
            setpoint=voltage - 0.002,
            shift_min=-0.05,
            shift_max=0.05,
        )
    ]
    reduction = reduce_low_impedance_branches(case)
    model = _build_ac_model(reduction, reduction.case.initial_voltage)
    assert pyo.value(model.ltc_error[0]) == pytest.approx(0.002)
    assert pyo.value(model.ltc_target[0].body) == pytest.approx(0.0)
    assert pyo.value(model.ltc_deviation) == pytest.approx(0.0)
    initial_penalty = pyo.value(model.ltc_penalty)
    model.ltc_shift[0].set_value(0.02)
    assert pyo.value(model.ltc_deviation) == pytest.approx(0.02**2)
    assert pyo.value(model.ltc_penalty) - initial_penalty == pytest.approx(1e-6 * 0.02**2)


def test_loaded_island_without_generation_is_rejected() -> None:
    seed = NewtonRaphsonPowerFlow("tests/data/IEEE9-FLOW.dat").case.buses[0]
    bus = replace(
        seed,
        bus_type=BusType.PQ,
        p_generation_mw=0.0,
        p_min_mw=None,
        p_max_mw=None,
        p_load_mw=10.0,
    )
    reduction = reduce_low_impedance_branches(PowerFlowCase(100.0, [bus], []))
    with pytest.raises(ValueError, match="no active-power generation"):
        _build_ac_model(reduction, reduction.case.initial_voltage)


def test_rejects_nonterminal_dc_line() -> None:
    with pytest.raises(ValueError, match="two converter terminals"):
        _pole_controls({"DCLI": [{"I": "1", "J": "2"}]})


def test_rejects_shared_dc_buses() -> None:
    tables = {
        "DCNV": [
            {"Bdc": "1", "No": "1", "Modo": "R"},
            {"Bdc": "2", "No": "2", "Modo": "I"},
            {"Bdc": "3", "No": "3", "Modo": "I"},
        ],
        "DCCV": [
            {"No": "1", "F": "F"},
            {"No": "2", "TCnv": "P"},
            {"No": "3", "TCnv": "P"},
        ],
        "DCLI": [{"I": "1", "J": "2"}, {"I": "1", "J": "3"}],
    }
    with pytest.raises(ValueError, match="not an independent pole"):
        _pole_controls(tables)


def test_nonfinite_solution_value_is_rejected() -> None:
    with pytest.raises(ValueError, match="Non-finite balance"):
        _finite_value(float("nan"), "balance")


def test_ipopt_time_uses_reported_algorithm_and_evaluation_time() -> None:
    log = (
        "Total CPU secs in IPOPT (w/o function evaluations)   =  1.250\n"
        "Total CPU secs in NLP function evaluations           =  0.125\n"
    )
    assert _ipopt_time(log) == (1.375, "ipopt_cpu_seconds")
    assert _ipopt_time("Total seconds in IPOPT = 2.50") == (2.5, "ipopt_total_seconds")
    with pytest.raises(RuntimeError, match="did not report"):
        _ipopt_time("Total CPU secs in IPOPT (w/o function evaluations) = 1.25")


def test_missing_solver_solution_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        integrated_acdc,
        "build_integrated_model",
        lambda *args, **kwargs: (
            SimpleNamespace(_integrated_shunts=[], _case_balance_tolerance=1e-4),
            None,
        ),
    )
    result = SimpleNamespace(
        solver=SimpleNamespace(termination_condition="error"),
        solution=[],
    )
    monkeypatch.setattr(
        integrated_acdc, "_solve_model", lambda *args, **kwargs: (result, None, 1.0, "test")
    )
    with pytest.raises(RuntimeError, match="returned no solution"):
        solve_integrated("unused.dat")


@pytest.mark.parametrize("tolerance", [-1.0, float("nan"), float("inf")])
def test_invalid_acceptance_tolerance_is_rejected(tolerance: float) -> None:
    with pytest.raises(ValueError, match="tolerance must be finite and nonnegative"):
        solve_integrated("unused.dat", tolerance=tolerance)


@pytest.mark.parametrize(
    ("balance_error", "bound_error", "converged"),
    [(5e-5, 0.0, True), (2e-4, 0.0, False), (0.0, 2e-4, False)],
)
def test_solver_success_still_requires_independent_acceptance(
    monkeypatch: pytest.MonkeyPatch,
    balance_error: float,
    bound_error: float,
    converged: bool,
) -> None:
    model = pyo.ConcreteModel()
    model._integrated_shunts = []
    model._case_balance_tolerance = 1e-4
    model._ltc_voltage_band = 0.01
    model.DBAR = pyo.Set(initialize=[0])
    model.vm = pyo.Var(model.DBAR, bounds=(0.2, 2.0), initialize=1.0)
    model.va = pyo.Var(model.DBAR, initialize=0.0)
    model.p_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1 + balance_error)
    model.q_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1.0)
    model.control_limit = pyo.Constraint(expr=model.vm[0] <= 1 - bound_error)
    model.objective = pyo.Objective(expr=model.vm[0] ** 2)
    reduction = SimpleNamespace(expand_voltage=lambda voltage: voltage)
    solver_result = SimpleNamespace(
        solver=SimpleNamespace(termination_condition=integrated_acdc.TerminationCondition.optimal),
        solution=[object()],
    )
    monkeypatch.setattr(
        integrated_acdc, "build_integrated_model", lambda *args, **kwargs: (model, reduction)
    )
    monkeypatch.setattr(
        integrated_acdc,
        "_solve_model",
        lambda *args, **kwargs: (solver_result, 1, 0.1, "ipopt_cpu_seconds"),
    )
    result = solve_integrated("unused.dat")
    assert result.converged is converged
    assert result.max_balance_pu == pytest.approx(balance_error)
    assert result.max_constraint_violation == pytest.approx(max(balance_error, bound_error))


def test_case_balance_tolerance_does_not_weaken_other_constraints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = pyo.ConcreteModel()
    model._integrated_shunts = []
    model._case_balance_tolerance = 1e-3
    model._ltc_voltage_band = 0.01
    model.DBAR = pyo.Set(initialize=[0])
    model.vm = pyo.Var(model.DBAR, bounds=(0.2, 2.0), initialize=1.0)
    model.va = pyo.Var(model.DBAR, initialize=0.0)
    model.p_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1.0005)
    model.q_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1.0)
    model.control = pyo.Constraint(expr=model.vm[0] <= 1.0)
    model.objective = pyo.Objective(expr=model.vm[0] ** 2)
    reduction = SimpleNamespace(expand_voltage=lambda voltage: voltage)
    solver_result = SimpleNamespace(
        solver=SimpleNamespace(termination_condition=integrated_acdc.TerminationCondition.optimal),
        solution=[object()],
    )
    monkeypatch.setattr(
        integrated_acdc, "build_integrated_model", lambda *args, **kwargs: (model, reduction)
    )
    monkeypatch.setattr(
        integrated_acdc, "_solve_model", lambda *args: (solver_result, 1, 0.1, "ipopt_cpu_seconds")
    )
    assert solve_integrated("unused.dat").converged
    assert not solve_integrated("unused.dat", tolerance=1e-4).converged
    model.control.set_value(model.vm[0] <= 0.9998)
    assert not solve_integrated("unused.dat").converged


def test_infeasible_hard_shunt_retries_with_penalized_slack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shunt = SimpleNamespace(
        controlled_bus=1,
        control_voltage_scale=1.0,
        minimum_voltage_pu=0.95,
        maximum_voltage_pu=1.05,
    )
    model = pyo.ConcreteModel()
    model._case = SimpleNamespace(bus_index={1: 0})
    model._integrated_shunts = [shunt]
    model._integrated_ltc = []
    model._case_balance_tolerance = 1e-4
    model._ltc_voltage_band = 0.005
    model.DBAR = pyo.Set(initialize=[0])
    model.SWITCHED_SHUNT = pyo.Set(initialize=[0])
    model.vm = pyo.Var(model.DBAR, bounds=(0.2, 2.0), initialize=1.1)
    model.va = pyo.Var(model.DBAR, initialize=0.0)
    model.p_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1.1)
    model.q_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1.1)
    model.shunt_low_limit = pyo.Constraint(model.SWITCHED_SHUNT, rule=lambda m, i: m.vm[0] >= 0.95)
    model.shunt_high_limit = pyo.Constraint(model.SWITCHED_SHUNT, rule=lambda m, i: m.vm[0] <= 1.05)
    model.objective = pyo.Objective(expr=model.vm[0] ** 2)
    reduction = SimpleNamespace(expand_voltage=lambda voltage: voltage)
    calls = []

    def fake_solve(m, max_iterations, max_cpu_time):
        calls.append((max_iterations, max_cpu_time))
        if len(calls) == 1:
            return (
                SimpleNamespace(
                    solver=SimpleNamespace(
                        termination_condition=integrated_acdc.TerminationCondition.infeasible
                    ),
                    solution=[object()],
                ),
                7,
                2.0,
                "ipopt_cpu_seconds",
            )
        assert pyo.value(m.shunt_high[0]) == pytest.approx(0.05)
        return (
            SimpleNamespace(
                solver=SimpleNamespace(
                    termination_condition=integrated_acdc.TerminationCondition.optimal
                ),
                solution=[object()],
            ),
            3,
            1.0,
            "ipopt_cpu_seconds",
        )

    monkeypatch.setattr(
        integrated_acdc, "build_integrated_model", lambda *args, **kwargs: (model, reduction)
    )
    monkeypatch.setattr(integrated_acdc, "_solve_model", fake_solve)
    result = solve_integrated("unused.dat", max_iterations=20, max_cpu_time=10)
    assert result.converged
    assert result.shunt_deadband_relaxed
    assert result.hard_shunt_termination == "infeasible"
    assert result.max_shunt_deadband_slack_pu == pytest.approx(0.05)
    assert result.iterations == 10
    assert result.optimization_seconds == 3.0
    assert calls == [(20, 10), (13, 8.0)]


@pytest.mark.parametrize(
    ("bus", "setpoint", "shunt_scale", "tap_scale", "expected"),
    [
        (1, 0.92, 1.0, 1.0, True),
        (1, 1.0, 1.0, 1.0, False),
        (2, 0.92, 1.0, 1.0, False),
        (1, 0.9448, 1.0, 1.0, False),
        (1, -1.0, -1.0, 1.0, False),
        (1, -0.92, 1.0, -1.0, True),
        (1, 0.92, 0.0, 1.0, False),
    ],
)
def test_shunt_ltc_conflict_respects_bus_scale_and_tolerance(
    bus, setpoint, shunt_scale, tap_scale, expected
) -> None:
    shunt = SimpleNamespace(
        controlled_bus=1,
        control_voltage_scale=shunt_scale,
        minimum_voltage_pu=0.95,
        maximum_voltage_pu=1.05,
    )
    tap = SimpleNamespace(controlled_bus=bus, controlled_scale=tap_scale, setpoint=setpoint)
    model = SimpleNamespace(
        _integrated_shunts=[shunt], _integrated_ltc=[tap], _ltc_voltage_band=0.005
    )
    assert integrated_acdc._shunt_ltc_conflict(model, 1e-4) is expected


def test_shunt_conflict_uses_case_ltc_band() -> None:
    shunt = SimpleNamespace(
        controlled_bus=1, control_voltage_scale=1.0,
        minimum_voltage_pu=0.95, maximum_voltage_pu=1.05,
    )
    tap = SimpleNamespace(controlled_bus=1, controlled_scale=1.0, setpoint=0.942)
    model = SimpleNamespace(
        _integrated_shunts=[shunt], _integrated_ltc=[tap], _ltc_voltage_band=0.005
    )
    assert integrated_acdc._shunt_ltc_conflict(model, 1e-4)
    model._ltc_voltage_band = 0.01
    assert not integrated_acdc._shunt_ltc_conflict(model, 1e-4)


def test_proven_shunt_conflict_skips_hard_solve(monkeypatch: pytest.MonkeyPatch) -> None:
    shunt = SimpleNamespace(
        controlled_bus=1,
        control_voltage_scale=1.0,
        minimum_voltage_pu=0.95,
        maximum_voltage_pu=1.05,
    )
    model = pyo.ConcreteModel()
    model._case = SimpleNamespace(bus_index={1: 0})
    model._integrated_shunts = [shunt]
    model._integrated_ltc = [
        SimpleNamespace(controlled_bus=1, controlled_scale=1.0, setpoint=0.92)
    ]
    model._case_balance_tolerance = 1e-4
    model._ltc_voltage_band = 0.005
    model.DBAR = pyo.Set(initialize=[0])
    model.SWITCHED_SHUNT = pyo.Set(initialize=[0])
    model.vm = pyo.Var(model.DBAR, bounds=(0.2, 2.0), initialize=0.925)
    model.va = pyo.Var(model.DBAR, initialize=0.0)
    model.p_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 0.925)
    model.q_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 0.925)
    model.shunt_low_limit = pyo.Constraint(model.SWITCHED_SHUNT, rule=lambda m, i: m.vm[0] >= 0.95)
    model.shunt_high_limit = pyo.Constraint(model.SWITCHED_SHUNT, rule=lambda m, i: m.vm[0] <= 1.05)
    model.objective = pyo.Objective(expr=model.vm[0] ** 2)
    reduction = SimpleNamespace(expand_voltage=lambda voltage: voltage)
    calls = []

    def fake_solve(m, max_iterations, max_cpu_time):
        calls.append((max_iterations, max_cpu_time))
        assert pyo.value(m.shunt_low[0]) == pytest.approx(0.025)
        return (
            SimpleNamespace(
                solver=SimpleNamespace(
                    termination_condition=integrated_acdc.TerminationCondition.optimal
                ),
                solution=[object()],
            ),
            3,
            1.0,
            "ipopt_cpu_seconds",
        )

    monkeypatch.setattr(
        integrated_acdc, "build_integrated_model", lambda *args, **kwargs: (model, reduction)
    )
    monkeypatch.setattr(integrated_acdc, "_solve_model", fake_solve)
    result = solve_integrated("unused.dat", max_iterations=20, max_cpu_time=10)
    assert result.converged
    assert result.shunt_deadband_relaxed
    assert result.hard_shunt_termination == "proven_infeasible"
    assert result.max_shunt_deadband_slack_pu == pytest.approx(0.025)
    assert calls == [(20, 10)]


@pytest.mark.parametrize("voltage", [0.9, 1.1, 1.2])
def test_switched_shunt_adjusts_existing_reactive_balance(voltage: float) -> None:
    shunt = SimpleNamespace(
        fixed=False,
        maximum_q_mvar=100.0,
        minimum_q_mvar=0.0,
        current_q_mvar=20.0,
        bus=1,
        controlled_bus=1,
        control_voltage_scale=1.0,
        voltage_scale=1.0,
        minimum_voltage_pu=0.95,
        maximum_voltage_pu=1.15,
    )
    case = SimpleNamespace(
        switched_shunts=[shunt], bus_index={1: 0}, base_mva=100.0, options={}
    )
    model = pyo.ConcreteModel()
    model.vm = pyo.Var([0], initialize=voltage)
    model.q = pyo.Var([0], initialize=0.0)
    model.q_balance = pyo.Constraint([0], rule=lambda m, i: m.q[i] == 0.3)
    shunts = _shunt_controls(case)
    model.SWITCHED_SHUNT = pyo.Set(initialize=range(len(shunts)))
    _define_shunt_variables(model, case, shunts)
    _define_shunt_constraints(model, case, shunts)
    low, high = model.shunt_low_limit[0], model.shunt_high_limit[0]
    assert max(pyo.value(low.lower - low.body), 0.0) == pytest.approx(max(0.95 - voltage, 0.0))
    assert max(pyo.value(high.body - high.upper), 0.0) == pytest.approx(max(voltage - 1.15, 0.0))
    model.shunt_q[0].set_value(0.5)
    model.q[0].set_value(0.3 + (0.5 - 0.2) * voltage**2)
    constraint = model.q_balance[0]
    assert abs(pyo.value(constraint.body - constraint.lower)) < 1e-10


def test_pole_constraints_match_converter_equations() -> None:
    count, bridge, xohm, current = 2, 250.0, 6.25, 1.0
    alpha, gamma = 0.1, 0.4
    scale = 3 * math.sqrt(2) / math.pi
    drop = 3 / math.pi * xohm * current
    vr = count * (scale * bridge * math.cos(alpha) - drop)
    vi = count * (scale * bridge * math.cos(gamma) - drop)
    pole = HVDCLink(
        name="test",
        rectifier_bus=1,
        inverter_bus=2,
        rectifier_active_mw=vr * current,
        inverter_active_mw=vi * current,
        rectifier_reactive_mvar=0.0,
        inverter_reactive_mvar=0.0,
        p_dc_mw=vr * current,
        r_dc_ohm=(vr - vi) / current,
        vdc_rectifier_kv=vr,
        vdc_inverter_kv=vi,
        inverter_slack=True,
        alpha_deg=math.degrees(alpha),
        gamma_deg=math.degrees(gamma),
        xcr_percent=10.0,
        xci_percent=10.0,
        rectifier_bridge_voltage_kv=bridge,
        inverter_bridge_voltage_kv=bridge,
        rectifier_nominal_mva=1000.0,
        inverter_nominal_mva=1000.0,
        rectifier_poles=count,
        inverter_poles=count,
        tap_rectifier_min=0.9,
        tap_rectifier_max=1.1,
        tap_inverter_min=0.9,
        tap_inverter_max=1.1,
    )
    case = SimpleNamespace(hvdc_links=[pole], bus_index={1: 0, 2: 1}, base_mva=100.0)
    reduction = SimpleNamespace(case=case, link_sources=None)
    model = pyo.ConcreteModel()
    model.vm = pyo.Var([0, 1], initialize=1.0)
    model.p = pyo.Var([0, 1], initialize=0.0)
    model.q = pyo.Var([0, 1], initialize=0.0)
    model.p_balance = pyo.Constraint([0, 1], rule=lambda m, i: m.p[i] == 1.5)
    model.q_balance = pyo.Constraint([0, 1], rule=lambda m, i: m.q[i] == 2.5)
    controls = [({"AngMn": "0", "AngMx": "90"}, {"AngMn": "0", "AngMx": "90"})]
    data = _prepare_poles(reduction, controls)
    model.HVDC = pyo.Set(initialize=data.active)
    model.TERMINAL = pyo.Set(
        dimen=2, initialize=[(i, side) for i in data.active for side in (0, 1)]
    )
    _define_pole_parameters(model, data)
    _define_pole_variables(model, data)
    _define_pole_constraints(model, data)
    for component in (
        model.dc_line,
        model.dc_power_order,
        model.converter_voltage,
        model.converter_commutation,
        model.converter_power_factor,
        model.converter_reactive,
    ):
        for constraint in component.values():
            assert abs(pyo.value(constraint.body - constraint.lower)) < 1e-8
    for side, theta in enumerate((alpha, gamma)):
        mu = math.acos(math.cos(theta) - math.sqrt(2) * xohm * current / bridge) - theta
        phi = math.acos(0.5 * (math.cos(theta) + math.cos(theta + mu)))
        model.converter_overlap[0, side].set_value(mu)
        model.converter_power_angle[0, side].set_value(phi)
        model.converter_q[0, side].set_value(
            scale * count * current * bridge * math.sin(phi) / case.base_mva
        )
    for component in (
        model.dc_line,
        model.dc_power_order,
        model.converter_voltage,
        model.converter_commutation,
        model.converter_power_factor,
        model.converter_reactive,
    ):
        for constraint in component.values():
            assert abs(pyo.value(constraint.body - constraint.lower)) < 1e-8
    for side in (0, 1):
        model.p[side].set_value(1.5)
        model.q[side].set_value(2.5 - pyo.value(model.converter_q[0, side]))
        for constraint in (model.p_balance[side], model.q_balance[side]):
            assert abs(pyo.value(constraint.body - constraint.lower)) < 1e-8


def test_fixed_tap_feasibility_keeps_control_penalties() -> None:
    model = pyo.ConcreteModel()
    model.LTC = pyo.Set(initialize=[0])
    model.ORIGINAL_BUS = pyo.Set(initialize=[0])
    model.ltc_shift = pyo.Var(model.LTC, initialize=0.1)
    model.ltc_error = pyo.Var(model.LTC, initialize=0.02)
    model.voltage_lower_slack = pyo.Var(model.ORIGINAL_BUS, initialize=0.01)
    model.voltage_upper_slack = pyo.Var(model.ORIGINAL_BUS, initialize=0)
    model.angle_lower_slack = pyo.Var(model.ORIGINAL_BUS, initialize=0)
    model.angle_upper_slack = pyo.Var(model.ORIGINAL_BUS, initialize=0)
    model.svc_penalty = pyo.Expression(expr=0.001)
    model.generation = pyo.Var(initialize=2)
    model.objective = pyo.Objective(expr=model.generation**2)
    model.control = pyo.Constraint(expr=model.ltc_shift[0] <= 0.2)

    integrated_acdc._use_fixed_tap_feasibility_objective(model)

    assert model.ltc_shift[0].fixed
    assert pyo.value(model.ltc_shift[0]) == pytest.approx(0.1)
    assert model.control.active
    assert pyo.value(model.objective) == pytest.approx(11.4)
    model.generation.set_value(10)
    assert pyo.value(model.objective) == pytest.approx(11.4)
    model.voltage_lower_slack[0].set_value(0.02)
    assert pyo.value(model.objective) == pytest.approx(21.4)


def test_initial_ltc_release_targets_only_inconsistent_fixed_controls() -> None:
    model = pyo.ConcreteModel()
    model.LTC = pyo.Set(initialize=[0, 1])
    model.ltc_shift = pyo.Var(model.LTC, initialize=0)
    model.ltc_shift[0].fix()
    model.ltc_shift[1].fix()
    model.error = pyo.Var(model.LTC, initialize=0)
    model.ltc_target = pyo.Constraint(
        model.LTC, rule=lambda m, i: m.error[i] == (0.01 if i == 0 else 0.0)
    )
    model._integrated_ltc = [
        SimpleNamespace(controlled_bus=101),
        SimpleNamespace(controlled_bus=102),
    ]
    released = integrated_acdc._release_inconsistent_ltc_targets(
        model, "initial_target_violation"
    )
    assert released == [(0, 101, "initial_target_violation")]
    assert not model.ltc_shift[0].fixed
    assert model.ltc_shift[1].fixed


@pytest.mark.parametrize("max_iterations", [7, 20])
def test_failed_fixed_tap_solve_releases_violated_target_within_budget(
    monkeypatch: pytest.MonkeyPatch, max_iterations: int
) -> None:
    model = pyo.ConcreteModel()
    model._integrated_shunts = []
    model._integrated_ltc = [SimpleNamespace(controlled_bus=101)]
    model._case_balance_tolerance = 1e-4
    model._ltc_voltage_band = 0.01
    model.DBAR = pyo.Set(initialize=[0])
    model.LTC = pyo.Set(initialize=[0])
    model.ORIGINAL_BUS = pyo.Set(initialize=[0])
    model.SWITCHED_SHUNT = pyo.Set(initialize=[])
    model.vm = pyo.Var(model.DBAR, bounds=(0.2, 2.0), initialize=1.0)
    model.va = pyo.Var(model.DBAR, initialize=0.0)
    model.ltc_shift = pyo.Var(model.LTC, initialize=0.1)
    model.ltc_error = pyo.Var(model.LTC, bounds=(-0.01, 0.01), initialize=0)
    model.ltc_target = pyo.Constraint(
        model.LTC, rule=lambda m, i: m.vm[0] - 1 == m.ltc_error[i]
    )
    model.p_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1)
    model.q_balance = pyo.Constraint(model.DBAR, rule=lambda m, i: m.vm[i] == 1)
    for name in (
        "voltage_lower_slack",
        "voltage_upper_slack",
        "angle_lower_slack",
        "angle_upper_slack",
    ):
        model.add_component(name, pyo.Var(model.ORIGINAL_BUS, initialize=0))
    model.svc_penalty = pyo.Expression(expr=0)
    model.objective = pyo.Objective(expr=model.vm[0] ** 2)
    reduction = SimpleNamespace(expand_voltage=lambda voltage: voltage)
    calls = []

    def fake_solve(m, iterations, cpu):
        calls.append((iterations, cpu))
        if len(calls) == 1:
            assert m.ltc_shift[0].fixed
            m.vm[0].set_value(1.02)
            termination = integrated_acdc.TerminationCondition.infeasible
            count, elapsed = 7, 2.0
        else:
            assert not m.ltc_shift[0].fixed
            assert pyo.value(m.vm[0]) == pytest.approx(1.0)
            termination = integrated_acdc.TerminationCondition.optimal
            count, elapsed = 3, 1.0
        return (
            SimpleNamespace(
                solver=SimpleNamespace(termination_condition=termination), solution=[1]
            ),
            count,
            elapsed,
            "ipopt_cpu_seconds",
        )

    monkeypatch.setattr(
        integrated_acdc, "build_integrated_model", lambda *args, **kwargs: (model, reduction)
    )
    monkeypatch.setattr(integrated_acdc, "_solve_model", fake_solve)
    result = solve_integrated(
        "unused.dat",
        fixed_tap_feasibility=True,
        max_iterations=max_iterations,
        max_cpu_time=10,
    )
    if max_iterations == 7:
        assert not result.converged
        assert result.released_ltc_controls == ()
        assert calls == [(7, 10)]
    else:
        assert result.converged
        assert result.released_ltc_controls == ((0, 101, "solver_target_violation"),)
        assert result.ltc_control_retries == 1
        assert result.iterations == 10
        assert result.optimization_seconds == 3.0
        assert calls == [(20, 10), (13, 8.0)]


@pytest.mark.parametrize("fixed_tap_feasibility", [False, True])
def test_integrated_ieee9_solves(fixed_tap_feasibility: bool) -> None:
    result = solve_integrated(
        "tests/data/IEEE9-FLOW.dat",
        max_cpu_time=30,
        fixed_tap_feasibility=fixed_tap_feasibility,
    )
    assert result.converged, (result.termination, result.max_constraint_violation)
    assert result.max_balance_pu <= 1e-4
    assert result.optimization_seconds >= 0.0
    assert result.optimization_time_basis in {"ipopt_cpu_seconds", "ipopt_total_seconds"}
