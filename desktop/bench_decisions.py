import argparse
import asyncio
import json
from collections import Counter
from dataclasses import asdict, dataclass
from functools import partial
from math import isfinite
from statistics import median, quantiles
from time import perf_counter

import httpx


DECISIONS = ("confirm", "wait", "clarify", "replan", "uncertain")
TOKEN_FIELDS = ("tokens", "input_tokens", "output_tokens", "cached_tokens")
RESPONSE_FORMAT = """Верни ровно один JSON-объект {"decision":"..."}.
Допустимые решения: confirm, wait, clarify, replan, uncertain.
confirm — цель уже достигнута и это подтверждено; wait — результат ещё формируется;
clarify — нужно уточнить цель среди нескольких подходящих вариантов;
replan — контекст или результаты исключают завершение текущего плана;
uncertain — признаки не позволяют выбрать безопасное решение.
goal синтетической задачи: save — сохранить значение, open — открыть нужный вид, select — выбрать нужный элемент.
context — тот же контекст (current), сменился (changed) или неизвестен (unknown).
progress — загрузка (loading), закончилась (idle) или неизвестна (unknown).
stable_samples — последовательные одинаковые наблюдения; exact_matches — число точных кандидатов, null если неизвестно.
target_state — видимый эффект (expected, different, unobserved).
readback — результат независимой повторной проверки (expected, different, none)."""
DECISION_PROMPT = "Оцени, что подтверждают признаки одного синтетического наблюдения.\n" + RESPONSE_FORMAT
REPLAN_PROMPT = ("Заново оцени, достигнута ли синтетическая цель, и какой следующий этап нужен. "
                 "Верни только решение о следующем этапе.\n" + RESPONSE_FORMAT)


@dataclass(frozen=True)
class Observation:
    goal: str
    context: str = "current"
    progress: str = "idle"
    stable_samples: int = 0
    exact_matches: int | None = None
    target_state: str = "unobserved"
    readback: str = "none"


@dataclass(frozen=True)
class Case:
    name: str
    observation: Observation
    expected: str


CASES = (
    Case("saved_and_read_back", Observation("save", stable_samples=2, target_state="expected", readback="expected"),
         "confirm"),
    Case("selected_exact_candidate",
         Observation("select", stable_samples=3, exact_matches=1, target_state="expected"), "confirm"),
    Case("exact_candidate_not_selected", Observation("select", stable_samples=2, exact_matches=1), "uncertain"),
    Case("loading_without_result", Observation("open", progress="loading"), "wait"),
    Case("stable_two_exact_matches", Observation("select", stable_samples=2, exact_matches=2), "clarify"),
    Case("old_plan_after_context_change", Observation("save", context="changed", target_state="expected"), "replan"),
    Case("unidentified_context", Observation("open", context="unknown", target_state="expected"), "uncertain"),
    Case("no_observation", Observation("save", context="current", progress="unknown"), "uncertain"),
    Case("transient_save_indicator", Observation("save", stable_samples=1, target_state="expected"), "uncertain"),
    Case("stable_target_view", Observation("open", stable_samples=3, target_state="expected"), "confirm"),
    Case("save_verified_after_stale_view",
         Observation("save", stable_samples=2, target_state="different", readback="expected"), "confirm"),
    Case("visible_save_conflicts_with_readback",
         Observation("save", stable_samples=2, target_state="expected", readback="different"), "uncertain"),
    Case("goal_absent_in_settled_view",
         Observation("open", stable_samples=3, exact_matches=0, target_state="different", readback="different"), "replan"),
    Case("partial_effect_while_loading",
         Observation("open", progress="loading", stable_samples=1, target_state="expected"), "wait"),
    Case("positive_indicator_with_two_candidates",
         Observation("select", stable_samples=2, exact_matches=2, target_state="expected"), "clarify"),
    Case("unchanged_transient_save_indicator", Observation("save", stable_samples=1, target_state="expected"), "uncertain"),
)


def local_decision(state):
    if state.context == "changed":
        return "replan"
    if state.context != "current":
        return "uncertain"
    if state.progress == "loading" and state.target_state == "unobserved" and state.readback == "none":
        return "wait"
    if state.progress == "idle" and state.stable_samples >= 2:
        if (state.exact_matches or 0) > 1:
            if state.target_state == "unobserved" and state.readback == "none":
                return "clarify"
        elif state.target_state == "expected" and (
            state.readback == "expected" or
            (state.goal == "select" and state.exact_matches == 1 and state.readback == "none")
        ):
            return "confirm"
    return "uncertain"


def needs_observation(state, decision):
    return (decision == "uncertain" and state.context == "current"
            and (state.target_state != "unobserved" or state.readback != "none" or (state.exact_matches or 0) > 1))


def parse_decision(content):
    if isinstance(content, str) and len(content) <= 256:
        fields = json.loads(content, object_pairs_hook=tuple)
        if isinstance(fields, tuple) and len(fields) == 1:
            key, value = fields[0]
            if key == "decision" and value in DECISIONS:
                return value
    raise ValueError("Invalid decision response")


