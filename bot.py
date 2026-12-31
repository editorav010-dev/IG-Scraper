import os
import sys
import json
import re
import time
import random
import shutil
import base64
import hashlib
import urllib.parse
from datetime import datetime, timedelta, timezone
import cv2
import requests
from instagrapi import Client
from instagrapi.exceptions import ClientError, ClientForbiddenError, LoginRequired

# --- Configuration & Constants ---
RAW_SESSION_INPUT = os.environ['SESSION_ID'].strip()
THREAD_ID = int(os.environ['THREAD_ID'])
APPS_SCRIPT_URL = os.environ['APPS_SCRIPT_URL'].strip()
APPS_SCRIPT_SECRET = os.environ['APPS_SCRIPT_SECRET'].strip()
RUN_NUMBER = os.environ.get('GITHUB_RUN_NUMBER', 'Manual')
RUN_URL = (
    f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
    f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
)

DB_FILE = "processed_shortcodes.json"
STATE_FILE = "pipeline_state.json"
DEVICE_FILE = "device_profile.json"
MAX_PAGES = 20           # Up to 400 messages (20 pages x 20 messages)
MAX_ITEMS_PER_RUN = 25   # Safe batch cap (~15-20 mins/run) to stay inside 25m CI timeout
DEFAULT_COOLDOWN_HOURS = 12

SESSION_HASH = hashlib.sha256(RAW_SESSION_INPUT.encode('utf-8')).hexdigest()[:16]

AUTH_KEYWORDS = (
    "login_required",
    "user_has_logged_out",
    "challenge_required",
    "checkpoint_required",
    "consent_required",
    "account_suspended",
    "invalid_user",
    "bad_password",
    "two_factor_required",
)

RATE_LIMIT_KEYWORDS = (
    "please wait a few minutes",
    "feedback_required",
    "rate_limit",
    "too many requests",
    "429",
    "throttled",
)


class AuthHardStopError(Exception):
    """Permanent/human-action-required Instagram auth or checkpoint error."""
    def __init__(self, reason_code, raw_message):
        self.reason_code = reason_code
        self.raw_message = raw_message
        super().__init__(f"{reason_code}: {raw_message}")


class RateLimitCooldownError(Exception):
    """Temporary Instagram throttle; safe to auto-recover after cooldown."""
    def __init__(self, raw_message, cooldown_hours=DEFAULT_COOLDOWN_HOURS):
        self.raw_message = raw_message
        self.cooldown_hours = cooldown_hours
        super().__init__(raw_message)


class ItemAccessError(Exception):
    """Single media item is private, deleted, or returned 403. Never trips breaker."""
    pass


class DriveBridgeError(Exception):
    """Raised when the Google Apps Script Drive Bridge returns an error."""
    pass


# --- Helper: Atomic JSON Save & Load ---
def load_json_safe(filepath, default_val):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return json.loads(content)
        except Exception as e:
            print(f"WARNING: Could not parse {filepath} ({e}). Using default.")
    return default_val


