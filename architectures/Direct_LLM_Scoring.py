import os
import argparse
import sys
import json
import time
import hashlib
import logging
import numpy as np
from datetime import datetime, timezone
from typing import Dict, List, Tuple
from pathlib import Path
import requests
from dotenv import load_dotenv
import pandas as pd

IMPORT_ROOT = Path(__file__).resolve().parents[1]
if str(IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(IMPORT_ROOT))

from common.paths import (
    RUN_OUTPUT_DIR_ENV,
    UnsafeOutputPathError,
    repository_root,
    require_safe_output_directory,
)
PROJECT_ROOT = repository_root(start=__file__)
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from common.model_config import (
    get_model_id,
    get_output_folder_for_model_id,
    get_reasoning_payload,
    N_RUNS,
    TEMPERATURE,
    MAX_RETRIES,
    REQUEST_TIMEOUT,
    RETRY_BASE_DELAY,
    MAX_RETRY_BACKOFF,
    CRITERION_WEIGHTS,
    TIE_BREAK_PRIORITY,
    EXTRACTION_INVALID_JSON,
    FAILED_MISSING_SCORE,
    FAILED_OUT_OF_BOUNDS,
    FAILED_INVALID_SCORE_TYPE,
    FAILED_API_EXHAUSTED,
    FAILED_UNKNOWN,
)
from common.sentinel_utils import (
    _atomic_write_json,
    _atomic_write_xlsx,
    apply_mavt_ranking,
    add_call_usage,
    build_openrouter_payload,
    call_log_fields,
    CRITERIA,
    extract_json_object,
    has_sentinel_scores,
    is_numeric_score,
    init_usage_totals,
    log_run_event,
    merge_usage_totals,
    MAVT_ROUND_DECIMALS,
    MAX_OUTPUT_TOKENS,
    openrouter_chat,
    OpenRouterFatalError,
    RunAbort,
    read_table_clean,
    run_file_state,
    utc_now,
    RawCallLog,
    SENTINEL_VALUE,
    SENTINEL_FLOAT,
    FAILED_API_BAD_REQUEST,
    FAILED_TRUNCATED,
)

ARCHITECTURE = "Direct_LLM_Scoring"

# Raw call logger, started by runner.
RAW_LOG = RawCallLog()

TEST_SCENARIOS = PROJECT_ROOT / "workbooks/scenarios" / "TestScenarios.xlsx"


load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

OPENROUTER_HTTP_REFERER = os.getenv("OPENROUTER_HTTP_REFERER", "https://local.app/llm-mcda")
OPENROUTER_APP_TITLE = os.getenv("OPENROUTER_APP_TITLE", "LLM-MCDA-Paper")

DEBUG_API = os.getenv("DEBUG_API", "false").lower() == "true"
DEBUG_LEVEL = logging.DEBUG if DEBUG_API else logging.INFO

logging.basicConfig(
    level=DEBUG_LEVEL,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

MODEL_ID = get_model_id()

logger = logging.getLogger(__name__)
if DEBUG_API:
    logger.debug(f"DEBUG_API mode enabled - will log full API responses")
    logger.debug(f"Model: {MODEL_ID}")
    logger.debug(f"Temperature: {TEMPERATURE}")
    logger.debug(f"Max retries: {MAX_RETRIES}")
    logger.debug(f"Request timeout: {REQUEST_TIMEOUT}s")

API_CONFIG = {
    "endpoint": "https://openrouter.ai/api/v1/chat/completions",
    "model": MODEL_ID,
    "temperature": TEMPERATURE, 
    "reasoning": get_reasoning_payload(),
}
logger.info(f"Reasoning payload: {API_CONFIG['reasoning']}")

TRANSIENT_HTTP_STATUS_CODES = {408, 429, 500, 502, 503, 504}

PURE_FAILURE_COUNTER_KEYS = [
    EXTRACTION_INVALID_JSON,
    FAILED_MISSING_SCORE,
    FAILED_OUT_OF_BOUNDS,
    FAILED_INVALID_SCORE_TYPE,
    FAILED_API_EXHAUSTED,
    FAILED_API_BAD_REQUEST,
    FAILED_TRUNCATED,
    FAILED_UNKNOWN
]


def _init_failure_counters() -> Dict[str, int]:
    return {key: 0 for key in PURE_FAILURE_COUNTER_KEYS}


def _increment_failure_counters(counters: Dict[str, int], failure_types: List[str]) -> None:
    for failure_type in set(failure_types):
        if failure_type in counters:
            counters[failure_type] += 1


def _is_transient_http_status(status_code: int) -> bool:
    return status_code in TRANSIENT_HTTP_STATUS_CODES or status_code >= 520

def query_openrouter(messages: List[Dict], max_retries: int = MAX_RETRIES) -> Tuple[str, Dict]:
    """Send chat completion request to OpenRouter with retries."""
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise ValueError("OPENROUTER_API_KEY not found in environment variables")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": OPENROUTER_HTTP_REFERER,
        "X-Title": OPENROUTER_APP_TITLE
    }

    payload = build_openrouter_payload(
        API_CONFIG["model"], messages, API_CONFIG["temperature"], API_CONFIG["reasoning"]
    )
    if API_CONFIG.get("native_thinking") is not None:
        payload.update(API_CONFIG["native_thinking"])

    call = openrouter_chat(
        payload, headers,
        endpoint=API_CONFIG["endpoint"],
        max_retries=max_retries,
        timeout=REQUEST_TIMEOUT,
        is_transient=_is_transient_http_status,
        base_delay=RETRY_BASE_DELAY,
        max_backoff=MAX_RETRY_BACKOFF,
        logger=logger,
    )

    diagnostics = {
        "tokens_input": call["prompt_tokens"],
        "tokens_output": call["completion_tokens"],
        "latency_ms": call["latency_ms"],
        "retries": call["retries"],
        "success": call["ok"],
        **call_log_fields(call),
    }

    if call["ok"]:
        if DEBUG_API:
            logger.debug(f"Returning content (len={len(call['content'])}): {call['content'][:200]}...")
        return call["content"], diagnostics

    diagnostics["failure_types"] = [call["failure_type"]]
    if call["truncated"]:
        # Partial text goes to the raw log only; score_alternative does not parse it.
        return call["content"], diagnostics
    return None, diagnostics


