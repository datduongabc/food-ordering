// Checks the server-side NFR targets in docs/nfr.md: concurrent customers who read the menu,
// open dishes, search and sometimes sign in, with human pauses between pages. k6 exits
// non-zero when a threshold fails, so the run itself says pass or fail.
//
// API calls go to the backend with a made-up X-Forwarded-For per virtual user, so they count
// as separate visitors (run with loadtest/no-limits.yml); the page itself comes through nginx.
import http from 'k6/http'
import { check, sleep } from 'k6'
import { Rate } from 'k6/metrics'

const API = __ENV.API_BASE || 'http://backend:8000'
const WEB = __ENV.WEB_BASE || 'http://web'
const CCU = Number(__ENV.CCU || 1000)
const HOLD = __ENV.HOLD || '2m'
// Seconds a customer spends on a page before the next click.
const THINK_MIN = Number(__ENV.THINK_MIN || 3)
const THINK_MAX = Number(__ENV.THINK_MAX || 8)

const SLUGS = [
  'caesar-salad',
  'french-onion-soup',
  'nha-trang-grilled-pork',
  'shrimp-pork-spring-rolls',
  'silken-tofu-salted-egg',
]
const QUERIES = ['bo', 'ga', 'ca', 'sup', 'goi']

// Any answer the customer did not ask for: 5xx, refused connections and rate-limit refusals.
const failed = new Rate('nfr_failed')

export const options = {
  scenarios: {
    customers: {
      executor: 'ramping-vus',
      stages: [
        { duration: '1m', target: CCU },
        { duration: HOLD, target: CCU },
        { duration: '15s', target: 0 },
      ],
      gracefulRampDown: '15s',
    },
  },
  thresholds: {
    nfr_failed: ['rate<0.01'],
    'http_req_duration{kind:page}': ['p(95)<500'],
    'http_req_duration{kind:read}': ['p(95)<300', 'p(99)<1000'],
    'http_req_duration{kind:login}': ['p(95)<1000'],
  },
  summaryTrendStats: ['avg', 'med', 'p(95)', 'p(99)', 'max'],
}

function think() {
  sleep(THINK_MIN + Math.random() * (THINK_MAX - THINK_MIN))
}

function get(url, kind, headers) {
  const response = http.get(url, { headers, tags: { kind } })
  const ok = check(response, { 'answered 2xx': (r) => r.status >= 200 && r.status < 300 })
  failed.add(!ok)
  return response
}

export default function () {
  const visitor = __VU - 1
  const headers = { 'X-Forwarded-For': `10.${(visitor >> 16) & 255}.${(visitor >> 8) & 255}.${visitor & 255}` }
  const slug = SLUGS[(__VU + __ITER) % SLUGS.length]
  const query = QUERIES[(__VU + __ITER) % QUERIES.length]

  get(`${WEB}/`, 'page', headers)
  get(`${API}/api/categories`, 'read', headers)
  get(`${API}/api/products?page=1`, 'read', headers)
  think()
  get(`${API}/api/products/${slug}`, 'read', headers)
  think()
  get(`${API}/api/products/search?q=${query}`, 'read', headers)
  think()

  // About one visit in ten signs in. An unknown email still runs a full Argon2 check, so it
  // costs the same CPU as a real sign-in without touching any account.
  if (Math.random() < 0.1) {
    // Echo the CSRF cookie the backend already set, as the SPA does; k6 sends its jar's
    // cookie anyway, so a header with any other value would be refused.
    const jar = http.cookieJar()
    const [token = `nfr-${visitor}`] = jar.cookiesForURL(API).dateno_csrf || []
    jar.set(API, 'dateno_csrf', token)
    const response = http.post(
      `${API}/api/auth/login`,
      JSON.stringify({ email: `nfr-${visitor}-${__ITER}@example.com`, password: 'not-the-password' }),
      {
        headers: { ...headers, 'Content-Type': 'application/json', 'X-CSRF-Token': token },
        tags: { kind: 'login' },
      },
    )
    const ok = check(response, { 'login answered 401': (r) => r.status === 401 })
    failed.add(!ok)
    think()
  }
}
