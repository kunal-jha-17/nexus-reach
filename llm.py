"""
llm.py -- one small LLM client for the whole app (drafting, enrichment, fit judging).

Providers: groq | openai | gemini, all called over plain HTTPS (no SDKs).

  LLM_PROVIDER            default provider for everything          (default: groq)
  LLM_PROVIDER_DRAFT      override for message drafting
  LLM_PROVIDER_ENRICH     override for contact extraction
  LLM_PROVIDER_FILTER     override for fit judging
  GROQ_API_KEY / GROQ_MODEL        (default model: openai/gpt-oss-20b)
  OPENAI_API_KEY / OPENAI_MODEL    (default model: gpt-4o-mini)
  GEMINI_API_KEY / GEMINI_MODEL    (default model: gemini-3.5-flash-lite)

Model names change often. Gemini retires models without notice: when it answers 404 "no longer
available", the app switches to the model Google names in that answer (or the newest Flash model
the key can use) and remembers it until the server restarts. Setting *_MODEL still overrides.
"""
import json
import re
import time

import requests

import config

DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-20b",
    "openai": "gpt-4o-mini",
    "gemini": "gemini-3.5-flash-lite",
}
KEY_VARS = {"groq": "GROQ_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}


class LLMError(RuntimeError):
    pass


def provider_for(task):
    p = config.env(f"LLM_PROVIDER_{task.upper()}") or config.env("LLM_PROVIDER", "groq")
    return p.strip().lower()


_gemini_swaps = {}          # retired model -> the model used instead (this server run only)


def model_for(provider):
    model = config.env(f"{provider.upper()}_MODEL") or DEFAULT_MODELS.get(provider, "")
    if provider == "gemini":
        model = _gemini_swaps.get(model, model)
    return model


_GEMINI_SKIP = ("preview", "exp", "image", "tts", "live", "embed", "audio", "vision", "aqa", "learnlm", "thinking")


def _gemini_replacement(retired, error_text, key):
    """A model to use instead of one Gemini says is gone: the one its error message recommends, or
    else the newest Flash(-Lite) model this key can call. None if nothing usable is found."""
    for name in re.findall(r"models/([A-Za-z0-9._-]+)", error_text or ""):
        name = name.rstrip(".")
        if name and name != retired:
            return name
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         headers={"x-goog-api-key": key}, params={"pageSize": 200}, timeout=20)
        models = r.json().get("models", []) if r.status_code == 200 else []
    except (requests.RequestException, ValueError):
        return None

    def version(name):
        m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
        return float(m.group(1)) if m else 0.0

    usable = []
    for m in models:
        name = str(m.get("name", "")).split("/")[-1]
        if ("generateContent" not in (m.get("supportedGenerationMethods") or []) or not name.startswith("gemini-")
                or "flash" not in name or name == retired or any(w in name for w in _GEMINI_SKIP)):
            continue
        usable.append((version(name), "lite" in name, name))
    if not usable:
        return None
    usable.sort(key=lambda t: (t[0], t[1]), reverse=True)       # newest first; Lite (cheaper, higher free limits) wins a tie
    return usable[0][2]


def _gemini_gone(resp):
    if resp.status_code != 404:
        return False
    t = (resp.text or "").lower()
    return "no longer available" in t or "not found" in t or "is not supported" in t


def is_configured(task="draft"):
    p = provider_for(task)
    return p in KEY_VARS and bool(config.env(KEY_VARS[p]))


def status():
    """Which tasks can run right now -- shown in Settings."""
    out = {}
    for task in ("draft", "enrich", "filter"):
        p = provider_for(task)
        out[task] = {"provider": p, "model": model_for(p), "ready": is_configured(task)}
    return out


def complete(prompt, task="draft", system=None, max_tokens=700, temperature=0.7, timeout=60):
    """Send one prompt, return the reply text."""
    provider = provider_for(task)
    if provider not in KEY_VARS:
        raise LLMError(f"Unknown LLM provider '{provider}' (use groq, openai or gemini)")
    key = config.env(KEY_VARS[provider])
    if not key:
        raise LLMError(f"{KEY_VARS[provider]} is not set")
    model = model_for(provider)

    last_err, wait_hint = None, 0.0
    for attempt in range(3):
        try:
            if provider == "gemini":
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"maxOutputTokens": max_tokens, "temperature": temperature},
                }
                if system:
                    body["systemInstruction"] = {"parts": [{"text": system}]}
                resp = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": key}, json=body, timeout=timeout,
                )
                if _gemini_gone(resp):
                    swap = _gemini_replacement(model, resp.text, key)
                    if swap:
                        resp = requests.post(
                            f"https://generativelanguage.googleapis.com/v1beta/models/{swap}:generateContent",
                            headers={"x-goog-api-key": key}, json=body, timeout=timeout,
                        )
                        if resp.status_code < 400:
                            _gemini_swaps[model] = swap
                            model = swap
            else:
                url = ("https://api.groq.com/openai/v1/chat/completions" if provider == "groq"
                       else "https://api.openai.com/v1/chat/completions")
                messages = ([{"role": "system", "content": system}] if system else []) + \
                           [{"role": "user", "content": prompt}]
                body = {"model": model, "messages": messages,
                        "max_tokens": max_tokens, "temperature": temperature}
                # gpt-oss models spend part of max_tokens on hidden reasoning; keep it short
                if provider == "groq" and "gpt-oss" in model:
                    body["reasoning_effort"] = config.env("GROQ_REASONING_EFFORT", "low")
                resp = requests.post(url, headers={"Authorization": f"Bearer {key}"},
                                     json=body, timeout=timeout)
            if resp.status_code in (429, 500, 502, 503, 504):
                # A free tier that's rate-limiting says how long to wait; a short pause and one more
                # try is the difference between "judged" and "could not judge" for most of a batch.
                wait_hint = _retry_after(resp)
                raise LLMError(f"{provider} returned {resp.status_code}"
                               + (" (rate limit -- too many requests for this key's plan)" if resp.status_code == 429 else ""))
            if resp.status_code >= 400:
                raise LLMError(f"{provider} error {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            if provider == "gemini":
                parts = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts)
            else:
                text = data["choices"][0]["message"]["content"] or ""
            text = text.strip()
            if not text:
                raise LLMError(f"{provider} returned an empty reply")
            return text
        except (requests.RequestException, KeyError, IndexError, ValueError, LLMError) as e:
            last_err = e
            if isinstance(e, LLMError) and "error 4" in str(e) and "429" not in str(e):
                break  # a 4xx other than rate-limit won't fix itself
            if attempt < 2:                      # no point waiting after the last try
                time.sleep(max(2 * (attempt + 1), min(wait_hint, MAX_RETRY_WAIT)))
            wait_hint = 0.0
    raise LLMError(str(last_err))


MAX_RETRY_WAIT = 20.0      # seconds; longer than this and the lead is left for the next run


def _retry_after(resp):
    """Seconds the provider asked us to wait (Retry-After header), or 0."""
    try:
        return max(0.0, float(resp.headers.get("Retry-After", "") or 0))
    except (TypeError, ValueError):
        return 0.0


def extract_json(text):
    """Pull the first JSON object out of an LLM reply (handles code fences and
    chatter around it). Raises ValueError if none can be parsed."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in reply")
    return json.loads(t[start:end + 1])
