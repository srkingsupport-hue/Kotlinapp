ELITE X WEB TERMINAL

Install: pip install -r requirements.txt
Run: python main.py
Open: http://127.0.0.1:20000/setup

The browser page submits the launch wizard choices (4/8/existing accounts, BD/IND, optional Guild ID) to main.py. Python stdout is mirrored into the browser terminal panel.

Credential-bearing local files accounts.json, token_cache.json and devices.json were excluded from this distribution. Keep private backups locally. The web server is intended for local/trusted use only; add authentication and HTTPS before exposing it to a network.
