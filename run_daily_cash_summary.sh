#!/bin/zsh
# Run by cron at 00:00 every day: writes each store's daily cash summary for
# the day that just ended (the command summarises yesterday by local date).

cd /Users/abdulhakiim/Me/UGACloud/Projects/inventory || exit 1

echo "== $(date '+%Y-%m-%d %H:%M:%S')"
./.venv/bin/python manage.py generate_daily_cash_summaries
