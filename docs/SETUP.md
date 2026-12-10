## How this works

`tracker.py` runs every 3 hours on GitHub Actions. For each company in `companies.yaml` it finds the
system behind the careers page (Greenhouse, Lever, Ashby, SmartRecruiters, Workday, Amazon's job API),
pulls the open jobs, keeps software / backend / developer roles in India or remote, drops senior and
non-software roles, and rewrites this README with the newest roles on top. If no known system is found,
it scans the careers page for job links instead. `STATUS.md` shows what worked for every company.

**Setup:** push this folder to a GitHub repo → Actions tab → enable workflows → "track-jobs" → Run workflow.
**Phone alerts (optional):** make a Telegram bot with @BotFather, send it any message, get your chat id from
`https://api.telegram.org/bot<TOKEN>/getUpdates`, then add repo secrets `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID`. You'll get a message for every new internship or entry-level role (not on the first run).
**Tuning:** edit the regexes at the top of `tracker.py`; add companies in `companies.yaml`
(pin `ats` + `slug` once you know them, it makes them faster and reliable).
