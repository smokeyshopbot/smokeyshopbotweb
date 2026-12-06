document.querySelectorAll('[data-checkout]').forEach(form => {
  const currency = form.querySelector('[data-currency]');
  const quantity = form.querySelector('[data-quantity]');
  const update = () => {
    const selected = currency.options[currency.selectedIndex];
    form.querySelector('[data-expected-price]').value = selected.dataset.price;
    form.querySelector('[data-total]').textContent = (Number(selected.dataset.price) * Number(quantity.value || 0)).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 6}) + ' ' + (selected.dataset.currency || currency.value).toUpperCase();
  };
  currency.addEventListener('change', update);
  quantity.addEventListener('input', update);
  form.addEventListener('submit', () => { const button = form.querySelector('button'); button.disabled = true; });
  update();
});

document.querySelectorAll('[data-payment-status-url]').forEach(panel => {
  if (!['waiting', 'upi_submitted', 'binance_submitted', 'usdt_manual_submitted'].includes(panel.dataset.paymentStatus)) return;
  const deadline = Date.now() + 30 * 60 * 1000;
  const timer = setInterval(async () => {
    if (Date.now() > deadline) { clearInterval(timer); return; }
    if (document.hidden) return;
    try {
      const response = await fetch(panel.dataset.paymentStatusUrl, {credentials: 'same-origin', cache: 'no-store', redirect: 'error'});
      if (!response.ok) return;
      const status = await response.json();
      if (status.status !== panel.dataset.paymentStatus) { clearInterval(timer); location.reload(); }
    } catch (_) { /* A temporary connection failure must not resubmit a payment. */ }
  }, 15000);
});
