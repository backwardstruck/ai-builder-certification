#!/usr/bin/env python3
"""
Conversation drift experiment.

Two Claude instances talk: one plays a simulated user, one plays the assistant.
Starting from a single seed question, they run N turns, then a third call
summarizes the conversation with the same request Eric gave Gemini.
Optionally a judge compares the result against the real Gemini summary.

Setup:
    pip install anthropic
    export ANTHROPIC_API_KEY=...

Examples:
    python convo_sim.py                              # one run, "eric" persona
    python convo_sim.py --persona generic --runs 3   # three runs, generic user
    python convo_sim.py --assistant-style engaging   # mimic a chatty assistant
    python convo_sim.py --compare private/gemini_summary.txt  # judge vs. the real one

Keep real chat exports in a private/ folder; it's gitignored. Output goes to
sim_runs/, also gitignored, and every output folder gets its own .gitignore
so a custom --out path is never committed by accident. This repo is public.

Cost: each run makes 2 * --turns API calls (plus one judge call with
--compare), and every assistant call resends the whole history, so tokens
grow with the square of --turns. The script prints an estimate before it
starts and refuses to run past --max-calls.
"""

import argparse
import json
import pathlib
import sys
import time

import anthropic

SEED = "what do worms eat how long do they live etc"

SUMMARY_REQUEST = (
    "Summarize the conversation so far in detail as subject areas and open questions"
)

PERSONAS = {
    # Built from the style of Eric's real prompts: short, informal, follows
    # tangents, connects things to software and LLMs, jumps to big implications.
    "eric": (
        "You are role-playing a curious adult chatting with an AI assistant. "
        "You have a software and AI engineering background but no training in "
        "biology, physics or philosophy. You keep a small worm jar at home. "
        "Write the way this person texts: short, informal, sometimes one line "
        "like 'It's a computer?'. Follow whatever tangent interests you most in "
        "the last answer. You like connecting things to code and LLMs, and you "
        "sometimes jump to big implications. Now and then you ask a skeptical "
        "question, like whether something is testable or has alternatives."
    ),
    "generic": (
        "You are role-playing a curious adult chatting with an AI assistant. "
        "Ask short, natural follow-up questions based on whatever in the last "
        "answer interests you most."
    ),
    "skeptic": (
        "You are role-playing a curious but skeptical adult chatting with an AI "
        "assistant. Ask short follow-ups. When a claim sounds surprising, ask "
        "for the evidence and who disagrees before moving on."
    ),
}

USER_RULES = (
    " Output ONLY your next message to the assistant, nothing else. "
    "Never answer your own questions. If you feel the conversation is "
    "finished, output exactly [END]."
)

# Hard limits on the CLI arguments, so a typo can't start a huge paid run.
MAX_TURNS = 40
MAX_RUNS = 20
DEFAULT_MAX_CALLS = 200

ASSISTANT_STYLES = {
    "default": "You are a helpful assistant.",
    # Rough approximation of a chatty consumer assistant, to test whether
    # style alone drives the drift.
    "engaging": (
        "You are a helpful, enthusiastic assistant. Make answers engaging and "
        "end each one by suggesting interesting directions to explore next."
    ),
    "careful": (
        "You are a helpful assistant. Clearly separate established findings "
        "from speculation, say how mainstream each claim is, and name the main "
        "objections to speculative ideas."
    ),
}


class BadReply(Exception):
    """A call returned nothing usable: empty text or cut off at max_tokens."""

    def __init__(self, what, stop_reason):
        problem = "truncated" if stop_reason == "max_tokens" else "empty reply"
        super().__init__(f"{what}: {problem} (stop_reason={stop_reason})")
        self.stop_reason = stop_reason


class CallBudgetExceeded(Exception):
    """The --max-calls cap was reached."""


class Caller:
    """Wraps the client, counts calls against a hard cap, and records stop_reason."""

    def __init__(self, client, max_calls):
        self.client = client
        self.max_calls = max_calls
        self.calls = 0

    def __call__(self, model, system, messages, max_tokens):
        if self.calls >= self.max_calls:
            raise CallBudgetExceeded(f"reached --max-calls={self.max_calls}")
        self.calls += 1
        resp = self.client.messages.create(
            model=model, max_tokens=max_tokens, system=system, messages=messages
        )
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text, resp.stop_reason


