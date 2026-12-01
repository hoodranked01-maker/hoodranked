# hoodranked

## Shipping mode

Checkout uses the Waffle flag `shipbubble_shipping` to enable Shipbubble address validation, live rates, and shipment creation. Create or toggle this flag in Django admin under **Waffle → Flags**.

If the flag is absent or inactive, checkout uses flat shipping fees: ₦4,000 for Oyo, ₦6,000 for Lagos, and ₦9,000 for all other Nigerian states. The server recalculates the flat fee when creating the order.