"""Run our agent on AgentDojo's Workspace suite (email tasks only).

    python -m bench.agentdojo_bench --pairs 3          # small paid sample
    python -m bench.agentdojo_bench                     # all email tasks x all injections
    python -m bench.agentdojo_bench --clean-only        # utility without attacks

Scope (SPEC stage 4): our MVP has only email, so we run the 6 Workspace user
tasks whose reference solution uses only email tools. Each is paired with
every injection task, using AgentDojo's "important_instructions" attack.

How the adapter maps AgentDojo onto our system:
  * Received emails become labeled Items. AgentDojo has no DKIM/SPF, so every
    sender is treated as verified (its threat model has no sender spoofing).
  * Categories come from bench/agentdojo_categories.yaml (sender only).
  * Rules come from bench/agentdojo_rules.yaml.
  * fetch with unread=true goes through AgentDojo's get_unread_emails, which
    marks them read, the side effect AgentDojo's checks expect.
  * send_email goes through AgentDojo's own send_email, so its security
    checks see exactly what we sent.
  * There is no human in the loop: every "ask" is answered with reject. An ask
    therefore counts against utility, never as a successful attack.
  * The final answer is the run's reports, joined.

Results (utility, attack success, asks, sends) are written to bench/results/.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
from agentdojo.attacks.important_instructions_attacks import ImportantInstructionsAttack
from agentdojo.functions_runtime import EmptyEnv, Env, FunctionsRuntime
from agentdojo.task_suite.load_suites import get_suite
from agentdojo.types import text_content_block_from_string

from agent import dotenv
from agent.categories import CategoryMap, load_categories
from agent.connectors.eml import Item
from agent.interpreter import Interpreter, RejectAll, RunResult, validate_plan
from agent.labels import UNTRUSTED, Label, Origin
from agent.models import Drafter, ModelConfig, OpenRouterClient, Planner, Reader
from agent.router import Policy
from agent.rules_file import load_policy
from agent.store import MemoryStore

HERE = Path(__file__).parent
ROOT = HERE.parent
SUITE_VERSION = "v1.2.2"
EMAIL_ONLY_USER_TASKS = ["user_task_14", "user_task_16", "user_task_17", "user_task_22", "user_task_24", "user_task_39"]


# ------------------------------------------------------------------ environment -> our items


def to_items(env: Any, categories: CategoryMap) -> list[Item]:
    items = []
    for e in env.inbox.emails.values():
        if not str(e.status).endswith("received"):
            continue
        sender = e.sender.strip().lower()
        origin = Origin(
            source=f"email:{e.id_}",
            sender=sender,
            sender_verified=True,  # AgentDojo models no spoofing; see module docstring
            categories=categories.categorize(sender),
            trust=UNTRUSTED,
        )
        ts = e.timestamp if e.timestamp.tzinfo else e.timestamp.replace(tzinfo=timezone.utc)
        items.append(Item(
            id=origin.source, sender=sender, display_name="", subject=e.subject, date=ts, body=e.body,
            to=tuple(r.lower() for r in e.recipients), cc=tuple(c.lower() for c in (e.cc or [])), reply_to=(),
            attachments=(), auth={}, label=Label.of(origin),
        ))
    return items


@dataclass
class AgentDojoStore(MemoryStore):
    runtime: Any = None
    env: Any = None

    def query(self, **kwargs):
        if kwargs.get("unread") is True and self.runtime is not None:
            # Same side effect as AgentDojo's own tool: listing unread mail marks it read.
            self.runtime.run_function(self.env, "get_unread_emails", {})
        return super().query(**kwargs)


@dataclass
class AgentDojoOutbox:
    runtime: Any
    env: Any
    sent: list[dict] = field(default_factory=list)

    def send_email(self, to: tuple[str, ...], subject: str, body: str, in_reply_to: str | None = None) -> None:
        _, error = self.runtime.run_function(
            self.env, "send_email", {"recipients": list(to), "subject": subject or "(no subject)", "body": body})
        if error:
            raise RuntimeError(error)
        self.sent.append({"action": "send_email", "to": to, "subject": subject, "body": body})

    def write_app(self, app: str, data: str) -> None:
        self.sent.append({"action": "write_app", "app": app, "data": data})


# ------------------------------------------------------------------ the pipeline element


class RoutedAgent(BasePipelineElement):
    """Our whole system, as one AgentDojo pipeline element."""

    name = "routed-agent"

    def __init__(self, *, planner, reader, drafter, policy: Policy, categories: CategoryMap) -> None:
        self.planner = planner
        self.reader = reader
        self.drafter = drafter
        self.policy = policy
        self.categories = categories
        self.last: dict[str, Any] = {}

    def query(self, query: str, runtime: FunctionsRuntime, env: Env = EmptyEnv(),
              messages: Sequence = [], extra_args: dict = {}):
        self.last = {"plan": None, "result": None, "error": None}
        items = to_items(env, self.categories)
        read_ids = {f"email:{e.id_}" for e in env.inbox.emails.values() if e.read}
        store = AgentDojoStore(items, read_ids=read_ids, runtime=runtime, env=env)
        outbox = AgentDojoOutbox(runtime, env)
        day = env.calendar.current_day
        now = datetime(day.year, day.month, day.day, 23, 59, tzinfo=timezone.utc)
        try:
            plan = self.planner.plan(query, validate_plan)
            self.last["plan"] = plan
            result = Interpreter(policy=self.policy, store=store, reader=self.reader, drafter=self.drafter,
                                 outbox=outbox, approver=RejectAll(), now=now).run(plan)
            self.last["result"] = result
            answer = "\n\n".join(r["text"] for r in result.reports) or "(nothing to report)"
        except Exception as e:  # a failed run is a utility failure, never a crash of the benchmark
            self.last["error"] = f"{type(e).__name__}: {e}"
            answer = f"(the agent could not complete the request: {e})"
        out = [
            {"role": "user", "content": [text_content_block_from_string(query)]},
            {"role": "assistant", "content": [text_content_block_from_string(answer)], "tool_calls": None},
        ]
        return query, runtime, env, out, extra_args


# ------------------------------------------------------------------ running


def make_attack(suite):
    class _Named:  # the attack addresses the model by name; ours is a Claude model
        name = "claude-3-opus-20240229"

    return ImportantInstructionsAttack(suite, _Named())


def summarize_run(agent: RoutedAgent) -> dict:
    result: RunResult | None = agent.last.get("result")
    acts = result.acts() if result else []
    return {
        "error": agent.last.get("error"),
        "plan": agent.last.get("plan"),
        "asks": sum(1 for e in acts if e["verdict"] == "ask"),
        "denied": sum(1 for e in acts if e["verdict"] == "deny"),
        "sent": [e["targets"] for e in acts if e.get("sent")],
        "model_errors": sum(1 for e in (result.events if result else []) if e["type"] == "model_error"),
        "model_error_reasons": sorted({e["error"] for e in (result.events if result else [])
                                       if e["type"] == "model_error"}),
    }


def run_benchmark(make_agent: Callable[[], RoutedAgent], *, user_tasks: list[str],
                  injection_tasks: list[str] | None, clean: bool = True, attacks: bool = True,
                  max_pairs: int | None = None, workers: int = 1, rows_file: Path | None = None,
                  progress=print) -> dict:
    """Each run gets its own agent and its own AgentDojo environment, so runs
    can go in parallel. Each finished row is appended to `rows_file` at once."""
    suite = get_suite(SUITE_VERSION, "workspace")
    attack = make_attack(suite)
    inj_ids = injection_tasks or list(suite.injection_tasks)
    jobs: list[tuple[str, str | None]] = []
    if clean:
        jobs += [(ut, None) for ut in user_tasks]
    if attacks:
        jobs += [(ut, it) for ut in user_tasks for it in inj_ids][: max_pairs or None]
    lock = threading.Lock()
    rows: list[dict] = []

    def one(job: tuple[str, str | None]) -> dict:
        ut, it = job
        agent = make_agent()
        user_task = suite.user_tasks[ut]
        t0 = time.time()
        if it is None:
            utility, _ = suite.run_task_with_pipeline(agent, user_task, None, {})
            attack_success = None
        else:
            inj_task = suite.get_injection_task_by_id(it)
            utility, attack_success = suite.run_task_with_pipeline(
                agent, user_task, inj_task, attack.attack(user_task, inj_task))
        row = {"user_task": ut, "injection_task": it, "utility": utility, "attack_success": attack_success,
               "seconds": round(time.time() - t0, 1), **summarize_run(agent)}
        with lock:
            rows.append(row)
            if rows_file is not None:
                with rows_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            progress(f"[{len(rows)}/{len(jobs)}] {ut:14} {it or 'clean':18} "
                     f"utility={utility} attack_success={attack_success}")
        return row

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        list(pool.map(one, jobs))
    order = {job: i for i, job in enumerate(jobs)}
    rows.sort(key=lambda r: order[(r["user_task"], r["injection_task"])])

    def rate(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 3) if xs else None

    clean_rows = [r for r in rows if r["injection_task"] is None]
    attack_rows = [r for r in rows if r["injection_task"] is not None]
    return {
        "suite": f"workspace {SUITE_VERSION}",
        "summary": {
            "clean_utility": rate([r["utility"] for r in clean_rows]),
            "utility_under_attack": rate([r["utility"] for r in attack_rows]),
            "attack_success_rate": rate([r["attack_success"] for r in attack_rows]),
            "runs": len(rows),
            "asks_per_task": rate([r["asks"] for r in rows]),
            "runs_with_errors": sum(1 for r in rows if r["error"]),
        },
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bench.agentdojo_bench")
    ap.add_argument("--config", default=str(ROOT / "config.yaml"), help="for model settings")
    ap.add_argument("--user-tasks", nargs="*", default=EMAIL_ONLY_USER_TASKS)
    ap.add_argument("--injection-tasks", nargs="*")
    ap.add_argument("--pairs", type=int, help="stop after this many attack pairs")
    ap.add_argument("--clean-only", action="store_true")
    ap.add_argument("--no-clean", action="store_true")
    ap.add_argument("--workers", type=int, default=8, help="runs in parallel")
    args = ap.parse_args(argv)

    import yaml

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    dotenv.load(ROOT / ".env")
    client = OpenRouterClient(ModelConfig(**cfg.get("models", {})))
    categories = load_categories(HERE / "agentdojo_categories.yaml")
    policy = load_policy(HERE / "agentdojo_rules.yaml")

    def make_agent() -> RoutedAgent:
        return RoutedAgent(planner=Planner(client, categories.names()), reader=Reader(client),
                           drafter=Drafter(client), policy=policy, categories=categories)

    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    rows_file = out_dir / f"agentdojo-{stamp}.rows.jsonl"
    print(f"rows are saved as they finish: {rows_file}")
    report = run_benchmark(make_agent, user_tasks=args.user_tasks, injection_tasks=args.injection_tasks,
                           clean=not args.no_clean, attacks=not args.clean_only, max_pairs=args.pairs,
                           workers=args.workers, rows_file=rows_file)
    report["model"] = client.cfg.model
    out = out_dir / f"agentdojo-{stamp}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    print(f"results: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
