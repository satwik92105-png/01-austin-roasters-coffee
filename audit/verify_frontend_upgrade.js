const { chromium } = require('@playwright/test');
const fs = require('fs');
const path = require('path');
const http = require('http');

const REPO_ROOT = path.resolve(__dirname, '..');

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.txt': 'text/plain; charset=utf-8',
  '.xml': 'application/xml; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.webp': 'image/webp'
};

function startStaticServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const cleanUrl = (req.url || '/').split('?')[0];
      let rel = cleanUrl === '/' ? 'index.html' : cleanUrl.replace(/^\/+/, '');
      let filePath = path.join(REPO_ROOT, rel);
      if (fs.existsSync(filePath) && fs.statSync(filePath).isDirectory()) {
        filePath = path.join(filePath, 'index.html');
      }
      if (!fs.existsSync(filePath) || !filePath.startsWith(REPO_ROOT)) {
        res.writeHead(404, { 'Content-Type': 'text/html; charset=utf-8' });
        res.end(fs.readFileSync(path.join(REPO_ROOT, '404.html')));
        return;
      }
      const ext = path.extname(filePath).toLowerCase();
      res.writeHead(200, { 'Content-Type': MIME_TYPES[ext] || 'application/octet-stream' });
      fs.createReadStream(filePath).pipe(res);
    });
    server.listen(0, '127.0.0.1', () => {
      resolve(server);
    });
  });
}

const VIEWPORTS = [
  { name: '360x800', width: 360, height: 800, isMobile: true },
  { name: '390x844', width: 390, height: 844, isMobile: true },
  { name: '768x1024', width: 768, height: 1024, isMobile: true },
  { name: '1366x768', width: 1366, height: 768, isMobile: false },
  { name: '1920x1080', width: 1920, height: 1080, isMobile: false }
];

const PAGES_TO_CHECK = [
  'index.html',
  'demo.html',
  'tier1/index.html',
  'tier2/index.html',
  'tier2/menu.html',
  'tier2/reserve.html',
  'tier2/story.html',
  'tier2/contact.html',
  'tier2/admin.html',
  'tier3/index.html',
  'tier3/menu.html',
  'tier3/subscribe.html',
  'tier3/catering.html',
  'tier3/track.html',
  'tier3/reserve.html',
  'tier3/story.html',
  'tier3/contact.html',
  'tier3/kitchen.html',
  'tier3/admin.html',
  'privacy.html',
  'terms.html',
  'refund-policy.html',
  '404.html'
];

