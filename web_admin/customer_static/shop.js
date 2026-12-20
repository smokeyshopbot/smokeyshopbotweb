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

document.querySelectorAll('[data-shop-image]').forEach(image => {
  const fallback = () => {
    image.hidden = true;
    image.closest('[data-service-mark]').classList.add('image-failed');
  };
  image.addEventListener('error', fallback, {once: true});
  if (image.complete && !image.naturalWidth) fallback();
});

document.querySelectorAll('[data-telegram-launch]').forEach(form => {
  let launching = false;
  form.addEventListener('submit', async event => {
    if (launching) { event.preventDefault(); return; }
    // Open during the click, before awaiting the browser-bound code. If a
    // browser blocks the new tab, the normal form shows a direct Telegram link.
    const popup = window.open('about:blank', '_blank');
    if (!popup) return;
    event.preventDefault();
    launching = true;
    popup.opener = null;
    const button = form.querySelector('button');
    const error = form.querySelector('[data-telegram-launch-error]');
    button.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch(form.action, {method: 'POST', body: new FormData(form),
        headers: {Accept: 'application/json'}, credentials: 'same-origin', redirect: 'error'});
      const login = await response.json();
      if (!response.ok) {
        error.textContent = login.error || error.dataset.retry;
        error.hidden = false;
        popup.close();
        return;
      }
      try { popup.location.replace(login.telegram_url); } catch (_) { popup.close(); }
      window.location.assign(login.next_url);
    } catch (_) {
      popup.close();
      error.textContent = error.dataset.retry;
      error.hidden = false;
    } finally {
      launching = false;
      button.disabled = false;
    }
  });
});

document.querySelectorAll('[data-telegram-status]').forEach(form => {
  const feedback = form.querySelector('[data-telegram-feedback]');
  const check = form.querySelector('[data-telegram-check]');
  const challenge = document.querySelector('[data-telegram-challenge]');
  let busy = false;
  let finished = false;
  const update = async () => {
    if (busy || finished || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(form.action, {method: 'POST', body: new FormData(form),
        headers: {Accept: 'application/json'}, credentials: 'same-origin', redirect: 'error'});
      const result = await response.json();
      if (result.state === 'complete') {
        finished = true;
        window.location.replace(result.next_url);
      } else if (result.state === 'expired' || result.state === 'error') {
        finished = true;
        challenge.hidden = true;
        check.hidden = true;
        feedback.textContent = result.message || form.dataset.expired;
      } else if (result.state === 'incorrect' || result.state === 'pending') {
        feedback.textContent = form.dataset[result.state === 'incorrect' ? 'incorrect' : 'waiting'];
      }
    } catch (_) { /* Retry the status check, never the bot command. */ }
    finally {
      busy = false;
      if (finished) clearInterval(timer);
    }
  };
  const timer = setInterval(update, 3000);
  document.addEventListener('visibilitychange', update);
  form.addEventListener('submit', event => { event.preventDefault(); update(); });
  update();
});
