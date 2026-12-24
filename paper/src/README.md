# Experimental integrated AC/DC power flow

## 1. Network preparation and reduction

The input DAT file supplies buses, branches, loads, generation and device
controls. An optional Newton power-flow solve supplies a starting voltage and
operating control state. If that solve does not converge, the existing
preparation routine starts from the original case instead. Is important to note that no unsuccessful Newton solution is treated as a converged warm start.

PWF inputs must first be converted to DAT with `Pwf2DatParser`; conversion
preserves `DOPC` and `DCTE` records. The integrated solver uses `TEPA/BASE`
for its default balance acceptance, `TLTC` (default 0.01 pu) for the LTC
voltage band, and `ACIT` for the Newton warm-start iteration limit. `ACIT` is
not an Ipopt iteration limit: the integrated solver's `max_iterations` and
`max_cpu_time` remain separate. `CTAP` enables parsed LTC controls and `STEP`
enables switched-shunt optimization; when disabled, their input settings remain
fixed. `NEWT`, `QLIM`, `VLIM` and `CPHS` are applied by the existing Newton
preparation when a warm start is used. The integrated NLP does not implement
all ANAREDE options: generator limit switching is not endogenous, phase-shifter
controls remain fixed at their prepared settings, and voltage limits are soft.
Other case settings are not automatically equivalent to Ipopt options.

Low-impedance contraction uses pf-tool's existing reduction implementation.
It aggregates loads, generation and shunts and retains the original-to-reduced
bus mapping and complex voltage scales. Fixed transformer taps, phase shifts,
series compensation and line charging are included in the network admittance.
This is not an optimized TCSC control.

## 2. Islands and reference buses

Connected components of the reduced AC network identify islands. Each island
needs an angle reference and an active-power balancing reference. Reference
selection is separate from the algebraic model definitions. The selected
reference angle is fixed; other angles remain free. An angle reference alone
cannot make an island without sufficient generation feasible.

## 3. Sets

| Set              | Meaning                                                               |
| ---------------- | --------------------------------------------------------------------- |
| `DBAR`           | Reduced AC buses, indexed from zero                                   |
| `DLIN`           | Connected reduced-bus pairs in the off-diagonal Ybus                  |
| `PGEN`           | Reference buses whose active generation can balance the system        |
| `ORIGINAL_BUS`   | Original buses for expanded voltage/angle limits                      |
| `DCER`           | SVC devices                                                           |
| `LTC`            | Enabled voltage-controlling transformer groups with nonzero tap range |
| `SWITCHED_SHUNT` | Controllable shunt banks                                              |
| `HVDC`           | Active independent LCC poles                                          |
| `TERMINAL`       | `(pole, side)` pairs: rectifier `0`, inverter `1`                     |

`DLIN` is an equivalent-network set, not a list of physical circuits.
Parallel physical circuits contribute to the same Ybus entries.

## 4. Parameters

AC powers are in per unit on `BASE`; angles are in radians.

| Parameters/data                | Meaning                                                              |
| ------------------------------ | -------------------------------------------------------------------- |
| `BASE`, `Pl`, `Ql`             | System MVA base and bus demand                                       |
| `Gself`, `Bself`               | Diagonal Ybus terms                                                  |
| `Gfrom`, `Bfrom`, `Gto`, `Bto` | Directed off-diagonal Ybus terms                                     |
| Bus data                       | Types, input generation and voltage limits/setpoints                 |
| Reduction data                 | Bus mapping and complex voltage scales                               |
| LTC data                       | Tap/shift bounds, initial setting, controlled bus and setpoint       |
| `TLTC`                         | Case-specified LTC voltage-control half-band                         |
| Shunt data                     | Injection bounds, initial injection and controlled-bus deadband      |
| SVC data                       | Mode, droop slope, voltage reference and capability bounds           |
| `Rdc`, `Pdc`                   | DC line resistance in ohms and specified transfer in MW              |
| `Vbridge`, `Xcomm`, `Nbridge`  | Bridge voltage in kV, commutation reactance in ohms and bridge count |
| `Vscale`, `converter_bus`      | Converter AC-voltage scale and reduced AC bus                        |
| Converter data                 | Tap/angle bounds and the DC slack-terminal voltage                   |

Device data are read once during preparation. Not every immutable datum needs
a separate Pyomo `Param`; indexed Pyomo parameters identify the algebraic
network and converter quantities.

