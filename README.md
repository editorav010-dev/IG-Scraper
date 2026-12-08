<div align="center">

<!-- Optional Animated Hero Asset: uncomment after adding assets/hero-pipeline-banner.svg -->
<!-- <img src="assets/hero-pipeline-banner.svg" alt="IG-Scraper Animated Pipeline Banner" width="100%" /> -->

# IG-Scraper — Automated Instagram DM Media Pipeline

**Zero-cost, self-healing Instagram DM archiver powered by GitHub Actions, Tailscale residential exit nodes, OpenCV midpoint frame extraction, and a permanent Google Apps Script Drive Bridge.**

[![Pipeline Status](https://github.com/editorav010-dev/IG-Scraper/actions/workflows/main.yml/badge.svg)](https://github.com/editorav010-dev/IG-Scraper/actions/workflows/main.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![Tailscale Exit Node](https://img.shields.io/badge/Tailscale-OpenWrt%20%2B%20Android%20Failover-242424?style=flat-square&logo=tailscale&logoColor=white)
![Drive Backend](https://img.shields.io/badge/Google%20Drive-Apps%20Script%20Bridge-0F9D58?style=flat-square&logo=googledrive&logoColor=white)
![Schedule](https://img.shields.io/badge/Cron-Every%206%20Hours-blueviolet?style=flat-square&logo=githubactions&logoColor=white)
![Infrastructure Cost](https://img.shields.io/badge/Infra%20Cost-%240%2Fmonth-success?style=flat-square)

[Architecture](#-end-to-end-automation-pipeline) · [Automation Chain](#-automation-chain--execution-sequence) · [Components](#-component-breakdown) · [Reliability](#-reliability--anti-detection-engineering) · [Evolution & Fixes](#-evolution--engineering-postmortems) · [Setup](#-configuration--secrets)

</div>

---

## What This Project Does

**IG-Scraper** automatically archives Instagram posts, multi-slide carousels, and reel midpoint frames shared inside a target Instagram Direct Message thread into Google Drive—running unattended every **6 hours** on GitHub Actions at **$0/month** infrastructure cost.

Rather than running brittle browser automation from flagged cloud datacenter IPs or renewing expiring Google OAuth tokens every 7 days, the pipeline combines:
* **Residential Traffic Routing:** Ephemeral GitHub runners tunnel all outbound traffic through a home **OpenWrt router** (`100.74.173.3`) with automatic failover to an **Android smartphone** (`100.111.28.18`) over Tailscale.
* **Native Mobile API Scraping:** `instagrapi` replays a mobile device session profile (`en_IN`, UTC+5:30), extracts media payloads directly from DM JSON responses whenever embedded, and uses OpenCV to capture the exact midpoint JPEG frame from reels.
* **Permanent Tokenless Drive Sync:** A deployed Google Apps Script Web App (`Code.gs`) handles folder initialization, duplicate-checked uploads, and end-of-run deduplication natively inside Google Drive—no OAuth refresh tokens, no domain verification, and no 7-day expirations.
* **Stateful Self-Healing & Feedback:** Shortcodes and health state persist right back into Git after every run (`if: always()`), while a non-blocking DM auto-reply posts live run metrics and a tappable Drive link straight into the chat.

> [!NOTE]
> **Verified Production Status:** As of the latest recorded state (`pipeline_state.json`), the pipeline is active and healthy (`last_run_status: "SUCCESS"`, `circuit_open: false`, `consecutive_failures: 0`), with **2,091+** archived items recorded across `IG_SCRAPPED_MEMES` and `Reels_Frames` during recent runs.

---

## End-to-End Automation Pipeline

```mermaid
flowchart TD
    T1["Cron Trigger: Every 6 Hours\n0 */6 * * *"] --> RUNNER
    T2["Manual Trigger\nworkflow_dispatch"] --> RUNNER

    subgraph CI["GitHub Actions Runner (ubuntu-latest · Python 3.12)"]
        RUNNER["Checkout Repo & Install\ninstagrapi · requests · opencv-headless"] --> TS["Connect Ephemeral Tailscale Node\ntag:scraper · v1.82.0"]
        TS --> ROUTE{"Try Primary Exit Node\nOpenWrt Router 100.74.173.3"}
        ROUTE -->|"api.ipify.org OK"| IP_OK["Residential IP Verified"]
        ROUTE -->|"Timeout / Offline"| FALLBACK{"Try Fallback Exit Node\nPoco X6 Neo 5G 100.111.28.18"}
        FALLBACK -->|"api.ipify.org OK"| IP_OK
        FALLBACK -->|"Both Offline"| HALT_NET["HALT Pipeline (exit 1)\nZero Datacenter IP Leak"]

        IP_OK --> S0{"Stage 0: Circuit Breaker\npipeline_state.json"}
        S0 -->|"circuit_open = true &\nsame SESSION_HASH"| HALT_CB["Abort Before Contacting Meta\nProtect Account & IP"]
        S0 -->|"Healthy OR New\nSESSION_HASH Auto-Reset"| S1["Stage 1: Apps Script Bridge\naction: init_and_list"]

        S1 --> S2["Stage 2: Self-Heal Shortcode DB\nReconcile Drive Filenames -> processed_shortcodes.json"]
        S2 --> S3["Stage 3: Init Mobile IG Client\nFull JSON Session OR sessionid + device_profile.json"]
        S3 --> S4["Stage 4: LIFO DM Thread Scan\nUp to 20 pages x 20 msgs · Stop at Known Shortcode"]
        S4 --> S5["Stage 5: Isolated Download & Upload Loop\nIn-Memory Dedupe -> Video Midpoint Frame -> Base64 Upload"]
        S5 --> S6["Stage 6: Server-Side Drive Sweep\naction: dedupe_and_count"]
        S6 --> S7["Stage 7: Safe DM Auto-Reply +\nUpdate pipeline_state.json & Step Summary"]
    end

    S7 --> GIT["Git Auto-Commit (if: always())\nPush DB & State -> origin/main"]
    HALT_CB -.-> GIT
```

<!-- Optional Animated Failover Diagram: uncomment after adding assets/failover-routing.svg -->
<!-- <p align="center"><img src="assets/failover-routing.svg" alt="Tailscale Exit Node Failover Routing" width="90%" /></p> -->

---

## Automation Chain & Execution Sequence

Every scheduled or manual run follows a strict dependency chain. If residential IP routing fails, `bot.py` never executes. If the circuit breaker is tripped for an unchanged broken session, Meta is never contacted. Regardless of success or failure, the final Git persistence step runs (`if: always()`) so checkpointed progress and failure counters are never lost.

```mermaid
sequenceDiagram
    autonumber
    participant GHA as GitHub Actions (main.yml)
    participant TS as Tailscale Exit Node (Router / Phone)
    participant BOT as bot.py
    participant GAS as Google Apps Script (Code.gs)
    participant IG as Instagram Private API
    participant REPO as GitHub Repo (main)

    GHA->>TS: Bring up ephemeral node & set --exit-node
    TS-->>GHA: Verified public residential IP (api.ipify.org)
    GHA->>BOT: Execute python -u bot.py

    BOT->>BOT: Check pipeline_state.json & SHA-256 SESSION_HASH
    BOT->>GAS: POST action="init_and_list" (+ BRIDGE_SECRET)
    GAS-->>BOT: parent_id, parent_files[], reels_files[]
    BOT->>BOT: Self-heal processed_shortcodes.json from Drive filenames

    loop Paginate Older DMs (max 20 pages, 4-8s sleep)
        BOT->>IG: GET direct_v2/threads/{THREAD_ID}/
        IG-->>BOT: Messages + embedded media payloads (cached)
        Note over BOT: Stop immediately upon hitting any known shortcode
    end

    Note over BOT: Reverse queue to process oldest -> newest

    loop For Each New Shortcode (7-15s jitter, 35-60s rest every 5 items)
        BOT->>BOT: Check target_set in memory (skip if already in Drive)
        alt Video / Reel Slide
            BOT->>IG: Stream MP4 -> OpenCV midpoint frame -> JPEG
        else Image Slide
            BOT->>IG: Stream JPEG directly
        end
        BOT->>GAS: POST action="upload" (base64_data, filename, target)
        GAS-->>BOT: status="ok", result="uploaded" | "duplicate"
        BOT->>BOT: Atomic checkpoint -> processed_shortcodes.json
    end

    BOT->>GAS: POST action="dedupe_and_count"
    GAS-->>BOT: dupes_removed, current_posts, current_reels, parent_id
    BOT->>IG: direct_send(summary + protocol-free Drive link)
    BOT->>BOT: Write pipeline_state.json & GITHUB_STEP_SUMMARY
    GHA->>REPO: git add JSON files -> rebase -X theirs -> push origin main
```

---

## Component Breakdown

Click any section below to inspect the exact responsibilities, interfaces, and implementation details of each component.

<details>
<summary><b>1. Orchestrator & Network Failover — <code>.github/workflows/main.yml</code></b></summary>

* **Triggers:** Automated cron schedule every 6 hours (`0 */6 * * *`) plus on-demand manual runs via `workflow_dispatch`.
* **Lean Runner Setup:** Uses `ubuntu-latest` with Python `3.12` and installs only three packages (`instagrapi`, `requests`, `opencv-python-headless`)—Google Cloud SDKs are no longer needed.
* **Ephemeral Tailscale Tunnel:** Connects via `tailscale/github-action@v3` (pinned to `v1.82.0`, `tags: tag:scraper`, `retry: 5`, `timeout: 2m`) using OAuth client credentials so stale runner nodes self-clean after every run.
* **Two-Tier Residential Failover:**
  1. Sets `--exit-node="100.74.173.3"` (home OpenWrt Xiaomi Mi Router 4A Gigabit Edition) with `--accept-dns=false` and tests connectivity via `curl -s --max-time 15 https://api.ipify.org`.
  2. If the router is unreachable or times out, automatically falls back to `--exit-node="100.111.28.18"` (Poco X6 Neo 5G Android 15 node) and re-verifies public IP.
  3. **Zero-Leak Gate:** If both exit nodes fail to return a public IP, the step exits with code `1` immediately—preventing the runner from ever touching Instagram from an Azure datacenter IP.
* **Guaranteed State Commit (`if: always()`):** Stages `processed_shortcodes.json`, `pipeline_state.json`, and `device_profile.json` (if present), commits as `github-actions[bot]`, runs `git pull --rebase -X theirs origin main` to avoid race conflicts, and pushes back to `main`.

</details>

<details>
<summary><b>2. Core Scraper Engine — <code>bot.py</code></b></summary>

`bot.py` executes as an 8-stage state machine (Stages `0` through `7` plus isolated exception/cleanup handlers):

| Stage | Purpose | Key Implementation Details |
| :--- | :--- | :--- |
| **0 · Pre-Flight Circuit Breaker** | Prevents account bans on broken sessions | Hashes `SESSION_ID` (16-char SHA-256). Halts if `circuit_open` is `true` for the same hash; auto-resets immediately when a new secret is deployed. |
| **1 · Drive Bridge Init** | Loads Drive directory state in 1 call | Calls `call_drive_bridge("init_and_list")` (120s timeout, redirect-aware) to retrieve `parent_id`, `existing_parent_files`, and `existing_reels_files`. |
| **2 · DB Self-Healing** | Prevents drift between Git DB and Drive | Matches every Drive filename against `^([A-Za-z0-9_-]+)_\d{4}-\d{2}-\d{2}_`. Any shortcode present in Drive but missing from `processed_shortcodes.json` is restored automatically. |
| **3 · Mobile Client Init** | Emulates an Indian Android client | Sets `en_IN`, `IN`, UTC+5:30 (`19800`). Accepts either a full `session_settings.json` payload (detected via leading `{`) or a raw `sessionid` paired with `device_profile.json` (stripping cookies/auth tokens before saving the hardware profile). |
| **4 · LIFO Incremental Fetch** | Minimizes API calls to Meta | Fetches `direct_v2/threads/{THREAD_ID}/` (`limit=20`, up to `MAX_PAGES=20` = 400 messages). Recursively caches native embedded media dicts (`find_media_dicts_in_message`) and extracts shortcodes from both URLs and raw message dicts. Stops immediately upon hitting a known shortcode, then reverses the queue to process oldest-first. |
| **5 · Isolated Media Pipeline** | Downloads, extracts frames, uploads | Uses cached DM payloads first, falling back to `fetch_media_via_api` only for plain-text links. Skips files already in memory sets before downloading. For videos/reels, downloads `temp.mp4`, extracts the exact midpoint frame (`int(total_frames / 2)`) with OpenCV, validates non-zero JPEG size, deletes the MP4, base64-encodes the JPEG, and uploads via `action: "upload"`. Checkpoints `processed_shortcodes.json` after every shortcode and deletes `downloads/<shortcode>/` in `finally`. |
| **6 · Server-Side Dedupe & Count** | Guarantees clean Drive folders | Triggers `action: "dedupe_and_count"` on Google's servers to trash duplicate filenames (keeping the oldest copy) and return verified file counts. |
| **7 · Reporting & State Save** | Human visibility + health tracking | Dispatches formatted completion DM with protocol-free Drive link inside a non-blocking `try/except`, resets `consecutive_failures` to `0`, updates `pipeline_state.json`, and writes a clickable Markdown summary to `GITHUB_STEP_SUMMARY`. |

</details>

<details>
<summary><b>3. Permanent Storage Backend — Google Apps Script Bridge (<code>Code.gs</code>)</b></summary>

Hosted outside this repository under the owner's Google account as a deployed Web App (`Execute as: Me`, `Access: Anyone`, gated by a shared `BRIDGE_SECRET`). Based on the active client contract in `bot.py`, it exposes three JSON POST actions:

* **`init_and_list`:** Finds or creates `IG_SCRAPPED_MEMES` and its child folder `Reels_Frames`, returning `{ status: "ok", parent_id, parent_files, reels_files }`.
* **`upload`:** Accepts `{ target: "posts" | "reels", filename, mime_type, base64_data }`, performs a server-side filename duplicate check, decodes the JPEG, writes the file via `DriveApp`, and returns `result: "uploaded"` or `"duplicate"`.
* **`dedupe_and_count`:** Groups non-trashed files by name in both folders, retains the oldest creation timestamp, trashes newer duplicates, and returns `{ dupes_removed, current_posts, current_reels, parent_id }`.

</details>

<details>
<summary><b>4. Persistent State & Database Files</b></summary>

* **`processed_shortcodes.json`:** Sorted JSON array of completed Instagram shortcodes (currently tracking hundreds of archived posts/reels from `DKCWsXtTffA` onward). Acts as the LIFO stop boundary during DM pagination and is checkpointed atomically after every single shortcode.
* **`pipeline_state.json`:** Tracks `circuit_open`, `consecutive_failures`, `last_run_status`, `last_error`, `session_hash`, and `last_success_utc`. Written atomically via `.tmp` + `os.replace()` to prevent file corruption on crashes.
* **`device_profile.json` *(fallback mode only)*:** Persists simulated Android hardware identifiers when running with a raw `sessionid` cookie (unused when `SESSION_ID` contains a full `session_settings.json` dump; cookies and auth tokens are stripped prior to saving).

</details>

<details>
<summary><b>5. Companion Home Infrastructure & Local Tooling (External to Repo)</b></summary>

* **Primary Exit Node:** Xiaomi Mi Router 4A Gigabit Edition flashed with **OpenWrt**, running Tailscale (`100.74.173.3`) configured for persistence via `rc.local` and a cron-based watchdog.
* **Secondary Exit Node:** **Poco X6 Neo 5G** (Android 15) running the Tailscale exit node (`100.111.28.18`) as an automatic mobile-network failover.
* **Local Session Utility (`dump_session.py`):** Companion Windows Python script used locally on home Wi-Fi to attach a fresh browser `sessionid` via `cl.login_by_sessionid()`, export a complete mobile `session_settings.json`, and print account-specific `THREAD_ID` values when onboarding a new account.

</details>

---

## Reliability & Anti-Detection Engineering

Every safeguard in `bot.py` and `main.yml` maps directly to concrete code rather than generic retry wrappers:

### Circuit Breaker State Machine

```mermaid
stateDiagram-v2
    [*] --> Healthy
    Healthy --> Healthy: Run succeeds\n(failures = 0, last_success_utc updated)
    Healthy --> Degraded: Transient error\n(failures += 1, SOS DM attempted)
    Degraded --> Healthy: Next run succeeds\n(failures reset to 0)
    Degraded --> CircuitOpen: failures >= 3
    Healthy --> CircuitOpen: Auth failure\n(ClientForbiddenError / LoginRequired /\nlogin_required / user_has_logged_out)
    CircuitOpen --> CircuitOpen: Scheduled run with SAME SESSION_HASH\n(Instant sys.exit(1) before Meta API)
    CircuitOpen --> Healthy: New SESSION_ID secret detected\n(Hash mismatch auto-resets breaker)
```

### Real Safeguards Built Into the Current Code

* **Humanized Pacing & Jitter:**
  * **Between DM chat pages:** `4.0–8.0s` random sleep.
  * **Between individual posts:** `7.0–15.0s` random jitter.
  * **Batch cooldown checkpoint:** Every 5th item (`index % 5 == 0`), the bot pauses for `35.0–60.0s`.
  * **Error backoff:** Individual item failures pause `10.0–20.0s` and skip adding the shortcode to `processed_shortcodes.json` so it automatically retries on the next run.
  * **API retries (`robust_api_call`):** Up to `3` attempts with exponential backoff `(2 ** attempt) + random.uniform(1.5, 3.5)`.
* **Zero-Waste Media Extraction:** Because `find_media_dicts_in_message()` recursively extracts embedded media objects straight from the DM thread JSON response, most posts and reels are downloaded without making extra `media/{pk}/info/` API calls.
* **Dual-Layer Deduplication:** Filenames are checked in memory against `existing_parent_files` / `existing_reels_files` **before** downloading media bytes, checked again server-side during `upload`, and swept clean at the end of every run via `dedupe_and_count`.
* **Atomic Local Persistence & Disk Hygiene:** All JSON writes go through `save_json_atomic()` (write `.tmp` → `os.replace()`). Each shortcode downloads into an isolated `downloads/<shortcode>/` folder removed in `finally`, temporary `.mp4` files are deleted immediately after midpoint frame extraction, and the entire `downloads/` directory is wiped on exit.
* **Decoupled Error Classification:** `DriveBridgeError` is isolated from Instagram auth exceptions—a temporary Google Apps Script hiccup will not falsely mark your Instagram session as logged out.
* **Non-Blocking DM Delivery:** The final status DM is wrapped in a `try/except` block so Meta DM delivery limits can never fail an already-completed archive run.

---

## Evolution & Engineering Postmortems

This pipeline didn't start in its current form. Every major architectural piece exists because an earlier approach broke in production. Expand each postmortem below to see the exact problem, root cause, and implemented fix.

<details>
<summary><b>1. Datacenter IP Blocking → OpenWrt + Android Tailscale Residential Failover</b></summary>

* **Problem:** Running Instagram scrapers directly from GitHub Actions exposes Microsoft Azure datacenter IP ranges, which Meta aggressively flags with `403` / `login_required` blocks.
* **Root Cause:** Automated requests originating from cloud ASNs fail Meta's IP reputation checks regardless of valid session cookies.
* **Solution:** Flashed **OpenWrt** onto a Xiaomi Mi Router 4A Gigabit Edition (`100.74.173.3`) with persistent startup (`rc.local`) and a cron watchdog to act as a 24/7 residential Tailscale exit node, backed by a **Poco X6 Neo 5G** (`100.111.28.18`) automatic failover. Added a hard `api.ipify.org` verification gate in `main.yml` that aborts the run if neither residential node routes traffic.

</details>

<details>
<summary><b>2. Browser Cookie Rejection &amp; Bloks <code>NoneType</code> Login Crash → Mobile <code>session_settings.json</code> Export</b></summary>

* **Problem:** Pasting raw desktop browser `sessionid` cookies repeatedly triggered immediate `login_required` errors. Attempting a local username/password login via `cl.login()` crashed inside `instagrapi`'s `password_publickeys()` with `TypeError: int() argument must be a string... not 'NoneType'`.
* **Root Cause:**
  1. Desktop browser cookies lack matching Android mobile device fingerprints and companion headers expected by `i.instagram.com/api/v1/`.
  2. Meta stripped the `ig-set-password-encryption-key-id` header during unauthenticated Bloks login key-sync requests on residential Indian ISP networks.
* **Solution:** Built a local `dump_session.py` workflow that bypasses password encryption by attaching a fresh Incognito `sessionid` via `cl.login_by_sessionid()` on home Wi-Fi, verifies `cl.account_info()`, and exports the complete mobile fingerprint + cookie jar (`session_settings.json`). `bot.py` detects the leading `{` in `SESSION_ID` and loads the full mobile settings directly.

</details>

<details>
<summary><b>3. HTTP 403 Crash on DM Status Links → Protocol-Free URL + GitHub Step Summary</b></summary>

* **Problem:** Including a clickable `https://drive.google.com/...` URL inside the completion DM caused `cl.direct_send()` to fail with HTTP `403` / `LoginRequired`. Removing the URL fixed the crash (as seen in Run #153) but left users without a direct link to the Drive folder.
* **Root Cause:** When `instagrapi` detects `https://` in a message body, it automatically routes the request to Instagram's restricted rich link-preview endpoint (`/broadcast/link/`), which Meta blocks for automated sessions.
* **Solution:** Formatted the DM link without the protocol (`drive.google.com/drive/folders/{PARENT_FOLDER_ID}`) so `instagrapi` uses the standard plain-text DM endpoint while mobile clients still recognize the domain, paired with a full clickable Markdown link in `GITHUB_STEP_SUMMARY` and a non-blocking `try/except` wrapper around `direct_send`.

</details>

<details>
<summary><b>4. 7-Day Google OAuth Token Expiry &amp; Domain Lockout → Permanent Google Apps Script Bridge</b></summary>

* **Problem:** On Run #217, the pipeline crashed at Step 1 with `google.auth.exceptions.RefreshError: invalid_grant: Bad Request`. Worse, `robust_api_call()` caught `RefreshError` and re-raised it as `LoginRequired`, falsely tripping the Instagram circuit breaker. Moving the Google Cloud OAuth app from `Testing` to `In production` was blocked because the Branding page demanded authorised top-level domain configuration and kept the **Save** button disabled without a verified custom domain.
* **Root Cause:** Google expires OAuth refresh tokens every 7 days for apps in `Testing` mode, and Cloud Console's OAuth branding flow introduces unnecessary domain friction for a zero-cost personal automation script.
* **Solution:** Replaced the entire `google-api-python-client` / OAuth stack with a self-contained **Google Apps Script Web App** (`Code.gs`) executing natively under the Drive owner's account and protected by `APPS_SCRIPT_SECRET`. This eliminated 3 rotating OAuth secrets, cut runner install times, moved deduplication server-side into 1 HTTP call, and isolated `DriveBridgeError` from Instagram's circuit breaker.

</details>

<details>
<summary><b>5. Silent CI Failover Failure (Blank Node IPs) → Hardcoded Private Tailscale CGNAT IPs</b></summary>

* **Problem:** Immediately after migrating `main.yml`, the workflow failed in 25 seconds with `Run ROUTER_IP=""` and `Falling back to Poco Phone ()...` even though both nodes showed `Connected` in the Tailscale admin console.
* **Root Cause:** The updated workflow referenced `${{ secrets.ROUTER_IP }}` and `${{ secrets.PHONE_IP }}`, which were undefined in GitHub Secrets and silently evaluated to empty strings.
* **Solution:** Declared the private Tailscale CGNAT addresses (`100.74.173.3` and `100.111.28.18`) directly in `main.yml`. Because `100.64.0.0/10` Tailscale IPs are only routable inside the authenticated tailnet, this eliminates missing-secret failures without exposing public infrastructure.

</details>

<details>
<summary><b>6. Account Checkpoint (`challenge_required`) &amp; Account Migration → Clean Account Onboarding</b></summary>

* **Problem:** On Run #234—after the Apps Script Bridge connected cleanly and indexed 2,091 Drive files—Instagram returned `400 Client Error` (`AccountSuspended: challenge_required`) on the DM thread fetch, eventually burning the old scraper account.
* **Root Cause:** Accumulated session/device churn triggered Meta's account security checkpoint, and because `challenge_required` wasn't treated as an immediate halt condition, `robust_api_call()` retried the endpoint 3 times plus an SOS DM attempt.
* **Solution:** Migrated cleanly to a fresh Instagram account warmed up on home Wi-Fi, updated `dump_session.py` to discover the new account's unique numeric `THREAD_ID` alongside `session_settings.json`, and updated `SESSION_ID` and `THREAD_ID` secrets while preserving all existing Drive files and `processed_shortcodes.json`.

</details>

---

## Current Implementation vs. Retired & Known Items

| Area | Current Status in Repo | Notes |
| :--- | :--- | :--- |
| **Google Apps Script Bridge** | **Active** (`bot.py`, `main.yml`) | Replaced Google Cloud OAuth v3 completely (`googleapiclient` & `google-auth` removed). |
| **Tailscale Dual-Node Failover** | **Active** (`main.yml`) | Primary OpenWrt (`100.74.173.3`) → Fallback Poco X6 Neo 5G (`100.111.28.18`) → Hard abort if both fail. |
| **Circuit Breaker (`login_required`)** | **Active** (`bot.py`) | Trips immediately on `ClientForbiddenError`, `LoginRequired`, `login_required`, `user_has_logged_out`, or 3 consecutive failures. |
| **`challenge_required` Fast-Halt** | **Not Yet Patched in `bot.py`** | Discussed after Run #234, but `robust_api_call()` and `is_ig_auth_error` in the current `bot.py` still retry `challenge_required` 3 times before failing. |
| **`APPS_SCRIPT_SECRET` Fallback** | **Hardcoded Default in `bot.py`** | Line 22 falls back to a default key string if the env var is missing—rotate and make strictly required (`os.environ['APPS_SCRIPT_SECRET']`) before making the repository public. |
| **`Code.gs` / `dump_session.py` / OpenWrt Watchdog** | **External Companion Tooling** | Deployed on Google Apps Script, local Windows PC, and OpenWrt router respectively rather than committed to this repository. |

---

## Sample DM Auto-Reply Output

<!-- Optional Vector Card Asset: uncomment after adding assets/dm-feedback-card.svg -->
<!-- <p align="center"><img src="assets/dm-feedback-card.svg" alt="Bot Auto-Reply DM Preview" width="480" /></p> -->

```text
🤖 [Bot Auto-Reply] | Run #153
✅ Session Completed!

Session Actions:
➕ New Downloads: 30 Reels, 38 Posts
🗑️ Dupes Resolved: 0

📊 Current Drive Capacity:
(320 reels frames + 793 posts = 1113 total currently in the drive)

🔗 Drive: [drive.google.com/drive/folders/](https://drive.google.com/drive/folders/)<PARENT_FOLDER_ID>
```

> [!TIP]
> Every successful run also appends a clickable `[Open in Google Drive](https://drive.google.com/drive/folders/...)` link and run stats directly to the **GitHub Actions Job Summary** tab.

---

## Configuration & Secrets

Configure the following **Repository Secrets** under **Settings → Secrets and variables → Actions**:

| Secret Name | Required By | Description |
| :--- | :--- | :--- |
| `TS_OAUTH_CLIENT_ID` | `main.yml` | Tailscale OAuth client ID authorized for `tag:scraper`. |
| `TS_OAUTH_SECRET` | `main.yml` | Tailscale OAuth client secret for ephemeral runner auth. |
| `SESSION_ID` | `bot.py` | Full mobile `session_settings.json` string (recommended) or raw Instagram `sessionid` cookie. Updating this secret automatically resets an open circuit breaker. |
| `THREAD_ID` | `bot.py` | Numeric Instagram DM thread ID specific to the active scraper account. |
| `APPS_SCRIPT_URL` | `bot.py` | Deployed Google Apps Script Web App URL (`https://script.google.com/macros/s/.../exec`). |
| `APPS_SCRIPT_SECRET` | `bot.py` | Shared authentication key matching `BRIDGE_SECRET` inside `Code.gs`. |

> [!WARNING]
> **Security Hygiene Before Publishing:** Never commit `session_settings.json` or raw cookies to Git. If you switch this repository to public, remove the fallback secret string on line 22 of `bot.py` and rotate `BRIDGE_SECRET` in both Apps Script and GitHub Secrets.
