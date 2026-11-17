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
from datetime import datetime, timezone
import cv2
import requests
from instagrapi import Client
from instagrapi.exceptions import ClientError, ClientForbiddenError, LoginRequired

# --- Configuration & Constants ---
RAW_SESSION_INPUT = os.environ['SESSION_ID'].strip()
THREAD_ID = int(os.environ['THREAD_ID'])
APPS_SCRIPT_URL = os.environ['APPS_SCRIPT_URL'].strip()
APPS_SCRIPT_SECRET = os.environ.get('APPS_SCRIPT_SECRET', 'IG_MEME_BRIDGE_2026_SECURE_KEY').strip()
RUN_NUMBER = os.environ.get('GITHUB_RUN_NUMBER', 'Manual')

DB_FILE = "processed_shortcodes.json"
STATE_FILE = "pipeline_state.json"
DEVICE_FILE = "device_profile.json"
MAX_PAGES = 20  # Up to 400 messages (20 pages x 20 messages)

SESSION_HASH = hashlib.sha256(RAW_SESSION_INPUT.encode('utf-8')).hexdigest()[:16]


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


# --- Resiliency: Exponential Backoff Wrapper ---
def robust_api_call(func, *args, retries=3, backoff_factor=2, **kwargs):
    for attempt in range(retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            err_str = str(e).lower()
            if isinstance(e, (ClientForbiddenError, LoginRequired)) or "login_required" in err_str or "user_has_logged_out" in err_str:
                raise LoginRequired("login_required") from e
            if attempt == retries - 1:
                print(f"Action failed after {retries} attempts. Final error: {e}")
                raise e
            sleep_time = (backoff_factor ** attempt) + random.uniform(1.5, 3.5)
            print(f"Transient error ({e}). Retrying in {sleep_time:.1f}s...")
            time.sleep(sleep_time)


# --- Google Apps Script Drive Bridge Client ---
def call_drive_bridge(action, payload=None):
    """Communicates with the permanent Google Apps Script Drive Bridge."""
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

    return robust_api_call(_post)


# --- Media Extraction Helpers ---
def find_media_dicts_in_message(obj, found_dict):
    """Recursively extracts native media payloads embedded inside DM messages."""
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
    """Extracts timestamp and slide URLs from a raw DM media dictionary."""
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
    """Fallback when a shortcode was shared as a plain text link without embedded media."""
    media_pk = robust_api_call(cl.media_pk_from_code, shortcode)
    info = robust_api_call(cl.private_request, f"media/{media_pk}/info/")
    items = info.get("items", [])
    if not items:
        raise ValueError(f"No media items returned for shortcode {shortcode}")
    return parse_dm_media_payload(items[0])


def download_url_to_file(url, dest_path):
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13; POCO M2 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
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
    robust_api_call(_do_get)


def main():
    # --- 0. Pre-Flight Circuit Breaker Check ---
    state = load_json_safe(STATE_FILE, {
        "circuit_open": False,
        "session_hash": "",
        "consecutive_failures": 0,
        "last_run_status": "UNKNOWN",
        "last_error": None
    })

    if state.get("circuit_open"):
        if state.get("session_hash") == SESSION_HASH:
            msg = (
                f"🛑 CIRCUIT BREAKER IS OPEN (Run #{RUN_NUMBER})\n"
                f"The current SESSION_ID failed previously ({state.get('last_error')}).\n"
                f"Halting immediately before contacting Meta to protect your account and IP.\n"
                f"Action Required: Update the SESSION_ID secret in GitHub to automatically reset the circuit breaker."
            )
            print(msg)
            write_github_summary(f"### 🛑 Circuit Breaker Active\n{msg}")
            sys.exit(1)
        else:
            print("🔄 New SESSION_ID detected! Automatically resetting Circuit Breaker...")
            state["circuit_open"] = False
            state["consecutive_failures"] = 0
            state["session_hash"] = SESSION_HASH
            save_json_atomic(STATE_FILE, state)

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
        cl.set_locale("en_IN")
        cl.set_country("IN")
        cl.set_timezone_offset(19800)

        if RAW_SESSION_INPUT.startswith("{"):
            settings_data = json.loads(RAW_SESSION_INPUT)
            cl.set_settings(settings_data)
        else:
            clean_sid = urllib.parse.unquote(RAW_SESSION_INPUT)
            saved_device = load_json_safe(DEVICE_FILE, None)
            if saved_device:
                cl.set_settings(saved_device)
            else:
                save_json_atomic(DEVICE_FILE, cl.get_settings())

            cl.login_by_sessionid(clean_sid)
            device_only = cl.get_settings()
            device_only["cookies"] = {}
            device_only["authorization_data"] = {}
            save_json_atomic(DEVICE_FILE, device_only)

        # --- 4. Smart Incremental Extraction (LIFO Boundary + Auth Gate) ---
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

            response = robust_api_call(cl.private_request, f"direct_v2/threads/{THREAD_ID}/", params=params)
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
        total_items = len(items_to_process)
        print(f"Total genuinely new posts discovered: {total_items}. Starting downloads...")

        # --- 5. Isolated Download & Upload Pipeline ---
        os.makedirs("downloads", exist_ok=True)
        scraped_reels = 0
        scraped_posts = 0
        skipped_items = 0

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
                    raise ValueError(f"No downloadable media URLs found for {shortcode}")

                for slide in slides:
                    base_filename = f"{shortcode}_{ts_str}{slide['suffix']}.jpg"
                    upload_path = os.path.join(item_dir, base_filename)
                    target_set = existing_reels_files if slide["is_video"] else existing_parent_files
                    target_label = "reels" if slide["is_video"] else "posts"

                    # Pre-Upload Drive Duplicate Check BEFORE downloading media
                    if base_filename in target_set:
                        print(f"File {base_filename} already exists in Drive. Skipping duplicate download & upload.")
                        continue

                    if slide["is_video"]:
                        temp_mp4 = os.path.join(item_dir, f"temp{slide['suffix']}.mp4")
                        download_url_to_file(slide["url"], temp_mp4)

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
                        download_url_to_file(slide["url"], upload_path)

                    # Encode image and send to Google Apps Script Bridge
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

                # Checkpoint shortcode immediately after all slides succeed
                processed_shortcodes.add(shortcode)
                save_database()

                # Humanized Pacing Controls
                if index % 5 == 0 and index < total_items:
                    cooldown = random.uniform(35.0, 60.0)
                    print(f"Pacing checkpoint ({index}/{total_items}): Resting for {cooldown:.1f}s...")
                    time.sleep(cooldown)
                elif index < total_items:
                    jitter = random.uniform(7.0, 15.0)
                    time.sleep(jitter)

            except LoginRequired:
                raise
            except Exception as item_err:
                skipped_items += 1
                print(f"Skipping {shortcode} due to error (will retry next run): {item_err}")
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

        # --- 7. Final Capacity Calculation & Unconditional DM ---
        drive_link = f"drive.google.com/drive/folders/{PARENT_FOLDER_ID}"

        success_msg = (
            f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
            f"✅ Session Completed!\n\n"
            f"Session Actions:\n"
            f"➕ New Downloads: {scraped_reels} Reels, {scraped_posts} Posts\n"
            f"🗑️ Dupes Resolved: {total_dupes_removed}\n\n"
            f"📊 Current Drive Capacity:\n"
            f"({current_reels} reels frames + {current_posts} posts = {total_drive_files} total currently in the drive)\n\n"
            f"🔗 Drive: {drive_link}"
        )

        # Safe DM Dispatch: never fail the pipeline if Instagram restricts DM delivery
        try:
            robust_api_call(cl.direct_send, success_msg, thread_ids=[THREAD_ID])
            print("Status DM sent successfully.")
        except Exception as dm_err:
            print(f"Warning: Could not deliver completion DM ({dm_err}). Continuing since uploads succeeded.")

        # Record healthy state
        state.update({
            "circuit_open": False,
            "session_hash": SESSION_HASH,
            "consecutive_failures": 0,
            "last_run_status": "SUCCESS",
            "last_success_utc": datetime.now(timezone.utc).isoformat(),
            "last_error": None
        })
        save_json_atomic(STATE_FILE, state)

        write_github_summary(
            f"### ✅ Run #{RUN_NUMBER} Succeeded\n"
            f"- **New Reels:** {scraped_reels}\n"
            f"- **New Posts:** {scraped_posts}\n"
            f"- **Drive Folder:** [Open in Google Drive](https://drive.google.com/drive/folders/{PARENT_FOLDER_ID})\n\n"
            f"```\n{success_msg}\n```"
        )
        print("Pipeline execution safely completed.")

    except Exception as critical_error:
        err_text = str(critical_error)
        print(f"\nCRITICAL PIPELINE FAILURE: {err_text}\n")

        # Only trip circuit breaker immediately if Instagram itself rejected the session
        is_ig_auth_error = isinstance(critical_error, (ClientForbiddenError, LoginRequired)) or (
            "login_required" in err_text.lower() or "user_has_logged_out" in err_text.lower()
        )

        state["session_hash"] = SESSION_HASH
        state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1
        state["last_run_status"] = "FAILED"
        state["last_error"] = err_text[:200]

        if is_ig_auth_error or state["consecutive_failures"] >= 3:
            state["circuit_open"] = True
            print("🛑 Authentication failure or repeated crash detected. Tripping Circuit Breaker (CIRCUIT_OPEN = True).")
            write_github_summary(
                f"### ❌ Run #{RUN_NUMBER} Failed — Circuit Breaker Tripped\n"
                f"**Reason:** `{err_text[:200]}`\n\n"
                f"Future cron runs will pause automatically to protect your account until `SESSION_ID` is updated."
            )
        else:
            try:
                if 'cl' in locals():
                    error_msg = f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n❌ Scraping pipeline failed!\nReason: {err_text[:120]}"
                    cl.direct_send(error_msg, thread_ids=[THREAD_ID])
            except Exception as sos_err:
                print(f"Could not send SOS DM: {sos_err}")

        save_json_atomic(STATE_FILE, state)
        raise critical_error

    finally:
        if os.path.exists("downloads"):
            shutil.rmtree("downloads", ignore_errors=True)


if __name__ == "__main__":
    main()
