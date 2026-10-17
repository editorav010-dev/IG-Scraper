import os
import json
import re
import time
import random
import cv2
import instaloader
from instagrapi import Client
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# --- Configuration & Secrets ---
SESSION_ID = os.environ['SESSION_ID']
THREAD_ID = int(os.environ['THREAD_ID'])
DB_FILE = "processed_shortcodes.json"
FETCH_MESSAGE_DEPTH = 600  # Wide window to capture an entire 24h cycle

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
    results = drive_service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
    files = results.get('files', [])
    if files:
        return files[0]['id']
    file_metadata = {'name': folder_name, 'mimeType': 'application/vnd.google-apps.folder'}
    if parent_id:
        file_metadata['parents'] = [parent_id]
    folder = drive_service.files().create(body=file_metadata, fields='id').execute()
    return folder['id']

PARENT_FOLDER_ID = get_or_create_folder("IG_SCRAPPED_MEMES")
REELS_FOLDER_ID = get_or_create_folder("Reels_Frames", PARENT_FOLDER_ID)

# --- 2. Instagram Initialization (Tailscale handles OS-level tunnel) ---
cl = Client()
cl.login_by_sessionid(SESSION_ID)

L = instaloader.Instaloader(
    download_video_thumbnails=False,
    save_metadata=False,
    download_comments=False,
    post_metadata_txt_pattern=""
)
L.context._session.cookies.set('sessionid', SESSION_ID, domain='.instagram.com')

# --- 3. Persistent Database ---
if os.path.exists(DB_FILE):
    with open(DB_FILE, "r") as f:
        try:
            processed_shortcodes = set(json.load(f))
        except json.JSONDecodeError:
            processed_shortcodes = set()
else:
    processed_shortcodes = set()

def save_database():
    with open(DB_FILE, "w") as f:
        json.dump(list(processed_shortcodes), f, indent=2)

# --- 4. Smart Incremental Extraction (LIFO Boundary Pagination) ---
print("Starting smart incremental fetch...")

regex_url = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
regex_dict = re.compile(r"'code':\s*'([A-Za-z0-9_-]+)'")

items_to_process = []
hit_boundary = False
cursor = None
page_count = 1

while not hit_boundary:
    print(f"Fetching chat page {page_count} (20 messages)...")
    params = {"visual_message_return_type": "unseen", "direction": "older", "limit": 20}
    if cursor:
        params["cursor"] = cursor
        
    try:
        # Manually control pagination to prevent the library from bursting requests
        response = cl.private_request(f"direct_v2/threads/{THREAD_ID}/", params=params)
        thread_data = response.get("thread", {})
        messages = thread_data.get("items", [])
        
        if not messages:
            print("No more messages found in thread.")
            break
            
        for msg in messages:
            msg_str = str(msg)
            found_codes = regex_url.findall(msg_str) + regex_dict.findall(msg_str)
            
            for code in found_codes:
                if code in processed_shortcodes:
                    print(f"Boundary reached: Found previously processed shortcode {code}.")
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
        # Humanized pause between fetching pages
        time.sleep(random.uniform(4.0, 8.0))
        
    except Exception as e:
        print(f"Error fetching page {page_count}: {e}")
        break

# Reverse to process chronologically (oldest to newest)
items_to_process.reverse() 

total_items = len(items_to_process)
print(f"Total genuinely new posts discovered: {total_items}. Starting downloads...")
# --- 5. Download & Upload Pipeline ---
os.makedirs("downloads", exist_ok=True)

# Initialize feedback counters
scraped_reels = 0
scraped_posts = 0

# Wrap the execution in a master Try/Except block to catch catastrophic failures
try:
    for index, shortcode in enumerate(items_to_process, start=1):
        try:
            print(f"[{index}/{total_items}] Processing shortcode: {shortcode}")
            post = instaloader.Post.from_shortcode(L.context, shortcode)
            L.download_post(post, target="downloads")
            
            for filename in os.listdir("downloads"):
                filepath = os.path.join("downloads", filename)
                upload_path = None
                target_folder_id = PARENT_FOLDER_ID
                
                if filename.endswith(".mp4"):
                    scraped_reels += 1  # Increment Reel Counter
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
                    scraped_posts += 1  # Increment Post Counter
                    upload_path = filepath
                    
                if upload_path and os.path.exists(upload_path):
                    file_metadata = {
                        'name': f"{shortcode}_{os.path.basename(upload_path)}",
                        'parents': [target_folder_id]
                    }
                    media = MediaFileUpload(upload_path, mimetype='image/jpeg')
                    drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute()
                    os.remove(upload_path)

            # Mark processed and save immediately
            processed_shortcodes.add(shortcode)
            save_database()

            # Humanized Pacing Controls
            if index % 5 == 0 and index < total_items:
                cooldown = random.uniform(35.0, 60.0)
                print(f"Pacing checkpoint ({index}/{total_items}): Resting for {cooldown:.1f}s...")
                time.sleep(cooldown)
            else:
                jitter = random.uniform(7.0, 15.0)
                time.sleep(jitter)

        except Exception as e:
            print(f"Skipping {shortcode} due to error: {e}")
            time.sleep(random.uniform(10.0, 20.0))

    # --- SUCCESS FEEDBACK MESSAGE ---
    total_scraped = scraped_reels + scraped_posts
    
    # We only send a message if actual memes were downloaded to prevent spamming the GC on empty days
    if total_scraped > 0:
        success_msg = (
            f"🤖 [Bot Auto-Reply]\n"
            f"✅ 24h Scraping Session Completed!\n"
            f"Total New Memes Backed Up: {total_scraped}\n"
            f"📸 Image Posts: {scraped_posts}\n"
            f"🎥 Reels: {scraped_reels}"
        )
        # Send the direct message to the group chat
        cl.direct_send(success_msg, thread_ids=[THREAD_ID]) 

except Exception as critical_error:
    # --- FAILURE FEEDBACK MESSAGE ---
    error_msg = f"🤖 [Bot Auto-Reply]\n❌ Scraping pipeline failed!\nReason: {str(critical_error)[:120]}"
    try:
        # Attempt to send the SOS text. This works unless the account itself was banned.
        cl.direct_send(error_msg, thread_ids=[THREAD_ID])
    except Exception:
        print("Failed to send error message. Account flagged or session expired.")
    
    # Re-raise the error so GitHub Actions correctly marks the workflow as "Failed"
    raise

finally:
    # Cleanup lingering files whether it succeeded or failed
    for extra in os.listdir("downloads"):
        try:
            os.remove(os.path.join("downloads", extra))
        except Exception:
            pass

    print("24-Hour pipeline execution safely closed.")