async function main() {
  const server = await startStaticServer();
  const port = server.address().port;
  const baseUrl = `http://127.0.0.1:${port}`;
  console.log(`Static verification server listening at ${baseUrl}`);

  const failures = [];
  const browser = await chromium.launch({ headless: true, channel: 'chrome' });

  try {
    // 1. Check robots.txt & sitemap.xml HTTP 200 and rules
    for (const staticFile of ['robots.txt', 'sitemap.xml']) {
      const resp = await fetch(`${baseUrl}/${staticFile}`);
      const text = await resp.text();
      if (resp.status !== 200) {
        failures.push(`${staticFile} returned ${resp.status}`);
      }
      if (staticFile === 'robots.txt') {
        for (const dis of ['/tier2/admin.html', '/tier3/admin.html', '/tier3/kitchen.html', '/owner.html']) {
          if (!text.includes(`Disallow: ${dis}`)) {
            failures.push(`robots.txt missing Disallow: ${dis}`);
          }
        }
      }
      if (staticFile === 'sitemap.xml') {
        if (!text.includes('privacy.html') || !text.includes('tier3/menu.html')) {
          failures.push('sitemap.xml missing expected public routes');
        }
      }
    }

    // 2. Multi-viewport layout & overflow check + pageerrors across all 23 pages
    for (const vp of VIEWPORTS) {
      const context = await browser.newContext({ viewport: { width: vp.width, height: vp.height } });
      const page = await context.newPage();

      for (const rel of PAGES_TO_CHECK) {
        const pageErrors = [];
        page.removeAllListeners('pageerror');
        page.on('pageerror', (err) => pageErrors.push(err.message));

        const res = await page.goto(`${baseUrl}/${rel}`, { waitUntil: 'domcontentloaded', timeout: 20000 });
        await page.waitForTimeout(180);

        if (!res || res.status() !== 200) {
          failures.push(`[${vp.name}] ${rel} status=${res ? res.status() : 'null'}`);
          continue;
        }
        if (pageErrors.length > 0) {
          failures.push(`[${vp.name}] ${rel} JS errors: ${pageErrors.join(' | ')}`);
        }

        const metrics = await page.evaluate(() => {
          const doc = document.documentElement;
          const sw = doc.scrollWidth;
          const iw = window.innerWidth;
          const title = document.title;
          const desc = document.querySelector('meta[name="description"]')?.getAttribute('content') || '';
          const og = document.querySelector('meta[property="og:title"]')?.getAttribute('content') || '';
          const ldScripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]')).map(s => s.textContent);
          return { sw, iw, title, desc, og, ldScripts };
        });

        if (metrics.sw > metrics.iw + 1) {
          failures.push(`[${vp.name}] ${rel} HORIZONTAL OVERFLOW: scrollWidth=${metrics.sw} > innerWidth=${metrics.iw}`);
        }
        if (!metrics.title || !metrics.desc) {
          failures.push(`[${vp.name}] ${rel} missing title/meta description`);
        }
        if (rel !== '404.html' && !metrics.og) {
          failures.push(`[${vp.name}] ${rel} missing Open Graph meta tags`);
        }
        for (const rawLd of metrics.ldScripts) {
          if (rawLd.includes('aggregateRating')) {
            failures.push(`[${vp.name}] ${rel} contains aggregateRating in JSON-LD`);
          }
        }
      }
      await context.close();
    }

    // 3. Dedicated Desktop Phenomenon Studio Hero, Interactive Steps & Scroll Ruler Check
    {
      const ctx = await browser.newContext({ viewport: { width: 1366, height: 768 } });
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/tier3/index.html`, { waitUntil: 'domcontentloaded' });
      await page.waitForTimeout(450);

      const desktopStudio = await page.evaluate(() => {
        const html = document.documentElement.outerHTML;
        const ruler = document.getElementById('studio-scroll-ruler');
        const steps = document.querySelectorAll('.studio-step-item');
        const footer = document.querySelector('footer')?.innerHTML || '';
        return {
          hasPortalFlash: !!document.getElementById('portal-zoom-section') || html.includes('TorusKnotGeometry') || html.includes('three.min.js'),
          hasHeroStage: !!document.getElementById('studio-hero-stage'),
          stepCount: steps.length,
          rulerVisible: ruler ? getComputedStyle(ruler).display !== 'none' : false,
          lenisActive: !!window.lenis,
          hasLegalFooter: footer.includes('privacy.html') && footer.includes('terms.html') && footer.includes('refund-policy.html'),
          hasSkipLink: !!document.querySelector('.skip-to-content')
        };
      });

      if (desktopStudio.hasPortalFlash) {
        failures.push('tier3/index.html still contains legacy portal flash or Three.js script');
      }
      if (!desktopStudio.hasHeroStage || desktopStudio.stepCount !== 5) {
        failures.push(`Phenomenon Studio hero invalid: ${JSON.stringify(desktopStudio)}`);
      }
      if (!desktopStudio.rulerVisible || !desktopStudio.lenisActive) {
        failures.push(`Desktop scroll ruler or Lenis inactive: ${JSON.stringify(desktopStudio)}`);
      }
      if (!desktopStudio.hasLegalFooter || !desktopStudio.hasSkipLink) {
        failures.push('tier3/index.html missing legal footer links or skip-to-content');
      }

      // Click Step 3 and verify caption/step switches cleanly
      await page.click('.studio-step-item[data-step="2"]');
      await page.waitForTimeout(150);
      const step3Meta = await page.textContent('#studio-telemetry-meta');
      if (!step3Meta || !step3Meta.includes('03')) {
        failures.push(`Step 3 activation failed: meta=${step3Meta}`);
      }

      // Scroll down so hero leaves viewport and IntersectionObserver pauses tilt rAF
      await page.evaluate(() => window.scrollTo(0, 1800));
      await page.waitForTimeout(350);
      const tiltActiveOffscreen = await page.evaluate(() => window.__studioTiltActive);
      if (tiltActiveOffscreen !== false) {
        failures.push(`Studio 3D tilt loop failed to pause off-screen: ${tiltActiveOffscreen}`);
      }

      // Check Escape dismisses cart drawer
      await page.click('#header-cart-btn');
      await page.waitForTimeout(150);
      const openState = await page.evaluate(() => document.getElementById('cart-drawer').classList.contains('is-open'));
      await page.keyboard.press('Escape');
      await page.waitForTimeout(150);
      const closedAfterEsc = await page.evaluate(() => !document.getElementById('cart-drawer').classList.contains('is-open'));
      if (!openState || !closedAfterEsc) {
        failures.push(`Escape dismissal failed: opened=${openState}, closedAfterEsc=${closedAfterEsc}`);
      }
      await ctx.close();
    }

    // 4. Mobile Sticky Bar & Native Touch Scroll Check (390x844)
    {
      const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/tier3/index.html`, { waitUntil: 'domcontentloaded' });
      await page.waitForTimeout(350);

      const mobileState = await page.evaluate(() => {
        const bar = document.getElementById('mobile-sticky-bar');
        const cs = bar ? getComputedStyle(bar) : null;
        const ruler = document.getElementById('studio-scroll-ruler');
        const rulerDisplay = ruler ? getComputedStyle(ruler).display : 'none';
        return {
          lenisDisabled: !window.lenis,
          rulerHidden: rulerDisplay === 'none',
          stickyDisplay: cs ? cs.display : 'none',
          hasOrderBtn: !!document.getElementById('mobile-sticky-order-btn'),
          hasCartBtn: !!document.getElementById('mobile-sticky-cart-btn')
        };
      });

      if (!mobileState.lenisDisabled || !mobileState.rulerHidden) {
        failures.push(`Mobile Lenis or desktop ruler not disabled cleanly: ${JSON.stringify(mobileState)}`);
      }
      if (mobileState.stickyDisplay !== 'flex' || !mobileState.hasOrderBtn || !mobileState.hasCartBtn) {
        failures.push(`Mobile sticky bar invalid on 390x844: ${JSON.stringify(mobileState)}`);
      }

      await page.click('#mobile-sticky-cart-btn');
      await page.waitForTimeout(150);
      const drawerOpenMobile = await page.evaluate(() => document.getElementById('cart-drawer').classList.contains('is-open'));
      if (!drawerOpenMobile) {
        failures.push('Mobile sticky bar Cart button failed to open #cart-drawer');
      }
      await ctx.close();
    }

    // 5. Verify Part 2 Pill Badge Cleanup & Underline Menu Filter Bar
    {
      const ctx = await browser.newContext({ viewport: { width: 1366, height: 768 } });
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/tier3/menu.html`, { waitUntil: 'domcontentloaded' });
      await page.waitForTimeout(300);

      const menuStyleAudit = await page.evaluate(() => {
        const eyebrow = document.querySelector('.eyebrow-label');
        const eyebrowCs = eyebrow ? getComputedStyle(eyebrow) : null;
        const activeTab = document.querySelector('.menu-filter-tab.active');
        const tabCs = activeTab ? getComputedStyle(activeTab) : null;
        return {
          decorativeCardBadges: document.querySelectorAll('.card-badge').length,
          eyebrowTransparent: eyebrowCs ? (eyebrowCs.backgroundColor === 'rgba(0, 0, 0, 0)' && eyebrowCs.borderRadius === '0px') : false,
          activeTabBg: tabCs ? tabCs.backgroundColor : '',
          activeTabBorderRadius: tabCs ? tabCs.borderRadius : '',
          hasThreeJsOrSkew: document.documentElement.outerHTML.includes('three.min.js') || document.documentElement.outerHTML.includes('skewY')
        };
      });

      if (menuStyleAudit.decorativeCardBadges !== 0) {
        failures.push(`tier3/menu.html still has ${menuStyleAudit.decorativeCardBadges} decorative .card-badge overlays`);
      }
      if (!menuStyleAudit.eyebrowTransparent) {
        failures.push(`tier3/menu.html eyebrow badge not unboxed: ${JSON.stringify(menuStyleAudit)}`);
      }
      if (menuStyleAudit.activeTabBg !== 'rgba(0, 0, 0, 0)' || menuStyleAudit.activeTabBorderRadius !== '0px') {
        failures.push(`tier3/menu.html category filter tab not underline style: ${JSON.stringify(menuStyleAudit)}`);
      }
      if (menuStyleAudit.hasThreeJsOrSkew) {
        failures.push('tier3/menu.html still references three.min.js or skewY');
      }
      await ctx.close();
    }
  } finally {
    await browser.close();
    server.close();
  }

  console.log(`\nChecked ${PAGES_TO_CHECK.length} pages across ${VIEWPORTS.length} viewports + WebGL/StickyBar/Escape contracts.`);
  if (failures.length > 0) {
    console.error(`FAILED (${failures.length}):\n - ` + failures.join('\n - '));
    process.exit(1);
  }
  console.log('ALL FRONTEND UPGRADE CHECKS PASSED (0 failures).');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
