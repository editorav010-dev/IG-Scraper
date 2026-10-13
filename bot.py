import os
import json
import re
import time
import cv2
import instaloader
from instagrapi import Client
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# --- Configuration & Secrets ---
SESSION_ID = os.environ['SESSION_ID']
THREAD_ID = int(os.environ['THREAD_ID'])
GDRIVE_PARENT_ID = os.environ['GDRIVE_FOLDER_ID']
DB_FILE = "processed_shortcodes.json"

# --- 1. Google Drive Authentication ---
creds = Credentials(
    token=None,
    refresh_token=os.environ['GDRIVE_REFRESH_TOKEN'],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ['GDRIVE_CLIENT_ID'],
    client_secret=os.environ['GDRIVE_CLIENT_SECRET'],
    scopes=['https://www.googleapis.com/auth/drive']
)
drive_service = build('drive', 'v3', credentials=creds)

def get_or_create_subfolder(folder_name, parent_id):
    """Finds or creates a subfolder inside the designated parent folder."""
    query = (
        f"mimeType = 'application/vnd.google-apps.folder' and "
        f"name = '{folder_name}' and "
        f"'{parent_id}' in parents and "
        f"trashed = false"
    )
    results = drive_service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
    files = results.get('files', [])
    if files:
        return files[0]['id']
    
    file_metadata = {
        'name': folder_name,
        'mimeType': 'application/vnd.google-apps.folder',
        'parents': [parent_id]
    }
    folder = drive_service.files().create(body=file_metadata, fields='id').execute()
    print(f"Created new Drive subfolder: '{folder_name}'")
    return folder['id']

# Get or create the dedicated folder for Reel frames
REELS_FOLDER_ID = get_or_create_subfolder("Reels_Frames", GDRIVE_PARENT_ID)

# --- 2. Instagram & Instaloader Initialization ---
cl = Client()
cl.login_by_sessionid(SESSION_ID)

L = instaloader.Instaloader(
    download_video_thumbnails=False,
    save_metadata=False,
    download_comments=False,
    post_metadata_txt_pattern=""
)
L.context._session.cookies.set('sessionid', SESSION_ID, domain='.instagram.com')

# --- 3. Persistent Database (Deduplication Ledger) ---
if os.path.exists(DB_FILE):
    with open(DB_FILE, "r") as f:
        try:
            processed_shortcodes = set(json.load(f))
        except json.JSONDecodeError:
            processed_shortcodes = set()
    fetch_amount = 100  # Checks the last 100 messages every 30 minutes
    print(f"Loaded database: {len(processed_shortcodes)} existing posts tracked.")
else:
    processed_shortcodes = set()
    fetch_amount = 100000  # First run backfills everything
    print("No database found. Starting FULL HISTORICAL BACKFILL...")

# --- 4. Message Extraction ---
print(f"Fetching messages (amount={fetch_amount})...")
messages = cl.direct_messages(THREAD_ID, amount=fetch_amount)
print(f"Retrieved {len(messages)} messages.")

regex_url = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
regex_dict = re.compile(r"'code':\s*'([A-Za-z0-9_-]+)'")

new_shortcodes = []

# Process chronological order (oldest to newest)
for msg in reversed(messages):
    try:
        msg_str = str(msg.model_dump())
    except:
        msg_str = str(msg)
        
    found_codes = regex_url.findall(msg_str) + regex_dict.findall(msg_str)
    for code in found_codes:
        # STRICT DEDUPLICATION: Ignores anything previously logged or already queued
        if code not in processed_shortcodes and code not in new_shortcodes:
            new_shortcodes.append(code)

print(f"Identified {len(new_shortcodes)} genuinely new posts/reels to extract.")

# --- 5. Download, Frame Extract & Upload Pipeline ---
os.makedirs("downloads", exist_ok=True)

for index, shortcode in enumerate(new_shortcodes, start=1):
    try:
        print(f"[{index}/{len(new_shortcodes)}] Processing: {shortcode}")
        post = instaloader.Post.from_shortcode(L.context, shortcode)
        L.download_post(post, target="downloads")
        
        for filename in os.listdir("downloads"):
            filepath = os.path.join("downloads", filename)
            upload_path = None
            target_folder_id = GDRIVE_PARENT_ID
            
            # Case 1: Video/Reel -> Extract middle frame, target the Reels_Frames folder
            if filename.endswith(".mp4"):
                cap = cv2.VideoCapture(filepath)
                total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                if total_frames > 0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames / 2))
                    success, frame = cap.read()
                    if success:
                        upload_path = filepath.replace(".mp4", ".jpg")
                        cv2.imwrite(upload_path, frame)
                        target_folder_id = REELS_FOLDER_ID  # Route to Reels subfolder
                cap.release()
                if os.path.exists(filepath):
                    os.remove(filepath)  # Immediately delete original video
            
            # Case 2: Standard Post Image -> target the parent folder
            elif filename.endswith((".jpg", ".webp")):
                upload_path = filepath
                target_folder_id = GDRIVE_PARENT_ID
                
            # Execute upload
            if upload_path and os.path.exists(upload_path):
                file_metadata = {
                    'name': f"{shortcode}_{os.path.basename(upload_path)}",
                    'parents': [target_folder_id]
                }
                media = MediaFileUpload(upload_path, mimetype='image/jpeg')
                drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute()
                print(f"Uploaded to Drive: {file_metadata['name']}")
                os.remove(upload_path)

        # Mark shortcode as processed
        processed_shortcodes.add(shortcode)
        time.sleep(2)  # Protective throttle

    except Exception as e:
        print(f"Error handling {shortcode}: {e}")

# Clean up downloads folder leftovers
for extra in os.listdir("downloads"):
    try:
        os.remove(os.path.join("downloads", extra))
    except:
        pass

# --- 6. Synchronize State ---
with open(DB_FILE, "w") as f:
    json.dump(list(processed_shortcodes), f, indent=2)

print("Run complete. Database synchronized.")