## 5. Variables

| Variables                                    | Meaning and bounds                                                               |
| -------------------------------------------- | -------------------------------------------------------------------------------- |
| `vm`, `va`                                   | Reduced-bus magnitude and angle; magnitude has wide `0.2-2.0` pu bounds          |
| `pgen`, `qgen`                               | Bus active/reactive generation                                                   |
| `qsvc`                                       | SVC reactive injection in pu                                                     |
| `ltc_shift`, `ltc_error`                     | Continuous transformer-group shift and voltage-control residual                  |
| `shunt_q`                                    | Continuous shunt susceptance represented as nominal-voltage reactive power in pu |
| `svc_control_error`                          | Signed SVC droop residual                                                        |
| `voltage_lower_slack`, `voltage_upper_slack` | Original-bus voltage-limit violations                                            |
| `angle_lower_slack`, `angle_upper_slack`     | Original-bus angle-limit violations                                              |
| `dc_current`                                 | Nonnegative pole current in kA                                                   |
| `dc_voltage`                                 | Positive terminal voltage in kV                                                  |
| `converter_tap`, `converter_angle`           | Bounded tap and firing/extinction angle                                          |
| `converter_overlap`, `converter_power_angle` | Overlap and fundamental power-factor angle, between zero and pi/2                |
| `converter_q`                                | Nonnegative converter reactive withdrawal in pu                                  |

Non-reference active generation is fixed. Standard PV/reference voltages and
PQ reactive generation are fixed according to the prepared bus types.
There is no discrete in-NLP PV-to-PQ switching. Generator reactive-limit
handling is therefore not a full endogenous active-set model.

## 6. Expressions

`Pfr`, `Qfr`, `Pto` and `Qto` represent the directed off-diagonal Ybus
contributions. They are algebraic expressions, not independent flow decision
variables. Substituting their defining equations removes redundant NLP
variables and equalities without changing the AC balance equations.

`p_calculated` and `q_calculated` sum these contributions and the diagonal
terms. For a bus voltage `V`, the uncontrolled network injection is exactly
`V * conj(Ybus @ V)`. Variable LTC terminal-power corrections replace the
fixed tap contribution already in Ybus; shunt and converter adjustments
similarly avoid counting the input operating injections twice.

These equivalent flow expressions are **not physical-circuit terminal-flow
reports**. Thermal circuit limits are not enforced.

Let $Y_{ij}=G_{ij}+jB_{ij}$, $\delta_{ij}=\theta_i-\theta_j$, and
$V_i=v_i e^{j\theta_i}$. The directed mutual contributions are

$$
P_{ij}=v_i v_j\left(G_{ij}\cos\delta_{ij}+B_{ij}\sin\delta_{ij}\right),
\qquad
Q_{ij}=v_i v_j\left(G_{ij}\sin\delta_{ij}-B_{ij}\cos\delta_{ij}\right).
$$

For a stored pair $(i,j)$, `Pfr`/`Qfr` are $P_{ij}$/$Q_{ij}$ and
`Pto`/`Qto` are $P_{ji}$/$Q_{ji}$. The calculated bus injections are

$$
\begin{aligned}
P_i^{\mathrm{calc}}&=G_{ii}v_i^2+\sum_{j\ne i}P_{ij}
                         +\Delta P_i^{\mathrm{LTC}},\\
Q_i^{\mathrm{calc}}&=-B_{ii}v_i^2+\sum_{j\ne i}Q_{ij}
                         +\Delta Q_i^{\mathrm{LTC}},\\
S_i^{\mathrm{network}}&=V_i\,\overline{(YV)_i}.
\end{aligned}
$$

The LTC corrections replace fixed-tap terminal power by variable-tap terminal
power:

$$
\Delta S_i^{\mathrm{LTC}}
=\sum_{\ell\text{ incident at }i}
\left[S_{\ell i}(t_\ell)-S_{\ell i}(t_\ell^0)\right].
$$

For original bus $a$, reduced-bus mapping $m(a)$ and complex reduction scale
$s_a$, the expanded state is

$$
\bar v_a=|s_a|v_{m(a)},\qquad
\bar\theta_a=\theta_{m(a)}+\arg(s_a).
$$

The named penalty expressions are

