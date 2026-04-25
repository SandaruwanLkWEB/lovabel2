STRICT Stripe flow update

This build avoids the previous false-success bug.

Old problem:
- The Stripe HTML source contains return_url text like lovable.dev/settings/billing.
- The bot treated that as success too early.
- So it replied success after Confirm, before clicking the real second-step Update Subscription button.

New flow:
1. Open Stripe billing/checkout URL.
2. Wait for Stripe React app to render.
3. Wait PRE_CONFIRM_WAIT_SECONDS before looking for Confirm.
4. Find only enabled/visible Confirm button.
5. Human-like click Confirm.
6. Wait for Confirming to finish.
7. Strictly detect the second-step Update Subscription button.
8. Click only enabled/visible Update Subscription button.
9. Verify final result using true success phrases or return to Lovable billing URL after the Update click.

Recommended Railway variables:
TELEGRAM_BOT_TOKEN=your_new_token
PRE_CONFIRM_WAIT_SECONDS=15
CONFIRM_STABLE_SECONDS=4
AFTER_CONFIRM_MAX_WAIT_SECONDS=90
UPDATE_BUTTON_WAIT_SECONDS=90
AFTER_UPDATE_CLICK_WAIT_SECONDS=10
FINAL_VERIFY_WAIT_SECONDS=90
