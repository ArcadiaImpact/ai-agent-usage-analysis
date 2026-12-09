"""One judge call as one request to a model API, with Python's standard library only: Claude's Messages API, or
OpenAI's Responses API when the key is an OpenAI key (2026-11-27; "The OpenAI path" below).

Until 2026-11-27 every judge call started a `claude -p` program (170 to 190 MB each, one API request, then exit). A call
is now an HTTP request from a thread: no program to start, nothing to install, and no dependence on the Claude Code
version on the machine.

  answer, usage = judge_api.call(system, schema, prompt, model, effort, timeout, key)

The request: the system prompt as a cached block (the questions on one task share it), the question as the user
message, the answer returned through a StructuredOutput tool that takes the judge's JSON schema (see answer_mode),
effort from study_config.json. No sampling settings and no thinking setting: the judge models think adaptively by
default and effort is the only control.

Errors:
  Busy things (429, 529, 5xx, a dropped connection) are waited out and tried again inside the call.
  Limit      the account cannot pay or is over its spend cap, or stayed rate-limited through every wait: the run stops.
  BadKey     the key was not accepted: the run stops.
  ApiError   anything else (a refused request, a declined or cut-off answer, a timeout): an ordinary failed call.

The key goes in the x-api-key header and nowhere else. The address can be changed for tests, to this machine only.

The OpenAI path. The key says which company's API is called (provider_of): a key that starts with sk-ant- is
Anthropic's, any other key that starts with sk- is OpenAI's. A key is only ever sent to the company that issued it.
The same judge prompt, schema and effort go out in OpenAI's own request shape (request_body_openai), the answer is read
from OpenAI's reply (_answer_openai) and comes back as the same dictionary, and the token counts are renamed to the
names used for Claude (_usage_openai), so the code that prices and records a call is the same for both. The key goes in
the Authorization header and nowhere else. Field names and error codes are from OpenAI's API reference and its guides
on structured outputs, prompt caching, error codes and spend limits, read 2026-11-27.

The OpenRouter path (2026-12-01). A key that starts with sk-or- is OpenRouter's (checked before the generic sk-, so an
OpenRouter key is never sent to OpenAI). OpenRouter is called on its Anthropic-compatible Messages endpoint with the
same Claude request body, the same Claude models under OpenRouter's names (openrouter_id: claude-opus-5-5 ->
anthropic/claude-opus-5.5) and the same way of reading the answer, plus a `provider` block (judge.openrouter_provider
in study_config.json) that sends the request to Anthropic only, with no fallback to another company and no provider
that keeps or trains on the text. The key goes in the Authorization header and nowhere else; no anthropic-version.
The reply's usage carries the token counts under Claude's names, and `cost`: what OpenRouter charged, in USD credits,
which is used as the call's cost. Field names are from OpenRouter's API reference (Messages, errors, provider routing,
prompt caching, usage accounting), read 2026-12-01; no real request has been made yet.
"""
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

API_URL = "https://api.anthropic.com/v1/messages"
OPENAI_URL = "https://api.openai.com/v1/responses"
OPENROUTER_URL = "https://openrouter.ai/api/v1/messages"
URLS = {"anthropic": API_URL, "openai": OPENAI_URL, "openrouter": OPENROUTER_URL}
# Sent with every OpenRouter request unless judge.openrouter_provider in study_config.json says otherwise: Anthropic
# only, no fallback to another provider, no provider that collects data. Not zero data retention: OpenRouter has no
# such endpoint at Anthropic itself, so asking for it fails every call (404 "No endpoints found matching your data policy").
OPENROUTER_PROVIDER = {"only": ["anthropic"], "allow_fallbacks": False, "data_collection": "deny"}
API_VERSION = "2026-10-21"
MAX_TOKENS = 16000                 # the answers are short; thinking counts toward this too
OPENAI_MAX_TOKENS = 32000          # reasoning counts toward this too; OpenAI's reasoning guide says to leave at least 25,000
WAITS = (2, 5, 15, 30, 60, 60)     # seconds before each new try of a busy request, when the API names no wait
LONGEST_WAIT = 120


