# Steam Hub

Private Telegram database channel ki videos ko website par dikhane aur
play karne wali site. Channel ka thumbnail hi website par thumbnail hoga,
purani saari videos history se aa jayengi, aur nayi video channel me
dalte hi apne-aap website par aa jayegi. Video 3 GB tak ki chalegi
(browser player me seek/forward bhi hoga).

## Kaise kaam karta hai

```
Telegram private channel
        │  (user session se padhta hai)
        ▼
Backend server (AoiNetwork)  ──  /api/videos, /thumb/<id>, /stream/<id>
        ▲
        │  (videos + thumbnails + streaming)
Frontend website (Vercel)
```

- **Frontend** (`frontend/` folder) Vercel par host hoga.
- **Backend** (`backend/` folder) AoiNetwork jaise hamesha-online server par
  chalega, kyunki Vercel par badi video streaming aur Telegram session
  hamesha online nahi reh sakta.
- Chaaho to sirf backend deploy karke bhi poori site chal jayegi
  (backend frontend bhi serve karta hai).

## Pura Vercel par (try karne ke liye)

Code ab Vercel serverless ke hisaab se bhi taiyaar hai (`pyproject.toml`
me entrypoint, `vercel.json` me 300s duration). Vercel par chalane ke liye:

1. Vercel project → **Settings → Environment Variables** me ye chaar
   values khud add karo: `API_ID`, `API_HASH`, `SESSION_STRING`,
   `CHANNEL_ID` (chaaho to `SITE_NAME` bhi). **Repo me kabhi mat dalo.**
2. **Redeploy** karo. Pehli baar site khulne par channel scan hoga,
   thoda time lag sakta hai.
3. `/setup` page Vercel par sirf temporary test ke liye hai — server
   restart par values ud jayengi, permanent ke liye env vars hi use karo.

**Setup rehost par bhi rahe (permanent):** hosting env me ek baar sirf
`MONGODB_URI` daal do. Phir `/setup` me bhari values database me save
hongi — kitni bhi baar rehost/redeploy ho, wahi values rahengi. Change
karna ho to `/setup` kholo aur pehli baar banaya hua apna PIN daal kar
nayi values save kar do.

**Database cache (site fast karne ke liye):** `/setup` page par optional
**MongoDB URI** bhi bhar sakte ho (ya hosting env me `MONGODB_URI`).
Video list database me save ho jayegi — site turant khulegi, aur purani
videos ka scan tukdo me hokar progress save karta rahega, taaki saari
old videos aa jayein. Database na ho to bhi scan tukdo me chalta hai,
bas Vercel restart par dobara shuru ho sakta hai.

Vercel ki limits samajh lo: har response 4.5 MB tak ka hota hai, isliye
video 4 MB ke tukdo me stream hoti hai (player apne-aap agla tukda
mangta hai, seek bhi chalega, lekin badi video me ruk-ruk kar chal
sakti hai). Nayi videos page khulne/refresh par dikhengi (background
sync Vercel par nahi chalta). Agar streaming smooth na lage to backend
AoiNetwork par le jao — code wahi chalega, kuch badalna nahi padega.

## Step 1: API_ID aur API_HASH lo

1. https://my.telegram.org kholo, apne number se login karo.
2. **API development tools** me jao, app banao (koi bhi naam).
3. Wahan **api_id** aur **api_hash** milega. Ye dono note kar lo.

## Step 2: SESSION_STRING banao

Apne computer par (ya kisi terminal app me):

```bash
pip install pyrogram tgcrypto
python generate_session.py
```

Phone number, Telegram par aaya code, aur 2FA password (agar hai) dalo.
Jo lambi si string milegi wahi `SESSION_STRING` hai.

> ⚠️ **SESSION_STRING = tumhare Telegram account ki chaabi.**
> Ise kisi ko mat bhejo, chat me mat dalo, GitHub par mat dalo.
> Sirf hosting panel ke Environment Variables me dalo.

## Step 3: CHANNEL_ID nikalo

