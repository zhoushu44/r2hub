// Minimal CDP helper for the cf-r2 onboarding flow.
// Talks to an already-running Chrome via --remote-debugging-port (never kills it).
//   node cdp.mjs shot  [out.png]            screenshot current CF tab
//   node cdp.mjs eval  "<js expression>"    evaluate in CF tab, print JSON
//   node cdp.mjs tabs                        list tabs
//   node cdp.mjs open  <url>                 navigate CF tab
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const puppeteer = require('E:/360MoveData/Users/Administrator/Desktop/DSAgent-Plugin/doubao/engine/node_modules/puppeteer-core')
const PORT = process.env.CDP_PORT || 9333
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function connect() {
  const browser = await puppeteer.connect({ browserURL: `http://127.0.0.1:${PORT}`, defaultViewport: null })
  return browser
}

async function cfTab(browser) {
  for (let i = 0; i < 20; i++) {
    const pages = await browser.pages()
    const hit = pages.filter((p) => { try { return /cloudflare\.com/i.test(p.url()) } catch { return false } }).pop()
    if (hit) return hit
    await sleep(500)
  }
  return null
}

const [cmd, ...rest] = process.argv.slice(2)
const browser = await connect()
try {
  let page = await cfTab(browser)
  if (!page) { console.log('NO_CF_TAB'); process.exit(2) }

  if (cmd === 'tabs') {
    for (const p of await browser.pages()) console.log(p.url())
  } else if (cmd === 'open') {
    await page.goto(rest[0], { waitUntil: 'domcontentloaded', timeout: 45000 })
    await sleep(1500)
    console.log(page.url())
  } else if (cmd === 'shot') {
    const out = rest[0] || path.join(process.cwd(), 'artifacts', 'cf-shot.png')
    fs.mkdirSync(path.dirname(out), { recursive: true })
    await page.screenshot({ path: out, fullPage: false })
    console.log(out)
  } else if (cmd === 'eval') {
    let r, lastErr
    for (let i = 0; i < 20; i++) {
      try { r = await page.evaluate(new Function(`return (${rest[0]})`)); lastErr = null; break } catch (e) { lastErr = e; await sleep(500) }
    }
    if (lastErr) { console.log('EVAL_FAILED: ' + lastErr.message); process.exit(3) }
    console.log(JSON.stringify(r, null, 2))
  } else if (cmd === 'text') {
    const t = (await page.evaluate(() => (document.body && document.body.innerText) || '')).slice(0, Number(rest[0] || 3000))
    console.log(t)
  } else {
    console.log('usage: shot|eval|tabs|open|text')
  }
} finally {
  await browser.disconnect() // keep Chrome alive
}