class ApiError(RuntimeError):
    """This call failed; another call may work. usage: the token counts, when the API answered and was paid."""
    usage = None


class Refusal(ApiError):
    """The model declined to answer on content grounds (stop reason "refusal"). The same input is declined again, so the
    pipeline stops asking after a second try and records the item as not judged (pipeline.REFUSAL_ATTEMPTS)."""


class Limit(RuntimeError):
    """The account is out of credit, over its spend cap, or rate-limited for longer than the waits."""


class BadKey(RuntimeError):
    """The API did not accept the key."""


NAMES = {"anthropic": "an Anthropic", "openai": "an OpenAI", "openrouter": "an OpenRouter"}


def provider_of(key):
    """'anthropic', 'openai' or 'openrouter': the company whose API this key is for, read from how the key starts
    (sk-or- before the generic sk-). CCUSAGE_JUDGE_PROVIDER names it for a key that starts no known way; it cannot
    send a key to another company."""
    key = key or ""
    named = ("anthropic" if key.startswith("sk-ant-") else "openrouter" if key.startswith("sk-or-")
             else "openai" if key.startswith("sk-") else None)
    forced = os.environ.get("CCUSAGE_JUDGE_PROVIDER")
    if forced and forced not in URLS:
        raise ApiError(f"CCUSAGE_JUDGE_PROVIDER must be one of: {', '.join(URLS)}")
    if forced and named and named != forced:
        raise BadKey(f"the key is {NAMES[named]} key but CCUSAGE_JUDGE_PROVIDER says {forced}: a key is only sent to the company that issued it")
    return forced or named or "anthropic"


def provider_of_model(model):
    """'anthropic', 'openai' or 'openrouter' from a model name, or None when the name says none of them. OpenRouter's
    names are vendor/model (anthropic/claude-opus-5.5): answers given through OpenRouter are kept apart from answers
    given by the same model called directly, as answers from two companies' APIs are."""
    m = (model or "").lower()
    if "/" in m and not m.startswith("arn:"):
        return "openrouter"
    return "anthropic" if "claude" in m else "openai" if m.startswith("gpt-") else None


def openrouter_id(model):
    """OpenRouter's name for a Claude model: claude-sonnet-5-5 -> anthropic/claude-sonnet-5.5. A name that already
    has a vendor/ is returned as it is."""
    if "/" in model:
        return model
    return "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", model)


