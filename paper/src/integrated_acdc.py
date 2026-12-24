"""Experimental paper-inspired simultaneous AC/DC power-flow model.

This module intentionally remains separate from pf_tool's production solvers.
"""

from __future__ import annotations

import logging
import math
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pyomo.environ as pyo
from pyomo.opt import TerminationCondition
from scipy.sparse.csgraph import connected_components

from pf_tool.acopf import ACOptimalPowerFlow
from pf_tool.models.bus import Bus, BusType
from pf_tool.models.case import PowerFlowCase
from pf_tool.models.network_reduction import ReducedCase
from pf_tool.models.shunt import SwitchedShunt
from pf_tool.models.svc import active_svc_states, refresh_svc_limits
from pf_tool.models.transformer import ControlledBranch, TapControl
from pf_tool.optimization import _parse_ipopt_iterations
from pf_tool.utils.dat_parser import parse_dat_file
from pf_tool.utils.network import build_ybus, calculate_power

_DEFAULT_LTC_ERROR_LIMIT = 0.01
_CONSTRAINT_TOLERANCE = 1e-4


@dataclass(frozen=True)
class IntegratedResult:
    converged: bool
    termination: str
    iterations: int | None
    optimization_seconds: float
    optimization_time_basis: str
    max_balance_pu: float
    max_constraint_violation: float
    objective: float
    voltage: np.ndarray
    shunt_deadband_relaxed: bool = False
    hard_shunt_termination: str | None = None
    max_shunt_deadband_slack_pu: float = 0.0
    balance_tolerance_pu: float = 1e-4
    ltc_voltage_band_pu: float = _DEFAULT_LTC_ERROR_LIMIT
    released_ltc_controls: tuple[tuple[int, int, str], ...] = ()
    ltc_control_retries: int = 0


@dataclass(frozen=True)
class _NetworkData:
    case: PowerFlowCase
    reference: PowerFlowCase
    reduction: ReducedCase
    voltage: np.ndarray
    buses: list[Bus]
    initial_power: np.ndarray
    entries: dict[tuple[int, int], complex]
    branches: list[tuple[int, int]]
    outgoing: dict[int, list[tuple[int, int]]]
    incoming: dict[int, list[tuple[int, int]]]
    svc_by_bus: dict[int, list[int]]
    pgen_indices: list[int]
    angle_references: list[int]
    taps: list[TapControl]
    shunts: list[SwitchedShunt]
    poles: _PoleData
    ltc_voltage_band: float


@dataclass(frozen=True)
class _PoleData:
    case: PowerFlowCase
    sources: list[int]
    controls: list[tuple[dict[str, str], dict[str, str]]]
    active: list[int]

    def angle_bounds(self, _model: Any, i: int, side: int) -> tuple[float, float]:
        row = self.controls[self.sources[i]][side]
        lo = float(row.get("AngMn", row.get("Ang", 0.0)))
        hi = float(row.get("AngMx", row.get("Ang", 0.0)))
        if hi < lo:
            raise ValueError(f"Invalid converter angle limits on pole {i}")
        return math.radians(lo), math.radians(hi)

    def tap_bounds(self, _model: Any, i: int, side: int) -> tuple[float, float]:
        pole = self.case.hvdc_links[i]
        lo = pole.tap_rectifier_min if side == 0 else pole.tap_inverter_min
        hi = pole.tap_rectifier_max if side == 0 else pole.tap_inverter_max
        if lo <= 0.0 or hi < lo:
            raise ValueError(f"Invalid converter tap limits on pole {i}")
        return lo, hi

    def parameters(self, i: int, side: int) -> tuple[float, float, int, float, int]:
        pole = self.case.hvdc_links[i]
        bus = pole.rectifier_bus if side == 0 else pole.inverter_bus
        bridge = pole.rectifier_bridge_voltage_kv if side == 0 else pole.inverter_bridge_voltage_kv
        nominal = pole.rectifier_nominal_mva if side == 0 else pole.inverter_nominal_mva
        xpercent = pole.xcr_percent if side == 0 else pole.xci_percent
        count = pole.rectifier_poles if side == 0 else pole.inverter_poles
        scale = pole.rectifier_voltage_scale if side == 0 else pole.inverter_voltage_scale
        return (
            bridge,
            xpercent / 100.0 * bridge**2 / nominal,
            count,
            scale,
            self.case.bus_index[bus],
        )


def _ipopt_time(log_text: str) -> tuple[float, str]:
    total = re.search(r"Total seconds in IPOPT\s*=\s*([0-9.eE+-]+)", log_text)
    if total is not None:
        return float(total.group(1)), "ipopt_total_seconds"
    algorithm = re.search(
        r"Total CPU secs in IPOPT \(w/o function evaluations\)\s*=\s*([0-9.eE+-]+)",
        log_text,
    )
    functions = re.search(
        r"Total CPU secs in NLP function evaluations\s*=\s*([0-9.eE+-]+)", log_text
    )
    if algorithm is None or functions is None:
        raise RuntimeError("Ipopt did not report its optimization time")
    return float(algorithm.group(1)) + float(functions.group(1)), "ipopt_cpu_seconds"


def _solve_model(
    model: pyo.ConcreteModel, max_iterations: int, max_cpu_time: float
) -> tuple[Any, int | None, float, str]:
    solver = pyo.SolverFactory("ipopt")
    if solver is None or not solver.available(exception_flag=False):
        raise RuntimeError("Ipopt is not available on PATH")
    solver.options.update(
        {
            "max_iter": int(max_iterations),
            "max_cpu_time": float(max_cpu_time),
            "tol": 1.0e-6,
            "acceptable_tol": 1.0e-4,
            "constr_viol_tol": 1.0e-8,
            "acceptable_constr_viol_tol": 1.0e-7,
            "mu_strategy": "adaptive",
        }
    )
    log_path: Path | None = None
    logger = logging.getLogger("pyomo.core")
    previous_level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        with tempfile.NamedTemporaryFile(
            prefix="integrated-acdc-ipopt-", suffix=".log", delete=False
        ) as log:
            log_path = Path(log.name)
        results = solver.solve(model, logfile=str(log_path), load_solutions=False)
        if len(results.solution) > 0:
            model.solutions.load_from(results)
        text = log_path.read_text(encoding="utf-8", errors="replace")
        seconds, basis = _ipopt_time(text)
        if not math.isfinite(seconds) or seconds < 0:
            raise RuntimeError(f"Invalid Ipopt optimization time: {seconds}")
        return results, _parse_ipopt_iterations(text), seconds, basis
    finally:
        logger.setLevel(previous_level)
        if log_path is not None:
            log_path.unlink(missing_ok=True)


def _finite_value(expression: Any, label: str) -> float:
    value = float(pyo.value(expression))
    if not math.isfinite(value):
        raise ValueError(f"Non-finite {label}: {value}")
    return value


