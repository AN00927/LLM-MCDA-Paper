import argparse
import sys
import pandas as pd
import math
import logging
import numpy as np
from typing import Dict, List, Tuple
from pathlib import Path

from common.paths import (
    UnsafeOutputPathError,
    repository_root,
    require_safe_output_path,
)
PROJECT_ROOT = repository_root(start=__file__)
SCENARIO_DIR = PROJECT_ROOT / "workbooks/scenarios"
GROUND_TRUTH_DIR = PROJECT_ROOT / "workbooks/ground_truth"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from common.sentinel_utils import apply_mavt_ranking, read_table_clean, SENTINEL_VALUE, has_sentinel_scores

class ApplianceGroundTruthCalculator:
    # PJM 2022 marginal emissions factors (lbs CO2/kWh); peak covers 7am-11pm weekdays.
    EMISSIONS_FACTOR_PEAK = 1.041
    EMISSIONS_FACTOR_OFFPEAK = 0.976
    EMISSIONS_PEAK_HOURS = (7, 23)

    # PA utility TOU rate windows and rates ($/kWh).
    UTILITY_RATES = {
        # PECO TOU pricing (Dec 2025-May 2026 rate period).
        # Peak 2-6pm Mon-Fri; super off-peak midnight-6am every day.
        "PECO":      {"peak_hours": (14, 18), "super_offpeak_hours": (0, 6),
                      "peak_rate": 0.32747, "offpeak_rate": 0.08382, "super_offpeak_rate": 0.06061},
        # PPL GSC-1 TOU program (winter on-peak 4-8pm Mon-Fri).
        "PPL":       {"peak_hours": (16, 20),
                      "peak_rate": 0.13986, "offpeak_rate": 0.11987},
        "WestPenn":  {"peak_hours": (14, 21), "super_offpeak_hours": (23, 6),
                      "peak_rate": 0.10947 * 1.6649, "offpeak_rate": 0.10947 * 0.8542,
                      "super_offpeak_rate": 0.10947 * 0.6298},
        "Penelec":   {"peak_hours": (14, 21), "super_offpeak_hours": (23, 6),
                      "peak_rate": 0.11747 * 1.6792, "offpeak_rate": 0.11747 * 0.8482,
                      "super_offpeak_rate": 0.11747 * 0.6510},
        "MetEd":     {"peak_hours": (14, 21), "super_offpeak_hours": (23, 6),
                      "peak_rate": 0.12965 * 1.7060, "offpeak_rate": 0.12965 * 0.8397,
                      "super_offpeak_rate": 0.12965 * 0.6215},
        # Duquesne Rate RS flat default (no peak window; optional TOU not used).
        "Duquesne":  {"peak_hours": None, "flat_rate": 0.1375},
    }

    # City-to-utility mapping (PA only; city name as it appears in scenario Location field).
    # Checked against utility tariff territory lists. Edge cases: Stroudsburg and
    # Chambersburg map to host utilities; Quakertown borough (municipal system) stays on PPL.
    CITY_TO_UTILITY = {
        "Philadelphia": "PECO", "Norristown": "PECO", "Pottstown": "PECO",
        "Phoenixville": "PECO", "West Chester": "PECO", "Exton": "PECO",
        "King of Prussia": "PECO", "Blue Bell": "PECO", "Lower Merion": "PECO",
        "Media": "PECO", "Coatesville": "PECO", "Newtown": "PECO",
        "Doylestown": "PECO", "Chester": "PECO", "Levittown": "PECO",
        "Allentown": "PPL", "Bethlehem": "PPL", "Hazleton": "PPL",
        "Reading": "MetEd", "Scranton": "PPL", "Wilkes-Barre": "PPL",
        "Stroudsburg": "PPL", "Lebanon": "MetEd", "Lancaster": "PPL",
        "State College": "WestPenn", "Harrisburg": "PPL", "Williamsport": "PPL",
        "Quakertown": "PPL",
        "Greensburg": "WestPenn", "Monroeville": "WestPenn",
        "Indiana": "Penelec", "Uniontown": "WestPenn", "Butler": "WestPenn",
        "DuBois": "Penelec", "Oil City": "Penelec", "Meadville": "Penelec",
        "Erie": "Penelec", "Altoona": "Penelec", "Johnstown": "Penelec",
        "York": "MetEd", "Chambersburg": "WestPenn", "Gettysburg": "MetEd",
        "Carlisle": "PPL", "Easton": "MetEd",
        "Pittsburgh": "Duquesne", "McKeesport": "Duquesne",
    }

    # Reference ranges: 5th-95th percentiles of the published reference outputs of the
    # 100 master scenarios (300 alternative-level values, rounded as written to the
    # ground-truth workbook); recompute if rates change.
    ENERGY_COST_BOUNDS = (0.028, 0.774)      # $/cycle; p5 0.0276, p95 0.7741 (was 0.025/0.71)
    ENVIRONMENTAL_BOUNDS = (0.288, 3.643)    # lbs CO2/cycle; p5 0.2884 of the rounded outputs, p95 3.643

    # Monthly cycles per appliance type (see _cycles_per_month for sources).
    CYCLES_PER_MONTH = {'dishwasher': 18, 'washer': 25, 'washing_machine': 25, 'dryer': 24}
    # Maximum acceptable delay in hours per appliance type.
    MAX_DELAY_HOURS = {'dishwasher': 12.0, 'washer': 8.0, 'washing_machine': 8.0, 'dryer': 6.0}
    # Rated operating noise per appliance type (dBA).
    APPLIANCE_NOISE_DBA = {'dishwasher': 45, 'washer': 74, 'dryer': 65}

    NOISE_LIMIT_EVENING = 45  # Night noise threshold (dBA). Only a rating ABOVE it is penalized,
                              # so a 45 dBA dishwasher meets the limit by design.
    VF_ENERGY_COST = "linear"

    # Linear VF for environmental impact.
    VF_ENVIRONMENTAL = "linear"
    VF_COMFORT = "logarithmic, a=1.5"
    VF_PRACTICALITY = "logarithmic, a=1.2"
    APPLIANCE_TYPES = ('dishwasher', 'washer', 'washing_machine', 'dryer')

    def _canonical_appliance(self, appliance) -> str:
        """Lower-case, trimmed, spaces/hyphens as underscores. Anything outside
        APPLIANCE_TYPES raises, so the caller emits the sentinel instead of scoring
        an unknown appliance with default delay, cycle and noise values."""
        value = str(appliance).strip().lower().replace(' ', '_').replace('-', '_')
        if value not in self.APPLIANCE_TYPES:
            raise ValueError(f"Unknown appliance type: {appliance!r}")
        return value

    def _max_acceptable_delay(self, appliance_type: str) -> float:
        return self.MAX_DELAY_HOURS.get(appliance_type.lower().strip(), 12.0)

    def _cycles_per_month(self, appliance_type: str) -> int:
        # dishwasher 215 cycles/yr; washer 295/yr per App. J2 (~300/yr ENERGY STAR); dryer 283 cycles/yr
        return self.CYCLES_PER_MONTH[appliance_type.lower().strip()]

    def _normalize_city(self, location: str) -> str:
        """Strip ', PA' / state suffix and whitespace from a Location string."""
        return location.split(",")[0].strip()

    def _utility_for_location(self, location: str) -> str:
        city = self._normalize_city(location)
        if city not in self.CITY_TO_UTILITY:
            raise ValueError(f"Unmapped city for utility lookup: {city!r}")
        return self.CITY_TO_UTILITY[city]

    @staticmethod
    def _in_window(hour: int, window: Tuple[int, int]) -> bool:
        """True if hour is in [start, end); start > end wraps past midnight (e.g. 23-6)."""
        start, end = window
        if start <= end:
            return start <= hour < end
        return hour >= start or hour < end

    def determine_rate_period(self, run_time_hour: int, location: str) -> str:
        """Determine rate period using the utility's TOU windows for `location`.

        Returns "peak", "super_offpeak", "offpeak", or "flat" (no TOU window).
        An unmapped or missing location raises instead of assuming any utility's window.
        """
        utility = self._utility_for_location(location)
        rates = self.UTILITY_RATES[utility]

        if rates["peak_hours"] is None:
            return "flat"
        if self._in_window(run_time_hour, rates["peak_hours"]):
            return "peak"
        if rates.get("super_offpeak_hours") and self._in_window(run_time_hour, rates["super_offpeak_hours"]):
            return "super_offpeak"
        return "offpeak"

    def determine_emissions_period(self, run_time_hour: int) -> str:
        """Determine PJM marginal-emissions period (system-wide 7am-11pm peak)."""
        peak_start, peak_end = self.EMISSIONS_PEAK_HOURS
        if peak_start <= run_time_hour < peak_end:
            return "peak"
        return "offpeak"

    def calculate_energy_cost(self, kwh_cycle: float, run_time_hour: int,
                              location: str) -> float:
        utility = self._utility_for_location(location)
        rates = self.UTILITY_RATES[utility]
        period = self.determine_rate_period(run_time_hour, location)
        rate = rates[period + "_rate"]
        cost = kwh_cycle * rate
        return cost

    def calculate_environmental_impact(self, kwh_cycle: float, run_time_hour: int) -> float:
        period = self.determine_emissions_period(run_time_hour)
        emissions_factor = self.EMISSIONS_FACTOR_PEAK if period == "peak" else self.EMISSIONS_FACTOR_OFFPEAK
        emissions = kwh_cycle * emissions_factor
        return emissions

    def calculate_comfort_score(self, delay_hours: float, run_time_hour: int,
                               housing_type: str, occupants: int,
                               appliance_type: str) -> float:
        if delay_hours == 0:
            base_comfort = 10.0
        elif delay_hours <= 3:
            base_comfort = 10.0 - (delay_hours / 3.0) * 2.0
        elif delay_hours <= 7:
            base_comfort = 8.0 - ((delay_hours - 3.0) / 4.0) * 2.0
        elif delay_hours <= 12:
            base_comfort = 6.0 - ((delay_hours - 7.0) / 5.0) * 2.0
        else:
            base_comfort = 2.0

        # Component 2: Noise disruption penalty
        if appliance_type.lower() == "dishwasher":
            appliance_noise = self.APPLIANCE_NOISE_DBA["dishwasher"]
        elif appliance_type.lower() == "washer" or "washing" in appliance_type.lower():
            appliance_noise = self.APPLIANCE_NOISE_DBA["washer"]
        elif appliance_type.lower() == "dryer":
            appliance_noise = self.APPLIANCE_NOISE_DBA["dryer"]
        else:
            raise ValueError(f"Unknown appliance type: {appliance_type!r}")

        noise_penalty = 0.0
        # Late night running (10pm–7am)
        if 22 <= run_time_hour or run_time_hour < 7:
            if appliance_noise > self.NOISE_LIMIT_EVENING:
                noise_penalty = 2.0  # Base penalty for late-night noise above threshold

                # Housing type multiplier — shared walls increase noise impact
                if housing_type in ("Apartment", "Condo"):
                    noise_penalty *= 1.5   # Neighbors immediately adjacent
                elif housing_type in ("Townhouse", "Rowhouse"):
                    noise_penalty *= 1.2   # Shared walls, some buffering
                else:  # Single-family
                    noise_penalty *= 0.8   # Isolated structure, lower concern

        # Component 3: Household size impact — larger households feel delay more acutely
        # (dishes/laundry pile up faster; scale penalty by appliance-specific max delay)
        max_delay = self._max_acceptable_delay(appliance_type)
        if occupants >= 5:
            size_penalty = 1.5
        elif occupants >= 3:
            size_penalty = 0.8
        else:
            size_penalty = 0.0

        size_penalty *= min(delay_hours / max_delay, 1.0)

        final_comfort = base_comfort - noise_penalty - size_penalty
        return max(0.0, min(1.0, final_comfort / 10.0))

    def calculate_practicality_score(self, delay_hours: float, run_time_hour: int,
                                    housing_type: str, occupants: int,
                                    appliance_type: str) -> float:
        if delay_hours == 0:
            base_practicality = 10.0
        elif delay_hours <= 2:
            base_practicality = 10.0 - (delay_hours / 2.0) * 2.0
        elif delay_hours <= 4:
            base_practicality = 8.0 - ((delay_hours - 2.0) / 2.0) * 1.5
        elif delay_hours <= 8:
            base_practicality = 6.5 - ((delay_hours - 4.0) / 4.0) * 2.0
        elif delay_hours <= 12:
            base_practicality = 4.5 - ((delay_hours - 8.0) / 4.0) * 1.5
        else:
            base_practicality = 1.5   # Beyond typical adoption range

        # Component 2: Timing complexity (remembering to run at specific hour)
        timing_penalty = 0.0
        if 0 <= run_time_hour < 6:    # Middle of night (midnight–6am)
            timing_penalty = 2.0
        elif 22 <= run_time_hour < 24: # Late night (10pm–midnight)
            timing_penalty = 1.0

        # Component 3: Household coordination difficulty
        # Appliance-specific max delay used for proportional scaling
        max_delay = self._max_acceptable_delay(appliance_type)
        if occupants >= 5:
            coordination_penalty = 1.5
        elif occupants >= 3:
            coordination_penalty = 0.8
        else:
            coordination_penalty = 0.0

        coordination_penalty *= min(delay_hours / max_delay, 1.0)

        final_practicality = base_practicality - timing_penalty - coordination_penalty

        # Daytime floor: running appliances during business hours carries a minimum practicality
        # of 0.4 (always a socially acceptable option). Only applies when delay is within the
        # appliance-specific acceptable window — prevents large-delay wrap-bug rescues.
        # (0-10 scale; below the 0.15 final clamp, so currently inactive)
        DAYTIME_START = 7
        DAYTIME_END = 22
        if DAYTIME_START <= run_time_hour < DAYTIME_END and delay_hours <= max_delay:
            final_practicality = max(final_practicality, 0.4)

        return max(0.15, min(1.0, final_practicality / 10.0))


    def parse_alternative(self, alt: str, scenario: Dict) -> Tuple[int, float]:
        import re

        # Extract run time from alternative (e.g., "7pm", "10pm", "2am")
        time_match = re.search(r'(\d{1,2})(?::\d{2})?\s*(am|pm)', alt, re.IGNORECASE)
        if not time_match:
            # Don't silently fall back to baseline+0 delay — that fabricates a
            # zero-delay (perfect-comfort) result. Raise so the caller emits the
            # sentinel for this alternative.
            raise ValueError(f"Could not parse run time from alternative: {alt!r}")

        hour = int(time_match.group(1))
        am_pm = time_match.group(2).lower()
        if not 1 <= hour <= 12:
            raise ValueError(f"Invalid 12-hour run time in alternative: {alt!r}")

        if am_pm == "pm" and hour != 12:
            run_time_hour = hour + 12
        elif am_pm == "am" and hour == 12:
            run_time_hour = 0
        else:
            run_time_hour = hour

        # No default baseline: a missing or unparseable one raises -> sentinel.
        baseline_hour = self._parse_time_to_hour(scenario['baseline_time'])

        # Calculate delay from baseline as circular clock distance.
        # This treats near wrap-around differences as short delays (e.g., 2 hours),
        # rather than inflated 22-23 hour delays.
        delay_forward = float((run_time_hour - baseline_hour) % 24)
        delay_backward = float((baseline_hour - run_time_hour) % 24)
        delay_hours = min(delay_forward, delay_backward)

        return run_time_hour, delay_hours
    def _parse_time_to_hour(self, time_str: str) -> int:
        import re

        # Accepts "7pm", "7:00 PM", "7 p.m." and 24-hour "19:00". Anything else raises so
        # the caller emits the sentinel; a baseline is never guessed.
        text = str(time_str).strip()
        match_24h = re.fullmatch(r'(\d{1,2}):(\d{2})', text)
        if match_24h:
            hour_24 = int(match_24h.group(1))
            if 0 <= hour_24 <= 23 and int(match_24h.group(2)) <= 59:
                return hour_24
            raise ValueError(f"Invalid 24-hour baseline time: {time_str!r}")

        match = re.search(r'(\d{1,2})(?::\d{2})?\s*([ap])\.?\s*m\b\.?', text, re.IGNORECASE)
        if not match:
            raise ValueError(f"Could not parse baseline time: {time_str!r}")

        hour = int(match.group(1))
        am_pm = match.group(2).lower() + "m"
        if not 1 <= hour <= 12:
            raise ValueError(f"Invalid 12-hour baseline time: {time_str!r}")

        if am_pm == "pm" and hour != 12:
            return hour + 12
        elif am_pm == "am" and hour == 12:
            return 0
        else:
            return hour

    def apply_value_function(self, raw_value: float, vf_spec: str, value_type: str) -> float:
        reference_ranges = {
            'energy_cost': {
                # 5th-95th percentile of the actual scenario-set per-cycle cost
                # distribution (kWh/cycle x the resolved TOU rate across the 6 PA
                # utilities; test + RAG pooled): see ENERGY_COST_BOUNDS. Dataset-percentile
                # bounds concentrate score sensitivity in the range households actually
                # encounter. Underlying kWh/cycle endpoints remain consistent with the
                # ENERGY STAR certified-products distribution (efficient HE washer
                # ~0.25 kWh) through older non-certified resistance dryers.
                'min': self.ENERGY_COST_BOUNDS[0],
                'max': self.ENERGY_COST_BOUNDS[1],
                'decreasing': True
            },
            'environmental': {
                # 5th-95th percentile of scenario-set per-cycle emissions: see ENVIRONMENTAL_BOUNDS.
                'min': self.ENVIRONMENTAL_BOUNDS[0],
                'max': self.ENVIRONMENTAL_BOUNDS[1],
                'decreasing': True
            },
            'comfort': {
                'min': 0.0,
                'max': 1.0,
                'decreasing': False
            },
            'practicality': {
                # VF floor below the raw practicality floor keeps feasible options positive.
                'min': 0.05,
                'max': 1.0,
                'decreasing': False
            }
        }

        ref = reference_ranges[value_type]
        x_min = ref['min']
        x_max = ref['max']

        # Use raw_value directly and allow extrapolation.
        x = raw_value

        vf_type = vf_spec.split(',')[0].strip().lower()

        # Normalize (can go outside [0,1] range)
        if ref['decreasing']:
            x_normalized = (x_max - x) / (x_max - x_min)
        else:
            x_normalized = (x - x_min) / (x_max - x_min)

        if vf_type == 'linear':
            u_x = x_normalized

        elif vf_type == 'polynomial':
            try:
                a = float([p for p in vf_spec.split(',') if 'a=' in p][0].split('=')[1].strip())
            except:
                a = 1.0
            u_x = x_normalized ** a

        elif vf_type == 'exponential':
            try:
                a = float([p for p in vf_spec.split(',') if 'a=' in p][0].split('=')[1].strip())
            except:
                a = 1.0
            if a == 0:
                u_x = x_normalized
            else:
                u_x = (1 - math.exp(a * x_normalized)) / (1 - math.exp(a))

        elif vf_type == 'logarithmic':
            try:
                a = float([p for p in vf_spec.split(',') if 'a=' in p][0].split('=')[1].strip())
            except:
                a = 1.0
            if a == -1:
                u_x = x_normalized
            else:
                # Handle negative x_normalized (better than best case)
                if a * x_normalized + 1 <= 0:
                    u_x = 0.0
                else:
                    u_x = math.log(a * x_normalized + 1) / math.log(a + 1)

        else:
            u_x = x_normalized

        return max(0.0, min(1.0, u_x))

    def calculate_budget_penalty(self, monthly_cost: float, monthly_budget: float) -> float:
        utilization = monthly_cost / monthly_budget

        if utilization < 0.80:
            # Under budget.
            return 1.0

        elif utilization < 1.0:
            # Nearing limit.
            return 1.0 - 2.5 * (utilization - 0.80)

        else:
            # Over-budget decay (continuous, no cliff at u = 1.5).
            import math
            return 0.5 * math.exp(-3.0 * (utilization - 1.0))

    def calculate_monthly_cost(self, per_cycle_cost: float, cycles_per_month: int) -> float:
        """cycles_per_month comes from _cycles_per_month (18/25/24); there is no default."""
        return per_cycle_cost * cycles_per_month

    def calculate_scenario_scores(self, scenario: Dict) -> Dict:
        alternatives = []
        for alt_key in ['alternative_1', 'alternative_2', 'alternative_3']:
            if alt_key in scenario and scenario[alt_key]:
                alternatives.append(scenario[alt_key])

        raw_results = {}

        for alt in alternatives:
            print(f"\nProcessing alternative: {alt}")

            try:
                appliance = self._canonical_appliance(scenario['appliance'])
                utility_budget = float(scenario['utility_budget'])
                if not utility_budget > 0:
                    raise ValueError(f"utility_budget must be positive: {utility_budget!r}")
                run_time_hour, delay_hours = self.parse_alternative(alt, scenario)
                # kwh_per_cycle already reflects the appliance's age: within each
                # appliance type the dataset's per-cycle energy is moderately
                # correlated with appliance_age (older units assigned higher
                # kWh), so age's efficiency effect flows through here directly.
                energy_cost = self.calculate_energy_cost(
                    scenario['kwh_per_cycle'], run_time_hour, scenario['location']
                )
                emissions = self.calculate_environmental_impact(
                    scenario['kwh_per_cycle'], run_time_hour
                )
                comfort = self.calculate_comfort_score(
                    delay_hours, run_time_hour, scenario['housing_type'],
                    scenario['household_size'], appliance
                )
                practicality = self.calculate_practicality_score(
                    delay_hours, run_time_hour, scenario['housing_type'],
                    scenario['household_size'], appliance
                )
            except Exception as e:
                print(f"  scoring failed for {alt}: {e}; emitting sentinel {SENTINEL_VALUE}")
                raw_results[alt] = None
                continue

            raw_results[alt] = {
                'energy_cost_dollars': energy_cost,
                'emissions_lbs': emissions,
                'comfort_raw': comfort,
                'practicality_raw': practicality,
                'appliance': appliance,
                'utility_budget': utility_budget,
            }

        final_scores = {}

        for alt, raw in raw_results.items():
            if raw is None:
                final_scores[alt] = {
                    'energy_cost_score': SENTINEL_VALUE,
                    'environmental_score': SENTINEL_VALUE,
                    'comfort_score': SENTINEL_VALUE,
                    'practicality_score': SENTINEL_VALUE,
                    'raw_cost': SENTINEL_VALUE,
                    'raw_emissions': SENTINEL_VALUE,
                }
                continue

            energy_vf = self.apply_value_function(
                raw['energy_cost_dollars'],
                self.VF_ENERGY_COST,
                'energy_cost'
            )

            monthly_cost = self.calculate_monthly_cost(
                raw['energy_cost_dollars'],
                cycles_per_month=self._cycles_per_month(raw['appliance'])
            )

            budget_penalty = self.calculate_budget_penalty(
                monthly_cost,
                raw['utility_budget']
            )

            energy_vf_penalized = energy_vf * budget_penalty
            energy_vf = energy_vf_penalized

            env_vf = self.apply_value_function(
                raw['emissions_lbs'],
                self.VF_ENVIRONMENTAL,
                'environmental'
            )

            comfort_vf = self.apply_value_function(
                raw['comfort_raw'],
                self.VF_COMFORT,
                'comfort'
            )

            practicality_vf = self.apply_value_function(
                raw['practicality_raw'],
                self.VF_PRACTICALITY,
                'practicality'
            )

            final_scores[alt] = {
                'energy_cost_score': round(energy_vf, 2),
                'environmental_score': round(env_vf, 2),
                'comfort_score': round(comfort_vf, 2),
                'practicality_score': round(practicality_vf, 2),
                'raw_cost': round(raw['energy_cost_dollars'], 4),
                'raw_emissions': round(raw['emissions_lbs'], 3)
            }

        return final_scores


