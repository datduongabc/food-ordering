// Lab Core Web Vitals (LCP, CLS, INP, FCP, TTFB) for the main pages on an emulated phone.
// Usage, from frontend/ against a running stack: node scripts/web-vitals.mjs [slow4g|4g]
//   slow4g: Lighthouse's mobile profile (1.6 Mbps, 150 ms RTT, 4x slower CPU)
//   4g:     WebPageTest's 4G profile (9 Mbps, 170 ms RTT, 4x slower CPU)
import { chromium, devices } from 'playwright'

const BASE = process.env.BASE_URL ?? 'http://localhost:8000'
const PROFILES = {
  slow4g: { latency: 150, down: 1.6, up: 0.75 },
  '4g': { latency: 170, down: 9, up: 9 },
}
const profile = PROFILES[process.argv[2] ?? 'slow4g']
if (!profile) throw new Error(`Unknown profile ${process.argv[2]}; use slow4g or 4g`)
const MBPS = (1024 * 1024) / 8
const PAGES = [
  { path: '/', click: 'a[href="/menu"]' },
  { path: '/menu', click: 'button:has-text("Khai vị")' },
  { path: '/menu/caesar-salad', click: 'button:has-text("Thêm")' },
]
const RUNS = 3

const browser = await chromium.launch()
const results = []
for (const { path, click } of PAGES) {
  for (let run = 0; run < RUNS; run++) {
    const context = await browser.newContext({ ...devices['Pixel 7'], locale: 'vi-VN' })
    const page = await context.newPage()
    const cdp = await context.newCDPSession(page)
    await cdp.send('Network.enable')
    await cdp.send('Network.emulateNetworkConditions', {
      offline: false,
      latency: profile.latency,
      downloadThroughput: profile.down * MBPS,
      uploadThroughput: profile.up * MBPS,
    })
    await cdp.send('Emulation.setCPUThrottlingRate', { rate: 4 })
    await page.addInitScript(() => {
      window.__cwv = { lcp: 0, cls: 0, inp: 0 }
      new PerformanceObserver((l) => {
        for (const e of l.getEntries()) window.__cwv.lcp = e.startTime
      }).observe({ type: 'largest-contentful-paint', buffered: true })
      new PerformanceObserver((l) => {
        for (const e of l.getEntries()) if (!e.hadRecentInput) window.__cwv.cls += e.value
      }).observe({ type: 'layout-shift', buffered: true })
      new PerformanceObserver((l) => {
        for (const e of l.getEntries())
          if (e.interactionId) window.__cwv.inp = Math.max(window.__cwv.inp, e.duration)
      }).observe({ type: 'event', buffered: true, durationThreshold: 16 })
    })
    await page.goto(BASE + path, { waitUntil: 'networkidle' })
    await page.waitForTimeout(500)
    await page
      .locator(click)
      .first()
      .click({ noWaitAfter: true })
      .catch(() => {})
    await page.waitForTimeout(1000)
    const m = await page.evaluate(() => {
      const nav = performance.getEntriesByType('navigation')[0]
      const fcp = performance.getEntriesByName('first-contentful-paint')[0]
      return { ...window.__cwv, ttfb: nav.responseStart, fcp: fcp ? fcp.startTime : 0 }
    })
    results.push({ path, ...m })
    await context.close()
  }
}
await browser.close()
const median = (xs) => xs.sort((a, b) => a - b)[Math.floor(xs.length / 2)]
for (const { path } of PAGES) {
  const rs = results.filter((r) => r.path === path)
  const f = (k, d = 0) => median(rs.map((r) => r[k])).toFixed(d)
  console.log(
    `${path.padEnd(20)} TTFB=${f('ttfb')}ms FCP=${f('fcp')}ms LCP=${f('lcp')}ms CLS=${f('cls', 3)} INP=${f('inp')}ms`,
  )
}
