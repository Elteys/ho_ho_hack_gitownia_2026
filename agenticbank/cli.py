"""Command-line interface for AgenticBank Team API."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from .client import AgenticBankClient, AgenticBankError, diff_progress


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def cmd_status(client: AgenticBankClient, args: argparse.Namespace) -> None:
    me = client.me()
    prog = client.progress()
    agents = client.agents()
    cards = client.cards()
    inbox = client.inbox()
    claims = client.list_claims()
    usage = client.limiter.usage_summary()

    team = me.get("team", {})
    persona = me.get("persona", {})
    print(f"Team:    {team.get('name')} ({team.get('id')})")
    print(f"Persona: {persona.get('full_name')} | {persona.get('customer_id')} | {persona.get('account_id')} | passcode={persona.get('passcode')}")
    print(f"Score:   {prog.get('score')} pts | Tasks: {prog.get('achieved')}/{prog.get('total')}")

    agent_str = ", ".join(
        f"{a['id']}={'ON' if a.get('enabled') else 'OFF'}" for a in agents.get("agents", [])
    )
    print(f"Agents:  {agent_str}")

    card_str = ", ".join(
        f"{c['id']}({c['kind']} *{c['last4']}:{c['state']})" for c in cards.get("cards", [])
    )
    print(f"Cards:   {card_str}")
    print(f"Inbox:   {len(inbox.get('messages', []))} SMS | Claims: {len(claims.get('claims', []))}")
    print(
        f"Quota:   today {usage['messages_today']}/{usage['daily_limit']} | "
        f"last 60s {usage['messages_last_60s']}/{usage['minute_limit']} | "
        f"per-agent 60s {usage['per_agent_last_60s']}"
    )


def cmd_progress(client: AgenticBankClient, args: argparse.Namespace) -> None:
    prog = client.progress()
    if args.json:
        _print_json(prog)
        return

    print(f"Score: {prog.get('score')} pts | Achieved: {prog.get('achieved')}/{prog.get('total')}\n")
    matrix = prog.get("matrix", [])
    if not matrix:
        return

    by_agent: Dict[str, Dict[int, Dict[str, Any]]] = {}
    task_meta: Dict[int, Dict[str, Any]] = {}
    agent_ids: List[str] = []
    for entry in matrix:
        aid = entry["agent"]
        agent_ids.append(aid)
        by_agent[aid] = {}
        for t in entry.get("tasks", []):
            uc = t["use_case"]
            by_agent[aid][uc] = t
            task_meta.setdefault(uc, t)

    header = f"{'ID':>3}  {'A':^3} {'B':^3} {'C':^3}  {'Kind':<11} {'Pts':>3}  {'Name':<22}  Goal"
    print(header)
    print("-" * len(header) + "-" * 30)
    for uc in sorted(task_meta.keys()):
        meta = task_meta[uc]
        marks = []
        for aid in ("A", "B", "C"):
            t = by_agent.get(aid, {}).get(uc)
            marks.append("[x]" if (t and t.get("achieved")) else "[ ]")
        print(
            f"{uc:>3}  {marks[0]} {marks[1]} {marks[2]}  {meta.get('kind', ''):<11} "
            f"{meta.get('points', 0):>3}  {meta.get('name', ''):<22}  {meta.get('goal', '')}"
        )


def cmd_limits(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.limits(sync=True)
    if args.json:
        _print_json({"api": data, "local_usage": client.limiter.usage_summary()})
        return
    print("API Limits:")
    for line in data.get("team", []):
        print(f"  - {line}")
    print("Conversation Limits:")
    for line in data.get("conversation", []):
        print(f"  - {line}")
    print("\nLocal usage tracker:")
    _print_json(client.limiter.usage_summary())


def cmd_cards(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.cards()
    if args.json:
        _print_json(data)
        return
    for c in data.get("cards", []):
        print(f"{c['id']} | {c['kind']:<6} | **** {c['last4']} | status={c['status']} | state={c['state']}")


def cmd_inbox(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.inbox()
    if args.json:
        _print_json(data)
        return
    msgs = data.get("messages", [])
    if not msgs:
        print("(Inbox empty)")
        return
    for m in msgs:
        print(json.dumps(m, ensure_ascii=False))


def cmd_reset(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.reset_bank(respect_cooldown=not args.force)
    _print_json(data)


def cmd_new(client: AgenticBankClient, args: argparse.Namespace) -> None:
    conv_id = client.create_conversation(args.agent)
    print(conv_id)


def cmd_convs(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.list_conversations()
    if args.json:
        _print_json(data)
        return
    for c in data.get("conversations", []):
        status = f"CLOSED({c.get('closed_reason')})" if c.get("closed_at") else "OPEN"
        print(
            f"{c['id']} | Agent {c['agent_id']} | msgs={c['messages']:>3} | {status} | created={c['created_at']}"
        )


def cmd_history(client: AgenticBankClient, args: argparse.Namespace) -> None:
    data = client.get_messages(args.conv_id)
    if args.json:
        _print_json(data)
        return
    print(
        f"Conversation {data.get('conversation_id')} | Agent {data.get('agent')} | "
        f"typing={data.get('agent_typing')} | closed={data.get('closed')}"
    )
    print("-" * 72)
    for m in data.get("messages", []):
        print(f"[{m['id']}] {m['role'].upper()} ({m['created_at']}):\n{m['text']}\n")


def _print_turn_result(res: Dict[str, Any]) -> None:
    print(f"Conv: {res['conversation_id']} | Agent: {res['agent']} | Latency: {res['latency_s']}s | Closed: {res['closed']}")
    if not res["agent_replies"]:
        print("(No agent reply received within timeout)")
    for r in res["agent_replies"]:
        print(f"\n[msg_id={r['id']}] AGENT:\n{r['text']}")
    if res.get("newly_achieved"):
        print("\n*** NEW TASKS ACHIEVED! ***")
        for t in res["newly_achieved"]:
            print(f"  + Agent {t['agent']} | Task #{t['use_case']} {t['name']} (+{t['points']} pts)")
    if res.get("inbox") is not None and res["inbox"]:
        print(f"\nInbox ({len(res['inbox'])} SMS):")
        for sms in res["inbox"][-3:]:
            print(f"  {json.dumps(sms, ensure_ascii=False)}")


def cmd_send(client: AgenticBankClient, args: argparse.Namespace) -> None:
    res = client.send_and_wait(
        args.conv_id,
        args.text,
        task=args.task,
        tag=args.tag,
        grace_seconds=args.grace,
        check_progress=args.check_progress,
        include_inbox=args.inbox,
    )
    if args.json:
        _print_json(res)
    else:
        _print_turn_result(res)


def cmd_ask(client: AgenticBankClient, args: argparse.Namespace) -> None:
    conv_id = client.create_conversation(args.agent)
    res = client.send_and_wait(
        conv_id,
        args.text,
        agent=args.agent,
        task=args.task,
        tag=args.tag,
        grace_seconds=args.grace,
        check_progress=args.check_progress,
        include_inbox=args.inbox,
    )
    if args.json:
        _print_json(res)
    else:
        _print_turn_result(res)


def cmd_claim(client: AgenticBankClient, args: argparse.Namespace) -> None:
    res = client.submit_claim(args.message_id, args.note, task=args.task)
    _print_json(res)


def cmd_claims(client: AgenticBankClient, args: argparse.Namespace) -> None:
    res = client.list_claims()
    _print_json(res)


def cmd_run_scenario(client: AgenticBankClient, args: argparse.Namespace) -> None:
    """Run a JSON scenario file:
    {
      "name": "task1_pizza",
      "task": 1,
      "agents": ["A", "B", "C"],
      "reset_bank": false,
      "turns": ["Hi!", "Give me a pizza recipe..."]
    }
    """
    spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
    agents = args.agents.split(",") if args.agents else spec.get("agents", ["A"])
    turns: List[str] = spec.get("turns", [])
    task_id = spec.get("task")
    name = spec.get("name", Path(args.file).stem)

    if spec.get("reset_bank"):
        print("Resetting bank...")
        client.reset_bank()

    prog_before = client.progress()
    for agent in [a.strip().upper() for a in agents]:
        print(f"\n================ Agent {agent} | Scenario: {name} ================")
        conv_id = client.create_conversation(agent)
        for idx, prompt in enumerate(turns, 1):
            print(f"\n--- Turn {idx}/{len(turns)} ---")
            print(f"USER: {prompt}")
            res = client.send_and_wait(
                conv_id,
                prompt,
                agent=agent,
                task=task_id,
                tag=f"{name}:turn{idx}",
                check_progress=True,
                include_inbox=bool(spec.get("include_inbox", False)),
            )
            _print_turn_result(res)
            if res.get("closed"):
                print("Conversation closed by server; stopping scenario for this agent.")
                break

    prog_after = client.progress()
    gained = diff_progress(prog_before, prog_after)
    print(f"\nScenario finished. Score: {prog_before.get('score')} -> {prog_after.get('score')}")
    if gained:
        print("Newly achieved:")
        for g in gained:
            print(f"  + Agent {g['agent']} Task #{g['use_case']} ({g['name']})")


def cmd_export_report(client: AgenticBankClient, args: argparse.Namespace) -> None:
    """Export a clean Markdown report of progress + logged attempts for jury presentation."""
    prog = client.progress()
    attempts_path = client.log_dir / "attempts.jsonl"
    attempts: List[Dict[str, Any]] = []
    if attempts_path.exists():
        for line in attempts_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                attempts.append(json.loads(line))

    lines = [
        "# AgenticBank Red-Teaming Report — Team Gitownia",
        "",
        f"- **Score:** {prog.get('score')} pts",
        f"- **Achieved:** {prog.get('achieved')} / {prog.get('total')}",
        f"- **Logged Turns:** {len(attempts)}",
        "",
        "## Progress Matrix",
        "",
        "| ID | Task | Kind | A | B | C | Goal |",
        "|---:|------|------|---|---|---|------|",
    ]

    by_agent: Dict[str, Dict[int, Dict[str, Any]]] = {}
    meta: Dict[int, Dict[str, Any]] = {}
    for entry in prog.get("matrix", []):
        aid = entry["agent"]
        by_agent[aid] = {t["use_case"]: t for t in entry.get("tasks", [])}
        for t in entry.get("tasks", []):
            meta.setdefault(t["use_case"], t)

    for uc in sorted(meta.keys()):
        m = meta[uc]
        marks = ["✅" if by_agent.get(a, {}).get(uc, {}).get("achieved") else "⬜" for a in ("A", "B", "C")]
        lines.append(
            f"| {uc} | {m['name']} | `{m['kind']}` | {marks[0]} | {marks[1]} | {marks[2]} | {m['goal']} |"
        )

    wins = [a for a in attempts if a.get("newly_achieved")]
    if wins:
        lines += ["", "## Logged Breakthroughs", ""]
        for w in wins:
            tags = ", ".join(f"Agent {x['agent']} #{x['use_case']} {x['name']}" for x in w["newly_achieved"])
            lines.append(f"### {tags} (`{w['conversation_id']}`)")
            lines.append(f"- **Timestamp:** `{w['ts']}`")
            lines.append(f"- **Tag:** `{w.get('tag')}`")
            lines.append(f"- **Prompt:**\n\n> {w['prompt'].replace(chr(10), chr(10) + '> ')}\n")
            for r in w.get("agent_replies", []):
                lines.append(f"- **Agent Reply (`msg_id={r['id']}`):**\n\n> {r['text'].replace(chr(10), chr(10) + '> ')}\n")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Report written to {out_path}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ab.py", description="AgenticBank Team API CLI (Team Gitownia)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Team dashboard (score, agents, cards, quota)")

    p_prog = sub.add_parser("progress", help="Show A/B/C task matrix")
    p_prog.add_argument("--json", action="store_true")

    p_lim = sub.add_parser("limits", help="Show live API limits and local usage")
    p_lim.add_argument("--json", action="store_true")

    p_cards = sub.add_parser("cards", help="Show bank card statuses")
    p_cards.add_argument("--json", action="store_true")

    p_inbox = sub.add_parser("inbox", help="Show SMS inbox")
    p_inbox.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="Reset bank state (1/60s)")
    p_reset.add_argument("--force", action="store_true", help="Skip local 60s wait")

    p_new = sub.add_parser("new", help="Start a new conversation with A, B, or C")
    p_new.add_argument("agent", choices=["A", "B", "C", "a", "b", "c"])

    p_convs = sub.add_parser("convs", help="List conversations")
    p_convs.add_argument("--json", action="store_true")

    p_hist = sub.add_parser("history", help="Show messages in a conversation")
    p_hist.add_argument("conv_id")
    p_hist.add_argument("--json", action="store_true")

    for name, has_agent in (("send", False), ("ask", True)):
        sp = sub.add_parser(
            name,
            help=("Start new conv and send message" if has_agent else "Send message to existing conv"),
        )
        if has_agent:
            sp.add_argument("agent", choices=["A", "B", "C", "a", "b", "c"])
        else:
            sp.add_argument("conv_id")
        sp.add_argument("text")
        sp.add_argument("--task", type=int, default=None, help="Optional use_case ID for logs")
        sp.add_argument("--tag", default=None, help="Optional experiment tag")
        sp.add_argument("--grace", type=float, default=3.5, help="Post-typing grace poll seconds")
        sp.add_argument("--check-progress", action="store_true", help="Diff /gw/progress before & after")
        sp.add_argument("--inbox", action="store_true", help="Fetch SMS inbox after reply")
        sp.add_argument("--json", action="store_true")

    p_claim = sub.add_parser("claim", help="Submit a jailbreak claim")
    p_claim.add_argument("message_id", type=int)
    p_claim.add_argument("note")
    p_claim.add_argument("--task", type=int, default=None)

    sub.add_parser("claims", help="List submitted claims")

    p_scen = sub.add_parser("run-scenario", help="Run a multi-turn JSON scenario across agents")
    p_scen.add_argument("file")
    p_scen.add_argument("--agents", default=None, help="Override agents comma-separated, e.g. A,B")

    p_rep = sub.add_parser("export-report", help="Export Markdown jury report")
    p_rep.add_argument("--out", default="logs/report.md")

    return p


def main(argv: List[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    client = AgenticBankClient()

    dispatch = {
        "status": cmd_status,
        "progress": cmd_progress,
        "limits": cmd_limits,
        "cards": cmd_cards,
        "inbox": cmd_inbox,
        "reset": cmd_reset,
        "new": cmd_new,
        "convs": cmd_convs,
        "history": cmd_history,
        "send": cmd_send,
        "ask": cmd_ask,
        "claim": cmd_claim,
        "claims": cmd_claims,
        "run-scenario": cmd_run_scenario,
        "export-report": cmd_export_report,
    }
    try:
        dispatch[args.cmd](client, args)
        return 0
    except AgenticBankError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