def _pole_controls(tables: dict[str, list[dict[str, str]]]) -> list[tuple[dict, dict]]:
    """Resolve the same two-terminal, power-controlled poles as pf_tool."""
    converters = {}
    for row in tables.get("DCNV", []):
        if row.get("O", "A").upper() == "A":
            dc_bus = int(float(row["Bdc"]))
            if dc_bus in converters:
                raise ValueError(f"Multiple converters at DC bus {dc_bus} are not supported")
            converters[dc_bus] = row
    controls = {
        int(float(row["No"])): row
        for row in tables.get("DCCV", [])
        if row.get("O", "A").upper() == "A"
    }
    poles = []
    used_dc_buses: set[int] = set()
    for line in tables.get("DCLI", []):
        if line.get("O", "A").upper() != "A":
            continue
        endpoints = (int(float(line["I"])), int(float(line["J"])))
        if endpoints[0] == endpoints[1] or used_dc_buses.intersection(endpoints):
            raise ValueError(f"DC line {line['I']}-{line['J']} is not an independent pole")
        used_dc_buses.update(endpoints)
        first = converters.get(endpoints[0])
        second = converters.get(endpoints[1])
        if first is None or second is None:
            raise ValueError(f"DC line {line['I']}-{line['J']} has no two converter terminals")
        rectifier, inverter = (
            (first, second) if first.get("Modo", "").upper() == "R" else (second, first)
        )
        if rectifier.get("Modo", "").upper() != "R" or inverter.get("Modo", "").upper() != "I":
            raise ValueError(f"DC line {line['I']}-{line['J']} is not a rectifier-inverter pole")
        rc = controls.get(int(float(rectifier["No"])))
        ic = controls.get(int(float(inverter["No"])))
        if rc is None or ic is None:
            raise ValueError(f"DC line {line['I']}-{line['J']} is missing converter controls")
        rs = rc.get("F", "N").upper() == "F"
        ins = ic.get("F", "N").upper() == "F"
        if rs == ins or (ic if rs else rc).get("TCnv", "").upper() != "P":
            raise ValueError(
                f"DC line {line['I']}-{line['J']} needs one slack and one power control"
            )
        poles.append((rc, ic))
    return poles


def _terminal_power(
    model: pyo.ConcreteModel, branch: ControlledBranch, tap: Any
) -> tuple[Any, Any, Any, Any]:
    indices = model._case.bus_index
    f, t = indices[branch.from_bus], indices[branch.to_bus]
    vf = abs(branch.from_scale) * model.vm[f]
    vt = abs(branch.to_scale) * model.vm[t]
    delta = (
        model.va[f]
        - model.va[t]
        + float(np.angle(branch.from_scale) - np.angle(branch.to_scale))
        - branch.phase
    )
    g, b = branch.admittance.real, branch.admittance.imag
    charging = branch.charging_pu / 2.0
    cross = vf * vt / tap
    return (
        g * vf**2 / tap**2 - cross * (g * pyo.cos(delta) + b * pyo.sin(delta)),
        -(b + charging) * vf**2 / tap**2 - cross * (g * pyo.sin(delta) - b * pyo.cos(delta)),
        g * vt**2 - cross * (g * pyo.cos(delta) - b * pyo.sin(delta)),
        -(b + charging) * vt**2 + cross * (g * pyo.sin(delta) + b * pyo.cos(delta)),
    )


def _tap_controls(case: PowerFlowCase) -> list[TapControl]:
    return [
        control
        for control in case.tap_controls
        if control.enabled and control.mode == "V" and control.shift_max > control.shift_min
    ]


def _define_tap_variables(
    model: pyo.ConcreteModel,
    case: PowerFlowCase,
    controls: list[TapControl],
    voltage_band: float,
) -> None:
    model.ltc_shift = pyo.Var(
        model.LTC,
        bounds=lambda _m, i: (controls[i].shift_min, controls[i].shift_max),
        initialize=lambda _m, i: min(
            max(controls[i].shift, controls[i].shift_min), controls[i].shift_max
        ),
    )
    model.ltc_error = pyo.Var(
        model.LTC, bounds=(-voltage_band, voltage_band), initialize=0.0
    )
    for i, control in enumerate(controls):
        measured = control.controlled_scale * pyo.value(
            model.vm[case.bus_index[control.controlled_bus]]
        )
        model.ltc_error[i].set_value(
            float(np.clip(measured - control.setpoint, -voltage_band, voltage_band))
        )


def _define_tap_constraints(
    model: pyo.ConcreteModel, case: PowerFlowCase, controls: list[TapControl]
) -> None:
    model.ltc_target = pyo.Constraint(
        model.LTC,
        rule=lambda m, i: (
            controls[i].controlled_scale * m.vm[case.bus_index[controls[i].controlled_bus]]
            - controls[i].setpoint
            == m.ltc_error[i]
        ),
    )


def _define_tap_expressions(model: pyo.ConcreteModel, controls: list[TapControl]) -> None:
    model.ltc_deviation = pyo.Expression(
        expr=sum((model.ltc_shift[i] - control.shift) ** 2 for i, control in enumerate(controls))
    )
    model.ltc_penalty = pyo.Expression(
        expr=sum(model.ltc_error[i] ** 2 for i in model.LTC) + 1.0e-6 * model.ltc_deviation
    )
    changes: dict[int, list[tuple[Any, Any]]] = {}
    seen: set[int] = set()
    for i, control in enumerate(controls):
        for branch in control.branches:
            if id(branch) in seen:
                raise ValueError("A transformer belongs to multiple LTC groups")
            seen.add(id(branch))
            if branch.base_tap + control.shift_min <= 0.0:
                raise ValueError(
                    f"Nonpositive tap bound on branch {branch.from_bus}-{branch.to_bus}"
                )
            variable = _terminal_power(model, branch, branch.base_tap + model.ltc_shift[i])
            fixed = _terminal_power(model, branch, branch.tap)
            for bus, offset in ((branch.from_bus, 0), (branch.to_bus, 2)):
                changes.setdefault(model._case.bus_index[bus], []).append(
                    (variable[offset] - fixed[offset], variable[offset + 1] - fixed[offset + 1])
                )
    for index, terms in changes.items():
        model.p_calculated[index].expr += sum(p for p, _q in terms)
        model.q_calculated[index].expr += sum(q for _p, q in terms)
    model._integrated_ltc = controls


def _shunt_controls(case: PowerFlowCase) -> list[SwitchedShunt]:
    if case.options.get("STEP", "L") != "L":
        return []
    return [
        shunt
        for shunt in case.switched_shunts
        if not shunt.fixed
        and shunt.maximum_q_mvar > shunt.minimum_q_mvar
        and shunt.bus in case.bus_index
        and shunt.controlled_bus in case.bus_index
    ]


def _define_shunt_variables(
    model: pyo.ConcreteModel, case: PowerFlowCase, shunts: list[SwitchedShunt]
) -> None:
    model.shunt_q = pyo.Var(
        model.SWITCHED_SHUNT,
        bounds=lambda _m, i: (
            shunts[i].minimum_q_mvar / case.base_mva,
            shunts[i].maximum_q_mvar / case.base_mva,
        ),
        initialize=lambda _m, i: float(
            np.clip(
                shunts[i].current_q_mvar,
                shunts[i].minimum_q_mvar,
                shunts[i].maximum_q_mvar,
            )
            / case.base_mva
        ),
    )


