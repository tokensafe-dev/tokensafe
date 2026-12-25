import React, { useState } from "react";

export function OrderForm({ itemId, unitPrice }: { itemId: string; unitPrice: number }) {
  const [quantity, setQuantity] = useState(1);
  const [discountPct, setDiscountPct] = useState(20);
  const [status, setStatus] = useState<string>("idle");

  const canSubmit = quantity > 0 && discountPct >= 0 && discountPct <= 90;

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setStatus("submitting");
    const res = await fetch("/api/v1/orders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ item_id: itemId, quantity, discount_pct: discountPct }),
    });
    if (!res.ok) {
      setStatus(`error:${res.status}`);
      return;
    }
    const data = await res.json();
    setStatus(`ok:${data.total}`);
  }

  return (
    <form onSubmit={handleSubmit}>
      <span>{unitPrice}</span>
      <input type="number" value={quantity} onChange={(e) => setQuantity(Number(e.target.value))} />
      <input type="number" value={discountPct} onChange={(e) => setDiscountPct(Number(e.target.value))} />
      <button type="submit" disabled={!canSubmit}>Submit Order</button>
      <p>{status}</p>
    </form>
  );
}