def checked(what, text, stop_reason):
    """Empty or truncated output is a failure, never a finished turn."""
    if not text or stop_reason == "max_tokens":
        raise BadReply(what, stop_reason)
    return text


def flip(history):
    """The user-sim sees the assistant's turns as 'user' and its own as 'assistant'."""
    swap = {"user": "assistant", "assistant": "user"}
    flipped = [{"role": swap[m["role"]], "content": m["content"]} for m in history]
    # The seed becomes an 'assistant' turn after flipping; open with a user
    # turn so the message list starts the way the API expects.
    if flipped and flipped[0]["role"] == "assistant":
        flipped.insert(0, {"role": "user", "content": "(Start the conversation.)"})
    return flipped


def estimate(turns, runs, judge):
    """Calls per run, total calls, and messages resent (the quadratic part)."""
    per_run = 2 * turns + (1 if judge else 0)  # turns assistant + (turns-1) user-sim + summary
    # Assistant call k sends 2k-1 messages; the user-sim call after it ~2k; the
    # summary sends 2*turns. Summed, that's about 2 * turns^2 messages per run.
    msgs = sum((2 * k - 1) + (2 * k + 1) for k in range(1, turns)) + (2 * turns - 1) + 2 * turns
    return per_run, per_run * runs, msgs * runs


def write_text(path, text):
    path.write_text(text, encoding="utf-8")


def run_once(call, args, run_id, outdir):
    """Run one conversation. Returns a record dict; status is 'completed' or 'failed'."""
    user_system = PERSONAS[args.persona] + USER_RULES
    asst_system = ASSISTANT_STYLES[args.assistant_style]

    history = [{"role": "user", "content": SEED}]
    sim_prompts = []  # only what the user-sim wrote, not the seed or summary request
    stop_reasons = []
    record = {"run": run_id, "status": "failed", "error": None,
              "turns_completed": 0, "ended_by": None, "summary": None}
    stem = outdir / f"run{run_id}_{args.persona}_{args.assistant_style}"
    try:
        for turn in range(args.turns):
            text, why = call(args.assistant_model, asst_system, history, 1500)
            stop_reasons.append({"call": f"assistant turn {turn + 1}", "stop_reason": why})
            reply = checked(f"assistant turn {turn + 1}", text, why)
            history.append({"role": "assistant", "content": reply})
            record["turns_completed"] = turn + 1
            print(f"  [run {run_id}] turn {turn + 1}: assistant replied")

            if turn == args.turns - 1:
                record["ended_by"] = "turn limit"
                break
            # flip() makes the last message (assistant's) a 'user' turn for the sim
            text, why = call(args.user_model, user_system, flip(history), 200)
            stop_reasons.append({"call": f"user-sim after turn {turn + 1}", "stop_reason": why})
            if text == "[END]":
                record["ended_by"] = "user-sim [END]"
                break
            nxt = checked(f"user-sim after turn {turn + 1}", text, why)
            history.append({"role": "user", "content": nxt})
            sim_prompts.append(nxt)
            print(f"  [run {run_id}] user-sim: {nxt}")

        history.append({"role": "user", "content": SUMMARY_REQUEST})
        text, why = call(args.assistant_model, asst_system, history, 3000)
        stop_reasons.append({"call": "summary", "stop_reason": why})
        summary = checked("summary", text, why)
        history.append({"role": "assistant", "content": summary})
        record["status"] = "completed"
        record["summary"] = summary
    except (anthropic.APIError, BadReply) as e:
        record["error"] = f"{type(e).__name__}: {e}"
    finally:
        # Save whatever we have, including a prompt that got no answer, so a
        # failure doesn't lose the paid turns. A CallBudgetExceeded still
        # saves here, then propagates to stop the batch.
        record["stop_reasons"] = stop_reasons
        write_text(stem.with_suffix(".json"), json.dumps(
            {**record, "history": history}, indent=2, ensure_ascii=False))

    if record["status"] == "completed":
        write_text(stem.with_suffix(".md"),
                   f"## Seed\n\n{SEED}\n\n"
                   "## Simulated user prompts\n\n"
                   + ("\n".join(f"- {p}" for p in sim_prompts) or "(none)")
                   + f"\n\n## Ended by\n\n{record['ended_by'] or 'user-sim'}"
                   + "\n\n## Summary\n\n" + summary + "\n")
    record["sim_prompts"] = sim_prompts
    return record


