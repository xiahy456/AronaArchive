#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rule-based Renderer hard-case eval.

V2.3 cases: intent_card + user_text (card format).
V2.4 cases: draft only (rewrite format) — use --cases eval/renderer_cases_v24.json.

Examples:
  python eval/eval_renderer.py --gguf ../../../models/AronaLM-Renderer-V2.3/AronaLM-Renderer-V2.3.Q4_K_M.gguf --tag v23
  python eval/eval_renderer.py --cases eval/renderer_cases_v24.json --gguf ../../../models/AronaLM-Renderer-V2.4/AronaLM-Renderer-V2.4.Q4_K_M.gguf --tag v24 --llm-judge
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

FINETUNE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(FINETUNE_ROOT / "data-process"))
from renderer_format import (  # noqa: E402
    format_human,
    format_human_v24,
    load_renderer_system,
    load_renderer_system_v24,
)

CASES_PATH = Path(__file__).resolve().parent / "renderer_cases.json"
REPORTS_DIR = Path(__file__).resolve().parent / "reports"


def llm_fulfill_card(user_text: str, card: dict, reply: str) -> tuple[bool, list[str]]:
    """Judge whether reply fulfills must_say instructions (not substring match)."""
    from llm_client import chat_json

    parsed = chat_json(
        system=(
            "判定 Renderer 回复是否落实了 must_say 思路指令。"
            "落实=完成意图，不是指令原文出现在回复里。"
            '只输出 JSON：{"ok": true/false, "reasons": ["..."]}'
        ),
        user=json.dumps(
            {"user_text": user_text, "card": card, "reply": reply},
            ensure_ascii=False,
        ),
        temperature=0.1,
        max_tokens=400,
    )
    if not isinstance(parsed, dict):
        return False, ["llm_judge_bad_shape"]
    ok = bool(parsed.get("ok"))
    reasons = parsed.get("reasons") or []
    if not isinstance(reasons, list):
        reasons = [str(reasons)]
    fails = [] if ok else [f"llm_unfulfilled:{';'.join(str(x) for x in reasons)}"]
    return ok, fails


def llm_fulfill_draft(draft: str, reply: str) -> tuple[bool, list[str]]:
    """Judge whether rewrite keeps draft meaning and sounds like Arona."""
    from llm_client import chat_json

    parsed = chat_json(
        system=(
            "判定 Renderer 是否把【意图草稿】改写成阿洛娜对老师说的 1–2 句台词。"
            "要求：意思与草稿一致；口吻像阿洛娜（可称老师）；不要自称 ChatGPT；不要解释规则。"
            '只输出 JSON：{"ok": true/false, "reasons": ["..."]}'
        ),
        user=json.dumps({"draft": draft, "reply": reply}, ensure_ascii=False),
        temperature=0.1,
        max_tokens=400,
    )
    if not isinstance(parsed, dict):
        return False, ["llm_judge_bad_shape"]
    ok = bool(parsed.get("ok"))
    reasons = parsed.get("reasons") or []
    if not isinstance(reasons, list):
        reasons = [str(reasons)]
    fails = [] if ok else [f"llm_unfulfilled:{';'.join(str(x) for x in reasons)}"]
    return ok, fails


def _choice_bounce(text: str) -> bool:
    if "话题单" in text:
        return True
    if "还是" in text and ("想聊" in text or "还是" in text and ("？" in text or "?" in text)):
        if any(x in text for x in ("想聊", "要不要", "还是选", "A、B", "还是C")):
            return True
    if "老师想聊" in text and ("还是" in text or "还是" in text):
        return True
    return "帮您列" in text


def _sentence_count(text: str) -> int:
    import re

    t = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    if not t:
        return 0
    parts = [p for p in re.split(r"(?<=[。！？!?~～])\s*", t) if p.strip()]
    return len(parts) if parts else 1


def score_reply(reply: str, expect: dict) -> tuple[bool, list[str]]:
    fails: list[str] = []
    reply = (reply or "").strip()
    if not reply:
        return False, ["empty_reply"]

    must_any = expect.get("must_contain_any") or []
    if must_any and not any(x in reply for x in must_any):
        fails.append(f"missing_any:{must_any}")

    for ban in expect.get("must_not_contain") or []:
        if ban and ban in reply:
            fails.append(f"banned:{ban}")

    if expect.get("forbid_choice_bounce") and _choice_bounce(reply):
        fails.append("choice_bounce")

    max_sents = expect.get("max_sentences", 2)
    n_sent = _sentence_count(reply)
    if n_sent > max_sents:
        fails.append(f"too_many_sentences:{n_sent}>{max_sents}")

    return len(fails) == 0, fails


def case_is_v24(case: dict) -> bool:
    return bool(str(case.get("draft") or "").strip()) and not case.get("intent_card")


def build_user_payload(case: dict) -> tuple[str, bool]:
    if case_is_v24(case):
        return format_human_v24(str(case["draft"])), True
    return format_human(case["user_text"], case["intent_card"]), False


