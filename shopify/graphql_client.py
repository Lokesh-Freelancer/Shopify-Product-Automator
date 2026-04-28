"""
Shopify Automator Pro V1.0 - GraphQL API Client
======================================================
Handles non-blocking GraphQL API interactions with Shopify.
Features: Adaptive Rate Limiting, Exponential Backoff Retries, and Error Parsing.
"""

import aiohttp
import asyncio
from config.settings import config
from utils.helpers import api_logger, error_logger
from utils.metrics_logger import MetricsLogger
from shopify.utils import translate_shopify_error, shopify_res

class ShopifyGraphQLClient:
    def __init__(self):
        # [v1.0] Dynamic Credentials Loading
        store_url = config.get("SHOPIFY_STORE_URL")
        access_token = config.get("SHOPIFY_ACCESS_TOKEN")
        
        self.endpoint = f"https://{store_url}/admin/api/2026-01/graphql.json"
        self.headers = {
            "X-Shopify-Access-Token": access_token,
            "Content-Type": "application/json"
        }

    async def execute(self, query: str, variables: dict = None, retries=3):
        """Executes a GraphQL query or mutation with exponential backoff."""
        metrics = MetricsLogger("GraphQL Execution").start()
        
        payload = {"query": query}
        if variables:
            payload["variables"] = variables

        async with aiohttp.ClientSession() as session:
            for attempt in range(retries):
                try:
                    async with session.post(self.endpoint, json=payload, headers=self.headers) as resp:
                        # Handle HTTP Rate Limiting (429)
                        if resp.status == 429:
                            retry_after = float(resp.headers.get("Retry-After", 2))
                            api_logger.warning(f"⚠️ [GRAPHQL RATE LIMIT] Waiting {retry_after}s...")
                            await asyncio.sleep(retry_after)
                            continue
                        
                        # Handle Server Errors (Retriable)
                        if resp.status >= 500:
                            wait = 2 ** attempt
                            api_logger.warning(f"⚠️ [GRAPHQL SERVER ERROR] status {resp.status}. Retrying in {wait}s...")
                            await asyncio.sleep(wait)
                            continue

                        # Handle Client Errors (401, 404)
                        if resp.status not in [200, 201]:
                            error_text = await resp.text()
                            friendly_err = translate_shopify_error(error_text)
                            api_logger.error(f"❌ [GRAPHQL HTTP ERROR] Status: {resp.status} - {friendly_err}")
                            return shopify_res(False, error=f"GraphQL HTTP Error [{resp.status}]: {friendly_err}")

                        resp_json = await resp.json()
                        
                        # Handle GraphQL Payload Errors (Syntax, Auth, Missing Variables)
                        if "errors" in resp_json:
                            metrics.stop().log_diagnostic(item_count=1, level="DEBUG")
                            err_msgs = [translate_shopify_error(e.get("message", "Unknown error")) for e in resp_json["errors"]]
                            api_logger.error(f"❌ [GRAPHQL ENGINE ERROR] {err_msgs}")
                            return shopify_res(False, error=f"GraphQL Engine Error: {'; '.join(err_msgs)}")

                        # Success
                        metrics.stop().log_diagnostic(item_count=1, level="DEBUG")
                        return shopify_res(True, data=resp_json.get("data"))

                except Exception as e:
                    error_logger.error(f"Network Failure during GraphQL execution: {e}")
                    await asyncio.sleep(2 ** attempt)

        return shopify_res(False, error="Max retries reached (GraphQL Network Failure)")

    async def get_primary_location_id(self):
        """Fetches the primary location ID for the store via GraphQL."""
        query = """
        {
          locations(first: 5) {
            edges {
              node {
                id
                name
                isPrimary
              }
            }
          }
        }
        """
        res_obj = await self.execute(query)
        if res_obj["success"] and res_obj["data"] and "locations" in res_obj["data"]:
            data = res_obj["data"]
            for edge in data["locations"]["edges"]:
                node = edge["node"]
                api_logger.info(f"📍 [GraphQL] Detected Primary Location: {node.get('id')} ({node.get('name')})")
                return shopify_res(True, data=node["id"])
            
            # Fallback to first location
            if data["locations"]["edges"]:
                f_id = data["locations"]["edges"][0]["node"]["id"]
                return shopify_res(True, data=f_id)
        
        error_msg = res_obj.get("error", "Primary location not found via GraphQL.")
        return shopify_res(False, error=error_msg)

    async def get_active_location_ids(self):
        """Fetches all active location IDs for the store via GraphQL."""
        query = """
        {
          locations(first: 20) {
            edges {
              node {
                id
              }
            }
          }
        }
        """
        res_obj = await self.execute(query)
        if res_obj["success"] and res_obj["data"] and "locations" in res_obj["data"]:
            loc_ids = [edge["node"]["id"] for edge in res_obj["data"]["locations"]["edges"]]
            return shopify_res(True, data=loc_ids)
        return shopify_res(False, error="Failed to fetch GraphQL locations.")

    async def productVariantUpdate(self, variant_id: str, media_id: str):
        """Links a media (image) to a product variant via GraphQL."""
        mutation = """
        mutation productVariantUpdate($input: ProductVariantInput!) {
          productVariantUpdate(input: $input) {
            productVariant {
              id
            }
            userErrors {
              field
              message
            }
          }
        }
        """
        variables = {
            "input": {
                "id": variant_id,
                "mediaId": media_id
            }
        }
        return await self.execute(mutation, variables)
