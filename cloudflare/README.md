# Hourly harvest trigger — moved

The hourly trigger for this repo is now part of the **toolbox clock**, one Cloudflare
Worker that starts every scheduled job of the toolbox on time (this harvest every
hour, plus the daily and weekly jobs of the landing repo).

Setup and code: `mvanpassel-cmyk.github.io/.cloudflare/toolbox-clock/`
Status page once deployed: https://toolbox-clock.mvanpassel.workers.dev

`harvest-trigger.js` here is the old single-repo version. It was never deployed
(GitHub's run log shows no `workflow_dispatch` harvests), so nothing needs to be
removed in Cloudflare. GitHub's own hourly cron in `feeds.yml` stays as a backup and
skips itself when the last harvest is under 40 minutes old.
