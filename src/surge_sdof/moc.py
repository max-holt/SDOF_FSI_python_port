"""The 1-D method-of-characteristics (MoC) fluid column of ``GetPeakResponseJC``.

Behaviour is that of the MoC block in ``legacy/vba/Existing Code.bas`` (lines 795-847,
byte-identical in its four copies: 920-972, 1016-1068, 1113-1165) and its set-up (lines
731-734, 742-757). ``tests/test_differential.py`` replays the legacy solver's MoC block
through ``step`` bitwise.

Grid
----
``pipeSegQTY = N`` cells of length ``2 c dt`` along the whole modelled column (the span,
both legs and the end cells, not only the span between the elbows), ``pivotSegQTY`` cells
from each end to the portal-frame pivot, ``extQTY = 4`` end cells that receive no mass
acceleration. Two staggered half-grids: the A nodes ``0 .. N`` (``pressure_a``,
``velocity_a``) and the B cells ``0 .. N-1`` (``pressure_b``, ``velocity_b``), the VBA
``arrayA(0 To 1, 0 To N)`` and ``arrayB(0 To 1, 0 To N-1)`` split into four contiguous
1-D float64 arrays. Even substeps update the A grid from B, odd substeps the B grid
from A; the structure's acceleration enters as ``a dt`` weighted by the moving-fraction
profiles, which depend only on the grid and are tabulated once per run.

``step`` is one function over the four arrays and scalars with scalar loop bodies: no
per-cell helper calls and no Python objects; it is compiled whole with ``@njit`` (``cache=True``,
no fastmath; the same source runs as Python under ``NUMBA_DISABLE_JIT=1``). The
dead ``useUndamped`` branch (``Const useUndamped = False``, the AFT infinite-pipe boundary)
is not ported; only the live decaying boundary (``dacayFactor``) is.

Approved fix F-1 (NOTES.md): the mean velocity ``vAv`` sums ``2N + 1`` terms; the VBA
divides by ``2N - 1`` (D-17). ``mean_velocity_divisor`` returns either, selected by the caller's
``CouplingModel.mean_velocity_divisor`` ("legacy" | "fixed").

Approved fix F-4 (NOTES.md, DEVIATIONS D-4): the lead author replaced ``interpFractionA`` and
``interpFractionB`` (``legacy/vba/interpFraction_fix_2026-10-26.bas``); F-4b
(``legacy/vba/interpFraction_fix_2026-10-27.bas``, confirmed by the lead author 29 Oct 2026)
moves the outlet side of both one node outward (``pipeSegQTY -> pipeSegQTY + 1`` in the two
outlet tests and the outlet ramp). ``moving_fractions`` tabulates either the original
profile (``fraction_profile="legacy"``: the ``n < 3`` test of ``interpFractionB`` and the
division by zero at ``pivotSegQTY = 4``) or the corrected one (``"fixed"``, the 27 Oct
text: both profiles start at exactly 0 at ``n = 3``, one strictly monotone squared ramp per
leg, both legs the same length, A mirror-symmetric about the column centre ``N / 2`` over
the called nodes ``1 .. N - 1`` (``A(n) = A(N - n)``) and B about ``(N - 1) / 2``
(``B(n) = B(N - 1 - n)``), equal fixed blocks of ``extQTY`` nodes / cells at both ends). The
mirror identities hold when the two legs do not overlap (``N >= 2 pivot - 4`` for A,
``2 pivot - 3`` for B; the If-chain gives the inlet branch precedence otherwise), which every
grid past the short-pipe fallback (``N >= 2 pivot + 3``) satisfies.

Exactness
---------
Every expression keeps the VBA's operation order. The sweeps carry the previous cell's
values in locals instead of re-reading them, which changes nothing numerically.
``a * dt * f`` is ``(a * dt) * f`` in VBA and here ``structure_velocity_step * f``.
``2 * rhoC`` is hoisted (the same double). This module knows nothing about the structure proxy, the force
history or the load phases. See ``docs/architecture.md``.
"""

from __future__ import annotations

from typing import NamedTuple

import numba
import numpy as np

from surge_sdof.vba_compat import clng

__all__ = [
    "INACTIVE_END_CELL_COUNT",
    "JUNCTION_FORCE_FILTER_WEIGHT",
    "ColumnGrid",
    "grid_size",
    "is_short_pipe",
    "end_pressure_decay_factor",
    "FRACTION_PROFILES",
    "display_moving_fractions",
    "moving_fraction_a",
    "moving_fraction_b",
    "moving_fraction_a_fixed",
    "moving_fraction_b_fixed",
    "moving_fractions",
    "column_at_rest",
    "mean_velocity_divisor",
    "FluidColumn",
    "empty_column",
    "step",
]

INACTIVE_END_CELL_COUNT = 4
"""VBA ``Const extQTY = 4``: cells at each end that receive no mass acceleration."""

JUNCTION_FORCE_FILTER_WEIGHT = 0.25
"""VBA ``Const dampingA = 0.25``: weight of the previous junction force ``dF`` in its first-order
low-pass filter (not a damping)."""

