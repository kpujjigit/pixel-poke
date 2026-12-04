// Headless-browser stand-in for the OS screen and mouse, used by practice/headless_run.py.
//
// Loads practice/target.html in headless Chromium and answers one JSON request per stdin
// line with one JSON response per stdout line:
//   {"op":"cursor"}                     -> {"ok":true,"pos":[x,y]}   virtual cursor, parked on the ring
//   {"op":"sample","x":..,"y":..,"r":..} -> {"ok":true,"rgb":[r,g,b]} average of the rendered patch
//   {"op":"click"}                      -> {"ok":true}               primary click at the cursor
//   {"op":"state"}                      -> {"ok":true,"state":{...}} window.practice.snapshot()
//   {"op":"start"}                      -> {"ok":true}               press Space (start the session)
//   {"op":"screenshot","path":".."}     -> {"ok":true}
//   {"op":"close"}                      -> {"ok":true}, then exit
// Development tool only: it needs Node and Playwright, which pixel-poke itself never uses.

"use strict";
const path = require("path");
const readline = require("readline");
const zlib = require("zlib");
const { pathToFileURL } = require("url");
const { chromium } = require("playwright");

// Minimal PNG decoder for Chromium screenshots: 8-bit RGB or RGBA, non-interlaced.
function decodePng(buf) {
  let pos = 8, width = 0, height = 0, colorType = 0;
  const idat = [];
  while (pos < buf.length) {
    const len = buf.readUInt32BE(pos), type = buf.toString("ascii", pos + 4, pos + 8);
    const data = buf.subarray(pos + 8, pos + 8 + len);
    if (type === "IHDR") {
      width = data.readUInt32BE(0); height = data.readUInt32BE(4); colorType = data[9];
      if (data[8] !== 8 || data[12] !== 0 || (colorType !== 2 && colorType !== 6)) throw new Error("unsupported PNG format");
    } else if (type === "IDAT") idat.push(data);
    else if (type === "IEND") break;
    pos += 12 + len;
  }
  const bpp = colorType === 6 ? 4 : 3, stride = width * bpp, raw = zlib.inflateSync(Buffer.concat(idat));
  const out = Buffer.alloc(stride * height);
  for (let y = 0; y < height; y++) {
    const filter = raw[y * (stride + 1)], src = y * (stride + 1) + 1, row = y * stride, prev = row - stride;
    for (let x = 0; x < stride; x++) {
      const a = x >= bpp ? out[row + x - bpp] : 0, b = y > 0 ? out[prev + x] : 0, c = x >= bpp && y > 0 ? out[prev + x - bpp] : 0;
      let v = raw[src + x];
      if (filter === 1) v += a;
      else if (filter === 2) v += b;
      else if (filter === 3) v += (a + b) >> 1;
      else if (filter === 4) { const p = a + b - c, pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c); v += pa <= pb && pa <= pc ? a : pb <= pc ? b : c; }
      out[row + x] = v & 0xff;
    }
  }
  return { width, height, bpp, pixels: out };
}

function averageRgb(png) {
  const sum = [0, 0, 0], n = png.width * png.height;
  for (let i = 0; i < n; i++) for (let ch = 0; ch < 3; ch++) sum[ch] += png.pixels[i * png.bpp + ch];
  return sum.map((v) => v / n);
}

(async () => {
  const query = process.argv[2] || "";
  const scheme = process.argv[3] || "light";
  const url = pathToFileURL(path.join(__dirname, "target.html")).href + query;
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 }, deviceScaleFactor: 1, colorScheme: scheme });
  page.on("console", (msg) => process.stderr.write(msg.text() + "\n"));  // the page's event log, for the run transcript
  await page.goto(url);
  await page.evaluate(() => document.fonts.ready);
  const target = await page.evaluate(() => window.practice.target());
  const cursor = [target.x, target.y];
  await page.mouse.move(cursor[0], cursor[1]);  // park the (virtual) pointer on the ring

  const send = (obj) => process.stdout.write(JSON.stringify(obj) + "\n");
  send({ ok: true, ready: true, pos: cursor });

  const handlers = {
    cursor: async () => ({ pos: cursor }),
    sample: async ({ x, y, r }) => {
      const clip = { x: x - r, y: y - r, width: 2 * r + 1, height: 2 * r + 1 };
      return { rgb: averageRgb(decodePng(await page.screenshot({ clip, animations: "allow" }))) };
    },
    click: async () => { await page.mouse.click(cursor[0], cursor[1]); return {}; },
    state: async () => ({ state: await page.evaluate(() => window.practice.snapshot()) }),
    start: async () => { await page.keyboard.press("Space"); return {}; },
    screenshot: async ({ path: out }) => { await page.screenshot({ path: out }); return {}; },
  };

  const rl = readline.createInterface({ input: process.stdin });
  for await (const line of rl) {
    if (!line.trim()) continue;
    const req = JSON.parse(line);
    if (req.op === "close") break;
    try {
      send({ ok: true, ...(await handlers[req.op](req)) });
    } catch (err) {
      send({ ok: false, error: String(err && err.message || err) });
    }
  }
  await browser.close();
  send({ ok: true, closed: true });
})().catch((err) => {
  process.stdout.write(JSON.stringify({ ok: false, fatal: String(err && err.stack || err) }) + "\n");
  process.exit(1);
});
