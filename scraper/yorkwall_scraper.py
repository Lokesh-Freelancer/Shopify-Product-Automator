"""
Shopify Automator Pro V1.0 - Yorkwall Scraper
==============================================
High-performance scraper using Playwright.
Features: Browser Context Reuse, Smart Waiting (#ProductImage), and SKU Caching.
"""

import os
import asyncio
import json
import re
from pathlib import Path
from playwright.async_api import async_playwright
from config.settings import (
    DATA_DIR, CACHE_FILE, config, SCRAPER_WAIT_TIME
)
from utils.helpers import scraper_logger, error_logger, workflow_logger

AUTH_FILE = DATA_DIR / "auth.json"

class YorkwallScraper:
    def __init__(self, headless=True):
        self.headless = headless
        self.cache = self._load_cache()

    def _load_cache(self):
        """Loads SKUs that were previously successfully scraped."""
        if CACHE_FILE.exists():
            try:
                with open(CACHE_FILE, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                error_logger.error(f"Failed to load cache: {e}")
        return {}

    def _save_cache(self):
        """Persists the current cache to disk."""
        try:
            with open(CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.cache, f, indent=2)
        except Exception as e:
            error_logger.error(f"Failed to save cache: {e}")

    async def perform_login(self, browser):
        """Initial login to capture storage state."""
        scraper_logger.info("Starting Yorkwall Auto-Login...")
        from config.settings import YORKWALL_USERNAME, YORKWALL_PASSWORD
        
        if not YORKWALL_USERNAME or not YORKWALL_PASSWORD:
            error_logger.error("❌ Yorkwall credentials missing!")
            return False

        context = await browser.new_context()
        page = await context.new_page()
        try:
            await page.goto("https://www.yorkwall.com/Login", timeout=60000)
            await page.get_by_placeholder("Customer Number").fill(str(YORKWALL_USERNAME))
            await page.get_by_placeholder("Password").fill(str(YORKWALL_PASSWORD))
            async with page.expect_navigation(timeout=60000, wait_until="domcontentloaded"):
                await page.locator("button:has-text('SIGN IN')").first.click()
                
            if "login" not in page.url.lower():
                await context.storage_state(path=AUTH_FILE)
                scraper_logger.info("Login successful and session saved.")
                return True
            return False
        except Exception as e:
            error_logger.error(f"Login Failure: {e}")
            return False
        finally:
            await context.close()

    async def scrape_sku_worker(self, context, sku, results, semaphore, prices=None):
        """
        Scrapes a single SKU using a shared browser context.
        Uses SMART WAITING instead of fixed sleeps.
        """
        async with semaphore:
            # Check Cache First (Only if NOT healing/extracting prices)
            if prices is None and sku in self.cache:
                results[sku] = self.cache[sku]
                if self.cache[sku]:
                    scraper_logger.info(f"📦 [CACHE] SKU: {sku} - Found {len(results[sku])} images.")
                else:
                    scraper_logger.info(f"📦 [CACHE] SKU: {sku} - Previously verified missing images. Skipping.")
                return

            page = await context.new_page()
            url = f"https://www.yorkwall.com/Product/Search?sku={sku}"
            scraper_logger.info(f"[SCRAPE] SKU: {sku}")
            
            try:
                await page.goto(url, timeout=60000, wait_until="domcontentloaded")
                
                # Check for login redirect (session expired)
                if "Login" in await page.title() or await page.query_selector("input[name='CustomerNumber']"):
                    scraper_logger.warning(f"Session expired while scraping {sku}. Force re-login required.")
                    raise Exception("SESSION_EXPIRED")
                
                # SMART WAITING: Wait for the main product image or 5s timeout
                try:
                    await page.wait_for_selector("#ProductImage", timeout=10000)
                except:
                    # Fallback to a short sleep if selector doesn't appear immediately
                    await asyncio.sleep(SCRAPER_WAIT_TIME)
                
                images = []
                # Extract main image
                main_img = await page.query_selector("#ProductImage")
                if main_img:
                    src = await main_img.get_attribute("src")
                    if src and "noimage" not in src.lower():
                        images.append(src)
                
                # Extract thumbnails
                thumbnails = await page.query_selector_all(".product-thumbnail img")
                for img in thumbnails:
                    src = await img.get_attribute("src")
                    if src and src not in images and "noimage" not in src.lower():
                        images.append(src)
                
                # Only cache if results were found, to allow retries for missing images
                if images:
                    results[sku] = images
                    self.cache[sku] = images
                else:
                    results[sku] = []
                    # Optional: Remove from cache if it was there as empty before
                    if sku in self.cache and not self.cache[sku]:
                        del self.cache[sku]                
                if images:
                    scraper_logger.info(f"   -> Found {len(images)} images.")
                else:
                    scraper_logger.warning(f"   -> No images found.")

                # --- PRICE EXTRACTION (Healing Logic) ---
                if prices is not None:
                    product_info_el = await page.query_selector(".productInfo")
                    if product_info_el:
                        info_text = await product_info_el.inner_text()
                        # Regex for MSRP: $XX.XX (from test_heal_logic.py)
                        match = re.search(r"MSRP:\s*\$\s*([\d,.]+)", info_text)
                        if match:
                            found_price = match.group(1).replace(',', '')
                            prices[sku] = found_price
                            scraper_logger.info(f"   -> Found Price: ${found_price}")
                        else:
                            scraper_logger.warning(f"   -> MSRP not found in info box for {sku}.")
                    else:
                        scraper_logger.warning(f"   -> Product info el not found for {sku}.")
                    
            except Exception as e:
                # RE-RAISE session expired to trigger global retry in run()
                if str(e) == "SESSION_EXPIRED":
                    raise e
                error_logger.error(f"Error scraping {sku}: {e}")
                results[sku] = []
            finally:
                await page.close()

    async def run(self, sku_list, progress_callback=None, prices=None):
        """
        Main orchestrator for the scraping session.
        Uses a High-Stability Loop to handle session expiry and large datasets.
        """
        # [v1.0] Uses Central Config Manager with refresh capability
        config.reload()
        max_concurrent = config.get("SCRAPER_MAX_CONCURRENT", 7)

        results = {}
        
        # [V1.0] Healing Bypass Logic: If extracting prices, force re-scrape to avoid missing data
        if prices is not None:
            pending_skus = list(sku_list)
            scraper_logger.info(f"💉 Healing mode active. Bypassing cache for {len(sku_list)} SKUs.")
        else:
            pending_skus = [s for s in sku_list if s not in self.cache]
        
        # Add cached items to results immediately (even if we are re-scraping images)
        for s in sku_list:
            if s in self.cache:
                results[s] = self.cache[s]

        if not pending_skus: 
            return results

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=self.headless)
            
            async def _get_context():
                if not AUTH_FILE.exists():
                    if not await self.perform_login(browser):
                        return None
                return await browser.new_context(
                    storage_state=AUTH_FILE,
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )

            context = await _get_context()
            if not context:
                await browser.close()
                return results

            semaphore = asyncio.Semaphore(max_concurrent)
            
            # Progress tracking
            total_to_scrape = len(pending_skus)
            completed_count = 0
            
            msg_start = f"🤖 Launching high-stability engine for {total_to_scrape} new SKUs (Concurrence: {max_concurrent})"
            scraper_logger.info(msg_start)
            workflow_logger.info(msg_start)

            retry_limit = 3
            attempt = 0

            while pending_skus and attempt < retry_limit:
                try:
                    current_batch = list(pending_skus)
                    tasks = []
                    
                    for sku in current_batch:
                        async def _task_wrapper(s=sku):
                            nonlocal completed_count
                            try:
                                await self.scrape_sku_worker(context, s, results, semaphore, prices=prices)
                                if s in results:
                                    pending_skus.remove(s)
                                    completed_count += 1
                                    
                                    # Incremental Saving & Reporting
                                    if completed_count % 20 == 0:
                                        self._save_cache()
                                        if progress_callback:
                                            await progress_callback(completed_count, total_to_scrape, sk=s)
                                            
                            except Exception as e:
                                if str(e) == "SESSION_EXPIRED":
                                    raise e # Propagate to while loop
                                error_logger.error(f"Failed SKU {s}: {e}")
                                if s in pending_skus: pending_skus.remove(s)

                        tasks.append(_task_wrapper())

                    await asyncio.gather(*tasks)
                    
                except Exception as e:
                    if str(e) == "SESSION_EXPIRED":
                        attempt += 1
                        scraper_logger.warning(f"⚠️ Session expired mid-run (Attempt {attempt}/{retry_limit}). Repairing session...")
                        await context.close()
                        if AUTH_FILE.exists(): AUTH_FILE.unlink()
                        context = await _get_context()
                        if not context: break
                        await asyncio.sleep(2) # Cooldown before resume
                    else:
                        error_logger.error(f"Fatal scraper loop error: {e}")
                        break

            # Final persistence
            self._save_cache()
            await context.close()
            await browser.close()
            
            scraper_logger.info(f"✅ Scraping session complete. Processed {completed_count} SKUs.")
            
        return results
