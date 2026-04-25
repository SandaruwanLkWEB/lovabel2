Railway Stripe Confirm Verified Click Fix

What changed in this version:
1. Waits before searching Confirm:
   PRE_CONFIRM_WAIT_SECONDS=10 default.
2. Finds only visible + enabled Confirm buttons.
   It ignores disabled, aria-disabled, hidden, pointer-events:none buttons.
3. Waits until Confirm stays enabled for a stable period:
   CONFIRM_STABLE_SECONDS=3 default.
4. Uses a real mouse click first:
   Selenium ActionChains -> Chrome DevTools mouse click -> JS click fallback.
5. Does NOT say success just because click was sent.
   It waits after click and checks URL/body for success or error:
   AFTER_CLICK_WAIT_SECONDS=20 default.
6. Saves debug screenshots/html in Railway container logs context:
   /tmp/stripe_before_click.png
   /tmp/stripe_after_click_success.png
   /tmp/stripe_after_click_error.png
   /tmp/stripe_after_click_unverified.png

Required Railway variable:
TELEGRAM_BOT_TOKEN=your_new_bot_token

Optional Railway variables:
PRE_CONFIRM_WAIT_SECONDS=10
CONFIRM_STABLE_SECONDS=3
AFTER_CLICK_WAIT_SECONDS=30

Use only on Stripe sessions you are authorized to confirm.