def openrouter_provider():
    """The provider block sent to OpenRouter: judge.openrouter_provider from study_config.json, else OPENROUTER_PROVIDER."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "study_config.json")) as fh:
            return json.load(fh)["judge"].get("openrouter_provider") or OPENROUTER_PROVIDER
    except (OSError, ValueError, KeyError):
        return OPENROUTER_PROVIDER


def api_url(provider="anthropic"):
    """The API address. CCUSAGE_API_URL changes it for tests, and only to this machine: any other address
    is refused, so a stray setting cannot send the key somewhere else."""
    url = os.environ.get("CCUSAGE_API_URL")
    if not url:
        return URLS[provider]
    host = urllib.parse.urlparse(url).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ApiError("CCUSAGE_API_URL may only point at this machine (127.0.0.1 or localhost); it is for tests")
    return url


# How the answer is asked for. "tool": as `claude -p` asked until 2026-11-27 (captured from its request that day): one
# line saying what the model is, then the judge's system prompt, and a StructuredOutput tool whose input is the answer.
# "format": the API's own JSON output (output_config.format), nothing added. On 10 tasks judged both ways "format"
# moved more answers than a second `claude -p` run did. CCUSAGE_JUDGE_ANSWER picks one.
AGENT_LINE = "You are a Claude agent, built on Anthropic's Claude Agent SDK."
TOOL_NAME = "StructuredOutput"
CACHED = {"type": "ephemeral"}


def answer_mode():
    return "format" if os.environ.get("CCUSAGE_JUDGE_ANSWER") == "format" else "tool"


def request_body(system, schema, prompt, model, effort):
    if answer_mode() == "format":
        return {"model": model, "max_tokens": MAX_TOKENS,
                "system": [{"type": "text", "text": system, "cache_control": CACHED}],
                "messages": [{"role": "user", "content": prompt}],
                "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}}}
    return {"model": model, "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": AGENT_LINE, "cache_control": CACHED}, {"type": "text", "text": system, "cache_control": CACHED}],
            "tools": [{"name": TOOL_NAME, "description": "return the final response as structured JSON", "input_schema": schema}],
            "messages": [{"role": "user", "content": [{"type": "text", "text": prompt, "cache_control": CACHED}]}],
            "output_config": {"effort": effort}}


def request_body_openai(system, schema, prompt, model, effort):
    """The same judge call for OpenAI's Responses API. The judge's system prompt is a developer message at the start
    of the input, not the top-level `instructions`: the newest models put `instructions` after the input, where it is
    never read from the prompt cache, and the questions on one task share that text. The answer is asked for as
    Structured Outputs with the judge's schema (strict: every schema in the kit lists all its fields as required and
    allows no others, as strict mode demands). store false: OpenAI does not keep the request and the answer as a stored
    response. No sampling settings, as for Claude; prompt caching is automatic."""
    text = lambda role, s: {"role": role, "content": [{"type": "input_text", "text": s}]}   # noqa: E731
    return {"model": model, "max_output_tokens": OPENAI_MAX_TOKENS, "store": False,
            "input": [text("developer", system), text("user", prompt)],
            "reasoning": {"effort": effort},
            "text": {"format": {"type": "json_schema", "name": "judge_answer", "schema": schema, "strict": True}}}


def request_body_openrouter(system, schema, prompt, model, effort):
    """The Claude request body for OpenRouter's Messages endpoint, with the provider block that keeps it on Anthropic."""
    return dict(request_body(system, schema, prompt, model, effort), provider=openrouter_provider())


def _error(status, raw):
    """(type, message, code) from an error response body (Claude: error.details.error_code; OpenAI: error.code;
    OpenRouter: error.error_type, its own name for the error, kept where Claude's error.type is too coarse)."""
    try:
        e = json.loads(raw).get("error") or {}
    except (ValueError, AttributeError):
        return None, raw[:300], None
    return (e.get("error_type") or e.get("type"), str(e.get("message") or "")[:300],
            e.get("code") or (e.get("details") or {}).get("error_code"))


# OpenAI: the account cannot pay or is over a cap. They come as 429 like a rate limit, and waiting does not help.
OPENAI_NO_MONEY = {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached", "organization_spend_limit_exceeded",
                   "project_spend_limit_exceeded", "organization_usage_limit_exceeded"}


def _cannot_pay(provider, status, kind, msg, code, after=None):
    if status == 402:   # OpenRouter: a 402 with Retry-After is its in-flight budget, which frees up; waited out
        return not (provider == "openrouter" and after)
    if provider == "openai":
        return kind in OPENAI_NO_MONEY or code in OPENAI_NO_MONEY
    return code == "enforced_spend_limit_reached" or "credit balance is too low" in msg.lower()


def _answer(d):
    stop = d.get("stop_reason")
    if stop == "refusal":
        raise Refusal(f"the model declined to answer ({(d.get('stop_details') or {}).get('category') or 'no category'})")
    if stop == "max_tokens":
        raise ApiError("the answer was cut off at the token limit")
    for b in d.get("content") or []:
        if b.get("type") == "tool_use" and b.get("name") == TOOL_NAME:
            if not isinstance(b.get("input"), dict) or not b["input"]:
                raise ApiError(f"the answer was empty ({stop})")
            return b["input"]
    text = "".join(b.get("text") or "" for b in d.get("content") or [] if b.get("type") == "text")
    if answer_mode() == "tool":
        raise ApiError(f"the model answered in text, not through the answer tool ({stop}): {text[:200]}")
    try:
        out = json.loads(text)
    except ValueError:
        raise ApiError(f"the answer was not JSON ({stop}): {text[:200]}") from None
    if not isinstance(out, dict) or not out:
        raise ApiError(f"the answer was empty ({stop})")
    return out