def _define_shunt_constraints(
    model: pyo.ConcreteModel, case: PowerFlowCase, shunts: list[SwitchedShunt]
) -> None:
    model.shunt_low_limit = pyo.Constraint(
        model.SWITCHED_SHUNT,
        rule=lambda m, i: (
            shunts[i].control_voltage_scale * m.vm[case.bus_index[shunts[i].controlled_bus]]
            >= shunts[i].minimum_voltage_pu
        ),
    )
    model.shunt_high_limit = pyo.Constraint(
        model.SWITCHED_SHUNT,
        rule=lambda m, i: (
            shunts[i].control_voltage_scale * m.vm[case.bus_index[shunts[i].controlled_bus]]
            <= shunts[i].maximum_voltage_pu
        ),
    )
    by_bus: dict[int, list[Any]] = {}
    for i, shunt in enumerate(shunts):
        index = case.bus_index[shunt.bus]
        by_bus.setdefault(index, []).append(
            (model.shunt_q[i] - shunt.current_q_mvar / case.base_mva)
            * (shunt.voltage_scale * model.vm[index]) ** 2
        )
    for index, terms in by_bus.items():
        previous = model.q_balance[index]
        model.q_balance[index].set_value(previous.body - previous.lower == sum(terms))
    model._integrated_shunts = shunts


def _relax_shunt_deadbands(model: pyo.ConcreteModel) -> None:
    case = model._case
    shunts = model._integrated_shunts
    model.shunt_low = pyo.Var(model.SWITCHED_SHUNT, within=pyo.NonNegativeReals, initialize=0.0)
    model.shunt_high = pyo.Var(model.SWITCHED_SHUNT, within=pyo.NonNegativeReals, initialize=0.0)
    for i, shunt in enumerate(shunts):
        controlled = shunt.control_voltage_scale * model.vm[case.bus_index[shunt.controlled_bus]]
        value = _finite_value(controlled, f"shunt {i} controlled voltage")
        model.shunt_low[i].set_value(max(shunt.minimum_voltage_pu - value, 0.0))
        model.shunt_high[i].set_value(max(value - shunt.maximum_voltage_pu, 0.0))
        model.shunt_low_limit[i].set_value(
            controlled + model.shunt_low[i] >= shunt.minimum_voltage_pu
        )
        model.shunt_high_limit[i].set_value(
            controlled - model.shunt_high[i] <= shunt.maximum_voltage_pu
        )
    model.shunt_penalty = pyo.Expression(
        expr=sum(model.shunt_low[i] + model.shunt_high[i] for i in model.SWITCHED_SHUNT)
    )
    model.objective.set_value(model.objective.expr + 1000.0 * model.shunt_penalty)


def _shunt_ltc_conflict(model: pyo.ConcreteModel, tolerance: float) -> bool:
    """Detect incompatible hard voltage bands, allowing for acceptance tolerances."""
    if not model._integrated_shunts:
        return False
    by_bus: dict[int, list[tuple[float, float, float]]] = {}
    for control in model._integrated_ltc:
        scale = control.controlled_scale
        if scale == 0:
            continue
        low, high = sorted(
            (
                (control.setpoint - model._ltc_voltage_band) / scale,
                (control.setpoint + model._ltc_voltage_band) / scale,
            )
        )
        by_bus.setdefault(control.controlled_bus, []).append((low, high, abs(scale)))
    for shunt in model._integrated_shunts:
        scale = shunt.control_voltage_scale
        if scale == 0:
            continue
        low, high = sorted((shunt.minimum_voltage_pu / scale, shunt.maximum_voltage_pu / scale))
        for tap_low, tap_high, tap_scale in by_bus.get(shunt.controlled_bus, []):
            allowance = tolerance / abs(scale) + 2 * tolerance / tap_scale + 1e-10
            if max(low, tap_low) - min(high, tap_high) > allowance:
                return True
    return False


def _define_svc_variables(model: pyo.ConcreteModel, case: PowerFlowCase) -> None:
    for svc in case.svcs:
        if svc.controlled_bus not in case.bus_index:
            raise ValueError(f"SVC at bus {svc.bus} has an unknown controlled bus")
    model.svc_control_error = pyo.Var(
        model.DCER,
        within=pyo.Reals,
        initialize=lambda m, i: (
            case.svcs[i].control_voltage_scale
            * pyo.value(m.vm[case.bus_index[case.svcs[i].controlled_bus]])
            - case.svcs[i].reference_voltage
            + case.svcs[i].slope
            * (
                pyo.value(m.qsvc[i])
                / (
                    case.svcs[i].device_voltage_scale
                    * pyo.value(m.vm[case.bus_index[case.svcs[i].bus]])
                )
                if case.svcs[i].mode.upper() == "I"
                else pyo.value(m.qsvc[i])
            )
        ),
    )


def _define_svc_constraints(model: pyo.ConcreteModel, case: PowerFlowCase) -> None:
    def control_rule(m: pyo.ConcreteModel, i: int) -> Any:
        svc = case.svcs[i]
        if svc.controlled_bus not in case.bus_index:
            raise ValueError(f"SVC at bus {svc.bus} has an unknown controlled bus")
        device = svc.device_voltage_scale * m.vm[case.bus_index[svc.bus]]
        controlled = svc.control_voltage_scale * m.vm[case.bus_index[svc.controlled_bus]]
        droop = m.qsvc[i] / device if svc.mode.upper() == "I" else m.qsvc[i]
        return controlled - svc.reference_voltage + svc.slope * droop == m.svc_control_error[i]

    model.svc_droop = pyo.Constraint(model.DCER, rule=control_rule)


def _prepare_poles(
    reduction: ReducedCase, controls: list[tuple[dict[str, str], dict[str, str]]]
) -> _PoleData:
    case = reduction.case
    sources = reduction.link_sources
    if sources is None:
        sources = list(range(len(case.hvdc_links)))
    if len(controls) != len(sources) or len(case.hvdc_links) != len(sources):
        raise ValueError("Some DC poles are unsupported or were lost in network reduction")
    poles = case.hvdc_links
    active = [i for i, pole in enumerate(poles) if pole.p_dc_mw > 1e-10]
    for i in active:
        pole = poles[i]
        if (
            min(
                pole.vdc_rectifier_kv,
                pole.vdc_inverter_kv,
                pole.rectifier_bridge_voltage_kv,
                pole.inverter_bridge_voltage_kv,
                pole.rectifier_nominal_mva,
                pole.inverter_nominal_mva,
            )
            <= 0.0
        ):
            raise ValueError(f"Missing positive converter parameters for pole {i}")
    return _PoleData(case, sources, controls, active)


def _define_pole_parameters(model: pyo.ConcreteModel, data: _PoleData) -> None:
    poles = data.case.hvdc_links
    model.Rdc = pyo.Param(model.HVDC, initialize=lambda _m, i: poles[i].r_dc_ohm)
    model.Pdc = pyo.Param(model.HVDC, initialize=lambda _m, i: poles[i].p_dc_mw)

    parameters = data.parameters
    model.Vbridge = pyo.Param(model.TERMINAL, initialize=lambda _m, i, s: parameters(i, s)[0])
    model.Xcomm = pyo.Param(model.TERMINAL, initialize=lambda _m, i, s: parameters(i, s)[1])
    model.Nbridge = pyo.Param(model.TERMINAL, initialize=lambda _m, i, s: parameters(i, s)[2])
    model.Vscale = pyo.Param(model.TERMINAL, initialize=lambda _m, i, s: parameters(i, s)[3])
    model.converter_bus = pyo.Param(
        model.TERMINAL,
        within=pyo.NonNegativeIntegers,
        initialize=lambda _m, i, s: parameters(i, s)[4],
    )


