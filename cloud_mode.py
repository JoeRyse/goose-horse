"""Everything app2.py needs to run on a web host instead of Joe's Windows PC.

On Windows (the PC) every function here is a no-op or returns the old behaviour.
Anywhere else the app is treated as public-facing: it refuses to start without a
password and a Gemini key held in the host's secrets, and it runs the analysis in
a background job so that a phone locking or losing signal does not kill it.

Secrets (Streamlit Community Cloud: app Settings > Secrets), never in the repo:
    GEMINI_API_KEY = "..."
    APP_PASSWORD = "..."     # at least 12 characters
"""

from contextlib import nullcontext
from datetime import datetime
import hmac
import json
import os
import re
import threading
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import streamlit as st

# Fails closed: any non-Windows host needs the password. EXACTA_LOCAL=1 is for
# running on your own Mac or Linux machine.
IS_CLOUD = os.name != "nt" and os.environ.get("EXACTA_LOCAL") != "1"

MIN_PASSWORD_LENGTH = 12
MAX_FAILED_SIGN_INS = 10
FAILED_SIGN_IN_WINDOW = 600  # seconds

_lock = threading.Lock()
_failed_sign_ins = []  # shared by all visitors, so opening new tabs does not reset it
_current_job = None


# --- SIGN-IN ---
def _secret(name):
  try:
    value = st.secrets.get(name)
  except Exception:  # no secrets file at all
    value = None
  return str(value or os.environ.get(name) or "").strip()


def record_store():
  """The private GitHub repository that keeps the track record, or blanks if not set up."""
  return {"repo": _secret("TRACK_RECORD_REPO"), "token": _secret("TRACK_RECORD_TOKEN")}


def require_sign_in():
  """Stops the page here unless this visitor has entered the password."""
  if not IS_CLOUD or st.session_state.get("_signed_in"):
    return

  st.title("🏇 Exacta AI")
  password = _secret("APP_PASSWORD")
  if len(password) < MIN_PASSWORD_LENGTH:
    st.error(
        f"Locked: set APP_PASSWORD ({MIN_PASSWORD_LENGTH}+ characters) in this app's Secrets."
    )
    st.stop()

  with st.form("sign_in"):
    entered = st.text_input("Password", type="password", autocomplete="current-password")
    submitted = st.form_submit_button("Sign in", type="primary")
  if submitted:
    with _lock:
      cutoff = time.time() - FAILED_SIGN_IN_WINDOW
      _failed_sign_ins[:] = [t for t in _failed_sign_ins if t > cutoff]
      blocked = len(_failed_sign_ins) >= MAX_FAILED_SIGN_INS
      ok = not blocked and hmac.compare_digest(entered.encode(), password.encode())
      if not ok and not blocked:
        _failed_sign_ins.append(time.time())
    if ok:
      st.session_state["_signed_in"] = True
      st.rerun()
    st.error("Too many wrong passwords. Try again in 10 minutes." if blocked else "Wrong password.")
  st.stop()


# --- GEMINI KEY ---
def clean_key(raw):
  """Removes what copying on a phone can add: spaces, line breaks, quotes, invisible characters."""
  return re.sub(r"[^\x21-\x7e]|[\"'`]", "", raw)


def hide_keys(text):
  """Google's errors can quote the request address, which may contain the key."""
  text = re.sub(r"([?&]key=)[^&\s\"'>]+", r"\1[hidden]", str(text))
  return re.sub(r"\b(AIza|AQ\.)[\w.\-]{8,}", "[hidden key]", text)


def key_problem(key, google_error):
  """Explains a key Google refused, or returns None. Never repeats any of the key."""
  error = str(google_error or "")
  if "leaked" in error.lower():
    return "Google has blocked this Gemini key because it was exposed. Create a new one."
  if "API key not valid" not in error:
    return None
  if key.startswith("AQ."):
    if len(key) < 50:
      return (
          f"The Gemini key in Secrets looks cut off: it has {len(key)} characters, and these"
          " keys usually have 53. Copy it again with the copy button in Google AI Studio."
      )
    return (
        "Google refused this Gemini key although it looks complete. Copy it again. If that"
        " doesn't help, create a key in a new project in Google AI Studio."
    )
  if key.startswith("AIza"):
    return (
        "The Gemini key in Secrets is an older type (it starts with AIza) and Google refused it."
        " Create a new key in Google AI Studio. New ones start with AQ."
    )
  return (
      "GEMINI_API_KEY in Secrets isn't a Gemini key. It should start with AQ. Check that it"
      " isn't the example text, or the key's name instead of the key."
  )