$$
\begin{aligned}
D_{\mathrm{LTC}}&=\sum_\ell(d_\ell-d_\ell^0)^2,\\
E_{\mathrm{LTC}}&=\sum_\ell e_\ell^2+10^{-6}D_{\mathrm{LTC}},\\
E_{\mathrm{SVC}}&=\sum_s e_s^2,\\
D_{\mathrm{dc}}&=\sum_{h,k}(T_{hk}-T_{hk}^0)^2.
\end{aligned}
$$

Here $d_\ell$ is `ltc_shift`; these expressions correspond to
`ltc_deviation`, `ltc_penalty`, `svc_penalty` and
`pole_penalty`.

## 7. Constraints

### AC power balance and bus behavior

Active and reactive nodal balances are exact equalities. They include AC
network injections, generation, demand, shunts, SVC output and converter
withdrawals/injections. Fixed variables enforce the prepared bus types; one
angle per island removes the rotational degree of freedom.

Writing converter corrections relative to their prepared input injections
avoids double counting:

$$
\begin{aligned}
P_i^{\mathrm{calc}}&=p_i^g-p_i^l+\Delta P_i^{\mathrm{dc}},\\
Q_i^{\mathrm{calc}}&=q_i^g-q_i^l+
 \sum_{s\in\mathcal S_i}q_s^{\mathrm{svc}}
 +\Delta Q_i^{\mathrm{sh}}+\Delta Q_i^{\mathrm{dc}},\\
\Delta P_i^{\mathrm{dc}}
 &=\frac{1}{S_{\mathrm{base}}}
 \left[\sum_{h:r(h)=i}(P_{hr}^0-P_{hr})
       +\sum_{h:i(h)=i}(P_{hi}-P_{hi}^0)\right],\\
\Delta Q_i^{\mathrm{dc}}
 &=\sum_{h,k:b(h,k)=i}
   \left(\frac{Q_{hk}^0}{S_{\mathrm{base}}}-q_{hk}^{\mathrm{dc}}\right),\\
\Delta Q_i^{\mathrm{sh}}
 &=\sum_{s:b(s)=i}(q_s^{\mathrm{sh}}-q_s^{\mathrm{sh},0})
                         (\sigma_s v_i)^2.
\end{aligned}
$$

$P^0,Q^0$ are prepared converter powers in MW/Mvar; $q^{\mathrm{dc}}$ is
the optimized withdrawal in pu. $\sigma_s$ is the shunt terminal-voltage
scale. Non-reference $p_i^g$, PQ $q_i^g$, standard PV/reference $v_i$ and
each island's reference $\theta_i$ are fixed to their prepared values.
For an already Q-limited PQ generator, $q_i^g=q_i^{\mathrm{limit}}$ while
$v_i$ remains free. Standard PV/reference reactive generation is otherwise
unbounded: full endogenous generator-limit switching is a retained relaxation.

### Voltage and angle limits

Original-bus limits use the reduction mapping and complex voltage scales.
Voltage and +/-90-degree angle limits have nonnegative violation slacks.
They are soft operational limits, distinct from the wide hard `vm` bounds.

$$
\begin{aligned}
v_a^{\min}-\xi_a^-&\le\bar v_a\le v_a^{\max}+\xi_a^+,\\
-\frac{\pi}{2}-\zeta_a^-&\le\bar\theta_a
                   \le\frac{\pi}{2}+\zeta_a^+,\\
\xi_a^\pm,\zeta_a^\pm&\ge0,\qquad 0.2\le v_i\le2.0.
\end{aligned}
$$

### LTC transformers

Transformer shifts respect their physical range. The controlled voltage
minus its setpoint equals `ltc_error`, bounded to +/-`TLTC` pu. Tap changes
enter both self and mutual terminal-power terms. The objective penalizes
control error and includes a small quadratic regularization toward the
prepared initial tap setting.

$$
\begin{aligned}
d_\ell^{\min}&\le d_\ell\le d_\ell^{\max},\qquad
t_{\ell b}=t_{\ell b}^{\mathrm{base}}+d_\ell,\\
v_\ell^c-v_\ell^{\mathrm{ref}}&=e_\ell,\qquad
-\mathrm{TLTC}\le e_\ell\le\mathrm{TLTC}.
\end{aligned}
$$

