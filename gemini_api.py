"""Talks to Gemini directly and keeps track of what each card costs.

Google's older Python package, which app2.py also uses, can't ask for the half-price Flex
rate and doesn't report thinking tokens on their own, so the one-call setup sends its
requests from here.
"""

import base64
from datetime import date
import json
import threading
import time
import urllib.error
import urllib.request

HYDROGEN, HELIUM = "gemini-4-hydrogen", "gemini-helium"

API = "https://generativelanguage.googleapis.com/v1beta/models/"

# Dollars per million tokens (input, output) at the standard rate, for prompts under 200,000
# tokens. From https://aistudio.google.com/docs/pricing on 2027-01-02. Thinking is billed as output.
PRICES = {
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-helium": (1.50, 7.50),
    "gemini-3.8-flash": (1.50, 7.50),
    "gemini-3.6-flash": (1.50, 7.50),
    "gemini-3.1-pro-preview": (2.00, 12.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.25, 1.50),
}
TIER_RATE = {"flex": 0.5, "standard": 1.0, "priority": 1.8}
CACHE_READ_RATE = 0.05  # of the input price, for the Gemini 4 family. 0.10 for older models
# From this date Gemini 4 charges extra for input it stores for reuse. Little of a race's prompt
# repeats, so generate() opts out. Google's older package can't, so its requests pay this.
CACHE_WRITE_FEE = (date(2027, 1, 12), 1.25, 4096)

FLEX_TIMEOUT = 300  # seconds. Google aims for 1 to 15 minutes, which is too long to wait near post time.
STANDARD_TIMEOUT = 300
FLEX_TRIES_PER_CARD = 2  # after this many failures the rest of the card uses the standard rate


class GeminiError(Exception):

  def __init__(self, message, code=None):
    super().__init__(message)
    self.code = code


class Meter:
  """Adds up the tokens of one card. Safe to use from several threads."""

  def __init__(self):
    self._lock = threading.Lock()
    self.calls = []
    self.flex_failures = 0

  def add(self, model, prompt, output, cached=0, tier="standard", stored=True):
    with self._lock:
      self.calls.append({"model": model, "input": prompt, "output": output, "cached": cached, "tier": tier,
                         "stored": stored})

  def add_sdk(self, model, response):
    """Usage from Google's older package. Its total includes thinking, which bills as output."""
    usage = getattr(response, "usage_metadata", None)
    if usage:
      self.add(
          model, usage.prompt_token_count, max(0, usage.total_token_count - usage.prompt_token_count),
          usage.cached_content_token_count,
      )

  def flex_failed(self):
    with self._lock:
      self.flex_failures += 1

  @property
  def flex_open(self):
    return self.flex_failures < FLEX_TRIES_PER_CARD

  def summary(self, on=None):
    """Totals for the card. "cost" is None if a model's price isn't listed above."""
    with self._lock:
      calls = list(self.calls)
    costs = [call_cost(c, on) for c in calls]
    return {
        "calls": len(calls),
        "flex_calls": sum(c["tier"] == "flex" for c in calls),
        "input_tokens": sum(c["input"] for c in calls),
        "cached_tokens": sum(c["cached"] for c in calls),
        "output_tokens": sum(c["output"] for c in calls),
        "cost": None if None in costs else round(sum(costs), 4),
    }


def _is_gemini_4(model):
  return model.startswith("gemini-4") or model == HELIUM  # Hydrogen's successor, sold on the same terms


def call_cost(call, on=None):
  """Estimated dollars for one request, or None for a model whose price isn't known."""
  price = PRICES.get(call["model"])
  if not price:
    return None
  fresh = max(0, call["input"] - call["cached"])
  start, fee, minimum = CACHE_WRITE_FEE
  if _is_gemini_4(call["model"]) and (on or date.today()) >= start and call["stored"] and call["input"] >= minimum:
    fresh *= fee  # Google doesn't report how much was stored, so this assumes all of it
  cached = call["cached"] * (CACHE_READ_RATE if _is_gemini_4(call["model"]) else 0.10)
  return ((fresh + cached) * price[0] + call["output"] * price[1]) / 1e6 * TIER_RATE.get(call["tier"], 1.0)