def today():
  """Today's date where the user is. The host's own clock is UTC."""
  if IS_CLOUD:
    try:
      return datetime.now(ZoneInfo(st.context.timezone))
    except Exception:
      pass
  return datetime.today()


# --- BACKGROUND ANALYSIS JOB ---
class JobStopped(BaseException):
  """BaseException, so the analysis code's own `except Exception` can't swallow it."""


class Job:
  """Stands in for `st` inside the analysis, recording output instead of drawing it."""

  def __init__(self, track):
    self.track = track
    self.messages = []  # (kind, text)
    self.fraction, self.text = 0.0, "Starting..."
    self.running, self.stop_requested = True, False
    self.session_state = SimpleNamespace(data_ready=False)

  def _say(self, kind, text):
    if self.stop_requested:
      raise JobStopped()
    self.messages.append((kind, hide_keys(text)))

  def info(self, text):
    self._say("info", text)

  def success(self, text):
    self._say("success", text)

  def caption(self, text):
    self._say("caption", text)

  def warning(self, text):
    self._say("warning", text)

  def error(self, text):
    self._say("error", text)

  def spinner(self, text):
    return nullcontext()

  def progress(self, fraction, text=""):
    if self.stop_requested:
      raise JobStopped()
    self.fraction, self.text = min(max(fraction, 0.0), 1.0), text
    return self

  def empty(self):
    pass


def start_job(analyze, track, cards_dir):
  """Runs analyze(job) in a thread. One at a time, which also caps Gemini spend."""
  global _current_job
  with _lock:
    if _current_job and _current_job.running:
      return False
    job = _current_job = Job(track)

  def run():
    try:
      analyze(job)
      if job.session_state.data_ready:
        os.makedirs(cards_dir, exist_ok=True)
        name = job.session_state.report_filename.replace(".html", ".json")
        with open(os.path.join(cards_dir, name), "w", encoding="utf-8") as f:
          json.dump(job.session_state.json_data, f, indent=4)
    except JobStopped:
      job.messages.append(("info", "Stopped."))
    except Exception as e:
      job.messages.append(("error", f"Error: {hide_keys(e)}"))
    finally:
      job.running = False

  threading.Thread(target=run, daemon=True).start()
  return True


def job_running():
  return bool(_current_job and _current_job.running)


def show_job():
  """Live progress for the running job, or the outcome of the last one."""
  job = _current_job
  if not job:
    return
  if job.running:

    @st.fragment(run_every=2)
    def live():
      if not job.running:
        st.rerun()
      st.info(f"Analyzing **{job.track}**. You can lock your phone and come back.")
      st.progress(job.fraction, text=job.text)
      if st.button("Stop", disabled=job.stop_requested):
        job.stop_requested = True
        st.rerun(scope="fragment")

    live()
    return

  # Hand the finished card to this visit once, so it doesn't replace one opened later.
  if job.session_state.data_ready and st.session_state.get("_shown_job") is not job:
    st.session_state["_shown_job"] = job
    for key, value in vars(job.session_state).items():
      st.session_state[key] = value
  for kind, text in job.messages:
    if kind in ("error", "warning", "caption") or not job.session_state.data_ready:
      getattr(st, kind)(text)


# --- MOVING FINISHED CARDS BETWEEN THE CLOUD AND THE PC ---
def check_card(raw):
  """Parses a downloaded card, raising ValueError if it isn't one."""
  try:
    card = json.loads(raw)
    ok = (
        re.fullmatch(r"\d{4}-\d{2}-\d{2}", card["meta"]["date"])
        and re.fullmatch(r"[^\\/:*?\"<>|\x00-\x1f]+", card["meta"]["track"])
        and card["races"]
        and all(isinstance(r.get("selections"), list) for r in card["races"])
    )
  except (KeyError, TypeError, AttributeError, ValueError):
    ok = False
  if not ok:
    raise ValueError("That file isn't an Exacta AI card.")
  return card


def pick_finished_card(cards_dir):
  """Returns a card the user chose to open, or None."""
  with st.expander("📂 Open a finished card"):
    if IS_CLOUD:
      names = sorted(os.listdir(cards_dir), reverse=True) if os.path.isdir(cards_dir) else []
      name = st.selectbox("Analyzed here recently", names, index=None, placeholder="Choose a card")
      if name and st.button("Open", key="open_recent_card"):
        with open(os.path.join(cards_dir, name), encoding="utf-8") as f:
          return json.load(f)
    uploaded = st.file_uploader("Card file (.json) downloaded from the cloud app", type="json")
    if uploaded and st.button("Open card file"):
      try:
        return check_card(uploaded.getvalue())
      except ValueError as e:
        st.error(str(e))
  return None