Each group can drive multiple transformer branches $b$ with a common shift.
For scaled terminal magnitudes $\hat v_f,\hat v_t$, series admittance
$g+jb$, charging $b_c$, and
$\delta=\theta_f-\theta_t+\arg(s_f)-\arg(s_t)-\phi$, the terminal powers
used in the correction are

$$
\begin{aligned}
P_f(t)&=\frac{g\hat v_f^2}{t^2}
 -\frac{\hat v_f\hat v_t}{t}(g\cos\delta+b\sin\delta),\\
Q_f(t)&=-\frac{(b+b_c/2)\hat v_f^2}{t^2}
 -\frac{\hat v_f\hat v_t}{t}(g\sin\delta-b\cos\delta),\\
P_t(t)&=g\hat v_t^2
 -\frac{\hat v_f\hat v_t}{t}(g\cos\delta-b\sin\delta),\\
Q_t(t)&=-(b+b_c/2)\hat v_t^2
 +\frac{\hat v_f\hat v_t}{t}(g\sin\delta+b\cos\delta).
\end{aligned}
$$

### Switched shunts

The nominal-voltage injection remains within the bank's capability. Actual
injection scales with squared terminal voltage. Controlled-bus voltage
deadbands are enforced as hard constraints, as in the paper. If the presolve
proves that a shunt and LTC voltage band conflict, the solver uses penalized
lower and upper deadband slacks immediately. If Ipopt instead reports the
hard-shunt model infeasible and CPU/iteration budget remains, it retries with
those slacks. This is a relaxation of the paper's formulation;
`shunt_deadband_relaxed`,
`hard_shunt_termination` and `max_shunt_deadband_slack_pu` report it. The
slack is zero when no relaxation is used; hard constraint residuals are still
subject to the independent acceptance tolerance.
Ipopt's infeasibility status is local and is not proof of global infeasibility.
Settings remain continuous: there is no discrete rounding or re-solve.

$$
\begin{aligned}
q_s^{\mathrm{sh,min}}&\le q_s^{\mathrm{sh}}\le q_s^{\mathrm{sh,max}},\\
v_s^{c,\min}&\le v_s^c\le v_s^{c,\max}.
\end{aligned}
$$

When relaxed, nonnegative $\eta_s^-,\eta_s^+$ relax the inequalities:

$$
v_s^c+\eta_s^-\ge v_s^{c,\min},\qquad
v_s^c-\eta_s^+\le v_s^{c,\max},\qquad \eta_s^\pm\ge0.
$$

### SVCs

Capability bounds scale with squared device voltage. The soft droop equation
uses reactive power or reactive current according to the input mode.
The signed residual has a quadratic penalty. This is a smooth approximation
to saturation/released control, not an exact complementarity or discrete
piecewise-region formulation.

$$
\begin{aligned}
q_s^{\min}(v_s^t)^2&\le q_s^{\mathrm{svc}}
                         \le q_s^{\max}(v_s^t)^2,\\
v_s^c-v_s^{\mathrm{ref}}+m_s u_s&=e_s,\\
u_s&=
\begin{cases}
q_s^{\mathrm{svc}}/v_s^t,&\text{current mode (I)},\\
q_s^{\mathrm{svc}},&\text{reactive-power mode}.
\end{cases}
\end{aligned}
$$

$v_s^t$ and $v_s^c$ include their respective reduction/device scales.

### LCC poles

The model couples AC bus voltages to converter taps, angles, overlap,
fundamental power-factor angle and reactive withdrawal. DC line voltage
drop and the specified transfer are enforced; one terminal fixes DC voltage.
Both converters consume reactive power. Rectifier active withdrawal and
inverter active injection are recomputed as terminal DC voltage times
current, making resistive losses consistent.

The validated formulation retains a negative commutation drop at both
terminals and the mean-cosine power-factor relationship. These differ from
the paper's printed Eq. 25/27 and need sign/angle-convention reconciliation
before claiming literal equivalence. In particular, Eq. 27 as printed does
not recover the expected power-factor angle in a small-overlap check:
for `theta=0.1`, `mu=0.01` radians it gives about `1.466`, versus about `0.105`
from mean cosine. It is not replaced blindly to obtain nominal equation
matching at the expense of a physically questionable solution.

For pole $h$ and terminal $k\in\{r,i\}$, define
$W_{hk}=V_{hk}^{\mathrm{bridge}}\sigma_{hk}v_{b(h,k)}$ and
$E_{hk}=3\sqrt{2}W_{hk}/\pi$. The **implemented** equations are

