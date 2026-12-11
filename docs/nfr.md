# Non-functional requirements

Targets for speed, capacity and reliability, where each number comes from, and how the app
measured against them on 2026-12-11.

## Assumptions

- **Users:** 10,000 registered customers. At the dinner peak about one in ten is on the site,
  so the target load is **1,000 concurrent customers**.
- **A customer** opens the home page, the menu, a dish and a search, pausing 3-8 seconds on
  each page, and one visit in ten signs in.
- **Server:** one Azure B2s VM (2 vCPU, 4 GB RAM) running the whole Compose stack, the size
  priced for the first deployment.

## Targets

| ID | Requirement | Target | Source |
|---|---|---|---|
| P1 | Menu, dish and search API time at 1,000 customers | p95 < 300 ms, p99 < 1 s | k6 docs give `p(95)<200` and `p(99.9)<2000` as typical thresholds; Google's SRE workbook proposes "90% < 450 ms, 99% < 900 ms" for an API |
| P2 | Sign-in time at 1,000 customers | p95 < 1 s | Nielsen: 1 s keeps the user's flow of thought; Argon2 makes sign-in deliberately slow (~50 ms of CPU each) |
| P3 | Page (HTML) response at 1,000 customers | p95 < 500 ms | web.dev: TTFB of 0.8 s or less is good, leaving room for the network |
| R1 | Failed requests under that load (5xx, refused, rate-limited) | < 1% | k6 docs: `http_req_failed: rate<0.01` |
| C1 | Capacity of one B2s VM | 1,000 customers within P1-P3 and R1 | From the assumptions above |
| W1 | Core Web Vitals, 75th percentile of real visits | LCP ≤ 2.5 s, INP ≤ 200 ms, CLS ≤ 0.1 | web.dev Core Web Vitals |
| A1 | Monthly availability | 99.5% (about 3.6 h down a month) | Azure Well-Architected table: 99.9% allows 43 min a month. One VM without a standby cannot promise that, so the target sits one step lower, measured over a rolling four weeks as the SRE workbook advises |
| D1 | Data loss and recovery | RPO 24 h, RTO 1 h | The backup job runs daily and keeps 7 days, so at most a day of data is lost; an hour leaves time to start a VM and follow the README's restore steps |

The load-test thresholds in [`loadtest/nfr.js`](../loadtest/nfr.js) encode P1-P3 and R1, so a run fails by itself
when a target is missed.

## Results

### Server (P1-P3, R1, C1)

`loadtest/nfr.js` with the stack pinned to two CPU cores ([`loadtest/b2s.yml`](../loadtest/b2s.yml)) to stand in for
the B2s, rate limits off so the virtual users count as separate visitors, k6 on other cores.
Each run ramps up for 1 minute and holds the load for 2.

| Customers | Requests/s | API p95 / p99 | Sign-in p95 | Page p95 | Failed | Backend CPU | Verdict |
|---|---|---|---|---|---|---|---|
| **1,000** | 236 | **19 ms / 45 ms** | **358 ms** | 1 ms | **0 of 49,605** | 0.9 of 2 cores, 459 MB | **Pass** |
| 1,500 | 348 | 329 ms / 710 ms | 1.07 s | 1 ms | 1 of 73,063 | - | Fail (P1, P2 just over) |
| 2,000 | 414 | 2.43 s / 3.36 s | 3.37 s | 1 ms | 8 of 86,832 | 1.8 of 2 cores | Fail |
| 3,000 | 395 | 16.9 s / 21.0 s | 19.1 s | 1 ms | 0.02% | 1.9 of 2 cores | Fail |

- **C1 passes.** One B2s serves the 1,000-customer target with room to spare, and its real limit is
  about **1,000-1,400 customers**. Past that the backend runs out of CPU: requests queue and slow
  down, but they still succeed, since even 3,000 customers saw 0.02% failures.
- **Memory:** the whole stack used about 650 MB, well inside the B2s's 4 GB.
- **Next bottleneck:** backend CPU (Python and Argon2), not Postgres (under 4% CPU) or Redis.
  Scaling past 1,400 means a bigger VM (B2ms, B4ms) or a second backend.

An earlier run of `scenarios_10k.js` reported p95 3.2-10.3 s at 1,000-2,000 users. That
script pauses only 0.2 s between batches of five requests, about 25 times a real customer's
rate, so it measures a flood rather than customers. It stays useful as a stress test.

### Browser (W1)

There are no real-visit (field) numbers before launch, so W1 was checked in the lab with
[`frontend/scripts/web-vitals.mjs`](../frontend/scripts/web-vitals.mjs): a Pixel 7 with a 4x slower CPU, median of three loads,
INP from one tap per page.

| Page | 4G (9 Mbps, 170 ms) LCP / CLS / INP | Slow 4G (1.6 Mbps, 150 ms) LCP / CLS / INP |
|---|---|---|
| Home | **1.70 s / 0.001 / 0 ms** | 3.50 s / 0.001 / 0 ms |
| Menu | **1.72 s / 0.011 / 32 ms** | 3.48 s / 0.087 / 32 ms |
| Dish | **1.68 s / 0.000 / 40 ms** | 3.37 s / 0.000 / 40 ms |

- **Passes on 4G**, WebPageTest's profile for a typical mobile connection.
- **On slow 4G, CLS and INP pass but LCP does not** (about 3.5 s against 2.5 s). The page is drawn in
  the browser, so the main photo only starts downloading after the JavaScript and an API call,
  and on a high-density phone it is the 1,200 px original (111 KB), since thumbnails are 640 px.
  Closing the gap needs a medium photo size (about 800 px) chosen with `srcset`, and rendering
  or prerendering the home and dish pages on the server.
- **Fixed while measuring:** nginx sent the JavaScript uncompressed (552 KB instead of 170 KB),
  and pages jumped while loading (CLS 0.16-0.26). Before the fixes, slow 4G showed FCP 3.6 s,
  LCP 5.5 s and CLS up to 0.26.

### Not measured yet

- **A1** can only be measured in production. Add an uptime check (for example Azure Monitor
  availability tests on `/api/health/ready`) once deployed.
- **D1's RTO** needs one timed restore drill from a backup.

## Running the measurements

```bash
# Server: stack on two cores, limits off, then the 1,000-customer run (exits non-zero on a miss)
docker compose -f docker-compose.yml -f loadtest/no-limits.yml -f loadtest/b2s.yml up -d
docker run --rm --network "$(basename "$PWD")_proxy" -v "$PWD/loadtest:/scripts" \
  -e CCU=1000 grafana/k6 run /scripts/nfr.js
docker compose up -d   # back to normal: limits on, all cores

# Browser: from frontend/, against the running stack
node scripts/web-vitals.mjs 4g
node scripts/web-vitals.mjs slow4g
```