def _answer_openai(d):
    """The answer from a Responses API reply: the text of its message, which Structured Outputs holds to the schema."""
    status, why = d.get("status"), (d.get("incomplete_details") or {}).get("reason")
    if status == "incomplete" and why == "max_output_tokens":
        raise ApiError("the answer was cut off at the token limit")
    if status != "completed":
        e = d.get("error") or {}
        raise ApiError(f"the model did not finish its answer ({status}: {why or e.get('code') or 'no reason given'}) {str(e.get('message') or '')[:200]}".rstrip())
    parts = [p for item in d.get("output") or [] if item.get("type") == "message" and item.get("phase") != "commentary"
             for p in item.get("content") or []]
    for p in parts:
        if p.get("type") == "refusal":
            raise Refusal(f"the model declined to answer ({str(p.get('refusal') or 'no reason given')[:200]})")
    text = "".join(p.get("text") or "" for p in parts if p.get("type") == "output_text")
    try:
        out = json.loads(text)
    except ValueError:
        raise ApiError(f"the answer was not JSON: {text[:200]}") from None
    if not isinstance(out, dict) or not out:
        raise ApiError("the answer was empty")
    return out


def _usage_openai(u):
    """OpenAI's token counts under the names used for Claude's, so one price function and one set of record fields
    serve both. OpenAI counts tokens read from the cache and tokens written to it inside input_tokens (ordinary input =
    input_tokens - cached_tokens - cache_write_tokens, its prompt-caching guide), and reasoning inside output_tokens;
    Claude reports each apart. reasoning_tokens is kept as OpenAI gives it: part of output_tokens, not added to it.
    A cache write is priced at 1.25x input, OpenAI's rate for its default 30-minute cache and the same multiple as
    Claude's 5-minute write; the 12-hour cache (2.5x) is never asked for."""
    det = u.get("input_tokens_details") or {}
    read, write = det.get("cached_tokens") or 0, det.get("cache_write_tokens") or 0
    return {"input_tokens": max(0, (u.get("input_tokens") or 0) - read - write), "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write, "output_tokens": u.get("output_tokens") or 0,
            "reasoning_tokens": (u.get("output_tokens_details") or {}).get("reasoning_tokens") or 0}


def _served(usage, d):
    """Adds to a call's usage the model the reply says answered (served_model: the API's own id, which can be more exact
    than the name asked for, such as a dated checkpoint) and, from OpenRouter, the company that served it (served_by).
    Kept on the ledger line so a later change behind a model name can be seen (2026-12-07)."""
    for k, v in (("served_model", d.get("model")), ("served_by", d.get("provider"))):
        if isinstance(v, str) and v:
            usage[k] = v
    return usage


NUDGE = f"Call the {TOOL_NAME} tool now with your final answer."


def _add(a, b):
    """Token counts of two requests, added."""
    return {k: (a.get(k) or 0) + (b.get(k) or 0) if isinstance(a.get(k, 0), (int, float)) and isinstance(b.get(k, 0), (int, float))
            else (b.get(k) if k in b else a.get(k)) for k in set(a) | set(b)}