$$
\begin{aligned}
V_{hk}^{\mathrm{dc}}
 &=N_{hk}\left[\frac{E_{hk}}{T_{hk}}\cos\theta_{hk}
                   -\frac{3}{\pi}X_{hk}I_h\right],\\
\cos(\theta_{hk}+\mu_{hk})
 &=\cos\theta_{hk}
             -\frac{\sqrt{2}X_{hk}I_hT_{hk}}{W_{hk}},\\
\cos\varphi_{hk}
 &=\tfrac12\left[\cos\theta_{hk}+
                       \cos(\theta_{hk}+\mu_{hk})\right],\\
S_{\mathrm{base}}q_{hk}^{\mathrm{dc}}
 &=\frac{N_{hk}E_{hk}I_h}{T_{hk}}\sin\varphi_{hk},\\
V_{hr}^{\mathrm{dc}}-V_{hi}^{\mathrm{dc}}&=R_hI_h,\\
V_{h,\mathrm{ordered}}^{\mathrm{dc}}I_h&=P_h^{\mathrm{set}},\\
P_{hk}&=V_{hk}^{\mathrm{dc}}I_h,\qquad
P_{hr}-P_{hi}=R_hI_h^2.
\end{aligned}
$$

One terminal's $V^{\mathrm{dc}}$ is fixed; the other terminal is the
power-ordered terminal. Converter bounds are

$$
\begin{aligned}
I_h&\ge0,\quad V_{hk}^{\mathrm{dc}}>0,\quad q_{hk}^{\mathrm{dc}}\ge0,\\
T_{hk}^{\min}&\le T_{hk}\le T_{hk}^{\max},\\
\theta_{hk}^{\min}&\le\theta_{hk}\le\theta_{hk}^{\max},\qquad
0\le\mu_{hk},\varphi_{hk}\le\frac{\pi}{2}.
\end{aligned}
$$

## 8. Objective

The main criterion is the sum of squared reference-bus active generation.
Additional terms penalize voltage/angle violations and LTC/SVC control errors.
Small tap-deviation terms regularize controls.
The penalties are modeling choices, not a guarantee that every operational
limit will be satisfied.

An opt-in `fixed_tap_feasibility` experiment initially fixes each LTC shift
at its prepared value and removes the reference-generation and converter-tap
objectives. It retains all AC/DC equations, the LTC voltage band, and the
voltage, angle, LTC-error, SVC-error and applicable shunt-slack penalties.
AC voltage states and converter controls remain free where they were free in
the default model. This is a penalty-based feasibility variant, not the paper's
original objective or an exact reproduction of its control formulation.

To avoid starting with inconsistent LTC targets, the variant releases tap
controls whose initialized LTC equality residual exceeds `1e-4`. This is a
starting-point heuristic, not a proof that fixing the tap makes the model
infeasible. If Ipopt later reports infeasibility and its returned solution
violates other fixed LTC targets, those controls are released and the solve is
retried from the prepared initial values. Retries share the requested CPU and
iteration budgets; reported totals include all solves. The result records
each released control and its reason, plus the retry count. If recovery does
not converge or the budget runs out, the result remains unsuccessful.

With the expressions above, the exact implemented objective is

$$
\begin{aligned}
\min\ f={}&\sum_{i\in\mathcal G_{\mathrm{ref}}}(p_i^g)^2\\
&+10^3\left[
 \sum_{a\in\mathcal N_{\mathrm{original}}}
   (\xi_a^-+\xi_a^++\zeta_a^-+\zeta_a^+)
 +E_{\mathrm{LTC}}+E_{\mathrm{SVC}}\right]
 +10^{-3}D_{\mathrm{dc}}.
\end{aligned}
$$

When shunt bands are relaxed, the solver adds
$10^3\sum_s(\eta_s^-+\eta_s^+)$ to this objective. If relaxation follows a
failed hard solve, reported iterations and optimization CPU time include both
solves, which share the requested iteration and CPU budgets.

Because $E_{\mathrm{LTC}}$ contains $10^{-6}D_{\mathrm{LTC}}$, the
effective LTC tap-deviation weight is $10^{-3}$, the same as converter
tap-deviation regularization. All active generation in the objective is in pu.

## 9. Construction and solve

