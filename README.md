# BTC / 15M — Cloud Manual Signals

This is a phone-friendly research dashboard for Kalshi's BTC 15-minute markets. It does not place orders, connect to your Kalshi account, or handle money. Automatic paper logging is also removed. The optional journal records simulated observations only when you tap the button.

## Deploy from an iPhone

1. Download the ZIP and tap it in the iPhone Files app to unzip. Keep all files, including `render.yaml` and `Dockerfile`.
2. Sign in to https://github.com/new in Safari and create a **private** repository named `btc15-manual-signals`. Do not add secrets. Open the repository and choose Add file > Upload files (or the upload link on an empty repo). In Safari, use Request Desktop Website if the upload controls aren't visible. Select the extracted files from Files, upload them at the repository root (not inside an extra folder), and commit. If the iPhone upload is difficult, this one-time step can be done on a computer; it need not remain running. A missing .gitignore can be created later; do not upload any credentials or SQLite files.
3. Sign in at https://dashboard.render.com/ and link your GitHub account. Choose New > Blueprint, select the private repository, and select the included `render.yaml` configuration. If prompted, grant Render access to that repository only. The Blueprint specifies the Free plan; review the plan and charges before applying it. Render may require account verification.
4. When prompted for `BOT_PASSWORD`, create a unique password of at least 16 characters. Store it in your password manager. Never enter it into GitHub or share it. Deploy the Blueprint. If the Blueprint route is unavailable, choose New > Web Service, select the repo, choose Docker and Free, set BOT_PASSWORD as a secret and BOT_DB=/tmp/paper.sqlite3, and set health check path /health.
5. Once the service is live, open its HTTPS `onrender.com` URL in Safari. At the login prompt enter username `bot` and your chosen password. The bot uses public market APIs, not your Kalshi login.
6. Safari Share > Add to Home Screen (or use the More menu to find that action). Your phone can open the dashboard over Wi-Fi or cellular data. It may ask for the password again.

## Hosting limitations and optional upgrade

The Free plan sleeps after 15 minutes without incoming traffic; the next visit may take about one minute to wake it. The journal in /tmp can be erased by restarts, sleep or redeployments. The bot won't analyze while asleep. No push notifications are configured; iOS may suspend browser refresh in the background. When the app is opened again, the dashboard refreshes. Free-tier bandwidth and usage limits apply.

For always-on hosting, edit render.yaml before deploying or change the Blueprint configuration in GitHub: replace `plan: free` with `plan: starter`. For durable journal storage, add a persistent disk mounted at `/data` (1 GB is sufficient) and change `BOT_DB` to `/data/paper.sqlite3`. For a paid disk, check permissions and service logs after deploying; the Docker app runs as a non-root user. Paid instances and disks incur charges; confirm at https://render.com/pricing. Only run one instance. Never expose the password-protected service over plain public HTTP.

## Using the dashboard

- YES and NO indicate directional heuristic filters aligned, not guaranteed outcomes. WAIT means filters disagree, quotes are stale, or data is unavailable. No real orders are sent.
- View the current market identifier, target, proxy spot price, countdown, ask quotes, support/resistance, momentum, and fakeout/reversal flags. Verify the exact target, ticker, price and market rules independently in Kalshi.
- Optional Log paper signal records one simulated contract per market at the quoted ask with an assumed flat 3-cent fee. It later checks Kalshi's finalized result. The journal is not a record of real fills and is not a backtest. You may open Kalshi separately from the dashboard.
- Signals pause in the first three minutes and final 60 seconds, and stale quotes force WAIT. Polling target is 8 seconds, dashboard refresh 5 seconds, but network delays can slow these down.
- The model uses Coinbase spot and completed 1-minute candles as a proxy, not Kalshi's official CF Benchmarks settlement index. The normal-distribution heuristic and thresholds have not been calibrated or validated. The settlement index averaging window can differ from spot. Actual exchange fees, execution, spread, and liquidity can materially change results.

## Test / troubleshoot

Run `python -m unittest -v test_bot.py` in the extracted folder with Python 3.10+; no dependencies are required. Ten synthetic / mocked software tests pass, including authorization and disabling the old auto endpoint. JavaScript syntax was checked. Live API connectivity and actual Render deployment were not verified in the build environment. If the status shows WAIT with a data error, inspect Render logs and the market API; do not use old signals. The `/health` endpoint checks server liveness only, not market data freshness.

Official documentation: https://render.com/docs/blueprint-spec ; https://render.com/docs/free ; https://docs.kalshi.com/api-reference/market/get-markets ; https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles
