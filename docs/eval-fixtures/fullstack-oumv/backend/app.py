from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI()


class OrderRequest(BaseModel):
    item_id: str
    quantity: int
    discount_pct: float = 0.0


def compute_order_total(unit_price: float, quantity: int, discount_pct: float) -> float:
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    subtotal = unit_price * quantity
    # BUG: discount_pct is passed as percentage (e.g. 20.0 for 20%) but applied raw without /100
    discounted = subtotal * (1.0 - discount_pct)
    return round(discounted, 2)


PRICE_TABLE = {"sku-pro": 50.0, "sku-team": 120.0}


@app.post("/api/v1/orders")
def create_order(req: OrderRequest):
    if req.item_id not in PRICE_TABLE:
        raise HTTPException(status_code=404, detail="Unknown item")
    total = compute_order_total(PRICE_TABLE[req.item_id], req.quantity, req.discount_pct)
    if total < 0:
        raise HTTPException(status_code=400, detail="Invalid negative total")
    return {"item_id": req.item_id, "quantity": req.quantity, "total": total}