FRACTION_PROFILES = ("default",)
"""Values of the ``fraction_profile`` flag: TODO, add options."""


# VBA lines 733-734
class ColumnGrid(NamedTuple):
    """The size of the MoC grid: ``N`` cells in the whole column (VBA ``pipeSegQTY``)
    and the cells from each end to the elbow at the foot of the leg (VBA ``pivotSegQTY``).
    """

    column_cell_count: int
    end_to_elbow_cell_count_left: int
    end_to_elbow_cell_count_right: int


def grid_size(
    span_length: float, portal_frame_height_left: float, portal_frame_height_right: float, celerity: float, substep_duration: float
) -> ColumnGrid:
    """The size of the MoC grid for a span, a leg height and a substep.

    Parameters
    ----------
    span_length : float
        Length between elbows, m.
    portal_frame_height : float
        From ``structure.solve_portal_height``, m.
    celerity : float
        Pressure-wave speed, m/s.
    substep_duration : float
        Substep, s; a cell is ``2 * celerity * dt`` long.

    Returns
    -------
    ColumnGrid
        ``column_cell_count`` (cells in the whole column: the span, about ``L / (2 c dt)``
        cells, plus ``end_to_elbow_cell_count + 1`` cells at each end; even by
        construction) and ``end_to_elbow_cell_count`` (cells from each end to the pivot,
        ``INACTIVE_END_CELL_COUNT`` + the rounded height in cells; ``CLng`` rounds half to
        even).

    Notes
    -----
    VBA lines 733-734: ``pipeSegQTY`` and ``pivotSegQTY``.
    """
    # The span count is halved, rounded and doubled so the number of segments is even.
    end_to_elbow_cell_count_left = INACTIVE_END_CELL_COUNT + 2 + clng(
        portal_frame_height_left / (4 * celerity * substep_duration)) * 2
    end_to_elbow_cell_count_right = INACTIVE_END_CELL_COUNT + 2 + clng(
        portal_frame_height_right / (4 * celerity * substep_duration)) * 2
    # A grid segment is celerity * dt long. The cell count is halved because 1/2 are even and 1/2 are odd. 
    # Hence the even cell span is 2 * celerity * dt long, the odd cell span is 2 * celerity * dt long
    column_cell_count = (
        2 + end_to_elbow_cell_count_left + end_to_elbow_cell_count_right + 
        clng(span_length / (4 * celerity * substep_duration)) * 2
    )
    return ColumnGrid(column_cell_count, end_to_elbow_cell_count_left, end_to_elbow_cell_count_right)


# VBA line 736
def is_short_pipe(column_cell_count: int, end_to_elbow_cell_count_left: int, end_to_elbow_cell_count_right: int) -> bool:
    """Whether the span is too short to hold the MoC grid between the two legs, so that
    the junction-coupling solver falls back to the lumped one.

    Parameters
    ----------
    column_cell_count, end_to_elbow_cell_count : int
        From ``grid_size``.

    Returns
    -------
    bool
        ``column_cell_count - 2 * end_to_elbow_cell_count <= 2``.

    Notes
    -----
    VBA line 736 (``pipeSegQTY - 2 * pivotSegQTY <= 2`` in ``GetPeakResponseJC``).
    """
    return column_cell_count - end_to_elbow_cell_count_left - end_to_elbow_cell_count_right <= 2


# VBA line 731
def end_pressure_decay_factor(
    celerity: float, substep_duration: float, span_length: float
) -> float:
    """The factor by which the end-node pressure decays at each even update.

    Parameters
    ----------
    celerity : float
        Pressure-wave speed, m/s.
    substep_duration : float
        Substep, s.
    span_length : float
        Length between elbows, m.

    Returns
    -------
    float
        Dimensionless factor ``2 ** (c dt / L)`` by which the end-node pressure is divided
        at every even update, once every ``2 dt``. Compounded over ``L / (c dt)`` even
        updates, ``2 L / c`` seconds, it makes a factor of 2: a half-life of two transits
        of the length ``L``, not one.

    Notes
    -----
    VBA line 731: ``dacayFactor = 2 ^ ((celerity * dt) / physicalLength)``.
    """
    return 2 ** (-(celerity * substep_duration) / span_length)


