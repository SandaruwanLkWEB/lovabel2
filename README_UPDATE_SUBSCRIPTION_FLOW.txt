Stripe Confirm -> Update Subscription flow fix

This version tracks the second Stripe step:
1. Open Stripe billing/checkout URL
2. Wait for page render
3. Wait before searching Confirm
4. Click enabled Confirm
5. Track the Confirming state
6. Wait for the next page/button named "Update Subscription"
7. Click enabled Update Subscription
8. Verify final success / return / error state

Required Railway variable:
TELEGRAM_BOT_TOKEN=your_new_bot_token

Optional Railway variables:
PRE_CONFIRM_WAIT_SECONDS=10
CONFIRM_STABLE_SECONDS=3
UPDATE_BUTTON_WAIT_SECONDS=60
FINAL_VERIFY_WAIT_SECONDS=60

Debug files are saved in /tmp on Railway:
stripe_before_confirm_click.png/html
stripe_update_subscription_page_found.png/html
stripe_before_update_subscription_click.png/html
stripe_final_success.png/html
stripe_final_error.png/html
stripe_final_unverified.png/html
