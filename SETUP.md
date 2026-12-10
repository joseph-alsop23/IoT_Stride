# Stride setup guide

Follow the parts in order. Each part ends with a check, so you know it worked before moving on.
Replace `PROJECT` everywhere with your Firebase project ID (e.g. `stride-4f2a1`).

| Part | What | Time |
|---|---|---|
| A | Tools on your laptop | 10 min |
| B | Firebase project, billing guard, web app config | 10 min |
| C | Auth accounts, Realtime Database, Firestore, Storage | 10 min |
| D | Deploy the web app, get your UID, lock down the rules | 10 min |
| E | Google Health API (OAuth client) | 10 min |
| F | Cloud Functions (Google Health + Open-Meteo) | 15 min |
| G | ESP32 firmware for the three nodes | 20 min |
| H | First end-to-end test | 15 min |

---

## A. Tools on your laptop (Windows)

1. Install **Node.js LTS** from nodejs.org (tick "add to PATH").
2. Open PowerShell: `npm install -g firebase-tools` then `firebase --version` (should print 13 or newer).
3. Install **Python 3.12** from python.org (tick "Add python.exe to PATH"). Check: `py -3.12 --version`.
4. Arduino IDE 2 with the **esp32 by Espressif** board package (you already have it; any 3.x or 4.x version works).
5. Put this folder in a **private** GitHub repo now (make it public only at submission). In the `stride` folder:
   ```
   git init -b main
   copy tools\hooks\pre-commit .git\hooks\pre-commit
   git add .
   git commit -m "Stride: firmware, Firebase backend, web app, tools"
   gh repo create stride --private --source=. --push
   ```
   `.gitignore` keeps secrets out, and the hook refuses any commit containing them.

**Check:** `firebase --version` and `py -3.12 --version` both print a version.

---

## B. Firebase project

1. Go to https://console.firebase.google.com → **Create a project** → name `stride` → turn **Google Analytics off** → Create.
2. Bottom-left **Spark** → **Upgrade** → **Blaze** → link or create a billing account with your card.
3. Budget alert: in the upgrade dialog (or Google Cloud console → Billing → **Budgets & alerts**) create a budget of **£1** with alerts at 50/90/100 %. Expected real cost is £0–£0.05 a month.
4. Project overview → **Add app** → Web (`</>`) → nickname `stride-web` → tick **Also set up Firebase Hosting** → Register.
5. Copy the `firebaseConfig` values into `firebase/web/firebase-config.js`.
6. Put the project ID into `firebase/.firebaserc` (replace `YOUR_FIREBASE_PROJECT_ID`).

**Check:** Project settings → General shows your Web app with an API key.

---

## C. Auth, databases and storage

**Authentication**
1. Build → **Authentication** → Get started.
2. Sign-in method → enable **Google** (pick your support email) and **Email/Password**.
3. Users → **Add user**, three times. These are the device accounts; use long random passwords and keep them for the firmware:

| Email | Used by |
|---|---|
| `hub@stride.example` | pelvis hub |
| `shinl@stride.example` | left shin |
| `shinr@stride.example` | right shin |

**Realtime Database** (live node status + commands)
1. Build → **Realtime Database** → Create database → location **Belgium (europe-west1)** → **Start in locked mode**.
2. Copy the URL shown at the top (e.g. `https://PROJECT-default-rtdb.europe-west1.firebasedatabase.app`) into `firebase-config.js` (`databaseURL`) if it isn't there already.

**Firestore** (sessions, daily context)
1. Build → **Firestore Database** → Create database → location **europe-west2 (London)** → **production mode**.

**Storage** (raw run files)
1. Build → **Storage** → Get started → production mode → location **europe-west1** (or a US region for the always-free tier; EU costs pennies per GB).
2. Note the bucket name, e.g. `PROJECT.firebasestorage.app`.

**Check:** all three databases exist and show "locked"/"production" rules.

---

## D. Deploy the web app and lock the rules

1. PowerShell in the `firebase` folder:
   ```
   firebase login
   firebase use PROJECT
   firebase deploy --only hosting
   ```
