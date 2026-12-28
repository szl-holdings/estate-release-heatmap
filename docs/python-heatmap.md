# Python estate release heatmap

This parallel Python WSGI application follows the public inventory dashboard pattern in the estate-ops-dashboard repository. The existing static Space remains the active deployment. No Space configuration or provider state is changed by this candidate.

## Local use

Python 3.12+ standard library only.

```sh
python -B -m unittest discover -s tests -p test_python_heatmap.py -v
python -B -O -m unittest discover -s tests -p test_python_heatmap.py -q
python -B python_heatmap.py
```

For local verification, browse http://127.0.0.1:8000/ in an environment that permits public Hugging Face egress. The development server binds only loopback. Production requires a qualified and pinned WSGI runner, bounded workers, TLS ingress, an approved migration and exact-source deployment readback. Do not expose the development server to the internet.

The offline suite uses synthetic rows and a loopback HTTP fixture, including full date categories, pagination, duplicate and malformed records, cap, retry cooldown, cache expiry, route status and the actual rendered month links.

## Contract

- GET `/` renders the table with numeric focusable cell links. The detail area is rendered by Python after a local read-only request. The selector accepts only currently observed family and month values. No model content is downloaded.
- GET `/api/snapshot` exposes the same generated data and its canonical SHA-256 digest over the normalized document before adding the digest field. The digest establishes content identity only.
- GET `/healthz` signals process liveness. GET `/readyz` returns success only while a complete listing with known dates is in the process-local cache. Partial dates render as such and return 503 for the observation endpoints. Unavailable or partial listings return no fabricated grid.
- The refresh uses an anonymous fixed-origin models listing with no redirect, cursor scope bindings, a maximum of 20 pages of 100 rows, bounded response bodies and a refresh budget. Unrecognized or repeated continuations and over-limit pages make the listing unavailable. A timeout or malformed page also makes the entire listing unavailable. Expired snapshots are never served as fresh.
- Each page's caller-side deadline is at most eight seconds, within the 35-second total listing budget. DNS, response headers and body reads run in a single process-local daemon worker slot. If the deadline expires, the caller reports `TIME_BUDGET` and never accepts that worker's late result. Until the socket operation unwinds and the slot is released, further fetches fail closed with `UPSTREAM_BUSY`. Python threads cannot forcibly cancel a blocked system call; a permanently stuck worker therefore keeps this process unavailable for refresh rather than allowing unbounded outstanding requests. Production supervision and worker recovery remain a separate runtime qualification boundary.
- The 60-second local snapshot lifetime is independent of the upstream retry hold. The collector accepts bounded decimal `Retry-After` seconds and standard or obsolete UTC HTTP-date forms. Valid longer provider delays are not shortened; malformed values fall back to 60 seconds. Date conversion uses the local UTC wall clock at header receipt, then schedules the hold with the monotonic clock. Once the local lifetime expires, the application reports generic UNKNOWN/no fresh snapshot (503) and will not contact the provider before the hold expires.
- Counts partition the returned public model records into shown releases, earlier releases, unknown creation dates and other in-window families. Current month inclusion and binning are UTC, and families are ranked by in-window count. Missing, malformed or future creation dates remain unknown. A zero listing is a valid empty observation. Public listings may change during pagination. They do not establish the authenticated organization inventory, release approval, training or settlement status.

## Deployment boundary

The static page and this service use the same presentation semantics. The static browser view has limited ability to verify CORS-hidden pagination and consequently labels returned records as observations. The server-side collector checks provider Link metadata and exact listing constraints. Production remains on the existing static Space pending an independent source, runtime and readback decision.