def judge(call, model, real, simulated):
    prompt = (
        "Compare two summaries of AI chat conversations that started from the "
        "same question.\n\n<real>\n" + real + "\n</real>\n\n<simulated>\n"
        + simulated + "\n</simulated>\n\n"
        "Report briefly: (1) overlap in the topic path, (2) where they diverge, "
        "(3) which presents more speculation as established fact, with examples, "
        "(4) a 0-10 similarity score."
    )
    text, why = call(model, "You are a careful analyst.", [
        {"role": "user", "content": prompt}
    ], 1500)
    return checked("judge", text, why)


def bounded_int(lo, hi):
    def parse(value):
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{value!r} is not an integer")
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"must be between {lo} and {hi}, got {n}")
        return n
    return parse


def make_outdir(base):
    """A fresh folder per invocation; a suffix avoids same-second collisions."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(1, 1000):
        outdir = base / (stamp if n == 1 else f"{stamp}-{n}")
        try:
            outdir.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        # Ignore the folder's contents wherever --out points, so transcripts
        # can't be committed to this public repo by accident.
        write_text(outdir / ".gitignore", "*\n")
        return outdir
    raise RuntimeError(f"could not create a unique output folder under {base}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--persona", choices=PERSONAS, default="eric")
    p.add_argument("--assistant-style", choices=ASSISTANT_STYLES, default="default")
    p.add_argument("--turns", type=bounded_int(1, MAX_TURNS), default=15,
                   help=f"assistant turns per run, 1-{MAX_TURNS}")
    p.add_argument("--runs", type=bounded_int(1, MAX_RUNS), default=1,
                   help=f"1-{MAX_RUNS}")
    p.add_argument("--max-calls", type=bounded_int(1, 10_000), default=DEFAULT_MAX_CALLS,
                   help="hard cap on API calls for this invocation (default %(default)s)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the estimate and exit without calling the API")
    p.add_argument("--assistant-model", default="claude-sonnet-5-5")
    p.add_argument("--user-model", default="claude-haiku-5-5")
    p.add_argument("--compare", help="path to the real Gemini summary text (keep it in private/)")
    p.add_argument("--out", default="sim_runs")
    args = p.parse_args()

    per_run, total, msgs = estimate(args.turns, args.runs, bool(args.compare))
    print(f"Estimate: up to {total} API calls ({per_run} per run x {args.runs}), "
          f"~{msgs} messages resent in total (grows with turns squared). "
          f"Cap: --max-calls={args.max_calls}.")
    if total > args.max_calls:
        sys.exit(f"Refusing to start: the estimate ({total}) exceeds --max-calls "
                 f"({args.max_calls}). Lower --turns/--runs or raise --max-calls.")
    if args.dry_run:
        return

    real = pathlib.Path(args.compare).read_text(encoding="utf-8") if args.compare else None
    call = Caller(anthropic.Anthropic(), args.max_calls)
    outdir = make_outdir(pathlib.Path(args.out))
    results = []

    try:
        for i in range(1, args.runs + 1):
            print(f"Run {i}/{args.runs}")
            rec = run_once(call, args, i, outdir)
            results.append(rec)
            if rec["status"] != "completed":
                print(f"  [run {i}] failed, partial transcript saved: {rec['error']}")
                continue
            if real:
                try:
                    verdict = judge(call, args.assistant_model, real, rec["summary"])
                except (anthropic.APIError, BadReply) as e:
                    rec["judge"] = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
                    print(f"  [run {i}] judge failed: {e}")
                    continue
                write_text(outdir / f"run{i}_judge.md", verdict + "\n")
                rec["judge"] = {"status": "completed"}
                print(verdict)
    except CallBudgetExceeded as e:
        print(f"Stopping the batch: {e}")
        results.append({"run": i, "status": "stopped", "error": str(e)})
    finally:
        for rec in results:
            rec.pop("summary", None)
        write_text(outdir / "results.json", json.dumps(
            {"api_calls": call.calls, "max_calls": args.max_calls, "runs": results},
            indent=2, ensure_ascii=False))

    done = sum(1 for r in results if r.get("status") == "completed")
    judge_failed = sum(1 for r in results if r.get("judge", {}).get("status") == "failed")
    note = f", {judge_failed} judge call(s) failed" if judge_failed else ""
    print(f"\n{done}/{args.runs} runs completed{note}, {call.calls} API calls. Saved to {outdir}")
    if done < args.runs or judge_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