Model construction separates sets, parameters, variables, expressions,
constraints and objective, after network preparation and island selection.
`build_integrated_model` composes these stages and returns the model and
reduction. `solve_integrated` calls Ipopt and validates the returned solution.

The top-level functions are `prepare_network`, `select_island_references`,
`define_sets`, `define_parameters`, `define_variables`, `define_expressions`,
`define_constraints` and `define_objective`. Device-specific helpers stay
within their corresponding stage. Soft slacks/control residuals are
initialized from the seed rather than blindly set to zero.
For active SVCs, the production SVC-region predictor initializes reactive
output at its voltage-dependent capability limit when saturation is predicted.
This only changes the initial point: SVC outputs remain free variables and the
soft droop formulation is unchanged. An individual before/after comparison
on CASO01, CASO03 and CASO05 showed unchanged iteration counts from this
initialization alone.

Before calling Ipopt, the solver checks each hard shunt deadband against LTC
voltage bands controlling the same reduced bus, including the independent
acceptance tolerances. If their intervals cannot overlap, it logs the conflict
and solves once with penalized shunt slacks instead of first solving a
provably incompatible hard model. The result records
`shunt_deadband_relaxed=true` and
`hard_shunt_termination="proven_infeasible"`; this is a presolve proof, not
an Ipopt termination. When no such conflict is detected, the original
hard-first solve and its infeasibility-triggered retry remain in place.

Ipopt uses adaptive barrier updates, `tol=1e-6`, `acceptable_tol=1e-4`,
`constr_viol_tol=1e-8` and `acceptable_constr_viol_tol=1e-7`.
The optimality stopping tolerances are relaxed from `1e-8`/`1e-6` to avoid
unnecessary optimality refinement. Constraint stopping tolerances are relaxed
by one order of magnitude from `1e-9`/`1e-8`. A solver success status alone
never establishes convergence.
The benchmark allows 600 CPU seconds and 1000 iterations per case.
Fewer variables/equalities can reduce solve cost, but neither lower time nor
fewer iterations is guaranteed.

An accepted termination, recomputed balance within `TEPA/BASE` (or an explicit
`tolerance` override), and all other constraint/bound violations within `1e-4`
are required for `converged=True`. `max_constraint_violation` includes both
balance and other constraints, measured in their native units (including pu,
MW and kV); it is not itself a per-unit value.

Voltages are expanded to the original topology. Optimized controls are
available on the returned model, but there is no production case write-back
or export interface yet.

## 10. Tests, benchmark and plots

Run from the repository root:

```powershell
uv run pytest paper\src\test_integrated_acdc.py -q --no-cov
uv run python paper\src\benchmark_integrated_acdc.py
uv run python paper\src\benchmark_integrated_acdc.py --fixed-tap-feasibility
uv run --script paper\src\plot_bench.py
```

The benchmark writes a single `benchmark_results.json`, with one `results`
object per case, updating after each solve. It exits unsuccessfully if a
case fails or does not converge. The default run replaces the previous
summary. `--output` selects a different file; `--cold-start` disables Newton
initialization. `--append` keeps the fastest complete converged result per
case, but must only compare runs of the **same formulation and stopping
tolerances**; do not use it to hide a regression behind an older result.
Comparisons with different or missing shunt-relaxation flags, balance
tolerances or LTC bands are rejected. The JSON includes the effective balance
tolerance and LTC band.
The JSON `warm_start` field records whether Newton initialization was requested,
not whether Newton actually converged and supplied the seed.

`optimization_seconds` comes from Ipopt and excludes parsing, warm start,
model construction and result processing. Ipopt 3.12 reports algorithm CPU
time and function-evaluation CPU time separately; their sum has the basis
`ipopt_cpu_seconds`. Other versions may report `ipopt_total_seconds`.
Different timing bases cannot be compared. The summary includes iterations,
objective, residuals and original-bus minimum/maximum voltages.
The adaptive-tap experiment writes `benchmark_feasibility_results.json` by
default rather than overwriting the standard benchmark. Each result records
its formulation, and `--append` refuses to compare different formulations or
different released LTC sets.

For plots, add `--output benchmark.png` to save instead of displaying.

## 11. Scope of the paper comparison

The original formulation recorded convergence on all eleven BIPS cases.
The completed refactored summary also records `optimal` termination on all eleven,
with recomputed balance and constraint violations below `1e-4`.
The paper reports 19-22 iterations for ten cases and 99 for the remaining
case, with times of 3.01-21.19 seconds. Matching these figures requires
equivalent hardware, timing boundaries, initialization, model equations and
solver configuration; it cannot be inferred from successful convergence.