def _define_pole_variables(model: pyo.ConcreteModel, data: _PoleData) -> None:
    case = data.case
    poles = case.hvdc_links
    parameters, angle_bounds, tap_bounds = data.parameters, data.angle_bounds, data.tap_bounds
    initial: dict[tuple[int, int], tuple[float, float, float, float, float]] = {}
    for i, side in model.TERMINAL:
        pole = poles[i]
        bridge, xohm, count, scale, bus = parameters(i, side)
        current = pole.current_ka
        vdc = pole.vdc_rectifier_kv if side == 0 else pole.vdc_inverter_kv
        ac_voltage = bridge * scale * float(pyo.value(model.vm[bus]))
        emf = 3.0 * math.sqrt(2.0) / math.pi * ac_voltage
        drop = 3.0 / math.pi * xohm * current
        angle = math.radians(pole.alpha_deg if side == 0 else pole.gamma_deg)
        angle = float(np.clip(angle, *angle_bounds(model, i, side)))
        tap = float(
            np.clip(emf * math.cos(angle) / (vdc / count + drop), *tap_bounds(model, i, side))
        )
        cosine = (vdc / count + drop) * tap / emf
        if -1.0 <= cosine <= 1.0:
            angle = float(np.clip(math.acos(cosine), *angle_bounds(model, i, side)))
        overlap_cosine = math.cos(angle) - math.sqrt(2.0) * xohm * current * tap / ac_voltage
        overlap = max(0.0, math.acos(float(np.clip(overlap_cosine, -1.0, 1.0))) - angle)
        overlap = min(overlap, math.pi / 2)
        phi = math.acos(
            float(np.clip((math.cos(angle) + math.cos(angle + overlap)) / 2, -1.0, 1.0))
        )
        reactive = count * emf * current * math.sin(phi) / (tap * case.base_mva)
        initial[i, side] = tap, angle, overlap, phi, reactive
    model.dc_current = pyo.Var(
        model.HVDC, within=pyo.NonNegativeReals, initialize=lambda _m, i: poles[i].current_ka
    )
    model.dc_voltage = pyo.Var(
        model.TERMINAL,
        within=pyo.PositiveReals,
        initialize=lambda _m, i, side: (
            poles[i].vdc_rectifier_kv if side == 0 else poles[i].vdc_inverter_kv
        ),
    )
    model.converter_tap = pyo.Var(
        model.TERMINAL,
        bounds=tap_bounds,
        initialize=lambda _m, i, side: initial[i, side][0],
    )
    model.converter_angle = pyo.Var(
        model.TERMINAL,
        bounds=angle_bounds,
        initialize=lambda _m, i, side: initial[i, side][1],
    )
    model.converter_overlap = pyo.Var(
        model.TERMINAL,
        bounds=(0.0, math.pi / 2),
        initialize=lambda _m, i, side: initial[i, side][2],
    )
    model.converter_power_angle = pyo.Var(
        model.TERMINAL,
        bounds=(0.0, math.pi / 2),
        initialize=lambda _m, i, side: initial[i, side][3],
    )
    model.converter_q = pyo.Var(
        model.TERMINAL,
        within=pyo.NonNegativeReals,
        initialize=lambda _m, i, side: initial[i, side][4],
    )
    for i in data.active:
        pole = poles[i]
        side = 0 if pole.rectifier_slack else 1
        model.dc_voltage[i, side].fix(pole.vdc_rectifier_kv if side == 0 else pole.vdc_inverter_kv)


def _define_pole_constraints(model: pyo.ConcreteModel, data: _PoleData) -> None:
    """Use the validated LCC conventions, not the unreconciled printed Eq. 25/27."""
    case = data.case
    poles = case.hvdc_links
    model.dc_line = pyo.Constraint(
        model.HVDC,
        rule=lambda m, i: m.dc_voltage[i, 0] - m.dc_voltage[i, 1] == m.Rdc[i] * m.dc_current[i],
    )
    model.dc_power_order = pyo.Constraint(
        model.HVDC,
        rule=lambda m, i: (
            m.dc_voltage[i, 1 if poles[i].rectifier_slack else 0] * m.dc_current[i] == m.Pdc[i]
        ),
    )

    def voltage_rule(m: Any, i: int, side: int) -> Any:
        bridge, xohm, count, scale, bus = (
            m.Vbridge[i, side],
            m.Xcomm[i, side],
            m.Nbridge[i, side],
            m.Vscale[i, side],
            m.converter_bus[i, side],
        )
        emf = 3.0 * math.sqrt(2.0) / math.pi * bridge * scale * m.vm[bus]
        drop = 3.0 / math.pi * xohm * m.dc_current[i]
        return m.dc_voltage[i, side] == count * (
            emf / m.converter_tap[i, side] * pyo.cos(m.converter_angle[i, side]) - drop
        )

    def overlap_rule(m: Any, i: int, side: int) -> Any:
        bridge, xohm, scale, bus = (
            m.Vbridge[i, side],
            m.Xcomm[i, side],
            m.Vscale[i, side],
            m.converter_bus[i, side],
        )
        theta = m.converter_angle[i, side]
        return pyo.cos(theta + m.converter_overlap[i, side]) == pyo.cos(theta) - math.sqrt(
            2.0
        ) * xohm * m.dc_current[i] * m.converter_tap[i, side] / (bridge * scale * m.vm[bus])

    def power_angle_rule(m: Any, i: int, side: int) -> Any:
        theta = m.converter_angle[i, side]
        mu = m.converter_overlap[i, side]
        return pyo.cos(m.converter_power_angle[i, side]) == 0.5 * (
            pyo.cos(theta) + pyo.cos(theta + mu)
        )

    def reactive_rule(m: Any, i: int, side: int) -> Any:
        bridge, count, scale, bus = (
            m.Vbridge[i, side],
            m.Nbridge[i, side],
            m.Vscale[i, side],
            m.converter_bus[i, side],
        )
        return m.converter_q[i, side] * case.base_mva == (
            3.0
            * math.sqrt(2.0)
            / math.pi
            * count
            * m.dc_current[i]
            * bridge
            * scale
            * m.vm[bus]
            / m.converter_tap[i, side]
            * pyo.sin(m.converter_power_angle[i, side])
        )

    model.converter_voltage = pyo.Constraint(model.TERMINAL, rule=voltage_rule)
    model.converter_commutation = pyo.Constraint(model.TERMINAL, rule=overlap_rule)
    model.converter_power_factor = pyo.Constraint(model.TERMINAL, rule=power_angle_rule)
    model.converter_reactive = pyo.Constraint(model.TERMINAL, rule=reactive_rule)
    p_adjustment: dict[int, list[Any]] = {}
    q_adjustment: dict[int, list[Any]] = {}
    for i in data.active:
        pole = poles[i]
        r, inv = case.bus_index[pole.rectifier_bus], case.bus_index[pole.inverter_bus]
        p_adjustment.setdefault(r, []).append(
            (pole.rectifier_active_mw - model.dc_voltage[i, 0] * model.dc_current[i])
            / case.base_mva
        )
        p_adjustment.setdefault(inv, []).append(
            (model.dc_voltage[i, 1] * model.dc_current[i] - pole.inverter_active_mw) / case.base_mva
        )
        q_adjustment.setdefault(r, []).append(
            pole.rectifier_reactive_mvar / case.base_mva - model.converter_q[i, 0]
        )
        q_adjustment.setdefault(inv, []).append(
            pole.inverter_reactive_mvar / case.base_mva - model.converter_q[i, 1]
        )
    for index, terms in p_adjustment.items():
        previous = model.p_balance[index]
        model.p_balance[index].set_value(previous.body - previous.lower == sum(terms))
    for index, terms in q_adjustment.items():
        previous = model.q_balance[index]
        model.q_balance[index].set_value(previous.body - previous.lower == sum(terms))


