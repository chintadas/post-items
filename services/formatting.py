def build_product_body_html(product_data: dict, sku: str | None = None) -> str:
    """Formats Shopify product body HTML from extracted listing fields."""
    body_sections = [
        f"<div>{product_data.get('description', '')}</div>",
        f"<div><strong>Size:</strong> {product_data.get('size', '')}</div>",
        f"<div><strong>Approximate Measurements:</strong></div><div>{product_data.get('measurements', '')}</div>",
        f"<div><strong>Material:</strong></div><div>{product_data.get('material', '')}</div>",
        f"<div><strong>Fit & Features:</strong></div><div>{product_data.get('fit_and_features', '')}</div>",
        f"<div><strong>Style Notes:</strong></div><div>{product_data.get('style_notes', '')}</div>",
        "<div class='usually-ships'>Usually ships within 24 hours.</div>",
    ]
    if product_data.get("retail"):
        body_sections.append(f"<div><strong>Retails for:</strong> {product_data['retail']}</div>")
    if sku:
        body_sections.append(f"<div>SKU:{sku}</div>")
    return "\n<div></div>\n".join(body_sections)
