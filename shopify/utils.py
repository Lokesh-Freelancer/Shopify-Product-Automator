"""
Shopify Automator Pro V1.0 - Shared Utilities
=============================================
Centralized helpers for standardized response handling and error translation.
Serves both REST and GraphQL engines for consistent Dashboard reporting.
"""

def translate_shopify_error(raw_error: str) -> str:
    """
    Common dictionary to translate technical Shopify error keys into 
    human-friendly messages.
    """
    if not raw_error:
        return "Unknown error"
        
    translations = {
        # Price & Numbers
        "money_fuzzy": "can't be blank or must be a valid number (e.g. 149.99)",
        "money": "must be a valid price format (e.g. 149.99)",
        "not_a_number": "must be a number",
        "greater_than_or_equal_to": "must be 0 or a positive number",
        
        # Strings & Lengths
        "too_short": "is too short (can't be blank)",
        "too_long": "is too long (max 255 characters)",
        "taken": "already exists in the store (duplicate handle/sku)",
        "blank": "can't be blank",
        "invalid": "contains invalid characters or format",
        
        # Generic GraphQL / UserErrors
        "is not a valid": "has an invalid format",
        "must be": "has a validation error",
    }
    
    # Check for direct matches or partial matches
    r_lower = str(raw_error).lower()
    for key, friendly in translations.items():
        if key in r_lower:
            return friendly
            
    return raw_error # Fallback: return as-is

def shopify_res(success: bool, data: any = None, error: str = None) -> dict:
    """
    Standardized Result Object for the entire Shopify folder.
    Format: {"success": bool, "data": Any, "error": str}
    """
    return {
        "success": success,
        "data": data,
        "error": error
    }
