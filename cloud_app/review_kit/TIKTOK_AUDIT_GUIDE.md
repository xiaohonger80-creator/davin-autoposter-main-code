# TikTok Content Posting API Audit & Production Guide

## Pre-submission Checklist
1. Configure **Redirect URI**: `https://auth.yourdomain.com/oauth/tiktok/callback`.
2. Ensure Terms of Service, Privacy Policy, and URL prefix verification are complete.
3. Request scopes: `user.info.basic`, `video.upload`, `video.publish`.
4. Ensure your **demo video** explicitly proves ALL TikTok Content Sharing Guidelines (already enforced in `cloud_app/desktop_client/`):
   - Calls `/v2/post/publish/creator_info/query/` (`Load Creator Info` button) and shows creator nickname + `max_video_post_duration_sec`.
   - Rejects videos exceeding `max_video_post_duration_sec`.
   - Privacy dropdown starts **EMPTY** (`-- Choose privacy --`) — **no default value**.
   - `Allow Comment`, `Allow Duet`, `Allow Stitch` start **unchecked** and are **disabled** if creator disables them.
   - Commercial content toggle reveals `Your brand` and `Branded content` (and prevents `Branded content` + `SELF_ONLY`).
   - AI-generated toggle (`is_aigc`).
   - Explicit user consent checkbox for Music Usage Confirmation & Content Publishing terms.
5. Remember: unaudited apps are capped at `SELF_ONLY` (private) and 5 test accounts per 24h until Audit approval!
