# Meta App Review & Live Mode Guide (Facebook Pages Auto-List + Reels Publishing)

## Prerequisites (Host Auth Server First!)
1. Deploy `cloud_app/auth_server` on a public **HTTPS** domain (e.g. `https://auth.yourdomain.com`).
2. Host updated `privacy.html`, `terms.html`, and `data-deletion.html` publicly.
3. In Meta App Dashboard (`1492133775763982`) → **Settings → Basic**:
   - Privacy Policy URL → `.../privacy.html`
   - Terms of Service URL → `.../terms.html`
   - User Data Deletion → **Data deletion callback URL**: `https://auth.yourdomain.com/api/meta/data-deletion` (already implemented with HMAC-SHA256 verification!).
4. In **Facebook Login → Settings → Valid OAuth Redirect URIs**:
   - Add `https://auth.yourdomain.com/oauth/facebook/callback` (note: `http://localhost` stops working once switched to **Live Mode**!).
5. Complete **Business Verification** if Meta requires it for your account.

## Permissions to Request in App Review
- `pages_show_list` — Required to automatically list all Facebook Pages a user manages (paginated `GET /me/accounts`).
- `pages_read_engagement` — Required to read Page profile/engagement context and verify Page publishing status.
- `pages_manage_posts` — Required to publish/save draft Reels and Videos directly to user-selected Facebook Pages.
- *(Optional)* `pages_manage_engagement` — Only if you enable `META_INCLUDE_COMMENTS_SCOPE=true`.
- *(Optional)* `business_management` — Enable `META_INCLUDE_BUSINESS_SCOPE=true` if your users manage Pages inside **Meta Business Portfolios** (like `owned_pages` / `client_pages`); note Meta requires separate App Review justification for `business_management` in Live Mode.

## Reviewer Instructions Template (paste into Meta App Review form)
1. Provide a dedicated test email/password registered on `https://auth.yourdomain.com` (and mark a sample test Page ready).
2. Explain step-by-step:
   - User signs in to DAVIN Autoposter Desktop / Auth Portal.
   - Clicks **Connect Facebook** and approves `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`.
   - Server fetches all managed Pages via paginated `GET /me/accounts` and encrypts Page tokens at rest.
   - In **FB Pages (1/page)** tab, user picks a different video, title, caption, and hashtags per Page and clicks **Upload Selected Pages**.
   - Client fetches a short-lived Page token from the Auth Server and uploads directly from the user's PC to `/{page_id}/video_reels`.
3. Upload a clear **screen-recorded demo video** showing login, OAuth dialog (showing full permission names!), auto-listed Pages, upload, and the published/draft Reel appearing on the Facebook Page.
