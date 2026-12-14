(() => {
  'use strict';
  const form = document.getElementById('create-deployment');
  const deviceSelect = document.getElementById('deployment-device');
  const releaseSelect = document.getElementById('deployment-release');
  const eligibility = document.getElementById('eligibility');
  const assign = document.getElementById('assign-release');
  const list = document.getElementById('deployment-list');
  const more = document.getElementById('more-deployments');
  const detail = document.getElementById('deployment-detail');
  const filters = document.getElementById('deployment-filters');
  const initial = new URLSearchParams(location.search);
  const names = new Map(), versions = new Map();
  const labels = {active:'Aktivní', cancelled:'Zrušeno', completed:'Dokončeno', pending:'Čeká na stanici', offered:'Nabídnuto', started:'Pokus zahájen', image_verified:'Obraz ověřen', confirmed:'Potvrzeno stanicí', failed:'Selhalo', rolled_back:'Návrat k předchozímu firmwaru', unknown:'Výsledek není znám', attempt_active:'Probíhá pokus', attempt_result_unknown:'Výsledek předchozího pokusu není znám', release_blocked:'Další pokusy jsou blokovány', retry_backoff:'Čekání před dalším pokusem'};
  const reasons = {release_unavailable:'Vydání není dostupné (může být stažené nebo jeho soubor chybí).', incompatible:'Vydání není kompatibilní s produktem, hardwarem, čipem, OTA rozložením, podpisovým profilem, buildem nebo kapacitou stanice.', already_running:'Stanice již hlásí tento firmware.', active_deployment_exists:'Stanice již má aktivní nasazení. Nejprve je zrušte nebo vyčkejte na dokončení.'};
  let cursor = null, query = new URLSearchParams(), eligibilityRequest = 0;
  const label = value => labels[value] || value || '—';
  async function all(path) {
    let result = [], next = null;
    do {
      const params = new URLSearchParams({limit: '100'});
      if (next) params.set('cursor', next);
      const page = await api(path + '?' + params);
      result.push(...page.items);
      next = page.next_cursor;
    } while (next);
    return result;
  }
  function populate(select, items, namesMap, describe, selected) {
    select.replaceChildren(new Option(items.length ? 'Vyberte…' : 'Žádné položky nejsou k dispozici', ''));
    items.forEach(item => { const name = describe(item); namesMap.set(item.id, name); select.add(new Option(name, item.id)); });
    select.value = selected || '';
  }
  async function checkEligibility() {
    const request = ++eligibilityRequest;
    assign.disabled = true;
    if (!deviceSelect.value || !releaseSelect.value) {
      eligibility.textContent = 'Vyberte stanici a vydání pro ověření způsobilosti.';
      return;
    }
    eligibility.textContent = 'Ověřování způsobilosti…';
    try {
      const decision = await api('/devices/' + encodeURIComponent(deviceSelect.value) + '/eligibility?release_id=' + encodeURIComponent(releaseSelect.value));
      if (request !== eligibilityRequest) return;
      eligibility.textContent = decision.reason ? (reasons[decision.reason] || decision.reason) : 'Stanice a vydání jsou způsobilé k přiřazení. Aktuální podmínky se ověří také při požadavku stanice.';
      assign.disabled = Boolean(decision.reason);
    } catch (error) {
      if (request === eligibilityRequest) { eligibility.textContent = error.message; notify(error.message, true); }
    }
  }
  function setQuery() {
    query = new URLSearchParams();
    if (deviceSelect.value) query.set('device_id', deviceSelect.value);
    if (releaseSelect.value) query.set('release_id', releaseSelect.value);
    if (filters.elements.state.value) query.set('state', filters.elements.state.value);
  }
  async function load(append = false) {
    const params = new URLSearchParams(query);
    if (append && cursor) params.set('cursor', cursor);
    let page;
    try { page = await api('/deployments?' + params); }
    catch (error) {
      if (!append) list.innerHTML = '<tr><td colspan="5" class="empty">Nasazení se nepodařilo načíst. Zkuste filtr znovu.</td></tr>';
      throw error;
    }
    if (!append) list.replaceChildren();
    page.items.forEach(item => {
      const row = document.createElement('tr');
      row.innerHTML = `<td><a href="/admin/devices/${encodeURIComponent(item.device_id)}">${esc(names.get(item.device_id) || item.device_id)}</a><br><a href="/admin/releases/${encodeURIComponent(item.release_id)}">${esc(versions.get(item.release_id) || item.release_id)}</a></td><td>${esc(label(item.control_state))}</td><td>${esc(label(item.result_state))}</td><td>${esc(localTime(item.created_at))}</td><td><button type="button" class="secondary" data-deployment="${esc(item.id)}">Detail nasazení</button></td>`;
      row.querySelector('button').addEventListener('click', event => run(event.currentTarget, () => showDetail(item.id)));
      list.append(row);
    });
    if (!list.children.length) list.innerHTML = '<tr><td colspan="5" class="empty">Žádná nasazení neodpovídají výběru.</td></tr>';
    cursor = page.next_cursor;
    more.hidden = !cursor;
  }
  async function showDetail(id) {
    const item = await api('/deployments/' + encodeURIComponent(id));
    const params = new URLSearchParams(location.search);
    params.set('deployment_id', id);
    history.replaceState(null, '', location.pathname + '?' + params);
    detail.hidden = false;
    detail.innerHTML = `<h2>Detail nasazení</h2><p class="mono">${esc(id)}</p><dl><dt>Řízení / výsledek</dt><dd>${esc(label(item.control_state))} / ${esc(label(item.result_state))}</dd><dt>Generace pokusů</dt><dd>${esc(item.retry_generation)}</dd><dt>Blokace opakování</dt><dd>${esc(item.retry_block ? label(item.retry_block) : 'Bez blokace')}</dd><dt>Nejbližší automatický pokus</dt><dd>${esc(localTime(item.next_retry_at))}</dd><dt>Potvrzeno</dt><dd>${esc(localTime(item.confirmed_at))}</dd><dt>Důvod zrušení</dt><dd>${esc(item.reason || '—')}</dd></dl><a href="/admin/devices/${encodeURIComponent(item.device_id)}?deployment_id=${encodeURIComponent(id)}">Pokusy a události stanice</a><p class="muted">Ruční odblokování zahájí novou generaci pokusů na serveru. Lokální blokace ESP32 může vyžadovat nové vydání nebo servis stanice.</p>`;
    if (item.control_state === 'active') {
      const actionForm = document.createElement('form');
      actionForm.className = 'stack';
      actionForm.innerHTML = '<label>Důvod zásahu <input name="reason" required maxlength="256" placeholder="Uveďte důvod zrušení nebo opakování"></label><div class="actions"><button type="submit" name="action" value="cancel" class="danger">Zrušit přiřazení</button><button type="submit" name="action" value="retry" class="secondary">Odblokovat pokus</button></div><p class="muted">Zrušení zabrání novým přenosům. Již zahájený přenos může doběhnout a jeho výsledek zůstane v historii.</p>';
      const retryButton = actionForm.querySelector('[value="retry"]');
      retryButton.disabled = !item.retry_block || item.retry_block === 'attempt_active' || item.result_state === 'confirmed';
      actionForm.addEventListener('submit', event => {
        event.preventDefault();
        const action = event.submitter?.value;
        if (!['cancel', 'retry'].includes(action)) return;
        const reason = actionForm.elements.reason.value.trim();
        if (!reason) { notify('Uveďte důvod zásahu.', true); return; }
        run(actionForm, async () => {
          await api('/deployments/' + encodeURIComponent(id) + '/' + action, {method:'POST', body:{reason}});
          notify(action === 'cancel' ? 'Přiřazení bylo zrušeno.' : 'Nová generace pokusů byla povolena.');
          await showDetail(id);
          await load();
          await checkEligibility();
        });
      });
      detail.append(actionForm);
    }
  }
  form.addEventListener('change', checkEligibility);
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (assign.disabled) return;
    await run(form, async () => {
      const created = await api('/deployments', {method:'POST', body:{device_id:deviceSelect.value, release_id:releaseSelect.value}});
      notify('Vydání bylo přiřazeno stanici.');
      setQuery();
      await load();
      await showDetail(created.id);
    });
    await checkEligibility();
  });
  filters.addEventListener('submit', event => { event.preventDefault(); setQuery(); run(filters, () => load()); });
  document.getElementById('all-deployments').addEventListener('click', event => { query = new URLSearchParams(); filters.reset(); run(event.currentTarget, () => load()); });
  more.addEventListener('click', () => run(more, () => load(true)));
  run(form, async () => {
    let devices, releases;
    try { [devices, releases] = await Promise.all([all('/devices'), all('/releases')]); }
    catch (error) {
      deviceSelect.replaceChildren(new Option('Načtení selhalo – obnovte stránku', ''));
      releaseSelect.replaceChildren(new Option('Načtení selhalo – obnovte stránku', ''));
      eligibility.textContent = 'Výběr nelze načíst. Obnovte stránku a zkuste to znovu.';
      list.innerHTML = '<tr><td colspan="5" class="empty">Nasazení se nepodařilo načíst.</td></tr>';
      throw error;
    }
    populate(deviceSelect, devices, names, item => item.name + ' · ' + item.product, initial.get('device_id'));
    populate(releaseSelect, releases, versions, item => item.version + ' · build ' + item.build + ' · ' + item.product + (item.available ? '' : ' (nedostupné)'), initial.get('release_id'));
    setQuery();
    await load();
    if (initial.get('deployment_id')) await showDetail(initial.get('deployment_id'));
    await checkEligibility();
  });
})();