# interpFraction_fix_2026-10-27.bas: Function interpFractionA(n As Long, pivotSegQTY As Long, pipeSegQTY As Long)
def moving_fraction_a_default(n: int, end_to_elbow_cell_count_left: int, end_to_elbow_cell_count_right: int, column_cell_count: int) -> float:
    """The share of the structure's acceleration the fluid at A node ``n`` receives, on
    the corrected profile.

    Parameters
    ----------
    n : int
        A node index, ``0 .. column_cell_count``.
    end_to_elbow_cell_count, column_cell_count : int
        From ``grid_size``.

    Returns
    -------
    float
        0 for ``n <= 3`` and ``n >= pipeSegQTY - 3``, the squared ramp
        ``((n + 0.5 - 4) / (pivot - 4))^2`` for ``4 <= n <= pivot - 2`` and its mirror
        ``A(N - n)`` on the outlet leg (``N - pivot + 2 <= n <= N - 4``), 1 between;
        dimensionless. At ``pivotSegQTY = 4`` the ramp branch is unreachable (the zero test
        covers it), so nothing divides by zero here.

    Notes
    -----
    ``moving_fraction_a`` as corrected by the lead author (approved fix F-4, outlet side
    moved one node outward by F-4b). Literal transcription of
    ``legacy/vba/interpFraction_fix_2026-10-27.bas``; the tests are on ``n + 1`` as written
    there.
    """
    if n < INACTIVE_END_CELL_COUNT - 0.5:
        return 1.0
    elif n < end_to_elbow_cell_count_left - 1:
        return 1-(
            (n + 0.5 - INACTIVE_END_CELL_COUNT) /
            (end_to_elbow_cell_count_left - INACTIVE_END_CELL_COUNT)
        ) ** 2
    elif n > column_cell_count + 0.5 - INACTIVE_END_CELL_COUNT:
        return -1.0
    elif n > column_cell_count + 1 - end_to_elbow_cell_count_right:
        return (
            (column_cell_count + 0.5 - INACTIVE_END_CELL_COUNT - n) /
            (end_to_elbow_cell_count_right - INACTIVE_END_CELL_COUNT)
        ) ** 2 - 1
    else:
        return 0.0


# interpFraction_fix_2026-10-27.bas: Function interpFractionB(n As Long, pivotSegQTY As Long, pipeSegQTY As Long)
def moving_fraction_b_default(n: int, end_to_elbow_cell_count_left: int, end_to_elbow_cell_count_right: int, column_cell_count: int) -> float:
    """The share of the structure's acceleration the fluid at B cell ``n`` receives, on
    the corrected profile.

    Parameters
    ----------
    n : int
        B cell index, ``0 .. column_cell_count - 1``.
    end_to_elbow_cell_count, column_cell_count : int
        From ``grid_size``.

    Returns
    -------
    float
        0 for ``n <= 3`` and ``n >= pipeSegQTY - 4``, the squared ramp
        ``((n + 1 - 4) / (pivot - 4))^2`` for ``4 <= n <= pivot - 2`` and its mirror
        ``B(N - 1 - n)`` on the outlet leg (``N - pivot + 1 <= n <= N - 5``), 1 between;
        dimensionless. As for the A profile the ramp is unreachable at ``pivotSegQTY = 4``.

    Notes
    -----
    ``moving_fraction_b`` as corrected by the lead author (approved fix F-4, outlet side
    moved one cell outward by F-4b). Literal transcription of
    ``legacy/vba/interpFraction_fix_2026-10-27.bas``. The first test is
    ``n + 1 < extQTY + 0.5`` as in the A profile, so ``n = 3`` is 0 (D-4 fixed).
    """
    if n < INACTIVE_END_CELL_COUNT - 0.5:
        return 1.0
    elif n < end_to_elbow_cell_count_left - 1:
        return 1-(
            (n + 1 - INACTIVE_END_CELL_COUNT) / 
            (end_to_elbow_cell_count_left - INACTIVE_END_CELL_COUNT)
        ) ** 2
    elif n > column_cell_count - 0.5 - INACTIVE_END_CELL_COUNT:
        return -1.0
    elif n > column_cell_count + 0.5 - end_to_elbow_cell_count_right:
        return (
            (column_cell_count - INACTIVE_END_CELL_COUNT - n) /
            (end_to_elbow_cell_count_right - INACTIVE_END_CELL_COUNT)
        ) ** 2 - 1
    else:
        return 0.0