def describe_cost(summary):
  """One line for the screen."""
  if not summary or not summary["calls"]:
    return ""
  cost = "price not known for this model" if summary["cost"] is None else f"about ${summary['cost']:.2f}"
  flex = f", {summary['flex_calls']} at the half-price Flex rate" if summary["flex_calls"] else ""
  return (
      f"💵 Gemini cost for this card: {cost} ({summary['calls']} calls{flex};"
      f" {summary['input_tokens']:,} tokens in, {summary['output_tokens']:,} out)"
  )


def _part(item, model=""):
  if isinstance(item, str):
    return {"text": item}
  if isinstance(item, dict):
    part = {"inlineData": {"mimeType": item["mime_type"], "data": base64.b64encode(item["data"]).decode()}}
  else:
    part = {"fileData": {"mimeType": item.mime_type, "fileUri": item.uri}}  # an uploaded file
  if model == HELIUM:
    # Helium looks only at pictures of the pages unless asked to read the PDF's text too
    part["documentMetadata"] = {"contentLayers": ["PAGE_IMAGE", "PAGE_TEXT"]}
  return part


def _post(model, body, key, timeout):
  request = urllib.request.Request(f"{API}{model}:generateContent", data=json.dumps(body).encode(), method="POST")
  request.add_header("Content-Type", "application/json")
  request.add_unredirected_header("x-goog-api-key", key)
  if body.get("serviceTier") == "flex":
    request.add_header("X-Server-Timeout", str(timeout))
  try:
    with urllib.request.urlopen(request, timeout=timeout) as reply:
      return json.loads(reply.read()), reply.headers.get("X-Gemini-Service-Tier", "")
  except urllib.error.HTTPError as err:
    try:
      message = json.loads(err.read())["error"]["message"]
    except Exception:
      message = err.reason
    raise GeminiError(f"{err.code} {message}", err.code) from None
  except OSError as err:  # includes timeouts and dropped connections
    raise GeminiError(f"No answer from Gemini ({type(err).__name__})") from None


def generate(model, parts, key, meter, system="", flex=True, temperature=None, max_output_tokens=32768,
             post=None):
  """
  Returns Gemini's reply as text. With flex on, asks at the half-price rate first and pays the
  standard rate if that is full, stalls or isn't offered for the model. Raises GeminiError.
  """
  body = {
      "contents": [{"role": "user", "parts": [_part(p, model) for p in parts]}],
      "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": max_output_tokens},
  }
  if _is_gemini_4(model):
    body["cacheControl"] = {"mode": "OFF"}
  if temperature is not None:  # Gemini 4 ignores it
    body["generationConfig"]["temperature"] = temperature
  if system:
    body["systemInstruction"] = {"parts": [{"text": system}]}

  def send(request, timeout):
    try:
      return (post or _post)(model, request, key, timeout)
    except GeminiError as err:
      # Google's docs don't say whether Helium takes this setting. A refused request costs nothing.
      if err.code != 400 or "cache" not in str(err).lower() or "cacheControl" not in body:
        raise
      del body["cacheControl"]
      return (post or _post)(model, {k: v for k, v in request.items() if k != "cacheControl"}, key, timeout)

  reply = None
  if flex and meter.flex_open:
    try:
      reply, served = send({**body, "serviceTier": "flex"}, FLEX_TIMEOUT)
    except GeminiError as err:
      refused_flex = err.code == 400 and "flex" in str(err).lower()
      if err.code not in (None, 429, 500, 503, 504) and not refused_flex:
        raise
      meter.flex_failed()
  if reply is None:
    reply, served = send(body, STANDARD_TIMEOUT)

  usage = reply.get("usageMetadata", {})
  tier = str(usage.get("serviceTier") or served or "standard").lower()
  meter.add(
      model, usage.get("promptTokenCount", 0),
      usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0),
      usage.get("cachedContentTokenCount", 0), tier, stored="cacheControl" not in body,
  )
  candidate = (reply.get("candidates") or [{}])[0]
  text = "".join(
      p.get("text", "") for p in candidate.get("content", {}).get("parts", []) if not p.get("thought")
  )
  if not text:
    raise GeminiError(f"Gemini sent no answer ({candidate.get('finishReason') or 'blocked'})")
  return text
