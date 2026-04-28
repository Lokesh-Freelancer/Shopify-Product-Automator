"""
Shopify Automator Pro V1.0 - Shopify API Client
==============================================
Handles non-blocking API interactions with Shopify.
Features: Adaptive Rate Limiting and Exponential Backoff Retries.
"""

import aiohttp
import asyncio
import re
from config.settings import config
from utils.helpers import api_logger, error_logger
from utils.metrics_logger import MetricsLogger
from shopify.utils import translate_shopify_error, shopify_res

class ShopifyClient:
    def __init__(self):
        # [v1.0] Dynamic Credentials Loading
        store_url = config.get("SHOPIFY_STORE_URL")
        access_token = config.get("SHOPIFY_ACCESS_TOKEN")
        
        self.base_url = f"https://{store_url}/admin/api/2026-01"
        self.headers = {
            "X-Shopify-Access-Token": access_token,
            "Content-Type": "application/json"
        }

    async def _request(self, method, endpoint, payload=None, retries=3):
        """Internal requester with exponential backoff and rate limit handling."""
        url = f"{self.base_url}/{endpoint}"
        
        async with aiohttp.ClientSession() as session:
            for attempt in range(retries):
                try:
                    async with session.request(method, url, json=payload, headers=self.headers) as resp:
                        # Handle Success
                        if resp.status in [200, 201]:
                            return shopify_res(True, data=await resp.json())
                        
                        # Handle Rate Limiting (429)
                        if resp.status == 429:
                            retry_after = float(resp.headers.get("Retry-After", 2))
                            api_logger.warning(f"⚠️ [RATE LIMIT] Waiting {retry_after}s for {endpoint}...")
                            await asyncio.sleep(retry_after)
                            continue
                        
                        # Handle Server Errors (Retriable)
                        if resp.status >= 500:
                            wait = 2 ** attempt
                            api_logger.warning(f"⚠️ [SERVER ERROR] status {resp.status}. Retrying in {wait}s...")
                            await asyncio.sleep(wait)
                            continue

                        # Handle Client Errors (Non-retriable)
                        error_text = await resp.text()
                        friendly_error = translate_shopify_error(error_text)
                        api_logger.error(f"❌ [REST API ERROR] {method} {endpoint} - Status: {resp.status} - {friendly_error}")
                        return shopify_res(False, error=f"REST Error [{resp.status}]: {friendly_error}")

                except Exception as e:
                    error_logger.error(f"Network Failure during {method} {endpoint}: {e}")
                    await asyncio.sleep(2 ** attempt)

        return shopify_res(False, error="Max retries reached (Network/Timeout)")

    async def get_products_map(self):
        """Fetches existing products and creates a handle -> info map."""
        existing_map = {}
        # Page-based fetching for large stores
        url = "products.json?limit=250&fields=id,handle,images"
        
        api_logger.info("📡 Fetching existing products from Shopify...")
        
        while url:
            async with aiohttp.ClientSession() as session:
                full_url = f"{self.base_url}/{url}" if not url.startswith("http") else url
                async with session.get(full_url, headers=self.headers) as resp:
                    if resp.status != 200: break
                    data = await resp.json()
                    
                    for p in data.get("products", []):
                        # v1.0: Collect full image metadata for precise variant-level delta checks
                        existing_map[p["handle"]] = {
                            "id": p["id"],
                            "images": [(img.get("id"), img.get("src"), img.get("alt")) for img in p.get("images", [])]
                        }
                    
                    # Manual pagination check
                    link_header = resp.headers.get("Link")
                    url = None
                    if link_header and 'rel="next"' in link_header:
                        match = re.search(r'<(https://[^>]+)>;\s*rel="next"', link_header)
                        if match: url = match.group(1)
            
            if not url: break

        api_logger.info(f"✅ Found {len(existing_map)} products in store.")
        return existing_map

    async def upsert_product(self, product_data, existing_id=None):
        """Creates or updates a product. Returns formatted result."""
        metrics = MetricsLogger("REST Upsert").start()
        
        endpoint = f"products/{existing_id}.json" if existing_id else "products.json"
        method = "PUT" if existing_id else "POST"
        url = f"{self.base_url}/{endpoint}"
        
        payload = {"product": product_data}
        
        async with aiohttp.ClientSession() as session:
            for attempt in range(3):
                try:
                    async with session.request(method, url, json=payload, headers=self.headers) as resp:
                        if resp.status in [200, 201]:
                            result = await resp.json()
                            action = "UPDATED" if existing_id else "CREATED"
                            handle = product_data.get('handle', 'unknown')
                            api_logger.info(f"   [REST SYNC] ✅ {action}: {handle}")
                            metrics.stop().log_diagnostic(item_count=1, level="DEBUG")
                            return shopify_res(True, data=result.get("product", {}))
                        
                        if resp.status == 429:
                            retry_after = float(resp.headers.get("Retry-After", 2))
                            api_logger.warning(f"⚠️ [RATE LIMIT] Retrying in {retry_after}s...")
                            await asyncio.sleep(retry_after)
                            continue
                        
                        if resp.status >= 500:
                            await asyncio.sleep(2 ** attempt)
                            continue
                        
                        metrics.stop().log_diagnostic(item_count=1)
                        
                        # Capture, translate, and return actual Shopify error
                        error_body = await resp.json()
                        raw_errors = error_body.get("errors", {})
                        
                        if isinstance(raw_errors, dict):
                            parts = []
                            for k, v in raw_errors.items():
                                raw_v = ", ".join(v) if isinstance(v, list) else str(v)
                                friendly = translate_shopify_error(raw_v)
                                parts.append(f"{k}: {friendly}")
                            error_msg = "; ".join(parts)
                        else:
                            error_msg = translate_shopify_error(str(raw_errors))
                        
                        api_logger.error(f"❌ [REST API ERROR] Status {resp.status} - {error_msg}")
                        metrics.stop().log_diagnostic(item_count=1, level="DEBUG")
                        return shopify_res(False, error=error_msg)

                except Exception as e:
                    error_logger.error(f"Network Failure: {e}")
                    await asyncio.sleep(2 ** attempt)
        
        return shopify_res(False, error="Max retries reached (Network/Timeout)")

    async def test_connection(self):
        """Minimal request to check store credentials."""
        # Ping the Shop endpoint as it's the lightest check
        res = await self._request("GET", "shop.json")
        return res["success"] and res["data"] and "shop" in res["data"]

    async def get_primary_location_id(self):
        """Fetches the primary active location ID for the store via REST."""
        res_obj = await self._request("GET", "locations.json")
        if res_obj["success"] and res_obj["data"] and "locations" in res_obj["data"]:
            # Find the first active location (Shopify usually has at least one)
            for loc in res_obj["data"]["locations"]:
                if loc.get("active"):
                    api_logger.info(f"📍 [REST] Detected Primary Location: {loc.get('id')} ({loc.get('name')})")
                    return shopify_res(True, data=loc["id"])
        
        error_msg = res_obj.get("error", "Primary location not found via REST.")
        return shopify_res(False, error=error_msg)

    async def get_active_location_ids(self):
        """Fetches all active location IDs for the store via REST and returns GIDs."""
        res_obj = await self._request("GET", "locations.json")
        location_gids = []
        if res_obj["success"] and res_obj["data"] and "locations" in res_obj["data"]:
            for loc in res_obj["data"]["locations"]:
                if loc.get("active"):
                    loc_id = str(loc["id"])
                    gid = loc_id if loc_id.startswith("gid://") else f"gid://shopify/Location/{loc_id}"
                    location_gids.append(gid)
            return shopify_res(True, data=location_gids)
        
        return shopify_res(False, error="Could not fetch locations.")

    async def set_inventory_level(self, inventory_item_id, location_id, qty):
        """Directly sets the inventory quantity for an item at a specific location via REST."""
        payload = {
            "location_id": location_id,
            "inventory_item_id": inventory_item_id,
            "available": int(qty)
        }
        # Uses the inventory_levels/set.json endpoint for 100% reliability
        return await self._request("POST", "inventory_levels/set.json", payload)

    async def update_variant_image(self, variant_id, image_id):
        """Links an existing product image to a specific variant via REST."""
        payload = {
            "variant": {
                "id": variant_id,
                "image_id": image_id
            }
        }
        return await self._request("PUT", f"variants/{variant_id}.json", payload)

    async def upload_image_base64(self, product_id, base64_data, alt_text=""):
        """Force-injects a Base64-encoded image directly into a Product's gallery via REST."""
        payload = {
            "image": {
                "attachment": base64_data,
                "alt": alt_text
            }
        }
        return await self._request("POST", f"products/{product_id}/images.json", payload)