def save_json_atomic(filepath, data):
    temp_file = f"{filepath}.tmp"
    with open(temp_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(temp_file, filepath)


def write_github_summary(markdown_text):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write(markdown_text + "\n")
        except Exception:
            pass


# --- Scope-Aware Error Classification & Backoff ---
def classify_exception(exc, scope="ig_core"):
    err_str = str(exc)
    err_low = err_str.lower()
    cls_name = type(exc).__name__.lower()

    if scope == "drive":
        return ("TRANSIENT", exc if isinstance(exc, DriveBridgeError) else DriveBridgeError(err_str))

    if scope == "download":
        return ("TRANSIENT", exc)

    if (
        isinstance(exc, LoginRequired)
        or any(k in err_low for k in AUTH_KEYWORDS)
        or any(k in cls_name for k in ("loginrequired", "challengerequired", "accountsuspended", "reloginattemptexceeded"))
    ):
        if "challenge" in err_low or "checkpoint" in err_low or "challenge" in cls_name:
            code = "challenge_required"
        elif "suspended" in err_low or "suspended" in cls_name:
            code = "account_suspended"
        elif "logged_out" in err_low:
            code = "user_has_logged_out"
        elif "consent" in err_low:
            code = "consent_required"
        else:
            code = "login_required"
        return ("AUTH_HARD_STOP", AuthHardStopError(code, err_str))

    if (
        any(k in err_low for k in RATE_LIMIT_KEYWORDS)
        or "pleasewait" in cls_name
        or "feedbackrequired" in cls_name
    ):
        return ("RATE_LIMIT", RateLimitCooldownError(err_str, cooldown_hours=DEFAULT_COOLDOWN_HOURS))

    if isinstance(exc, ClientForbiddenError) or "403" in err_low:
        if scope == "ig_item":
            return ("ITEM_SKIP", ItemAccessError(f"Item restricted/forbidden (403): {err_str}"))
        return ("AUTH_HARD_STOP", AuthHardStopError("forbidden_403", err_str))

    return ("TRANSIENT", exc)


def robust_api_call(func, *args, retries=3, backoff_factor=2, scope="ig_core", **kwargs):
    for attempt in range(retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            category, mapped = classify_exception(e, scope=scope)
            if category in ("AUTH_HARD_STOP", "RATE_LIMIT", "ITEM_SKIP"):
                raise mapped from e
            if attempt == retries - 1:
                print(f"Action failed after {retries} attempts ({scope}). Final error: {mapped}")
                raise mapped from e
            sleep_time = (backoff_factor ** attempt) + random.uniform(1.5, 3.5)
            print(f"Transient error ({scope}): {mapped}. Retrying in {sleep_time:.1f}s...")
            time.sleep(sleep_time)


# --- Google Apps Script Drive Bridge & Out-of-Band Alert Client ---
def call_drive_bridge(action, payload=None):
    body = {
        "secret": APPS_SCRIPT_SECRET,
        "action": action
    }
    if payload:
        body.update(payload)

    def _post():
        resp = requests.post(
            APPS_SCRIPT_URL,
            json=body,
            headers={"Content-Type": "application/json"},
            allow_redirects=True,
            timeout=120
        )
        resp.raise_for_status()
        try:
            data = resp.json()
        except Exception as parse_err:
            raise DriveBridgeError(f"Non-JSON response from Apps Script: {resp.text[:200]}") from parse_err

        if data.get("status") != "ok":
            raise DriveBridgeError(f"Apps Script error ({action}): {data.get('message', 'Unknown error')}")
        return data

    return robust_api_call(_post, scope="drive")


def send_oob_alert(subject, body_text):
    try:
        call_drive_bridge("send_alert", {
            "subject": subject,
            "message": body_text
        })
        print("Out-of-band alert dispatched via Apps Script Bridge.")
        return True
    except Exception as oob_err:
        print(f"Warning: Out-of-band alert failed ({oob_err}). Check GitHub Actions Summary.")
        return False


def dispatch_notification(event_type, message_text, state, cl=None, ig_session_healthy=True):
    is_incident = event_type in ("AUTH_HARD_STOP", "CIRCUIT_TRIPPED", "RATE_LIMIT_COOLDOWN")
    if is_incident and state.get("alert_sent_for_incident"):
        print(f"Alert already sent for active incident ({event_type}). Skipping duplicate notification.")
        return

    dm_sent = False
    if ig_session_healthy and cl is not None:
        try:
            robust_api_call(cl.direct_send, message_text, thread_ids=[THREAD_ID], retries=2, scope="ig_core")
            dm_sent = True
            print(f"Group chat DM sent ({event_type}).")
        except Exception as dm_err:
            print(f"Warning: Could not deliver GC DM ({dm_err}).")

    needs_oob = is_incident or (event_type == "TRANSIENT_FAILURE" and not dm_sent)
    oob_sent = False
    if needs_oob:
        subject = f"[IG-Scraper] {event_type} — Run #{RUN_NUMBER}"
        oob_sent = send_oob_alert(subject, f"{message_text}\n\nLogs: {RUN_URL}")

    if is_incident and (dm_sent or oob_sent):
        state["alert_sent_for_incident"] = True


# --- Media Extraction Helpers ---
def find_media_dicts_in_message(obj, found_dict):
    if isinstance(obj, dict):
        code = obj.get("code")
        if code and isinstance(code, str) and (
            "image_versions2" in obj or "video_versions" in obj or "carousel_media" in obj
        ):
            found_dict[code] = obj
        for val in obj.values():
            find_media_dicts_in_message(val, found_dict)
    elif isinstance(obj, list):
        for item in obj:
            find_media_dicts_in_message(item, found_dict)


def parse_dm_media_payload(media_dict):
    taken_at = media_dict.get("taken_at")
    if isinstance(taken_at, (int, float)):
        ts_str = datetime.fromtimestamp(taken_at, tz=timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")
    else:
        ts_str = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")

    slides = []
    carousel = media_dict.get("carousel_media")
    if carousel and isinstance(carousel, list):
        for idx, item in enumerate(carousel, start=1):
            if item.get("media_type") == 2 or "video_versions" in item:
                v_list = item.get("video_versions", [])
                if v_list:
                    slides.append({"is_video": True, "url": v_list[0]["url"], "suffix": f"_{idx}"})
            else:
                candidates = item.get("image_versions2", {}).get("candidates", [])
                if candidates:
                    slides.append({"is_video": False, "url": candidates[0]["url"], "suffix": f"_{idx}"})
    else:
        if media_dict.get("media_type") == 2 or "video_versions" in media_dict:
            v_list = media_dict.get("video_versions", [])
            if v_list:
                slides.append({"is_video": True, "url": v_list[0]["url"], "suffix": ""})
        else:
            candidates = media_dict.get("image_versions2", {}).get("candidates", [])
            if candidates:
                slides.append({"is_video": False, "url": candidates[0]["url"], "suffix": ""})

    return ts_str, slides


def fetch_media_via_api(cl, shortcode):
    media_pk = robust_api_call(cl.media_pk_from_code, shortcode, scope="ig_item")
    info = robust_api_call(cl.private_request, f"media/{media_pk}/info/", scope="ig_item")
    items = info.get("items", [])
    if not items:
        raise ItemAccessError(f"No media items returned for shortcode {shortcode}")
    return parse_dm_media_payload(items[0])


def download_url_to_file(url, dest_path, user_agent=None):
    headers = {
        "User-Agent": user_agent or "Instagram 315.0.0.29.109 Android"
    }
    def _do_get():
        with requests.get(url, headers=headers, stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
        if not os.path.exists(dest_path) or os.path.getsize(dest_path) == 0:
            raise IOError(f"Downloaded file {dest_path} is empty.")
    robust_api_call(_do_get, scope="download")


def main():
    now_utc = datetime.now(timezone.utc)
    state = load_json_safe(STATE_FILE, {
        "circuit_open": False,
        "session_hash": "",
        "consecutive_failures": 0,
        "cooldown_until_utc": None,
        "alert_sent_for_incident": False,
        "last_run_status": "UNKNOWN",
        "last_error": None,
        "last_error_code": None
    })

    recovered_from_status = None

    # --- 0. Pre-Flight Circuit Breaker & Cooldown Gate ---
    if state.get("session_hash") and state.get("session_hash") != SESSION_HASH:
        print("🔄 New SESSION_ID detected! Automatically resetting Circuit Breaker and cooldown...")
        recovered_from_status = state.get("last_error_code") or state.get("last_run_status")
        state.update({
            "circuit_open": False,
            "consecutive_failures": 0,
            "cooldown_until_utc": None,
            "alert_sent_for_incident": False,
            "session_hash": SESSION_HASH,
            "last_error": None,
            "last_error_code": None
        })
        save_json_atomic(STATE_FILE, state)

    if state.get("circuit_open"):
        msg = (
            f"🛑 CIRCUIT BREAKER IS OPEN (Run #{RUN_NUMBER})\n"
            f"Reason: {state.get('last_error_code') or 'auth_failure'} — {state.get('last_error')}\n"
            f"Halting cleanly before contacting Meta to protect your account and IP.\n"
            f"Action Required: Verify account on home Wi-Fi, export a fresh session_settings.json, and update SESSION_ID."
        )
        print(msg)
        write_github_summary(f"### 🛑 Circuit Breaker Active (No Meta Request Sent)\n{msg}")
        if not state.get("alert_sent_for_incident"):
            dispatch_notification("CIRCUIT_TRIPPED", msg, state, cl=None, ig_session_healthy=False)
            save_json_atomic(STATE_FILE, state)
        sys.exit(0)

    cooldown_str = state.get("cooldown_until_utc")
    if cooldown_str:
        try:
            cooldown_dt = datetime.fromisoformat(cooldown_str)
            if now_utc < cooldown_dt:
                remaining_mins = int((cooldown_dt - now_utc).total_seconds() // 60)
                msg = (
                    f"⏳ COOLDOWN ACTIVE (Run #{RUN_NUMBER}): Skipping run safely ({remaining_mins} mins remaining "
                    f"until {cooldown_str}) to let Instagram rate limits clear."
                )
                print(msg)
                write_github_summary(f"### ⏳ Cooldown Active\n{msg}")
                sys.exit(0)
            else:
                print("🟢 Cooldown expired! Running automatic recovery probe...")
                recovered_from_status = "RATE_LIMIT_COOLDOWN"
                state["cooldown_until_utc"] = None
                state["alert_sent_for_incident"] = False
                save_json_atomic(STATE_FILE, state)
        except ValueError:
            state["cooldown_until_utc"] = None

    if state.get("consecutive_failures", 0) > 0 and not recovered_from_status:
        recovered_from_status = f"TRANSIENT_FAILURES ({state.get('consecutive_failures')})"

    cl = None
    try:
        # --- 1. Google Drive Bridge Initialization & Listing ---
        print("Connecting to Google Drive via Apps Script Bridge...")
        init_data = call_drive_bridge("init_and_list")
        PARENT_FOLDER_ID = init_data["parent_id"]
        existing_parent_files = set(init_data.get("parent_files", []))
        existing_reels_files = set(init_data.get("reels_files", []))
        print(f"Drive connected! Found {len(existing_parent_files)} posts and {len(existing_reels_files)} reel frames.")

        # --- 2. Load & Self-Heal Shortcode Database from Google Drive ---
        processed_shortcodes = set(load_json_safe(DB_FILE, []))

        def save_database():
            save_json_atomic(DB_FILE, sorted(list(processed_shortcodes)))

        print("Reconciling database with existing Google Drive files...")
        shortcode_prefix_regex = re.compile(r"^([A-Za-z0-9_-]+)_\d{4}-\d{2}-\d{2}_")
        all_drive_filenames = list(existing_parent_files) + list(existing_reels_files)
        recovered_from_drive = 0
        for fname in all_drive_filenames:
            match = shortcode_prefix_regex.match(fname)
            if match:
                code = match.group(1)
                if code not in processed_shortcodes:
                    processed_shortcodes.add(code)
                    recovered_from_drive += 1

        if recovered_from_drive > 0:
            print(f"Self-healed database: Recovered {recovered_from_drive} shortcodes already present in Google Drive.")
            save_database()

        # --- 3. Persistent Instagram Mobile Client Initialization ---
        print("Initializing Instagram Client with persistent hardware profile...")
        cl = Client()
        active_user_agent = None

        if RAW_SESSION_INPUT.startswith("{"):
            settings_data = json.loads(RAW_SESSION_INPUT)
            cl.set_settings(settings_data)
            cl.set_locale("en_IN")
            cl.set_country("IN")
            cl.set_timezone_offset(19800)
            active_user_agent = settings_data.get("user_agent")
        else:
            clean_sid = urllib.parse.unquote(RAW_SESSION_INPUT)
            saved_device = load_json_safe(DEVICE_FILE, None)
            if saved_device:
                cl.set_settings(saved_device)
            cl.set_locale("en_IN")
            cl.set_country("IN")
            cl.set_timezone_offset(19800)
            if not saved_device:
                save_json_atomic(DEVICE_FILE, cl.get_settings())

            cl.login_by_sessionid(clean_sid)
            device_only = cl.get_settings()
            active_user_agent = device_only.get("user_agent")
            device_only["cookies"] = {}
            device_only["authorization_data"] = {}
            save_json_atomic(DEVICE_FILE, device_only)

        # --- 4. Smart Incremental Extraction (LIFO Boundary) ---
        print(f"Starting smart incremental fetch (MAX_PAGES={MAX_PAGES})...")
        regex_url = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
        regex_dict = re.compile(r"'code':\s*'([A-Za-z0-9_-]+)'")

        items_to_process = []
        dm_media_cache = {}
        hit_boundary = False
        cursor = None
        page_count = 1

        while not hit_boundary and page_count <= MAX_PAGES:
            print(f"Fetching chat page {page_count} (up to 20 messages)...")
            params = {"visual_message_return_type": "unseen", "direction": "older", "limit": 20}
            if cursor:
                params["cursor"] = cursor

            response = robust_api_call(
                cl.private_request,
                f"direct_v2/threads/{THREAD_ID}/",
                params=params,
                scope="ig_core"
            )
            thread_data = response.get("thread", {})
            messages = thread_data.get("items", [])

            if not messages:
                print("No more messages found in thread.")
                break

            for msg in messages:
                find_media_dicts_in_message(msg, dm_media_cache)
                msg_str = str(msg)
                found_codes = regex_url.findall(msg_str) + regex_dict.findall(msg_str)

                for code in found_codes:
                    if code in processed_shortcodes:
                        print(f"Boundary reached: Found processed shortcode {code}.")
                        hit_boundary = True
                        break
                    elif code not in items_to_process:
                        items_to_process.append(code)

                if hit_boundary:
                    break

            cursor = thread_data.get("oldest_cursor")
            if not cursor or hit_boundary:
                break

            page_count += 1
            time.sleep(random.uniform(4.0, 8.0))

        items_to_process.reverse()
        total_discovered = len(items_to_process)
        remaining_backlog = max(0, total_discovered - MAX_ITEMS_PER_RUN)
        items_to_process = items_to_process[:MAX_ITEMS_PER_RUN]
        total_items = len(items_to_process)
        print(
            f"Total genuinely new posts discovered: {total_discovered}. "
            f"Processing batch of {total_items} ({remaining_backlog} queued for next run)..."
        )

        # --- 5. Isolated Download & Upload Pipeline ---
        os.makedirs("downloads", exist_ok=True)
        scraped_reels = 0
        scraped_posts = 0
        skipped_items = 0
        restricted_items = 0

        for index, shortcode in enumerate(items_to_process, start=1):
            item_dir = os.path.join("downloads", shortcode)
            os.makedirs(item_dir, exist_ok=True)
            try:
                print(f"[{index}/{total_items}] Processing shortcode: {shortcode}")

                if shortcode in dm_media_cache:
                    ts_str, slides = parse_dm_media_payload(dm_media_cache[shortcode])
                else:
                    ts_str, slides = fetch_media_via_api(cl, shortcode)

                if not slides:
                    raise ItemAccessError(f"No downloadable media URLs found for {shortcode}")

                for slide in slides:
                    base_filename = f"{shortcode}_{ts_str}{slide['suffix']}.jpg"
                    upload_path = os.path.join(item_dir, base_filename)
                    target_set = existing_reels_files if slide["is_video"] else existing_parent_files
                    target_label = "reels" if slide["is_video"] else "posts"

                    if base_filename in target_set:
                        print(f"File {base_filename} already exists in Drive. Skipping duplicate download & upload.")
                        continue

                    if slide["is_video"]:
                        temp_mp4 = os.path.join(item_dir, f"temp{slide['suffix']}.mp4")
                        download_url_to_file(slide["url"], temp_mp4, user_agent=active_user_agent)

                        cap = cv2.VideoCapture(temp_mp4)
                        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                        frame_saved = False
                        if total_frames > 0:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames / 2))
                            success, frame = cap.read()
                            if success:
                                cv2.imwrite(upload_path, frame)
                                frame_saved = True
                        cap.release()
                        if os.path.exists(temp_mp4):
                            os.remove(temp_mp4)

                        if not frame_saved or not os.path.exists(upload_path) or os.path.getsize(upload_path) == 0:
                            raise IOError(f"Failed to extract valid midpoint video frame for {shortcode}")
                    else:
                        download_url_to_file(slide["url"], upload_path, user_agent=active_user_agent)

                    with open(upload_path, "rb") as img_f:
                        b64_content = base64.b64encode(img_f.read()).decode("utf-8")

                    upload_res = call_drive_bridge("upload", {
                        "target": target_label,
                        "filename": base_filename,
                        "mime_type": "image/jpeg",
                        "base64_data": b64_content
                    })

                    target_set.add(base_filename)

                    if upload_res.get("result") == "uploaded":
                        if slide["is_video"]:
                            scraped_reels += 1
                        else:
                            scraped_posts += 1

                processed_shortcodes.add(shortcode)
                save_database()

                # Humanized Pacing Controls
                if index % 5 == 0 and index < total_items:
                    cooldown = random.uniform(35.0, 60.0)
                    print(f"Pacing checkpoint ({index}/{total_items}): Resting for {cooldown:.1f}s...")
                    time.sleep(cooldown)
                elif index < total_items:
                    time.sleep(random.uniform(7.0, 15.0))

            except (AuthHardStopError, RateLimitCooldownError):
                raise
            except ItemAccessError as access_err:
                restricted_items += 1
                print(f"Skipping restricted/unavailable item {shortcode} (marked processed): {access_err}")
                processed_shortcodes.add(shortcode)
                save_database()
            except Exception as item_err:
                skipped_items += 1
                print(f"Transient item failure on {shortcode} (will retry next run): {item_err}")
                time.sleep(random.uniform(10.0, 20.0))
            finally:
                shutil.rmtree(item_dir, ignore_errors=True)

        # --- 6. End-of-Run Drive Deduplication Sweep & Capacity Count ---
        print("Running server-side Drive deduplication and capacity count...")
        summary_data = call_drive_bridge("dedupe_and_count")
        total_dupes_removed = summary_data.get("dupes_removed", 0)
        current_posts = summary_data.get("current_posts", len(existing_parent_files))
        current_reels = summary_data.get("current_reels", len(existing_reels_files))
        PARENT_FOLDER_ID = summary_data.get("parent_id", PARENT_FOLDER_ID)
        total_drive_files = current_posts + current_reels

        # --- 7. Status DM Dispatch (Skip noisy zero-change DMs unless recovered) ---
        drive_link = f"drive.google.com/drive/folders/{PARENT_FOLDER_ID}"
        recovery_banner = (
            f"🔄 Auto-Recovered from previous issue ({recovered_from_status})!\n\n"
            if recovered_from_status else ""
        )
        skipped_line = (
            f"⚠️ Skipped: {skipped_items} transient, {restricted_items} restricted/deleted\n"
            if (skipped_items or restricted_items) else ""
        )
        backlog_line = (
            f"📦 Backlog Remaining: {remaining_backlog} items (auto-continues next run)\n"
            if remaining_backlog > 0 else ""
        )

        success_msg = (
            f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
            f"✅ Session Completed!\n\n"
            f"{recovery_banner}"
            f"Session Actions:\n"
            f"➕ New Downloads: {scraped_reels} Reels, {scraped_posts} Posts\n"
            f"🗑️ Dupes Resolved: {total_dupes_removed}\n"
            f"{skipped_line}"
            f"{backlog_line}\n"
            f"📊 Current Drive Capacity:\n"
            f"({current_reels} reels frames + {current_posts} posts = {total_drive_files} total currently in the drive)\n\n"
            f"🔗 Drive: {drive_link}"
        )

        should_dm = (scraped_reels + scraped_posts + total_dupes_removed > 0) or bool(recovered_from_status)
        if should_dm:
            dispatch_notification("SUCCESS", success_msg, state, cl=cl, ig_session_healthy=True)
        else:
            print("No new posts, reels, or duplicates found; skipping GC DM to reduce noise and API footprint.")

        state.update({
            "circuit_open": False,
            "session_hash": SESSION_HASH,
            "consecutive_failures": 0,
            "cooldown_until_utc": None,
            "alert_sent_for_incident": False,
            "last_run_status": "SUCCESS",
            "last_success_utc": datetime.now(timezone.utc).isoformat(),
            "last_error": None,
            "last_error_code": None
        })
        save_json_atomic(STATE_FILE, state)

        write_github_summary(
            f"### ✅ Run #{RUN_NUMBER} Succeeded\n"
            f"- **Batch Processed:** {total_items}/{total_discovered} (**Backlog Remaining:** {remaining_backlog})\n"
            f"- **New Reels:** {scraped_reels} | **New Posts:** {scraped_posts} | **Dupes Removed:** {total_dupes_removed}\n"
            f"- **Drive Folder:** [Open in Google Drive](https://drive.google.com/drive/folders/{PARENT_FOLDER_ID})\n"
        )
        print("Pipeline execution safely completed.")

    except AuthHardStopError as auth_err:
        print(f"\n🛑 HARD AUTH STOP ({auth_err.reason_code}): {auth_err.raw_message}\n")
        state.update({
            "circuit_open": True,
            "session_hash": SESSION_HASH,
            "consecutive_failures": state.get("consecutive_failures", 0) + 1,
            "last_run_status": "AUTH_BLOCKED",
            "last_error_code": auth_err.reason_code,
            "last_error": auth_err.raw_message[:250]
        })
        action_guide = (
            f"🤖 [IG-Scraper Alert] | Run #{RUN_NUMBER}\n"
            f"🛑 Pipeline Paused (Circuit Breaker Tripped)\n\n"
            f"What happened: Instagram rejected the session ({auth_err.reason_code}).\n"
            f"Raw detail: {auth_err.raw_message[:140]}\n"
            f"Auto-action taken: Halted immediately on attempt 1 (zero retries) to protect account & IP.\n\n"
            f"Action Required:\n"
            f"1. Log into the scraper account on home Wi-Fi & clear any security prompt.\n"
            f"2. Run dump_session.py to export a fresh session_settings.json.\n"
            f"3. Paste it into GitHub Secret SESSION_ID (pipeline auto-resets on next run)."
        )
        dispatch_notification("AUTH_HARD_STOP", action_guide, state, cl=None, ig_session_healthy=False)
        save_json_atomic(STATE_FILE, state)
        write_github_summary(f"### 🛑 Run #{RUN_NUMBER} — Auth Stop (`{auth_err.reason_code}`)\n```\n{action_guide}\n```")
        raise

    except RateLimitCooldownError as rl_err:
        cooldown_until = (datetime.now(timezone.utc) + timedelta(hours=rl_err.cooldown_hours)).isoformat()
        print(f"\n⏳ RATE LIMIT DETECTED: Entering {rl_err.cooldown_hours}h cooldown until {cooldown_until}\n")
        state.update({
            "circuit_open": False,
            "cooldown_until_utc": cooldown_until,
            "session_hash": SESSION_HASH,
            "last_run_status": "COOLDOWN",
            "last_error_code": "rate_limit",
            "last_error": rl_err.raw_message[:250]
        })
        rl_msg = (
            f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
            f"⏳ Temporary Instagram Rate Limit Detected\n\n"
            f"What happened: {rl_err.raw_message[:120]}\n"
            f"Auto-recovery: Pausing scraping for {rl_err.cooldown_hours}h (until {cooldown_until[:16]} UTC).\n"
            f"Action Required: None right now — bot will automatically resume after cooldown."
        )
        dispatch_notification("RATE_LIMIT_COOLDOWN", rl_msg, state, cl=None, ig_session_healthy=False)
        save_json_atomic(STATE_FILE, state)
        write_github_summary(f"### ⏳ Run #{RUN_NUMBER} — Auto-Cooldown ({rl_err.cooldown_hours}h)\n```\n{rl_msg}\n```")
        sys.exit(0)

    except Exception as critical_error:
        err_text = str(critical_error)
        is_drive_err = isinstance(critical_error, DriveBridgeError)
        print(f"\nCRITICAL PIPELINE FAILURE: {err_text}\n")

        state["session_hash"] = SESSION_HASH
        state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
        state["last_run_status"] = "FAILED"
        state["last_error_code"] = "drive_bridge_error" if is_drive_err else type(critical_error).__name__
        state["last_error"] = err_text[:250]

        if state["consecutive_failures"] >= 3:
            state["circuit_open"] = True
            fail_msg = (
                f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
                f"❌ Pipeline Paused After 3 Consecutive Failures\n\n"
                f"Reason ({state['last_error_code']}): {err_text[:140]}\n"
                f"Auto-recovery: Retried 3 runs unsuccessfully; circuit breaker is now OPEN.\n"
                f"Action Required: Inspect workflow logs and fix the underlying error."
            )
            dispatch_notification("CIRCUIT_TRIPPED", fail_msg, state, cl=cl, ig_session_healthy=is_drive_err)
        else:
            fail_msg = (
                f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
                f"⚠️ Temporary Failure ({state['consecutive_failures']}/3)\n\n"
                f"Reason ({state['last_error_code']}): {err_text[:140]}\n"
                f"Auto-recovery: Will automatically retry on the next scheduled run.\n"
                f"Action Required: None unless this repeats 3 times."
            )
            dispatch_notification("TRANSIENT_FAILURE", fail_msg, state, cl=cl, ig_session_healthy=is_drive_err)

        save_json_atomic(STATE_FILE, state)
        raise

    finally:
        if os.path.exists("downloads"):
            shutil.rmtree("downloads", ignore_errors=True)


if __name__ == "__main__":
    main()
