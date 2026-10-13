import os
import re
import cv2
import instaloader
from instagrapi import Client
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# --- Configuration & Credentials ---
SESSION_ID = os.environ['SESSION_ID']
THREAD_ID = int(os.environ['THREAD_ID'])
GDRIVE_FOLDER_ID = os.environ['GDRIVE_FOLDER_ID']

# Authenticate via Personal OAuth User Token (Uses your 15 GB quota)
creds = Credentials(
    token=None,
    refresh_token=os.environ['GDRIVE_REFRESH_TOKEN'],
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ['GDRIVE_CLIENT_ID'],
    client_secret=os.environ['GDRIVE_CLIENT_SECRET'],
    scopes=['https://www.googleapis.com/auth/drive.file']
)
drive_service = build('drive', 'v3', credentials=creds)

# Instagram API
cl = Client()
cl.login_by_sessionid(SESSION_ID)
L = instaloader.Instaloader(download_video_thumbnails=False, save_metadata=False, download_comments=False)
L.context._session.cookies.set('sessionid', SESSION_ID, domain='.instagram.com')

# --- State Management ---
STATE_FILE = "last_seen.txt"
last_seen_id = None
if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r") as f:
        last_seen_id = f.read().strip()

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
        msg_str = str(msg.model_dump())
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
        
        for filename in os.listdir("downloads"):
            filepath = os.path.join("downloads", filename)
            upload_path = None
            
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
                os.remove(filepath)
                
            elif filename.endswith(".jpg"):
                upload_path = filepath
                
            if upload_path and os.path.exists(upload_path):
                file_metadata = {'name': os.path.basename(upload_path), 'parents': [GDRIVE_FOLDER_ID]}
                media = MediaFileUpload(upload_path, mimetype='image/jpeg')
                drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute()
                print(f"Uploaded: {os.path.basename(upload_path)}")
                os.remove(upload_path)

    except Exception as e:
        print(f"Failed processing {shortcode}: {e}")

# Save state
with open(STATE_FILE, "w") as f:
    f.write(new_messages[0].id)
print("Pipeline complete.")