```bash
python list_channels.py
```

Tumhare saare channels ki list id ke saath aa jayegi. Apne private
database channel ki id (jaise `-1001234567890`) note kar lo.
Dhyaan rahe: jis account ki session banayi hai, wo account us channel
me hona chahiye (admin ho to best hai).

## Sabse asaan tareeka: /setup page par khud fill karo

Backend deploy karne ke baad browser me backend URL ke aage `/setup` kholo
(jaise `https://tumhara-backend/setup`). Wahan API_ID, API_HASH,
SESSION_STRING aur CHANNEL_ID khud fill karke **Save karke connect karo**
dabao. Values sirf us server par save hongi, repo/GitHub par nahi jayengi,
aur channel scan turant shuru ho jayega.

- Setup ek baar ho jane ke baad page lock ho jata hai. Dobara badalna ho
  to hosting env me `SETUP_KEY` set karke wahi key form me dalo.
- Dhyaan rahe: kuch hosting par redeploy ke baad server ki files reset ho
  sakti hain, tab /setup phir se fill karna padega. Permanent chahiye to
  neeche wala env-vars tareeka best hai.

## Step 4: Backend host karo (AoiNetwork)

1. AoiNetwork par naya app banao, GitHub repo **mohdsaif98082-bot/Boysaif**
   select karo (Dockerfile repo me hai, wahi use hoga).
2. Environment Variables me ye dalo:

   | Naam | Value |
   |---|---|
   | `API_ID` | Step 1 wala api_id |
   | `API_HASH` | Step 1 wala api_hash |
   | `SESSION_STRING` | Step 2 wali string |
   | `CHANNEL_ID` | Step 3 wali channel id |
   | `SITE_NAME` | `Steam Hub` |
   | `SITE_PASSWORD` | (optional) site par password lagana ho to |

3. Deploy karo. Logs me `Telegram session connected` aur
   `indexed ... videos` dikhna chahiye.
4. Backend ka URL khol kar dekho — site wahi se bhi chalegi, aur
   `/api/status` par kitni videos index hui wo dikhega.

## Step 5: Frontend Vercel par host karo

1. `frontend/config.js` me backend ka URL dalo:

   ```js
   window.STEAMHUB_BACKEND_URL = "https://tumhara-backend-url";
   ```

   (GitHub par file edit karke commit kar do.)
2. Vercel par **Add New Project** → repo **Boysaif** import karo.
   Repo ke `vercel.json` se frontend folder apne-aap serve hoga.
   Agar Vercel phir bhi galat folder uthaye, to Project Settings me
   **Root Directory = `frontend`** set kar do.
3. Deploy karo. Ho gaya — Vercel wali site par channel ki saari videos
   thumbnail ke saath dikhengi aur wahi play hongi.

## Roz ka use

- Channel me nayi video dalo → 1 minute ke andar website par aa jayegi.
- Video ka **caption** hi website par title banega (pehli line).
  Caption nahi hai to file ka naam title banega.
- Search box se title/caption search hota hai.

## Dhyaan dene wali baatein

- **Website public hai to private channel ki videos sabko dikhengi**
  jiske paas site ka link hai. Password lagana ho to backend env me
  `SITE_PASSWORD` set kar do.
- Browser me **MP4 / WebM** video sabse achhi chalti hai. MKV ya HEVC
  wali kuch videos kuch browsers me play nahi hoti (ye browser ki limit
  hai, site ki nahi).
- Pehli baar purani history scan hone me time lag sakta hai agar videos
  bahut zyada hain. `MAX_HISTORY=200` set karke sirf latest 200 bhi
  rakh sakte ho (`0` = saari).
- Session kabhi leak ho jaye to Telegram Settings → Devices me jaakar
  us session ko turant terminate kar do, phir nayi session bana kar
  env me badal do.

## Local test (bina Telegram ke)

```bash
pip install -r requirements.txt
DEMO_MODE=1 uvicorn backend.app:app --port 8000
# http://localhost:8000 kholo, demo videos dikhengi
```
