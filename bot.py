import os
import json
import re
import time
import random
import cv2
import instaloader
from instagrapi import Client
from instagrapi.exceptions import ClientError, ClientForbiddenError, LoginRequired
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.auth.exceptions import RefreshError

# --- Configuration & Secrets ---
SESSION_ID = os.environ['SESSION_ID']
THREAD_ID = int(os.environ['THREAD_ID'])
RUN_NUMBER = os.environ.get('GITHUB_RUN_NUMBER', 'Manual')
DB_FILE = "processed_shortcodes.json"

# --- Resiliency: Exponential Backoff Wrapper ---
def robust_api_call(func, *args, retries=3, backoff_factor=2, **kwargs):
    """Retries a function automatically if a transient network error occurs."""
    for attempt in range(retries):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            # Do not retry fatal authentication errors
            if isinstance(e, (ClientForbiddenError, LoginRequired, RefreshError)):
                raise e
            if attempt == retries - 1:
                print(f"Action failed after {retries} attempts. Error: {e}")
                raise e
            sleep_time = backoff_factor ** attempt + random.uniform(1, 3)
            print(f"Network hiccup detected. Retrying in {sleep_time:.1f} seconds...")
            time.sleep(sleep_time)

def main():
    try:
        # --- 1. Google Drive Setup ---
        creds = Credentials(
            token=None,
            refresh_token=os.environ['GDRIVE_REFRESH_TOKEN'],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ['GDRIVE_CLIENT_ID'],
            client_secret=os.environ['GDRIVE_CLIENT_SECRET'],
            scopes=['https://www.googleapis.com/auth/drive.file']
        )
        drive_service = build('drive', 'v3', credentials=creds)

        def get_or_create_folder(folder_name, parent_id=None):
            query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{folder_name}' and trashed = false"
            if parent_id:
                query += f" and '{parent_id}' in parents"
            results = robust_api_call(drive_service.files().list(q=query, spaces='drive', fields='files(id, name)').execute)
            files = results.get('files', [])
            if files:
                return files[0]['id']
            file_metadata = {'name': folder_name, 'mimeType': 'application/vnd.google-apps.folder'}
            if parent_id:
                file_metadata['parents'] = [parent_id]
            folder = robust_api_call(drive_service.files().create(body=file_metadata, fields='id').execute)
            return folder['id']

        PARENT_FOLDER_ID = get_or_create_folder("IG_SCRAPPED_MEMES")
        REELS_FOLDER_ID = get_or_create_folder("Reels_Frames", PARENT_FOLDER_ID)

        def get_folder_file_count(folder_id):
            query = f"'{folder_id}' in parents and mimeType != 'application/vnd.google-apps.folder' and trashed = false"
            page_token = None
            count = 0
            while True:
                response = robust_api_call(drive_service.files().list(
                    q=query, spaces='drive', fields='nextPageToken, files(id)', 
                    pageSize=1000, pageToken=page_token
                ).execute)
                count += len(response.get('files', []))
                page_token = response.get('nextPageToken', None)
                if not page_token:
                    break
            return count

        # --- 2. Instagram Initialization ---
        print("Authenticating with Instagram API...")
        cl = Client()
        # The robust_api_call will allow this to fail upward immediately on a 403
        robust_api_call(cl.login_by_sessionid, SESSION_ID)

        L = instaloader.Instaloader(
            download_video_thumbnails=False,
            save_metadata=False,
            download_comments=False,
            post_metadata_txt_pattern=""
        )
        L.context._session.cookies.set('sessionid', SESSION_ID, domain='.instagram.com')

        # --- 3. Persistent Database (With Corruption Protection) ---
        processed_shortcodes = set()
        if os.path.exists(DB_FILE):
            try:
                with open(DB_FILE, "r") as f:
                    file_content = f.read().strip()
                    if file_content:
                        processed_shortcodes = set(json.loads(file_content))
            except json.JSONDecodeError:
                print("WARNING: Database file corrupted. Recovering with empty set.")
                processed_shortcodes = set()

        def save_database():
            # Save to a temporary file first, then rename, preventing mid-write corruption
            temp_file = f"{DB_FILE}.tmp"
            with open(temp_file, "w") as f:
                json.dump(list(processed_shortcodes), f, indent=2)
            os.replace(temp_file, DB_FILE)

        # --- 4. Smart Incremental Extraction ---
        print("Starting smart incremental fetch...")
        MAX_PAGES = 10
        regex_url = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
        regex_dict = re.compile(r"'code':\s*'([A-Za-z0-9_-]+)'")

        items_to_process = []
        hit_boundary = False
        cursor = None
        page_count = 1

        while not hit_boundary and page_count <= MAX_PAGES:
            print(f"Fetching chat page {page_count} (up to 20 messages)...")
            params = {"visual_message_return_type": "unseen", "direction": "older", "limit": 20}
            if cursor:
                params["cursor"] = cursor
                
            try:
                response = robust_api_call(cl.private_request, f"direct_v2/threads/{THREAD_ID}/", params=params)
                thread_data = response.get("thread", {})
                messages = thread_data.get("items", [])
                
                if not messages:
                    break
                    
                for msg in messages:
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
                
            except Exception as e:
                print(f"Error fetching page {page_count}: {e}")
                break

        items_to_process.reverse() 
        total_items = len(items_to_process)
        print(f"Total genuinely new posts discovered: {total_items}. Starting downloads...")

        # --- 5. Download & Upload Pipeline ---
        os.makedirs("downloads", exist_ok=True)
        scraped_reels = 0
        scraped_posts = 0

        for index, shortcode in enumerate(items_to_process, start=1):
            try:
                print(f"[{index}/{total_items}] Processing shortcode: {shortcode}")
                post = robust_api_call(instaloader.Post.from_shortcode, L.context, shortcode)
                robust_api_call(L.download_post, post, target="downloads")
                
                for filename in os.listdir("downloads"):
                    filepath = os.path.join("downloads", filename)
                    upload_path = None
                    target_folder_id = PARENT_FOLDER_ID
                    
                    if filename.endswith(".mp4"):
                        scraped_reels += 1
                        cap = cv2.VideoCapture(filepath)
                        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                        if total_frames > 0:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames / 2))
                            success, frame = cap.read()
                            if success:
                                upload_path = filepath.replace(".mp4", ".jpg")
                                cv2.imwrite(upload_path, frame)
                                target_folder_id = REELS_FOLDER_ID
                        cap.release()
                        if os.path.exists(filepath):
                            os.remove(filepath)
                    
                    elif filename.endswith((".jpg", ".webp")):
                        scraped_posts += 1
                        upload_path = filepath
                        
                    if upload_path and os.path.exists(upload_path):
                        target_name = f"{shortcode}_{os.path.basename(upload_path)}"
                        check_q = f"'{target_folder_id}' in parents and name = '{target_name}' and trashed = false"
                        existing_drive_files = robust_api_call(
                            drive_service.files().list(q=check_q, spaces='drive', fields='files(id)').execute
                        ).get('files', [])
                        
                        if existing_drive_files:
                            print(f"File {target_name} already exists. Skipping upload.")
                        else:
                            file_metadata = {'name': target_name, 'parents': [target_folder_id]}
                            media = MediaFileUpload(upload_path, mimetype='image/jpeg', resumable=True)
                            robust_api_call(drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute)
                        
                        os.remove(upload_path)

                # Only save database after successful processing
                processed_shortcodes.add(shortcode)
                save_database()

                if index % 5 == 0 and index < total_items:
                    cooldown = random.uniform(35.0, 60.0)
                    print(f"Pacing checkpoint: Resting for {cooldown:.1f}s...")
                    time.sleep(cooldown)
                else:
                    time.sleep(random.uniform(7.0, 15.0))

            except Exception as e:
                print(f"Skipping {shortcode} due to persistent error: {e}")
                time.sleep(random.uniform(10.0, 20.0))

        # --- 6. End-of-Run Drive Deduplication Sweep ---
        def cleanup_drive_folder_duplicates(folder_id, folder_label="Folder"):
            query = f"'{folder_id}' in parents and trashed = false"
            page_token = None
            grouped_files = {}

            while True:
                response = robust_api_call(drive_service.files().list(
                    q=query, spaces='drive', fields='nextPageToken, files(id, name, createdTime)', pageToken=page_token
                ).execute)

                for item in response.get('files', []):
                    grouped_files.setdefault(item['name'], []).append(item)

                page_token = response.get('nextPageToken', None)
                if not page_token:
                    break

            removed_count = 0
            for fname, file_list in grouped_files.items():
                if len(file_list) > 1:
                    file_list.sort(key=lambda x: x.get('createdTime', ''))
                    for duplicate in file_list[1:]:
                        robust_api_call(drive_service.files().delete(fileId=duplicate['id']).execute)
                        removed_count += 1
            return removed_count

        dupes_memes = cleanup_drive_folder_duplicates(PARENT_FOLDER_ID, "Memes Folder")
        dupes_reels = cleanup_drive_folder_duplicates(REELS_FOLDER_ID, "Reels Frames Folder")
        total_dupes_removed = dupes_memes + dupes_reels

        current_posts = get_folder_file_count(PARENT_FOLDER_ID)
        current_reels = get_folder_file_count(REELS_FOLDER_ID)
        total_drive_files = current_posts + current_reels
        
        # --- SUCCESS FEEDBACK MESSAGE ---
        success_msg = (
            f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n"
            f"✅ Session Completed!\n\n"
            f"Session Actions:\n"
            f"➕ New Downloads: {scraped_reels} Reels, {scraped_posts} Posts\n"
            f"🗑️ Dupes Resolved: {total_dupes_removed}\n\n"
            f"📊 Current Drive Capacity:\n"
            f"({current_reels} reels frames + {current_posts} posts = {total_drive_files} total currently in the drive)\n\n"
            f"🔗 Access Folder: https://drive.google.com/drive/folders/{PARENT_FOLDER_ID}"
        )
        robust_api_call(cl.direct_send, success_msg, thread_ids=[THREAD_ID]) 

    except Exception as critical_error:
        print(f"\nCRITICAL PIPELINE FAILURE: {critical_error}\n")
        
        # Determine if we can safely send an SOS message
        if isinstance(critical_error, (ClientForbiddenError, LoginRequired)):
            print("Meta blocked the session. Skipping SOS DM to prevent secondary crash.")
        else:
            try:
                error_msg = f"🤖 [Bot Auto-Reply] | Run #{RUN_NUMBER}\n❌ Scraping pipeline failed!\nReason: {str(critical_error)[:120]}"
                # Attempt to initialize client just for sending the error if it failed before initialization
                if 'cl' not in locals():
                    cl = Client()
                    cl.login_by_sessionid(SESSION_ID)
                cl.direct_send(error_msg, thread_ids=[THREAD_ID])
            except Exception as sos_error:
                print(f"Failed to send SOS message. Account is likely flagged. Error: {sos_error}")
        
        # Reraise the error so GitHub Actions reports a formal failure
        raise critical_error

    finally:
        # Guarantee local cleanup runs no matter how the script exits
        if os.path.exists("downloads"):
            for extra in os.listdir("downloads"):
                try:
                    os.remove(os.path.join("downloads", extra))
                except Exception:
                    pass

if __name__ == "__main__":
    main()
