timeprox
========
https://remino.net/retrosurfing/  
https://github.com/remino/timeprox

Python HTTP proxy to the [Wayback Machine](https://web.archive.org) for retro browsers. By [remino](https://remino.net).

![Screenshot](screenshot.png)

_Above: Screenshot of Netscape Navigator 2.01 on Windows for Workgroups 3.11 accessing via the timeprox HTTP proxy the front page of Yahoo! archived in 1998 by the Internet Archive's Wayback Machine. (2020-05-24)_

If you like nostalgia and love toying with retro operating systems and software from the late 90s, there's one thing missing: access to the WWW, or the World Wide Web (we just call that the Web today).

Accessing the modern Web via an old browser typically doesn't work. Most sites require SSL nowadays and any implementation of HTTPS in those browsers is outdated. In turn, trying to mimic the Web back then through a proxy doesn't work in modern browsers, since they also require more security and often force redirects to HTTPS sites.

In other words, a retro OS and a retro browser need a retro Web. This is where _timeprox_ comes in.

## Run locally

Install Python 3.10 or later, clone this repository, and run:

```sh
python -m pip install .
python timeprox.py
```

The `timeprox` command is also installed in your Python environment's scripts directory. The HTTP proxy listens on port 3000 by default. Set your retro browser to use the proxy, then browse the Web as usual. Now you're not only surfing, you're [_retrosurfing!_](https://remino.net/retrosurfing/)

Use `-p` / `--port` to choose the listening port, `-t` / `--timeframe` to set a Wayback timeframe or prefix, and `-c` / `--cache-dir` to choose the cache directory. Use `-h` / `--help` to see all options. For example:

```sh
python timeprox.py -p 8080 -t 20000101 -c ~/.cache/timeprox
```

The equivalent environment variables are `PORT`, `TIMEPROX_TIMEFRAME`, and `TIMEPROX_CACHE_DIR`. Command-line options take priority over environment variables; omitted settings use the defaults. By default, Timeprox uses the Wayback timeframe `19980614065737` (June 14, 1998) and stores its cache in `$XDG_CACHE_HOME/timeprox` or `~/.cache/timeprox` when `XDG_CACHE_HOME` is not set.

Clients can override the configured timeframe for one request with `X-Timeprox-Timeframe` (a Wayback timeframe or prefix) or the standard `Accept-Datetime` header (an HTTP date). `X-Timeprox-Timeframe` takes precedence when both are supplied; otherwise Timeprox uses `Accept-Datetime`, then the configured timeframe. Invalid timeframe headers receive HTTP 400. For example:

```sh
curl -x http://localhost:3000 -H 'X-Timeprox-Timeframe: 1999' http://www.yahoo.com/
```

The effective requested timeframe is part of the SQLite lookup key. Body paths and hashes use the capture timestamp returned by Wayback, so requests for different timeframes can share a body when they resolve to the same capture.

Timeprox stores response bodies in files and indexes them in a SQLite database under the cache directory. Each capture has parallel `raw/` and `processed/` trees. Both use the URL-shaped layout `<tree>/<capture>/<protocol>/<domain>/<path>` (with the existing hash layout for ambiguous paths). The SQLite index retains the request URL, timeframe, capture URL, and response headers for both copies. Open files under `raw/` directly in a browser for best-effort local browsing; those files are the bytes returned by Wayback before Timeprox rewrites them, so links may still depend on Wayback or the network. Timeprox serves files from `processed/`. The cache can be deleted at any time; missing cache entries are fetched again from Wayback.

For HTML, CSS, and plain text, Timeprox honors an archived charset when one is declared. Without one, it keeps the original bytes unless URL rewriting changes the text, in which case it re-encodes with the same source encoding. It does not force UTF-8 or add a charset that the archive did not provide.

In rewritten pages, relative and original HTTP(S) URLs for static assets (`img`, scripts, stylesheet links, iframes, objects, and CSS `url(...)` references) become HTTP Wayback `id_` replay URLs using the selected page capture time. Existing Wayback asset URLs keep their replay mode and timestamp, with HTTPS changed to HTTP for older browsers. These requests still pass through Timeprox when the browser uses it as a proxy; asset lookup uses the nearest capture within two years, a 15-second Wayback session timeout, and up to two retries with a one-second backoff plus randomized delay. Timeprox limits upstream Wayback fetches to six at once and reuses an HTTP/2 connection pool when the Archive supports it, falling back to HTTP/1.1 if needed. Ordinary navigation links and form actions remain original site URLs and continue through Timeprox using its configured timeframe.

Timeprox logs successful fetches and cache hits with their request and archive URLs. Upstream failures include the request URL, Wayback URL, and exception details in the server log. HTTP error responses show available Internet Archive error text in a plain-text page.

The processed body format is versioned in SQLite. When rewriting rules change, Timeprox regenerates processed text from the saved raw body. Older cache entries created before raw bodies were stored have no recoverable raw HTML/text, so Timeprox refetches those entries lazily when requested and keeps the old file until the replacement is stored. Older binary entries are copied into both trees locally because Timeprox did not rewrite their bodies. Legacy files are not deleted automatically.

Readable paths use the first URL that claims a path. Later URLs that map to the same path, such as `/` and `/index.html`, use a hashed path instead.

Timeprox uses the [`wayback` Python package](https://github.com/edgi-govdata-archiving/wayback) to load Wayback captures.

## Docker

```sh
docker run --rm -p 3000:3000 \
  -v timeprox-cache:/root/.cache/timeprox \
  remino/timeprox
```

The proxy server uses port 3000 by default. Configure the browser to use the host's port 3000.

Thanks to [kcleong](https://github.com/kcleong) for the original Dockerfile.

## Contributing

If you have anything you'd like to contribute or fix, feel free to fork the repo and send a pull request.
