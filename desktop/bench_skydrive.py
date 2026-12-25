import argparse
import json
from datetime import datetime
from pathlib import Path
from statistics import median

import httpx


def summarize(rows):
    groups = {}
    for row in rows:
        key = (row["model"], row["scene"], row["mode"], row["engine"])
        groups.setdefault(key, []).append(row)
    result = []
    for (model, scene, mode, engine), runs in groups.items():
        valid = [r for r in runs if r["ok"] and r.get("field", {}).get("ok") is True
                 and not r["field"]["misses"] and all(step.get("verified") for step in r["steps"])]
        metrics = {}
        if valid:
            for field in ("execution_ms", "llm_ms", "total_ms", "tokens"):
                values = [r.get(field) for r in valid]
                metrics[field] = round(median(values), 1) if None not in values else None
            metrics["calls"] = median(len(r["calls"]) for r in valid)
            metrics["input_ms"] = round(median(sum(step["ms"] for step in r["steps"]) for r in valid), 1)
        result.append(dict(model=model, scene=scene, mode=mode, engine=engine, runs=len(runs),
                           verified=len(valid), medians=metrics))
    return result


def compare(client, cases, output):
    rows = []
    for index, task in enumerate(cases, 1):
        row = client.post("/api/skydrive/run", json=task).raise_for_status().json()
        rows.append(row)
        print(index, row["model"], row["scene"], row["mode"], row["ok"], row.get("error", ""),
              row.get("execution_ms"), row.get("tokens"), flush=True)
        for file, data in [("runs", rows), ("summary", summarize(rows))]:
            (output / (file + ".json")).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if not row["ok"]:
            raise RuntimeError("Замер остановлен. Результаты сохранены")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--repeat", type=int, default=1, choices=range(1, 11))
    parser.add_argument("--models", nargs="+", default=["gpt-6-luna", "gpt-6.2-sol"])
    parser.add_argument("--modes", nargs="+", choices=["single", "batch"], default=["batch", "single"])
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--dexter", action="store_true")
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"
    output = Path("output/desktop") / datetime.now().strftime("skydrive-%Y%m%d-%H%M%S")
    output.mkdir(parents=True)
    print(output, flush=True)
    cases = []
    for i in range(args.repeat):
        for mode in args.modes[::1 if i % 2 == 0 else -1]:
            for model in args.models[::1 if i % 2 == 0 else -1]:
                cases.append(dict(goal="Нажми четыре кнопки в порядке возрастания", mode=mode, model=model,
                                  engine="dexter" if args.dexter else "uia"))
    if args.stream:
        cases.append(dict(goal="Нажми START после перемещения кнопки", scene="stream", model=args.models[0]))
    headers = {"Origin": base, "Sec-Fetch-Site": "same-origin", "X-Tabrin-Panel": "desktop"}
    with httpx.Client(base_url=base, headers=headers, trust_env=False, timeout=100) as client:
        compare(client, cases, output)


if __name__ == "__main__":
    main()