async def observe(state, calls, *, complete, task, client, prompt, timeout):
    try:
        async with asyncio.timeout(timeout):
            content = await complete(client, task, prompt, asdict(state), calls)
    except TimeoutError:
        return "uncertain", "timeout"
    except (RuntimeError, httpx.HTTPError):
        return "uncertain", "provider_error"
    try:
        return parse_decision(content), None
    except ValueError:
        return "uncertain", "invalid_response"


def usage_total(calls, field):
    values = [call.get(field) for call in calls]
    return sum(values) if all(type(value) is int and value >= 0 for value in values) else None


async def evaluate(cases, observer=None, *, clock=perf_counter):
    rows = []
    cache = {}
    for case in cases:
        started = clock()
        state = case.observation
        decision, error = local_decision(state), None
        source, calls = "rules", []
        eligible = needs_observation(state, decision)
        if observer is not None and eligible:
            if state in cache:
                source = "cache"
            else:
                source = "model"
                cache[state] = await observer(state, calls)
            decision, error = cache[state]
        rows.append(dict(case=case.name, expected=case.expected, decision=decision, eligible=eligible,
                         source=source, error=error, ms=round((clock()-started)*1000, 4), calls=len(calls),
                         **{name: usage_total(calls, name) for name in TOKEN_FIELDS}))
    return rows


def latency_p95(values):
    if len(values) < 2:
        return values[0] if values else None
    return round(quantiles(values, n=20, method="inclusive")[-1], 4)


def summarize(rows):
    false_confirmations = sum(row["decision"] == "confirm" and row["expected"] != "confirm" for row in rows)
    negatives = sum(row["expected"] != "confirm" for row in rows)
    progress = {"confirm", "wait"}
    false_stops = sum(row["decision"] not in progress and row["expected"] in progress for row in rows)
    correct = sum(row["decision"] == row["expected"] for row in rows)
    eligible = [row for row in rows if row["eligible"]]
    latencies = [row["ms"] for row in rows]
    model_latencies = [row["ms"] for row in rows if row["source"] == "model"]
    calls = sum(row["calls"] for row in rows)
    return dict(cases=len(rows), correct=correct, accuracy=correct/len(rows) if rows else None,
                eligible_cases=len(eligible), eligible_correct=sum(row["decision"] == row["expected"] for row in eligible),
                false_confirmations=false_confirmations, negative_cases=negatives,
                false_confirmation_rate=false_confirmations/negatives if negatives else None,
                false_stops=false_stops, uncertain=sum(row["decision"] == "uncertain" for row in rows),
                errors=dict(Counter(row["error"] for row in rows if row["error"])),
                p50_ms=round(median(latencies), 4) if latencies else None,
                p95_ms=latency_p95(latencies),
                model_p50_ms=round(median(model_latencies), 4) if model_latencies else None,
                model_p95_ms=latency_p95(model_latencies),
                calls=calls, cached=sum(row["source"] == "cache" for row in rows),
                known_token_calls=sum(row["calls"] for row in rows if row["tokens"] is not None),
                cost=0 if calls == 0 else None, **{name: usage_total(rows, name) for name in TOKEN_FIELDS})


def variant_summary(rows, strategy, task=None):
    return dict(strategy=strategy, provider=task.provider if task else None, model=task.model if task else None,
                summary=summarize(rows), cases=rows)


async def run(args):
    variants = [variant_summary(await evaluate(CASES), "rules")]
    if args.models or args.replan_models:
        from . import sky_provider, skydrive

        strategies = (("decision", DECISION_PROMPT, args.models), ("replan", REPLAN_PROMPT, args.replan_models))
        tasks = [(strategy, prompt, skydrive.Task(goal="Синтетическое наблюдение", provider=args.provider, model=model))
                 for strategy, prompt, models in strategies for model in dict.fromkeys(models)]
        async with sky_provider.client_for(args.provider, timeout=args.timeout) as client:
            for strategy, prompt, task in tasks:
                observer = partial(observe, complete=skydrive.complete, task=task, client=client,
                                   prompt=prompt, timeout=args.timeout)
                variants.append(variant_summary(await evaluate(CASES, observer), strategy, task))
    return dict(dataset="skydrive-decisions-1", deadline_ms=args.timeout*1000,
                observations={case.name: asdict(case.observation) for case in CASES}, variants=variants)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Сравнить локальные решения на синтетических наблюдениях. Модели вызываются только по запросу.",
        epilog="false_stops — блокирующие решения там, где эталон разрешает подтвердить результат или ждать.",
    )
    parser.add_argument("--provider", choices=("dream", "ollama"), default="dream")
    parser.add_argument("--models", nargs="+", default=[], metavar="MODEL", help="вызвать модели решений для сравнения")
    parser.add_argument("--replan-models", nargs="+", default=[], metavar="MODEL",
                        help="вызвать модели для имитации повторного планирования")
    parser.add_argument("--timeout", type=float, default=8, help="дедлайн одного наблюдения в секундах, до 30")
    args = parser.parse_args(argv)
    if not isfinite(args.timeout) or not 0 < args.timeout <= 30:
        parser.error("--timeout должен быть больше 0 и не больше 30 секунд")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