def moving_fractions(
    column_cell_count: int, end_to_elbow_cell_count_left: int, end_to_elbow_cell_count_right: int, fraction_profile: str = "default"
) -> tuple[np.ndarray, np.ndarray]:
    """The two moving-fraction profiles of a grid, tabulated once per run.

    Parameters
    ----------
    column_cell_count, end_to_elbow_cell_count : int
        From ``grid_size``.
    fraction_profile : {"fixed", "legacy"}, optional
        ``"fixed"`` (default): the lead author's corrected functions (approved fix F-4,
        ``moving_fraction_a_fixed`` / ``moving_fraction_b_fixed``); ``"legacy"``: the VBA
        ``interpFractionA/B`` of ``Existing Code.bas`` (D-4 included).

    Returns
    -------
    fractions_a : numpy.ndarray
        float64, shape ``(N + 1,)``, dimensionless; ``fractions_a[n]`` for the A nodes
        ``n = 1 .. N-1`` (elements 0 and ``N`` are never used by ``step`` and are 0).
    fractions_b : numpy.ndarray
        float64, shape ``(N,)``, dimensionless; ``fractions_b[n]`` for the B cells
        ``n = 0 .. N-1``.

    Raises
    ------
    ValueError
        Unknown ``fraction_profile``; or, on the fixed profile, ``pivotSegQTY <= extQTY``
        (the portal-frame height rounds to no cell: the ramp needs ``pivot > ext``). This
        guard is an addition of the port: the corrected VBA expressions never reach the
        ramp at ``pivotSegQTY = 4`` and would return a 0 -> 1 step.
    ZeroDivisionError
        ``pivotSegQTY = 4`` on the legacy profile (D-4), here at set-up where the legacy
        solver raised it in its first MoC update.
    """
    if fraction_profile not in FRACTION_PROFILES:
        raise ValueError(
            f"fraction_profile must be one of {FRACTION_PROFILES}, got {fraction_profile!r}"
        )
    if fraction_profile == "default":
        if end_to_elbow_cell_count_left <= INACTIVE_END_CELL_COUNT:
            raise ValueError(
                f"Left pivotSegQTY = {end_to_elbow_cell_count_left} <= extQTY = {INACTIVE_END_CELL_COUNT}: "
                "the fixed fraction "
                "profile needs pivot > ext (the portal-frame height rounds to no MoC cell)"
            )
        if end_to_elbow_cell_count_right <= INACTIVE_END_CELL_COUNT:
            raise ValueError(
                f"Right pivotSegQTY = {end_to_elbow_cell_count_right} <= extQTY = {INACTIVE_END_CELL_COUNT}: "
                "the fixed fraction "
                "profile needs pivot > ext (the portal-frame height rounds to no MoC cell)"
            )
        profile_a, profile_b = moving_fraction_a_default, moving_fraction_b_default
    fractions_a = np.zeros(column_cell_count + 1)
    fractions_b = np.zeros(column_cell_count)
    for n in range(1, column_cell_count):
        fractions_a[n] = profile_a(n, end_to_elbow_cell_count_left, end_to_elbow_cell_count_right, column_cell_count)
    for n in range(0, column_cell_count):
        fractions_b[n] = profile_b(n, end_to_elbow_cell_count_left, end_to_elbow_cell_count_right, column_cell_count)
    return fractions_a, fractions_b


def display_moving_fractions(
    column_cell_count: int, end_to_elbow_cell_count_left: int, end_to_elbow_cell_count_right: int
) -> tuple[np.ndarray, np.ndarray]:
    """The moving fractions the loop picture shows for a grid (``viz.geometry``); display
    only, no solver uses them.

    ``moving_fractions`` with the solver's default profile; for a grid that profile refuses
    (``pivotSegQTY <= extQTY``: the portal-frame height rounds to no cell), the legacy
    profiles, B with the A profile's ``n < extQTY`` test in place of D-4's ``n < 3`` (the
    legacy B profile divides by zero there).

    Parameters
    ----------
    column_cell_count, end_to_elbow_cell_count : int
        From ``grid_size``.

    Returns
    -------
    fractions_a, fractions_b : numpy.ndarray
        As ``moving_fractions``.
    """
    (moving_fraction_a_display, moving_fraction_b_display
        ) = moving_fractions(column_cell_count, end_to_elbow_cell_count_left, end_to_elbow_cell_count_right)
    return np.abs(moving_fraction_a_display)-1, np.abs(moving_fraction_b_display)-1


