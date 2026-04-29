"""
Shopify Automator Pro V1.0 - GraphQL Synchronization Service
===================================================================
Coordinates the interaction between the Scraper, GraphQL Client, and Data Transformer.
Specifically designed to bypass the 100+ variant limit using Chunked Mutations.
"""

import os
import json
import asyncio
import time
import pandas as pd
from datetime import datetime
from config.settings import SHOPIFY_RATE_LIMIT, DATA_DIR, config
from utils.helpers import workflow_logger, error_logger, safe_str, handleize
from utils.metrics_logger import MetricsLogger

# Import for progress tracking
from models import db, AutomationTask
from flask import current_app
from shopify.graphql_client import ShopifyGraphQLClient
from shopify.shopify_client import ShopifyClient
from shopify.inventory_service import InventoryService
from scraper.yorkwall_scraper import YorkwallScraper
from shopify.utils import shopify_res
from utils.image_doctor import ImageDoctor
class GraphQLSyncService:
    def __init__(self, task_id=None):
        # [v1.0] Uses Central Config Manager for latest dashboard settings
        config.reload()
        self.shopify = ShopifyGraphQLClient()
        self.inventory_service = InventoryService(self.shopify)
        self.inventory_limit = config.get("DEFAULT_INVENTORY", 100)
        self.default_status = config.get("DEFAULT_STATUS", "Active")
        self.default_vendor = config.get("DEFAULT_VENDOR", "Global Supply Corp")
        self.default_type = config.get("DEFAULT_PRODUCT_TYPE", "Wallpaper")
        self.task_id = task_id
        
        # [v1.0] SCRAPER & CACHE INITIALIZATION (Standardized with REST Engine)
        self.scraper = YorkwallScraper()
        self.master_sku_cache = self.scraper.cache if hasattr(self.scraper, 'cache') else {}

    async def _ensure_metafield_definitions(self):
        """
        [v1.0] Automatically creates Metafield Definitions in Shopify Admin
        to ensure metafields are visible in the product dashboard.
        """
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
                # We fire and ignore errors because if it already exists, Shopify will return a userError
                # This ensures the Admin Panel has the 'Custom Data' slots ready.
                await self.shopify.execute(mutation, {"definition": definition_input})
            except Exception as e:
                workflow_logger.debug(f"Metafield definition check for {key} skipped: {e}")

    async def _fetch_existing_variants(self, product_gid: str):
        query = """
        query getVariants($id: ID!) {
          product(id: $id) {
            variants(first: 250) {
              edges {
                node { 
                  id 
                  legacyResourceId
                  sku 
                  title 
                  inventoryItem { id } 
                  image { id } 
                }
              }
            }
          }
        }
        """
        res_obj = await self.shopify.execute(query, {"id": product_gid})
        res = res_obj["data"] if res_obj["success"] else None
        
        variant_map = {}
        if res and res.get("product"):
            v_edges = res["product"]["variants"]["edges"]
            for node in v_edges:
                v = node["node"]
                v_data = {
                    "v_id": v["id"],
                    "v_legacy_id": v.get("legacyResourceId"),
                    "i_id": v.get("inventoryItem", {}).get("id"),
                    "m_id": v.get("image", {}).get("id") if v.get("image") else None
                }
                sku = str(v.get("sku", "")).strip()
                if sku and sku != "nan":
                    variant_map[sku] = v_data
                
                title = str(v.get("title", "")).strip()
                if title:
                    variant_map[f"TITLE::{title}"] = v_data
        return variant_map

    async def _upsert_product_graphql(self, payload: dict, existing_id: str):
        """
        Executes the GraphQL 3-step sequence to bypass constraints:
        1. Base Product Creation/Update
        2. Media Attachment (Public URLs)
        3. Chunked Bulk Variant Mutations (100 at a time)
        """
        product_gid = existing_id
        handle = payload.get("handle")
        existing_variant_map = {}
        
        # v1.0: Resolve location ID locally via Unified Service
        location_id = await self.inventory_service.get_location_id()
        
        # --- 1. PRODUCT CREATION / UPDATE ---
        if not product_gid:
            create_query = """
            mutation productCreate($input: ProductInput!) {
              productCreate(input: $input) {
                product { id }
                userErrors { field message }
              }
            }
            """
            options_names = [opt["name"] for opt in payload.get("options", [])]
            if not options_names: options_names = ["Title"]

            product_input = {
                "title": payload["title"],
                "descriptionHtml": payload["body_html"],
                "vendor": payload["vendor"],
                "productType": payload["product_type"],
                "handle": payload["handle"],
                "status": payload["status"].upper(),
                "tags": [t.strip() for t in payload.get("tags", []) if t.strip()],
            }
            
            opts_inp = []
            v0 = payload["variants"][0] if payload.get("variants") else {}
            for pos, name in enumerate(options_names, 1):
                val = v0.get(f"option{pos}", "Default Title")
                opts_inp.append({"name": name, "values": [{"name": str(val)}]})
            if opts_inp:
                product_input["productOptions"] = opts_inp

            if payload.get("metafields"):
                product_input["metafields"] = [
                    {
                        "namespace": mf.get("namespace", "custom"),
                        "key": mf.get("key"),
                        "value": str(mf.get("value")),
                        "type": str(mf.get("type", "single_line_text_field"))
                    } for mf in payload["metafields"]
                ]

            res_obj = await self.shopify.execute(create_query, {"input": product_input})
            res = res_obj["data"] if res_obj["success"] else None

            if not res_obj["success"] or not res or res.get("productCreate", {}).get("product") is None:
                err_msg = res.get('productCreate', {}).get('userErrors') if res else res_obj.get("error", "GraphQL Fail")
                return shopify_res(False, error=f"ProductCreate Errors: {err_msg}")
                
            product_gid = res["productCreate"]["product"]["id"]
            
            # --- NEW: Refresh variant map after creation ---
            # When a product is created, it automatically gets a 'Default' variant.
            # We must fetch its ID to avoid the 'Variant already exists' error in Step 3.
            existing_variant_map = await self._fetch_existing_variants(product_gid)
        else:
            if not str(product_gid).startswith("gid://"):
                product_gid = f"gid://shopify/Product/{product_gid}"
                
            update_query = """
            mutation productUpdate($input: ProductInput!) {
              productUpdate(input: $input) {
                product { id }
                userErrors { field message }
              }
            }
            """
            update_input = {
                "id": product_gid,
                "status": payload["status"].upper(),
                "tags": [t.strip() for t in payload.get("tags", []) if t.strip()]
            }
            if payload.get("title") and str(payload["title"]).lower() != "nan":
                update_input["title"] = payload["title"]
            if payload.get("body_html") and str(payload["body_html"]).lower() != "nan":
                update_input["descriptionHtml"] = payload["body_html"]
            if payload.get("vendor") and str(payload["vendor"]).lower() != "nan":
                update_input["vendor"] = payload["vendor"]
            if payload.get("product_type") and str(payload["product_type"]).lower() != "nan":
                update_input["productType"] = payload["product_type"]
            
            if payload.get("metafields"):
                update_input["metafields"] = [
                    {
                        "namespace": mf.get("namespace", "custom"),
                        "key": mf.get("key"),
                        "value": str(mf.get("value")),
                        "type": mf.get("type", "single_line_text_field")
                    } for mf in payload["metafields"]
                ]

            res_obj = await self.shopify.execute(update_query, {"input": update_input})
            res = res_obj["data"] if res_obj["success"] else None

            if not res_obj["success"] or not res or res.get("productUpdate", {}).get("userErrors"):
                err_msg = res.get('productUpdate', {}).get('userErrors') if res else res_obj.get("error", "GraphQL Fail")
                return shopify_res(False, error=f"ProductUpdate Errors: {err_msg}")

        # --- 2. MEDIA PROCESSING (v1.0: Unified Mapping) ---
        url_to_media_id = {}
        
        # Step A: Upload New Media (If any) - v1.0 Delta Check
        if payload.get("images"):
            # Build a set of existing SKUs and URLs for this product to avoid duplicates
            existing_info = payload.get("_existing_info", {})
            found_gallery_skus = set()
            found_gallery_urls = set()
            for g_id, g_src, g_alt in existing_info.get("images", []):
                if g_alt:
                    for part in str(g_alt).split(','): found_gallery_skus.add(part.strip())
                found_gallery_urls.add(str(g_src).split('?')[0].lower())

            media_query = """
            mutation productCreateMedia($productId: ID!, $media: [CreateMediaInput!]!) {
              productCreateMedia(productId: $productId, media: $media) {
                media { id ... on MediaImage { image { url } } }
                userErrors { field message }
              }
            }
            """
            media_inputs = []
            for img in payload["images"]:
                # [v1.0] REST Protection fix: Skip existing images (only have ID)
                if "src" not in img:
                    continue
                
                u_alt_parts = [p.strip() for p in str(img.get("alt", "")).split(',') if p.strip()]
                
                # Check against passed Alt-text SKU map directly to prevent duplicates
                if not any(s in found_gallery_skus for s in u_alt_parts):
                    media_inputs.append({
                        "mediaContentType": "IMAGE", 
                        "originalSource": img["src"],
                        "alt": img.get("alt", "")
                    })

            for i in range(0, len(media_inputs), 20):
                await self.shopify.execute(media_query, {"productId": product_gid, "media": media_inputs[i:i+20]})
        
        # Step B: Fetch Full Gallery for robust matching
        # Even if nothing was uploaded, we need the IDs of existing images to link them
        gallery_query = """
        query getMedia($id: ID!) {
          product(id: $id) {
            media(first: 250) {
              edges {
                node {
                  id
                  alt
                  status
                  ... on MediaImage { image { url id } }
                }
              }
            }
          }
        }
        """
        gallery_res_obj = await self.shopify.execute(gallery_query, {"id": product_gid})
        gallery_res = gallery_res_obj["data"] if gallery_res_obj["success"] else None

        final_gallery_nodes = []
        if gallery_res and gallery_res.get("product"):
            final_gallery_nodes = [e["node"] for e in gallery_res["product"]["media"]["edges"]]
        
        # v1.0: Build registries by preserving ONLY the first occurrence (usually the main image)
        final_url_registry = {}
        final_sku_registry = {}
        
        failed_media_ids = []
        for node in final_gallery_nodes:
            m_id = node["id"]
            m_status = node.get("status", "READY")
            
            # v1.0: Smart Failure Detection (Red Box cleanup)
            if m_status == "FAILED":
                failed_media_ids.append(m_id)
                continue

            m_alt = str(node.get("alt", "")).strip().lower()
            m_url = ""
            if "image" in node and node["image"]:
                m_url = str(node["image"]["url"]).split('?')[0].lower()
            
            if m_url and m_url not in final_url_registry:
                final_url_registry[m_url] = m_id
            
            # v1.0: Split Alt-Text by commas for shared images (Robust Mapping)
            if m_alt and m_alt != "nan":
                for part in m_alt.split(','):
                    clean_sku = part.strip()
                    if clean_sku and clean_sku not in final_sku_registry:
                        final_sku_registry[clean_sku] = m_id

        # v1.0: Physically remove broken red-box nodes from Shopify to trigger healing
        if failed_media_ids:
            p_handle = payload.get('handle', 'unknown')
            workflow_logger.info(f"🗑️ [GRAPHQL] Cleanup: Removing {len(failed_media_ids)} broken media nodes for {p_handle}...")
            delete_mutation = """
            mutation productDeleteMedia($productId: ID!, $mediaIds: [ID!]!) {
              productDeleteMedia(productId: $productId, mediaIds: $mediaIds) {
                deletedMediaIds
                userErrors { field message }
              }
            }
            """
            await self.shopify.execute(delete_mutation, {"productId": product_gid, "mediaIds": failed_media_ids})
        
        # Merge local images_map with master cache for full context
        images_map = payload.get("_scraped_images_map", {})
        full_context_map = {**self.master_sku_cache, **images_map}
        
        # [v1.0] PRE-FETCH/REFRESH variant IDs for reliable offline atomic linking
        if existing_id and not existing_variant_map:
            existing_variant_map = await self._fetch_existing_variants(product_gid)
            
        sku_to_gid_map = {}
        if existing_variant_map:
            for s, v_d in existing_variant_map.items():
                if "v_id" in v_d: sku_to_gid_map[s] = v_d["v_id"]

        sku_to_media_id = {}
        needed_skus = set(str(v.get("sku", "")).strip() for v in payload.get("variants", []) if v.get("sku"))
        
        for sku in needed_skus:
            s_lower = sku.lower()
            if s_lower in final_sku_registry:
                sku_to_media_id[sku] = final_sku_registry[s_lower]
                continue
            
            # Yorkwall URL Match
            urls = full_context_map.get(sku, [])
            for url in urls:
                u_base = url.split('?')[0].lower()
                if u_base in final_url_registry:
                    sku_to_media_id[sku] = final_url_registry[u_base]
                    workflow_logger.debug(f"🔗 [GRAPHQL] URL Match found for {sku}: {u_base}")
                    break
                else:
                    workflow_logger.debug(f"ℹ️ [GRAPHQL] URL {u_base} for {sku} not in gallery registry. Skipping match.")

        # --- 3. CHUNKED BULK VARIANTS ---
        variants = payload.get("variants", [])
        if variants:
            options_map = {opt["position"]: opt["name"] for opt in payload.get("options", [])}
            if not options_map: options_map = {1: "Title"}
            
            variants_to_create = []
            variants_to_update = []
            inventory_ids_to_force_set = []

            for v in variants:
                option_values = []
                for pos in range(1, 4):
                    opt_val = v.get(f"option{pos}")
                    opt_name = options_map.get(pos)
                    if opt_val and opt_name:
                        option_values.append({"optionName": opt_name, "name": str(opt_val)})
                if not option_values: option_values.append({"optionName": "Title", "name": "Default Title"})
                
                barcode = v.get("barcode")
                sku = str(v.get("sku", ""))
                
                v_inp = {
                    "price": str(v.get("price")),
                    "inventoryItem": {
                        "tracked": True,
                        "sku": sku
                    }
                }
                
                # --- NEW (V1.0): Assign Variant Media ID ---
                if sku in sku_to_media_id:
                    v_inp["mediaId"] = sku_to_media_id[sku]
                
                # [v1.0 Fix] Removed primary-only inventoryQuantities here.
                # All variants (new and existing) are now handled by the Unified Service 
                # at the end of the upsert to ensure ALL locations are synced.
                
                if barcode and str(barcode).lower() != "nan":
                    v_inp["barcode"] = str(barcode)
                
                weight = v.get("weight")
                if weight:
                    v_inp["inventoryItem"]["measurement"] = {"weight": {"value": float(weight), "unit": "GRAMS"}}

                # Match logic: Try SKU first, then Option Title (Case-Insensitive for robustness)
                values_only = [str(o["name"]).strip() for o in option_values]
                fallback_title = " / ".join(values_only) if values_only else "Default Title"
                
                # Create a lowercase map for case-insensitive matching
                lower_variant_map = {k.lower(): v for k, v in existing_variant_map.items()}
                
                matched_data = None
                if sku and sku in existing_variant_map:
                    matched_data = existing_variant_map[sku]
                elif sku and str(sku).lower() in lower_variant_map:
                    matched_data = lower_variant_map[str(sku).lower()]
                elif f"TITLE::{fallback_title}".lower() in lower_variant_map:
                    matched_data = lower_variant_map[f"TITLE::{fallback_title}".lower()]

                if matched_data:
                    v_inp["id"] = matched_data["v_id"]
                    
                    target_media_id = sku_to_media_id.get(sku)
                    current_media_id = matched_data.get("m_id")
                    
                    # Ensure we don't unnecessarily pass unchanged mediaId
                    if target_media_id and target_media_id == current_media_id:
                        if "mediaId" in v_inp:
                            del v_inp["mediaId"]
                    
                    # ALWAYS append to perform SKU, Price, and Tracking updates regardless of media match
                    variants_to_update.append(v_inp)
                    
                    # Store Inventory Item ID to force-set stock later via Unified Service
                    if matched_data.get("i_id"):
                        inventory_ids_to_force_set.append(matched_data["i_id"])
                else:
                    v_inp["optionValues"] = option_values
                    variants_to_create.append(v_inp)

            # Fire Creates
            if variants_to_create:
                create_v_query = """
                mutation productVariantsBulkCreate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
                  productVariantsBulkCreate(productId: $productId, variants: $variants) {
                    productVariants { id sku inventoryItem { id } }
                    userErrors { field message }
                  }
                }
                """
                for i in range(0, len(variants_to_create), 50):
                    res_obj = await self.shopify.execute(create_v_query, {"productId": product_gid, "variants": variants_to_create[i:i+50]})
                    res = res_obj["data"] if res_obj["success"] else None
                    
                    if res and res.get("productVariantsBulkCreate"):
                        for nv in res["productVariantsBulkCreate"].get("productVariants", []):
                            if nv.get("sku"): sku_to_gid_map[str(nv["sku"])] = nv["id"]
                            
                            # v1.0 Fix: Collect new inventory IDs for ALL-location activation
                            inv_item_id = nv.get("inventoryItem", {}).get("id")
                            if inv_item_id: inventory_ids_to_force_set.append(inv_item_id)

            # Fire Updates
            if variants_to_update:
                update_v_query = """
                mutation productVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
                  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
                    userErrors { field message }
                  }
                }
                """
            # Step 11: Bulk Update Variants (v1.0: Clean Logging & Chunking)
            if variants_to_update:
                skipped_count = len(variants) - len(variants_to_update)
                workflow_logger.info(f"📤 [GraphQL] Syncing images for {len(variants_to_update)} variants for {handle} (Skipped {skipped_count} already linked).")
                for i in range(0, len(variants_to_update), 50):
                    res_obj = await self.shopify.execute(update_v_query, {"productId": product_gid, "variants": variants_to_update[i:i+50]})
                    res = res_obj["data"] if res_obj["success"] else None

                    if not res_obj["success"] or not res or res.get("productVariantsBulkUpdate", {}).get("userErrors"):
                        err_msg = res['productVariantsBulkUpdate']['userErrors'] if res else res_obj.get("error", "Bulk Update Fail")
                        return shopify_res(False, error=f"Variant Update Error: {err_msg}")

            # --- NEW STEP (V1.0): Force-Set Inventory via Unified Service ---
            if inventory_ids_to_force_set:
                inventory_payload = [
                    {"inventory_item_id": i_id, "quantity": int(self.inventory_limit)}
                    for i_id in inventory_ids_to_force_set
                ]
                if inventory_payload:
                    try:
                        await self.inventory_service.set_bulk_inventory(inventory_payload)
                        workflow_logger.info(f"✅ [GRAPHQL] Inventory synced via Unified Service.")
                    except Exception as ie:
                        workflow_logger.error(f"❌ [GRAPHQL] Inventory update failure: {ie}")

        # --- 4. GRAPHQL DOCTOR (v1.0: Primary Link Preservation) ---
        # Move Doctor to the end so all variants have IDs in memory
        missing_skus = [sku for sku in needed_skus if sku not in sku_to_media_id]
        if missing_skus:
            p_title = payload.get('title', 'Unknown Product')
            p_handle = payload.get('handle', 'Unknown Handle')
            workflow_logger.info(f"🔎 [GRAPHQL DOCTOR] ({p_handle} | {p_title}) Detected {len(missing_skus)} rejected images. Initiating REST-fallback healing...")
            
            rest_client = ShopifyClient()
            for missing_sku in missing_skus:
                urls = full_context_map.get(missing_sku, [])
                if not urls: continue
                
                # v1.0: Only link the FIRST successful heal to the variant
                variant_already_linked = False
                
                for url in urls:
                    b64_str = await ImageDoctor.heal_image_to_base64(url)
                    if b64_str:
                        workflow_logger.info(f"💉 [GRAPHQL DOCTOR] Injecting healed Base64 for {missing_sku} via REST...")
                        p_id = str(product_gid).split('/')[-1]
                        res = await rest_client.upload_image_base64(p_id, b64_str, alt_text=missing_sku)
                        if res.get("success") and "image" in res.get("data", {}):
                            new_img_id = res["data"]["image"]["id"]
                            
                            # Guaranteed Atomic Link (v1.0 + v1.0 Fix)
                            v_gid = sku_to_gid_map.get(missing_sku)
                            if v_gid and not variant_already_linked:
                                v_num_id = str(v_gid).split('/')[-1]
                                workflow_logger.info(f"🔗 [GRAPHQL DOCTOR] Atomic linking variant {v_num_id} to image {new_img_id}...")
                                link_res = await rest_client.update_variant_image(v_num_id, new_img_id)
                                if link_res["success"]:
                                    workflow_logger.info(f"✅ [GRAPHQL DOCTOR] Atomic Link successful for {missing_sku}")
                                    variant_already_linked = True # Only link the FIRST one!
                                else:
                                    workflow_logger.warning(f"⚠️ [GRAPHQL DOCTOR] Atomic Link failed for {missing_sku}: {link_res.get('error')}")
                            elif not v_gid:
                                workflow_logger.warning(f"⚠️ [GRAPHQL DOCTOR] Memory match failed for {missing_sku}. Skipping atomic link.")
                            else:
                                workflow_logger.debug(f"ℹ️ [GRAPHQL DOCTOR] {missing_sku} already linked to primary image. Sub-image {new_img_id} added to gallery only.")
                        else:
                            err = res.get("error", "Unknown REST error")
                            workflow_logger.error(f"❌ [GRAPHQL DOCTOR] REST Base64 injection failed for {missing_sku}: {err}")
                    else:
                        workflow_logger.warning(f"⚠️ [GRAPHQL DOCTOR] Healing failed for {url}")

        # --- 5. PUBLISH TO CHANNELS ---
        publish_query = """
        mutation publishablePublish($id: ID!, $input: [PublicationInput!]!) {
          publishablePublish(id: $id, input: $input) {
            userErrors { field message }
          }
        }
        """
        # Fetch all publication IDs to publish to all channels
        pubs_query = "{ publications(first: 10) { edges { node { id } } } }"
        pubs_res = await self.shopify.execute(pubs_query)
        if pubs_res["success"] and pubs_res["data"] and "publications" in pubs_res["data"]:
            pub_inputs = [{"publicationId": p["node"]["id"]} for p in pubs_res["data"]["publications"]["edges"]]
            await self.shopify.execute(publish_query, {"id": product_gid, "input": pub_inputs})

        return shopify_res(True, data=product_gid)

    async def execute_sync(self, formatted_csv: str):
        """
        Main execution workflow (Mirrors REST for 100% UI compatibility)
        """
        milestones = []
        def add_milestone(msg, m_type="info"):
            milestones.append({
                "time": time.strftime('%H:%M:%S'),
                "message": msg,
                "type": m_type
            })

        start_time = time.time()
        metrics = MetricsLogger("GraphQL Sync Session").start()
        # Initial status logging
        add_milestone(f"🚀 [GRAPHQL ENGINE] Sync initiated for Task #{self.task_id if self.task_id else 'NEW'}", "info")
        workflow_logger.info(f"⚙️ Settings active. Mode: GRAPHQL | Inventory: {self.inventory_limit} | Type: {self.default_type}")
        
        # [v1.0] Ensure Shopify Admin has the required Metafield Definitions
        add_milestone("Checking Metafield Definitions in Shopify Admin...", "action")
        await self._ensure_metafield_definitions()
        
        file_size = os.path.getsize(formatted_csv)
        file_size_fmt = f"{file_size / (1024*1024):.1f} MB" if file_size > 1024*1024 else f"{file_size / 1024:.1f} KB"
        add_milestone(f"File uploaded: {os.path.basename(formatted_csv)} ({file_size_fmt})", "success")
        
        df = pd.read_csv(formatted_csv, encoding='latin-1')
        total_products = len(df.groupby("Handle"))
        
        # Update Task with total count for real-time tracking
        if self.task_id:
            try:
                from app import app
                with app.app_context():
                    task = db.session.get(AutomationTask, self.task_id)
                    if task:
                        task.total_products = total_products
                        db.session.commit()
            except Exception as e:
                workflow_logger.error(f"Failed to update task total_products: {e}")

        workflow_logger.info(f"PROGRESS_UPDATE:0/{total_products}")
        add_milestone(f"Data loaded: {len(df)} rows, {total_products} unique products detected", "info")

        add_milestone(f"Data loaded: {len(df)} rows, {total_products} unique products detected", "info")

        # --- [V1.0] Inventory service ready for sync ---
        add_milestone("📡 Inventory service ready for sync...", "info")

        # Fetch existing store map using robust REST pagination (sees ALL products)
        client_rest = ShopifyClient()
        rest_map = await client_rest.get_products_map()
        
        # 6. Smart Check: What needs scraping/uploading? (v1.0 Delta)
        add_milestone("Checking store state for missing images (v1.0)...", "action")
        workflow_logger.info("🔍 Analyzing variant-level delta for GraphQL Sync...")
        
        # Load retry tracking
        retry_file = os.path.join("data", "cache", "failed_skus.json")
        os.makedirs(os.path.dirname(retry_file), exist_ok=True)
        failed_tracker = {}
        if os.path.exists(retry_file):
            try:
                with open(retry_file, 'r') as f:
                    failed_tracker = json.load(f)
            except: pass

        skus_to_scrape = []
        products_needing_update = set()
        store_map = {}
        
        # Instantiate sync service once for payload prep
        from shopify.sync_service import SyncService
        rest_engine = SyncService()

        for handle, group in df.groupby("Handle"):
            info = rest_map.get(handle)
            csv_skus = [str(s) for s in group["Variant SKU"].dropna().unique() if str(s).strip() and str(s).lower() != "nan"]
            
            if not info:
                # New Product
                skus_to_scrape.extend(csv_skus)
                products_needing_update.add(handle)
                continue

            # Store GID for GraphQL Engine
            store_map[handle] = f"gid://shopify/Product/{info['id']}"

            # Deep Check (v1.0: URL-Level Precision)
            gallery_data = info.get("images", [])
            # Extract root filenames already in Shopify gallery
            existing_filenames = set()
            for g_id, g_src, g_alt in gallery_data:
                if g_src:
                    fname = str(g_src).split('?')[0].split('/')[-1].split('_')[0].lower()
                    existing_filenames.add(fname)
            
            missing_count = 0
            for s in csv_skus:
                cache_urls = self.master_sku_cache.get(s, [])
                for url in cache_urls:
                    u_name = str(url).split('/')[-1].split('_')[0].lower()
                    if u_name not in existing_filenames:
                        missing_count += 1
                        if s not in skus_to_scrape:
                            skus_to_scrape.append(s)
            
            if missing_count > 0:
                products_needing_update.add(handle)
                workflow_logger.debug(f"🔍 [GraphQL Delta] Product {handle} is missing {missing_count} images. Marking for update.")
            
            # Check for SKUs that are not in cache at all (v1.0 logic)
            for s in csv_skus:
                if s not in self.master_sku_cache:
                    retry_count = failed_tracker.get(s, 0)
                    if retry_count < 3:
                        if s not in skus_to_scrape:
                            skus_to_scrape.append(s)
                    else:
                        workflow_logger.info(f"🚫 [GraphQL DELTA] SKU {s} permanently failed. Skipping.")

        # Scraping Phase
        images_map = {}
        if skus_to_scrape:
            unique_list = list(set(skus_to_scrape))
            add_milestone(f"Scraping images for {len(unique_list)} SKUs...", "action")
            workflow_logger.info(f"🔎 {len(unique_list)} SKUs require image checks.")
            
            async def _report_scraping(current, total, sk=None):
                try:
                    from models import db, AutomationTask
                    if self.task_id:
                        t = AutomationTask.query.get(self.task_id)
                        if t:
                            t.result_summary = f"Scraping: {current}/{total} {f'({sk})' if sk else ''}"
                            db.session.commit()
                            
                            if current % 50 == 0:
                                workflow_logger.info(f"⏳ Images scraping in progress... ({current}/{total})")
                except Exception as e:
                    workflow_logger.error(f"Error updating scraping progress for task {self.task_id}: {e}")
                
            images_map = await self.scraper.run(unique_list, progress_callback=_report_scraping)
            
            # Update cache and retries
            for s in unique_list:
                if s in images_map and images_map[s]:
                    self.master_sku_cache[s] = images_map[s]
                    if s in failed_tracker: del failed_tracker[s]
                else:
                    failed_tracker[s] = failed_tracker.get(s, 0) + 1
                    if failed_tracker[s] >= 3:
                        self.master_sku_cache[s] = []
            
            # Persist state
            with open(str(os.path.join("data", "cache", "sku_images.json")), 'w') as f:
                json.dump(self.master_sku_cache, f, indent=2)
            with open(retry_file, 'w') as f:
                json.dump(failed_tracker, f, indent=2)

        # 7. Proceed to API sync (v1.0: Hybrid Sync - Always Metadata, Delta Images)
        products_to_sync = []
        for handle, group in df.groupby("Handle"):
            info = rest_map.get(handle, {})
            # Use pre-instantiated rest_engine for efficiency
            payload = await rest_engine._prepare_product_payload(handle, group, images_map, existing_images=info.get("images", []))
            # v1.0: Pass images_map and existing metadata inside payload so _upsert_product_graphql can use it
            payload["_scraped_images_map"] = images_map
            payload["_existing_info"] = info
            products_to_sync.append((payload, store_map.get(handle), group.to_dict('records')))

        total_count = len(products_to_sync)
        add_milestone(f"ACTION: GraphQL Hybrid Syncing {total_count} products (Metadata + Delta Images)...", "action")
        workflow_logger.info(f"📤 [GRAPHQL] Hybrid Sync started for {total_count} products...")
        
        semaphore = asyncio.Semaphore(SHOPIFY_RATE_LIMIT)
        processed_count = 0

        async def _limited_upsert(p_data, e_id, idx):
            nonlocal processed_count
            async with semaphore:
                res = await self._upsert_product_graphql(p_data, e_id)
                success = res["success"]
                result = res["data"] if success else res["error"]

                if not success:
                    workflow_logger.error(f"❌ [GraphQL ERROR] {p_data.get('handle')}: {result}")
                processed_count += 1
                
                # Update DB Progress
                if self.task_id:
                    try:
                        from app import app
                        with app.app_context():
                            task = db.session.get(AutomationTask, self.task_id)
                            if task:
                                task.processed_products = processed_count
                                db.session.commit()
                    except: pass

                workflow_logger.info(f"PROGRESS_UPDATE:{processed_count}/{total_count}")
                if processed_count % 50 == 0:
                    workflow_logger.info(f"🔄 GraphQL sync in progress... ({processed_count}/{total_count})")
                return res

        tasks = [_limited_upsert(p, eid, i) for i, (p, eid, rows) in enumerate(products_to_sync)]
        results = await asyncio.gather(*tasks)
        
        success_count = sum(1 for res in results if res["success"])
        workflow_logger.info(f"📊 GraphQL Sync Complete: {success_count}/{len(results)} successful.")
        
        task_stats = {
            "total_products": total_products,
            "new_creations": 0,
            "updates": 0,
            "failures": 0,
            "success_skus": [],
            "failed_items": [],
            "processed_skus": len(df["Variant SKU"].dropna().unique()),
            "total_images_scraped": 0,
            "file_size": file_size_fmt,
            "region": f"GraphQL Engine ({time.tzname[time.daylight]})",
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
                    "error": result if isinstance(result, str) else "GraphQL Mutation Error",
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
        
        workflow_logger.info(f"🏁 GraphQL Sync process finished. {success_count} products updated.")
        metrics.stop().log_diagnostic(item_count=total_count)
        
        return task_stats
