"""
Shopify Automator Pro V1.0 - Synchronization Service
===================================================
Coordinates the interaction between the Scraper, Shopify Client, and Data Transformer.
"""

import os
import time
import asyncio
import pandas as pd
import json
from typing import (List, Dict, Any)
from config.settings import (
    DATA_DIR, config, SHOPIFY_RATE_LIMIT
)
from utils.helpers import workflow_logger, error_logger
from utils.metrics_logger import MetricsLogger
from shopify.shopify_client import ShopifyClient
from shopify.inventory_service import InventoryService
from scraper.yorkwall_scraper import YorkwallScraper
from shopify.utils import shopify_res
from utils.image_doctor import ImageDoctor
from shopify.graphql_client import ShopifyGraphQLClient

class SyncService:
    def __init__(self, task_id=None):
        # [v1.0] Uses Central Config Manager for latest dashboard settings
        config.reload()
        self.task_id = task_id
        self.shopify = ShopifyClient()
        self.inventory_service = InventoryService(self.shopify)
        self.default_inventory = config.get("DEFAULT_INVENTORY", 100)
        self.default_status = config.get("DEFAULT_STATUS", "Active")
        self.default_vendor = config.get("DEFAULT_VENDOR", "Global Supply Corp")
        self.default_type = config.get("DEFAULT_PRODUCT_TYPE", "Wallpaper")
        
        # [v1.0] SCRAPER INITIALIZATION (Fixes AttributeError: 'SyncService' object has no attribute 'scraper')
        self.scraper = YorkwallScraper()
        
        # v1.0: Load Master SKU Cache for robust mapping
        self.master_sku_cache = self.scraper.cache if hasattr(self.scraper, 'cache') else {}

    async def _ensure_metafield_definitions(self):
        """
        [v1.0] Automatically creates Metafield Definitions in Shopify Admin
        using GraphQL (REST doesn't support this).
        """
        # Initialize a temporary GraphQL client for this task
        gql_client = ShopifyGraphQLClient()
        keys = ["color_family", "installation", "match_type", "material", "removability", "repeat", "roll_coverage", "roll_length", "roll_width", "washability"]
        
        mutation = """
        mutation metafieldDefinitionCreate($definition: MetafieldDefinitionInput!) {
          metafieldDefinitionCreate(definition: $definition) {
            createdDefinition { id name key }
            userErrors { field message }
          }
        }
        """
        
        for key in keys:
            name = key.replace("_", " ").title()
            definition_input = {
                "name": name,
                "namespace": "custom",
                "key": key,
                "ownerType": "PRODUCT",
                "type": "single_line_text_field"
            }
            try:
                await gql_client.execute(mutation, {"definition": definition_input})
            except Exception as e:
                workflow_logger.debug(f"REST-Engine: Metafield definition check for {key} skipped: {e}")

    async def _prepare_product_payload(self, handle: str, group: pd.DataFrame, images_map: Dict[str, List[str]], existing_images: List = None):
        """Builds the Shopify REST API compatible product object."""
        first_row = group.iloc[0]
        
        # v1.0: Identify what is already in the Shopify Gallery
        found_gallery_skus = set()
        found_gallery_urls = set()
        images = []
        if existing_images:
            for g_id, g_src, g_alt in existing_images:
                images.append({"id": g_id})  # REST Protection: Force Shopify to keep this existing image
                if g_alt:
                    for part in str(g_alt).split(','):
                        found_gallery_skus.add(part.strip())
                g_base = str(g_src).split('?')[0].lower()
                found_gallery_urls.add(g_base)
        
        product_obj = {
            "title": str(first_row["Title"]) if str(first_row["Title"]).lower() != "nan" else None,
            "body_html": str(first_row["Body (HTML)"]) if str(first_row["Body (HTML)"]).lower() != "nan" else None,
            "vendor": str(first_row["Vendor"]) if str(first_row["Vendor"]).lower() != "nan" else getattr(self, 'default_vendor', 'Global Supply Corp'),
            "product_type": str(first_row["Type"]) if str(first_row["Type"]).lower() != "nan" else getattr(self, 'default_type', 'Wallpaper'),
            "status": getattr(self, 'default_status', 'Active').lower(),
            "handle": handle,
            "tags": [t.strip() for t in str(first_row["Tags"]).split(",") if t.strip() and t.strip() != "nan"],
            "options": [],
            "variants": []
        }
        
        # Prepare optional fields
        
        metafields = []

        # Build Options
        for i in range(1, 4):
            opt_name = str(first_row.get(f"Option{i} Name", ""))
            if opt_name and opt_name.lower() != "nan":
                product_obj["options"].append({"name": opt_name, "position": i})

        # v1.0: Build Variants & Images with Robust Shared Alt-Text
        # 1. Pre-map Image URLs to all SKUs that share them (for shared lifestyle scenes)
        # 1. Map URLs to all SKUs sharing them (Deduplication)
        # v1.0: Use combined mapping (Cache + New Scrapes)
        full_mapping = {**self.master_sku_cache, **images_map}
        
        url_to_skus = {}
        for _, v_row in group.iterrows():
            sku = str(v_row["Variant SKU"])
            if sku in full_mapping:
                for img_url in full_mapping[sku]:
                    if img_url not in url_to_skus:
                        url_to_skus[img_url] = set()
                    url_to_skus[img_url].add(sku)

        # 2. Build Image Payload with Aggregated Alt-Texts (v1.0 Delta Logic)
        seen_imgs = set()
        
        # Get set of leaf filenames already in Shopify for super-fast deduplication
        existing_filenames = set()
        for g_id, g_src, g_alt in existing_images:
            if g_src:
                # Extracts "0057055" from ".../0057055_terence.jpg?v=123"
                fname = str(g_src).split('?')[0].split('/')[-1].split('_')[0].lower()
                existing_filenames.add(fname)

        for _, v_row in group.iterrows():
            sku = str(v_row["Variant SKU"])
            if sku in full_mapping:
                for img_url in full_mapping[sku]:
                    if img_url not in seen_imgs:
                        # v1.0 Fix: Deduplicate by PHYSICAL FILE presence (using root filename)
                        # instead of merely checking if the SKU is represented.
                        u_name = str(img_url).split('/')[-1].split('_')[0].lower()
                        
                        if u_name in existing_filenames:
                            seen_imgs.add(img_url)
                            continue

                        # Join all SKUs sharing this image, truncate at 500 chars for Shopify limits
                        all_skus = ", ".join(sorted(list(url_to_skus[img_url])))
                        if len(all_skus) > 500:
                            all_skus = all_skus[:497] + "..."
                        
                        images.append({"src": img_url, "alt": all_skus})
                        seen_imgs.add(img_url)

            product_obj["variants"].append({
                "option1": str(v_row.get("Option1 Value", "Default Title")),
                "option2": str(v_row.get("Option2 Value")) if str(v_row.get("Option2 Value")).lower() != "nan" else None,
                "price": str(v_row["Variant Price"]),
                "sku": sku,
                "barcode": str(v_row["Variant Barcode"]),
                "inventory_management": "shopify",
                "inventory_quantity": getattr(self, 'default_inventory', 100),
                "fulfillment_service": "manual",
                "weight": int(v_row.get("Variant Grams", 0)),
                "weight_unit": "g"
            })

        # Metafields Mapping
        meta_keys = ["color_family", "installation", "match_type", "material", "removability", "repeat", "roll_coverage", "roll_length", "roll_width", "washability"]
        for key in meta_keys:
            # Map back to CSV columns
            col_search = f"product.metafields.custom.{key}"
            for col in first_row.index:
                if col_search in col:
                    val = str(first_row[col])
                    if val and val.lower() != "nan":
                        metafields.append({
                            "namespace": "custom",
                            "key": key,
                            "value": val,
                            "type": "single_line_text_field"
                        })
                    break

        # Only add images/metafields if they have content to avoid clearing existing data on Shopify
        if images:
            product_obj["images"] = images
        if metafields:
            product_obj["metafields"] = metafields

        return product_obj

    async def execute_sync(self, formatted_csv: str):
        """
        Main execution workflow:
        1. Fetch Store State -> 2. Identify Missing Images -> 3. Scrape -> 4. Sync to Shopify
        """
        milestones = []
        def add_milestone(msg, m_type="info"):
            milestones.append({
                "time": time.strftime('%H:%M:%S'),
                "message": msg,
                "type": m_type
            })

        start_time = time.time()
        metrics = MetricsLogger("REST Sync Session").start()
        add_milestone(f"🚀 [REST ENGINE] Sync initiated for Task #{self.task_id if self.task_id else 'NEW'}", "info")
        workflow_logger.info(f"🎬 [REST ENGINE] Workflow started. Mode: REST | Inv: {self.default_inventory} | Type: {self.default_type}")
        
        # [v1.0] Ensure Shopify Admin has the required Metafield Definitions (using silent GraphQL call)
        add_milestone("Checking Metafield Definitions in Shopify Admin...", "action")
        await self._ensure_metafield_definitions()
        
        # 1. Load Data
        file_size = os.path.getsize(formatted_csv)
        file_size_fmt = f"{file_size / (1024*1024):.1f} MB" if file_size > 1024*1024 else f"{file_size / 1024:.1f} KB"
        add_milestone(f"File uploaded: {os.path.basename(formatted_csv)} ({file_size_fmt})", "success")
        df = pd.read_csv(formatted_csv, encoding='latin-1')
        total_products = len(df.groupby("Handle"))
        
        # Dashboard Hook: Immediate feedback for Total Count (Removes 'Calculating...')
        workflow_logger.info(f"PROGRESS_UPDATE:0/{total_products}")
        add_milestone(f"Data loaded: {len(df)} rows, {total_products} unique products detected", "info")
        
        # 2. Smart Check: What needs scraping/uploading?
        add_milestone("Checking store state and local cache...", "action")
        workflow_logger.info("🔍 Analyzing variant-level delta for missing images...")
        existing_map = await self.shopify.get_products_map()
        
        # Load retry tracking (v1.0)
        retry_file = DATA_DIR / "cache" / "failed_skus.json"
        failed_tracker = {}
        if retry_file.exists():
            try:
                with open(retry_file, 'r') as f:
                    failed_tracker = json.load(f)
            except: pass

        skus_to_scrape = []
        products_needing_update = set()
        
        for handle, group in df.groupby("Handle"):
            info = existing_map.get(handle)
            csv_skus = [str(s) for s in group["Variant SKU"].dropna().unique() if str(s).strip() and str(s).lower() != "nan"]
            
            if not info:
                # New Product: Scrape all
                skus_to_scrape.extend(csv_skus)
                products_needing_update.add(handle)
                continue

            # Existing Product: Deep Check (v1.0)
            # 1. Build a set of SKUs already in the Shopify gallery (via Alt-text or URL matching)
            gallery_data = info.get("images", [])
            found_gallery_skus = set()
            for g_id, g_src, g_alt in gallery_data:
                # Check Alt-Text (Support shared Alts from v1.0)
                if g_alt:
                    for part in str(g_alt).split(','):
                        found_gallery_skus.add(part.strip())
                # Check URL fallback in Cache (if Alt is missing)
                g_base = str(g_src).split('?')[0].lower()
                for c_sku, c_urls in self.master_sku_cache.items():
                    if any(g_base in str(u).split('?')[0].lower() for u in c_urls):
                        found_gallery_skus.add(c_sku)

            # 2. Identify missing SKUs for this product
            missing_skus = [s for s in csv_skus if s not in found_gallery_skus]
            if missing_skus:
                products_needing_update.add(handle)
                # Check which missing ones need scraping vs which are in cache
                for s in missing_skus:
                    if s not in self.master_sku_cache:
                        # v1.0: 3-Retry Logic for Scraper
                        retry_count = failed_tracker.get(s, 0)
                        if retry_count < 3:
                            skus_to_scrape.append(s)
                        else:
                            workflow_logger.info(f"🚫 [DELTA] SKU {s} permanently failed (3 attempts). Skipping scrape.")

        # 3. Scraping Phase
        images_map = {}
        if skus_to_scrape:
            unique_list = list(set(skus_to_scrape))
            add_milestone(f"Scraping images for {len(unique_list)} SKUs...", "action")
            workflow_logger.info(f"🔎 {len(unique_list)} SKUs require image checks.")
            
            # v1.0 Live Progress Callback: Fixed scope error
            async def _report_scraping(current, total, sk=None):
                try:
                    from models import db, AutomationTask
                    if self.task_id:
                        # Use a dedicated session/query to avoid thread/scope issues
                        t = AutomationTask.query.get(self.task_id)
                        if t:
                            t.result_summary = f"Scraping: {current}/{total} {f'({sk})' if sk else ''}"
                            db.session.commit()
                            
                            # v1.0: Periodic Milestone Log for 50-SKU clusters
                            if current % 50 == 0:
                                workflow_logger.info(f"⏳ Images scraping in progress... ({current}/{total})")
                except Exception as e:
                    scraper_logger.error(f"Error updating scraping progress for task {self.task_id}: {e}")

            images_map = await self.scraper.run(unique_list, progress_callback=_report_scraping)
            add_milestone(f"Scraping complete: {sum(len(v) for v in images_map.values())} images found.", "success")
            
            # v1.0: Update master cache and retry tracker
            for s in unique_list:
                if s in images_map and images_map[s]:
                    # Success: Update cache, clear from tracker
                    self.master_sku_cache[s] = images_map[s]
                    if s in failed_tracker: del failed_tracker[s]
                else:
                    # Fail: Increment retry count
                    failed_tracker[s] = failed_tracker.get(s, 0) + 1
                    if failed_tracker[s] >= 3:
                        # 3 strikes: Mark permanently as empty in master cache
                        self.master_sku_cache[s] = []
                        workflow_logger.info(f"🚫 [RETRY] SKU {s} reached max retries (3). Marked as EMPTY.")
            
            # Persist state
            with open(str(DATA_DIR / "cache" / "sku_images.json"), 'w') as f:
                json.dump(self.master_sku_cache, f, indent=2)
            with open(str(retry_file), 'w') as f:
                json.dump(failed_tracker, f, indent=2)
        else:
            add_milestone("All SKUs identified. Skipping scraping.", "info")
            workflow_logger.info("⏩ All SKUs are either in cache or gallery. Skipping scraping.")

        # 4. Preparation Phase (v1.0: Hybrid Sync - Always Metadata, Delta Images)
        products_to_sync = []
        for handle, group in df.groupby("Handle"):
            info = existing_map.get(handle, {})
            payload = await self._prepare_product_payload(handle, group, images_map, existing_images=info.get("images", []))
            # Store payload, existing_id, and the original CSV rows (for accurate failure export)
            products_to_sync.append((payload, info.get("id"), group.to_dict('records')))

        # 5. Parallel API Sync Phase
        total_count = len(products_to_sync)
        add_milestone(f"ACTION: Hybrid Syncing {total_count} products (Metadata + Delta Images)...", "action")
        workflow_logger.info(f"📤 Hybrid Sync started for {total_count} products...")
        
        semaphore = asyncio.Semaphore(SHOPIFY_RATE_LIMIT)
        sync_results = []
        
        # Track progress for the dashboard
        processed_count = 0

        # 2.A: Inventory Sync Readiness (Handled by Unified Service)
        add_milestone("📡 Inventory service ready for sync...", "info")

        async def _limited_upsert(p_data, e_id, idx):
            nonlocal processed_count
            async with semaphore:
                res = await self.shopify.upsert_product(p_data, e_id)
                success = res["success"]
                result = res["data"] if success else res["error"]
                
                # --- NEW (V1.0): Centralized Inventory Update via Unified Service ---
                if success:
                    variants = result.get("variants", [])
                    inventory_payload = [
                        {"inventory_item_id": v["inventory_item_id"], "quantity": self.default_inventory}
                        for v in variants if v.get("inventory_item_id")
                    ]
                    if inventory_payload:
                        try:
                            await self.inventory_service.set_bulk_inventory(inventory_payload)
                        except Exception as ie:
                            workflow_logger.error(f"⚠️ [REST] Inventory update failed for {result.get('handle')}: {ie}")
                
                processed_count += 1
                # Dashboard hook: PROGRESS_UPDATE:current/total
                workflow_logger.info(f"PROGRESS_UPDATE:{processed_count}/{total_count}")
                
                # v1.0: Periodic Milestone Log for 50-Product clusters
                if processed_count % 50 == 0:
                    workflow_logger.info(f"🔄 Shopify sync in progress... ({processed_count}/{total_count})")
                return shopify_res(success, data=result)

        # Initial zero state broadcast
        if total_count > 0:
            workflow_logger.info(f"PROGRESS_UPDATE:0/{total_count}")
            
        tasks = [_limited_upsert(p, eid, i) for i, (p, eid, rows) in enumerate(products_to_sync)]
        results = await asyncio.gather(*tasks)
        
        success_count = sum(1 for res in results if res["success"])
        workflow_logger.info(f"📊 Sync Complete: {success_count}/{len(results)} successful.")
        
        # 🎨 NEW: Step 4 - Variant Image Mapping (Post-Sync)
        # 🤝 v1.0: Run if we have any newly scraped OR cached image data
        if images_map or self.master_sku_cache:
            total_variants_linked = 0
            total_variants_skipped = 0
            add_milestone("🎨 Linking SKU images to variants...", "action")
            # v1.0: Wrapped in safety loop so one bad product doesn't stall the 85-product queue
            for (payload, existing_id, original_rows), res in zip(products_to_sync, results):
                success = res["success"]
                result = res["data"]
                if success and result:
                    try:
                        p_id = result.get("id")
                        handle = payload.get("handle")
                        variants = result.get("variants", [])
                        # Perform image upload and variant linking
                        linked, skipped = await self._upload_images_and_link_variants_rest(p_id, images_map, handle, variants)
                        total_variants_linked += linked
                        total_variants_skipped += skipped
                    except Exception as e:
                        workflow_logger.warning(f"⚠️ [REST] Skipping variant mapping for {handle} due to error: {e}")
                        error_logger.error(f"Mapping Failure for {handle}: {e}")
            
            if total_variants_skipped > 0:
                workflow_logger.info(f"✅ Total Variants Skipped: {total_variants_skipped} (Already linked to images).")
                add_milestone(f"Skipped {total_variants_skipped} variants (Already linked).", "info")
            add_milestone(f"✅ Linking complete: {total_variants_linked} variants updated.", "success")

        # Calculate granular stats for the dashboard details
        task_stats = {
            "total_products": len(df.groupby("Handle")),
            "new_creations": 0,
            "updates": 0,
            "failures": 0,
            "success_skus": [],
            "failed_items": [], # Itemized failures
            "processed_skus": len(df["Variant SKU"].dropna().unique()),
            "total_images_scraped": sum(len(v) for v in images_map.values()),
            "file_size": file_size_fmt,
            "region": f"Local Worker ({time.tzname[time.daylight]})",
            "milestones": milestones,
            "duration": "0s"
        }

        for (payload, existing_id, original_rows), res in zip(products_to_sync, results):
            success = res["success"]
            result = res["data"] if success else res["error"]
            
            if success:
                if existing_id: task_stats["updates"] += 1
                else: task_stats["new_creations"] += 1
                for row_data in original_rows:
                    sku = str(row_data.get('Variant SKU'))
                    if sku and sku.lower() != 'nan':
                        task_stats["success_skus"].append(sku)
            else:
                task_stats["failures"] += 1 # Track by unique handles (Products)
                # Grouped Failure for the detail view
                task_stats["failed_items"].append({
                    "handle": payload.get('handle', 'N/A'),
                    "sku": str(original_rows[0].get('Variant SKU', 'N/A')), # Representative SKU
                    "name": payload.get('title', 'Unknown'),
                    "count": len(original_rows),
                    "error": result if isinstance(result, str) else "API Error",
                    "time": time.strftime('%H:%M:%S'),
                    "original_row": original_rows[0] if original_rows else {}
                })
        
        duration_seconds = time.time() - start_time
        hours = int(duration_seconds // 3600)
        minutes = int((duration_seconds % 3600) // 60)
        seconds = int(duration_seconds % 60)

        if hours > 0:
            task_stats["duration"] = f"{hours}h {minutes}m {seconds}s"
        elif minutes > 0:
            task_stats["duration"] = f"{minutes}m {seconds}s"
        else:
            task_stats["duration"] = f"{seconds}s"
        
        if task_stats["failures"] > 0:
            add_milestone(f"Sync complete with {task_stats['failures']} failures.", "error")
        else:
            add_milestone("Sync completed successfully without any errors.", "success")
        
        workflow_logger.info(f"🏁 Sync process finished. {success_count} products updated.")
        metrics.stop().log_diagnostic(item_count=total_count)
        
        return task_stats
        
    async def _upload_images_and_link_variants_rest(self, product_id: int, images_map: Dict[str, List[str]], handle: str, variants_list: List[Dict]):
        """
        Step 4 (REST): Master Image Processor (DEDUPLICATED & JSON-BASED).
        Uses sku_images.json as the Source of Truth to link variants regardless of filenames.
        """
        # A. FETCH EXISTING IMAGES (Gallery State)
        product_res = await self.shopify._request("GET", f"products/{product_id}.json?fields=images")
        if not product_res["success"] or "product" not in product_res["data"]:
            workflow_logger.error(f"❌ [REST] Could not fetch gallery for {handle}.")
            return 0, 0
            
        existing_images = product_res["data"]["product"].get("images", [])
        
        # Build registry of existing URLs and SKUs on Shopify
        existing_url_registry = {str(img.get("src", "")).split('?')[0].lower(): img["id"] for img in existing_images}
        
        # v1.0: Correctly split comma-separated Alt-Text so we don't accidentally re-upload shared images!
        existing_sku_registry = {}
        for img in existing_images:
            s_alt = str(img.get("alt", "")).strip().lower()
            if s_alt and s_alt != "nan":
                for part in s_alt.split(','):
                    clean_sku = part.strip()
                    if clean_sku:
                        existing_sku_registry[clean_sku] = img["id"]

        # B. PREPARE UPLOADS (Deduplicated against local Master Cache and Current Gallery)
        new_image_payloads = []
        # Merge currently scraped images with Master Cache for full context
        full_mapping = {**self.master_sku_cache, **images_map}
        
        needed_skus = set(str(v.get("sku", "")).strip() for v in variants_list if v.get("sku"))
        
        # NEW v1.0 LOGIC: Group SKUs by their shared image URL BEFORE uploading
        # This prevents Shopify deduplicating identical URLs shared by multiple SKUs.
        url_to_skus_for_upload = {}
        for sku in needed_skus:
            s_lower = sku.lower()
            urls = full_mapping.get(sku, [])
            if not urls: continue
            
            primary_url = urls[0]
            
            # Check if this SKU image is already in the gallery (via URL or Alt-Text)
            already_uploaded = False
            for url in urls:
                u_base = url.split('?')[0].lower()
                if u_base in existing_url_registry or s_lower in existing_sku_registry:
                    already_uploaded = True
                    break
            
            if not already_uploaded:
                if primary_url not in url_to_skus_for_upload:
                    url_to_skus_for_upload[primary_url] = set()
                url_to_skus_for_upload[primary_url].add(sku)
                
        # Build payload with combined Alt-Text
        for url_src, skus_set in url_to_skus_for_upload.items():
            all_skus = ", ".join(sorted(list(skus_set)))
            if len(all_skus) > 500:
                all_skus = all_skus[:497] + "..."
            new_image_payloads.append({"src": url_src, "alt": all_skus})

        # C. UPDATE GALLERY (Merge & Append)
        if new_image_payloads:
            combined_payload = [{"id": img["id"]} for img in existing_images]
            combined_payload.extend(new_image_payloads)
            
            res = await self.shopify.upsert_product({"images": combined_payload, "handle": handle}, product_id)
            if not res["success"] or "images" not in res["data"]:
                workflow_logger.warning(f"⚠️ [REST] Could not update gallery for {handle}.")
                return 0, 0
            final_gallery = res["data"]["images"]
        else:
            final_gallery = existing_images

        # D. MASTER LINKING: Match Variant SKU -> Image ID via Master Cache & URL Comparison (First-Image-Wins)
        sku_to_img_id = {}
        
        # v1.0: Build registries by preserving ONLY the first occurrence (usually the main image)
        final_url_registry = {}
        final_sku_registry = {}
        
        for img in final_gallery:
            img_id = img["id"]
            u_base = str(img.get("src", "")).split('?')[0].lower()
            s_alt = str(img.get("alt", "")).strip().lower()
            
            # Keep only the FIRST image seen for each URL/SKU
            if u_base and u_base not in final_url_registry:
                final_url_registry[u_base] = img_id
            
            # v1.0: Split Alt-Text by commas for shared images (Robust Mapping)
            if s_alt and s_alt != "nan":
                for part in s_alt.split(','):
                    clean_sku = part.strip()
                    if clean_sku and clean_sku not in final_sku_registry:
                        final_sku_registry[clean_sku] = img_id

        for sku in needed_skus:
            s_lower = sku.lower()
            # Priority 1: Exact SKU Alt-Text match (First one in gallery)
            if s_lower in final_sku_registry:
                sku_to_img_id[sku] = final_sku_registry[s_lower]
                continue
            
            # Priority 2: Yorkwall URL match (From Master Cache)
            urls = full_mapping.get(sku, [])
            for url in urls:
                u_base = url.split('?')[0].lower()
                if u_base in final_url_registry:
                    sku_to_img_id[sku] = final_url_registry[u_base]
                    break

        # NEW E: MISSING MATCH SCANNER (Auto-Healing Format Drops)
        missing_skus = [sku for sku in needed_skus if sku not in sku_to_img_id]
        if missing_skus:
            workflow_logger.info(f"🔎 [IMAGE DOCTOR] Detected {len(missing_skus)} dropped/rejected images for '{handle}'. Initiating healing...")
            for missing_sku in missing_skus:
                urls = full_mapping.get(missing_sku, [])
                if not urls: continue
                
                # Image Doctor: Loop through ALL URLs for the dropped SKU
                for url in urls:
                    b64_str = await ImageDoctor.heal_image_to_base64(url)
                    if b64_str:
                        workflow_logger.info(f"💉 [IMAGE DOCTOR] Successfully re-encoded image for {missing_sku}. Injecting Base64 to Shopify...")
                        res = await self.shopify.upload_image_base64(product_id, b64_str, alt_text=missing_sku)
                        if res.get("success") and "image" in res.get("data", {}):
                            new_img_id = res["data"]["image"]["id"]
                            # Only bind the FIRST successfully healed image to the variant
                            if missing_sku not in sku_to_img_id:
                                sku_to_img_id[missing_sku] = new_img_id
                            workflow_logger.info(f"✅ [IMAGE DOCTOR] Injected image saved with ID: {new_img_id}")
                        else:
                            workflow_logger.error(f"❌ [IMAGE DOCTOR] Shopify rejected Base64 for {missing_sku}.")
                    else:
                        workflow_logger.warning(f"⚠️ [IMAGE DOCTOR] Could not decode/heal {url}")

        # F. Apply Links to Variants (v1.0: Smart Skip Logic)
        linked_count = 0
        skipped_count = 0
        for variant in variants_list:
            v_id = variant.get("id")
            current_img_id = variant.get("image_id")
            
            # Optimization: Skip if image is already linked correctly
            if current_img_id:
                skipped_count += 1
                continue
                
            sku = str(variant.get("sku", "")).strip()
            if sku in sku_to_img_id:
                img_id = sku_to_img_id[sku]
                if v_id and img_id:
                    res = await self.shopify.update_variant_image(v_id, img_id)
                    if res["success"]:
                        linked_count += 1
                    else:
                        workflow_logger.warning(f"⚠️ [REST] Failed to link image {img_id} to variant {v_id}: {res.get('error')}")
            
        workflow_logger.info(f"🎨 [REST] Master Mapping complete for {handle}. Linked: {linked_count}, Skipped: {skipped_count}.")
        
        return linked_count, skipped_count