def select_island_references(case: PowerFlowCase, ybus: Any) -> tuple[list[int], list[int]]:
    """Select a slack generator and angle reference for every electrical island."""
    graph = ybus.copy()
    graph.eliminate_zeros()
    graph.data = np.ones(graph.nnz, dtype=np.int8)
    count, labels = connected_components(graph, directed=False)
    generation_refs = [i for i, bus in enumerate(case.buses) if bus.bus_type == BusType.SLACK]
    angle_refs: list[int] = []
    for island in range(count):
        members = np.flatnonzero(labels == island).tolist()
        slack = [i for i in members if case.buses[i].bus_type == BusType.SLACK]
        if slack:
            angle_refs.append(slack[0])
            continue
        generators = [
            i
            for i in members
            if case.buses[i].bus_type == BusType.PV
            or case.buses[i].p_generation_mw > 0.0
            or (case.buses[i].p_max_mw is not None and case.buses[i].p_max_mw > 0.0)
        ]
        if not generators:
            bus_numbers = [case.buses[i].number for i in members]
            raise ValueError(f"Electrical island {bus_numbers} has no active-power generation")
        generation_refs.append(generators[0])
        angle_refs.append(generators[0])
    return sorted(set(generation_refs)), angle_refs


def _network_data(
    reference: PowerFlowCase,
    reduction: ReducedCase,
    voltage: np.ndarray,
    controls: list[tuple[dict[str, str], dict[str, str]]],
    ltc_voltage_band: float = _DEFAULT_LTC_ERROR_LIMIT,
) -> _NetworkData:
    """Prepare immutable network and device indexing before model construction."""
    case = reduction.case
    buses = case.buses
    ybus = build_ybus(case).tocsr()
    initial_power = calculate_power(ybus.tocsc(), voltage)
    bus_index = case.bus_index
    entries = {
        (i, int(ybus.indices[k])): complex(ybus.data[k])
        for i in range(len(buses))
        for k in range(ybus.indptr[i], ybus.indptr[i + 1])
    }
    branches = sorted({(min(i, j), max(i, j)) for i, j in entries if i != j})
    outgoing: dict[int, list[tuple[int, int]]] = {i: [] for i in range(len(buses))}
    incoming: dict[int, list[tuple[int, int]]] = {i: [] for i in range(len(buses))}
    for i, j in branches:
        outgoing[i].append((i, j))
        incoming[j].append((i, j))
    svc_by_bus: dict[int, list[int]] = {}
    for i, svc in enumerate(case.svcs):
        svc_by_bus.setdefault(bus_index[svc.bus], []).append(i)
    generation_refs, angle_refs = select_island_references(case, ybus)

    return _NetworkData(
        case,
        reference,
        reduction,
        voltage,
        buses,
        initial_power,
        entries,
        branches,
        outgoing,
        incoming,
        svc_by_bus,
        generation_refs,
        angle_refs,
        _tap_controls(case),
        _shunt_controls(case),
        _prepare_poles(reduction, controls),
        ltc_voltage_band,
    )