def column_at_rest(column_cell_count: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """The four state arrays of a column at rest: no pressure and no velocity anywhere.

    Parameters
    ----------
    column_cell_count : int
        ``N``.

    Returns
    -------
    tuple of numpy.ndarray
        ``(pressure_a, velocity_a, pressure_b, velocity_b)``, four contiguous float64
        arrays of zeros, shapes ``(N + 1,)``, ``(N + 1,)``, ``(N,)``, ``(N,)``: pressures
        in Pa (``rhoC * v``), velocities in m/s.

    Notes
    -----
    The VBA ``arrayA(0 To 1, 0 To N)`` and ``arrayB(0 To 1, 0 To N-1)``, zeroed.
    """
    return (
        np.zeros(column_cell_count + 1),
        np.zeros(column_cell_count + 1),
        np.zeros(column_cell_count),
        np.zeros(column_cell_count),
        np.zeros(4),
        np.zeros(4),
    )


class FluidColumn(NamedTuple):
    """The MoC fluid column: its state arrays, grid and fluid constants.

    One object for both solvers, so the compiled loop has one type: a junction-coupling
    run passes the column ``coupling.fluid_column`` builds, the lumped run
    ``empty_column()``. The arrays are updated in place by ``step``; the junction force
    evolves and is passed alongside, not held here.

    Attributes
    ----------
    pressure_a, velocity_a : numpy.ndarray
        float64, shape ``(N + 1,)``: pressure (Pa) and velocity (m/s) on the A nodes
        ``0 .. N``.
    pressure_b, velocity_b : numpy.ndarray
        float64, shape ``(N,)``: pressure (Pa) and velocity (m/s) on the B cells
        ``0 .. N-1``.
    moving_fraction_a, moving_fraction_b : numpy.ndarray
        float64, shapes ``(N + 1,)`` and ``(N,)``: from ``moving_fractions``,
        dimensionless.
    column_cell_count : int
        ``N`` (VBA ``pipeSegQTY``).
    end_to_elbow_cell_count : int
        Cells from each end to the elbow at the foot of the leg (VBA ``pivotSegQTY``).
    rho_c : float
        Characteristic impedance ``fluidDensty * celerity``, Pa·s/m.
    end_pressure_decay_factor : float
        From ``end_pressure_decay_factor``, dimensionless.
    mean_velocity_divisor : int
        From ``mean_velocity_divisor``; dimensionless.
    flow_area : float
        Internal cross-sectional area, m².
    is_fluid_coupled : bool
        Fluid coupling on (a junction-coupling run) or off (the empty column of a lumped
        run); the compiled loop advances the column and adds the junction force only when
        it is on.
    """

    pressure_a: np.ndarray
    velocity_a: np.ndarray
    pressure_b: np.ndarray
    velocity_b: np.ndarray
    contPressure: np.ndarray
    contVelocity: np.ndarray
    moving_fraction_a: np.ndarray
    moving_fraction_b: np.ndarray
    column_cell_count: int
    end_to_elbow_cell_count_left: int
    end_to_elbow_cell_count_right: int
    rho_c: float
    end_pressure_decay_factor: float
    flow_area: float
    is_fluid_coupled: bool
    use_undamped: bool

class StrucColumn(NamedTuple):
    """The MoC fluid column: its state arrays, grid and fluid constants.

    One object for both solvers, so the compiled loop has one type: a junction-coupling
    run passes the column ``coupling.fluid_column`` builds, the lumped run
    ``empty_column()``. The arrays are updated in place by ``step``; the junction force
    evolves and is passed alongside, not held here.

    Attributes
    ----------
    pressure_a, velocity_a : numpy.ndarray
        float64, shape ``(N + 1,)``: pressure (Pa) and velocity (m/s) on the A nodes
        ``0 .. N``.
    pressure_b, velocity_b : numpy.ndarray
        float64, shape ``(N,)``: pressure (Pa) and velocity (m/s) on the B cells
        ``0 .. N-1``.
    moving_fraction_a, moving_fraction_b : numpy.ndarray
        float64, shapes ``(N + 1,)`` and ``(N,)``: from ``moving_fractions``,
        dimensionless.
    column_cell_count : int
        ``N`` (VBA ``pipeSegQTY``).
    end_to_elbow_cell_count : int
        Cells from each end to the elbow at the foot of the leg (VBA ``pivotSegQTY``).
    rho_c : float
        Characteristic impedance ``fluidDensty * celerity``, Pa·s/m.
    end_pressure_decay_factor : float
        From ``end_pressure_decay_factor``, dimensionless.
    mean_velocity_divisor : int
        From ``mean_velocity_divisor``; dimensionless.
    flow_area : float
        Internal cross-sectional area, m².
    is_fluid_coupled : bool
        Fluid coupling on (a junction-coupling run) or off (the empty column of a lumped
        run); the compiled loop advances the column and adds the junction force only when
        it is on.
    """

    force_a: np.ndarray
    velocity_a: np.ndarray
    force_b: np.ndarray
    velocity_b: np.ndarray
    column_cell_count: int
    end_to_elbow_cell_count_left: int
    end_to_elbow_cell_count_right: int
    rho_c: float
    pipe_area: float

def empty_column() -> FluidColumn:
    """The column of a run without fluid coupling: six empty arrays and placeholder values
    of the same types as a real column's, which the compiled loop never reads.

    Returns
    -------
    FluidColumn
        ``is_fluid_coupled`` False; the arrays float64 of shape ``(0,)``.
    """
    no_column = np.zeros(0)
    return FluidColumn(
        no_column,
        no_column,
        no_column,
        no_column,
        no_column,
        no_column,
        no_column,
        no_column,
        0,
        0,
        0,
        1.0,
        1.0,
        0.0,
        False,
        False,
    )

def empty_beam() -> StrucColumn:
    """The column of a run without fluid coupling: six empty arrays and placeholder values
    of the same types as a real column's, which the compiled loop never reads.

    Returns
    -------
    FluidColumn
        ``is_fluid_coupled`` False; the arrays float64 of shape ``(0,)``.
    """
    no_column = np.zeros(0)
    return FluidColumn(
        no_column,
        no_column,
        no_column,
        no_column,
        0,
        0,
        0,
        1.0,
        0.0,
    )

LEFT_a=0
LEFT_b=1
RIGHT_a=3
RIGHT_b=4

@numba.njit(cache=True)
def step_ptMass(
    is_even_substep: bool,
    structure_velocity_step: float,
    column: FluidColumn,
    junction_force: float,
) -> float:
    """Advance the fluid column by one substep and return the new junction force.

    Parameters
    ----------
    is_even_substep : bool
        Half-grid to update. Even substeps update the A nodes from the B cells
        (mean-velocity subtraction, decaying end nodes, then the B velocities receive
        the mass acceleration); odd substeps update the B cells from the A nodes (then
        the A velocities receive the mass acceleration).
    structure_velocity_step : float
        Structure acceleration times the substep, ``a * dt``, m/s.
    column : FluidColumn
        The column; its four state arrays are updated in place.
    junction_force : float
        Junction force after the previous substep, N.

    Returns
    -------
    float
        The junction force, N: ``JUNCTION_FORCE_FILTER_WEIGHT * junction_force + (1 -
        JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (pressure difference across the two
        pivots)``.

    Notes
    -----
    * VBA lines 795-847 (the MoC block of ``GetPeakResponseJC``; the junction force is
      ``dF``, the filter weight ``dampingA``).
    * Every expression keeps the VBA's operation order; the previous cell's values are
      carried in locals, ``2 * rhoC`` is hoisted (the same double).
    * VBA quirk D-17: the divisor of the mean velocity is the column's ``mean_velocity_divisor``.
    * The dead ``useUndamped`` branch (VBA lines 803-818) is not ported.
    * Compiled with ``numba.njit(cache=True)`` (no fastmath);
      with ``NUMBA_DISABLE_JIT=1`` it is this Python function. Inside the compiled
      function ``numpy.errstate`` does not apply: ``rho_c = 0`` is rejected when the
      column is built (``coupling.fluid_column``, D-9) and an overflow propagates
      nan/inf to the structure state, where the end-of-run check raises (D-23).
    """
    pressure_a = column.pressure_a
    velocity_a = column.velocity_a
    pressure_b = column.pressure_b
    velocity_b = column.velocity_b
    fractions_a = column.moving_fraction_a
    fractions_b = column.moving_fraction_b
    column_cell_count = column.column_cell_count
    end_to_elbow_cell_count_left = column.end_to_elbow_cell_count_left
    end_to_elbow_cell_count_right = column.end_to_elbow_cell_count_right
    rho_c = column.rho_c
    decay_factor = column.end_pressure_decay_factor
    flow_area = column.flow_area
    use_undamped = column.use_undamped

    inv_two_rho_c = 1 / (2 * rho_c)
    half_rho_c = rho_c / 2

    if use_undamped:
        contPressure = column.contPressure
        contVelocity = column.contVelocity

    if is_even_substep:

        # vAv = arrayA(1, N) + sum over n = 0 .. N-1 of arrayA(1, n) + arrayB(1, n)
        mean_velocity = velocity_a[column_cell_count]
        for n in range(0, column_cell_count):
            mean_velocity += velocity_a[n]
            mean_velocity += velocity_b[n]
        mean_velocity = mean_velocity / (2 * column_cell_count + 1)

        if use_undamped:
            # second order
            # https://docs.aft.com/impulse/InfinitePipeTransientTheory.html

            pressure_a[0] = (
                3 * (pressure_b[0] - contPressure[LEFT_a]) + contPressure[LEFT_b]) * decay_factor

            pressure_a[column_cell_count] = (
                3 * (pressure_b[column_cell_count - 1] - contPressure[RIGHT_a]) + contPressure[RIGHT_b]) * decay_factor

            velocity_a[0] = (
                3 * (velocity_b[0] - contVelocity[LEFT_a]) + contVelocity[LEFT_b] - mean_velocity)

            velocity_a[column_cell_count] = (
                3 * (velocity_b[column_cell_count - 1] - contVelocity[RIGHT_a]) + contVelocity[RIGHT_b] - mean_velocity)

            contPressure[LEFT_a] = pressure_a[1]
            contVelocity[LEFT_a] = velocity_a[1] - mean_velocity
            contPressure[RIGHT_a] = pressure_a[column_cell_count - 2]
            contVelocity[RIGHT_a] = velocity_a[column_cell_count - 2] - mean_velocity

            contVelocity[LEFT_b] -= mean_velocity
            contVelocity[RIGHT_b] -= mean_velocity

        else:
            # first order
            pressure_a[0] = pressure_b[0] * decay_factor
            pressure_a[column_cell_count] = pressure_b[column_cell_count - 1] * decay_factor
            velocity_a[0] = velocity_b[0] - mean_velocity
            velocity_a[column_cell_count] = velocity_b[column_cell_count - 1] - mean_velocity

        # A nodes 1 .. N-1 from B cells n-1 and n
        pressure_b_lower = pressure_b[0]
        velocity_b_lower = velocity_b[0]
        for n in range(1, column_cell_count):
            pressure_b_upper = pressure_b[n]
            velocity_b_upper = velocity_b[n]
            pressure_a[n] = (
                (pressure_b_lower + pressure_b_upper) / 2 + 
                (velocity_b_lower - velocity_b_upper) * half_rho_c)
            velocity_a[n] = (
                structure_velocity_step * (1-abs(fractions_a[n])) - mean_velocity
                + (pressure_b_lower - pressure_b_upper) * inv_two_rho_c
                + (velocity_b_lower + velocity_b_upper) / 2)
            pressure_b_lower = pressure_b_upper
            velocity_b_lower = velocity_b_upper

        # B velocities receive the mass acceleration and lose the mean velocity
        for n in range(0, column_cell_count):
            velocity_b[n] = structure_velocity_step * (1-abs(fractions_b[n])) + velocity_b[n] - mean_velocity
        
        junction_force = (
            JUNCTION_FORCE_FILTER_WEIGHT * junction_force +
            (1 - JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (
                pressure_a[end_to_elbow_cell_count_left] +
                pressure_a[end_to_elbow_cell_count_left - 1] -
                pressure_a[column_cell_count - end_to_elbow_cell_count_right] -
                pressure_a[column_cell_count - end_to_elbow_cell_count_right + 1]) / 2
        )

    else:

        if use_undamped:

            contPressure[LEFT_b] = pressure_b[1]
            contVelocity[LEFT_b] = velocity_b[1]

            contPressure[RIGHT_b] = pressure_b[column_cell_count - 2]
            contVelocity[RIGHT_b] = velocity_b[column_cell_count - 2]

        # B cells 0 .. N-1 from A nodes n and n+1
        pressure_a_lower = pressure_a[0]
        velocity_a_lower = velocity_a[0]
        for n in range(0, column_cell_count):
            pressure_a_upper = pressure_a[n + 1]
            velocity_a_upper = velocity_a[n + 1]
            pressure_b[n] = (
                (pressure_a_lower + pressure_a_upper) / 2 + 
                (velocity_a_lower - velocity_a_upper) * half_rho_c)
            velocity_b[n] = (
                structure_velocity_step * (1-abs(fractions_b[n]))
                + (pressure_a_lower - pressure_a_upper) * inv_two_rho_c
                + (velocity_a_lower + velocity_a_upper) / 2)
            pressure_a_lower = pressure_a_upper
            velocity_a_lower = velocity_a_upper

        # A velocities receive the mass acceleration
        for n in range(1, column_cell_count):
            velocity_a[n] = structure_velocity_step * (1-abs(fractions_a[n])) + velocity_a[n]

        junction_force = (
            JUNCTION_FORCE_FILTER_WEIGHT * junction_force + 
            (1 - JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (
                pressure_b[end_to_elbow_cell_count_left - 1] -
                pressure_b[column_cell_count - end_to_elbow_cell_count_right])
        )

    return junction_force

@numba.njit(cache=True)
def step_struc(
    is_even_substep: bool,
    structure_velocity_step: float,
    column: FluidColumn,
    beam: StrucColumn,
    junction_force: float,
) -> float:
    """Advance the fluid column by one substep and return the new junction force.

    Parameters
    ----------
    is_even_substep : bool
        Half-grid to update. Even substeps update the A nodes from the B cells
        (mean-velocity subtraction, decaying end nodes, then the B velocities receive
        the mass acceleration); odd substeps update the B cells from the A nodes (then
        the A velocities receive the mass acceleration).
    structure_velocity_step : float
        Structure acceleration times the substep, ``a * dt``, m/s.
    column : FluidColumn
        The column; its four state arrays are updated in place.
    junction_force : float
        Junction force after the previous substep, N.

    Returns
    -------
    float
        The junction force, N: ``JUNCTION_FORCE_FILTER_WEIGHT * junction_force + (1 -
        JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (pressure difference across the two
        pivots)``.

    Notes
    -----
    * VBA lines 795-847 (the MoC block of ``GetPeakResponseJC``; the junction force is
      ``dF``, the filter weight ``dampingA``).
    * Every expression keeps the VBA's operation order; the previous cell's values are
      carried in locals, ``2 * rhoC`` is hoisted (the same double).
    * VBA quirk D-17: the divisor of the mean velocity is the column's ``mean_velocity_divisor``.
    * The dead ``useUndamped`` branch (VBA lines 803-818) is not ported.
    * Compiled with ``numba.njit(cache=True)`` (no fastmath);
      with ``NUMBA_DISABLE_JIT=1`` it is this Python function. Inside the compiled
      function ``numpy.errstate`` does not apply: ``rho_c = 0`` is rejected when the
      column is built (``coupling.fluid_column``, D-9) and an overflow propagates
      nan/inf to the structure state, where the end-of-run check raises (D-23).
    """
    pressure_a = column.pressure_a
    velocity_a = column.velocity_a
    pressure_b = column.pressure_b
    velocity_b = column.velocity_b
    fractions_a = column.moving_fraction_a
    fractions_b = column.moving_fraction_b
    column_cell_count = column.column_cell_count
    end_to_elbow_cell_count_left = column.end_to_elbow_cell_count_left
    end_to_elbow_cell_count_right = column.end_to_elbow_cell_count_right
    rho_c = column.rho_c
    decay_factor = column.end_pressure_decay_factor
    flow_area = column.flow_area
    use_undamped = column.use_undamped

    inv_two_rho_c = 1 / (2 * rho_c)
    half_rho_c = rho_c / 2

    if use_undamped:
        contPressure = column.contPressure
        contVelocity = column.contVelocity

    if is_even_substep:

        # vAv = arrayA(1, N) + sum over n = 0 .. N-1 of arrayA(1, n) + arrayB(1, n)
        mean_velocity = velocity_a[column_cell_count]
        for n in range(0, column_cell_count):
            mean_velocity += velocity_a[n]
            mean_velocity += velocity_b[n]
        mean_velocity = mean_velocity / (2 * column_cell_count + 1)

        if use_undamped:
            # second order
            # https://docs.aft.com/impulse/InfinitePipeTransientTheory.html

            pressure_a[0] = (
                3 * (pressure_b[0] - contPressure[LEFT_a]) + contPressure[LEFT_b]) * decay_factor

            pressure_a[column_cell_count] = (
                3 * (pressure_b[column_cell_count - 1] - contPressure[RIGHT_a]) + contPressure[RIGHT_b]) * decay_factor

            velocity_a[0] = (
                3 * (velocity_b[0] - contVelocity[LEFT_a]) + contVelocity[LEFT_b] - mean_velocity)

            velocity_a[column_cell_count] = (
                3 * (velocity_b[column_cell_count - 1] - contVelocity[RIGHT_a]) + contVelocity[RIGHT_b] - mean_velocity)

            contPressure[LEFT_a] = pressure_a[1]
            contVelocity[LEFT_a] = velocity_a[1] - mean_velocity
            contPressure[RIGHT_a] = pressure_a[column_cell_count - 2]
            contVelocity[RIGHT_a] = velocity_a[column_cell_count - 2] - mean_velocity

            contVelocity[LEFT_b] -= mean_velocity
            contVelocity[RIGHT_b] -= mean_velocity

        else:
            # first order
            pressure_a[0] = pressure_b[0] * decay_factor
            pressure_a[column_cell_count] = pressure_b[column_cell_count - 1] * decay_factor
            velocity_a[0] = velocity_b[0] - mean_velocity
            velocity_a[column_cell_count] = velocity_b[column_cell_count - 1] - mean_velocity

        # A nodes 1 .. N-1 from B cells n-1 and n
        pressure_b_lower = pressure_b[0]
        velocity_b_lower = velocity_b[0]
        for n in range(1, column_cell_count):
            pressure_b_upper = pressure_b[n]
            velocity_b_upper = velocity_b[n]
            pressure_a[n] = (
                (pressure_b_lower + pressure_b_upper) / 2 + 
                (velocity_b_lower - velocity_b_upper) * half_rho_c)
            velocity_a[n] = (
                structure_velocity_step * (1-abs(fractions_a[n])) - mean_velocity
                + (pressure_b_lower - pressure_b_upper) * inv_two_rho_c
                + (velocity_b_lower + velocity_b_upper) / 2)
            pressure_b_lower = pressure_b_upper
            velocity_b_lower = velocity_b_upper

        # B velocities receive the mass acceleration and lose the mean velocity
        for n in range(0, column_cell_count):
            velocity_b[n] = structure_velocity_step * (1-abs(fractions_b[n])) + velocity_b[n] - mean_velocity
        
        junction_force = (
            JUNCTION_FORCE_FILTER_WEIGHT * junction_force +
            (1 - JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (
                pressure_a[end_to_elbow_cell_count_left] +
                pressure_a[end_to_elbow_cell_count_left - 1] -
                pressure_a[column_cell_count - end_to_elbow_cell_count_right] -
                pressure_a[column_cell_count - end_to_elbow_cell_count_right + 1]) / 2
        )

    else:

        if use_undamped:

            contPressure[LEFT_b] = pressure_b[1]
            contVelocity[LEFT_b] = velocity_b[1]

            contPressure[RIGHT_b] = pressure_b[column_cell_count - 2]
            contVelocity[RIGHT_b] = velocity_b[column_cell_count - 2]

        # B cells 0 .. N-1 from A nodes n and n+1
        pressure_a_lower = pressure_a[0]
        velocity_a_lower = velocity_a[0]
        for n in range(0, column_cell_count):
            pressure_a_upper = pressure_a[n + 1]
            velocity_a_upper = velocity_a[n + 1]
            pressure_b[n] = (
                (pressure_a_lower + pressure_a_upper) / 2 + 
                (velocity_a_lower - velocity_a_upper) * half_rho_c)
            velocity_b[n] = (
                structure_velocity_step * (1-abs(fractions_b[n]))
                + (pressure_a_lower - pressure_a_upper) * inv_two_rho_c
                + (velocity_a_lower + velocity_a_upper) / 2)
            pressure_a_lower = pressure_a_upper
            velocity_a_lower = velocity_a_upper

        # A velocities receive the mass acceleration
        for n in range(1, column_cell_count):
            velocity_a[n] = structure_velocity_step * (1-abs(fractions_a[n])) + velocity_a[n]

        junction_force = (
            JUNCTION_FORCE_FILTER_WEIGHT * junction_force + 
            (1 - JUNCTION_FORCE_FILTER_WEIGHT) * flow_area * (
                pressure_b[end_to_elbow_cell_count_left - 1] -
                pressure_b[column_cell_count - end_to_elbow_cell_count_right])
        )

    return junction_force