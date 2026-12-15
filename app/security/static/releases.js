(() => {
  'use strict';
  const page = document.querySelector('#releases-page');
  const releaseId = page.dataset.releaseId;
  const availability = {available: 'Dostupné', withdrawn: 'Stažené z nabídky', missing: 'Soubor chybí', size_mismatch: 'Nesouhlasí velikost', sha256_mismatch: 'Nesouhlasí SHA-256', unsafe_path: 'Neplatná cesta', invalid: 'Neplatný soubor', unreadable: 'Soubor nelze číst'};
  let nextCursor = null;
  let releases = [];
  const badge = r => `<span class="badge ${r.available ? 'good' : 'bad'}">${esc(availability[r.availability] || r.availability)}</span>`;
  function renderList() {
    const target = document.querySelector('#release-list');
    if (!releases.length) {
      target.innerHTML = '<p class="empty">Žádná vydání neodpovídají filtru. Nové vydání můžete nahrát níže.</p>';
      return;
    }
    target.innerHTML = `<div class="table-wrap"><table><thead><tr><th>Produkt / verze</th><th>Build</th><th>Hardware / čip</th><th>Velikost</th><th>Dostupnost</th><th>Vytvořeno</th></tr></thead><tbody>${releases.map(r => `<tr><td><a href="/admin/releases/${encodeURIComponent(r.id)}">${esc(r.product)} · ${esc(r.version)}</a></td><td>${esc(r.build)}</td><td>${esc(r.hardware_revision)} / ${esc(r.chip)}</td><td>${esc(bytes(r.size))}</td><td>${badge(r)}</td><td>${esc(localTime(r.created_at))}</td></tr>`).join('')}</tbody></table></div>`;
  }
  async function loadList(append = false) {
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(document.querySelector('#release-filters'))) if (value) params.set(key, value);
    if (append && nextCursor) params.set('cursor', nextCursor);
    const data = await api(`/releases?${params}`);
    releases = append ? [...releases, ...data.items] : data.items;
    nextCursor = data.next_cursor;
    renderList();
    document.querySelector('#release-more').hidden = !nextCursor;
  }
  function renderDetail(r) {
    const fields = [
      ['ID vydání', r.id], ['Produkt', r.product], ['Verze', r.version], ['Build', r.build],
      ['Velikost', bytes(r.size)], ['SHA-256', r.sha256],
      ['Revize hardwaru', r.hardware_revision], ['Čip', r.chip], ['Rozložení OTA', r.ota_layout],
      ['Profil podpisu', r.signing_profile], ['Vytvořeno', localTime(r.created_at)],
    ];
    fields.push(['Poslední audit', localTime(r.integrity_checked_at)],
      ['Integrita', availability[r.integrity_status] || (r.integrity_status === 'ok' ? 'Ověřeno' : 'Neověřeno')]);
    if (r.withdrawn_at) fields.push(['Staženo z nabídky', localTime(r.withdrawn_at)]);
    const meta = r.image_metadata;
    const labels = {chip:'čip',version:'verze',product:'produkt',hardware_revision:'revize hardwaru',ota_layout:'rozložení OTA',signing_profile:'profil podpisu',build:'build'};
    let provenance = '<p class="muted">U tohoto staršího vydání není původ metadat zaznamenán.</p>';
    if (meta) {
      provenance = `<p>Ověřeno z obrazu: ${esc(Object.entries(meta.verified || {}).map(([k,v]) => `${labels[k] || k}: ${v}`).join(', ') || 'neuvedeno')}.</p><p>Deklarováno správcem: ${esc((meta.declared || []).map(k => labels[k] || k).join(', ') || 'neuvedeno')}.</p><p>Ověření důvěryhodnosti podpisu provádí stanice.</p>`;
    }
    document.querySelector('#release-summary').innerHTML = `<div class="card"><div class="page-head"><h2>${esc(r.product)} · ${esc(r.version)}</h2>${badge(r)}</div><dl class="grid">${fields.map(([name,value]) => `<div><dt class="muted">${esc(name)}</dt><dd class="mono">${esc(value)}</dd></div>`).join('')}</dl><h3>Původ metadat</h3>${provenance}<p class="muted">Kompatibilita vyžaduje shodu produktu, revize hardwaru, čipu, rozložení OTA a profilu podpisu. Další podmínky stanice se ověřují při výběru nasazení.</p>${r.available ? `<a class="button" href="/admin/deployments?release_id=${encodeURIComponent(r.id)}">Přiřadit stanici</a>` : '<p class="muted">Toto vydání nelze přiřadit, protože není dostupné pro distribuci.</p>'}</div>`;
    document.querySelector('#release-notes').elements.notes.value = r.notes;
    document.querySelector('#release-detail-actions').hidden = false;
    document.querySelector('#withdraw-section').hidden = r.state === 'withdrawn';
  }
  document.querySelector('#release-filters').addEventListener('submit', event => {
    event.preventDefault();
    run(event.currentTarget, () => loadList());
  });
  document.querySelector('#release-more').addEventListener('click', event => run(event.currentTarget, () => loadList(true)));
  document.querySelector('#release-upload').addEventListener('submit', event => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form, async () => {
      const values = new FormData(form);
      const metadata = {};
      for (const [key, value] of values) if (key !== 'file') metadata[key] = key === 'build' ? Number(value) : value;
      const body = new FormData();
      body.append('file', values.get('file'));
      body.append('metadata', JSON.stringify(metadata));
      const uploaded = await api('/releases', {method:'POST', body});
      // Navigation after success means refresh only repeats a GET.
      window.location.assign(`/admin/releases/${encodeURIComponent(uploaded.id)}`);
    });
  });
  document.querySelector('#release-notes').addEventListener('submit', event => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form, async () => {
      renderDetail(await api(`/releases/${encodeURIComponent(releaseId)}`, {method:'PATCH', body:{notes:form.elements.notes.value}}));
      notify('Poznámky byly uloženy.');
    });
  });
  document.querySelector('#release-withdraw').addEventListener('submit', event => {
    event.preventDefault();
    const form = event.currentTarget;
    run(form, async () => {
      const reason = form.elements.reason.value.trim();
      if (!reason) throw new Error('Vyplňte důvod stažení.');
      renderDetail(await api(`/releases/${encodeURIComponent(releaseId)}/withdraw`, {method:'POST', body:{reason}}));
      form.reset();
      notify('Vydání bylo staženo z nabídky.');
    });
  });
  const initialLoad = releaseId ? api(`/releases/${encodeURIComponent(releaseId)}`).then(renderDetail) : loadList();
  initialLoad.catch(error => {
    const target = document.querySelector(releaseId ? '#release-summary' : '#release-list');
    target.innerHTML = '<p class="empty">Data se nepodařilo načíst. Obnovte stránku a zkuste to znovu.</p>';
    notify(error.message, true);
  });
})();