def define_sets(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    """Define all AC, original-bus and device index sets."""
    model.DBAR = pyo.Set(initialize=range(len(data.buses)), ordered=True)
    model.DLIN = pyo.Set(dimen=2, initialize=data.branches, ordered=True)
    model.DCER = pyo.Set(initialize=range(len(data.case.svcs)), ordered=True)
    model.PGEN = pyo.Set(initialize=data.pgen_indices, ordered=True)
    model.ORIGINAL_BUS = pyo.Set(initialize=range(len(data.reference.buses)), ordered=True)
    model.LTC = pyo.Set(initialize=range(len(data.taps)), ordered=True)
    model.SWITCHED_SHUNT = pyo.Set(initialize=range(len(data.shunts)), ordered=True)
    model.HVDC = pyo.Set(initialize=data.poles.active, ordered=True)
    model.TERMINAL = pyo.Set(
        dimen=2, initialize=[(i, side) for i in data.poles.active for side in (0, 1)], ordered=True
    )


def define_parameters(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    """Define AC admittance/demand and converter physical parameters."""
    case, buses, entries = data.case, data.buses, data.entries
    model.BASE = pyo.Param(initialize=case.base_mva)
    model.Pl = pyo.Param(model.DBAR, initialize=lambda _m, i: buses[i].p_load_mw / case.base_mva)
    model.Ql = pyo.Param(model.DBAR, initialize=lambda _m, i: buses[i].q_load_mvar / case.base_mva)
    model.Gself = pyo.Param(model.DBAR, initialize=lambda _m, i: entries.get((i, i), 0j).real)
    model.Bself = pyo.Param(model.DBAR, initialize=lambda _m, i: entries.get((i, i), 0j).imag)
    model.Gfrom = pyo.Param(model.DLIN, initialize=lambda _m, i, j: entries.get((i, j), 0j).real)
    model.Bfrom = pyo.Param(model.DLIN, initialize=lambda _m, i, j: entries.get((i, j), 0j).imag)
    model.Gto = pyo.Param(model.DLIN, initialize=lambda _m, i, j: entries.get((j, i), 0j).real)
    model.Bto = pyo.Param(model.DLIN, initialize=lambda _m, i, j: entries.get((j, i), 0j).imag)
    _define_pole_parameters(model, data.poles)


def _initial_svc_outputs(case: PowerFlowCase, voltage: np.ndarray) -> dict[int, float]:
    states = active_svc_states(case)
    refresh_svc_limits(states, np.abs(voltage))
    return {state.svc_index: state.q_pu for state in states if state.active}


def define_variables(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    """Define and seed AC states, device controls and all soft-limit slacks."""
    case, buses, voltage, svc_by_bus = data.case, data.buses, data.voltage, data.svc_by_bus
    model.vm = pyo.Var(
        model.DBAR, bounds=(0.2, 2.0), initialize=lambda _m, i: float(abs(voltage[i]))
    )
    model.va = pyo.Var(model.DBAR, initialize=lambda _m, i: float(np.angle(voltage[i])))
    model.pgen = pyo.Var(
        model.DBAR, initialize=lambda _m, i: buses[i].p_generation_mw / case.base_mva
    )
    model.qgen = pyo.Var(
        model.DBAR,
        initialize=lambda _m, i: (
            (buses[i].q_generation_mvar - sum(case.svcs[k].q_mvar for k in svc_by_bus.get(i, [])))
            / case.base_mva
        ),
    )
    svc_seed = _initial_svc_outputs(case, voltage)
    model.qsvc = pyo.Var(
        model.DCER,
        initialize=lambda _m, i: svc_seed.get(i, case.svcs[i].q_mvar / case.base_mva),
    )
    _define_tap_variables(model, case, data.taps, data.ltc_voltage_band)
    _define_shunt_variables(model, case, data.shunts)
    _define_svc_variables(model, case)
    _define_pole_variables(model, data.poles)
    _define_limit_variables(model, data.reference, data.reduction, voltage)
    _fix_bus_states(model, data)


def _fix_bus_states(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    case, buses, svc_by_bus = data.case, data.buses, data.svc_by_bus
    for i, bus in enumerate(buses):
        if i not in data.pgen_indices:
            model.pgen[i].fix()
        else:
            model.pgen[i].set_value(
                float(data.initial_power[i].real + bus.p_load_mw / case.base_mva)
            )
        has_q_limits = (
            bus.q_min_mvar is not None
            and bus.q_max_mvar is not None
            and bus.q_max_mvar > bus.q_min_mvar
            and (
                bus.p_generation_mw != 0.0
                or bus.p_min_mw is not None
                or bus.p_max_mw is not None
                or bus.q_generation_mvar != 0.0
            )
        )
        q_at_limit = (
            has_q_limits
            and min(
                abs(
                    bus.q_generation_mvar
                    - sum(case.svcs[k].q_mvar for k in svc_by_bus.get(i, []))
                    - bus.q_min_mvar
                ),
                abs(
                    bus.q_generation_mvar
                    - sum(case.svcs[k].q_mvar for k in svc_by_bus.get(i, []))
                    - bus.q_max_mvar
                ),
            )
            <= 1.0e-6
        )
        if bus.bus_type == BusType.PQ and q_at_limit:
            limit = (
                bus.q_min_mvar
                if abs(
                    bus.q_generation_mvar
                    - sum(case.svcs[k].q_mvar for k in svc_by_bus.get(i, []))
                    - bus.q_min_mvar
                )
                <= 1.0e-6
                else bus.q_max_mvar
            )
            model.qgen[i].setlb(limit / case.base_mva)
            model.qgen[i].setub(limit / case.base_mva)
        if bus.bus_type == BusType.PQ:
            model.qgen[i].fix()
        else:
            model.qgen[i].set_value(
                float(
                    data.initial_power[i].imag
                    + bus.q_load_mvar / case.base_mva
                    - sum(pyo.value(model.qsvc[k]) for k in svc_by_bus.get(i, []))
                )
            )
        if bus.bus_type != BusType.PQ:
            model.vm[i].fix()
    for reference in data.angle_references:
        model.va[reference].fix()


def define_expressions(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    """Substitute directed branch flows and define injections and penalty terms."""
    model.Pfr = pyo.Expression(
        model.DLIN,
        rule=lambda m, i, j: (
            m.vm[i]
            * m.vm[j]
            * (
                m.Gfrom[i, j] * pyo.cos(m.va[i] - m.va[j])
                + m.Bfrom[i, j] * pyo.sin(m.va[i] - m.va[j])
            )
        ),
    )
    model.Qfr = pyo.Expression(
        model.DLIN,
        rule=lambda m, i, j: (
            m.vm[i]
            * m.vm[j]
            * (
                m.Gfrom[i, j] * pyo.sin(m.va[i] - m.va[j])
                - m.Bfrom[i, j] * pyo.cos(m.va[i] - m.va[j])
            )
        ),
    )
    model.Pto = pyo.Expression(
        model.DLIN,
        rule=lambda m, i, j: (
            m.vm[i]
            * m.vm[j]
            * (m.Gto[i, j] * pyo.cos(m.va[j] - m.va[i]) + m.Bto[i, j] * pyo.sin(m.va[j] - m.va[i]))
        ),
    )
    model.Qto = pyo.Expression(
        model.DLIN,
        rule=lambda m, i, j: (
            m.vm[i]
            * m.vm[j]
            * (m.Gto[i, j] * pyo.sin(m.va[j] - m.va[i]) - m.Bto[i, j] * pyo.cos(m.va[j] - m.va[i]))
        ),
    )
    model.p_calculated = pyo.Expression(
        model.DBAR,
        rule=lambda m, i: (
            m.Gself[i] * m.vm[i] ** 2
            + sum(m.Pfr[k] for k in data.outgoing[i])
            + sum(m.Pto[k] for k in data.incoming[i])
        ),
    )
    model.q_calculated = pyo.Expression(
        model.DBAR,
        rule=lambda m, i: (
            -m.Bself[i] * m.vm[i] ** 2
            + sum(m.Qfr[k] for k in data.outgoing[i])
            + sum(m.Qto[k] for k in data.incoming[i])
        ),
    )
    _define_tap_expressions(model, data.taps)
    model.svc_penalty = pyo.Expression(
        expr=sum(model.svc_control_error[i] ** 2 for i in model.DCER)
    )
    poles = data.case.hvdc_links
    model.pole_penalty = pyo.Expression(
        expr=sum(
            (
                model.converter_tap[i, side]
                - (poles[i].tap_rectifier if side == 0 else poles[i].tap_inverter)
            )
            ** 2
            for i, side in model.TERMINAL
        )
    )


def define_constraints(model: pyo.ConcreteModel, data: _NetworkData) -> None:
    """Define exact balances, capabilities, control targets and converter equations."""
    case, svc_by_bus = data.case, data.svc_by_bus
    model.p_balance = pyo.Constraint(
        model.DBAR, rule=lambda m, i: m.p_calculated[i] == m.pgen[i] - m.Pl[i]
    )
    model.q_balance = pyo.Constraint(
        model.DBAR,
        rule=lambda m, i: (
            m.q_calculated[i] == m.qgen[i] - m.Ql[i] + sum(m.qsvc[k] for k in svc_by_bus.get(i, []))
        ),
    )
    model.svc_lower = pyo.Constraint(
        model.DCER,
        rule=lambda m, i: (
            m.qsvc[i]
            >= case.svcs[i].q_min_mvar
            / case.base_mva
            * (case.svcs[i].device_voltage_scale * m.vm[case.bus_index[case.svcs[i].bus]]) ** 2
        ),
    )
    model.svc_upper = pyo.Constraint(
        model.DCER,
        rule=lambda m, i: (
            m.qsvc[i]
            <= case.svcs[i].q_max_mvar
            / case.base_mva
            * (case.svcs[i].device_voltage_scale * m.vm[case.bus_index[case.svcs[i].bus]]) ** 2
        ),
    )
    _define_tap_constraints(model, case, data.taps)
    _define_shunt_constraints(model, case, data.shunts)
    _define_svc_constraints(model, case)
    _define_pole_constraints(model, data.poles)
    _define_limit_constraints(model, data.reference, data.reduction)


def prepare_network(
    filename: str | Path, *, warm_start: bool = True
) -> tuple[PowerFlowCase, ReducedCase, np.ndarray]:
    """Load, warm-start, reduce, and reference the network before NLP assembly."""
    solver = ACOptimalPowerFlow(filename, warm_start=warm_start)
    reference = deepcopy(solver.case)
    _operating, reduction, voltage = solver._prepare_case(
        reference, warm_start_use_case_iterations=True
    )
    return reference, reduction, voltage


def define_objective(model: pyo.ConcreteModel) -> None:
    """Define generation cost and weighted device/soft-limit residual penalties."""
    model.objective = pyo.Objective(
        expr=sum(model.pgen[i] ** 2 for i in model.PGEN)
        + 1000.0
        * (
            sum(
                model.voltage_lower_slack[i]
                + model.voltage_upper_slack[i]
                + model.angle_lower_slack[i]
                + model.angle_upper_slack[i]
                for i in model.ORIGINAL_BUS
            )
        )
        + 1000.0 * (model.ltc_penalty + model.svc_penalty)
        + 0.001 * model.pole_penalty
    )


def _use_fixed_tap_feasibility_objective(model: pyo.ConcreteModel) -> None:
    for i in model.LTC:
        model.ltc_shift[i].fix()
    model.objective.set_value(
        1000.0
        * (
            sum(
                model.voltage_lower_slack[i]
                + model.voltage_upper_slack[i]
                + model.angle_lower_slack[i]
                + model.angle_upper_slack[i]
                for i in model.ORIGINAL_BUS
            )
            + sum(model.ltc_error[i] ** 2 for i in model.LTC)
            + model.svc_penalty
        )
    )


def _release_inconsistent_ltc_targets(
    model: pyo.ConcreteModel, reason: str
) -> list[tuple[int, int, str]]:
    released = []
    for i in model.LTC:
        constraint = model.ltc_target[i]
        if (
            model.ltc_shift[i].fixed
            and constraint.active
            and abs(_finite_value(constraint.body - constraint.lower, constraint.name))
            > _CONSTRAINT_TOLERANCE
        ):
            model.ltc_shift[i].unfix()
            released.append((i, model._integrated_ltc[i].controlled_bus, reason))
    return released


def _restore_initial_values(
    model: pyo.ConcreteModel, initial_values: list[tuple[Any, float | None]]
) -> None:
    for variable, value in initial_values:
        if value is not None:
            variable.set_value(value, skip_validation=True)
    if model.component("shunt_low") is not None:
        for i, shunt in enumerate(model._integrated_shunts):
            controlled = shunt.control_voltage_scale * _finite_value(
                model.vm[model._case.bus_index[shunt.controlled_bus]], "shunt seed voltage"
            )
            model.shunt_low[i].set_value(max(shunt.minimum_voltage_pu - controlled, 0.0))
            model.shunt_high[i].set_value(max(controlled - shunt.maximum_voltage_pu, 0.0))


def _define_limit_variables(
    model: pyo.ConcreteModel,
    reference: PowerFlowCase,
    reduction: ReducedCase,
    voltage: np.ndarray,
) -> None:
    model.voltage_lower_slack = pyo.Var(
        model.ORIGINAL_BUS,
        within=pyo.NonNegativeReals,
        initialize=lambda _m, i: max(
            reference.buses[i].voltage_min_pu
            - abs(reduction.voltage_scales[i])
            * abs(voltage[int(reduction.original_to_reduced[i])]),
            0.0,
        ),
    )
    model.voltage_upper_slack = pyo.Var(
        model.ORIGINAL_BUS,
        within=pyo.NonNegativeReals,
        initialize=lambda _m, i: max(
            abs(reduction.voltage_scales[i]) * abs(voltage[int(reduction.original_to_reduced[i])])
            - reference.buses[i].voltage_max_pu,
            0.0,
        ),
    )
    model.angle_lower_slack = pyo.Var(
        model.ORIGINAL_BUS,
        within=pyo.NonNegativeReals,
        initialize=lambda _m, i: max(
            -math.pi / 2
            - float(np.angle(reduction.voltage_scales[i]))
            - float(np.angle(voltage[int(reduction.original_to_reduced[i])])),
            0.0,
        ),
    )
    model.angle_upper_slack = pyo.Var(
        model.ORIGINAL_BUS,
        within=pyo.NonNegativeReals,
        initialize=lambda _m, i: max(
            float(np.angle(reduction.voltage_scales[i]))
            + float(np.angle(voltage[int(reduction.original_to_reduced[i])]))
            - math.pi / 2,
            0.0,
        ),
    )


def _define_limit_constraints(
    model: pyo.ConcreteModel,
    reference: PowerFlowCase,
    reduction: ReducedCase,
) -> None:
    model.voltage_lower_soft = pyo.Constraint(
        model.ORIGINAL_BUS,
        rule=lambda m, i: (
            abs(reduction.voltage_scales[i]) * m.vm[int(reduction.original_to_reduced[i])]
            + m.voltage_lower_slack[i]
            >= reference.buses[i].voltage_min_pu
        ),
    )
    model.voltage_upper_soft = pyo.Constraint(
        model.ORIGINAL_BUS,
        rule=lambda m, i: (
            abs(reduction.voltage_scales[i]) * m.vm[int(reduction.original_to_reduced[i])]
            - m.voltage_upper_slack[i]
            <= reference.buses[i].voltage_max_pu
        ),
    )
    model.angle_lower_soft = pyo.Constraint(
        model.ORIGINAL_BUS,
        rule=lambda m, i: (
            m.va[int(reduction.original_to_reduced[i])]
            + float(np.angle(reduction.voltage_scales[i]))
            + m.angle_lower_slack[i]
            >= -math.pi / 2
        ),
    )
    model.angle_upper_soft = pyo.Constraint(
        model.ORIGINAL_BUS,
        rule=lambda m, i: (
            m.va[int(reduction.original_to_reduced[i])]
            + float(np.angle(reduction.voltage_scales[i]))
            - m.angle_upper_slack[i]
            <= math.pi / 2
        ),
    )


def _assemble_model(data: _NetworkData) -> pyo.ConcreteModel:
    model = pyo.ConcreteModel(name="integrated_acdc_power_flow")
    model._case = data.case
    model._ltc_voltage_band = data.ltc_voltage_band
    define_sets(model, data)
    define_parameters(model, data)
    define_variables(model, data)
    define_expressions(model, data)
    define_constraints(model, data)
    define_objective(model)
    return model


def _build_ac_model(reduction: ReducedCase, voltage: np.ndarray) -> pyo.ConcreteModel:
    """Build an AC/control model without DC poles for equation checks."""
    return _assemble_model(_network_data(reduction.case, reduction, voltage, []))


def build_integrated_model(
    filename: str | Path, *, warm_start: bool = True
) -> tuple[pyo.ConcreteModel, ReducedCase]:
    """Compose every construction stage into one simultaneous AC/DC NLP."""
    tables = parse_dat_file(Path(filename))
    constants = {row["Mn"].upper(): float(row["Val"]) for row in tables.get("DCTE", [])}
    tepa = constants.get("TEPA", 0.01)
    ltc_voltage_band = constants.get("TLTC", _DEFAULT_LTC_ERROR_LIMIT)
    if not math.isfinite(tepa) or tepa <= 0:
        raise ValueError("DCTE TEPA must specify a finite positive balance tolerance")
    if not math.isfinite(ltc_voltage_band) or ltc_voltage_band < 0:
        raise ValueError("DCTE TLTC must specify a finite nonnegative LTC voltage band")
    reference, reduction, voltage = prepare_network(filename, warm_start=warm_start)
    balance_tolerance = tepa / reference.base_mva
    controls = _pole_controls(tables)
    model = _assemble_model(
        _network_data(reference, reduction, voltage, controls, ltc_voltage_band)
    )
    model._case_balance_tolerance = balance_tolerance
    return model, reduction


def solve_integrated(
    filename: str | Path,
    *,
    warm_start: bool = True,
    max_iterations: int = 200,
    max_cpu_time: float = 900.0,
    tolerance: float | None = None,
    fixed_tap_feasibility: bool = False,
) -> IntegratedResult:
    if tolerance is not None and (not math.isfinite(tolerance) or tolerance < 0):
        raise ValueError("Acceptance tolerance must be finite and nonnegative")
    model, reduction = build_integrated_model(filename, warm_start=warm_start)
    released_ltc_controls: list[tuple[int, int, str]] = []
    ltc_control_retries = 0
    if fixed_tap_feasibility:
        _use_fixed_tap_feasibility_objective(model)
        released_ltc_controls = _release_inconsistent_ltc_targets(model, "initial_target_violation")
        if released_ltc_controls:
            logging.getLogger(__name__).warning(
                "Releasing %d LTC tap controls with inconsistent initial voltage targets for %s",
                len(released_ltc_controls),
                filename,
            )
    if tolerance is None:
        tolerance = model._case_balance_tolerance
    shunt_deadband_relaxed = _shunt_ltc_conflict(model, _CONSTRAINT_TOLERANCE)
    hard_shunt_termination = None
    if shunt_deadband_relaxed:
        logging.getLogger(__name__).warning(
            "Hard shunt and LTC voltage bands conflict for %s; "
            "solving with penalized shunt deadband violations",
            filename,
        )
        hard_shunt_termination = "proven_infeasible"
        _relax_shunt_deadbands(model)
    initial_values = (
        [(variable, variable.value) for variable in model.component_data_objects(pyo.Var)]
        if fixed_tap_feasibility
        else []
    )
    results, iterations, optimization_seconds, time_basis = _solve_model(
        model, max_iterations, max_cpu_time
    )
    termination = results.solver.termination_condition
    while termination == TerminationCondition.infeasible:
        if iterations is None:
            raise RuntimeError(
                "Cannot budget an infeasibility retry: Ipopt iteration count missing"
            )
        remaining_iterations = max_iterations - iterations
        remaining_cpu = max_cpu_time - optimization_seconds
        if remaining_iterations <= 0 or remaining_cpu <= 0:
            break
        releases = (
            _release_inconsistent_ltc_targets(model, "solver_target_violation")
            if fixed_tap_feasibility and results.solution
            else []
        )
        if releases:
            released_ltc_controls.extend(releases)
            ltc_control_retries += 1
            logging.getLogger(__name__).warning(
                "Ipopt reported infeasibility for %s; releasing %d violated LTC controls "
                "and retrying within the remaining budget",
                filename,
                len(releases),
            )
            _restore_initial_values(model, initial_values)
        elif not shunt_deadband_relaxed and len(model.SWITCHED_SHUNT):
            logging.getLogger(__name__).warning(
                "Ipopt reported the hard-shunt model infeasible for %s; "
                "retrying with penalized deadband violations",
                filename,
            )
            hard_shunt_termination = str(termination)
            _relax_shunt_deadbands(model)
            shunt_deadband_relaxed = True
        else:
            break
        retry, retry_iterations, retry_seconds, retry_basis = _solve_model(
            model, remaining_iterations, remaining_cpu
        )
        if retry_iterations is None:
            raise RuntimeError("Ipopt did not report retry iterations")
        if retry_basis != time_basis:
            raise RuntimeError("Cannot combine Ipopt optimization times with different bases")
        results = retry
        termination = results.solver.termination_condition
        iterations += retry_iterations
        optimization_seconds += retry_seconds
    if not results.solution:
        raise RuntimeError(f"Ipopt returned no solution (termination: {termination})")
    max_balance = max(
        (
            abs(_finite_value(constraint.body - constraint.lower, constraint.name))
            for component in (model.p_balance, model.q_balance)
            for constraint in component.values()
        ),
        default=0.0,
    )
    max_violation = 0.0
    max_other_violation = 0.0
    balance_components = {id(model.p_balance), id(model.q_balance)}
    for constraint in model.component_data_objects(pyo.Constraint, active=True):
        body = _finite_value(constraint.body, constraint.name)
        violation = 0.0
        if constraint.lower is not None:
            violation = max(violation, _finite_value(constraint.lower, constraint.name) - body)
        if constraint.upper is not None:
            violation = max(violation, body - _finite_value(constraint.upper, constraint.name))
        max_violation = max(max_violation, violation)
        if id(constraint.parent_component()) not in balance_components:
            max_other_violation = max(max_other_violation, violation)
    for variable in model.component_data_objects(pyo.Var, active=True):
        value = _finite_value(variable, variable.name)
        if variable.lb is not None:
            violation = _finite_value(variable.lb, variable.name) - value
            max_violation = max(max_violation, violation)
            max_other_violation = max(max_other_violation, violation)
        if variable.ub is not None:
            violation = value - _finite_value(variable.ub, variable.name)
            max_violation = max(max_violation, violation)
            max_other_violation = max(max_other_violation, violation)
    accepted = termination in {
        TerminationCondition.optimal,
        TerminationCondition.locallyOptimal,
        TerminationCondition.feasible,
    }
    return IntegratedResult(
        converged=(
            accepted and max_balance <= tolerance and max_other_violation <= _CONSTRAINT_TOLERANCE
        ),
        termination=str(termination),
        iterations=iterations,
        optimization_seconds=optimization_seconds,
        optimization_time_basis=time_basis,
        max_balance_pu=max_balance,
        max_constraint_violation=max_violation,
        objective=_finite_value(model.objective, "objective"),
        voltage=reduction.expand_voltage(
            np.array(
                [
                    float(pyo.value(model.vm[i])) * np.exp(1j * float(pyo.value(model.va[i])))
                    for i in model.DBAR
                ]
            )
        ),
        shunt_deadband_relaxed=shunt_deadband_relaxed,
        hard_shunt_termination=hard_shunt_termination,
        balance_tolerance_pu=tolerance,
        ltc_voltage_band_pu=model._ltc_voltage_band,
        released_ltc_controls=tuple(released_ltc_controls),
        ltc_control_retries=ltc_control_retries,
        max_shunt_deadband_slack_pu=(
            max(
                (
                    max(
                        0.0,
                        _finite_value(model.shunt_low[i], "shunt lower slack"),
                        _finite_value(model.shunt_high[i], "shunt upper slack"),
                    )
                    for i in model.SWITCHED_SHUNT
                ),
                default=0.0,
            )
            if shunt_deadband_relaxed
            else 0.0
        ),
    )
