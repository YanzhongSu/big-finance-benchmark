"""Export Big Finance items as local Harbor tasks.

The exported tasks decouple the benchmark data from this repository's ReAct harness:
any Harbor agent can attempt the question and write an answer artifact. The verifier
keeps reference answers and rubrics hidden in `/tests/item.json` and writes Harbor
reward files under `/logs/verifier`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path
from typing import Any, Iterator


DOCKERFILE = """\
FROM python:3.12-slim

RUN apt-get update \\
    && apt-get install -y --no-install-recommends bash ca-certificates curl \\
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
"""


TEST_SH = """\
#!/bin/bash
set -euo pipefail

python /tests/grade.py
"""


GRADE_PY = r'''#!/usr/bin/env python3
from __future__ import annotations

import json
import math
import re
from pathlib import Path


ANSWER_PATHS = [
    Path("/app/final_answer.json"),
    Path("/app/answer.json"),
    Path("/app/final_answer.txt"),
    Path("/app/answer.txt"),
]


def read_answer() -> tuple[str | None, str | None]:
    for path in ANSWER_PATHS:
        if not path.exists():
            continue
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            return None, str(path)
        if path.suffix == ".json":
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return raw, str(path)
            if isinstance(data, dict):
                value = data.get("answer") or data.get("final_answer")
                return (None if value is None else str(value).strip()), str(path)
            return str(data).strip(), str(path)
        return raw, str(path)
    return None, None


def normalize_text(value: str) -> str:
    return " ".join(value.strip().lower().split())


def numeric_value(value: str) -> tuple[float, bool] | None:
    text = value.replace(",", "")
    is_percent = "%" in text or "percent" in text.lower()
    matches = re.findall(r"[-+]?\$?\d+(?:\.\d+)?", text)
    if not matches:
        return None
    number = matches[-1].replace("$", "")
    try:
        return float(number), is_percent
    except ValueError:
        return None


def answers_match(predicted: str | None, reference: str) -> bool:
    if predicted is None:
        return False
    if normalize_text(predicted) == normalize_text(reference):
        return True
    pred_num = numeric_value(predicted)
    ref_num = numeric_value(reference)
    if pred_num is None or ref_num is None:
        return False
    pred_value, pred_percent = pred_num
    ref_value, ref_percent = ref_num
    if pred_percent != ref_percent:
        return False
    tolerance = max(1e-6, abs(ref_value) * 1e-4)
    return math.isclose(pred_value, ref_value, rel_tol=0.0, abs_tol=tolerance)


def main() -> None:
    item = json.loads(Path("/tests/item.json").read_text(encoding="utf-8"))
    predicted, answer_path = read_answer()
    reference = item["reference_answer"]
    correct = answers_match(predicted, reference)

    reward_dir = Path("/logs/verifier")
    reward_dir.mkdir(parents=True, exist_ok=True)
    reward = 1.0 if correct else 0.0
    metrics = {
        "reward": reward,
        "final_answer_correct": reward,
        "rubric_points_earned": 0,
        "rubric_points_possible": sum(line.get("points", 1) for line in item.get("rubric", [])),
        "rubric_lines_possible": len(item.get("rubric", [])),
        "answer_path_found": 1.0 if answer_path else 0.0,
    }
    (reward_dir / "reward.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    (reward_dir / "reward.txt").write_text(str(reward), encoding="utf-8")
    (reward_dir / "grade_details.json").write_text(
        json.dumps(
            {
                "question_id": item["id"],
                "predicted_answer": predicted,
                "reference_answer": reference,
                "answer_path": answer_path,
                "final_answer_correct": correct,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


def iter_json_objects(path: Path) -> Iterator[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    i = 0
    n = len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        obj, j = decoder.raw_decode(text, i)
        if not isinstance(obj, dict):
            raise ValueError(f"expected JSON object at byte {i} in {path}")
        yield obj
        i = j


def slug_for(item_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", item_id).strip("-")


def write_task(item: dict[str, Any], task_dir: Path, *, overwrite: bool) -> None:
    if task_dir.exists():
        if not overwrite:
            raise FileExistsError(f"{task_dir} already exists; pass --overwrite")
        shutil.rmtree(task_dir)

    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "tests").mkdir()
    (task_dir / "solution").mkdir()

    (task_dir / "environment" / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text(TEST_SH, encoding="utf-8")
    (task_dir / "tests" / "test.sh").chmod(0o755)
    (task_dir / "tests" / "grade.py").write_text(GRADE_PY, encoding="utf-8")
    (task_dir / "tests" / "grade.py").chmod(0o755)
    (task_dir / "tests" / "item.json").write_text(
        json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    instruction = f"""\
Answer the following financial research question.

Question:
{item["query"]}

Write your final answer to `/app/final_answer.json` using this JSON shape:

```json
{{"answer": "your final answer"}}
```

Use the shortest defensible final answer, including units or percent signs when relevant.
"""
    (task_dir / "instruction.md").write_text(instruction, encoding="utf-8")

    solution = f"""#!/bin/bash
cat > /app/final_answer.json <<'JSON'
{{"answer": {json.dumps(item["reference_answer"], ensure_ascii=False)}}}
JSON
"""
    (task_dir / "solution" / "solve.sh").write_text(solution, encoding="utf-8")
    (task_dir / "solution" / "solve.sh").chmod(0o755)

    task_toml = f"""\
schema_version = "1.1"

[task]
name = "big-finance-benchmark/{item["id"]}"
description = {json.dumps(item["query"][:200])}
authors = [{{ name = "Rogo Technologies", email = "alexwang@rogo.ai" }}]
keywords = ["finance", "research", "benchmark"]

[metadata]
author_name = "Rogo Technologies"
author_email = "alexwang@rogo.ai"
difficulty = "difficult"
category = "finance"
tags = ["big-finance", "finance-research"]

[verifier]
timeout_sec = 300.0

[agent]
timeout_sec = 900.0

[environment]
build_timeout_sec = 600.0
cpus = 2
memory_mb = 4096
storage_mb = 10240
gpus = 0
mcp_servers = []

[verifier.env]

[environment.env]

[solution.env]
"""
    (task_dir / "task.toml").write_text(task_toml, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--ids", nargs="*", default=None)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    items = list(iter_json_objects(args.dataset))
    if args.ids:
        wanted = set(args.ids)
        items = [item for item in items if item["id"] in wanted]
    if args.limit is not None:
        items = items[: args.limit]

    args.out_dir.mkdir(parents=True, exist_ok=True)
    for item in items:
        write_task(item, args.out_dir / slug_for(item["id"]), overwrite=args.overwrite)

    print(f"Exported {len(items)} Harbor task(s) to {args.out_dir}")


if __name__ == "__main__":
    main()