def process_appliance_scenarios(
    xlsx_filename: str = str(SCENARIO_DIR / "ApplianceScenarios.xlsx"),
    output_filename: str | None = None):
    csv_path = Path(xlsx_filename)
    output_path = require_safe_output_path(
        output_filename,
        option="--output",
        root=PROJECT_ROOT,
    )
    if output_path == csv_path.resolve():
        raise UnsafeOutputPathError("--output must be separate from the scenario input workbook")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    df = read_table_clean(
        csv_path,
        time_columns=['baseline_time'],
        keep_str_cols=[
            'baseline_time', 'question', 'location', 'appliance',
            'appliance_age', 'housing_type',
            'alternative_1', 'alternative_2', 'alternative_3',
        ],
    )

    required_cols = ['question', 'location', 'utility_budget', 'appliance', 'housing_type',
                     'household_size', 'kwh_per_cycle', 'appliance_age', 'baseline_time']

    def is_missing(value) -> bool:
        if value is None or pd.isna(value):
            return True
        return str(value).strip().lower() in {'', 'nan', 'none'}

    invalid_rows = []
    for row_index, row in df.iterrows():
        missing_cols = [col for col in required_cols if is_missing(row.get(col))]
        if missing_cols:
            invalid_rows.append((row_index, missing_cols))

    if invalid_rows:
        preview = ", ".join(
            f"row {row_index + 2} missing {missing_cols}" for row_index, missing_cols in invalid_rows[:5]
        )
        raise ValueError(
            f"ApplianceScenarios.xlsx contains {len(invalid_rows)} malformed row(s). "
            f"Fix or remove them before processing. Examples: {preview}"
        )

    print(f"Found {len(df)} valid appliance scenarios")

    calculator = ApplianceGroundTruthCalculator()

    results = []

    for idx, row in df.reset_index(drop=True).iterrows():
        print(f"\nProcessing scenario {idx + 1}/{len(df)}: {row['appliance']} in {row['location']}")

        alternatives = []
        for alt_col in ['alternative_1', 'alternative_2', 'alternative_3']:
            alt_val = str(row[alt_col]).strip()

            if pd.isna(row[alt_col]) or alt_val == '' or alt_val == 'nan':
                continue
            alternatives.append(alt_val)
        scenario = {
            'question': row['question'],
            'location': row['location'],
            'utility_budget': float(row.get('utility_budget', 0)),
            'appliance': row['appliance'],
            'housing_type': row['housing_type'],
            'household_size': int(row['household_size']),
            'kwh_per_cycle': float(row['kwh_per_cycle']),
            'appliance_age': row['appliance_age'],
            'baseline_time': row.get('baseline_time', ''),
            'alternative_1': row['alternative_1'],
            'alternative_2': row['alternative_2'],
            'alternative_3': row['alternative_3'],
        }

        try:
            scores = calculator.calculate_scenario_scores(scenario)
            alts_for_ranking = [
                {
                    "alternative": alt,
                    "energy_cost": scores[alt]["energy_cost_score"],
                    "environmental": scores[alt]["environmental_score"],
                    "comfort": scores[alt]["comfort_score"],
                    "practicality": scores[alt]["practicality_score"]
                }
                for alt in scores
            ]
            ranking_result = apply_mavt_ranking(alts_for_ranking)
            for alt, alt_scores in scores.items():
                result_row = {
                    'scenario_id': idx,
                    'question': row['question'],
                    'location': row['location'],
                    'utility_budget': float(row.get('utility_budget', 0)),
                    'appliance': row['appliance'],
                    'appliance_age': row['appliance_age'],
                    'housing_type': row['housing_type'],
                    'household_size': row['household_size'],
                    'kwh_per_cycle': row['kwh_per_cycle'],
                    'alternative': alt,
                    'energy_cost_score': alt_scores['energy_cost_score'],
                    'environmental_score': alt_scores['environmental_score'],
                    'comfort_score': alt_scores['comfort_score'],
                    'practicality_score': alt_scores['practicality_score'],
                    'mavt_score': ranking_result["weighted_scores"][list(scores.keys()).index(alt)],
                    'rank': ranking_result["ranks"][list(scores.keys()).index(alt)],
                    'raw_cost': alt_scores['raw_cost'],
                    'raw_emissions': alt_scores['raw_emissions']
                }
                results.append(result_row)

        except Exception as e:
            print(f"ERROR processing scenario {idx}: {e}")
            import traceback
            traceback.print_exc()
            continue

    results_df = pd.DataFrame(results)
    _STR_COLS = ['question', 'location', 'appliance', 'appliance_age', 'housing_type', 'alternative']
    _INT_COLS = ['scenario_id', 'household_size', 'rank']
    for c in _STR_COLS:
        if c in results_df.columns:
            results_df[c] = results_df[c].fillna("").astype(str)
    for c in _INT_COLS:
        if c in results_df.columns:
            results_df[c] = results_df[c].astype("Int64")
    results_df.to_excel(output_path, index=False, engine="openpyxl")

    print(f"\nGround truth saved to {output_path}")
    print(f"Total alternatives scored: {len(results_df)}")
    return results_df



def main(argv=None):
    parser = argparse.ArgumentParser(description="Calculate appliance ground-truth scores.")
    parser.add_argument(
        "--input",
        default=str(SCENARIO_DIR / "ApplianceScenarios.xlsx"),
        help="scenario workbook to read (default: workbooks/scenarios/ApplianceScenarios.xlsx)",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="explicit safe output workbook path outside frozen repository data",
    )
    args = parser.parse_args(argv)
    try:
        process_appliance_scenarios(args.input, args.output)
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
