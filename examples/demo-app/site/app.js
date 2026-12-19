/* Acme Shop demo application - a tiny static web app for trying ai-test-agent end to end.
   Seeded defects can be switched on with ?bug=<name> (badge, total, console), stored per tab. */
(function () {
  const PRODUCTS = [
    { id: 1, slug: 'trail-backpack', name: 'Trail Backpack', price: 49.99, description: 'Water-resistant 30L backpack for day hikes.', img: 'backpack.svg' },
    { id: 2, slug: 'bike-light', name: 'Bike Light', price: 12.50, description: 'USB rechargeable front light, 400 lumens.', img: 'light.svg' },
    { id: 3, slug: 'cotton-tshirt', name: 'Cotton T-Shirt', price: 18.00, description: 'Organic cotton, relaxed fit.', img: 'shirt.svg' },
    { id: 4, slug: 'travel-mug', name: 'Travel Mug', price: 22.75, description: 'Insulated stainless steel mug, 450ml.', img: 'missing-image.png' },
  ];
  const USERS = { 'demo.user': 'demo-pass-123', 'locked.user': 'demo-pass-123' };

  const params = new URLSearchParams(location.search);
  if (params.get('bug')) sessionStorage.setItem('acme_bug', params.get('bug'));
  const bugs = (sessionStorage.getItem('acme_bug') || '').split(',');
  const hasBug = (b) => bugs.includes(b);

  const user = () => localStorage.getItem('acme_user');
  const cart = () => JSON.parse(localStorage.getItem('acme_cart') || '[]');
  const saveCart = (c) => localStorage.setItem('acme_cart', JSON.stringify(c));
  const money = (v) => '$' + v.toFixed(2);
  const byId = (id) => PRODUCTS.find((p) => p.id === Number(id));

  function requireLogin() {
    if (!user()) {
      location.href = 'login.html?next=' + encodeURIComponent(location.pathname.split('/').pop() + location.search);
      return false;
    }
    return true;
  }

  function header() {
    const el = document.getElementById('app-header');
    if (!el) return;
    const count = cart().length + (hasBug('badge') && cart().length ? 1 : 0);
    el.innerHTML = `
      <a class="brand" href="inventory.html">Acme Shop</a>
      <nav aria-label="Main">
        <a href="inventory.html">Products</a>
        <a href="cart.html" data-test="cart-link" aria-label="Cart">Cart <span class="badge" data-test="cart-badge">${count || ''}</span></a>
      </nav>
      <span class="who">Signed in as <strong data-test="current-user">${user()}</strong></span>
      <button type="button" id="logout" data-test="logout">Log out</button>`;
    document.getElementById('logout').addEventListener('click', () => {
      localStorage.removeItem('acme_user');
      location.href = 'login.html';
    });
  }

  function toggle(id) {
    const c = cart();
    const i = c.indexOf(id);
    if (i >= 0) c.splice(i, 1); else c.push(id);
    saveCart(c);
  }

  const pages = {
    login() {
      const form = document.getElementById('login-form');
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        const u = document.getElementById('username').value.trim();
        const p = document.getElementById('password').value;
        const err = document.getElementById('login-error');
        if (!u || !p) { err.textContent = 'Username and password are required.'; return; }
        if (USERS[u] !== p) { err.textContent = 'Invalid username or password.'; return; }
        if (u === 'locked.user') { err.textContent = 'This account is locked. Contact support.'; return; }
        localStorage.setItem('acme_user', u);
        setTimeout(() => { location.href = params.get('next') || 'inventory.html'; }, 150);
      });
    },
    inventory() {
      if (!requireLogin()) return;
      header();
      const list = document.getElementById('product-list');
      const sort = document.getElementById('sort');
      const render = () => {
        const items = PRODUCTS.slice();
        const mode = sort.value;
        items.sort((a, b) => mode === 'za' ? b.name.localeCompare(a.name) : mode === 'lohi' ? a.price - b.price
          : mode === 'hilo' ? b.price - a.price : a.name.localeCompare(b.name));
        const c = cart();
        list.innerHTML = items.map((p) => `
          <li class="card" data-test="product-${p.slug}">
            <img src="img/${p.img}" ${p.id === 4 ? '' : `alt="${p.name}"`} width="64" height="64">
            <a href="item.html?id=${p.id}" class="name">${p.name}</a>
            <span class="price" data-test="price-${p.slug}">${money(p.price)}</span>
            <button type="button" data-id="${p.id}" data-test="${c.includes(p.id) ? 'remove' : 'add'}-${p.slug}">${c.includes(p.id) ? 'Remove' : 'Add to cart'}</button>
          </li>`).join('');
        list.querySelectorAll('button').forEach((b) => b.addEventListener('click', () => { toggle(Number(b.dataset.id)); render(); header(); }));
      };
      sort.addEventListener('change', render);
      render();
    },
    item() {
      if (!requireLogin()) return;
      header();
      const p = byId(params.get('id'));
      const box = document.getElementById('item');
      if (!p) { box.innerHTML = '<h1>Product not found</h1><a href="inventory.html">Back to products</a>'; return; }
      const draw = () => {
        const inCart = cart().includes(p.id);
        box.innerHTML = `
          <h1>${p.name}</h1>
          <p class="desc">${p.description}</p>
          <p class="price" data-test="item-price">${money(p.price)}</p>
          <button type="button" id="toggle" data-test="${inCart ? 'remove' : 'add'}-item">${inCart ? 'Remove' : 'Add to cart'}</button>
          <p><a href="inventory.html">Back to products</a></p>`;
        document.getElementById('toggle').addEventListener('click', () => { toggle(p.id); draw(); header(); });
      };
      draw();
    },
    cart() {
      if (!requireLogin()) return;
      header();
      if (hasBug('console')) console.error('Failed to load recommendations: upstream timeout');
      const body = document.getElementById('cart-body');
      const draw = () => {
        const c = cart().map(byId).filter(Boolean);
        let total = c.reduce((s, p) => s + p.price, 0);
        if (hasBug('total') && c.length > 1) total -= 1;
        body.innerHTML = c.length ? `
          <table aria-label="Cart items"><thead><tr><th>Item</th><th>Qty</th><th>Price</th><th></th></tr></thead>
          <tbody>${c.map((p) => `<tr data-test="cart-row-${p.slug}"><td>${p.name}</td><td>1</td><td>${money(p.price)}</td>
            <td><button type="button" data-id="${p.id}" data-test="remove-${p.slug}">Remove</button></td></tr>`).join('')}</tbody></table>
          <p class="total" data-test="cart-total">Total: ${money(total)}</p>` : '<p data-test="empty-cart">Your cart is empty.</p>';
        body.querySelectorAll('button[data-id]').forEach((b) => b.addEventListener('click', () => { toggle(Number(b.dataset.id)); draw(); header(); }));
        document.getElementById('checkout').disabled = !c.length;
        document.getElementById('clear').disabled = !c.length;
      };
      document.getElementById('clear').addEventListener('click', () => {
        if (confirm('Remove all items from your cart?')) { saveCart([]); draw(); header(); }
      });
      document.getElementById('checkout').addEventListener('click', () => { location.href = 'checkout.html'; });
      draw();
    },
    checkout() {
      if (!requireLogin()) return;
      header();
      const form = document.getElementById('checkout-form');
      const errors = document.getElementById('checkout-errors');
      form.addEventListener('submit', (e) => {
        e.preventDefault();
        const missing = [['first-name', 'First Name'], ['last-name', 'Last Name'], ['postal-code', 'Postal Code']]
          .filter(([id]) => !document.getElementById(id).value.trim()).map(([, label]) => label);
        if (missing.length) {
          errors.textContent = 'Error: ' + missing.join(', ') + (missing.length > 1 ? ' are required' : ' is required');
          return;
        }
        if (!/^[0-9A-Za-z -]{3,10}$/.test(document.getElementById('postal-code').value.trim())) {
          errors.textContent = 'Error: Postal Code is invalid';
          return;
        }
        const c = cart().map(byId).filter(Boolean);
        const total = c.reduce((s, p) => s + p.price, 0);
        const order = 'ACME-' + Math.floor(100000 + Math.random() * 900000);
        sessionStorage.setItem('acme_order', JSON.stringify({ order, total }));
        saveCart([]);
        location.href = 'complete.html';
      });
    },
    complete() {
      if (!requireLogin()) return;
      header();
      const info = JSON.parse(sessionStorage.getItem('acme_order') || '{}');
      document.getElementById('order-number').textContent = info.order || 'unknown';
      document.getElementById('order-total').textContent = money(info.total || 0);
    },
  };

  document.addEventListener('DOMContentLoaded', () => {
    const page = document.body.dataset.page;
    if (pages[page]) pages[page]();
  });
})();
