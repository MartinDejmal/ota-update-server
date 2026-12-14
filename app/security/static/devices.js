(() => {
  'use strict';
  const contact = {never_seen: 'Dosud bez kontaktu', online: 'Kontakt do 60 minut', offline: 'Bez kontaktu přes 60 minut'};
  const tokenPanels = [];
  function showToken(panel, result) {
    panel.replaceChildren();
    panel.hidden = false;
    panel.className = 'card stack';
    const title = document.createElement('h3');
    title.textContent = 'Jednorázový token';
    const text = document.createElement('p');
    text.textContent = 'Uložte token bezpečně nyní. Po skrytí nebo obnovení stránky již nebude dostupný. Starý token po rotaci ihned přestává platit.';
    const value = document.createElement('code');
    value.className = 'mono';
    value.dataset.token = '';
    value.textContent = result.token;
    const link = document.createElement('a');
    link.href = '/admin/devices/' + encodeURIComponent(result.id);
    link.textContent = 'Detail a historie stanice';
    const hide = document.createElement('button');
    hide.type = 'button';
    hide.className = 'secondary';
    hide.textContent = 'Token mám uložený – skrýt';
    hide.addEventListener('click', () => { panel.replaceChildren(); panel.hidden = true; });
    panel.append(title, text, value, link, hide);
    if (!tokenPanels.includes(panel)) tokenPanels.push(panel);
  }
  // Do not retain credentials when a page enters or returns from the back/forward cache.
  function clearTokens() { tokenPanels.forEach(panel => { panel.replaceChildren(); panel.hidden = true; }); }
  window.addEventListener('pagehide', clearTokens);
  window.addEventListener('pageshow', event => { if (event.persisted) clearTokens(); });

  const list = document.getElementById('device-list');
  const filters = document.getElementById('device-filters');
  const more = document.getElementById('more-devices');
  let cursor = null;
  let filterQuery = '';
  async function loadDevices(append = false) {
    const query = new URLSearchParams(filterQuery);
    if (append && cursor) query.set('cursor', cursor);
    let page;
    try { page = await api('/devices?' + query); }
    catch (error) {
      if (!append) list.innerHTML = '<tr><td colspan="5" class="empty">Stanice se nepodařilo načíst. Zkuste filtr znovu.</td></tr>';
      throw error;
    }
    if (!append) list.replaceChildren();
    for (const device of page.items) {
      const row = document.createElement('tr');
      const firmware = device.last_confirmed_firmware;
      row.innerHTML = `<td><a href="/admin/devices/${encodeURIComponent(device.id)}">${esc(device.name)}</a></td><td>${esc(device.product)} / ${esc(device.hardware_revision)}</td><td><span class="badge ${device.contact_state === 'online' ? 'good' : 'warn'}">${esc(contact[device.contact_state])}</span><br><span class="muted">${esc(localTime(device.last_seen_at))}</span></td><td>${firmware ? esc(firmware.version) + ' · build ' + esc(firmware.build) : 'Dosud nepotvrzen'}${device.observed_firmware ? '<br><span class="muted">Hlášený build ' + esc(device.observed_firmware.build) + '</span>' : ''}</td><td>${device.credentials_active ? 'Aktivní' : 'Odvolán'}</td>`;
      list.append(row);
    }
    if (!list.children.length) list.innerHTML = '<tr><td colspan="5" class="empty">Žádné stanice neodpovídají filtru.</td></tr>';
    cursor = page.next_cursor;
    more.hidden = !cursor;
  }
  if (list) {
    api('/overview').then(counts => {
      for (const node of document.querySelectorAll('[data-counter]')) {
        node.textContent = counts[node.dataset.counter];
      }
    }).catch(() => {
      document.getElementById('overview-note').textContent = 'Provozní přehled nelze načíst. Obnovte stránku.';
    });
    filters.addEventListener('submit', event => {
      event.preventDefault();
      filterQuery = new URLSearchParams([...new FormData(filters)].filter(([, value]) => value)).toString();
      run(filters, () => loadDevices());
    });
    more.addEventListener('click', () => run(more, () => loadDevices(true)));
    run(filters, () => loadDevices());
    const form = document.getElementById('register-device');
    form.addEventListener('submit', event => {
      event.preventDefault();
      run(form, async () => {
        const body = Object.fromEntries(new FormData(form));
        body.min_ota_battery_mv = body.min_ota_battery_mv === '' ? null : Number(body.min_ota_battery_mv);
        const created = await api('/devices', {method: 'POST', body});
        form.reset();
        showToken(document.getElementById('registration-token'), created);
        notify('Stanice byla registrována. Uložte její token.');
        await loadDevices();
      });
    });
  }
  const actions = document.getElementById('token-actions');
  if (actions) {
    const id = actions.dataset.id;
    actions.innerHTML = '<h2>Přístupový token</h2><p>Rotace ihned zneplatní starý token. Odvolání zablokuje další autentizované požadavky stanice; přístup obnovíte rotací.</p><div class="actions"><button type="button" id="rotate-token">Vytvořit nový token</button><button type="button" id="revoke-token" class="danger">Odvolat token</button></div><p id="token-state" role="status"></p><div id="rotated-token" hidden></div>';
    document.getElementById('token-state').textContent = actions.dataset.active === 'true'
      ? 'Token je aktivní.' : 'Token je odvolán.';
    document.getElementById('rotate-token').addEventListener('click', () => run(actions, async () => {
      if (!confirm('Vytvořit nový token a okamžitě zneplatnit starý? Nový token bude nutné bezpečně přenést do stanice.')) return;
      clearTokens();
      const result = await api('/devices/' + encodeURIComponent(id) + '/rotate-token', {method: 'POST'});
      showToken(document.getElementById('rotated-token'), result);
      document.getElementById('token-state').textContent = 'Nový token je aktivní. Starý token již neplatí.';
      document.getElementById('revoke-token').disabled = false;
      notify('Token byl změněn. Uložte nový token.');
    }));
    document.getElementById('revoke-token').addEventListener('click', () => run(actions, async () => {
      if (!confirm('Odvolat token? Stanice ztratí přístup k serveru až do instalace nového tokenu.')) return;
      await api('/devices/' + encodeURIComponent(id) + '/revoke-token', {method: 'POST'});
      clearTokens();
      document.getElementById('token-state').textContent = 'Token je odvolán. Stanice se nemůže přihlásit.';
      notify('Token byl odvolán.');
    }));
  }
})();
