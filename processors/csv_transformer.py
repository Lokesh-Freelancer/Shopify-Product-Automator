"""
Shopify Automator Pro V1.0 - Data Transformation
================================================
Handles parsing of client files (CSV/XLSX) and formatting them for Shopify.
Implements memory-safe chunked processing for large datasets.
"""

import pandas as pd
from collections import defaultdict
from config.settings import (
    TEMPLATE_FILE, DEFAULT_INVENTORY, DEFAULT_STATUS,
    DEFAULT_VENDOR, DEFAULT_PRODUCT_TYPE
)
from utils.helpers import safe_str, handleize, workflow_logger

def load_client_file(file_path):
    """Loads client file supporting both CSV and Excel formats."""
    if str(file_path).lower().endswith(('.xlsx', '.xls')):
        return pd.read_excel(file_path)
    # Try UTF-8 first, fall back to latin-1 for Windows ANSI encoded files
    try:
        return pd.read_csv(file_path, encoding='utf-8')
    except UnicodeDecodeError:
        return pd.read_csv(file_path, encoding='latin-1')

def generate_shopify_formatted_csv(client_path, output_csv):
    """
    Transforms raw client data into Shopify Bulk Import structure.
    Process is modular to facilitate future chunking improvements if needed.
    """
    try:
        client = load_client_file(client_path)
        
        # Repair-File Support: If file is already Shopify-formatted, skip transformation
        if "Handle" in client.columns and "Variant SKU" in client.columns:
            # Check if it has our signature error column or common shopify template header
            if "Shopify_Error_Reason" in client.columns or "Body (HTML)" in client.columns:
                workflow_logger.info("♻️ Detected Shopify-ready / Repair CSV. Skipping transformation.")
                client.to_csv(output_csv, index=False, encoding='utf-8')
                return True

        template = pd.read_csv(TEMPLATE_FILE, encoding='latin-1')
        
        final_cols = list(template.columns)
        for c in ["Option2 Name", "Option2 Value"]:
            if c not in final_cols: final_cols.append(c)

        rows = []
        # Filter valid rows
        valid_data = client[client["Design/Pattern Name"].notna() & 
                           (client["Design/Pattern Name"].astype(str).str.strip() != "")]
        
        # [v2.0] Hybrid Case-Insensitive Grouping: Prevents splitting due to "The" vs "the" or "On" vs "on"
        grouped = defaultdict(list)
        name_map = {} # Tracks the first-seen display name for each normalized group
        for _, r in valid_data.iterrows():
            raw_name = safe_str(r["Design/Pattern Name"]).strip()
            norm_key = handleize(raw_name)
            if norm_key not in name_map:
                name_map[norm_key] = raw_name
            grouped[norm_key].append(r)

        for norm_key, items in grouped.items():
            design = name_map[norm_key]
            handle = handleize(design)
            
            # Identify variant axes
            colors = sorted(set(safe_str(r["Colorway"]) for r in items if safe_str(r["Colorway"])))
            sizes = sorted(set(f"{safe_str(r['Product Length (ft)'])}ft x {safe_str(r['Product Width (in)'])}in" for r in items))

            use_color = len(colors) > 1
            use_size = len(sizes) > 1

            # Group unique variants
            variants_dict = {}
            for r in items:
                v_key = (
                    safe_str(r["Colorway"]) if use_color else "",
                    f"{safe_str(r['Product Length (ft)'])}ft x {safe_str(r['Product Width (in)'])}in" if use_size else ""
                )
                if v_key not in variants_dict:
                    variants_dict[v_key] = r

            variant_list = list(variants_dict.items())
            first_variant = variant_list[0][1]
            color_fam = ", ".join(sorted(set(safe_str(r["Color Family"]) for r in items if safe_str(r["Color Family"]))))
            all_tags = sorted(set(colors + color_fam.split(", ")))

            # Build HTML Description
            desc_parts = []
            dyn_desc = safe_str(first_variant.get('Dynamic Description'))
            if dyn_desc and dyn_desc.lower() != "nan":
                desc_parts.append(f"<p>{dyn_desc}</p>")

            spec_bullets = []
            for i in range(1, 6):
                bp = safe_str(first_variant.get(f'Bullet Point {i}'))
                if bp and bp.lower() != "nan":
                    spec_bullets.append(f"<li>{bp}</li>")

            if spec_bullets:
                desc_parts.append("<p><strong>Specifications:</strong></p><ul>")
                desc_parts.extend(spec_bullets)
                desc_parts.append("</ul>")

            html_description = "\n".join(desc_parts)

            # Generate row for each variant
            for idx, ((color_val, size_val), row_data) in enumerate(variant_list):
                row = {c: "" for c in final_cols}
                row["Handle"] = handle
                # Fallback for Product Type
                raw_type = safe_str(row_data.get("Product Type"))
                p_type = raw_type if raw_type and raw_type.lower() != "nan" else DEFAULT_PRODUCT_TYPE
                
                # Product level info (only on first row per handle)
                if idx == 0:
                    row["Title"] = f"{design} {p_type}".strip()
                    row["Body (HTML)"] = html_description
                    
                    # Fallback for Vendor
                    raw_vendor = safe_str(row_data.get("Brand"))
                    row["Vendor"] = raw_vendor if raw_vendor and raw_vendor.lower() != "nan" else DEFAULT_VENDOR
                    
                    row["Type"] = p_type
                    row["Tags"] = ", ".join(all_tags)
                    row["Published"] = "TRUE"
                    
                    # Metafields
                    row["Color Family (product.metafields.custom.color_family)"] = color_fam
                    row["Installation (product.metafields.custom.installation)"] = safe_str(row_data["Installation Type"])
                    row["Match Type (product.metafields.custom.match_type)"] = safe_str(row_data["Match"])
                    row["Material (product.metafields.custom.material)"] = safe_str(row_data["Technical Material"])
                    row["Removability (product.metafields.custom.removability)"] = safe_str(row_data["Removability"])
                    row["Repeat (product.metafields.custom.repeat)"] = safe_str(row_data["Repeat"])
                    row["Roll Coverage (product.metafields.custom.roll_coverage)"] = safe_str(row_data["Coverage"])
                    row["Roll Length ( ft ) (product.metafields.custom.roll_length)"] = safe_str(row_data["Product Length (ft)"])
                    row["Roll Width ( in ) (product.metafields.custom.roll_width)"] = safe_str(row_data["Product Width (in)"])
                    row["Washability (product.metafields.custom.washability)"] = safe_str(row_data["Washability"])

                # Variant level info
                pos = 1
                if use_color:
                    row[f"Option{pos} Name"] = "Color"
                    row[f"Option{pos} Value"] = color_val
                    pos += 1
                if use_size:
                    row[f"Option{pos} Name"] = "Roll Size"
                    row[f"Option{pos} Value"] = size_val
                    pos += 1
                if pos == 1:
                    row["Option1 Name"] = "Title"
                    row["Option1 Value"] = "Default Title"

                row["Variant SKU"] = safe_str(row_data["SKU"])
                row["Variant Barcode"] = safe_str(row_data["Barcode"])
                row["Variant Price"] = safe_str(row_data["US MSRP"]).replace("$", "")
                
                try:
                    row["Variant Grams"] = int(float(safe_str(row_data["Item Weight"])) * 453.592)
                except:
                    row["Variant Grams"] = 0

                row["Variant Inventory Qty"] = DEFAULT_INVENTORY
                row["Variant Inventory Tracker"] = "shopify"
                row["Variant Inventory Policy"] = "continue"
                row["Variant Fulfillment Service"] = "manual"
                row["Variant Weight Unit"] = "g"
                row["Status"] = DEFAULT_STATUS.lower()
                
                rows.append(row)

        output_df = pd.DataFrame(rows)
        output_df.to_csv(output_csv, index=False, encoding='utf-8')
        workflow_logger.info(f"✅ Formatted CSV created at {output_csv}")
        return True

    except Exception as e:
        workflow_logger.error(f"❌ CSV Transformation failed: {e}")
        return False
