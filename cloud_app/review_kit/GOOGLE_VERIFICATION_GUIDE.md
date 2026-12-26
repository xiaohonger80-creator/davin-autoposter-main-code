# Google OAuth Verification Guide (YouTube Data API v3)

## Scopes Used
- `https://www.googleapis.com/auth/youtube.upload` (sensitive — requires verification to remove "Unverified app" warning and 100-user cap)
- `https://www.googleapis.com/auth/youtube.readonly`

## Pre-submission Checklist
1. Switch Google Cloud OAuth client to **Web application** (or add a new Web client) with:
   - Authorized redirect URI: `https://auth.yourdomain.com/oauth/youtube/callback`
2. Ensure domain `auth.yourdomain.com` (and legal site domain) is **verified** in Google Search Console.
3. Host updated `privacy.html` (explicitly referencing **Google API Services User Data Policy — Limited Use**), `terms.html`, and homepage on your verified domain.
4. Record a **1–3 min English screen recording** on YouTube (Unlisted) showing:
   - Full OAuth consent screen URL bar (displaying `client_id` & scopes!).
   - User approving consent.
   - Channel auto-detected in DAVIN Autoposter.
   - User uploading a video directly with explicit `privacyStatus`, `madeForKids`, and `containsSyntheticMedia`.
   - Video appearing in YouTube Studio.
5. Submit under **Google Cloud Console → APIs & Services → OAuth consent screen → Verification Center**.
