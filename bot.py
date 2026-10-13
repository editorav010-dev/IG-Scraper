import os
import json
import re
import cv2
import instaloader
from instagrapi import Client
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# --- Configuration & Credentials ---
SESSION_ID = os.environ['SESSION_ID']
THREAD_ID = int(os.environ['THREAD_ID'])
GDRIVE_FOLDER_ID = os.environ['GDRIVE_FOLDER_ID']
CREDS_JSON = json.loads(os.environ['GDRIVE_CREDENTIALS'])

# --- Initialization ---
# 1. Drive API
scopes = ['https://www.googleapis.com/auth/drive.file']
creds = Credentials.from_service_account_info(CREDS_JSON, scopes=scopes)
drive_service = build('drive', 'v3', credentials=creds)

# 2. Instagram API
cl = Client()
cl.login_by_sessionid(SESSION_ID)
L = instaloader.Instaloader(download_video_thumbnails=False, save_metadata=False, download_comments=False)
L.context._session.cookies.set('sessionid', SESSION_ID, domain='.instagram.com')

# --- State Management ---
# Reads the last processed message ID so we don't download the whole chat every time
STATE_FILE = "last_seen.txt"
last_seen_id = None
if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r") as f:
        last_seen_id = f.read().strip()

# Fetch recent messages (grabbing 50 to cover an hour of high activity)
messages = cl.direct_messages(THREAD_ID, amount=50)

new_messages = []
for msg in messages:
    if msg.id == last_seen_id:
        break
    new_messages.append(msg)

if not new_messages:
    print("No new messages found.")
    exit()

# --- Extraction Logic ---
shortcodes = set()
regex_url = re.compile(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)")
regex_dict = re.compile(r"'code':\s*'([A-Za-z0-9_-]+)'")

for msg in new_messages:
    try:
        msg_str = str(msg.dict())
    except:
        msg_str = str(msg)
        
    for match in regex_url.findall(msg_str) + regex_dict.findall(msg_str):
        shortcodes.add(match)

print(f"Found {len(shortcodes)} new posts/reels to process.")

# --- Processing & Uploading ---
os.makedirs("downloads", exist_ok=True)

for shortcode in shortcodes:
    try:
        post = instaloader.Post.from_shortcode(L.context, shortcode)
        L.download_post(post, target="downloads")
        
        # Scan the downloads folder for what was just grabbed
        for filename in os.listdir("downloads"):
            filepath = os.path.join("downloads", filename)
            upload_path = None
            
            # If it's a video, extract the middle frame
            if filename.endswith(".mp4"):
                cap = cv2.VideoCapture(filepath)
                total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                if total_frames > 0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, int(total_frames / 2))
                    success, frame = cap.read()
                    if success:
                        upload_path = filepath.replace(".mp4", ".jpg")
                        cv2.imwrite(upload_path, frame)
                cap.release()
                os.remove(filepath) # Delete the heavy MP4 immediately
                
            # If it's an image (either naturally downloaded or just extracted)
            elif filename.endswith(".jpg"):
                upload_path = filepath
                
            # Upload to Google Drive
            if upload_path and os.path.exists(upload_path):
                file_metadata = {'name': os.path.basename(upload_path), 'parents': [GDRIVE_FOLDER_ID]}
                media = MediaFileUpload(upload_path, mimetype='image/jpeg')
                drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute()
                print(f"Uploaded: {os.path.basename(upload_path)}")
                os.remove(upload_path) # Clean up the local runner storage

    except Exception as e:
        print(f"Failed processing {shortcode}: {e}")

# --- Save New State ---
# Write the ID of the most recent message so the next hourly run starts from here
with open(STATE_FILE, "w") as f:
    f.write(new_messages[0].id)
print("Pipeline complete.")