def call(system, schema, prompt, model, effort, timeout, key, on_busy=None, sleep=time.sleep):
    """One judge call. Returns (answer, usage): the answer as the schema describes it, and the API's token counts
    (under Claude's names for both companies). The key decides which API is called (provider_of).
    on_busy(status) is called each time the API says it is busy (429, 529, 5xx; None for a dropped connection).
    A model that answers in text where the answer tool was expected is asked once more, in the same conversation, to
    call the tool (seen once in 52 calls, 2026-11-27). An ApiError about an answer carries .usage: the call was paid for."""
    if not key:
        raise BadKey("no API key")
    if provider_of(key) == "openai":
        d = _post(request_body_openai(system, schema, prompt, model, effort), timeout, key, on_busy, sleep, "openai")
        usage = _served(_usage_openai(d.get("usage") or {}), d)
        try:
            return _answer_openai(d), usage
        except ApiError as e:
            e.usage = usage
            raise
    provider = provider_of(key)   # anthropic, or openrouter: the same Messages request and reply
    body = (request_body_openrouter if provider == "openrouter" else request_body)(system, schema, prompt, model, effort)
    d = _post(body, timeout, key, on_busy, sleep, provider)
    usage = _served(dict(d.get("usage") or {}), d)
    try:
        if "tools" in body and d.get("stop_reason") == "end_turn" and not any(b.get("type") == "tool_use" for b in d.get("content") or []):
            body = dict(body, messages=body["messages"] + [{"role": "assistant", "content": d["content"]}, {"role": "user", "content": NUDGE}])
            d = _post(body, timeout, key, on_busy, sleep, provider)
            usage = _served(_add(usage, d.get("usage") or {}), d)
        return _answer(d), usage
    except ApiError as e:
        e.usage = usage
        raise


def _post(body, timeout, key, on_busy, sleep, provider="anthropic"):
    """Send one request and return the API's reply, waiting out the times it is busy."""
    data = json.dumps(body).encode()
    auth = {"authorization": f"Bearer {key}"} if provider in ("openai", "openrouter") else {"x-api-key": key, "anthropic-version": API_VERSION}
    if provider == "openrouter":   # how OpenRouter names the app on its activity page: the kit's name, nothing about the person
        auth["x-title"] = "agent-logs-analysis"
    headers = dict(auth, **{"content-type": "application/json", "user-agent": "agent-logs-analysis"})
    url = api_url(provider)
    last = ""
    for attempt in range(len(WAITS) + 1):
        wait = WAITS[min(attempt, len(WAITS) - 1)]
        status = None
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method="POST"), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            status = e.code
            kind, msg, code = _error(status, e.read().decode("utf-8", errors="replace"))
            last = f"{status} {kind or ''}: {msg}"
            after = e.headers.get("retry-after") if e.headers else None
            if status in (401, 403):
                raise BadKey(f"the API did not accept the key ({last})") from None
            if _cannot_pay(provider, status, kind, msg, code, after):
                raise Limit(f"the account cannot pay for this call ({last})") from None
            if provider == "openai" and code == "model_not_found":   # every call would fail the same way: stop the run
                raise BadKey(f"the key cannot use the judge model {body.get('model')}: its project may not allow the model ({last})") from None
            if provider == "openrouter" and ((status == 503 and "routing" in msg.lower()) or (status == 404 and "no endpoints found" in msg.lower())):   # the provider block cannot be met: never will
                raise ApiError(f"OpenRouter has no provider for {body.get('model')} that meets the routing rules "
                               f"(Anthropic only; judge.openrouter_provider) ({last})") from None
            if status in (402, 429) or status >= 500:   # 402 here: OpenRouter's in-flight budget (see _cannot_pay)
                try:
                    wait = min(LONGEST_WAIT, float(after)) if after else wait
                except ValueError:
                    pass
            else:
                raise ApiError(f"the API refused the request ({last})") from None
        except socket.timeout:
            raise ApiError(f"no answer within {timeout} seconds") from None
        except (urllib.error.URLError, ConnectionError, OSError) as e:   # the connection failed or was dropped
            if isinstance(getattr(e, "reason", None), socket.timeout):
                raise ApiError(f"no answer within {timeout} seconds") from None
            last = f"connection failed: {str(getattr(e, 'reason', e))[:200]}"
        except ValueError:
            last = "the API's reply was not JSON"
        if on_busy:
            on_busy(status)
        if attempt < len(WAITS):
            sleep(wait)
    if last.startswith("429"):
        raise Limit(f"the API stayed rate-limited through {len(WAITS)} waits ({last})")
    raise ApiError(f"the API stayed unavailable through {len(WAITS)} waits ({last})")
