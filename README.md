# Kingswatcher

Search everything on 4wdsupacentre.com.au and watch prices. Live at https://cbb96.site/kingswatcher/

- `watcher.py` reads the store's product feed every 3 hours (GitHub Actions) and records every price change.
- `docs/index.html` is the site. Search, watchlist and charts all run in the browser.
- The watchlist and target prices are saved in the browser you use.
- `watchlist.json` is only for phone alerts (Discord or ntfy). The site's "Phone alerts" button writes it for you to paste in.
- To check prices right now: Actions > Update prices > Run workflow.