def build_user_prompt(
    scenario: Dict,
    alternative: str,
    include_calculator_rules: bool = False,
    include_withheld_parameters: bool = False,
    withheld_params: dict | None = None,
) -> str:
    decision_type = scenario.get('decision_type', 'N/A')
    
    all_alts = [
        scenario.get("alternative_1", ""),
        scenario.get("alternative_2", ""),
        scenario.get("alternative_3", "")
    ]
    other_alts = [str(a) for a in all_alts if a not in (None, "", "N/A") and str(a) != str(alternative)]
    
    prompt = f'Score this alternative: "{alternative}"\n'
    prompt += f'Other alternatives available for this decision: {other_alts}\n\n'
    prompt += f'For the decision: "{scenario.get("question", "N/A")}"\n'
    prompt += "SCENARIO CONTEXT:\n"
    prompt += f"- Location: {scenario.get('location', 'N/A')}\n"

    if decision_type == 'HVAC':
        prompt += f"- Outdoor Temp: {scenario.get('outdoor_temp', 'N/A')} deg F\n"
        prompt += f"- Square Footage: {scenario.get('square_footage', 'N/A')} sqft\n"
        prompt += f"- Insulation: {scenario.get('insulation', 'N/A')}\n"
        prompt += f"- Household Size: {scenario.get('household_size', 'N/A')} occupants\n"
        prompt += f"- Housing Type: {scenario.get('housing_type', 'N/A')}\n"
        prompt += f"- House Age: {scenario.get('house_age', 'N/A')}\n"
        prompt += f"- Utility Budget: ${scenario.get('utility_budget', 'N/A')}/month\n"

    elif decision_type == 'Appliance':
        prompt += f"- Appliance Age Range: {scenario.get('appliance_age', 'N/A')}\n"
        prompt += f"- Household Size: {scenario.get('household_size', 'N/A')} occupants\n"
        prompt += f"- Housing Type: {scenario.get('housing_type', 'N/A')}\n"
        prompt += f"- Utility Budget: ${scenario.get('utility_budget', 'N/A')}/month\n"

    elif decision_type == 'Shower':
        prompt += f"- Outdoor Temp: {scenario.get('outdoor_temp', 'N/A')} deg F\n"
        prompt += f"- Flow Rate: {scenario.get('flow_rate', 'N/A')}\n"
        prompt += f"- Household Size: {scenario.get('household_size', 'N/A')} occupants\n"
        prompt += f"- Housing Type: {scenario.get('housing_type', 'N/A')}\n"
        prompt += f"- Utility Budget: ${scenario.get('utility_budget', 'N/A')}/month\n"

    prompt += "\nProvide scores (0-1) for all 4 criteria.\n"
    prompt += "Consider how this specific alternative performs given the scenario context.\n"

    if include_withheld_parameters and withheld_params:
        from architectures.calculator_rules_prompt import format_withheld_parameters
        prompt += "\n" + format_withheld_parameters(str(decision_type), withheld_params)

    if include_calculator_rules:
        from architectures.calculator_rules_prompt import format_calculator_rules
        prompt += "\n" + format_calculator_rules(str(decision_type))

    return prompt


