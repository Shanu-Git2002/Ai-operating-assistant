"""
AI explanations of deterministic signals — explanation only.

Data flow is one-way: Signal (+ optional backtest stats) → facts → LLM → text.
The text is stored and shown; nothing in strategy, risk or execution ever
reads it. The explainer cannot change the action, levels or size, and its
output is checked before use:

  * it must state the signal's own action (BUY / SELL / HOLD);
  * it must not contain guarantee language (English or Hindi/Hinglish);
  * every price-like number it mentions must be one of the facts (±0.5%),
    so it cannot invent a target, a stop or a support level.

If the LLM is unavailable or its answer fails a check, a deterministic
template explanation is used instead and the reason is recorded. A fixed
disclaimer is always appended by code, never left to the model.

LLM access goes through JARVIS's existing clients (core/gemini.py, with its
model ladder and timeouts; or core/llm_client.py for a local Ollama /
OpenAI-compatible server), injected as a plain callable so this module
stays importable and testable without either.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable, Optional

from .models import Action, Signal

LLM = Callable[[str, str], str]   # (system, prompt) -> text ("" on failure)

DISCLAIMER = {
    "en": ("This is an automated rule-based signal, not investment advice. Backtested figures are "
           "hypothetical and do not predict future results. Trading involves risk of loss."),
    "hi": ("Yeh ek automated rule-based signal hai, investment advice nahi. Backtest ke aankde "
           "kalpanik (hypothetical) hain aur bhavishya ke nateeje nahi batate. Trading mein nuksaan ka "
           "jokhim hai."),
}

_FORBIDDEN = [r"\bguarantee", r"\bassured\b", r"\bsure[- ]?shot\b", r"\brisk[- ]?free\b",
              r"\bno[- ]risk\b", r"\b100\s?%", r"\bdefinitely\b", r"\bcertainly will\b",
              r"\bcan(?:'|no)t lose\b", r"\bpakka\b", r"\bpakki\b", r"\bguaranteed\b",
              r"\bzaroor (?:munafa|profit|faayda)", r"\bpaisa double\b", r"\bjackpot\b"]
_ACTION_WORDS = {Action.BUY: ("BUY",), Action.SELL: ("SELL",), Action.HOLD: ("HOLD",)}

SYSTEM = """You explain trading signals produced by a fixed, rule-based strategy.
You do NOT decide anything. The action, entry, stop-loss and target are final.
Rules:
- State the action exactly as given (BUY, SELL or HOLD) and explain WHY using only the facts provided.
- Do not suggest a different action, different levels, position size, leverage or timing.
- Use only numbers that appear in the facts. Do not invent support/resistance or targets.
- For HOLD there is no entry, stop-loss or target; do not describe one.
- Rules listed as not met did NOT happen; never describe them as having happened.
- If backtest statistics are present, say they are hypothetical historical results; mention the sample size.
- Never promise or imply profit. No words like guaranteed, sure-shot, risk-free, pakka.
- Keep it under 110 words. Plain text, no markdown headings.
- Language: {language}."""

_LANG_NAMES = {"en": "English", "hi": "Hinglish (Hindi in Latin script, simple, as spoken in India)"}


@dataclass
class Explanation:
    symbol: str
    action: str
    strategy: str
    text: str
    source: str               # "llm" | "template"
    model: Optional[str]
    language: str
    rejected_reason: Optional[str] = None


def facts_for(signal: Signal, backtest: Optional[dict] = None) -> dict:
    f = {"symbol": signal.symbol, "action": signal.action.value, "strategy": signal.strategy,
         "signal_time": signal.ts.isoformat() if signal.ts else None, "entry": signal.entry,
         "stop_loss": signal.stop_loss, "target": signal.target, "risk_reward": signal.risk_reward,
         "rule_reason": signal.reason,
         "indicators": {k: v for k, v in signal.indicators.items() if k != "confidence_basis"},
         "confidence": signal.confidence}
    if signal.action is Action.HOLD:
        # A HOLD has no trade levels; its price is just the last close.
        f["last_close"] = f.pop("entry")
        for k in ("stop_loss", "target", "risk_reward"):
            f.pop(k)
    if signal.confidence is not None:
        f["confidence_basis"] = signal.indicators.get("confidence_basis")
    if backtest:
        keep = ("trades", "win_rate", "win_rate_95ci", "profit_factor", "expectancy_per_trade",
                "max_drawdown_pct", "net_pnl", "sample_warning")
        f["backtest_hypothetical"] = {k: backtest.get(k) for k in keep if k in backtest}
    return f


def _numbers(obj) -> list[float]:
    out = []
    if isinstance(obj, dict):
        for v in obj.values():
            out += _numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out += _numbers(v)
    elif isinstance(obj, bool):
        pass
    elif isinstance(obj, (int, float)):
        out.append(abs(float(obj)))           # text writes a loss as "1153.07", not "-1153.07"
        if 0 < abs(obj) <= 1:
            out.append(float(obj) * 100)        # 0.42 may be written as 42%
    elif isinstance(obj, str):
        out += [float(x) for x in re.findall(r"\d+(?:\.\d+)?", obj)]   # already unsigned
    return out


def validate(text: str, signal: Signal, facts: dict) -> Optional[str]:
    """Return None if acceptable, else why not."""
    if not text or len(text) < 20:
        return "empty or too short"
    low = text.lower()
    for pat in _FORBIDDEN:
        if re.search(pat, low):
            return f"forbidden claim matched {pat!r}"
    if not any(w in text.upper() for w in _ACTION_WORDS[signal.action]):
        return f"does not state the action {signal.action.value}"
    others = [a for a in Action if a is not signal.action]
    for a in others:
        # Another action word is allowed only when negated nearby ("no BUY", "not a SELL").
        for m in re.finditer(rf"\b{a.value}\b", text.upper()):
            before = text.upper()[max(0, m.start() - 12):m.start()]
            if not re.search(r"\b(NO|NOT|NAHI|NAHIN|NA|NON)\b", before):
                return f"mentions a different action ({a.value})"
    known = _numbers(facts)
    for raw in re.findall(r"(?<![\w.])\d+(?:\.\d+)?", text):
        x = float(raw)
        if x < 30:
            continue                            # periods, counts, small percentages
        if not any(abs(x - k) <= max(0.005 * abs(k), 0.01) for k in known):
            return f"number {raw} is not in the facts"
    return None


def template(signal: Signal, facts: dict, language: str = "en") -> str:
    a = signal.action.value
    ind = facts.get("indicators", {})
    bt = facts.get("backtest_hypothetical")
    if language == "hi":
        if signal.action is Action.HOLD:
            s = f"{signal.symbol}: abhi HOLD (last close {signal.entry}). Strategy ki saari shartein poori nahi hui — {signal.reason}."
        else:
            s = (f"{signal.symbol}: {a} signal ({signal.strategy}). Entry {signal.entry}, stop-loss "
                 f"{signal.stop_loss}, target {signal.target} (risk-reward {signal.risk_reward}). "
                 f"Kaaran: {signal.reason}.")
        if bt and bt.get("trades"):
            s += (f" Backtest (kalpanik): {bt['trades']} trades, win rate "
                  f"{round((bt.get('win_rate') or 0) * 100, 1)}%.")
    else:
        if signal.action is Action.HOLD:
            s = f"{signal.symbol}: HOLD (last close {signal.entry}). Not every rule of the strategy is met — {signal.reason}."
        else:
            s = (f"{signal.symbol}: {a} signal from {signal.strategy}. Entry {signal.entry}, stop-loss "
                 f"{signal.stop_loss}, target {signal.target} (risk-reward {signal.risk_reward}). "
                 f"Why: {signal.reason}.")
        if ind.get("rsi") is not None:
            s += f" RSI {ind['rsi']}."
        if bt and bt.get("trades"):
            s += (f" Hypothetical backtest: {bt['trades']} trades, win rate "
                  f"{round((bt.get('win_rate') or 0) * 100, 1)}%, profit factor {bt.get('profit_factor')}.")
    return s


class SignalExplainer:
    def __init__(self, llm: Optional[LLM] = None, model_name: Optional[str] = None,
                 language: str = "en"):
        self.llm = llm
        self.model_name = model_name
        self.language = language if language in DISCLAIMER else "en"

    def explain(self, signal: Signal, backtest: Optional[dict] = None,
                language: Optional[str] = None) -> Explanation:
        lang = language if language in DISCLAIMER else self.language
        facts = facts_for(signal, backtest)
        body, source, rejected = None, "template", None
        if self.llm is not None:
            prompt = ("Explain this signal to the trader.\nFACTS (JSON, authoritative):\n"
                      + json.dumps(facts, ensure_ascii=False, default=str))
            try:
                out = (self.llm(SYSTEM.format(language=_LANG_NAMES[lang]), prompt) or "").strip()
            except Exception as e:
                out, rejected = "", f"llm error: {type(e).__name__}"
            if out:
                why = validate(out, signal, facts)
                if why is None:
                    body, source = out, "llm"
                else:
                    rejected = why
            elif rejected is None:
                rejected = "llm returned nothing"
        if body is None:
            body = template(signal, facts, lang)
        return Explanation(signal.symbol, signal.action.value, signal.strategy,
                           f"{body}\n\n{DISCLAIMER[lang]}", source,
                           self.model_name if source == "llm" else None, lang, rejected)


# ── adapters onto JARVIS's existing LLM clients ──────────────────────────
def jarvis_gemini(tier: str = "fast", key: str = "", timeout_ms: int = 20_000) -> LLM:
    """core/gemini.py: the assistant's own Gemini ladder (Live → REST models)."""
    def _call(system: str, prompt: str) -> str:
        from core import gemini   # lazy: keeps trading_assistant importable alone
        t = gemini.FAST if tier == "fast" else gemini.SMART
        return gemini.text(f"{system}\n\n{prompt}", tier=t, key=key, timeout_ms=timeout_ms, default="")
    return _call


def jarvis_local_llm() -> LLM:
    """core/llm_client.py: Ollama or an OpenAI-compatible local server."""
    def _call(system: str, prompt: str) -> str:
        from core import llm_client
        return llm_client.call_llm_text(prompt, system=system, timeout=60)
    return _call