The retained relaxations are soft SVC droop, continuous
controls, prepared bus-type decisions, the existing reduction and the LCC
angle convention discussed above. Voltage limits are also soft, as in the
paper. Shunt deadbands are additionally softened only when the presolve detects
incompatible shunt/LTC bands or Ipopt reports the hard-shunt model infeasible.
Convergence establishes feasibility of the
implemented NLP (including any reported relaxation), **not**
full physical-limit compliance, external Anarede agreement or exact
reproduction of the paper.

### Completed benchmark summary

The conflict presolve identified incompatible hard shunt/LTC bands in CASO03
and CASO08, which were solved with shunt slacks. The other nine cases used hard
shunt deadbands. The single JSON summary records the relaxation for each case.

| Case   | Iterations | Ipopt CPU (s) | Min voltage (pu) | Max voltage (pu) | Shunt fallback |
| ------ | ---------: | ------------: | ---------------: | ---------------: | :------------: |
| CASO01 |         34 |        22.587 |           0.7775 |           1.2133 |       No       |
| CASO02 |         35 |        23.173 |           0.7839 |           1.1878 |       No       |
| CASO03 |         45 |        30.879 |           0.7570 |           1.1779 |      Yes       |
| CASO04 |         33 |        16.993 |           0.7510 |           1.1344 |       No       |
| CASO05 |         52 |        36.889 |           0.7624 |           1.1899 |       No       |
| CASO06 |         48 |        34.811 |           0.7540 |           1.3573 |       No       |
| CASO07 |         42 |        31.802 |           0.7480 |           1.3381 |       No       |
| CASO08 |         42 |        21.052 |           0.7460 |           1.2552 |      Yes       |
| CASO09 |         41 |        28.537 |           0.7549 |           1.1711 |       No       |
| CASO10 |         37 |        23.670 |           0.7460 |           1.1657 |       No       |
| CASO11 |         35 |        25.540 |           0.8342 |           1.1947 |       No       |

The maximum shunt-deadband slack is approximately 0.019 pu for CASO03 and
0.024 pu for CASO08. Convergence with these relaxations does not show
hard-shunt feasibility.

### Adaptive-tap feasibility experiment

The opt-in variant converged on all 11 cases with one linear-algebra thread
per worker, a 90-second Ipopt CPU limit and 200 iterations per case. CASO08
was run separately; the other cases were run using three workers. The baseline
below is the earlier default-formulation run, with a different 120-second CPU
limit. Times are individual runs, not a controlled performance study;
objectives and feasible sets differ.

| Case   | Default iterations / CPU s | Adaptive iterations / CPU s | Released LTC groups | Shunt slack |
| ------ | -------------------------: | --------------------------: | ------------------: | ----------: |
| CASO01 |                34 / 22.587 |                 31 / 12.274 |                   0 |           0 |
| CASO02 |                35 / 23.173 |                 26 / 10.850 |                   0 |           0 |
| CASO03 |                45 / 30.879 |                 38 / 14.785 |                   1 |   0.0363 pu |
| CASO04 |                33 / 16.993 |                 34 / 13.450 |                   0 |           0 |
| CASO05 |                52 / 36.889 |                 43 / 19.567 |                   0 |           0 |
| CASO06 |                48 / 34.811 |                 30 / 13.422 |                   0 |           0 |
| CASO07 |                42 / 31.802 |                 37 / 18.011 |                   0 |           0 |
| CASO08 |                42 / 21.052 |                 36 / 12.011 |                   6 |   0.0412 pu |
| CASO09 |                41 / 28.537 |                 39 / 20.082 |                   0 |           0 |
| CASO10 |                37 / 23.670 |                 40 / 13.828 |                   0 |           0 |
| CASO11 |                35 / 25.540 |                 33 / 15.216 |                   0 |           0 |

CASO08 previously failed when all LTCs were fixed; the adaptive model releases
six controls with inconsistent initial targets and converged. CASO03 and
CASO08 still require the reported shunt-deadband relaxation; the other cases
use hard shunt bands. These solutions do not establish hard-shunt feasibility
for those two cases. Voltage limits also remain soft. The default formulation
remains unchanged.
