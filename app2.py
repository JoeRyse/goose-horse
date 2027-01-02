import base64
from datetime import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import google.generativeai as genai
from json_repair import repair_json
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

import fresh_modules

fresh_modules.drop_changed(os.path.dirname(os.path.abspath(__file__)))  # before the imports below

import cloud_mode
import track_record
import live_odds
import gemini_api
import setup_compare
from handicapping_engine import (
    ALL_WEATHER,
    DIRT,
    HARNESS_PROGRAM_KEY,
    TURF,
    US_PROGRAM_KEY,
    name_surface,
    non_turf_surfaces,
    read_us_race_headers_from_pdf,
    resolve_race_surface,
    scheduled_surface,
    set_distance_surface,
    FALLBACK_HANDICAPPER_MODELS,
    FALLBACK_PARSER_MODELS,
    analyze_race_pace_map,
    build_fallback_model_chain,
    calculate_composite_rating,
    choose_system_file,
    compute_field_probabilities_and_value,
    fetch_available_gemini_models,
    filter_scratched_contenders,
    format_model_label,
    generate_multi_race_anchors_v2,
    generate_value_wagers,
    load_weights_for_track,
    normalize_model_name as engine_normalize_model_name,
    normalize_running_style,
    parse_scratches_text,
    pick_default_handicapper_model,
    pick_default_parser_model,
    read_harness_program,
    recommended_max_output_tokens,
    runner_key,
    compute_engine_version,
    describe_scratches,
    find_missing_runners,
    list_card_runners,
    merge_contenders,
    names_missing_from_text,
    slice_pdf_pages_by_race,
)

# --- CONFIGURATION ---
st.set_page_config(page_title="Exacta AI | Finding Value in Every Race", page_icon="🏇", layout="wide")
cloud_mode.require_sign_in()
RECORD_STORE = cloud_mode.record_store()  # where the track record is also saved, if set up

# PATHS
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DOCS_DIR = os.path.join(BASE_DIR, "docs")
MEETINGS_DIR = os.path.join(DOCS_DIR, "meetings")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
LOGIC_DIR = os.path.join(BASE_DIR, "logic")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
TRACKS_DIR = os.path.join(BASE_DIR, "tracks")

API_OUTPUT_DIR = os.path.join(BASE_DIR, "api", "output")
CLOUD_CARDS_DIR = os.path.join(TEMP_DIR, "cloud_cards")
INLINE_PDF_LIMIT = 14 * 1024 * 1024  # Gemini caps a whole request at 20 MB, and encoding adds a third

for d in [
    DATA_DIR,
    DOCS_DIR,
    MEETINGS_DIR,
    LOGIC_DIR,
    TEMP_DIR,
    LOGS_DIR,
    TRACKS_DIR,
    API_OUTPUT_DIR,
]:
  os.makedirs(d, exist_ok=True)

# UNIFIED DATABASE PATH
DB_PATH = os.path.join(LOGS_DIR, "master_betting_history.db")


def normalize_model_name(name, available_ids=None):
  """Cleans Gemini model strings without overriding valid models selected from the user's API key."""
  return engine_normalize_model_name(name, available_ids=available_ids)


@st.cache_data(max_entries=4, show_spinner=False)
def printed_race_surfaces(pdf_bytes):
  """Cached because every click reruns the whole page."""
  return read_us_race_headers_from_pdf(pdf_bytes)


@st.cache_data(ttl=300, show_spinner=False)
def recorded(kind):
  """Saved track record files. Cached because every click reruns the whole page."""
  return track_record.load(kind, **RECORD_STORE)


@st.cache_data(ttl=300, show_spinner=False)
def cached_fetch_models(api_key_fingerprint, _api_key):
  """Cached live lookup of all generateContent models accessible with the user's API key."""
  return fetch_available_gemini_models(_api_key)




def get_db_connection(timeout=30.0):
  """Returns a lock-free SQLite connection with WAL mode and 30s busy timeout."""
  conn = sqlite3.connect(DB_PATH, timeout=timeout)
  try:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
  except Exception:
    pass
  return conn


def init_db():
  conn = get_db_connection()
  c = conn.cursor()

  # Table 1: Predictions
  c.execute("""
    CREATE TABLE IF NOT EXISTS predictions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT, track TEXT, race_number TEXT, distance TEXT, surface TEXT, condition TEXT,
        p1_num TEXT, p1_barrier TEXT, p1_name TEXT, p1_reason TEXT,
        p2_num TEXT, p2_barrier TEXT, p2_name TEXT, p2_reason TEXT,
        p3_num TEXT, p3_barrier TEXT, p3_name TEXT, p3_reason TEXT,
        p4_num TEXT, p4_barrier TEXT, p4_name TEXT, p4_reason TEXT,
        danger_num TEXT, danger_barrier TEXT, danger_name TEXT, danger_reason TEXT,
        confidence TEXT, ai_model TEXT, temperature REAL, raw_features TEXT,
        exotic_strategy TEXT DEFAULT '',
        timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    """)

  # Migrate missing columns for predictions
  c.execute("PRAGMA table_info(predictions)")
  pred_cols = set(col[1] for col in c.fetchall())
  req_cols = [
      ("p1_barrier", "TEXT"), ("p1_reason", "TEXT"),
      ("p2_barrier", "TEXT"), ("p2_reason", "TEXT"),
      ("p3_barrier", "TEXT"), ("p3_reason", "TEXT"),
      ("p4_barrier", "TEXT"), ("p4_reason", "TEXT"),
      ("danger_barrier", "TEXT"), ("danger_reason", "TEXT"),
      ("confidence", "TEXT"), ("ai_model", "TEXT"),
      ("temperature", "REAL"), ("raw_features", "TEXT"),
      ("exotic_strategy", "TEXT DEFAULT ''"),
      ("p1_rating", "REAL"), ("p2_rating", "REAL"),
      ("p3_rating", "REAL"), ("p4_rating", "REAL"),
      ("rating_gap", "REAL DEFAULT 0.0"),
      ("has_best_bet", "INTEGER DEFAULT 0"),
      ("has_solo_lock", "INTEGER DEFAULT 0"),
      ("engine_version", "TEXT"), ("missing_runners", "TEXT")
  ]
  for col_name, col_type in req_cols:
    if col_name not in pred_cols:
      c.execute(f"ALTER TABLE predictions ADD COLUMN {col_name} {col_type}")

  # Table 2: Actual Results
  c.execute("""
    CREATE TABLE IF NOT EXISTS results (
        date TEXT, track TEXT, race_number TEXT, win_num TEXT, place_num TEXT, show_num TEXT,
        win_payout REAL DEFAULT 0.0, place_payout REAL DEFAULT 0.0, show_payout REAL DEFAULT 0.0,
        p2_place_payout REAL DEFAULT 0.0, p2_show_payout REAL DEFAULT 0.0, p3_show_payout REAL DEFAULT 0.0,
        exacta_payout REAL DEFAULT 0.0, trifecta_payout REAL DEFAULT 0.0, superfecta_payout REAL DEFAULT 0.0,
        scratches TEXT DEFAULT 'None',
        PRIMARY KEY (date, track, race_number)
    )
    """)

  # Migrate missing columns for results (prevents crashes after backfill scripts recreate minimal schema)
  c.execute("PRAGMA table_info(results)")
  res_cols = set(col[1] for col in c.fetchall())
  req_res_cols = [
      ("place_payout", "REAL DEFAULT 0.0"),
      ("show_payout", "REAL DEFAULT 0.0"),
      ("p2_place_payout", "REAL DEFAULT 0.0"),
      ("p2_show_payout", "REAL DEFAULT 0.0"),
      ("p3_show_payout", "REAL DEFAULT 0.0"),
      ("exacta_payout", "REAL DEFAULT 0.0"),
      ("trifecta_payout", "REAL DEFAULT 0.0"),
      ("superfecta_payout", "REAL DEFAULT 0.0"),
      ("scratches", "TEXT DEFAULT 'None'"),
  ]
  for col_name, col_type in req_res_cols:
    if col_name not in res_cols:
      c.execute(f"ALTER TABLE results ADD COLUMN {col_name} {col_type}")

  conn.commit()
  conn.close()


init_db()


def save_results_to_db(track_name, meeting_date, parsed_races):
  """Saves parsed raw race results into SQLite database (master_betting_history.db)."""
  clean_date_str = pd.to_datetime(meeting_date).strftime("%Y-%m-%d")
  conn = get_db_connection()
  cursor = conn.cursor()

  for race in parsed_races:
    race_num = race.get("race_number")
    if not race_num:
      continue

    finishers = race.get("finishers", [])

    win_num = str(finishers[0]["number"]).strip() if len(finishers) > 0 else None
    place_num = (
        str(finishers[1]["number"]).strip() if len(finishers) > 1 else None
    )
    show_num = (
        str(finishers[2]["number"]).strip() if len(finishers) > 2 else None
    )

    win_pay = float(finishers[0].get("win", 0.0)) if len(finishers) > 0 else 0.0
    place_pay = (
        float(finishers[0].get("place", 0.0)) if len(finishers) > 0 else 0.0
    )
    show_pay = (
        float(finishers[0].get("show", 0.0)) if len(finishers) > 0 else 0.0
    )

    p2_place_pay = (
        float(finishers[1].get("place", 0.0)) if len(finishers) > 1 else 0.0
    )
    p2_show_pay = (
        float(finishers[1].get("show", 0.0)) if len(finishers) > 1 else 0.0
    )
    p3_show_pay = (
        float(finishers[2].get("show", 0.0)) if len(finishers) > 2 else 0.0
    )

    exacta_pay = (
        float(race["exacta"]["payout"])
        if race.get("exacta") and race["exacta"].get("payout")
        else 0.0
    )
    trifecta_pay = (
        float(race["trifecta"]["payout"])
        if race.get("trifecta") and race["trifecta"].get("payout")
        else 0.0
    )
    super_pay = (
        float(race["superfecta"]["payout"])
        if race.get("superfecta") and race["superfecta"].get("payout")
        else 0.0
    )
    scratches = race.get("scratches", "None")

    cursor.execute(
        """
            INSERT INTO results (
                date, track, race_number, win_num, place_num, show_num, 
                win_payout, place_payout, show_payout,
                p2_place_payout, p2_show_payout, p3_show_payout,
                exacta_payout, trifecta_payout, superfecta_payout, scratches
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, track, race_number) DO UPDATE SET
                win_num = excluded.win_num,
                place_num = excluded.place_num,
                show_num = excluded.show_num,
                win_payout = excluded.win_payout,
                place_payout = excluded.place_payout,
                show_payout = excluded.show_payout,
                p2_place_payout = excluded.p2_place_payout,
                p2_show_payout = excluded.p2_show_payout,
                p3_show_payout = excluded.p3_show_payout,
                exacta_payout = excluded.exacta_payout,
                trifecta_payout = excluded.trifecta_payout,
                superfecta_payout = excluded.superfecta_payout,
                scratches = excluded.scratches
        """,
        (
            clean_date_str,
            track_name,
            str(race_num),
            win_num,
            place_num,
            show_num,
            win_pay,
            place_pay,
            show_pay,
            p2_place_pay,
            p2_show_pay,
            p3_show_pay,
            exacta_pay,
            trifecta_pay,
            super_pay,
            scratches,
        ),
    )

  conn.commit()
  conn.close()


def parse_raw_race_results(raw_text):
  clean_text = raw_text.replace("\r", " ").replace("\n", " ")
  race_blocks = re.split(r"(Race \d+ -)", clean_text)
  parsed_races = []

  for i in range(1, len(race_blocks), 2):
    header = race_blocks[i]
    content = race_blocks[i + 1]

    race_num_match = re.search(r"Race (\d+)", header)
    race_num = int(race_num_match.group(1)) if race_num_match else None

    if "Race Type:" in content:
      finisher_text = content.split("Race Type:")[0]
    else:
      finisher_text = content

    finisher_text = re.sub(
        r"#?\s*Horse\s*Jockey.*?SHOW", "", finisher_text, flags=re.IGNORECASE
    )

    runner_matches = re.findall(
        r"(\d{1,2})([A-Za-z\'\s\.\-]+?)(?=\$|\d{1,2}[A-Za-z]|$)(?:\$(\d+\.\d{2}))?(?:\$(\d+\.\d{2}))?(?:\$(\d+\.\d{2}))?",
        finisher_text,
    )

    top_finishers = []
    for rank, match in enumerate(runner_matches[:4], 1):
      prog_num = match[0]
      raw_name = match[1].strip()

      if (
          not raw_name
          or len(raw_name) < 2
          or raw_name.upper() in ["WIN", "PLACE", "SHOW"]
      ):
        continue

      payouts = [float(match[j]) for j in [2, 3, 4] if match[j]]

      win_p, place_p, show_p = 0.0, 0.0, 0.0

      if len(top_finishers) == 0:
        win_p = payouts[0] if len(payouts) > 0 else 0.0
        place_p = payouts[1] if len(payouts) > 1 else 0.0
        show_p = payouts[2] if len(payouts) > 2 else 0.0
      elif len(top_finishers) == 1:
        place_p = payouts[0] if len(payouts) > 0 else 0.0
        show_p = payouts[1] if len(payouts) > 1 else 0.0
      elif len(top_finishers) == 2:
        show_p = payouts[0] if len(payouts) > 0 else 0.0

      top_finishers.append({
          "position": len(top_finishers) + 1,
          "number": prog_num,
          "name": raw_name,
          "win": win_p,
          "place": place_p,
          "show": show_p,
      })

    exacta_match = re.search(r"EXACTA\s*([0-9/]+)\s*\$([\d,]+\.\d+)", content)
    exacta_base = re.search(r"\$(0?\.[125]0|1|2)(?:\.00)?\s*EXACTA", content)  # "$1 EXACTA", else $2
    trifecta_match = re.search(r"TRIFECTA\s*([0-9/]+)\s*\$(\d+\.\d+)", content)
    superfecta_match = re.search(
        r"SUPERFECTA\s*([0-9/A-Z]+)\s*\$(\d+\.\d+)", content
    )

    scratches_match = re.search(
        r"Scratches\s*(.*?)(?=Race \d+|Winning Trainer|$)", content
    )
    scratches_str = (
        scratches_match.group(1).strip() if scratches_match else "None"
    )
    if not scratches_str:
      scratches_str = "None"

    race_data = {
        "race_number": race_num,
        "finishers": top_finishers,
        "exacta": {
            "combo": exacta_match.group(1),
            "payout": float(exacta_match.group(2).replace(",", "")),
            "base": float(exacta_base.group(1)) if exacta_base else 2.0,
        }
        if exacta_match
        else None,
        "trifecta": {
            "combo": trifecta_match.group(1),
            "payout": float(trifecta_match.group(2)),
        }
        if trifecta_match
        else None,
        "superfecta": {
            "combo": superfecta_match.group(1),
            "payout": float(superfecta_match.group(2)),
        }
        if superfecta_match
        else None,
        "scratches": scratches_str,
    }

    parsed_races.append(race_data)

  return parsed_races


