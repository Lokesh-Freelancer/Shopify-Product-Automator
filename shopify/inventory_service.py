"""
Shopify Automator Pro V1.0 - Inventory Unification Service
==========================================================
A centralized adapter to manage inventory updates via REST or GraphQL.
Handles location fetching, caching, and mode switching automatically.
"""

import time
from typing import List, Dict, Any
from utils.helpers import workflow_logger
from config.settings import config

class InventoryService:
    """
    Unified Inventory Handler.
    Abstracts the complexity of switching between REST and GraphQL.
    """
    
    def __init__(self, shopify_client):
        self.shopify = shopify_client
        self._location_id = None
        
    async def get_location_id(self) -> str:
        """Fetch and cache the primary store location ID."""
        if self._location_id:
            return self._location_id
            
        # The logic differs by mode, but we use the client's existing helpers
        mode = config.get("API_MODE", "REST")
        
        if mode == "GRAPHQL":
            res = await self.shopify.get_primary_location_id()
            self._location_id = res["data"] if res["success"] else None
        else:
            # REST-style location fetch (Fallback logic or manual env)
            # v1.0: We use the client helper which abstracts the fetch
            res = await self.shopify.get_primary_location_id()
            self._location_id = res["data"] if res["success"] else None
            
        if not self._location_id:
            workflow_logger.error("❌ [Inventory] Could not resolve any active Location ID. Inventory sync will fail.")
        
        return self._location_id

    async def set_bulk_inventory(self, inventory_data: List[Dict[str, Any]]):
        """
        Main entry point for inventory updates.
        Input: List of dicts with {'inventory_item_id': str, 'quantity': int}
        """
        if not inventory_data:
            return
            
        mode = config.get("API_MODE", "REST")
        location_id = await self.get_location_id()
        
        if not location_id:
            raise Exception("Cannot update inventory: No valid Location ID found.")
            
        if mode == "GRAPHQL":
            await self._update_via_graphql(inventory_data, location_id)
        else:
            await self._update_via_rest(inventory_data, location_id)
    async def _update_via_graphql(self, data: List[Dict], location_id: str):
        """GraphQL Bulk Mutation (High Speed) for ALL active locations."""
        # 1. Fetch ALL active locations first
        all_locs_res = await self.shopify.get_active_location_ids()
        all_locs = all_locs_res["data"] if all_locs_res["success"] else [location_id]
        
        query = """
        mutation inventorySetOnHandQuantities($input: InventorySetOnHandQuantitiesInput!) {
          inventorySetOnHandQuantities(input: $input) {
            userErrors { field message }
          }
        }
        """
        
        # Build entries for EVERY location for EVERY item
        inv_inputs = []
        for item in data:
            i_id = str(item['inventory_item_id'])
            gid = i_id if i_id.startswith("gid://") else f"gid://shopify/InventoryItem/{i_id}"
            
            for loc_gid in all_locs:
                inv_inputs.append({
                    "inventoryItemId": gid,
                    "locationId": loc_gid,
                    "quantity": int(item['quantity'])
                })
            
        # Execute in chunks to avoid GraphQL complexity limits (Max 250 entries per mutation)
        for i in range(0, len(inv_inputs), 100):
            chunk = inv_inputs[i:i+100]
            res_obj = await self.shopify.execute(query, {"input": {"reason": "correction", "setQuantities": chunk}})
            
            # Check for "Not Stocked" or other errors
            user_errors = res_obj["data"].get("inventorySetOnHandQuantities", {}).get("userErrors") if res_obj["success"] and res_obj["data"] else []
            
            if user_errors:
                items_to_activate = []
                not_stocked_locs = [] # Store pairs of (item, loc)
                
                for err in user_errors:
                    err_msg = err.get("message", "").lower()
                    if "not stocked" in err_msg:
                        try:
                            idx = int(err['field'][2])
                            failed_item = chunk[idx]
                            items_to_activate.append(failed_item["inventoryItemId"])
                            not_stocked_locs.append(failed_item["locationId"])
                        except: continue
                
                if items_to_activate:
                    workflow_logger.info(f"🛠️ [Inventory] Auto-Activating {len(set(items_to_activate))} items at missing locations...")
                    # Distinct activation calls
                    unique_pairs = set(zip(items_to_activate, not_stocked_locs))
                    for i_gid, l_gid in unique_pairs:
                        await self._activate_items([i_gid], [l_gid])
                    
                    # One final retry for the failed chunk
                    await self.shopify.execute(query, {"input": {"reason": "correction", "setQuantities": chunk}})

        workflow_logger.info(f"✅ [Inventory/GraphQL] Bulk set for {len(data)} items across {len(all_locs)} locations.")

    async def _activate_items(self, item_gids: List[str], location_gids: List[str]):
        """Activates multiple inventory items across multiple locations."""
        activate_query = """
        mutation inventoryActivate($inventoryItemId: ID!, $locationId: ID!) {
          inventoryActivate(inventoryItemId: $inventoryItemId, locationId: $locationId) {
            userErrors { field message }
          }
        }
        """
        for loc_gid in location_gids:
            for item_gid in item_gids:
                try:
                    await self.shopify.execute(activate_query, {"inventoryItemId": item_gid, "locationId": loc_gid})
                except Exception as e:
                    workflow_logger.error(f"❌ [Inventory] Failed to activate {item_gid} at {loc_gid}: {e}")

    async def _update_via_rest(self, data: List[Dict], location_id: str):
        """REST Individual Updates (Fallback)."""
        # REST Location ID must be numeric string
        loc_str = str(location_id)
        numeric_loc = loc_str.split("/")[-1] if "/" in loc_str else loc_str
        
        success_count = 0
        for item in data:
            inv_str = str(item['inventory_item_id'])
            i_id = inv_str.split("/")[-1] if "/" in inv_str else inv_str
            try:
                # Reuse the existing client wrapper for REST
                res = await self.shopify.set_inventory_level(i_id, numeric_loc, int(item['quantity']))
                if res["success"]:
                    success_count += 1
                else:
                    workflow_logger.error(f"❌ [Inventory/REST] Failed for item {i_id}: {res['error']}")
            except Exception as e:
                workflow_logger.error(f"❌ [Inventory/REST] Exception for item {i_id}: {e}")
                
        workflow_logger.info(f"✅ [Inventory/REST] Sequence complete. {success_count}/{len(data)} items updated.")