2. Open `https://PROJECT.web.app` on your laptop → **Sign in with Google**.
   (The other tabs will show "Permission denied" for now. That's expected.)
3. **Settings** tab → copy **Your UID**.
4. Replace every `OWNER_UID` with that UID in `database.rules.json`, `firestore.rules` and `storage.rules`.
5. Deploy the rules:
   ```
   firebase deploy --only database,firestore,storage
   ```
6. On the iPhone, open `https://PROJECT.web.app` in Safari → Share → **Add to Home Screen**, then sign in.

**Check:** reload the web app; the Nodes tab now says "Waiting for the hub…" instead of "Permission denied".

---

## E. Google Health API

The Firebase project is also a Google Cloud project, so everything below happens in the same project.

1. https://console.cloud.google.com → select your Firebase project (top bar).
2. **APIs & Services → Library** → search **Google Health API** → **Enable**.
3. **Google Auth Platform** (APIs & Services → OAuth consent screen) → **Get started**:
   - App name `Stride`, support email = yours.
   - Audience: **External**.
   - Contact email: yours → Create.
4. **Audience** → leave Publishing status = **Testing** → **Test users → Add users** → the Google account your Fitbit Air uses.
5. **Data access** → **Add or remove scopes** → filter "Google Health API" → tick these four read-only scopes → Update → Save:
   - `.../auth/googlehealth.activity_and_fitness.readonly`
   - `.../auth/googlehealth.location.readonly`
   - `.../auth/googlehealth.health_metrics_and_measurements.readonly`
   - `.../auth/googlehealth.sleep.readonly`
6. **Clients** → **Create client** → type **Web application** → name `stride-functions` →
   **Authorized redirect URIs** → add `https://PROJECT.web.app/api/google/callback` → Create.
7. Copy the **Client ID** and **Client secret**. You'll need them in part F.

Notes:
- Testing-mode apps show a "Google hasn't verified this app" screen when you connect. Click **Continue**: it's your own app.
- Testing-mode refresh tokens expire after a few days. The web app's Settings card shows **Not connected** when that happens; press **Reconnect**.

**Check:** APIs & Services → Enabled APIs lists Google Health API.

---

## F. Cloud Functions (Google Health + Open-Meteo)

1. PowerShell in `firebase/functions`:
   ```
   py -3.12 -m venv venv
   .\venv\Scripts\activate
   pip install -r requirements.txt
   deactivate
   ```
   (The folder must be called `venv`: the Firebase CLI looks for it.)
2. Store the OAuth client secret as a secret (paste it when asked):
   ```
   cd ..
   firebase functions:secrets:set GOOGLE_CLIENT_SECRET
   ```
3. Deploy:
   ```
   firebase deploy --only functions
   ```
   The CLI asks for the parameters once and saves them in `functions/.env.PROJECT`:

   | Parameter | Value |
   |---|---|
   | `OWNER_UID` | your UID from part D |
   | `GOOGLE_CLIENT_ID` | from part E |
   | `APP_URL` | `https://PROJECT.web.app` |
   | `HOME_LAT`, `HOME_LON` | where you usually run, e.g. `51.4988` / `-0.1749`; only used for weather when a run has no GPS |

   If it asks to enable APIs (Cloud Functions, Cloud Build, Artifact Registry, Eventarc, Cloud Scheduler, Cloud Run, Secret Manager), answer **yes**. The first deploy takes 3–6 minutes.
4. Deploy hosting again so the `/api/google/*` rewrites point at the new functions:
   ```
   firebase deploy --only hosting
   ```
5. Web app → **Settings** → **Connect Google Health** → sign in with the Fitbit account → Continue → allow all four permissions.
   You're sent back to Settings, which should now say **Connected**.

**Open-Meteo** needs no account or key. The functions call it with your run's start position (from the GPS route) or `HOME_LAT/HOME_LON`.

**Check:**
- Firebase console → Functions lists `google_auth_start`, `google_auth_callback`, `on_upload_written`, `retry_context`, `daily_context` and `request_context`.
- Firestore has a `settings/google` document with `connected: true`.
- The next morning, `daily/<date>` appears (sleep + HRV).

---

## G. ESP32 firmware

**1. Install the shared library**
Link the library into the Arduino folder (a junction, so edits in the repo are what gets compiled — no copying). In **cmd** (not PowerShell), from the `stride` folder:
```
mklink /J "%USERPROFILE%\Documents\Arduino\libraries\StrideCommon" "%CD%\firmware\libraries\StrideCommon"
```
Then restart the Arduino IDE. If an older copy called `StrideMapCommon` is in that folder, delete it first, or the IDE will find two copies of the same headers.

**2. Collect the three MAC addresses**
Each node prints its MAC at boot (`[link] ESP-NOW up as ..., MAC xx:xx:...`). The ESPNOW_Test sketch prints it too.

**3. Create the secrets files**
In both `firmware/Stride_Hub` and `firmware/Stride_Shin`, copy `secrets_example.h` to `secrets.h` and fill in:
- `SM_NETS`: home Wi-Fi first, then the iPhone hotspot with `true`.
  On the iPhone, turn on Settings → Personal Hotspot → **Maximise Compatibility**, so the hotspot uses 2.4 GHz.
- `SM_FB_API_KEY`, `SM_FB_DB_URL`, `SM_FB_BUCKET`: from `firebase-config.js`.
- `SM_MAC_HUB`, `SM_MAC_SHINL`, `SM_MAC_SHINR`: the three MACs.
- `SM_PMK`, `SM_LMK`: two 16-character secrets, identical in both files.
- `SM_FB_EMAIL` / `SM_FB_PASSWORD`: the device account for the board you're about to flash.

**4. Flash the hub** (ESP32-S3 Super Mini)
Open `Stride_Hub.ino`. Tools:

| Setting | Value |
|---|---|
| Board | ESP32S3 Dev Module |
| Flash Size | 4MB |
| PSRAM | QSPI PSRAM |
| USB CDC On Boot | Enabled |
| Erase All Flash Before Sketch Upload | Enabled (first time only, then Disabled) |

The `partitions.csv` in the sketch folder is picked up automatically. Upload.

**5. Flash the left shin** (XIAO ESP32-S3)
Open `Stride_Shin.ino`. In its `secrets.h` set `SM_ROLE sm::ROLE_SHIN_L`, `SM_HAS_MAG false`, `SM_FB_EMAIL "shinl@stride.example"` and its password. Tools:

| Setting | Value |
|---|---|
| Board | XIAO_ESP32S3 |
| PSRAM | OPI PSRAM |
| USB CDC On Boot | Enabled |
| Erase All Flash | Enabled (first time only) |

Upload.

**6. Flash the right shin**
Same sketch with `SM_ROLE sm::ROLE_SHIN_R`, `SM_HAS_MAG true`, `SM_FB_EMAIL "shinr@stride.example"` and its password. Upload.

**Wiring:** all three nodes use SDA = GPIO5, SCL = GPIO6, battery divider midpoint = GPIO2. The shins have the FSR on GPIO1 (XIAO D0/A0) with 10 kΩ to GND. The MMC5603 shares the I2C bus.

**Check (Serial Monitor, 115200):**
- Each node prints its IMU type, `MMC5603: ok` (right shin), its battery voltage and `LittleFS ... KB used`.
- The hub prints `[wifi] connected to <hotspot>`, `[time] UTC ...` and `[fb] signed in as hub@...`.
- Each shin prints `[link] found hub on channel N`.

---

## H. First end-to-end test (on the desk)

1. iPhone hotspot on → power the hub → web app **Nodes**: the hub card turns green within ~20 s.
2. Power both shins → their cards appear within ~5 s, showing battery, FSR, |B| and link RSSI.
3. Press the right FSR: its value jumps and the dot shows "contact". Move the magnet: |B| changes.
4. **New session** → the command log shows `new_session: Pelvis hub ✓ · Left shin ✓ · Right shin ✓`.
5. **Calibrate** tab → run each step (you can fake them on the desk).
6. **Start run** → wait a minute → **Stop**.
7. **Upload**:
   - The hub uploads straight away over the hotspot.
   - The shins upload over home Wi-Fi when they can see it. Otherwise set `SM_ALLOW_HOTSPOT_UPLOAD true` for the test, or power-cycle them at home.
8. **Sessions** tab: the session appears with status *uploaded*, then *waiting google* or *context ready*. For a desk test there's no Google run, so *waiting google* is correct.
9. Download and decode the data on the laptop:
   ```
   cd tools
   py -3.12 -m pip install firebase-admin numpy
   (Firebase console > Project settings > Service accounts > Generate new private key -> save as tools/service-account.json)
   py -3.12 fetch_session.py --list
   py -3.12 fetch_session.py 20261209-101530
   py -3.12 decode_session.py data/20261209-101530
   ```
   `sync_report.json` shows beacon reception %, crystal drift (ppm) and sync residual (ms) for each shin, plus IMU rate and gaps. These are the first numbers for the report.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Hub never connects to the hotspot | Maximise Compatibility on; keep the Personal Hotspot screen open while it first joins; SSID/password exact (iPhone names use a curly apostrophe: copy it from the Wi-Fi list) |
| `[fb] sign-in failed ... 400` | Wrong device email/password, Email/Password provider not enabled, or wrong API key |
| `live write failed ... 401/403` | Rules still have `OWNER_UID` or a typo in the hub email; redeploy the rules |
| Shin keeps "searching" | MACs in `secrets.h` don't match, or PMK/LMK differ between files; all three must be flashed with the same keys |
| Upload parts fail with 403 | `storage.rules` not deployed, or the role/email mismatch (`shinl@` must upload to `shinL`) |
| `LittleFS mount failed` | Partition scheme ignored: make sure `partitions.csv` is in the sketch folder and erase flash once |
| Web app "no reply from the hub in 10 s" | Hub offline or polling stalled; check its Serial output |
| Google card says Not connected | Testing-mode token expired: press Reconnect |
| Session stuck on *waiting google* | Phone hasn't synced the run to Google yet; the functions retry every 30 min for 48 h, or press **Re-pull context** |
