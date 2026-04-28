import aiohttp
import asyncio
import io
import base64
from PIL import Image
from utils.helpers import workflow_logger

class ImageDoctor:
    @staticmethod
    async def heal_image_to_base64(url: str, retries: int = 2) -> str:
        """
        Downloads a remote image, forces conversion to a clean Web-Safe RGB JPEG,
        strips corrupted EXIF data, and returns a Base64 encoded string.
        Returns None if healing/fetching fails entirely.
        """
        for attempt in range(retries):
            try:
                # 1. Download image bytes
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=15) as resp:
                        if resp.status != 200:
                            if attempt == retries - 1:
                                workflow_logger.error(f"❌ [IMAGE DOCTOR] Failed to fetch (Status {resp.status})")
                                return None
                            continue
                        
                        raw_data = await resp.read()
                        
                # 2. Parse and Heal Image using Pillow
                try:
                    img = Image.open(io.BytesIO(raw_data))
                    
                    # Convert Print-CMYK or Paletted WEBP/PNG to pure Web-RGB
                    if img.mode != 'RGB':
                        img = img.convert('RGB')
                        
                    # 3. Resave as standard JPEG into a buffer, wiping messy EXIF data
                    img_byte_arr = io.BytesIO()
                    img.save(img_byte_arr, format='JPEG', quality=90, optimize=True)
                    healed_bytes = img_byte_arr.getvalue()
                    
                    # 4. Encode as Base64 for Direct API injection
                    b64_str = base64.b64encode(healed_bytes).decode('utf-8')
                    return b64_str

                except Exception as eval_err:
                    workflow_logger.error(f"❌ [IMAGE DOCTOR] Pillow could not process bytes: {eval_err}")
                    return None

            except Exception as e:
                workflow_logger.warning(f"⚠️ [IMAGE DOCTOR] Attempt {attempt+1}/{retries} Network fail: {e}")
                await asyncio.sleep(2 ** attempt)

        return None