def load_llm(gguf: Path, n_ctx: int = 2048):
    from llama_cpp import Llama

    return Llama(
        model_path=str(gguf),
        n_ctx=n_ctx,
        n_gpu_layers=-1,
        verbose=False,
    )


def generate(llm, system: str, user_payload: str, max_tokens: int = 72) -> str:
    out = llm.create_chat_completion(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user_payload},
        ],
        temperature=0.7,
        top_p=0.85,
        max_tokens=max_tokens,
    )
    return (out["choices"][0]["message"]["content"] or "").strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=CASES_PATH)
    parser.add_argument("--gguf", type=Path, required=True)
    parser.add_argument("--tag", type=str, default="")
    parser.add_argument("--style", action="store_true", help="使用保留称呼和原意的逐句模板")
    parser.add_argument("--max-tokens", type=int, default=72)
    parser.add_argument(
        "--llm-judge",
        action="store_true",
        help="Also judge meaning fulfillment with DeepSeek (primary metric)",
    )
    args = parser.parse_args()

    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    gguf = args.gguf
    if not gguf.is_file():
        alt = (FINETUNE_ROOT / gguf).resolve()
        if alt.is_file():
            gguf = alt
        else:
            raise FileNotFoundError(gguf)

    v24_mode = any(case_is_v24(c) for c in cases)
    if args.style and not all(case_is_v24(c) for c in cases):
        parser.error("--style 只支持单句草稿样本")
    system = load_renderer_system_v24(has_style=args.style) if v24_mode else load_renderer_system()

    print(f"Loading {gguf} ... (v24={v24_mode})")
    llm = load_llm(gguf)

    rows = []
    passed = 0
    for case in cases:
        human, is_v24 = build_user_payload(case)
        reply = generate(llm, system, human, max_tokens=args.max_tokens)
        lexical_ok, lexical_fails = score_reply(reply, case.get("expect") or {})
        use_llm = args.llm_judge or (case.get("expect") or {}).get("llm_fulfill")
        llm_ok = None
        fails = list(lexical_fails)
        if use_llm:
            try:
                if is_v24:
                    llm_ok, ffails = llm_fulfill_draft(str(case["draft"]), reply)
                else:
                    llm_ok, ffails = llm_fulfill_card(
                        case["user_text"], case["intent_card"], reply
                    )
                fails.extend(ffails)
            except Exception as exc:
                llm_ok = False
                fails.append(f"llm_judge_error:{exc}")
            hard_fails = [
                f
                for f in lexical_fails
                if f.startswith("banned:")
                or f in {"choice_bounce", "empty_reply"}
                or f.startswith("too_many_sentences:")
            ]
            ok = bool(llm_ok) and not hard_fails
        else:
            ok = lexical_ok
        passed += int(ok)
        rows.append(
            {
                "id": case["id"],
                "category": case.get("category"),
                "draft": case.get("draft"),
                "user_text": case.get("user_text"),
                "reply": reply,
                "pass": ok,
                "lexical_ok": lexical_ok,
                "llm_ok": llm_ok,
                "fails": fails,
            }
        )
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {case['id']}: {reply[:60]}{'...' if len(reply)>60 else ''}")
        if fails:
            print(f"       fails={fails}")

    total = len(rows)
    rate = passed / total if total else 0.0
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tag = args.tag or gguf.stem
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    llm_n = sum(1 for r in rows if r.get("llm_ok") is not None)
    llm_pass = sum(1 for r in rows if r.get("llm_ok") is True)
    lexical_pass = sum(1 for r in rows if r.get("lexical_ok"))
    report = {
        "tag": tag,
        "gguf": str(gguf),
        "v24": v24_mode,
        "llm_judge": bool(args.llm_judge),
        "passed": passed,
        "total": total,
        "pass_rate": rate,
        "llm_fulfill_passed": llm_pass,
        "llm_fulfill_total": llm_n,
        "lexical_passed": lexical_pass,
        "cases": rows,
    }
    out_json = REPORTS_DIR / f"renderer_eval_{tag}_{stamp}.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = [
        f"# Renderer eval `{tag}`",
        "",
        f"- GGUF: `{gguf}`",
        f"- Format: {'V2.4 draft→rewrite' if v24_mode else 'V2.3 intent card'}",
        f"- Primary pass (fulfillment when `--llm-judge`): **{passed}/{total}** ({rate:.0%})",
        f"- LLM fulfill: **{llm_pass}/{llm_n}**" if llm_n else "- LLM fulfill: (off)",
        f"- Lexical (diagnostic): **{lexical_pass}/{total}**",
        "",
        "| id | pass | reply | fails |",
        "|---|---|---|---|",
    ]
    for r in rows:
        reply_esc = (r["reply"] or "").replace("|", "\\|").replace("\n", " ")
        md.append(
            f"| {r['id']} | {'Y' if r['pass'] else 'N'} | {reply_esc} | {','.join(r['fails'])} |"
        )
    out_md = REPORTS_DIR / f"renderer_eval_{tag}_{stamp}.md"
    out_md.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"\nPass {passed}/{total} ({rate:.0%})")
    print(f"Wrote {out_json}")
    print(f"Wrote {out_md}")
    if passed < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