def score_alternative(
    scenario: Dict,
    alternative: str,
    include_calculator_rules: bool = False,
    include_withheld_parameters: bool = False,
    withheld_params: dict | None = None,
    dry_run: bool = False,
) -> Tuple[Dict, Dict]:

    system_prompt = """You are an expert household decision analyst specializing in Multi-Criteria Decision Analysis (MCDA).
    You consistently utilize all information given in the scenario context. Score alternatives on four criteria using the inclusive 0-1 scale (0.0 <= score <= 1.0):

HVAC:
- energy_cost: good when the setpoint demands little from the system given outdoor
  conditions; moderate when the system must work harder; poor when the
  setpoint requires extreme effort.
- environmental: good when the system runs efficiently; moderate when
  runtime and load are average; poor when high load drives sustained high emissions.
- comfort: good when the setpoint feels comfortable for the outdoor temperature;
  moderate when slightly outside typical preference; poor when noticeably too
  hot or cold.
- practicality: good when the setpoint is easy for the user and system to maintain without
  strain; moderate when borderline; poor when extreme enough to risk override or
  system stress.

Appliance (scheduling):
- energy_cost: good during off-peak rate hours; moderate in shoulder periods;
  poor when scheduled during peak pricing windows.
- environmental: good when grid emissions are low (typically overnight);
  moderate during shoulder hours; poor when peak-period generation is dirtiest.
- comfort: good when the appliance is available with little or no delay; moderate
  when availability is pushed later into the evening; poor when results are not
  ready until the following morning.
- practicality: good when scheduling is easy to remember and socially unobtrusive;
  moderate when timing requires some planning; poor when running in the middle of
  the night creates noise or coordination difficulty.

Shower (duration):
- energy_cost: good when short; worsens continuously as duration increases.
- environmental: good when water volume used is low; worsens continuously as
  duration increases.
- comfort: good near a typical shower length; poor when too short to feel adequate
  or long enough to feel wasteful.
- practicality: good when the duration is sustainable as a daily habit; poor when
  too short to realistically maintain or long enough to cause hot water contention.

Return ONLY: {"energy_cost": X, "environmental": X, "comfort": X, "practicality": X} where each X is between 0.0 and 1.0. You must distinguish between the criteria: do not assign the same score to all 4 criteria for an alternative unless performance is actually identical across them.
"""

    user_prompt = build_user_prompt(
        scenario,
        alternative,
        include_calculator_rules=include_calculator_rules,
        include_withheld_parameters=include_withheld_parameters,
        withheld_params=withheld_params,
    )

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    if dry_run:
        est_prompt_tokens = max(1, (len(system_prompt) + len(user_prompt)) // 4)
        return (
            {
                "energy_cost": 0.5,
                "environmental": 0.5,
                "comfort": 0.5,
                "practicality": 0.5,
            },
            {
                "success": True,
                "dry_run": True,
                "latency_ms": 0,
                "tokens_input": est_prompt_tokens,
                "tokens_output": 120,
                "prompt_text": user_prompt,
                "system_prompt_text": system_prompt,
            },
        )

    try:
        response, diagnostics = query_openrouter(messages)
    except OpenRouterFatalError as e:
        # The process is stopping (401/402/403 or repeated failures); archive the
        # failing call first, then let the abort propagate.
        _record_call(scenario, alternative, system_prompt, user_prompt, None,
                     e.diagnostics, None, [e.diagnostics.get("failure_type") or "FATAL"])
        raise

    # The raw record is written after validation so it carries the outcome. If
    # validation itself raises, the call is still archived before the raise.
    try:
        scores, diagnostics = _validate_scores(response, diagnostics, alternative)
    except Exception as e:
        _record_call(scenario, alternative, system_prompt, user_prompt, response,
                     diagnostics, None, [FAILED_UNKNOWN], validation_error=str(e))
        raise
    _record_call(scenario, alternative, system_prompt, user_prompt, response,
                 diagnostics, scores, diagnostics.get("failure_types", []))
    return scores, diagnostics


def _record_call(scenario: Dict, alternative: str, system_prompt: str, user_prompt: str,
                 response, diagnostics: Dict, scores, failure_types, **extra) -> None:
    """Append one scoring call (request, response, provenance, outcome) to RAW_LOG."""
    diagnostics = diagnostics or {}
    RAW_LOG.record(
        architecture=ARCHITECTURE,
        decision_type=scenario.get("decision_type", ""),
        alternative=str(alternative),
        model=API_CONFIG["model"],
        system_prompt_sha256=hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
        prompt=user_prompt,
        prompt_sha256=hashlib.sha256(user_prompt.encode("utf-8")).hexdigest(),
        response=response or "",
        prompt_tokens=diagnostics.get("tokens_input", diagnostics.get("prompt_tokens", 0)),
        completion_tokens=diagnostics.get("tokens_output", diagnostics.get("completion_tokens", 0)),
        latency_ms=diagnostics.get("latency_ms", 0),
        api_success=response is not None,
        **call_log_fields(diagnostics),
        scores=scores,
        scores_valid=scores is not None and not has_sentinel_scores(scores),
        failure_types=list(failure_types or []),
        **extra,
    )


def _validate_scores(response, diagnostics: Dict, alternative: str) -> Tuple[Dict, Dict]:
    """Validate and parse 0-1 scores from model output."""
    logger.debug(f"=== SCORING RESPONSE for '{alternative}' ===")
    logger.debug(f"Raw response (first 1000 chars): {response[:1000] if response else 'None'}")
    logger.debug(f"Response length: {len(response) if response else 0} chars")
    
    diagnostics.setdefault("failure_types", [])

    api_fallback_scores = {
        "energy_cost": SENTINEL_VALUE,
        "environmental": SENTINEL_VALUE,
        "comfort": SENTINEL_VALUE,
        "practicality": SENTINEL_VALUE,
    }

    parse_failure_scores = {
        "energy_cost": SENTINEL_VALUE,
        "environmental": SENTINEL_VALUE,
        "comfort": SENTINEL_VALUE,
        "practicality": SENTINEL_VALUE,
    }

    if diagnostics.get("truncated"):
        logging.error(f"LLM response truncated (finish_reason=length) for alternative: {alternative}")
        diagnostics["success"] = False
        diagnostics["failure_types"] = [FAILED_TRUNCATED]
        return api_fallback_scores, diagnostics

    if not response:
        logging.error(f"LLM scoring failed for alternative: {alternative}")
        if not diagnostics.get("failure_types"):
            diagnostics["failure_types"] = [FAILED_UNKNOWN]
        return api_fallback_scores, diagnostics


    diagnostics["success"] = False

    try:
        scores = extract_json_object(response, CRITERIA)
        if scores is None:
            raise ValueError("no JSON object with the criterion keys in the reply")

        diagnostics["success"] = True
        validation_failed = False
        validation_failure_types = set()

        validated_scores = {}
        for criterion in ["energy_cost", "environmental", "comfort", "practicality"]:
            if criterion not in scores:
                logging.warning(f"Missing score for {criterion}; using sentinel {SENTINEL_VALUE}")
                validated_scores[criterion] = SENTINEL_VALUE
                validation_failed = True
                validation_failure_types.add(FAILED_MISSING_SCORE)
                continue

            raw_score = scores[criterion]

            if is_numeric_score(raw_score):
                raw_value = float(raw_score)
                if 0.0 <= raw_value <= 1.0:
                    validated_scores[criterion] = raw_value
                else:
                    logging.warning(f"Out-of-range score for {criterion}: {raw_value}; using sentinel {SENTINEL_VALUE}")
                    validated_scores[criterion] = SENTINEL_VALUE
                    validation_failed = True
                    validation_failure_types.add(FAILED_OUT_OF_BOUNDS)
            else:
                logging.warning(f"Invalid score type for {criterion}: {raw_score}")
                validated_scores[criterion] = SENTINEL_VALUE
                validation_failed = True
                validation_failure_types.add(FAILED_INVALID_SCORE_TYPE)

        if validation_failed:
            diagnostics["success"] = False
            diagnostics["failure_types"] = sorted(validation_failure_types) if validation_failure_types else [FAILED_UNKNOWN]
            return validated_scores, diagnostics

        diagnostics["failure_types"] = []

        return validated_scores, diagnostics

    except (json.JSONDecodeError, ValueError) as e:
        diagnostics["success"] = False
        diagnostics["failure_types"] = [EXTRACTION_INVALID_JSON]
        logging.error(f"JSON parse failed: {e}. Raw response: {response[:200]}")
        return parse_failure_scores, diagnostics



def run_scenario(
    scenario: Dict,
    include_calculator_rules: bool = False,
    include_withheld_parameters: bool = False,
    withheld_params_by_sid: dict | None = None,
    dry_run: bool = False,
) -> Dict:
    alternatives = [
        scenario.get("alternative_1", ""),
        scenario.get("alternative_2", ""),
        scenario.get("alternative_3", "")

    ]

    alternatives_scores = []
    total_diagnostics = {
        "api_calls": 0,
        "total_latency_ms": 0,
        "total_tokens_input": 0,
        "total_tokens_output": 0,
        "successful_calls": 0,
        "failed_calls": 0,
        **init_usage_totals(),
        **_init_failure_counters()
    }

    for alt in alternatives:
        sid = scenario.get("scenario_id")
        gt_params = (withheld_params_by_sid or {}).get(sid) if include_withheld_parameters else None
        scores, diagnostics = score_alternative(
            scenario,
            alt,
            include_calculator_rules=include_calculator_rules,
            include_withheld_parameters=include_withheld_parameters,
            withheld_params=gt_params,
            dry_run=dry_run,
        )
        add_call_usage(total_diagnostics, diagnostics)
        alt_failed = has_sentinel_scores(scores)
        if alt_failed:
            diagnostics["success"] = False

        alternatives_scores.append({
            "alternative": alt,
            "failed": alt_failed,
            **scores
        })

        total_diagnostics["api_calls"] += 1
        total_diagnostics["total_latency_ms"] += diagnostics["latency_ms"]
        total_diagnostics["total_tokens_input"] += diagnostics["tokens_input"]
        total_diagnostics["total_tokens_output"] += diagnostics["tokens_output"]

        if diagnostics["success"]:
            total_diagnostics["successful_calls"] += 1
        else:
            failure_types = diagnostics.get("failure_types") or [FAILED_UNKNOWN]
            total_diagnostics["failed_calls"] += 1
            _increment_failure_counters(total_diagnostics, failure_types)

    total_diagnostics["scenario_failed"] = total_diagnostics["failed_calls"] > 0

    ranking_results = apply_mavt_ranking(alternatives_scores)

    return {
        "decision_type": scenario.get("decision_type", "N/A"),
        "scenario_id": scenario.get("scenario_id", "N/A"),
        "question": scenario.get("question", "N/A"),
        "location": scenario.get("location", "N/A"),
        "outdoor_temp": scenario.get("outdoor_temp", "N/A"),
        "appliance_age": scenario.get("appliance_age", ""),
        "flow_rate": scenario.get("flow_rate", ""),
        "alternatives_scores": alternatives_scores,
        "ranking_results": ranking_results,
        "diagnostics": total_diagnostics
    }


PURE_RESULT_FIELDNAMES = [
    "scenario_id", "decision_type", "question", "location", "outdoor_temp",
    "appliance_age", "flow_rate", "alternative",
    "energy_cost", "environmental", "comfort", "practicality",
    "rank", "weighted_score",
    "collected_utc", "model_id",
]


def _load_withheld_params_for_scenarios(scenarios: List[Dict]) -> Dict[int, Dict]:
    """Load ground-truth hidden parameters per scenario_id for oracle ablation tests."""
    from architectures.calculator_rules_prompt import load_withheld_params_for_scenarios
    return load_withheld_params_for_scenarios(scenarios)


def run_test_set(
    test_path: str,
    output_path: str,
    output_diagnostics_path: str,
    include_calculator_rules: bool = False,
    include_withheld_parameters: bool = False,
    dry_run: bool = False,
    max_scenarios: int | None = None,
) -> Dict:
    """Run a single benchmark pass over the test scenarios and write its xlsx + diagnostics."""
    test_csv_path = Path(test_path)
    output_csv_path = Path(output_path)
    output_diagnostics_path = Path(output_diagnostics_path)
    output_csv_path.parent.mkdir(parents=True, exist_ok=True)
    output_diagnostics_path.parent.mkdir(parents=True, exist_ok=True)

    scenarios = []
    df = read_table_clean(
        test_csv_path,
        keep_str_cols=["alternative_1", "alternative_2", "alternative_3"],
    )
    for i, row in df.iterrows():
        record = row.to_dict()
        record["scenario_id"] = i + 1
        scenarios.append(record)
    if max_scenarios is not None and max_scenarios > 0:
        scenarios = scenarios[:max_scenarios]

    withheld_params_by_sid = (
        _load_withheld_params_for_scenarios(scenarios)
        if include_withheld_parameters
        else {}
    )

    logging.info(f"Loaded {len(scenarios)} test scenarios from {test_csv_path}")

    all_results = []
    run_start_utc = datetime.now(timezone.utc).isoformat()
    cumulative_diagnostics = {
        "collected_utc": run_start_utc,
        "collected_utc_start": run_start_utc,
        "collected_utc_end": None,
        "architecture": ARCHITECTURE,
        "model_id": API_CONFIG["model"],
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "include_calculator_rules": bool(include_calculator_rules),
        "include_withheld_parameters": bool(include_withheld_parameters),
        "dry_run": bool(dry_run),
        "total_scenarios": len(scenarios),
        "total_api_calls": 0,
        "total_latency_ms": 0,
        "total_tokens_input": 0,
        "total_tokens_output": 0,
        "successful_calls": 0,
        "failed_calls": 0,
        "successful_scenarios": 0,
        "failed_scenarios": 0,
        **init_usage_totals(),
        **_init_failure_counters()
    }

    if not dry_run:
        RAW_LOG.start(output_csv_path.with_name(f"{output_csv_path.stem}_raw.jsonl"))

    for i, scenario in enumerate(scenarios):
        logging.info(f"Processing scenario {i + 1}/{len(scenarios)}: {scenario.get('question', 'N/A')[:50]}...")
        if not dry_run:
            RAW_LOG.set_scenario(scenario.get("scenario_id", i + 1))

        try:
            result = run_scenario(
                scenario,
                include_calculator_rules=include_calculator_rules,
                include_withheld_parameters=include_withheld_parameters,
                withheld_params_by_sid=withheld_params_by_sid,
                dry_run=dry_run,
            )
        except Exception as e:
            logging.exception(f"Scenario crashed and was marked failed: {e}")
            fallback_alternatives = [
                scenario.get("alternative_1", ""),
                scenario.get("alternative_2", ""),
                scenario.get("alternative_3", "")
            ]
            result = {
                "decision_type": scenario.get("decision_type", "N/A"),
                "scenario_id": scenario.get("scenario_id", "N/A"),
                "question": scenario.get("question", "N/A"),
                "location": scenario.get("location", "N/A"),
                "outdoor_temp": scenario.get("outdoor_temp", "N/A"),
                "appliance_age": scenario.get("appliance_age", ""),
                "flow_rate": scenario.get("flow_rate", ""),
                "alternatives_scores": [
                    {
                        "alternative": alt,
                        "energy_cost": None,
                        "environmental": None,
                        "comfort": None,
                        "practicality": None,
                    }
                    for alt in fallback_alternatives
                ],
                "ranking_results": {
                    "ranked_alternatives": [],
                    "ranks": [SENTINEL_VALUE, SENTINEL_VALUE, SENTINEL_VALUE],
                    "weighted_scores": [SENTINEL_FLOAT, SENTINEL_FLOAT, SENTINEL_FLOAT],
                    "error": str(e)
                },
                "diagnostics": {
                    "api_calls": 0,
                    "total_latency_ms": 0,
                    "total_tokens_input": 0,
                    "total_tokens_output": 0,
                    "successful_calls": 0,
                    "failed_calls": len(fallback_alternatives),
                    "scenario_failed": True,
                    "scenario_error": str(e),
                    **_init_failure_counters()
                }
            }

        # UTC time this scenario's calls finished; written on each of its rows.
        result["collected_utc"] = utc_now()
        all_results.append(result)

        diag = result["diagnostics"]
        cumulative_diagnostics["total_api_calls"] += diag["api_calls"]
        cumulative_diagnostics["total_latency_ms"] += diag["total_latency_ms"]
        cumulative_diagnostics["total_tokens_input"] += diag["total_tokens_input"]
        cumulative_diagnostics["total_tokens_output"] += diag["total_tokens_output"]
        cumulative_diagnostics["successful_calls"] += diag["successful_calls"]
        cumulative_diagnostics["failed_calls"] += diag["failed_calls"]
        merge_usage_totals(cumulative_diagnostics, diag)
        for counter_key in PURE_FAILURE_COUNTER_KEYS:
            cumulative_diagnostics[counter_key] += diag.get(counter_key, 0)
        if diag.get("scenario_failed", False):
            cumulative_diagnostics["failed_scenarios"] += 1
        else:
            cumulative_diagnostics["successful_scenarios"] += 1

    RAW_LOG.stop()
    cumulative_diagnostics["collected_utc_end"] = datetime.now(timezone.utc).isoformat()

    avg_latency = cumulative_diagnostics["total_latency_ms"] / max(cumulative_diagnostics["total_api_calls"], 1)
    scenario_success_rate = cumulative_diagnostics["successful_scenarios"] / max(cumulative_diagnostics["total_scenarios"], 1)

    cumulative_diagnostics["avg_latency_ms"] = avg_latency
    cumulative_diagnostics["scenario_success_rate"] = scenario_success_rate

    rows = []
    for result in all_results:
        scenario_id = result["scenario_id"]
        question = result["question"]
        location = result["location"]
        outdoor_temp = result["outdoor_temp"]
        appliance_age = result["appliance_age"]
        flow_rate = result["flow_rate"]
        decision_type = result["decision_type"]
        scenario_failed = result.get("diagnostics", {}).get("scenario_failed", False)

        ranks = result["ranking_results"]["ranks"]
        weighted_scores = result["ranking_results"]["weighted_scores"]

        for alt_idx, alt_scores in enumerate(result["alternatives_scores"]):
            alt = alt_scores["alternative"]

            if scenario_failed:
                energy_cost = SENTINEL_VALUE
                environmental = SENTINEL_VALUE
                comfort = SENTINEL_VALUE
                practicality = SENTINEL_VALUE
                rank = SENTINEL_VALUE
                weighted_score = SENTINEL_FLOAT
            else:
                energy_cost = alt_scores["energy_cost"]
                environmental = alt_scores["environmental"]
                comfort = alt_scores["comfort"]
                practicality = alt_scores["practicality"]
                rank = ranks[alt_idx]
                weighted_score = weighted_scores[alt_idx]

            rows.append({
                "scenario_id": scenario_id,
                "decision_type": decision_type,
                "question": question,
                "location": location,
                "outdoor_temp": outdoor_temp,
                "appliance_age": appliance_age,
                "flow_rate": flow_rate,
                "alternative": alt,
                "energy_cost": energy_cost,
                "environmental": environmental,
                "comfort": comfort,
                "practicality": practicality,
                "rank": rank,
                "weighted_score": weighted_score,
                "collected_utc": result["collected_utc"],
                "model_id": API_CONFIG["model"],
            })

    _atomic_write_xlsx(pd.DataFrame(rows, columns=PURE_RESULT_FIELDNAMES), output_csv_path)
    logging.info(f"Results saved to {output_csv_path}")

    _atomic_write_json(cumulative_diagnostics, output_diagnostics_path)
    logging.info(f"Diagnostics saved to {output_diagnostics_path}")

    return cumulative_diagnostics


def run_multi_and_aggregate(
    test_csv_path: str,
    base_output_csv: str,
    base_diagnostics_path: str,
    include_calculator_rules: bool = False,
    include_withheld_parameters: bool = False,
    dry_run: bool = False,
    max_scenarios: int | None = None,
) -> None:
    """Run N_RUNS passes and aggregate."""
    base = Path(base_output_csv)
    base_diag = Path(base_diagnostics_path)
    events_log = base.with_name(f"{base.stem}_events.log")
    run_paths = []
    skipped_runs = []

    old_format = [
        base.with_name(f"{base.stem}_run_{i:02d}{base.suffix}").name
        for i in range(1, N_RUNS + 1)
        if run_file_state(base.with_name(f"{base.stem}_run_{i:02d}{base.suffix}")) == "old_format"
    ]
    if old_format:
        msg = f"Found legacy run files missing collected_utc: {old_format}."
        log_run_event(events_log, msg)
        raise RuntimeError(msg)

    for run_idx in range(1, N_RUNS + 1):
        run_path = base.with_name(f"{base.stem}_run_{run_idx:02d}{base.suffix}")
        diag_path = base_diag.with_name(f"{base_diag.stem}_run_{run_idx:02d}{base_diag.suffix}")
        if run_file_state(run_path) == "complete":
            logging.info(f"--- Run {run_idx}/{N_RUNS}: resuming from {run_path.name} ---")
            log_run_event(events_log, f"SKIP run {run_idx}/{N_RUNS}: {run_path.name} already complete (resumed)")
            run_paths.append(run_path)
            skipped_runs.append(run_idx)
            continue
        logging.info(f"--- Run {run_idx}/{N_RUNS} -> {run_path.name} ---")
        log_run_event(events_log, f"START run {run_idx}/{N_RUNS} -> {run_path.name} model={API_CONFIG['model']}")
        try:
            run_test_set(
                str(test_csv_path),
                str(run_path),
                str(diag_path),
                include_calculator_rules=include_calculator_rules,
                include_withheld_parameters=include_withheld_parameters,
                dry_run=dry_run,
                max_scenarios=max_scenarios,
            )
            run_paths.append(run_path)
            log_run_event(events_log, f"DONE run {run_idx}/{N_RUNS} -> {run_path.name}")
        except RunAbort as e:
            logging.critical(f"Run {run_idx} aborted, nothing saved for it: {e}")
            log_run_event(events_log, f"ABORT run {run_idx}/{N_RUNS}: {e}")
            raise
        except Exception as e:
            logging.error(f"Run {run_idx} failed and will be excluded from aggregation: {e}")
            log_run_event(events_log, f"FAILED run {run_idx}/{N_RUNS}: {e}")

    if skipped_runs:
        logging.info(f"Resumed {len(skipped_runs)} existing run(s): {skipped_runs}")

    n_runs = len(run_paths)
    if n_runs == 0:
        logging.error("All runs failed. No aggregation possible.")
        return
    if n_runs < N_RUNS:
        logging.warning(
            f"Only {n_runs}/{N_RUNS} runs completed. "
            f"Aggregating over {n_runs} runs."
        )
    logging.info(f"{n_runs}/{N_RUNS} runs complete. Aggregating scores...")

    valid_run_paths = []
    run_dfs = []
    for p in run_paths:
        try:
            run_dfs.append(read_table_clean(p))
            valid_run_paths.append(p)
        except Exception as e:
            logging.warning(f"Could not read {p.name}, skipping from aggregation: {e}")
    if len(run_dfs) == 0:
        logging.error("No run files could be read. Aggregation aborted.")
        return
    n_readable = len(run_dfs)
    if n_readable < n_runs:
        logging.warning(f"Aggregating over {n_readable}/{n_runs} readable runs.")

    combined = pd.concat(run_dfs, ignore_index=True)
    combined = combined.drop(columns=["rank", "weighted_score"], errors="ignore")

    CRITERIA_COLS = ["energy_cost", "environmental", "comfort", "practicality"]
    SENTINEL = SENTINEL_FLOAT

    for c in CRITERIA_COLS:
        combined[c] = pd.to_numeric(combined[c], errors="coerce")
        combined.loc[combined[c] == SENTINEL, c] = np.nan

    GROUP_KEYS = ["scenario_id", "alternative"]
    META_COLS = [
        "decision_type", "question", "location",
        "outdoor_temp", "appliance_age", "flow_rate",
    ]

    n_valid_runs = combined.groupby(GROUP_KEYS)[CRITERIA_COLS[0]].apply(
        lambda s: s.notna().sum()
    ).reset_index(name="n_successful_runs")

    avg_criteria = combined.groupby(GROUP_KEYS, as_index=False)[CRITERIA_COLS].mean()
    std_criteria = combined.groupby(GROUP_KEYS, as_index=False)[CRITERIA_COLS].std()
    avg_meta = combined.groupby(GROUP_KEYS, as_index=False)[META_COLS].first()

    avg = avg_criteria.merge(avg_meta, on=GROUP_KEYS)
    avg = avg.merge(n_valid_runs, on=GROUP_KEYS)
    avg["n_runs"] = n_readable
    avg["n_failed_runs"] = avg["n_runs"] - avg["n_successful_runs"]

    std_criteria = std_criteria.rename(columns={c: f"{c}_std" for c in CRITERIA_COLS})
    stats_df = avg.merge(std_criteria, on=GROUP_KEYS)

    if n_readable == 1:
        logging.warning(
            "Only 1 run aggregated — std columns will be NaN (undefined for N=1)."
        )
        for c in CRITERIA_COLS:
            col = f"{c}_std"
            if col in stats_df.columns:
                stats_df[col] = "N/A (N=1)"

    for c in CRITERIA_COLS:
        avg[c] = avg[c].fillna(SENTINEL)

    avg["rank"] = int(SENTINEL)
    avg["weighted_score"] = float(SENTINEL)

    for sid in avg["scenario_id"].unique():
        sc_mask = avg["scenario_id"] == sid
        sc = avg[sc_mask]
        valid_idx = sc.index[~sc[CRITERIA_COLS].eq(SENTINEL).any(axis=1)]
        if len(valid_idx) > 0:
            ws = (
                avg.loc[valid_idx, "energy_cost"] * CRITERION_WEIGHTS["energy_cost"] +
                avg.loc[valid_idx, "environmental"] * CRITERION_WEIGHTS["environmental"] +
                avg.loc[valid_idx, "comfort"] * CRITERION_WEIGHTS["comfort"] +
                avg.loc[valid_idx, "practicality"] * CRITERION_WEIGHTS["practicality"]
            ).round(MAVT_ROUND_DECIMALS)
            avg.loc[valid_idx, "weighted_score"] = ws
            sub = avg.loc[valid_idx].copy()
            sub["weighted_score"] = ws
            sort_cols = ["weighted_score"] + TIE_BREAK_PRIORITY
            sub_sorted = sub.sort_values(sort_cols, ascending=[False] * len(sort_cols), kind="mergesort")
            avg.loc[sub_sorted.index, "rank"] = list(range(1, len(sub_sorted) + 1))

    col_order = [
        "scenario_id", "decision_type", "question", "location", "outdoor_temp",
        "appliance_age", "flow_rate", "alternative",
        "energy_cost", "environmental", "comfort", "practicality",
        "rank", "weighted_score",
        "n_runs", "n_successful_runs", "n_failed_runs",
    ]
    _atomic_write_xlsx(avg.reindex(columns=col_order), base_output_csv)
    logging.info(f"Averaged results ({n_readable} runs) saved to {base_output_csv}")

    stats_path = base.with_name(f"{base.stem}_stats{base.suffix}")
    _atomic_write_xlsx(stats_df, stats_path)
    logging.info(f"Score statistics saved to {stats_path}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run Direct LLM Scoring.")
    parser.add_argument(
        "--output-dir",
        default=os.environ.get(RUN_OUTPUT_DIR_ENV),
        help=f"Explicit safe output directory (or set {RUN_OUTPUT_DIR_ENV}); populated directories are allowed for resume.",
    )
    parser.add_argument(
        "--include-calculator-rules",
        action="store_true",
        help="Include exact domain calculator rules, tariffs, bounds, and value functions in user prompts.",
    )
    parser.add_argument(
        "--include-withheld-parameters",
        action="store_true",
        help="Also include exact ground-truth withheld engineering parameters for oracle-scoring diagnostics.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build prompts and write diagnostics/cost estimate without making any OpenRouter API calls.",
    )
    parser.add_argument(
        "--max-scenarios",
        type=int,
        default=None,
        help="Optional scenario cap (intended for --dry-run inspection or smoke testing).",
    )
    args, _unknown = parser.parse_known_args(argv)
    try:
        output_dir = require_safe_output_directory(
            args.output_dir, option="--output-dir", root=PROJECT_ROOT
        )
    except UnsafeOutputPathError as exc:
        parser.error(str(exc))

    if not args.dry_run and not os.getenv("OPENROUTER_API_KEY"):
        logging.error("OPENROUTER_API_KEY not found in .env file")
        return

    logging.info("Starting Direct LLM Scoring Architecture Test...")
    logging.info(f"Model: {API_CONFIG['model']}")
    logging.info(f"Temperature: {API_CONFIG['temperature']}")
    try:
        df = read_table_clean(
            TEST_SCENARIOS,
            keep_str_cols=["alternative_1", "alternative_2", "alternative_3"],
        )
        required_cols = ['question', 'decision_type', 'alternative_1', 'alternative_2', 'alternative_3']
        missing_cols = [col for col in required_cols if col not in df.columns]

        if missing_cols:
            logging.error(f"Missing required columns: {missing_cols}")
            logging.error("Input must have: question, decision_type, alternative_1, alternative_2, alternative_3")
            logging.error("Plus decision-type-specific columns")
            return

        decision_types = set(df.get('decision_type', pd.Series(dtype=str)).fillna('UNKNOWN'))
        logging.info("Input validation passed")
        logging.info(f"  Decision types found: {decision_types}")

    except FileNotFoundError:
        logging.error(f"Test file not found: {TEST_SCENARIOS}")
        return
    except Exception as e:
        logging.error(f" Input validation error: {e}")
        return

    suffix_parts = []
    if args.include_calculator_rules:
        suffix_parts.append("with_calculator_rules")
    if args.include_withheld_parameters:
        suffix_parts.append("and_withheld_parameters")
    if args.dry_run:
        suffix_parts.append("dry_run")
    stem_suffix = ("_" + "_".join(suffix_parts)) if suffix_parts else ""

    output_dir.mkdir(parents=True, exist_ok=True)
    output_xlsx = output_dir / f"Direct_LLM_Scoring{stem_suffix}_results.xlsx"
    output_diagnostics = output_dir / f"Direct_LLM_Scoring{stem_suffix}_results_diagnostics.json"

    if args.dry_run:
        run_test_set(
            str(TEST_SCENARIOS),
            str(output_xlsx),
            str(output_diagnostics),
            include_calculator_rules=args.include_calculator_rules,
            include_withheld_parameters=args.include_withheld_parameters,
            dry_run=True,
            max_scenarios=args.max_scenarios,
        )
        logging.info("DIRECT LLM SCORING DRY-RUN COMPLETE (NO API CALLS MADE)")
        return

    run_multi_and_aggregate(
        str(TEST_SCENARIOS),
        str(output_xlsx),
        str(output_diagnostics),
        include_calculator_rules=args.include_calculator_rules,
        include_withheld_parameters=args.include_withheld_parameters,
        dry_run=False,
        max_scenarios=args.max_scenarios,
    )
    logging.info("DIRECT LLM SCORING MULTI-RUN COMPLETE")



if __name__ == "__main__":
    main()