def save_predictions_to_db(data):
  conn = get_db_connection()
  c = conn.cursor()

  meeting_date = data.get("meta", {}).get("date", "")
  track = data.get("meta", {}).get("track", "")

  for race in data.get("races", []):
    r_num = str(race.get("number", ""))
    selections = race.get("selections", [])

    p1 = selections[0] if len(selections) > 0 else {}
    p2 = selections[1] if len(selections) > 1 else {}
    p3 = selections[2] if len(selections) > 2 else {}
    p4 = selections[3] if len(selections) > 3 else {}
    dang = race.get("danger_horse", {})

    strat_str = str(race.get("exotic_strategy", "")).replace("#$", "#")

    c.execute(
        """
            INSERT INTO predictions (
                date, track, race_number, distance, surface, condition,
                p1_num, p1_barrier, p1_name, p1_reason,
                p2_num, p2_barrier, p2_name, p2_reason,
                p3_num, p3_barrier, p3_name, p3_reason,
                p4_num, p4_barrier, p4_name, p4_reason,
                danger_num, danger_barrier, danger_name, danger_reason,
                confidence, raw_features, exotic_strategy
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            meeting_date,
            track,
            r_num,
            race.get("distance", ""),
            race.get("surface", ""),
            race.get("condition", ""),
            p1.get("number", ""),
            p1.get("barrier", ""),
            p1.get("name", ""),
            p1.get("reason", ""),
            p2.get("number", ""),
            p2.get("barrier", ""),
            p2.get("name", ""),
            p2.get("reason", ""),
            p3.get("number", ""),
            p3.get("barrier", ""),
            p3.get("name", ""),
            p3.get("reason", ""),
            p4.get("number", ""),
            p4.get("barrier", ""),
            p4.get("name", ""),
            p4.get("reason", ""),
            dang.get("number", ""),
            dang.get("barrier", ""),
            dang.get("name", ""),
            dang.get("reason", ""),
            race.get("confidence_level", ""),
            str(race),
            strat_str,
        ),
    )

  conn.commit()
  conn.close()


def get_base64_logo():
  path = os.path.join(BASE_DIR, "logo.png")
  if not os.path.exists(path):
    path = os.path.join(DOCS_DIR, "logo.png")
  if os.path.exists(path):
    with open(path, "rb") as image_file:
      encoded = base64.b64encode(image_file.read()).decode()
      return f"data:image/png;base64,{encoded}", path
  return "", None


def clean_json_string(json_str):
  json_str = re.sub(r"```json\s*", "", json_str)
  json_str = re.sub(r"```\s*$", "", json_str)
  return json_str.strip()


def is_valid_pick(pick):
  if not pick:
    return False
  if pick is None:
    return False
  name = str(pick.get("name", "")).strip().lower()
  invalid = [
      "none",
      "n/a",
      "null",
      "no danger",
      "no threat",
      "tbd",
      "horse name",
      "",
      "no significant danger",
  ]
  return name and name not in invalid


def generate_dynamic_wagers(race, is_sloppy_or_ott=False):
  """Delegates to the value-aware wagering engine (fair odds + overlays + false favorites)."""
  return generate_value_wagers(race, is_sloppy_or_ott=is_sloppy_or_ott)


def generate_multi_race_anchors(all_races):
  """Identifies consecutive Solo Locks using FINAL locally-adjusted ratings."""
  return generate_multi_race_anchors_v2(all_races)


def load_track_catalog():
  catalog = {}
  if not os.path.exists(TRACKS_DIR):
    return catalog

  for filename in os.listdir(TRACKS_DIR):
    if filename.endswith(".json"):
      filepath = os.path.join(TRACKS_DIR, filename)
      try:
        with open(filepath, "r", encoding="utf-8") as f:
          data = json.load(f)
          if data.get("closed"):
            continue
          raw_group = str(data.get("region_group", "")).upper()

          if "HARNESS" in raw_group:
            category = "Harness"
          else:
            category = "Thoroughbred"

          if "AUSTRALIA" in raw_group or "AUS" in raw_group:
            region = "Australia"
          elif "NEW_ZEALAND" in raw_group or "NZ" in raw_group:
            region = "New Zealand"
          elif (
              "ASIA" in raw_group
              or "HONG_KONG" in raw_group
              or "JAPAN" in raw_group
              or "KOREA" in raw_group
          ):
            region = "Asia"
          elif "CANADA" in raw_group:
            region = "Canada"
          elif (
              "EUROPE" in raw_group
              or "UK" in raw_group
              or "FRANCE" in raw_group
          ):
            region = "Europe"
          elif "USA" in raw_group or "US" in raw_group:
            region = "USA"
          else:
            region = "Other"

          track_display_name = (
              filename.replace(".json", "").replace("_", " ").title()
          )

          if category not in catalog:
            catalog[category] = {}
          if region not in catalog[category]:
            catalog[category][region] = []

          catalog[category][region].append(track_display_name)

          if data.get("dual_catalog"):
            alt_category = "Thoroughbred" if category == "Harness" else "Harness"
            if alt_category not in catalog:
              catalog[alt_category] = {}
            if region not in catalog[alt_category]:
              catalog[alt_category][region] = []
            catalog[alt_category][region].append(track_display_name)
      except:
        continue

  for cat in catalog:
    for reg in catalog[cat]:
      catalog[cat][reg] = sorted(catalog[cat][reg])

  return catalog


def find_track_data(target_name):
  filename = f"{target_name.lower().replace(' ', '_').replace('-', '_')}.json"
  filepath = os.path.join(TRACKS_DIR, filename)

  if os.path.exists(filepath):
    try:
      with open(filepath, "r", encoding="utf-8") as f:
        return json.load(f)
    except:
      return {}
  return {}


OPTIMIZED_WEIGHTS_PATH = os.path.join(DATA_DIR, "optimized_weights.json")


def get_weights_for_track(track_name):
  return load_weights_for_track(track_name, OPTIMIZED_WEIGHTS_PATH)


def update_homepage():
  files = [f for f in os.listdir(MEETINGS_DIR) if f.endswith(".html")]
  grouped_files = {}
  for f in files:
    country = "International"
    try:
      with open(
          os.path.join(MEETINGS_DIR, f), "r", encoding="utf-8"
      ) as file_obj:
        content = file_obj.read(500)
        if "META_COUNTRY" in content:
          match = re.search(r"META_COUNTRY:([^\s]+)", content)
          if match:
            country = match.group(1).strip()
    except:
      pass
    if "Aus" in f:
      country = "Australia"
    elif "USA" in f:
      country = "USA"
    elif "UK" in f:
      country = "UK"

    if country not in grouped_files:
      grouped_files[country] = []
    grouped_files[country].append(f)

  logo_src, _ = get_base64_logo()
  logo_html = (
      f'<img src="{logo_src}" class="logo">'
      if logo_src
      else '<span style="font-size:3rem; margin-right:20px;">🏇</span>'
  )

  html = f"""<!DOCTYPE html><html lang="en"><head><title>Exacta AI</title><meta name="viewport" content="width=device-width, initial-scale=1"><style>
    body {{ margin: 0; font-family: 'Segoe UI', sans-serif; background: #f8fafc; color: #333; }}
    .container {{ max-width: 1000px; margin: 0 auto; padding: 20px; }}
    .header {{ display: flex; align-items: center; border-bottom: 4px solid #003366; padding-bottom: 20px; margin-bottom: 20px; background: #fff; padding: 20px; }}
    .logo {{ max-height: 80px; margin-right: 20px; }}
    .header-info h1 {{ margin: 0; font-size: 2.5rem; color: #003366; text-transform: uppercase; font-weight: 800; }}
    .header-info .meta {{ color: #64748b; font-weight: 600; margin-top: 5px; font-size: 1.1rem; }}
    .section-title {{ border-bottom: 3px solid #ff6b00; padding-bottom: 10px; margin: 40px 0 20px 0; font-size: 1.5rem; color: #003366; font-weight: 700; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 20px; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; overflow: hidden; text-decoration: none; color: #333; display: block;
    box-shadow: 0 2px 4px rgba(0,0,0,0.05); transition: transform 0.2s; }}
    .card:hover {{ transform: translateY(-3px); border-color: #ff6b00; }}
    .card-body {{ padding: 20px; }}
    .track-name {{ font-size: 1.2rem; font-weight: 700; color: #0f172a; display: block; }}
    .status {{ color: #ff6b00; font-size: 0.8rem; font-weight: 700; margin-top: 10px; display: block; text-transform: uppercase; }}
    </style></head><body>
    <div class="header">{logo_html}<div class="header-info"><h1>Race Intelligence</h1><div class="meta">Professional Handicapping Database</div></div></div>
    <div class="container">"""

  for key in grouped_files.keys():
    html += f'<div class="section-title">{key} Racing</div><div class="grid">'
    for f in sorted(grouped_files[key], reverse=True):
      display_name = f.replace(".html", "").replace("_", " ")
      html += f'<a href="meetings/{f}" class="card"><div class="card-body"><span class="track-name">{display_name}</span><span class="status">● View Form</span></div></a>'
    html += "</div>"
  html += "</div></body></html>"
  index_path = os.path.join(DOCS_DIR, "index.html")
  # Avoid fighting OneDrive sync when index.html is already up to date
  try:
    if os.path.exists(index_path):
      with open(index_path, "r", encoding="utf-8") as existing_f:
        if existing_f.read() == html:
          return
  except OSError:
    pass

  # Write safely with retries (handles transient Windows OneDrive sync locks / Errno 22)
  tmp_path = os.path.join(DOCS_DIR, ".index.html.tmp")
  last_err = None
  for attempt in range(3):
    try:
      with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(html)
      os.replace(tmp_path, index_path)
      return
    except OSError as exc:
      last_err = exc
      try:
        with open(index_path, "w", encoding="utf-8") as f:
          f.write(html)
        return
      except OSError as exc2:
        last_err = exc2
        time.sleep(0.35 * (attempt + 1))
  # Non-fatal fallback: never crash the Streamlit app because of a OneDrive sync lock
  if last_err:
    try:
      st.sidebar.warning(f"OneDrive temporarily locked docs/index.html ({last_err}). Will retry on Save & Publish.")
    except Exception:
      pass


CLEAN_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; font-size: 14px; color: #0f172a; margin: 0; background: #f4f7f6; padding-top: 65px; }
* { box-sizing: border-box; }
.sidebar, .sidebar-title, .sidebar-links, .side-link, .mobile-nav, .back-home, .top-nav { display: none !important; }
.main-content { margin: 0 auto; padding: 20px; max-width: 1050px; }
.header { display: flex; align-items: center; justify-content: space-between; border-bottom: 4px solid #10b981; padding: 16px 20px; margin-bottom: 20px; background: #003366; color: #ffffff; border-radius: 12px; box-shadow: 0 4px 12px rgba(0,51,102,0.15); }
.header-branding { display: flex; align-items: center; flex: 1; }
.logo { max-height: 68px; margin-right: 15px; width: auto; background: #ffffff; padding: 4px; border-radius: 8px; box-shadow: 0 2px 6px rgba(0,0,0,0.1); }
.header-info h1 { margin: 0; font-size: 1.9rem; color: #ffffff; text-transform: uppercase; font-weight: 900; letter-spacing: -0.02em; line-height: 1.1; }
.meta { color: #a7f3d0; font-weight: 700; margin-top: 6px; font-size: 0.9rem; }
.header-tools { display: flex; gap: 10px; align-items: center; }
.print-btn { background: #10b981; border: none; color: #ffffff; padding: 8px 16px; cursor: pointer; font-weight: 800; border-radius: 6px; display: inline-flex; align-items: center; gap: 6px; text-transform: uppercase; font-size: 0.85rem; }
.print-btn:hover { background: #059669; }
.btn-home { background: rgba(255,255,255,0.15); border: 1px solid rgba(255,255,255,0.3); color: #ffffff; padding: 8px 14px; cursor: pointer; font-weight: 700; border-radius: 6px; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; font-size: 0.85rem; }
.btn-home:hover { background: rgba(255,255,255,0.25); }
.nav-bar { position: fixed; top: 0; left: 0; right: 0; background: #003366; padding: 10px 20px; z-index: 1000; display: flex; align-items: center; overflow-x: auto; white-space: nowrap; box-shadow: 0 2px 10px rgba(0,0,0,0.15); border-bottom: 2px solid #10b981; }
.nav-label { font-weight: 800; color: #ffffff; margin-right: 18px; font-size: 0.95rem; letter-spacing: 0.05em; text-transform: uppercase; }
.nav-btn { background: rgba(255,255,255,0.12); color: #ffffff; padding: 7px 14px; text-decoration: none; border-radius: 6px; font-weight: 700; font-size: 0.85rem; margin-right: 8px; transition: all 0.2s; border: 1px solid rgba(255,255,255,0.2); }
.nav-btn:hover, .nav-btn.active { background: #10b981; color: #ffffff; border-color: #10b981; }
.race-section { margin-bottom: 25px; border: 1px solid #e2e8f0; background: #ffffff; border-radius: 12px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.04); scroll-margin-top: 80px; }
.race-header { background: #003366; border-bottom: 4px solid #10b981; padding: 12px 20px; display: flex; justify-content: space-between; align-items: center; font-weight: 900; color: #ffffff; font-size: 1.15rem; }
.picks-grid { display: flex; gap: 12px; padding: 16px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; }
.pick-box { flex: 1; background: #ffffff; padding: 12px; border: 1px solid #cbd5e1; border-top: 4px solid #94a3b8; border-radius: 8px; }
.panel-best { border-top-color: #10b981; background-color: #ecfdf5; border-color: #a7f3d0; } /* Mint Green Accent for Best Bets / Solo Locks */
.panel-top { border-top-color: #003366; background-color: #f1f5f9; }
.panel-danger { border-top-color: #f87171; background-color: #fff5f5; border-color: #fca5a5; color: #991b1b; } /* Lighter, Friendly Soft Rose Danger Accent */
.table-container { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; margin-top: 0; min-width: 500px; }
th { background: #003366; text-align: left; padding: 10px 12px; font-size: 0.85rem; color: #ffffff; font-weight: 800; text-transform: uppercase; }
td { padding: 10px 12px; border-bottom: 1px solid #e2e8f0; font-size: 0.95rem; }
.row-top { background: #d1fae5; font-weight: 800; color: #065f46; } /* Mint Green Row for Top Pick */
.exacta-box { margin: 16px; padding: 12px 16px; background: #f8fafc; border-left: 4px solid #003366; border-radius: 6px; font-size: 0.95rem; }
.exacta-gold { background: #ecfdf5; border-left-color: #10b981; font-weight: 700; color: #065f46; }
@media (max-width: 768px) {
.main-content { padding: 10px; }
.header { flex-direction: column; text-align: center; gap: 12px; padding: 15px; }
.picks-grid { flex-direction: column; }
}
@media print {
.nav-bar, .print-btn, .btn-home { display: none !important; }
body { padding-top: 0; background: white; }
.race-section { break-inside: avoid; border: 1px solid #ccc; box-shadow: none; }
}
"""


def generate_meeting_html(data, region_override, is_preview_mode=False):
  country = data.get("meta", {}).get("jurisdiction", region_override)
  track_name = data.get("meta", {}).get("track", "Unknown Track")
  track_date = data.get("meta", {}).get("date", "Unknown Date")
  track_cond = data.get("meta", {}).get("track_condition", "Standard")

  logo_src, _ = get_base64_logo()
  logo_html = (
      f'<img src="{logo_src}" class="logo">'
      if logo_src
      else '<span style="font-size:2rem; margin-right:15px;">🏇</span>'
  )

  best_bets = []
  for r in data.get("races", []):
    selections = r.get("selections", [])
    if len(selections) >= 2:
      top_score = float(selections[0].get("rating", 0))
      runner_2_score = float(selections[1].get("rating", 0))
      gap = top_score - runner_2_score
      
      # Best Bet Rule: Gap >= 3.0 points
      is_best_bet = gap >= 3.0
      
      top_pick = selections[0]
      if is_valid_pick(top_pick) and is_best_bet:
        flame_label = f"🔥 BEST BET (+{gap:.1f} Gap)" if gap < 5.0 else f"🔥🔥 SOLO LOCK (+{gap:.1f} Gap)"
        best_bets.append({
            "race": r.get("number"),
            "horse": f"#{top_pick.get('number')} {top_pick.get('name')}",
            "reason": top_pick.get("reason", "")[:100] + "...",
            "flame": flame_label
        })

  best_bets_html = ""
  if best_bets:
    best_bets_html = (
        '<div class="prime-bets" style="background:#fffbeb; border:2px solid'
        ' #fbbf24; padding:15px; margin-bottom:20px; border-radius:8px;"><h2'
        ' style="margin-top:0; color:#b45309; font-size:1.2rem; display:flex;'
        ' align-items:center;">🔥 <span style="margin-left:8px">PRIME'
        ' BETS & LOCKS</span></h2><div style="display:grid;'
        ' grid-template-columns:repeat(auto-fit, minmax(200px, 1fr));'
        ' gap:15px;">'
    )
    for bb in best_bets[:4]:
      best_bets_html += (
          f'<div><div style="font-weight:bold; font-size:1.1em; color:#b45309;">R{bb["race"]}:'
          f' {bb["horse"]} ({bb["flame"]})</div><div style="font-size:0.9em;'
          f' color:#475569;">{bb["reason"]}</div></div>'
      )
    best_bets_html += "</div></div>"

  nav_links = ""
  for r in data.get("races", []):
    r_num = r.get("number", "0")
    nav_links += f'<a href="#race-{r_num}" class="nav-btn">Race {r_num}</a>'

  if data.get("daily_doubles"):
    nav_links += '<a href="#daily-doubles" class="nav-btn" style="background:#ff6b00; border-color:#ff6b00;">🎟️ Daily Doubles</a>'

  html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>{track_name}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>{CLEAN_CSS}</style></head><body>
    <div class="nav-bar"><span class="nav-label">{track_name}</span>{nav_links}</div>
    <div class="main-content">
    <div class="header">
    <div class="header-branding">{logo_html}<div class="header-info"><h1>{track_name}</h1><div class="meta">{track_date} • {track_cond}</div></div></div>
    <div class="header-tools"><a href="../index.html" class="btn-home">🏠 Dashboard</a><button onclick="window.print()" class="print-btn">🖨️ PRINT</button></div>
    </div>
    {best_bets_html}"""

  for r in data.get("races", []):
    r_num = r.get("number", "?")
    confidence = str(r.get("confidence_level", ""))
    surface = str(r.get("surface", ""))
    if surface:
      surface = f" ({surface})"

    selections = r.get("selections", [])
    top = selections[0] if len(selections) > 0 else {}
    top_name = top.get("name", "N/A")
    
    # Calculate Rating Gap
    top_score = float(top.get("rating", 0)) if top else 0.0
    r2_score = float(selections[1].get("rating", 0)) if len(selections) > 1 else 0.0
    gap = top_score - r2_score
    
    # +3.0 Gap = Best Bet (Yellow Card)
    is_best_bet = gap >= 3.0

    if is_best_bet:
      top_class = "panel-best"  # Yellow Background Card (#fffbeb)
      top_label = f"🔥🔥 SOLO LOCK (+{gap:.1f} Gap)" if gap >= 5.0 else f"🔥 BEST BET (+{gap:.1f} Gap)"
    else:
      top_class = "panel-top"   # Standard Blue Card
      top_label = "🏁 TOP PICK"

    dang = r.get("danger_horse") or {}
    show_danger = is_valid_pick(dang)

    exotic_data = r.get("exotic_strategy", {})
    if isinstance(exotic_data, dict):
      exacta_strat = exotic_data.get("strategy", "")
      if not exacta_strat:
        exacta_strat = exotic_data.get("exacta", "")
    elif isinstance(exotic_data, str):
      exacta_strat = exotic_data
    else:
      exacta_strat = "No exotic strategy provided."

    exacta_class = (
        "exacta-gold" if is_best_bet and len(exacta_strat) > 3 else "exacta-box"
    )

    pace_summary = (r.get("pace_map") or {}).get("summary", "")
    risk_note = str(r.get("why_top_pick_could_lose", "") or "").strip()

    html += f"""<div id="race-{r_num}" class="race-section">
        <div class="race-header"><div>RACE {r_num} - {r.get('distance','')}{surface}</div><div style="font-size:0.9em; opacity:0.8">{confidence}</div></div>"""

    if pace_summary:
      html += f"""<div style="padding:8px 20px; background:#eff6ff; border-bottom:1px solid #bfdbfe; font-size:0.88rem; color:#1e3a8a; font-weight:700;">⏱️ PACE MAP: {pace_summary}</div>"""

    if r.get("live_odds_at"):
      late = ", ".join(f"#{h['number']} {h['name']}" for h in r.get("late_scratches", []))
      html += f"""<div style="padding:8px 20px; background:#ecfdf5; border-bottom:1px solid #a7f3d0; font-size:0.88rem; color:#065f46; font-weight:700;">📡 Value uses the odds at {r['live_odds_at']}{f'. Scratched since the analysis: {late}' if late else ''}</div>"""

    html += f"""
        <div class="picks-grid">
        <div class="pick-box {top_class}"><b>{top_label}: #{top.get('number','')} {top_name}</b><br><small>{top.get('reason','')}</small></div>"""

    if show_danger:
      html += f"""<div class="pick-box panel-danger"><b>⚠️ DANGER: #{dang.get('number','')} {dang.get('name','')}</b><br><small>{dang.get('reason','')}</small></div>"""

    html += f"""</div><div class="table-container"><table><thead><tr><th>#</th><th>Horse</th><th>Rating / Fair Odds</th><th>Reasoning / Notes</th></tr></thead><tbody>"""

    for s in selections[:4]:
      style = (
          ' class="row-top"'
          if str(s.get("number")) == str(top.get("number"))
          else ""
      )
      rat_val = s.get("rating", "")
      win_p = s.get("win_prob")
      fair_o = s.get("fair_odds", "")
      ml_o = s.get("ml_odds", "")
      val_tag = s.get("value_tag", "")
      rating_cell = f"<b>{rat_val}</b>"
      if win_p:
        rating_cell += f"<br><small>{win_p:.0f}% | Fair {fair_o}</small>"
      if ml_o:
        live_o = s.get("live_odds")
        rating_cell += f"<br><small>{f'ML: {ml_o}<br>Now: {live_o}' if live_o else f'ML: {ml_o}'}" + (f" ({val_tag})" if val_tag and val_tag != "Fair Price" else "") + "</small>"
      html += f"<tr{style}><td>{s.get('number')}</td><td>{s.get('name')}</td><td>{rating_cell}</td><td>{s.get('reason')}</td></tr>"

    if risk_note:
      html += f"""</tbody></table></div><div style="margin:10px 16px 0 16px; padding:8px 14px; background:#fefce8; border-left:4px solid #eab308; border-radius:6px; font-size:0.88rem; color:#713f12;"><b>🔍 DEVIL'S ADVOCATE RISK CHECK:</b> {risk_note}</div>"""
      if len(exacta_strat) > 3:
        html += f"""<div class="{exacta_class}"><b>BETTING STRATEGY:</b> {exacta_strat}</div></div>"""
      else:
        html += "</div>"
    elif len(exacta_strat) > 3:
      html += f"""</tbody></table></div><div class="{exacta_class}"><b>BETTING STRATEGY:</b> {exacta_strat}</div></div>"""
    else:
      html += "</tbody></table></div></div>"

  if data.get("daily_doubles"):
    html += '<div id="daily-doubles" class="race-section" style="padding:20px; background:#fff; border-top:4px solid #003366;"><h2 style="color:#003366; margin-top:0; display:flex; align-items:center;">🎟️ <span style="margin-left:8px">RECOMMENDED DAILY DOUBLE PLAYS</span></h2>'
    for dd in data["daily_doubles"]:
      html += f'<div style="background:#f8fafc; border-left:4px solid #ff6b00; padding:12px 18px; margin-bottom:10px; border-radius:6px; font-weight:600; font-size:1rem; color:#1e293b;">{dd}</div>'
    html += "</div>"

  html += "</div></div></body></html>"
  return html


# Only generate docs/index.html on startup if missing; otherwise refreshed on Save & Publish
if not os.path.exists(os.path.join(DOCS_DIR, "index.html")):
  update_homepage()

# --- SIDEBAR UI ---
st.sidebar.header("⚙️ Settings")

default_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
try:
  if "GEMINI_API_KEY" in st.secrets:
    default_key = st.secrets["GEMINI_API_KEY"]
  elif "GOOGLE_API_KEY" in st.secrets:
    default_key = st.secrets["GOOGLE_API_KEY"]
except:
  pass

if cloud_mode.IS_CLOUD:
  # Never sent to the browser; it only lives in the host's secrets.
  api_key = cloud_mode.clean_key(default_key)
  if not api_key:
    st.sidebar.error("Add GEMINI_API_KEY to this app's Secrets.")
else:
  api_key = st.sidebar.text_input(
      "Gemini API Key", value=default_key, type="password"
  ).strip()

if api_key:
  os.environ["GOOGLE_API_KEY"] = api_key
  os.environ["GEMINI_API_KEY"] = api_key
  genai.configure(api_key=api_key)

st.sidebar.markdown("---")
if not cloud_mode.IS_CLOUD:
  st.sidebar.header("🚀 GitHub & Vercel Deploy")
if not cloud_mode.IS_CLOUD and st.sidebar.button("🚀 PUSH NEW CARDS TO VERCEL"):
  st.sidebar.info("Bundling static cards and pushing to GitHub...")
  try:
    script_path = os.path.join(BASE_DIR, "update_and_push.ps1")
    result = subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", script_path], capture_output=True, text=True)
    if result.returncode == 0:
      st.sidebar.success("🚀 SUCCESS! Cards pushed to GitHub & Vercel!")
    else:
      st.sidebar.warning(f"Push notice: {result.stderr[:200]}")
  except Exception as e:
    st.sidebar.error(f"Deploy error: {e}")

st.sidebar.markdown("---")
st.sidebar.subheader("🤖 Dual-Engine AI Pipeline")

available_models_meta = []
models_fetch_error = None
if api_key:
  key_fp = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
  col_m1, col_m2 = st.sidebar.columns([2, 1])
  with col_m2:
    if st.button("🔄 Refresh", key="refresh_models_btn", help="Re-query Google API for all available models on your key"):
      cached_fetch_models.clear()
      st.rerun()
  available_models_meta, models_fetch_error = cached_fetch_models(key_fp, api_key)
  with col_m1:
    if available_models_meta:
      st.caption(f"✅ **{len(available_models_meta)} models** available on your API key")
    elif models_fetch_error:
      st.caption("⚠️ Could not list models (using defaults)")
else:
  st.sidebar.caption("🔑 Enter your API key above to load all available models.")

show_all_endpoints = st.sidebar.checkbox(
    "Include specialized/TTS/image endpoints",
    value=False,
    help="Unchecked hides audio/TTS/image-only endpoints; check to show literally every generateContent model on your API key.",
)

if available_models_meta:
  if show_all_endpoints:
    filtered_meta = available_models_meta
  else:
    filtered_meta = [
        m for m in available_models_meta
        if not any(tag in m["id"].lower() for tag in ["tts", "image-generation", "-image", "audio", "robotics", "computer-use"])
    ] or available_models_meta
  models_by_id = {m["id"]: m for m in filtered_meta}
  all_model_ids = [m["id"] for m in filtered_meta]
  default_parser = pick_default_parser_model(all_model_ids)
  default_handicapper = pick_default_handicapper_model(all_model_ids)
  parser_model_options = all_model_ids
  model_options = all_model_ids
else:
  models_by_id = {}
  all_model_ids = []
  parser_model_options = list(FALLBACK_PARSER_MODELS)
  model_options = list(FALLBACK_HANDICAPPER_MODELS)
  default_parser = parser_model_options[0]
  default_handicapper = model_options[0]

# Auto-apply ideal defaults whenever the API key or available model list changes
active_catalog_sig = f"{hashlib.sha256((api_key or '').encode('utf-8')).hexdigest()[:10]}:{default_parser}:{default_handicapper}"
if st.session_state.get("_ideal_model_sig") != active_catalog_sig:
  st.session_state["sidebar_parser_model"] = default_parser
  st.session_state["sidebar_target_model"] = default_handicapper
  st.session_state["_ideal_model_sig"] = active_catalog_sig

# Ensure stored selections remain valid if the toggle changes
if st.session_state.get("sidebar_parser_model") not in parser_model_options:
  st.session_state["sidebar_parser_model"] = default_parser
if st.session_state.get("sidebar_target_model") not in model_options:
  st.session_state["sidebar_target_model"] = default_handicapper

st.sidebar.caption(f"✨ **Ideal Setup:** `{default_parser}` (Parse) ➔ `{default_handicapper}` (Handicap)")

parser_model = st.sidebar.selectbox(
    "📄 PDF Parser Model (Fast Extraction)",
    parser_model_options,
    format_func=lambda mid: format_model_label(mid, models_by_id),
    key="sidebar_parser_model",
)
target_model = st.sidebar.selectbox(
    "🧠 Handicapping Model (Deep Analysis)",
    model_options,
    format_func=lambda mid: format_model_label(mid, models_by_id),
    key="sidebar_target_model",
)
if parser_model != default_parser or target_model != default_handicapper:
  if st.sidebar.button("✨ Reset to Ideal Setup", key="reset_ideal_models_btn"):
    st.session_state["sidebar_parser_model"] = default_parser
    st.session_state["sidebar_target_model"] = default_handicapper
    st.rerun()
if st.sidebar.checkbox("Type a Custom Model Name?"):
  target_model = st.sidebar.text_input(
      "Handicapping Model Name", value=target_model
  ).strip()

if models_fetch_error and api_key:
  with st.sidebar.expander("⚠️ Model list warning"):
    st.caption(cloud_mode.hide_keys(models_fetch_error))

creativity_temp = st.sidebar.slider(
    "Creativity (Temperature)",
    0.0,
    1.0,
    0.15,
    0.05,
    help="Lower temperature (0.0 - 0.2) produces more disciplined, repeatable quantitative ratings.",
)
enable_devils_advocate = st.sidebar.checkbox(
    "🔍 2nd-Pass Devil's Advocate Audit",
    value=False,
    help="Runs a fast adversarial critique pass on every race to catch bounce risks, pace traps, false favorites, and inflated Solo Locks.",
)
manual_races_input = st.sidebar.number_input(
    "Total Races (0 = Auto-detect)",
    min_value=0,
    max_value=20,
    value=0,
    help="Set to 13, 14, etc. to manually override race count.",
)

# --- TRACK DB LOADER ---
track_catalog = load_track_catalog()

key_problem = cloud_mode.key_problem(api_key, models_fetch_error) if cloud_mode.IS_CLOUD else None
if key_problem:
  st.error(f"🔑 {key_problem}")

# Phones hide the sidebar, and the first track in the list would be used unnoticed
meeting_box = st.container() if cloud_mode.IS_CLOUD else st.sidebar
if track_catalog:
  meeting_box.markdown("### 🏟️ Meeting Selection")

  categories = sorted(list(track_catalog.keys()))
  selected_category = meeting_box.selectbox(
      "Category", categories, key="app_cat_select"
  )

  regions_in_cat = sorted(list(track_catalog[selected_category].keys()))
  selected_region = meeting_box.selectbox(
      "Region", regions_in_cat, key="app_reg_select"
  )

  tracks_in_region = track_catalog[selected_category][selected_region]
  selected_track = meeting_box.selectbox(
      "Track", tracks_in_region, key="app_track_select"
  )

  current_track_profile = find_track_data(selected_track)
  active_weights = get_weights_for_track(selected_track)

  st.sidebar.success(f"Loaded: {selected_track}")
else:
  st.sidebar.warning("No track files found in the 'tracks/' folder.")
  selected_category = "Thoroughbred"
  selected_region = "USA"
  selected_track = "Saratoga"
  current_track_profile = {}
  active_weights = get_weights_for_track(selected_track)

# ==========================================
# APP ROUTING (TABS)
# ==========================================
tab_handicap, tab_analytics, tab_results = st.tabs([
    "🏇 Handicapping Engine",
    "📈 Performance Analytics",
    "📝 Input Results",
])


# ==========================================
# TAB 1: HANDICAPPING ENGINE
# ==========================================
with tab_handicap:
  st.title(f"🏆 Exacta AI: {selected_track}")
  uploaded_file = st.file_uploader(f"Upload {selected_region} PDF", type="pdf")

  col_cond1, col_cond2, col_cond3 = st.columns([2, 2, 1])
  with col_cond1:
    selected_going = st.selectbox(
        "🌧️ Track Condition / Going",
        [
            "Auto-Detect from PDF",
            "Fast / Firm / Good 3-4",
            "Good / Good to Soft / Soft 5-6",
            "Sloppy / Muddy / Sealed",
            "Soft 7 / Heavy 8-10",
            "Synthetic / All-Weather",
        ],
        index=0,
        key="tab1_going_select",
    )
  with col_cond2:
    live_card_bias = st.selectbox(
        "🧭 Live Observed Card Bias",
        [
            "None / Neutral",
            "Speed / Inside Rail Dominating",
            "Outside / Closers Dominating",
            "Portable Rail Out 6m+",
        ],
        index=0,
        key="tab1_live_bias_select",
        help="Update mid-card if early races reveal a strong rail, speed, or closer bias.",
    )
  with col_cond3:
    st.markdown("<div style='height:28px'></div>", unsafe_allow_html=True)
    off_turf_toggle = st.checkbox(
        "🚫 Off Turf",
        value=False,
        key="tab1_ott_toggle",
        help="Check when turf races are moved to the dirt or all-weather track.",
    )

  # Races the program doesn't mark look the same on dirt and on all-weather, so the app
  # must be told which it is rather than let Gemini guess.
  printed_surfaces, program_date = printed_race_surfaces(uploaded_file.getvalue()) if uploaded_file else ({}, None)
  unmarked_races = [r for r, s in printed_surfaces.items() if not s]
  track_surfaces = non_turf_surfaces(current_track_profile)
  main_surface, all_weather_races, surface_missing = "", [], False
  if track_surfaces == {DIRT, ALL_WEATHER} and uploaded_file and (unmarked_races or not printed_surfaces):
    expected = scheduled_surface(current_track_profile, program_date or cloud_mode.today())
    if not expected and "Synthetic" in selected_going:
      expected = ALL_WEATHER
    surface_choices = [DIRT, ALL_WEATHER] + (["Some of each"] if unmarked_races else [])
    main_surface = st.selectbox(
        "🛤️ Surface for races not marked turf",
        surface_choices,
        index=surface_choices.index(expected) if expected else None,
        placeholder="Choose the surface",
        key=f"surface_{selected_track}_{program_date}_{expected}",
    ) or ""
    if main_surface == "Some of each":
      all_weather_races = st.multiselect(
          "All-weather races (the rest run on dirt)", unmarked_races, key=f"aw_races_{selected_track}_{program_date}"
      )
      main_surface = DIRT
      surface_missing = not all_weather_races
    elif unmarked_races:
      surface_missing = not main_surface
    if unmarked_races:
      st.caption(
          f"This program doesn't print the surface for {len(unmarked_races)} of its {len(printed_surfaces)} races."
          + (f" {selected_track} is scheduled to race on {expected.lower()} that day." if expected else "")
          + " Check it against the track's entries."
      )
  elif len(track_surfaces) == 1:
    main_surface = next(iter(track_surfaces)) if unmarked_races else ""
  elif unmarked_races and selected_region == "USA":
    main_surface = DIRT  # no US track without listed courses has an all-weather surface

  scratches = st.text_area(
      "📋 Scratchings / Updates (e.g., R1: 2, 5 | R3: #4 Horse Name)",
      height=75,
      help="You can also paste a track's whole changes page from Equibase.",
  )
  scratches_read = describe_scratches(parse_scratches_text(scratches))
  if scratches_read:
    st.caption(f"✅ Scratches read: {scratches_read}")
  elif scratches.strip():
    st.warning("No scratches were found in this text. If there should be some, type them like R1: 2, 5.")
  else:
    st.caption("No scratches entered.")

  if "html_content" not in st.session_state:
    st.session_state.html_content = None
  if "preview_html" not in st.session_state:
    st.session_state.preview_html = None
  if "report_filename" not in st.session_state:
    st.session_state.report_filename = None
  if "raw_response" not in st.session_state:
    st.session_state.raw_response = ""
  if "data_ready" not in st.session_state:
    st.session_state.data_ready = False
  if "json_data" not in st.session_state:
    st.session_state.json_data = None

  card_date = cloud_mode.today()
  pdf_name = f"card_{time.time_ns()}.pdf" if cloud_mode.IS_CLOUD else "current_card.pdf"

  # `ui` is `st` on the PC. In the cloud it is a background job, so nothing in
  # here may call `st` directly.
  def analyze_card(ui, one_call=False, model=None):
      handicapper = model or target_model
      with ui.spinner(
          f"🧠 Handicapping with {handicapper}, one call per race..."
          if one_call
          else f"⚡ Parsing PDF with {parser_model} ➔ 🧠 Handicapping with"
          f" {target_model} (Temp: {creativity_temp})..."
      ):
        try:
          temp_pdf_path = os.path.join(TEMP_DIR, pdf_name)
          with open(temp_pdf_path, "wb") as f:
            f.write(uploaded_file.getbuffer())

          import threading
          _remote_file_state = {"file": None, "lock": threading.Lock()}
          meter = gemini_api.Meter()

          def ask(model_name, payload, generation_config, system=None):
            """Sends one request and counts its cost. Returns the reply's text."""
            if one_call:
              return gemini_api.generate(
                  model_name, payload if isinstance(payload, list) else [payload], api_key, meter, system=system or "",
                  temperature=generation_config.get("temperature"),
                  max_output_tokens=max(32768, generation_config.get("max_output_tokens", 0)),  # thinking counts
              )
            model = genai.GenerativeModel(model_name, system_instruction=system, generation_config=generation_config)
            reply = model.generate_content(payload)
            meter.add_sdk(model_name, reply)
            return reply.text

          def get_remote_file():
            with _remote_file_state["lock"]:
              if _remote_file_state["file"] is None and os.path.getsize(temp_pdf_path) <= INLINE_PDF_LIMIT:
                # Sent with each request. genai.upload_file fails with Google's newer
                # "AQ." keys: its first step rejects them as "API key not valid".
                with open(temp_pdf_path, "rb") as pdf:
                  _remote_file_state["file"] = {"mime_type": "application/pdf", "data": pdf.read()}
              if _remote_file_state["file"] is None:
                if api_key.startswith("AQ."):
                  raise RuntimeError("This PDF is over 14 MB, too large to send with this type of Gemini key. Try a smaller file.")
                rf = genai.upload_file(temp_pdf_path, mime_type="application/pdf")
                upload_wait = 0
                while rf.state.name == "PROCESSING" and upload_wait < 30:
                  time.sleep(1)
                  upload_wait += 1
                  rf = genai.get_file(rf.name)
                if rf.state.name == "FAILED":
                  raise RuntimeError("Google AI File API failed to process the PDF program.")
                _remote_file_state["file"] = rf
              return _remote_file_state["file"]

          # --- DYNAMIC REGIONAL SYSTEM PROMPT RESOLVER ---
          system_file = choose_system_file(selected_category, selected_region, selected_track)
          logic_path = os.path.join(LOGIC_DIR, system_file)

          if os.path.exists(logic_path):
            with open(logic_path, "r", encoding="utf-8") as f:
              logic_content = f.read()
          else:
            fallback_path = os.path.join(LOGIC_DIR, "system_usa.md")
            if os.path.exists(fallback_path):
              with open(fallback_path, "r", encoding="utf-8") as f:
                logic_content = f.read()
            else:
              logic_content = (
                  "You are an elite Horse Racing AI Handicapper."
              )

          track_facts = (
              json.dumps(current_track_profile)
              if current_track_profile
              else "No historical bias data."
          )

          effective_going_note = (
              selected_going
              if selected_going != "Auto-Detect from PDF"
              else "Detect from PDF / race conditions"
          )
          is_global_off_turf = off_turf_toggle or any(
              k in scratches.lower() for k in ["off the turf", "off turf", "off-turf", "moved to dirt"]
          )
          off_turf_surface = resolve_race_surface(TURF, "", [], 0, current_track_profile, off_turf=True)
          if not is_global_off_turf:
            ott_note = "No (unless noted in scratches)"
          elif off_turf_surface == ALL_WEATHER:
            ott_note = "YES — ALL TURF RACES MOVED TO ALL-WEATHER (Re-evaluate using all-weather form first, then turf form, and prioritize MTO entrants!)"
          else:
            ott_note = "YES — ALL TURF RACES MOVED TO DIRT (Re-evaluate using dirt speed figures, dirt PPs, dirt-sire pedigree, and prioritize MTO entrants!)"

          def todays_surface(r_num, read_by_model=""):
            """The confirmed surface for a race, or "" when it was never confirmed."""
            printed = printed_surfaces.get(r_num)
            if printed is None and name_surface(read_by_model) == TURF:
              printed = TURF
            if printed is None and not main_surface:
              return ""
            return resolve_race_surface(
                printed, main_surface, all_weather_races, r_num, current_track_profile, off_turf=is_global_off_turf
            )

          # Harness programs print no race numbers on the past performance pages, so each race is
          # sent to Gemini as its own pages instead of the whole program.
          harness_program = read_harness_program(uploaded_file.getvalue()) if selected_category == "Harness" else {}

          def harness_gait(r_num):
            race_info = harness_program.get(r_num)
            return f"{race_info['distance']} {race_info['gait']}" if race_info else ""

          def harness_note(r_num):
            if selected_category != "Harness":
              return ""
            which = (
                f"The attached PDF holds only Race {r_num}, a {harness_gait(r_num)}. Its race number isn't printed on the page. "
                if r_num in harness_program
                else ""
            )
            post_note = (
                "Do not score post position in any pillar: the app adds this track's measured win rate for each post afterwards. "
                if current_track_profile.get("post_stats")
                else ""
            )
            return f"[HARNESS] {which}{post_note}{HARNESS_PROGRAM_KEY}"

          def race_pdf(r_num):
            """That race's pages alone when they are known, otherwise the whole program."""
            if r_num in harness_program:
              return {"mime_type": "application/pdf", "data": harness_program[r_num]["pdf"]}
            return get_remote_file()

          def surface_note(r_num):
            if selected_category == "Harness":
              return harness_gait(r_num) or "State today's gait, for example '1 Mile Pace' or '1 Mile Trot'. Never write 'Dirt'."
            surface = todays_surface(r_num)
            if not surface:
              return "Detect from PDF / race conditions"
            if r_num not in printed_surfaces:
              surface = f"{surface}, unless the program marks this race as turf"
            return f"{surface}. This is confirmed, so don't infer another surface. Use only the track profile notes for this surface."

          # --- 1. SYSTEM INSTRUCTION (Strict Persona, Anti-Double-Count & v8 6-Pillar Schema) ---
          system_instruction = f"""
                    You are an Elite Quantitative Horse Racing AI Handicapper & Feature Extraction Engine for ({selected_region}).
                    Your primary directive is to strictly evaluate speed figures, class par, post-scratch pace geometry, form cycles (including bounce risk), surface/distance proof, connections intent, and track biases using the master rules below.

                    [MASTER HANDICAPPING RULES - {system_file}]
                    {logic_content}

                    [TODAY'S TRACK BIAS & FACTS]
                    {track_facts}

                    [TODAY'S CONDITIONS, LIVE BIAS & SCRATCHES]
                    - Going / Track Condition: {effective_going_note}
                    - Off-The-Turf: {ott_note}
                    - Live Observed Card Bias: {live_card_bias}
                    - Official Scratches / Updates: {scratches if scratches.strip() else "No scratches provided."}

                    [CRITICAL ANTI-DOUBLE-COUNTING & CALIBRATION DIRECTIVE]
                    1. Score EVERY active runner across ALL 6 quantitative pillars on an honest 55-99 scale (65=weak, 75=average, 85=strong contender, 92+=rare standout):
                       - speed_score: Recent & comparable speed figures / Beyers / Timeform / sectionals normalized for track tier par.
                       - class_score: Class level, purse/grade par, and VALIDATED class drops (NEVER reward vulnerable MSW-to-MCL drops!).
                       - pace_fit_score: How well this horse's running style fits today's projected post-scratch pace & straight/rail geometry.
                       - form_cycle_score: Recency, layoff/1st-up/2nd-up pattern, progression vs peak-effort bounce risk, workouts, and gear changes.
                       - surface_distance_score: Proven form/pedigree at today's distance, surface, going/moisture, direction, and carried weight.
                       - connections_score: Contextual jockey/trainer/driver specialty fit & rider choice intent.
                    2. Our downstream Python engine computes deterministic post-scratch pace bonuses, trouble-trip upgrades, bounce penalties, track geometry, and value overlays. Do NOT artificially inflate ai_holistic_score by +10/+6 to manufacture fake Solo Locks — let genuine multi-pillar superiority create the gap!
                    3. ALWAYS extract each runner's morning_line_odds verbatim from the program (e.g. '5-2', '9/2', '$4.50') so Python can compute Fair Odds and Value Overlays.
                    4. Before finalizing scores, run an internal Devil's Advocate check and fill 'why_top_pick_could_lose' honestly (pace duel, bounce risk, distance limit, wide trip, class rise).

                    [STRICT OUTPUT SCHEMA]
                    Return ONLY a valid JSON array conforming strictly to this format. No Markdown, no prose text outside JSON. NEVER use double quotes inside string values (use single quotes).
                    [
                      {{
                        "race_number": 1,
                        "distance_surface": "7 Furlongs Dirt",
                        "track_condition": "Fast",
                        "confidence_level": "High",
                        "why_top_pick_could_lose": "Concise 1-sentence Devil's Advocate risk check on the #1 ranked horse.",
                        "suggested_wager": "Exacta Key 5 over 1, 2",
                        "contenders": [
                          {{
                            "program_number": "5",
                            "barrier": "5",
                            "horse_name": "Credit Risk",
                            "morning_line_odds": "5-2",
                            "handicapper_notes": "Concise evidence-backed notes citing speed figures, class move, pace map fit, and trip/bias angle.",
                            "features": {{
                              "speed_score": 89,
                              "class_score": 90,
                              "pace_fit_score": 88,
                              "form_cycle_score": 85,
                              "surface_distance_score": 87,
                              "connections_score": 84,
                              "ai_holistic_score": 88,
                              "running_style": "P",
                              "early_speed_pts": 5,
                              "class_drop_bonus_applied": true,
                              "pace_scenario_eval": "Standard",
                              "is_lone_speed": false,
                              "distance_transition": "Cutback",
                              "trouble_trip_grade": "None",
                              "trouble_trip": "None",
                              "bounce_risk": false,
                              "key_risk_flag": "None",
                              "is_danger_horse": false
                            }}
                          }}
                        ]
                      }}
                    ]
                    """

          # --- 2. FAST LOCAL PDF RACE SCANNER & SMART PAGE SLICER ---
          ui.info("🔍 Scanning PDF program to detect total races...")

          # Check Manual UI Override
          if manual_races_input and manual_races_input > 0:
            total_races = int(manual_races_input)
            ui.info(f"⚙️ Manual override set: **{total_races} Races**")
          elif harness_program:
            total_races = len(harness_program)
            ui.success(f"📋 Read **{total_races} harness races** from the program, each on its own.")
          else:
            total_races = None

            # Step 2A: Bulletproof Consecutive Sequence Text Scanner
            try:
              import fitz

              doc = fitz.open(temp_pdf_path)
              pdf_text = ""
              for page in doc:
                pdf_text += page.get_text() + "\n"
              doc.close()

              # Search for explicit race headers (Race 1, RACE 2, Race #3, R4)
              matches = re.findall(
                  r"\b(?:RACE|Race|RACE\s*#|Race\s*#)\s*(\d{1,2})\b", pdf_text
              )
              if not matches:
                matches = re.findall(r"\bR(\d{1,2})\b", pdf_text)
              if not matches:
                matches = re.findall(
                    r"(\d{1,2})(?:st|nd|rd|th)\s+Race", pdf_text, re.IGNORECASE
                )

              if matches:
                found_set = set(int(m) for m in matches if 1 <= int(m) <= 20)
                seq_max = 0
                for expected in range(1, 21):
                  if expected in found_set:
                    seq_max = expected
                  else:
                    break
                if seq_max >= 1:
                  total_races = seq_max
            except Exception:
              pass

            # Step 2B: Fast API Pre-Scan if local text detection failed (e.g. scanned image PDF)
            if not total_races or total_races < 1 or total_races > 20:
              detector_prompt = (
                  'Examine every page of the attached PDF program. List every race number present on the card starting from Race 1 (e.g. Race 1 through Race 8, Race 10, Race 13). What is the total count of sequential races? Respond ONLY with valid JSON: {"total_races": <integer>}'
              )
              try:
                rf_detect = get_remote_file()
                count_text = ask(
                    normalize_model_name(handicapper if one_call else parser_model, all_model_ids),
                    [detector_prompt, rf_detect],
                    {"response_mime_type": "application/json"},
                )
                count_json = json.loads(clean_json_string(count_text))
                total_races = int(count_json.get("total_races", 8))
              except Exception:
                total_races = 8

            # Safety bounds cap (1 to 20)
            if not total_races or total_races < 1 or total_races > 20:
              total_races = 8

            ui.success(f"📋 Detected **{total_races} Races** on today's card.")

          # Smart per-race PDF page slicer (eliminates cross-race hallucination & slashes token usage)
          race_page_slices = {} if harness_program else slice_pdf_pages_by_race(temp_pdf_path, total_races)
          if harness_program:
            pass
          elif race_page_slices:
            ui.caption(f"✂️ Smart PDF Slicer isolated **{len(race_page_slices)}/{total_races}** races cleanly (zero cross-race bleed).")
          else:
            # Scanned / non-sliceable PDF: pre-upload once before launching workers
            get_remote_file()

          # --- 3. DUAL-ENGINE PIPELINE (USER-SELECTED PARSER -> USER-SELECTED HANDICAPPER) ---
          import concurrent.futures

          active_parser_name = normalize_model_name(parser_model, all_model_ids)
          active_model_name = normalize_model_name(handicapper, all_model_ids)
          parser_fallback_chain = build_fallback_model_chain(active_parser_name, active_parser_name, all_model_ids)
          handicap_fallback_chain = (
              [active_model_name]
              if one_call
              else build_fallback_model_chain(active_model_name, active_parser_name, all_model_ids)
          )
          parser_max_tokens = recommended_max_output_tokens(active_parser_name, models_by_id)

          field_scratches = parse_scratches_text(scratches)

          def unwrap_and_normalize_race(raw_obj, expected_r_num):
            """Unwraps nested JSON structures and normalizes v8 6-pillar & legacy contender keys."""
            target = None
            if isinstance(raw_obj, list):
              for item in raw_obj:
                if isinstance(item, dict):
                  if str(item.get("race_number", "")) == str(expected_r_num):
                    target = item
                    break
              if not target and len(raw_obj) > 0 and isinstance(raw_obj[0], dict):
                target = raw_obj[0]
            elif isinstance(raw_obj, dict):
              for wrap_key in ["races", "data", "results", "card"]:
                if isinstance(raw_obj.get(wrap_key), list) and len(raw_obj[wrap_key]) > 0:
                  return unwrap_and_normalize_race(raw_obj[wrap_key], expected_r_num)
                elif isinstance(raw_obj.get(wrap_key), dict):
                  target = raw_obj[wrap_key]
                  break
              if not target and isinstance(raw_obj.get("race"), dict):
                target = raw_obj["race"]
              if not target:
                target = raw_obj

            if not isinstance(target, dict):
              return {"race_number": expected_r_num, "contenders": []}

            if not target.get("race_number"):
              target["race_number"] = expected_r_num

            if not target.get("distance_surface"):
              dist_part = str(target.get("distance", ""))
              surf_part = str(target.get("surface", ""))
              target["distance_surface"] = f"{dist_part} {surf_part}".strip() or "Standard"

            contenders_list = target.get("contenders")
            if not isinstance(contenders_list, list) or len(contenders_list) == 0:
              for alt_k in ["selections", "runners", "horses", "entries", "field", "top_contenders"]:
                if isinstance(target.get(alt_k), list) and len(target[alt_k]) > 0:
                  contenders_list = target[alt_k]
                  break
            if not isinstance(contenders_list, list):
              contenders_list = []

            normalized_contenders = []
            for h in contenders_list:
              if not isinstance(h, dict):
                continue
              feats = h.get("features") if isinstance(h.get("features"), dict) else {}
              for fk in [
                  "speed_score",
                  "class_score",
                  "pace_fit_score",
                  "form_cycle_score",
                  "surface_distance_score",
                  "connections_score",
                  "ai_holistic_score",
                  "running_style",
                  "early_speed_pts",
                  "is_lone_speed",
                  "class_drop_bonus_applied",
                  "pace_scenario_eval",
                  "distance_transition",
                  "trouble_trip_grade",
                  "trouble_trip",
                  "bounce_risk",
                  "key_risk_flag",
                  "is_danger_horse",
              ]:
                if fk not in feats and fk in h:
                  feats[fk] = h[fk]
              if "ai_holistic_score" not in feats:
                feats["ai_holistic_score"] = h.get("rating", h.get("score", 80))

              ml_odds = str(
                  h.get("morning_line_odds", h.get("ml_odds", h.get("odds", feats.get("morning_line_odds", ""))))
                  or ""
              ).strip()

              normalized_contenders.append({
                  "program_number": str(
                      h.get("program_number", h.get("number", h.get("saddle_cloth", h.get("tab_no", h.get("post", "")))))
                  ).strip(),
                  "barrier": str(
                      h.get("barrier", h.get("post", h.get("draw", h.get("gate", h.get("program_number", "")))))
                  ).strip(),
                  "horse_name": str(
                      h.get("horse_name", h.get("name", h.get("horse", "Unknown")))
                  ).strip(),
                  "morning_line_odds": ml_odds,
                  "handicapper_notes": str(
                      h.get("handicapper_notes", h.get("notes", h.get("reason", h.get("analysis", "Contender."))))
                  ).strip(),
                  "features": feats,
              })

            target["contenders"] = normalized_contenders
            return target

          def parse_race_from_pdf(r_num):
            """Stage 1: Fast PDF extraction using sliced race text first, falling back to full PDF if scanned."""
            race_slice = race_page_slices.get(r_num)
            extract_prompt = f"""
            Extract ALL past performance and race card data for RACE {r_num} ONLY for {selected_track}.
            OFFICIAL SCRATCHES TO EXCLUDE: {scratches if scratches.strip() else "None"}
            Include:
            TODAY'S SURFACE: {surface_note(r_num)}
            {US_PROGRAM_KEY if printed_surfaces else ""}
            {harness_note(r_num)}
            1. Race {r_num} exact distance, surface, going/track condition, class/grade, purse, and race conditions.
            2. Every active (non-scratched) runner in the field: Program #, Post/Barrier, Horse Name, Morning Line Odds (verbatim), Jockey/Driver, Trainer, Weight/Claim/Medications/Gear changes.
            3. Running Style (E, P, S, C), early pace call positions, fractional/sectional splits, last 3-5 Speed Figures & Class Ratings (note any huge career-top spike for bounce risk!), class transitions, recent finishes, track/distance/wet/direction record, workouts/trials, and trouble-trip comment lines.
            List EVERY active runner in Race {r_num} so no horse is omitted.
            Begin your reply with one line naming every active runner, in exactly this format:
            RUNNERS: 1|Horse Name; 2|Horse Name; 3|Horse Name
            """
            # Try sliced text first (zero cross-race bleed, 5-10x faster); fallback to full remote_file if empty/scanned
            payloads = []
            if race_slice and len(race_slice.get("text", "")) >= 400:
              payloads.append([f"{extract_prompt}\n\n[RAW PROGRAM TEXT FOR RACE {r_num}]\n{race_slice['text']}"])
            payloads.append("PDF")

            for payload_item in payloads:
              req_payload = [extract_prompt, race_pdf(r_num)] if payload_item == "PDF" else payload_item
              for p_name in parser_fallback_chain[:2]:
                try:
                  p_text = ask(p_name, req_payload, {"temperature": 0.05, "max_output_tokens": parser_max_tokens})
                  if p_text and len(p_text.strip()) > 160:
                    return p_text.strip(), (payload_item != "PDF")
                except Exception:
                  time.sleep(1.0)
                  continue
            return "", False

          def run_devils_advocate_pass(race_num, candidate_race, parsed_sheet, model_name):
            """Optional 2nd-Pass Red-Team Audit: challenges the top pick for bounce risk, pace traps, and false favorites."""
            audit_prompt = f"""
            You are a ruthless Devil's Advocate Syndicate Handicapper auditing Race {race_num} at {selected_track}.
            Review the initial JSON handicapping output and the race sheet below.
            Check strictly for:
            1. Overconfident ratings / fake Solo Locks (top pick facing a speed duel, bounce after a huge career top, wide post trap, or unproven distance/surface).
            2. Hidden value threats or Grade A trouble-trip horses ranked too low.
            3. Any scratched runner accidentally included ({scratches if scratches.strip() else "None"}).
            4. Missing or wrong Morning Line odds.

            Adjust pillar scores (speed_score, class_score, pace_fit_score, form_cycle_score, surface_distance_score, connections_score, ai_holistic_score), bounce_risk, key_risk_flag, and 'why_top_pick_could_lose' if warranted.
            Return ONLY the updated JSON array matching the exact same schema.

            [INITIAL HANDICAP JSON]
            {json.dumps([candidate_race])}

            [PARSED RACE {race_num} SHEET]
            {parsed_sheet}
            """
            try:
              audit_tokens = recommended_max_output_tokens(model_name, models_by_id)
              a_text = ask(
                  model_name,
                  audit_prompt,
                  {
                      "response_mime_type": "application/json",
                      "temperature": max(0.05, creativity_temp),
                      "max_output_tokens": audit_tokens,
                  },
                  system=system_instruction,
              )
              if a_text:
                a_obj = json.loads(repair_json(clean_json_string(a_text)))
                audited = unwrap_and_normalize_race(a_obj, race_num)
                audited_list = audited.get("contenders", [])
                # The audit may re-score runners but must not drop any
                audited["race_number"] = race_num
                if len(audited_list) >= 2 and len(audited_list) >= len(candidate_race.get("contenders", [])):
                  return audited
            except Exception:
              pass
            return candidate_race

          def request_missing_runners(race_num, race, missing, sheet, model_name, say):
            """Asks once more for runners on the card that the first reply left out."""
            follow_up = f"""
            Race {race_num} at {selected_track}: your ratings left out these active runners: {"; ".join(missing)}.
            Score ONLY those runners, on the same scale as the runners already rated below.
            Return ONLY a JSON array with one race object in the same schema, whose 'contenders' holds just the missing runners.
            If the official scratches list one of them as scratched, leave that runner out.

            [ALREADY RATED]
            {json.dumps([race])}

            [RACE {race_num} PAST PERFORMANCES]
            {sheet}
            """
            try:
              f_text = ask(
                  model_name,
                  follow_up if sheet else [follow_up, race_pdf(race_num)],
                  {
                      "response_mime_type": "application/json",
                      "temperature": creativity_temp,
                      "max_output_tokens": recommended_max_output_tokens(model_name, models_by_id),
                  },
                  system=system_instruction,
              )
              f_obj = json.loads(repair_json(clean_json_string(f_text)))
              extra = unwrap_and_normalize_race(f_obj, race_num).get("contenders", [])
              wanted = [h for h in extra if not names_missing_from_text([h.get("horse_name", "")], " ".join(missing))]
              race["contenders"] = merge_contenders(race.get("contenders", []), wanted)
            except Exception as err:
              say(note=f"Race {race_num}: follow-up for missing runners failed ({cloud_mode.hide_keys(err)})")
            return race

          def rate_race(race_num, parsed_race_sheet, used_sliced_text, card_text, card_runners, say):
            """Scores one race. Returns (race, None) or (None, the last error). May run in a thread, so it never calls `ui`."""
            active_runners = find_missing_runners(card_runners, [], race_num, field_scratches)
            # With no list of runners to check against, ask for one in the same reply
            list_runners_note = (
                "7. ADD ONE MORE KEY to the race object, before 'contenders': \"runners_on_card\": \"1|Horse Name; 2|Horse Name\","
                " naming every runner printed for this race that isn't scratched."
                if one_call and not card_runners
                else ""
            )
            race_user_prompt = f"""
                        [TASK] Deeply handicap Race {race_num} ONLY for {selected_track}.
                        [TRACK PROFILE] {current_track_profile}
                        [TODAY'S GOING / CONDITION] {effective_going_note}
                        [TODAY'S SURFACE FOR RACE {race_num}] {surface_note(race_num)}
                        [OFF-THE-TURF] {ott_note}
                        {"[HOW TO READ PAST SURFACES] " + US_PROGRAM_KEY if printed_surfaces else ""}
                        {harness_note(race_num)}
                        [LIVE OBSERVED CARD BIAS] {live_card_bias}
                        [OFFICIAL SCRATCHES & UPDATES]
                        {scratches if scratches.strip() else "No scratches provided."}

                        [{"RACE " + str(race_num) + " PAST PERFORMANCES (Text copied from the program)" if one_call else "EXTRACTED RACE " + str(race_num) + " PAST PERFORMANCES (Parsed by " + active_parser_name + ")"}]
                        {parsed_race_sheet if parsed_race_sheet else "Inspect attached PDF directly for Race " + str(race_num)}

                        [CRITICAL HANDICAPPING DIRECTIVES FOR RACE {race_num}]
                            1. ANALYZE RACE {race_num} ONLY. Follow the regional rules in [MASTER HANDICAPPING RULES - {system_file}] strictly (never apply rules from other regions).
                            2. SCRATCHES ARE ABSOLUTE: Completely exclude scratched horses listed above BEFORE evaluating pace map and barriers.
                            3. MANDATORY FULL FIELD COVERAGE: Score EVERY active runner inside 'contenders', however large the field.{" The active runners are: " + "; ".join(active_runners) + ". Rate an emergency (number ending in e) only if it has gained a start." if active_runners else ""} NEVER return an empty 'contenders' array.
                            4. INCLUDE ALL 6 PILLAR SCORES (speed_score, class_score, pace_fit_score, form_cycle_score, surface_distance_score, connections_score) + morning_line_odds + canonical running_style ('E', 'P', 'S', 'C') + trouble_trip_grade ('None', 'Grade A', 'Grade B') + bounce_risk (true/false) + 'why_top_pick_could_lose'.
                            5. NO ARTIFICIAL SCORE INFLATION: Score each pillar honestly on 55-99. Python applies deterministic post-scratch pace bonuses, trouble-trip upgrades, bounce penalties, and track geometry — do NOT double-add +10/+6 on top!
                            6. STRICT STRING SANITIZATION: NEVER use double quotes (") inside text string fields like 'handicapper_notes'. Use single quotes (') or omit them.
                            {list_runners_note}
                        """

            # When Stage 1 extracted clean text from an isolated race slice, avoid sending 40 unrelated PDF pages!
            if used_sliced_text and len(parsed_race_sheet) >= 400:
              handicap_payload = [race_user_prompt]
            else:
              handicap_payload = [race_user_prompt, race_pdf(race_num)]

            normalized_race = None
            last_err = None
            ordered_models = handicap_fallback_chain

            for attempt in range(3):
              cur_model_name = ordered_models[min(attempt, len(ordered_models) - 1)]
              cur_max_tokens = recommended_max_output_tokens(cur_model_name, models_by_id)
              try:
                response_text = ask(
                    cur_model_name,
                    handicap_payload,
                    {
                        "response_mime_type": "application/json",
                        "temperature": creativity_temp,
                        "max_output_tokens": cur_max_tokens,
                    },
                    system=system_instruction,
                )
                if response_text:
                  json_str = clean_json_string(response_text)
                  try:
                    parsed_obj = json.loads(json_str)
                  except Exception:
                    try:
                      parsed_obj = json.loads(repair_json(json_str))
                    except Exception:
                      sanitized = re.sub(r"[\r\n\t]+", " ", json_str)
                      sanitized = re.sub(r",\s*([\]}])", r"\1", sanitized)
                      parsed_obj = json.loads(repair_json(sanitized))

                  candidate_race = unwrap_and_normalize_race(parsed_obj, race_num)
                  candidate_race["race_number"] = race_num  # only this race was asked for
                  if len(candidate_race.get("contenders", [])) >= 2:
                    if list_runners_note:
                      card_runners = list_card_runners("", f"RUNNERS: {candidate_race.get('runners_on_card', '')}")
                    # Field check, part 2: every active runner must be rated
                    missing = find_missing_runners(
                        card_runners, candidate_race["contenders"], race_num, field_scratches
                    )
                    if missing:
                      say(f"🔎 Race {race_num}: asking again for {len(missing)} missing runner(s)...")
                      candidate_race = request_missing_runners(
                          race_num, candidate_race, missing, card_text or parsed_race_sheet, cur_model_name, say
                      )
                    if enable_devils_advocate:
                      say(f"🔍 Devil's Advocate auditing Race {race_num} of {total_races}...")
                      candidate_race = run_devils_advocate_pass(
                          race_num, candidate_race, parsed_race_sheet, cur_model_name
                      )
                    candidate_race["missing_runners"] = find_missing_runners(
                        card_runners, candidate_race["contenders"], race_num, field_scratches
                    )
                    candidate_race["model_used"] = cur_model_name
                    normalized_race = candidate_race
                    break
                  else:
                    last_err = f"Model returned {len(candidate_race.get('contenders', []))} contenders on attempt {attempt + 1}"
                    # If text-only slice missed contenders, retry with full remote PDF
                    if len(handicap_payload) == 1:
                      handicap_payload = [race_user_prompt, get_remote_file()]
              except Exception as err:
                last_err = err
                err_str = str(err)
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
                  time.sleep(2.5 * (attempt + 1))
                else:
                  time.sleep(1.0)
            return normalized_race, last_err

          raw_extracted_data = []

          def keep_race(race_num, race, err):
            if race and len(race.get("contenders", [])) >= 1:
              raw_extracted_data.append(race)
            else:
              ui.error(f"⚠️ Error analyzing Race {race_num}: {cloud_mode.hide_keys(err)}")

          def rate_from_program(race_num, notes):
            """One call: the program's own text or pages go straight to the handicapping model."""
            card_text = race_page_slices.get(race_num, {}).get("text", "")
            if len(card_text) < 400:
              card_text = ""
            card_runners = (
                harness_program[race_num]["runners"] if race_num in harness_program else list_card_runners(card_text)
            )
            return rate_race(
                race_num, card_text, bool(card_text), card_text, card_runners,
                lambda text="", note="": notes.append(note) if note else None,
            )

          if one_call:
            if not race_page_slices and not harness_program:
              ui.warning("The races couldn't be separated in this PDF, so the whole program is sent for every race. This costs more.")
            progress_bar = ui.progress(0, text=f"🧠 {active_model_name} handicapping {total_races} races...")
            race_notes = {r_num: [] for r_num in range(1, total_races + 1)}
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=3)
            try:
              waiting = {executor.submit(rate_from_program, r_num, race_notes[r_num]): r_num for r_num in race_notes}
              finished = {}
              while waiting:
                done, _ = concurrent.futures.wait(waiting, timeout=2, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                  r_num = waiting.pop(future)
                  try:
                    finished[r_num] = future.result()
                  except Exception as err:
                    finished[r_num] = (None, err)
                # Also how a Stop from the phone gets through
                progress_bar.progress(
                    len(finished) / total_races,
                    text=f"🧠 {active_model_name}: {len(finished)} of {total_races} races done. Half-price requests can take a few minutes...",
                )
            finally:
              executor.shutdown(wait=False, cancel_futures=True)  # don't pay for races nobody is waiting for
            for r_num in sorted(finished):
              for note in race_notes[r_num]:
                ui.caption(note)
              keep_race(r_num, *finished[r_num])
            progress_bar.empty()
          else:
            # Stage 1: Launch controlled 2-worker PDF parsing (avoids 429 burst throttling)
            progress_bar = ui.progress(
                0,
                text=f"⚡ Stage 1: {active_parser_name} parsing {total_races} races from PDF...",
            )

            executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            parse_futures = {
                r_num: executor.submit(parse_race_from_pdf, r_num)
                for r_num in range(1, total_races + 1)
            }

            # Stage 2: Deep Race-by-Race Handicapping with user-selected model
            for race_num in range(1, total_races + 1):
              progress_bar.progress(
                  (race_num - 0.5) / total_races,
                  text=(
                      f"📄 {active_parser_name} extracting Race {race_num} of"
                      f" {total_races}..."
                  ),
              )
              try:
                parsed_race_sheet, used_sliced_text = parse_futures[race_num].result(timeout=75)
              except Exception:
                parsed_race_sheet, used_sliced_text = "", False

              # Field check, part 1: the sheet must cover every runner printed on the card.
              # If the parser dropped any, give the handicapper the full card text instead.
              card_text = race_page_slices.get(race_num, {}).get("text", "")
              card_runners = (
                  harness_program[race_num]["runners"]
                  if race_num in harness_program
                  else list_card_runners(card_text, parsed_race_sheet)
              )
              active_runners = find_missing_runners(card_runners, [], race_num, field_scratches)
              if card_text and (
                  len(parsed_race_sheet) < 400
                  or names_missing_from_text(active_runners, parsed_race_sheet)
              ):
                parsed_race_sheet, used_sliced_text = card_text, True

              progress_bar.progress(
                  race_num / total_races,
                  text=(
                      f"🧠 {active_model_name} handicapping Race {race_num} of"
                      f" {total_races}..."
                  ),
              )

              def say(text="", note="", at=race_num / total_races):
                if note:
                  ui.caption(note)
                else:
                  progress_bar.progress(at, text=text)

              keep_race(
                  race_num, *rate_race(race_num, parsed_race_sheet, used_sliced_text, card_text, card_runners, say)
              )

            executor.shutdown(wait=False)
            progress_bar.empty()

          # --- 4. CALIBRATED TRACK WEIGHTS & DETERMINISTIC QUANT ENGINE ---
          track_weights = get_weights_for_track(selected_track)
          parsed_scratches = field_scratches

          # Resolve real track condition for card metadata
          detected_conds = [
              str(r.get("track_condition", "")).strip()
              for r in raw_extracted_data
              if str(r.get("track_condition", "")).strip()
          ]
          resolved_track_cond = (
              selected_going
              if selected_going != "Auto-Detect from PDF"
              else (detected_conds[0] if detected_conds else "Standard")
          )
          if off_turf_toggle and "off turf" not in resolved_track_cond.lower():
            resolved_track_cond = f"{resolved_track_cond} (Off Turf)"

          # --- 5. POST-PROCESSING MASTER ACCUMULATOR ---
          data = {
              "meta": {
                  "track": (
                      selected_track if selected_track != "Unknown" else "Track"
                  ),
                  "date": card_date.strftime("%Y-%m-%d"),
                  "jurisdiction": selected_region,
                  "track_condition": resolved_track_cond,
                  "live_bias": live_card_bias,
                  "ai_model": active_model_name,
                  "parser_model": "" if one_call else active_parser_name,
                  # Kept apart in the results, so the two setups can be compared
                  "engine_version": compute_engine_version(BASE_DIR) + ("-1call" if one_call else ""),
                  "gemini_usage": meter.summary(),
              },
              "races": [],
          }

          for race in raw_extracted_data:
            r_num_val = race.get("race_number", 0)
            raw_dist_surf = str(race.get("distance_surface", ""))
            if r_num_val in harness_program:
              # Gait, distance and morning line come from the program, never from Gemini's reading
              raw_dist_surf = race["distance_surface"] = harness_gait(r_num_val)
              printed_lines = {
                  runner_key(h["name"]): h["morning_line_odds"] for h in harness_program[r_num_val]["runners"]
              }
              for h in race.get("contenders", []):
                h["morning_line_odds"] = printed_lines.get(
                    runner_key(h.get("horse_name", "")), h.get("morning_line_odds", "")
                )
            confirmed_surface = "" if selected_category == "Harness" else todays_surface(r_num_val, raw_dist_surf)
            if confirmed_surface and name_surface(raw_dist_surf) != confirmed_surface:
              raw_dist_surf = set_distance_surface(raw_dist_surf, confirmed_surface)
              race["distance_surface"] = raw_dist_surf
            raw_surf = (
                raw_dist_surf.split(" ")[-1]
                if " " in raw_dist_surf
                else ""
            )
            if is_global_off_turf and "turf" in raw_dist_surf.lower():
              parsed_surf = "Synthetic" if off_turf_surface == ALL_WEATHER else "Dirt"
            elif "dirt" in raw_dist_surf.lower():
              parsed_surf = "Dirt"
            elif "turf" in raw_dist_surf.lower():
              parsed_surf = "Turf"
            elif any(k in raw_dist_surf.lower() for k in ["tapeta", "poly", "synth", "awt", "all weather", "all-weather"]):
              parsed_surf = "Synthetic"
            elif "sand" in raw_dist_surf.lower():
              parsed_surf = "Sand"
            elif "pace" in raw_dist_surf.lower():
              parsed_surf = "Pace"
            elif "trot" in raw_dist_surf.lower():
              parsed_surf = "Trot"
            else:
              parsed_surf = raw_surf or "Standard"

            # Deterministic Scratch Purger (guarantees zero scratched runners slip through!)
            active_contenders, purged_scratches = filter_scratched_contenders(
                race.get("contenders", []), r_num_val, parsed_scratches
            )
            if purged_scratches:
              ui.caption(f"🚫 Race {r_num_val}: Deterministically excluded scratched runner(s): {', '.join(purged_scratches)}")

            # Deterministic Post-Scratch Pace Map
            pace_map = analyze_race_pace_map(
                active_contenders,
                race_dist=raw_dist_surf,
                race_surf=parsed_surf,
            )

            race_cond_context = f"{resolved_track_cond} {race.get('track_condition', '')} {scratches} {raw_dist_surf}"
            is_sloppy_or_ott = is_global_off_turf or any(
                k in race_cond_context.lower()
                for k in ["sloppy", "muddy", "sealed", "heavy 8", "heavy 9", "heavy 10", "off the turf", "off-turf", "off turf"]
            )

            new_race = {
                "number": r_num_val,
                "distance": raw_dist_surf,
                "surface": parsed_surf,
                "confidence_level": race.get("confidence_level", "Medium"),
                "pace_map": pace_map,
                "why_top_pick_could_lose": str(race.get("why_top_pick_could_lose", "") or "").strip(),
                "is_sloppy_or_ott": is_sloppy_or_ott,
                "raw_features_dump": race,
                "selections": [],
                "all_contenders": [],
            }

            scored_contenders = []
            for horse in active_contenders:
              feats = horse.get("features", {}) if isinstance(horse.get("features"), dict) else {}
              prog_num = str(horse.get("program_number", horse.get("number", ""))).strip()
              barrier_num = str(horse.get("barrier", "")).strip()
              canon_style = normalize_running_style(feats.get("running_style", ""))
              feats["running_style"] = canon_style

              # Sync deterministic lone-speed flag from Python post-scratch pace map
              is_det_lone = (
                  pace_map.get("scenario") == "Lone Speed"
                  and prog_num
                  and prog_num == str(pace_map.get("lone_speed_num", ""))
              )
              if is_det_lone:
                feats["is_lone_speed"] = True

              rating, breakdown = calculate_composite_rating(
                  feats,
                  track_name=selected_track,
                  track_weights=track_weights,
                  pace_map=pace_map,
                  program_num=prog_num,
                  barrier_num=barrier_num,
                  race_surf=parsed_surf,
                  race_dist=raw_dist_surf,
                  field_size=len(active_contenders),
                  track_cond=race_cond_context,
                  is_off_turf=is_global_off_turf and parsed_surf != "Synthetic",
                  live_bias=live_card_bias,
                  track_profile=current_track_profile,
              )

              ai_notes = horse.get("handicapper_notes", "No notes provided.")
              ml_odds = str(horse.get("morning_line_odds", "") or "").strip()
              bounce_risk = str(feats.get("bounce_risk", "")).strip().lower() == "true"
              risk_flag = str(feats.get("key_risk_flag", "") or "").strip()

              tags = [f"Style: {canon_style}"]
              if str(feats.get("class_drop_bonus_applied")).lower() == "true":
                tags.append("🔻 Class Drop")
              if is_det_lone:
                tags.append("🔥 Lone Speed")
              trip_lbl = str(feats.get("trouble_trip_grade", feats.get("trouble_trip", "")) or "").strip()
              if trip_lbl and trip_lbl.lower() not in {"none", "n/a"}:
                tags.append(f"⚠️ Trip: {trip_lbl[:35]}")
              dist_t = str(feats.get("distance_transition", "") or "").strip()
              if dist_t and dist_t.lower() not in {"none", "n/a"}:
                tags.append(f"📏 {dist_t}")
              if bounce_risk:
                tags.append("📉 Bounce Risk")
              elif risk_flag and risk_flag.lower() not in {"none", "n/a"}:
                tags.append(f"🚩 {risk_flag}")

              scored_contenders.append({
                  "number": prog_num,
                  "barrier": barrier_num,
                  "name": horse.get("horse_name", "Unknown"),
                  "rating": rating,
                  "ml_odds": ml_odds,
                  "running_style": canon_style,
                  "bounce_risk": bounce_risk,
                  "score_breakdown": breakdown,
                  "features": feats,
                  "_base_notes": ai_notes,
                  "_tags": tags,
                  "reason": ai_notes,
              })

            scored_contenders.sort(key=lambda x: x["rating"], reverse=True)

            # Compute Softmax Win Probabilities, Fair Odds, Value Overlays & False Favorites
            scored_contenders, value_summary = compute_field_probabilities_and_value(scored_contenders)

            # Compute exact rating gap & Solo Lock / Best Bet flags
            top_r = float(scored_contenders[0]["rating"]) if len(scored_contenders) >= 1 else 0.0
            r2_r = float(scored_contenders[1]["rating"]) if len(scored_contenders) >= 2 else 0.0
            race_gap = round(top_r - r2_r, 1)
            lock_thresh = 7.0 if is_sloppy_or_ott else 5.0
            race_has_solo_lock = (top_r >= 90.0 and race_gap >= lock_thresh)
            race_has_best_bet = (race_gap >= 3.0 and not race_has_solo_lock)
            # Gaps, fair odds and value edges mean nothing when part of the field is unrated
            missing_runners = race.get("missing_runners") or []
            if missing_runners:
              race_has_solo_lock = race_has_best_bet = False
              new_race["confidence_level"] = "Low"
              value_summary = {"best_overlay": None, "false_favorite": None, "has_ml_odds": False}
              ui.warning(
                  f"⚠️ Race {r_num_val}: not rated: {', '.join(missing_runners)}. No bets are suggested for this race. If these horses are scratched, add them to the scratches box and run again."
              )

            # Finalize rich HTML reasoning strings (also renders beautifully in React RaceCard.jsx!)
            for idx_sc, sc in enumerate(scored_contenders):
              sc["is_solo_lock"] = (idx_sc == 0 and race_has_solo_lock)
              sc["is_best_bet"] = (idx_sc == 0 and race_has_best_bet)
              tags_all = list(sc.pop("_tags", []))
              base_notes = sc.pop("_base_notes", sc["reason"])
              prob_str = f"Win {sc.get('win_prob', 0):.0f}% | Fair {sc.get('fair_odds', '')}"
              if sc.get("ml_odds"):
                prob_str += f" vs ML {sc['ml_odds']}"
              if missing_runners:
                prob_str = "Field incomplete, no fair odds"
                sc["value_tag"], sc["value_edge_pct"] = "", None
              if sc.get("value_tag") and sc["value_tag"] != "Fair Price":
                tags_all.insert(0, sc["value_tag"])
              tags_all.append(prob_str)
              sc["reason"] = f"{base_notes} | <i>{' • '.join(tags_all)}</i>"

            danger_horse = {}
            for horse in active_contenders:
              if (
                  str(horse.get("features", {}).get("is_danger_horse", ""))
                  .strip()
                  .lower()
                  == "true"
              ):
                target_name = horse.get("horse_name", "Unknown")
                for sc in scored_contenders:
                  if sc["name"] == target_name:
                    danger_horse = sc
                    break
                break

            # Prefer strongest non-top-pick Value Overlay as Danger Horse if LLM didn't pick one
            if not danger_horse:
              best_ov = value_summary.get("best_overlay")
              if best_ov and len(scored_contenders) >= 1 and best_ov.get("number") != scored_contenders[0].get("number"):
                danger_horse = best_ov
              elif len(scored_contenders) >= 2 and race_gap <= 5.0:
                danger_horse = scored_contenders[1]

            new_race["all_contenders"] = scored_contenders
            new_race["selections"] = scored_contenders[:5]
            new_race["danger_horse"] = danger_horse
            new_race["value_summary"] = value_summary
            new_race["rating_gap"] = race_gap
            new_race["has_solo_lock"] = race_has_solo_lock
            new_race["has_best_bet"] = race_has_best_bet

            # --- DYNAMIC VALUE-AWARE BETTING STRATEGY ENGINE ---
            if missing_runners:
              new_race["exotic_strategy"] = f"<b>PASS:</b> field incomplete, not rated: {', '.join(missing_runners)}"
            else:
              new_race["exotic_strategy"] = generate_dynamic_wagers(new_race, is_sloppy_or_ott=is_sloppy_or_ott)
            new_race["strategy"] = re.sub(r"<[^>]+>", " ", new_race["exotic_strategy"]).replace("  ", " ").strip()
            data["races"].append(new_race)

          # --- 6. ADVANCED DAILY DOUBLE SCANNER ---
          daily_doubles = []
          for idx in range(len(data["races"]) - 1):
            r1 = data["races"][idx]
            r2 = data["races"][idx + 1]

            r1_conf = str(r1.get("confidence_level", ""))
            r2_conf = str(r2.get("confidence_level", ""))

            if any((r.get("raw_features_dump") or {}).get("missing_runners") for r in (r1, r2)):
              continue  # no doubles through a race with unrated runners

            r1_picks = r1.get("selections", [])
            r2_picks = r2.get("selections", [])

            if len(r1_picks) >= 2 and len(r2_picks) >= 2:
              r1_r1 = float(r1_picks[0].get("rating", 0))
              r1_r2 = float(r1_picks[1].get("rating", 0))
              r1_gap = r1_r1 - r1_r2

              r2_r1 = float(r2_picks[0].get("rating", 0))
              r2_r2 = float(r2_picks[1].get("rating", 0))
              r2_gap = r2_r1 - r2_r2

              if "High" in r1_conf or r1_gap >= 5.0:
                r1_ticket = f"#{r1_picks[0].get('number')} (Solo Lock)"
              else:
                r1_ticket = (
                    f"#{r1_picks[0].get('number')}, #{r1_picks[1].get('number')}"
                )

              if "High" in r2_conf or r2_gap >= 5.0:
                r2_ticket = f"#{r2_picks[0].get('number')} (Solo Lock)"
              else:
                r2_ticket = (
                    f"#{r2_picks[0].get('number')}, #{r2_picks[1].get('number')}"
                )

              if "High" in r1_conf or "High" in r2_conf or "Medium" in r1_conf:
                daily_doubles.append(
                    f"<b>R{r1.get('number')} ➔ R{r2.get('number')} DAILY"
                    f" DOUBLE:</b> Play ({r1_ticket}) with ({r2_ticket})"
                )

          data["daily_doubles"] = daily_doubles
          ui.session_state.json_data = data

          anchor_tickets = generate_multi_race_anchors([
              r for r in data["races"] if not (r.get("raw_features_dump") or {}).get("missing_runners")
          ])
          data["daily_doubles"] = anchor_tickets + daily_doubles

          ui.session_state.json_data = data

          html_full = generate_meeting_html(
              data, selected_region, is_preview_mode=False
          )
          html_preview = generate_meeting_html(
              data, selected_region, is_preview_mode=True
          )

          ui.caption(gemini_api.describe_cost(data["meta"]["gemini_usage"]))
          safe_date = (
              str(data["meta"]["date"])
              .replace("/", "-")
              .replace(",", "")
              .replace(" ", "_")
              .replace(":", "")
          )
          safe_track = str(data["meta"]["track"]).replace(" ", "_")
          filename = f"{safe_track}_{safe_date}.html"

          ui.session_state.html_content = html_full
          ui.session_state.preview_html = html_preview
          ui.session_state.report_filename = filename
          ui.session_state.data_ready = True

          starts = track_record.race_starts({n: s["text"] for n, s in (race_page_slices or {}).items()})
          saved, note = track_record.save_card(data, starts, temporary=cloud_mode.IS_CLOUD, **RECORD_STORE)
          (ui.caption if saved else ui.warning)(note)

        except Exception as e:
          ui.error(f"Error: {cloud_mode.hide_keys(e)}")

  def analyze_both(ui, runs=({}, {"one_call": True}), names=("Current", "New")):
    """Runs the card through two setups, keeping the first one's picks on screen."""
    cards = []
    for run in runs:
      ui.session_state.data_ready = False
      analyze_card(ui, **run)
      if not ui.session_state.data_ready:
        ui.error("The comparison stopped because one setup didn't finish.")
        if cards:
          show_card(ui, cards[0])
        return
      cards.append(ui.session_state.json_data)
    cards[0]["comparison"] = setup_compare.compare(*cards, names)
    show_card(ui, cards[0])

  def show_card(ui, card):
    ui.session_state.json_data = card
    ui.session_state.html_content = generate_meeting_html(card, selected_region)
    ui.session_state.preview_html = generate_meeting_html(card, selected_region, is_preview_mode=True)
    ui.session_state.data_ready = True

  SETUPS = {
      "Current: two calls per race": analyze_card,
      "New: one call per race, costs less": lambda ui: analyze_card(ui, one_call=True),
      "New, with Gemini Helium": lambda ui: analyze_card(ui, one_call=True, model=gemini_api.HELIUM),
      "Compare both on this card": analyze_both,
      "Compare Hydrogen and Helium, one call each": lambda ui: analyze_both(
          ui,
          [{"one_call": True, "model": m} for m in (gemini_api.HYDROGEN, gemini_api.HELIUM)],
          ("Hydrogen", "Helium"),
      ),
  }
  setup = st.radio(
      "Gemini setup",
      list(SETUPS),
      key="gemini_setup",
      help="The new setup sends each race straight to the handicapping model and tries Google's half-price rate first. Comparing pays for both.",
  )

  if st.button(
      f"Analyze {selected_track} card" if cloud_mode.IS_CLOUD else "Analyze Race Card (Preview Only)",
      key="analyze_card_btn",
      type="primary",
      disabled=bool(key_problem) or (cloud_mode.IS_CLOUD and cloud_mode.job_running()),
  ):
    if not uploaded_file or not api_key:
      st.error("Please provide an API Key and a PDF file.")
    elif surface_missing:
      st.error("Choose the surface for the races the program doesn't mark, then analyze.")
    elif cloud_mode.IS_CLOUD:
      st.session_state.data_ready = False
      cloud_mode.start_job(SETUPS[setup], selected_track, CLOUD_CARDS_DIR)
      st.rerun()
    else:
      SETUPS[setup](st)

  cloud_mode.show_job()

  opened_card = cloud_mode.pick_finished_card(CLOUD_CARDS_DIR)
  if opened_card:
    st.session_state.json_data = opened_card
    st.session_state.html_content = generate_meeting_html(opened_card, selected_region)
    st.session_state.preview_html = generate_meeting_html(
        opened_card, selected_region, is_preview_mode=True
    )
    st.session_state.report_filename = (
        f"{opened_card['meta']['track'].replace(' ', '_')}_{opened_card['meta']['date']}.html"
    )
    st.session_state.data_ready = True

  if st.session_state.data_ready:
    st.markdown("---")
    st.success("✅ Analysis Complete! Review below.")

    def show_updated_race(new_race):
      """Puts a recalculated race back into the card on screen."""
      card = st.session_state.json_data
      st.session_state.json_data = card = {
          **card, "races": [new_race if r["number"] == new_race["number"] else r for r in card["races"]]
      }
      st.session_state.html_content = generate_meeting_html(card, selected_region)
      st.session_state.preview_html = generate_meeting_html(card, selected_region, is_preview_mode=True)
      st.rerun()

    setup_compare.show(st, (st.session_state.json_data or {}).get("comparison"))

    priced_races = {r["number"]: r for r in (st.session_state.json_data or {}).get("races", []) if r.get("all_contenders")}
    if priced_races:
      with st.expander("📡 Update value with current odds (no Gemini run)"):
        odds_race = priced_races[st.selectbox("Race", list(priced_races), key="odds_race")]
        odds_text = st.text_area(
            "Current odds",
            placeholder="1 5-2, 2 8-1, 3 EVEN, 4 SCR",
            help="Type each horse's number and odds, or paste this race's odds board with the horses' names.",
            key=f"odds_text_{odds_race['number']}",
        )
        uses_to_one = str(st.session_state.json_data["meta"].get("jurisdiction", "")) in ("USA", "Canada")
        new_odds, unread = live_odds.read_odds(odds_text, odds_race, to_one=uses_to_one)
        if new_odds:
          st.caption("✅ Odds read: " + ", ".join(f"#{n} {p}" for n, p in new_odds.items()))
        if unread:
          st.warning("Couldn't read: " + ", ".join(unread))
        without = [f"#{h['number']}" for h in odds_race["all_contenders"] if str(h["number"]).upper() not in new_odds]
        if new_odds and without:
          st.caption(f"No current odds for {', '.join(without)}, so they won't be given a value.")
        if live_odds.SCRATCHED in new_odds.values():
          st.caption("Win chances will be shared among the remaining horses. The pace map isn't redone, so analyze again if the scratched horse was likely to lead.")
        try:
          if st.button("Update value", type="primary", disabled=not new_odds, key="update_value_btn"):
            show_updated_race(live_odds.update_race(odds_race, new_odds, at=cloud_mode.today().strftime("%I:%M %p").lstrip("0")))
          if odds_race.get("live_odds_at") and st.button("Go back to the morning line", key="reset_value_btn"):
            show_updated_race(live_odds.update_race(odds_race, {}))
        except ValueError as e:
          st.error(str(e))

    col1, col2, col3 = st.columns([1, 1, 3])
    with col1:
      if cloud_mode.IS_CLOUD:
        st.download_button(
            "💾 Download card for PC",
            json.dumps(st.session_state.json_data, indent=4),
            st.session_state.report_filename.replace(".html", ".json"),
            "application/json",
            type="primary",
            help="On the PC: Open a finished card, choose this file, then Save & Publish.",
        )
      else:
        update_idx = st.checkbox("Auto-Update Index.html", value=True)
      if not cloud_mode.IS_CLOUD and st.button("💾 Save & Publish", type="primary"):
        filepath = os.path.join(MEETINGS_DIR, st.session_state.report_filename)
        with open(filepath, "w", encoding="utf-8") as f:
          f.write(st.session_state.html_content)

        if st.session_state.json_data:
          log_filename = st.session_state.report_filename.replace(
              ".html", ".json"
          )
          with open(
              os.path.join(LOGS_DIR, log_filename), "w", encoding="utf-8"
          ) as f:
            json.dump(setup_compare.publishable(st.session_state.json_data), f, indent=4)
          with open(
              os.path.join(API_OUTPUT_DIR, log_filename), "w", encoding="utf-8"
          ) as f:
            json.dump(setup_compare.publishable(st.session_state.json_data), f, indent=4)

        try:
          conn = get_db_connection()
          c = conn.cursor()
          meta = st.session_state.json_data.get("meta", {})
          clean_date_str = pd.to_datetime(meta.get("date")).strftime(
              "%Y-%m-%d"
          )

          for race in st.session_state.json_data.get("races", []):
            selections = race.get("selections", [])
            if not selections and "picks" in race:
              p = race["picks"]
              selections = [
                  p.get("top_pick", {}),
                  p.get("danger_horse", {}),
                  p.get("value_bet", {}),
              ]
              selections = [s for s in selections if s and s.get("name")]

            while len(selections) < 4:
              selections.append({})
            dang = race.get("danger_horse") or {}
            strat_str = str(race.get("exotic_strategy", "")).replace("#$", "#")

            p1_r = float(selections[0].get("rating") or 0.0) if selections[0].get("rating") is not None else None
            p2_r = float(selections[1].get("rating") or 0.0) if selections[1].get("rating") is not None else None
            p3_r = float(selections[2].get("rating") or 0.0) if selections[2].get("rating") is not None else None
            p4_r = float(selections[3].get("rating") or 0.0) if selections[3].get("rating") is not None else None
            r_gap = float(race.get("rating_gap", round((p1_r or 0.0) - (p2_r or 0.0), 1)))
            has_lock_int = 1 if race.get("has_solo_lock") else 0
            has_best_int = 1 if race.get("has_best_bet") else 0

            c.execute(
                """
                        INSERT INTO predictions (
                            date, track, race_number, distance, surface, condition,
                            p1_num, p1_barrier, p1_name, p1_reason, p1_rating,
                            p2_num, p2_barrier, p2_name, p2_reason, p2_rating,
                            p3_num, p3_barrier, p3_name, p3_reason, p3_rating,
                            p4_num, p4_barrier, p4_name, p4_reason, p4_rating,
                            danger_num, danger_barrier, danger_name, danger_reason,
                            rating_gap, has_best_bet, has_solo_lock,
                            confidence, ai_model, temperature, raw_features, exotic_strategy,
                            engine_version, missing_runners
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                (
                    clean_date_str,
                    meta.get("track"),
                    str(race.get("number")),
                    race.get("distance", ""),
                    race.get("surface", ""),
                    meta.get("track_condition", ""),
                    selections[0].get("number", "N/A"),
                    selections[0].get("barrier", ""),
                    selections[0].get("name", "N/A"),
                    selections[0].get("reason", "N/A"),
                    p1_r,
                    selections[1].get("number", ""),
                    selections[1].get("barrier", ""),
                    selections[1].get("name", ""),
                    selections[1].get("reason", ""),
                    p2_r,
                    selections[2].get("number", ""),
                    selections[2].get("barrier", ""),
                    selections[2].get("name", ""),
                    selections[2].get("reason", ""),
                    p3_r,
                    selections[3].get("number", ""),
                    selections[3].get("barrier", ""),
                    selections[3].get("name", ""),
                    selections[3].get("reason", ""),
                    p4_r,
                    dang.get("number", ""),
                    dang.get("barrier", ""),
                    dang.get("name", ""),
                    dang.get("reason", ""),
                    r_gap,
                    has_best_int,
                    has_lock_int,
                    race.get("confidence_level", ""),
                    (race.get("raw_features_dump") or {}).get("model_used") or meta.get("ai_model", target_model),
                    creativity_temp,
                    json.dumps(race.get("raw_features_dump", {})),
                    strat_str,
                    meta.get("engine_version", ""),
                    json.dumps((race.get("raw_features_dump") or {}).get("missing_runners") or []),
                ),
            )
          conn.commit()
          conn.close()
        except Exception as e:
          st.error(f"Failed to log to SQLite Database: {e}")

        if update_idx:
          update_homepage()
        try:
          script_path = os.path.join(BASE_DIR, "update_and_push.ps1")
          subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", script_path], check=False)
          st.success("🚀 Published & Pushed to GitHub & Vercel!")
        except Exception as e:
          st.warning(f"Saved locally. Manual push notice: {e}")

    with col2:
      if not cloud_mode.IS_CLOUD and st.button("🚀 PUSH TO VERCEL NOW"):
        st.info("Syncing new cards to GitHub & Vercel...")
        try:
          script_path = os.path.join(BASE_DIR, "update_and_push.ps1")
          res = subprocess.run(["powershell", "-ExecutionPolicy", "Bypass", "-File", script_path], capture_output=True, text=True)
          if res.returncode == 0:
            st.success("🚀 SUCCESS! Live on Vercel!")
          else:
            st.warning(f"Push response: {res.stderr[:200]}")
        except Exception as err:
          st.error(f"Deploy error: {err}")

    with col3:
      st.download_button(
          "⬇️ Download HTML",
          st.session_state.html_content,
          st.session_state.report_filename,
          "text/html",
      )
    components.html(st.session_state.preview_html, height=800, scrolling=True)


# ==========================================
# TAB 2: ANALYTICS DASHBOARD
# ==========================================
with tab_analytics:
  st.subheader("🎯 Track record")
  st.caption(
      "Real results only: cards saved before the race, scored with the payouts you paste under Results."
      " Return is profit or loss per $1 bet. Favorites are by the odds printed on the card."
  )
  if st.button("Score my cards", key="score_track_record"):
    try:
      recorded.clear()
      rows, skipped = track_record.score_cards(
          recorded("cards"), recorded("results")
      )
      if rows:
        st.dataframe(pd.DataFrame(track_record.summarize(rows)), hide_index=True)
        if len(rows) < track_record.MIN_RACES:
          st.info(f"{len(rows)} races so far. Below about {track_record.MIN_RACES}, luck can explain most of any gain or loss.")
        unknown = sum(not r["start_known"] for r in rows)
        if unknown:
          st.caption(f"{unknown} of these races had no start time on the card, so the app can't confirm they were saved before the start.")
      else:
        st.info("No race has both a saved card and pasted results yet.")
      if skipped:
        st.caption("Not counted: " + ", ".join(f"{n} {why}" for why, n in skipped.items()))
    except Exception as e:
      st.error(f"Couldn't read the track record ({type(e).__name__}).")
  st.markdown("---")
  st.title("📈 Model Performance & Backtesting")
  st.caption("⚠️ This section includes simulated July results. Don't rely on its win rates or ROI.")

  if os.path.exists(DB_PATH):
    conn = get_db_connection()
    preds_df = pd.read_sql_query("SELECT * FROM predictions", conn)
    results_df = pd.read_sql_query("SELECT * FROM results", conn)
    conn.close()

    if not results_df.empty and not preds_df.empty:
      preds_df["race_number"] = (
          preds_df["race_number"].astype(str).str.strip()
      )
      results_df["race_number"] = (
          results_df["race_number"].astype(str).str.strip()
      )

      preds_df["track_clean"] = (
          preds_df["track"].astype(str).str.strip().str.lower()
      )
      results_df["track_clean"] = (
          results_df["track"].astype(str).str.strip().str.lower()
      )

      preds_df["date_clean"] = pd.to_datetime(preds_df["date"]).dt.strftime(
          "%Y-%m-%d"
      )
      results_df["date_clean"] = pd.to_datetime(
          results_df["date"]
      ).dt.strftime("%Y-%m-%d")

      preds_df = preds_df.sort_values("id").drop_duplicates(
          subset=["date_clean", "track_clean", "race_number"], keep="last"
      )

      merged_df = pd.merge(
          preds_df,
          results_df,
          on=["date_clean", "track_clean", "race_number"],
          how="inner",
          suffixes=("", "_res"),
      )

      if not merged_df.empty:
        if "confidence" not in merged_df.columns:
          merged_df["confidence"] = merged_df.apply(
              lambda x: "SOLO LOCK" if (x.get("has_solo_lock") or float(x.get("rating_gap") or 0) >= 5.0) else ("BEST BET" if (x.get("has_best_bet") or float(x.get("rating_gap") or 0) >= 3.0) else "TOP PICK"),
              axis=1
          )

        for col in [
            "win_payout",
            "place_payout",
            "show_payout",
            "p2_place_payout",
            "exacta_payout",
            "trifecta_payout",
        ]:
          if col in merged_df.columns:
            merged_df[col] = (
                pd.to_numeric(merged_df[col], errors="coerce").fillna(0.0)
            )
          else:
            merged_df[col] = 0.0

        merged_df["top_pick_win"] = merged_df.apply(
            lambda x: str(x["p1_num"]).strip() == str(x["win_num"]).strip(),
            axis=1,
        )

        merged_df["danger_win"] = merged_df.apply(
            lambda x: (str(x["danger_num"]).strip() == str(x["win_num"]).strip())
            and (str(x["danger_num"]).strip() not in ["", "nan", "None"]),
            axis=1,
        )

        merged_df["top_pick_board"] = merged_df.apply(
            lambda x: str(x["p1_num"]).strip()
            in [
                str(x["win_num"]).strip(),
                str(x["place_num"]).strip(),
                str(x["show_num"]).strip(),
            ],
            axis=1,
        )

        merged_df["exacta_hit"] = merged_df.apply(
            lambda x: (
                str(x["win_num"]).strip()
                in [str(x["p1_num"]).strip(), str(x["p2_num"]).strip()]
            )
            and (
                str(x["place_num"]).strip()
                in [str(x["p1_num"]).strip(), str(x["p2_num"]).strip()]
            ),
            axis=1,
        )

        merged_df["exacta_top3_hit"] = merged_df.apply(
            lambda x: (
                str(x["win_num"]).strip()
                in [
                    str(x["p1_num"]).strip(),
                    str(x["p2_num"]).strip(),
                    str(x["p3_num"]).strip(),
                ]
            )
            and (
                str(x["place_num"]).strip()
                in [
                    str(x["p1_num"]).strip(),
                    str(x["p2_num"]).strip(),
                    str(x["p3_num"]).strip(),
                ]
            ),
            axis=1,
        )

        merged_df["trifecta_top3_hit"] = merged_df.apply(
            lambda x: (
                str(x["win_num"]).strip()
                in [
                    str(x["p1_num"]).strip(),
                    str(x["p2_num"]).strip(),
                    str(x["p3_num"]).strip(),
                ]
            )
            and (
                str(x["place_num"]).strip()
                in [
                    str(x["p1_num"]).strip(),
                    str(x["p2_num"]).strip(),
                    str(x["p3_num"]).strip(),
                ]
            )
            and (
                str(x["show_num"]).strip()
                in [
                    str(x["p1_num"]).strip(),
                    str(x["p2_num"]).strip(),
                    str(x["p3_num"]).strip(),
                ]
            ),
            axis=1,
        )

        def parse_win_strategy(row):
          # Inspect ONLY exotic_strategy (not horse notes, so words like 'passing lane' never falsely trigger PASS!)
          strat_text = str(row.get("exotic_strategy", "") or "").replace("#$", "#").upper()

          if "PASS WIN WAGER" in strat_text or "PASS WIN WAGERS" in strat_text or "WIN:</b> PASS" in strat_text:
            return 0.0, 0.0

          m_win = re.search(r"\$(\d+(?:\.\d+)?)\s+WIN\b", strat_text)
          if m_win:
            stake = float(m_win.group(1))
            ret = (row["win_payout"] / 2.0 * stake) if row["top_pick_win"] else 0.0
            return stake, ret

          if "$4 WIN / $6 PLACE" in strat_text:
            stake = 10.0
            ret = 0.0
            if row["top_pick_win"]:
              ret += (row["win_payout"] / 2.0 * 4.0) + (
                  row["place_payout"] / 2.0 * 6.0
              )
            elif str(row["p1_num"]).strip() == str(row["place_num"]).strip():
              p2_pay = (
                  row["p2_place_payout"]
                  if row["p2_place_payout"] > 0
                  else row["place_payout"]
              )
              ret += p2_pay / 2.0 * 6.0
            return stake, ret

          stake = 2.0
          ret = row["win_payout"] if row["top_pick_win"] else 0.0
          return stake, ret

        def parse_ex_strategy(row):
          strat_text = str(row.get("exotic_strategy", "") or "").replace("#$", "#").upper()

          if "EXACTA: NO BET" in strat_text:
            return 0.0, 0.0

          if "EXACTA KEY" in strat_text:
            m_cost = re.search(r"EXACTA KEY.*?\[\$(\d+(?:\.\d+)?)\s+TOTAL", strat_text)
            m_unit = re.search(r"\$(\d+(?:\.\d+)?)\s+EXACTA KEY", strat_text)
            unit = float(m_unit.group(1)) if m_unit else 2.0
            stake = float(m_cost.group(1)) if m_cost else (unit * 2.0)
            hit = (
                str(row["win_num"]).strip() == str(row["p1_num"]).strip()
                and str(row["place_num"]).strip() in [str(row["p2_num"]).strip(), str(row["p3_num"]).strip(), str(row["danger_num"]).strip()]
            )
            ret = (row["exacta_payout"] / 2.0 * unit) if hit else 0.0
            return stake, ret

          if "EXACTA BOX" in strat_text:
            m_cost = re.search(r"EXACTA BOX.*?\[\$(\d+(?:\.\d+)?)\s+TOTAL", strat_text)
            m_unit = re.search(r"\$(\d+(?:\.\d+)?)\s+EXACTA BOX", strat_text)
            unit = float(m_unit.group(1)) if m_unit else 2.0
            stake = float(m_cost.group(1)) if m_cost else (unit * 6.0)
            hit = row["exacta_hit"] or row["exacta_top3_hit"]
            ret = (row["exacta_payout"] / 2.0 * unit) if hit else 0.0
            return stake, ret

          stake = 2.0
          ret = row["exacta_payout"] if row["exacta_hit"] else 0.0
          return stake, ret

        def parse_tri_strategy(row):
          text_context = (
              str(row.get("exotic_strategy", ""))
              + " "
              + str(row.get("raw_features", ""))
          ).replace("#$", "#").upper()

          if (
              "TRIFECTA: NO BET" in text_context
              or "NO BET" in text_context
              and "TRIFECTA" not in text_context
          ):
            return 0.0, 0.0

          elif "TRIFECTA WHEEL" in text_context:
            stake = 2.0
            ret = row["trifecta_payout"] if row["trifecta_top3_hit"] else 0.0
            return stake, ret

          else:
            stake = 1.20
            ret = row["trifecta_payout"] if row["trifecta_top3_hit"] else 0.0
            return stake, ret

        win_eval = merged_df.apply(parse_win_strategy, axis=1)
        merged_df["win_staked"] = [e[0] for e in win_eval]
        merged_df["win_returned"] = [e[1] for e in win_eval]

        ex_eval = merged_df.apply(parse_ex_strategy, axis=1)
        merged_df["ex_staked"] = [e[0] for e in ex_eval]
        merged_df["ex_returned"] = [e[1] for e in ex_eval]

        tri_eval = merged_df.apply(parse_tri_strategy, axis=1)
        merged_df["tri_staked"] = [e[0] for e in tri_eval]
        merged_df["tri_returned"] = [e[1] for e in tri_eval]

        st.markdown("---")
        all_tracks = sorted(merged_df["track"].unique().tolist())
        col_f1, col_f2 = st.columns([3, 1])
        with col_f1:
          selected_tracks = st.multiselect(
              "🌍 Filter by Track (Leave blank to view all)",
              all_tracks,
              default=[],
          )

        display_df = (
            merged_df[merged_df["track"].isin(selected_tracks)]
            if selected_tracks
            else merged_df
        )
        total_races = len(display_df)
        st.write(f"*Graded {total_races} completed races.*")

        total_win_staked = display_df["win_staked"].sum()
        total_win_returned = display_df["win_returned"].sum()
        win_net = total_win_returned - total_win_staked
        win_roi = (
            ((win_net) / total_win_staked * 100) if total_win_staked > 0 else 0.0
        )

        total_ex_staked = display_df["ex_staked"].sum()
        total_ex_returned = display_df["ex_returned"].sum()
        ex_net = total_ex_returned - total_ex_staked
        ex_roi = (
            ((ex_net) / total_ex_staked * 100) if total_ex_staked > 0 else 0.0
        )

        total_tri_staked = display_df["tri_staked"].sum()
        total_tri_returned = display_df["tri_returned"].sum()
        tri_net = total_tri_returned - total_tri_staked
        tri_roi = (
            ((tri_net) / total_tri_staked * 100) if total_tri_staked > 0 else 0.0
        )

        st.header("💵 Selective Strategy ROI (Suggested Wagers Only)")
        r1, r2, r3 = st.columns(3)

        r1.metric(
            label="Win Strategy ROI",
            value=f"${win_net:+.2f} Net",
            delta=f"{win_roi:+.1f}% ROI",
            help=(
                f"Active Bets: {len(display_df[display_df['win_staked'] > 0])}/{total_races}"
                f" races | Total Staked: ${total_win_staked:.2f} | Returned:"
                f" ${total_win_returned:.2f}"
            ),
        )

        r2.metric(
            label="Exacta Strategy ROI",
            value=f"${ex_net:+.2f} Net",
            delta=f"{ex_roi:+.1f}% ROI",
            help=(
                f"Total Staked: ${total_ex_staked:.2f} | Returned:"
                f" ${total_ex_returned:.2f}"
            ),
        )

        r3.metric(
            label="Trifecta Strategy ROI",
            value=f"${tri_net:+.2f} Net",
            delta=f"{tri_roi:+.1f}% ROI",
            help=(
                f"Active Bets: {len(display_df[display_df['tri_staked'] > 0])}/{total_races}"
                f" races | Total Staked: ${total_tri_staked:.2f} | Returned:"
                f" ${total_tri_returned:.2f}"
            ),
        )

        st.markdown("---")
        st.header("📊 Hit Rate Grading Report")

        st.subheader("⚔️ The Danger Test")
        m1, m2, m3 = st.columns(3)
        m1.metric("Top Pick Win %", f"{(display_df['top_pick_win'].mean() * 100):.1f}%")
        m2.metric("Danger Horse Win %", f"{(display_df['danger_win'].mean() * 100):.1f}%")
        m3.metric("Top Pick In The Money %", f"{(display_df['top_pick_board'].mean() * 100):.1f}%")

        st.markdown("---")
        st.subheader("🎟️ Exotics Hit Rates")
        e1, e2, e3 = st.columns(3)
        e1.metric(
            "Top 2 Exacta Box Hit %",
            f"{(display_df['exacta_hit'].mean() * 100):.1f}%",
        )
        e2.metric(
            "Top 3 Exacta Box Hit %",
            f"{(display_df['exacta_top3_hit'].mean() * 100):.1f}%",
        )
        e3.metric(
            "Top 3 Trifecta Box Hit %",
            f"{(display_df['trifecta_top3_hit'].mean() * 100):.1f}%",
        )

        st.markdown("---")
        col_a, col_b = st.columns(2)

        with col_a:
          st.subheader("By Surface")
          surface_stats = (
              display_df.groupby("surface")
              .agg(
                  Top_Pick_Win=("top_pick_win", "mean"),
                  Danger_Win=("danger_win", "mean"),
                  Win_Returned=("win_returned", "sum"),
                  Win_Staked=("win_staked", "sum"),
                  Races=("top_pick_win", "count"),
              )
              .reset_index()
          )

          surface_stats["Top Pick Win"] = (
              (surface_stats["Top_Pick_Win"] * 100).round(1).astype(str) + "%"
          )
          surface_stats["Danger Win"] = (
              (surface_stats["Danger_Win"] * 100).round(1).astype(str) + "%"
          )
          surface_stats["Win ROI"] = surface_stats.apply(
              lambda x: (
                  f"{(((x['Win_Returned'] - x['Win_Staked']) / x['Win_Staked']) * 100):+.1f}%"
                  if x["Win_Staked"] > 0
                  else "0.0%"
              ),
              axis=1,
          )
          st.dataframe(
              surface_stats[[
                  "surface",
                  "Races",
                  "Top Pick Win",
                  "Danger Win",
                  "Win ROI",
              ]],
              use_container_width=True,
              hide_index=True,
          )

        with col_b:
          st.subheader("By Confidence Level")
          conf_stats = (
              display_df.groupby("confidence")
              .agg(
                  Top_Pick_Win=("top_pick_win", "mean"),
                  Danger_Win=("danger_win", "mean"),
                  Win_Returned=("win_returned", "sum"),
                  Win_Staked=("win_staked", "sum"),
                  Races=("top_pick_win", "count"),
              )
              .reset_index()
          )

          conf_stats["Top Pick Win"] = (
              (conf_stats["Top_Pick_Win"] * 100).round(1).astype(str) + "%"
          )
          conf_stats["Danger Win"] = (
              (conf_stats["Danger_Win"] * 100).round(1).astype(str) + "%"
          )
          conf_stats["Win ROI"] = conf_stats.apply(
              lambda x: (
                  f"{(((x['Win_Returned'] - x['Win_Staked']) / x['Win_Staked']) * 100):+.1f}%"
                  if x["Win_Staked"] > 0
                  else "0.0%"
              ),
              axis=1,
          )
          st.dataframe(
              conf_stats[[
                  "confidence",
                  "Races",
                  "Top Pick Win",
                  "Danger Win",
                  "Win ROI",
              ]],
              use_container_width=True,
              hide_index=True,
          )

        st.markdown("---")
        col_c, col_d = st.columns(2)

        with col_c:
          st.subheader("By AI Model")
          model_df = display_df.copy()
          model_df["ai_model_clean"] = model_df["ai_model"].fillna("Legacy / Unknown").astype(str).replace("", "Legacy / Unknown")
          model_stats = (
              model_df.groupby("ai_model_clean")
              .agg(
                  Races=("top_pick_win", "count"),
                  Top_Pick_Win=("top_pick_win", "mean"),
                  Exacta_Top3=("exacta_top3_hit", "mean"),
                  Win_Returned=("win_returned", "sum"),
                  Win_Staked=("win_staked", "sum"),
              )
              .reset_index()
              .sort_values("Races", ascending=False)
          )
          model_stats["Top Pick Win"] = (model_stats["Top_Pick_Win"] * 100).round(1).astype(str) + "%"
          model_stats["Top3 Ex %"] = (model_stats["Exacta_Top3"] * 100).round(1).astype(str) + "%"
          model_stats["Win ROI"] = model_stats.apply(
              lambda x: (
                  f"{(((x['Win_Returned'] - x['Win_Staked']) / x['Win_Staked']) * 100):+.1f}%"
                  if x["Win_Staked"] > 0
                  else "0.0%"
              ),
              axis=1,
          )
          st.dataframe(
              model_stats[["ai_model_clean", "Races", "Top Pick Win", "Top3 Ex %", "Win ROI"]].rename(columns={"ai_model_clean": "Model"}),
              use_container_width=True,
              hide_index=True,
          )

        with col_d:
          st.subheader("By Rating Gap Tier")
          gap_df = display_df.copy()
          gap_vals = pd.to_numeric(gap_df.get("rating_gap", 0.0), errors="coerce").fillna(0.0)
          gap_df["gap_tier"] = gap_vals.apply(
              lambda g: "🔥🔥 Solo Lock (+5.0+)" if g >= 5.0 else ("🔥 Best Bet (+3.0–4.9)" if g >= 3.0 else ("Standard (+1.0–2.9)" if g >= 1.0 else "Tight (< +1.0)"))
          )
          gap_stats = (
              gap_df.groupby("gap_tier")
              .agg(
                  Races=("top_pick_win", "count"),
                  Top_Pick_Win=("top_pick_win", "mean"),
                  ITM=("top_pick_board", "mean"),
                  Win_Returned=("win_returned", "sum"),
                  Win_Staked=("win_staked", "sum"),
              )
              .reset_index()
          )
          gap_stats["Top Pick Win"] = (gap_stats["Top_Pick_Win"] * 100).round(1).astype(str) + "%"
          gap_stats["ITM %"] = (gap_stats["ITM"] * 100).round(1).astype(str) + "%"
          gap_stats["Win ROI"] = gap_stats.apply(
              lambda x: (
                  f"{(((x['Win_Returned'] - x['Win_Staked']) / x['Win_Staked']) * 100):+.1f}%"
                  if x["Win_Staked"] > 0
                  else "0.0%"
              ),
              axis=1,
          )
          st.dataframe(
              gap_stats[["gap_tier", "Races", "Top Pick Win", "ITM %", "Win ROI"]].rename(columns={"gap_tier": "Rating Gap Tier"}),
              use_container_width=True,
              hide_index=True,
          )

      else:
        st.info("No matching results found for the selected filter.")
    else:
      st.info("No prediction history or results found in the database yet.")


# ==========================================
# TAB 3: INPUT RESULTS (THE DATA EDITOR)
# ==========================================
with tab_results:
  if cloud_mode.IS_CLOUD:
    if RECORD_STORE["repo"] and RECORD_STORE["token"]:
      st.info("Results pasted here are kept in your track record. Other changes on this page are lost when the cloud app restarts.")
    else:
      st.warning("Changes made here are lost when the cloud app restarts. Enter results on the PC.")
  st.title("📝 Input Official Results")

  if "results_save_status" in st.session_state:
    st.success(st.session_state["results_save_status"])
    del st.session_state["results_save_status"]
  if "results_record_problem" in st.session_state:
    st.warning(st.session_state.pop("results_record_problem"))

  with st.expander(
      "⚡ Quick-Paste Raw Results (TVG / Equibase / TwinSpires)", expanded=True
  ):
    st.markdown(
        "Select a track, date, and paste the raw race results text below to"
        " instantly extract and save payouts, finishes, and scratches."
    )

    all_known_tracks = []
    if "track_catalog" in locals() or "track_catalog" in globals():
      for category in track_catalog:
        for region in track_catalog[category]:
          all_known_tracks.extend(track_catalog[category][region])
    all_known_tracks = sorted(list(set(all_known_tracks)))
    if not all_known_tracks:
      all_known_tracks = [
          "Louisiana Downs",
          "Saratoga",
          "Woodbine Mohawk Park",
          "Yonkers Raceway",
      ]

    try:
      conn = get_db_connection()
      pending_df = pd.read_sql_query(
          """
                SELECT DISTINCT p.track, p.date
                FROM predictions p
                LEFT JOIN results r ON TRIM(LOWER(p.track)) = TRIM(LOWER(r.track))
                                   AND strftime('%Y-%m-%d', p.date) = strftime('%Y-%m-%d', r.date)
                                   AND CAST(p.race_number AS INTEGER) = CAST(r.race_number AS INTEGER)
                WHERE r.win_num IS NULL OR r.win_num = ''
                ORDER BY p.date DESC
            """,
          conn,
      )
      conn.close()
    except Exception:
      pending_df = pd.DataFrame(columns=["track", "date"])
    try:
      waiting = track_record.waiting_for_results(recorded("cards"), recorded("results"))
      if waiting:
        pending_df = pd.concat([pending_df, pd.DataFrame(waiting)]).drop_duplicates()
    except Exception as e:
      st.caption(f"Couldn't check the track record for cards waiting on results ({type(e).__name__}).")

    if not pending_df.empty:
      pending_tracks = sorted(pending_df["track"].unique().tolist())
    else:
      pending_tracks = all_known_tracks

    col_res1, col_res2 = st.columns(2)

    with col_res1:
      res_track = st.selectbox(
          "Select Track (Showing Unfilled)",
          pending_tracks,
          key="quick_paste_track_select",
      )

    with col_res2:
      if not pending_df.empty and res_track in pending_df["track"].values:
        track_missing_dates = (
            pending_df[pending_df["track"] == res_track]["date"]
            .unique()
            .tolist()
        )
        res_date = st.selectbox(
            "Race Date Needed",
            sorted(track_missing_dates, reverse=True),
            key="quick_paste_date_select",
        )
      else:
        res_date = st.date_input(
            "Race Date", value=datetime.today(), key="quick_paste_date_select"
        )

    pasted_results = st.text_area(
        "Paste Raw Result Text Here",
        height=180,
        placeholder="Race 1 - ...\n#HorseJockey$2 WIN...",
    )

    if st.button("🚀 Process & Save All Results", key="btn_process_raw_results"):
      if pasted_results.strip() and res_track:
        try:
          parsed_races = parse_raw_race_results(pasted_results)

          if parsed_races:
            save_results_to_db(res_track, str(res_date), parsed_races)
            saved, note = track_record.save_results(res_track, str(res_date), parsed_races, **RECORD_STORE)
            recorded.clear()
            if not saved:
              st.session_state["results_record_problem"] = note

            st.session_state["results_save_status"] = (
                f"✅ Saved {len(parsed_races)} races for {res_track}"
                f" ({res_date})!"
            )

            if "editor_df" in st.session_state:
              del st.session_state["editor_df"]

            st.rerun()
          else:
            st.error("No valid race results found in pasted text.")

        except Exception as e:
          st.error(f"Error processing results: {e}")
      else:
        st.warning("Please select a track and paste result text.")

  with st.expander(
      "🗑️ Delete / Remove a Race Card or Reset Results", expanded=False
  ):
    st.markdown(
        "If a meeting was canceled or imported with the wrong date, select the"
        " track and date below to completely wipe it from the database and"
        " saved files."
    )

    try:
      conn_del = get_db_connection()
      del_history_df = pd.read_sql_query(
          "SELECT DISTINCT date, track FROM predictions ORDER BY date DESC",
          conn_del,
      )
      conn_del.close()
    except:
      del_history_df = pd.DataFrame(columns=["date", "track"])

    if not del_history_df.empty:
      col_del1, col_del2 = st.columns(2)
      with col_del1:
        all_del_tracks = sorted(del_history_df["track"].unique())
        del_track = st.selectbox(
            "Track to Delete", all_del_tracks, key="cleaner_track_select"
        )
      with col_del2:
        valid_del_dates = del_history_df[del_history_df["track"] == del_track][
            "date"
        ].unique()
        del_date = st.selectbox(
            "Date to Delete",
            sorted(valid_del_dates, reverse=True),
            key="cleaner_date_select",
        )

      confirm_delete = st.checkbox(
          "I understand this will permanently delete predictions and results"
          " for this card.",
          key="cleaner_confirm_box",
      )

      if st.button("❌ Permanently Delete Selected Card", type="secondary"):
        if confirm_delete:
          try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute(
                "DELETE FROM predictions WHERE track=? AND date=?",
                (del_track, del_date),
            )
            c.execute(
                "DELETE FROM results WHERE track=? AND date=?",
                (del_track, del_date),
            )
            conn.commit()
            conn.close()

            json_filename = f"{del_track}_{del_date}.json"
            json_filepath = os.path.join(MEETINGS_DIR, json_filename)
            if os.path.exists(json_filepath):
              os.remove(json_filepath)

            if "saved_track_name" in st.session_state:
              del st.session_state["saved_track_name"]

            st.success(
                f"Successfully deleted card for {del_track} on {del_date}."
            )
            time.sleep(0.5)
            st.rerun()
          except Exception as e:
            st.error(f"Error deleting card: {e}")
        else:
          st.warning(
              "Please check the confirmation box above to enable deletion."
          )
    else:
      st.info("No saved race cards found in the database to delete.")

    st.markdown("---")
    st.subheader("🧹 Clear All Stored Results (Fresh Start)")
    st.caption(
        "This will delete ALL entries in the results table so you can re-paste"
        " them with complete payout values. Your AI Predictions will stay"
        " completely safe."
    )

    confirm_wipe_results = st.checkbox(
        "I want to permanently clear ALL saved results from the database.",
        key="wipe_results_confirm_box",
    )

    if st.button(
        "💥 Clear All Results Data",
        type="primary",
        key="btn_wipe_all_results",
    ):
      if confirm_wipe_results:
        try:
          conn = get_db_connection()
          c = conn.cursor()
          c.execute("DELETE FROM results")
          conn.commit()
          conn.close()

          st.session_state["results_save_status"] = (
              "✅ All official results have been wiped! You can now start"
              " pasting fresh."
          )

          if "editor_df" in st.session_state:
            del st.session_state["editor_df"]

          st.rerun()
        except Exception as e:
          st.error(f"Error clearing results: {e}")
      else:
        st.warning(
            "Please check the confirmation box above to proceed with wiping"
            " results."
        )

  st.markdown("---")
  st.subheader("📊 Interactive Data Editor Grid")

  if os.path.exists(DB_PATH):
    conn = get_db_connection()

    view_mode = st.radio(
        "Filter Meetings:",
        ["🔴 Needs Results (Pending)", "🟢 Edit Completed Results"],
        horizontal=True,
        key="res_view_mode_toggle",
    )

    if "Pending" in view_mode:
      query = """
            SELECT DISTINCT p.date, p.track
            FROM predictions p
            LEFT JOIN results r ON p.date = r.date AND p.track = r.track AND p.race_number = r.race_number
            WHERE r.win_num IS NULL OR r.win_num = ''
            ORDER BY p.date DESC
            """
    else:
      query = "SELECT DISTINCT date, track FROM results ORDER BY date DESC"

    history_df = pd.read_sql_query(query, conn)

    if not history_df.empty:
      available_tracks = sorted(history_df["track"].unique())

      if (
          "saved_track_name" not in st.session_state
          or st.session_state["saved_track_name"] not in available_tracks
      ):
        st.session_state["saved_track_name"] = available_tracks[0]

      current_track_index = available_tracks.index(
          st.session_state["saved_track_name"]
      )

      col_t, col_d = st.columns(2)

      with col_t:
        grid_track = st.selectbox(
            "Select Track",
            available_tracks,
            index=current_track_index,
            key="results_unique_track_select",
        )
        if grid_track != st.session_state["saved_track_name"]:
          st.session_state["saved_track_name"] = grid_track
          st.rerun()

      with col_d:
        valid_dates = sorted(
            history_df[history_df["track"] == grid_track]["date"].unique(),
            reverse=True,
        )

        if not valid_dates:
          st.warning(f"No remaining dates found for {grid_track}.")
          conn.close()
          st.stop()

        if (
            "saved_date_val" not in st.session_state
            or st.session_state["saved_date_val"] not in valid_dates
        ):
          st.session_state["saved_date_val"] = valid_dates[0]

        current_date_index = (
            valid_dates.index(st.session_state["saved_date_val"])
            if st.session_state["saved_date_val"] in valid_dates
            else 0
        )

        grid_date = st.selectbox(
            "Select Date",
            valid_dates,
            index=current_date_index,
            key="results_unique_date_select",
        )
        if grid_date != st.session_state["saved_date_val"]:
          st.session_state["saved_date_val"] = grid_date
          st.rerun()

      races_df = pd.read_sql_query(
          "SELECT DISTINCT race_number FROM predictions WHERE date=? AND"
          " track=? ORDER BY CAST(race_number AS INTEGER)",
          conn,
          params=(grid_date, grid_track),
      )

      existing_results_df = pd.read_sql_query(
          "SELECT race_number, win_num, place_num, show_num FROM results WHERE"
          " date=? AND track=?",
          conn,
          params=(grid_date, grid_track),
      )
      conn.close()

      editor_df = pd.merge(
          races_df, existing_results_df, on="race_number", how="left"
      )
      editor_df.fillna("", inplace=True)
      editor_df.rename(
          columns={
              "race_number": "Race Number",
              "win_num": "Win",
              "place_num": "Place",
              "show_num": "Show",
          },
          inplace=True,
      )

      edited_df = st.data_editor(
          editor_df,
          use_container_width=True,
          num_rows="dynamic",
          hide_index=True,
          disabled=["Race Number"],
          key="results_data_editor_grid",
      )

      if st.button(
          "💾 Save Results to Database",
          type="primary",
          key="save_results_db_btn",
      ):
        try:
          conn = get_db_connection()
          c = conn.cursor()

          for index, row in edited_df.iterrows():
            win = str(row["Win"]).strip()
            place = str(row["Place"]).strip()
            show = str(row["Show"]).strip()

            if win:
              c.execute(
                  """
                            INSERT INTO results (date, track, race_number, win_num, place_num, show_num)
                            VALUES (?, ?, ?, ?, ?, ?)
                            ON CONFLICT(date, track, race_number) DO UPDATE SET
                                win_num = excluded.win_num,
                                place_num = excluded.place_num,
                                show_num = excluded.show_num
                            """,
                  (grid_date, grid_track, str(row["Race Number"]), win, place, show),
              )

          conn.commit()
          conn.close()
          st.session_state["results_save_status"] = "✅ Grid Results Saved!"
          st.rerun()
        except Exception as e:
          st.error(f"Database error: {e}")
    else:
      if "Pending" in view_mode:
        st.success(
            "🎉 You are all caught up! There are no pending meetings awaiting"
            " results."
        )
      else:
        st.info(
            "No completed results found. Go to the 'Pending' tab to add some!"
        )
      conn.close()


# ==========================================
# SIDEBAR: AUTOMATED TOOLS & INGESTION
# ==========================================
with st.sidebar:
  st.markdown("---")
  st.subheader("⚡ Automated Tools")

  if st.button("🚀 Run Race Optimizer"):
    with st.spinner("Running optimizer script... Please wait."):
      try:
        result = subprocess.run(
            [sys.executable, os.path.join(BASE_DIR, "run_optimizer.py")],
            capture_output=True,
            text=True,
            check=True,
        )
        st.success("✅ Optimizer finished running successfully!")
        if result.stdout:
          with st.expander("View Optimizer Output"):
            st.text(result.stdout)
      except subprocess.CalledProcessError as e:
        st.error(f"Optimizer script failed: {e.stderr}")
      except Exception as e:
        st.error(f"Could not execute script: {e}")

  with st.sidebar.expander("📋 Paste Track JSON"):
    st.markdown(
        "Paste your raw track JSON block below to instantly create its file."
    )

    with st.form("paste_track_form"):
      pasted_json_input = st.text_area(
          "Track JSON Data", height=150, placeholder='{"Moe": { ... }}'
      )
      submit_paste = st.form_submit_button("Generate Track File")

      if submit_paste:
        if pasted_json_input.strip():
          try:
            cleaned_input = pasted_json_input.strip()
            if cleaned_input.startswith("```"):
              cleaned_input = cleaned_input.split("```")[1]
            if cleaned_input.startswith("json"):
              cleaned_input = cleaned_input[4:]

            parsed_data = json.loads(cleaned_input.strip())

            if len(parsed_data) == 1 and isinstance(
                list(parsed_data.values())[0], dict
            ):
              track_name = list(parsed_data.keys())[0]
              track_payload = parsed_data[track_name]
            else:
              st.error(
                  "Invalid JSON structure. Ensure it is keyed by the track"
                  " name."
              )
              track_payload = None

            if track_payload:
              location_str = str(track_payload.get("location", "")).upper()
              
              if any(
                  k in location_str
                  for k in [
                      "VIC", "NSW", "QLD", "SA", "WA", "TAS", "ACT", "AUSTRALIA"
                  ]
              ):
                region_tag = "Australia_Thoroughbred"
              elif any(
                  k in location_str
                  for k in ["UK", "ENGLAND", "IRELAND", "SCOTLAND", "FRANCE", "EUROPE"]
              ):
                region_tag = "Europe_Thoroughbred"
              elif any(
                  k in location_str
                  for k in ["HONG KONG", "JAPAN", "SINGAPORE", "KOREA", "ASIA"]
              ):
                region_tag = "Asia_Thoroughbred"
              elif any(
                  k in location_str
                  for k in ["NY", "FL", "CA", "KY", "AR", "OH", "MN", "USA", "CANADA"]
              ):
                region_tag = "USA_Thoroughbred"
              else:
                region_tag = "USA_Thoroughbred"

              track_payload["region_group"] = region_tag

              filename = (
                  f"{track_name.lower().replace(' ', '_').replace('-', '_')}.json"
              )
              filepath = os.path.join(TRACKS_DIR, filename)

              with open(filepath, "w", encoding="utf-8") as f:
                json.dump(track_payload, f, indent=4)

              st.success(f"Successfully created {filename}!")
              st.rerun()
          except Exception as e:
            st.error(f"JSON Parsing Error: {e}")
        else:
          st.warning("Please paste a valid JSON block.")