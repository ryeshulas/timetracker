// Live timer clocks, timer buttons and Kanban drag-and-drop.
(function(){
  const pad = n => String(n).padStart(2,'0');
  const fmt = s => { s = Math.max(0, Math.floor(s)); return Math.floor(s/3600)+':'+pad(Math.floor(s%3600/60))+':'+pad(s%60); };
  const loadedAt = Date.now();
  function tick(){
    document.querySelectorAll('[data-elapsed]').forEach(el => {
      const base = parseInt(el.dataset.elapsed,10);
      const running = el.dataset.running === '1';
      el.textContent = fmt(base + (running ? (Date.now()-loadedAt)/1000 : 0));
    });
  }
  setInterval(tick, 1000); tick();

  // Timer buttons: <button data-timer="start" data-task="5" [data-minutes="15"]>
  document.addEventListener('click', async e => {
    const b = e.target.closest('[data-timer]');
    if(!b) return;
    e.preventDefault();
    const action = b.dataset.timer, task = b.dataset.task;
    let url = `/timer/${task}/${action}`;
    if(b.dataset.minutes) url += `?minutes=${b.dataset.minutes}`;
    b.disabled = true;
    const r = await fetch(url, {method:'POST', headers:{'X-Requested-With':'fetch'}});
    if(r.ok){ location.reload(); } else { b.disabled = false; b.textContent = 'Error - reload'; }
  });

  // Kanban drag and drop
  let dragged = null;
  document.querySelectorAll('.kcard[draggable]').forEach(c => {
    c.addEventListener('dragstart', () => { dragged = c; c.classList.add('dragging'); });
    c.addEventListener('dragend', () => { c.classList.remove('dragging'); dragged = null; });
  });
  document.querySelectorAll('.col[data-status]').forEach(col => {
    col.addEventListener('dragover', e => {
      if(!dragged) return; e.preventDefault(); col.classList.add('over');
      const after = [...col.querySelectorAll('.kcard:not(.dragging)')].find(k => {
        const r = k.getBoundingClientRect(); return e.clientY < r.top + r.height/2; });
      const list = col.querySelector('.cards');
      after ? list.insertBefore(dragged, after) : list.appendChild(dragged);
    });
    col.addEventListener('dragleave', () => col.classList.remove('over'));
    col.addEventListener('drop', async e => {
      e.preventDefault(); col.classList.remove('over'); if(!dragged) return;
      const order = [...col.querySelectorAll('.kcard')].map(k => k.dataset.id);
      await fetch(`/tasks/${dragged.dataset.id}/move`, {method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({status: col.dataset.status, order})});
      col.querySelectorAll('.count').forEach(x => x.textContent = order.length);
    });
  });

  // Repeating form rows (phones, emails, invoice lines)
  document.addEventListener('click', e => {
    const add = e.target.closest('[data-add-row]');
    if(add){
      e.preventDefault();
      const tpl = document.getElementById(add.dataset.addRow);
      const target = document.getElementById(add.dataset.target);
      const node = tpl.content.cloneNode(true);
      const idx = target.querySelectorAll('[data-row]').length;
      node.querySelectorAll('[data-idx]').forEach(el => el.value = idx);
      target.appendChild(node);
    }
    const rm = e.target.closest('[data-remove-row]');
    if(rm){ e.preventDefault(); rm.closest('[data-row]').remove(); }
  });

  // Confirm dangerous actions (in-page, no browser dialogs)
  document.addEventListener('submit', e => {
    const f = e.target;
    if(f.dataset.confirm && !f.dataset.confirmed){
      e.preventDefault();
      const btn = f.querySelector('button[type=submit],button:not([type])');
      if(btn && !btn.dataset.armed){ btn.dataset.armed='1'; btn.dataset.orig=btn.textContent; btn.textContent=f.dataset.confirm; btn.classList.add('danger');
        setTimeout(()=>{ if(btn.dataset.armed){ btn.textContent=btn.dataset.orig; delete btn.dataset.armed; } }, 4000); }
      else { f.dataset.confirmed='1'; f.submit(); }
    }
  });

  // invoice wizard: select all
  document.querySelectorAll('[data-check-all]').forEach(cb => cb.addEventListener('change', () => {
    document.querySelectorAll(`input[name="${cb.dataset.checkAll}"]`).forEach(x => x.checked = cb.checked);
  }));
})();
// keep "primary email" radio values in step with row order
document.addEventListener('submit', e => {
  const box = e.target.querySelector('#emails');
  if(box) box.querySelectorAll('[data-row]').forEach((row,i) => { const r=row.querySelector('input[type=radio]'); if(r) r.value=i; });
}, true);
// Format US phone numbers as you type: (555) 555-1234 x 123
function formatPhone(v){
  if(!v || v.trim().startsWith('+')) return v;
  const parts = v.split(/\s*(?:x|ext\.?|extension|#)\s*/i);
  let d = parts[0].replace(/\D/g,''), ext = parts.length > 1 ? parts.slice(1).join('').replace(/\D/g,'') : '';
  if(d.length === 11 && d[0] === '1') d = d.slice(1);
  if(d.length > 10 && !ext){ ext = d.slice(10); d = d.slice(0,10); }
  if(d.length < 4) return d + (ext ? ' x ' + ext : '');
  let out = d.length <= 6 ? `(${d.slice(0,3)}) ${d.slice(3)}` : `(${d.slice(0,3)}) ${d.slice(3,6)}-${d.slice(6)}`;
  return out + ((ext || /x\s*$/i.test(v)) ? ' x ' + ext : '');
}
document.addEventListener('input', e => {
  if(e.target.matches('input[name=phone]')){
    const el = e.target, before = el.value, f = formatPhone(before);
    if(f !== before && !(e.inputType || '').startsWith('delete')) el.value = f;
  }
});
document.addEventListener('blur', e => { if(e.target.matches && e.target.matches('input[name=phone]')) e.target.value = formatPhone(e.target.value); }, true);
// Edit a task's note right on its Kanban card
document.addEventListener('click', e => {
  const n = e.target.closest('.note[data-note-for]');
  if(!n || n.dataset.editing) return;
  n.dataset.editing = '1';
  const card = n.closest('.kcard'); if(card) card.draggable = false;
  const id = n.dataset.noteFor, empty = n.classList.contains('empty'), old = empty ? '' : n.textContent;
  const box = document.createElement('div');
  box.innerHTML = '<textarea></textarea><div style="display:flex;gap:4px;margin-top:4px"><button class="sm primary" data-act="save">Save</button><button class="sm" data-act="cancel">Cancel</button></div>';
  const ta = box.querySelector('textarea'); ta.value = old;
  n.replaceWith(box); ta.focus();
  const done = text => {
    const nn = document.createElement('div');
    nn.className = 'note' + (text ? '' : ' empty'); nn.dataset.noteFor = id; nn.title = 'Click to add or edit the note';
    nn.textContent = text || '+ Add a note';
    box.replaceWith(nn); if(card) card.draggable = true;
  };
  box.addEventListener('click', async ev => {
    const act = ev.target.dataset.act; if(!act) return; ev.preventDefault();
    if(act === 'cancel') return done(old);
    const r = await fetch(`/tasks/${id}/note`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({notes: ta.value})});
    if(r.ok){ done((await r.json()).notes); } else { ev.target.textContent = 'Error - retry'; }
  });
  ta.addEventListener('keydown', ev => { if(ev.key === 'Escape') done(old); if(ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) box.querySelector('[data-act=save]').click(); });
});
// Picking a From date fills To with the last day of that month (still editable)
document.addEventListener('change', e => {
  if(!e.target.matches('[data-month-start]') || !e.target.value) return;
  const end = e.target.form && e.target.form.querySelector('[data-month-end]');
  if(!end) return;
  const [y, m] = e.target.value.split('-').map(Number);
  const last = new Date(y, m, 0).getDate();
  end.value = `${y}-${String(m).padStart(2,'0')}-${String(last).padStart(2,'0')}`;
});
// keep the "All" box in step with the individual task boxes
document.addEventListener('change', e => {
  const list = e.target.closest('.checkdrop-list'); if(!list) return;
  const boxes = [...list.querySelectorAll('input[name=task_id]')];
  const all = list.querySelector('[data-check-all]');
  if(all && e.target !== all) all.checked = boxes.every(b => b.checked);
  const sum = list.closest('details').querySelector('summary'), n = boxes.filter(b => b.checked).length;
  sum.textContent = (n === boxes.length || n === 0) ? 'All tasks' : `${n} of ${boxes.length} tasks`;
});
// close the task dropdown when clicking elsewhere
document.addEventListener('click', e => {
  document.querySelectorAll('details.checkdrop[open]').forEach(d => { if(!d.contains(e.target)) d.open = false; });
});
// show only the repeat options that fit the chosen kind
(function(){
  const sel = document.getElementById('recur_type'); if(!sel) return;
  const sync = () => document.querySelectorAll('.recur-opt').forEach(el => el.style.display = el.dataset.for === sel.value ? '' : 'none');
  sel.addEventListener('change', sync); sync();
})();
// Checkboxes that switch a page option in the address, e.g. "Show all completed"
document.addEventListener('change', e => {
  const name = e.target.dataset && e.target.dataset.toggleParam;
  if(!name) return;
  const u = new window.URL(window.location.href);
  if(e.target.checked) u.searchParams.set(name, '1'); else u.searchParams.delete(name);
  window.location.href = u.toString();
});
// buttons that must not be pressed twice (e.g. Send now)
document.addEventListener('submit', e => {
  const b = e.target.querySelector('button[data-once]');
  if(b){ setTimeout(() => { b.disabled = true; b.textContent = 'Sending…'; }, 0); }
});
// New invoice: expected amount, worked out the same way the invoice is made
(function(){
  const f = document.getElementById('newinv'); if(!f) return;
  const rate = parseFloat(f.dataset.rate) || 0, step = parseInt(f.dataset.step) || 0;
  const body = document.getElementById('expected-lines'), totalEl = document.getElementById('expected-total');
  const money = v => '$' + v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const r2 = v => Math.round((v + Number.EPSILON) * 100) / 100;
  const hrs = secs => { let m = secs / 60; if(step > 0) m = Math.ceil(Math.round(m * 1e6) / 1e6 / step) * step; return r2(m / 60); };
  function calc(){
    const groups = new Map();
    f.querySelectorAll('input[name=entry_id]:checked').forEach(c => {
      const name = (c.dataset.task || '').trim(), r = parseFloat(c.dataset.rate || rate) || 0;
      const key = name.replace(/\s+/g, ' ').toLowerCase() + '|' + r;
      const g = groups.get(key) || {name, secs: 0, rate: r}; g.secs += parseInt(c.dataset.secs) || 0; groups.set(key, g);
    });
    const lines = [];
    const fee = f.querySelector('[name=include_fee]');
    if(fee && fee.checked){ const amt = parseFloat(f.querySelector('[name=fixed_fee]').value) || 0;
      if(amt) lines.push([f.querySelector('[name=fee_label]').value || 'Fee', '', '', amt]); }
    groups.forEach(g => { const h = hrs(g.secs); lines.push([g.name, h.toFixed(2), money(g.rate), r2(h * g.rate)]); });
    let exp = 0; f.querySelectorAll('input[name=expense_id]:checked').forEach(c => exp += parseFloat(c.dataset.amount) || 0);
    if(exp) lines.push(['Expenses', '', '', r2(exp)]);
    body.textContent = '';
    lines.forEach(l => { const tr = document.createElement('tr');
      [l[0], l[1], l[2], money(l[3])].forEach((v, i) => { const td = document.createElement('td'); td.textContent = v; if(i) td.className = 'num'; tr.appendChild(td); });
      body.appendChild(tr); });
    if(!lines.length){ const tr = document.createElement('tr'), td = document.createElement('td'); td.colSpan = 4; td.className = 'muted'; td.textContent = 'Nothing ticked yet.'; tr.appendChild(td); body.appendChild(tr); }
    totalEl.textContent = money(r2(lines.reduce((s, l) => s + l[3], 0)));
  }
  f.addEventListener('change', calc); f.addEventListener('input', calc); calc();
})();
// New invoice: "Last month" / "This month" fill both dates and show the entries
document.addEventListener('click', e => {
  const b = e.target.closest('[data-range-from]'); if(!b) return;
  const f = b.closest('form');
  f.querySelector('[name=date_from]').value = b.dataset.rangeFrom;
  f.querySelector('[name=date_to]').value = b.dataset.rangeTo;
  f.submit();
});
// phone menu
document.addEventListener('click', e => {
  const b = e.target.closest('[data-menu]'); if(!b) return;
  const h = b.closest('header'); const open = h.classList.toggle('open');
  b.setAttribute('aria-expanded', open ? 'true' : 'false'); b.textContent = open ? '✕' : '☰';
});
// phones and tablets can't drag cards: a small "Move" list on each card does the same
document.addEventListener('change', async e => {
  const sel = e.target.closest('[data-move]'); if(!sel) return;
  sel.disabled = true;
  const r = await fetch(`/tasks/${sel.dataset.move}/move`, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({status: sel.value, order: []})});
  if(r.ok) window.location.reload(); else { sel.disabled = false; sel.style.borderColor = '#b42318'; sel.title = 'Could not move the task. Try again.'; }
});
// Dashboard: project this month's total with extra hours you still expect to work (remembered per project)
function projCalc(d){
  const input = d.querySelector('.proj-extra'); if(!input) return;
  const base = parseFloat(d.dataset.amount) || 0, hours = parseFloat(d.dataset.hours) || 0, rate = parseFloat(d.dataset.rate) || 0;
  const money = v => '$' + v.toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const extra = Math.max(0, parseFloat(String(input.value).replace(',', '.')) || 0);
  const extraAmt = Math.round(extra * rate * 100) / 100;
  d.querySelector('.proj-extra-h').textContent = extra.toFixed(2) + ' h';
  d.querySelector('.proj-extra-amt').textContent = money(extraAmt);
  d.querySelector('.proj-hours').textContent = (hours + extra).toFixed(2) + ' h';
  d.querySelector('.proj-amount').textContent = money(Math.round((base + extraAmt) * 100) / 100);
  const sum = d.querySelector('.proj-sum'), label = d.querySelector('.proj-label');
  const modeEl = d.querySelector('.proj-mode:checked'), mode = modeEl ? modeEl.value : 'total';
  if(sum) sum.textContent = mode === 'extra' ? extra.toFixed(2) + ' h · ' + money(extraAmt)
                                             : (hours + extra).toFixed(2) + ' h · ' + money(Math.round((base + extraAmt) * 100) / 100);
  if(label) label.textContent = mode === 'extra' ? label.dataset.extra : label.dataset.total;
  try { localStorage.setItem('proj-mode-' + d.dataset.pid, mode); } catch(_) {}
  try { const key = 'proj-extra-' + d.dataset.pid + '-' + d.dataset.reset; if(input.value) localStorage.setItem(key, input.value); else localStorage.removeItem(key); } catch(_) {}
}
['input', 'change', 'keyup'].forEach(ev => document.addEventListener(ev, e => {
  if(!e.target.classList || !(e.target.classList.contains('proj-extra') || e.target.classList.contains('proj-mode'))) return;
  const d = e.target.closest('details.projection'); if(d) projCalc(d);
}));
document.querySelectorAll('details.projection').forEach(d => {
  try {
    // forget expected hours from an earlier month or from before the latest invoice was made
    Object.keys(localStorage).filter(k => k.startsWith('proj-extra-' + d.dataset.pid + '-') && k !== 'proj-extra-' + d.dataset.pid + '-' + d.dataset.reset
      || k === 'proj-extra-' + d.dataset.pid).forEach(k => localStorage.removeItem(k));
  } catch(_) {}
  try { const m = localStorage.getItem('proj-mode-' + d.dataset.pid); const r = m && d.querySelector(`.proj-mode[value="${m}"]`); if(r) r.checked = true; } catch(_) {}
  try { const saved = localStorage.getItem('proj-extra-' + d.dataset.pid + '-' + d.dataset.reset); if(saved){ d.querySelector('.proj-extra').value = saved; } } catch(_) {}
  projCalc(d);
});
// Links marked data-popup open in their own small window that can be moved around, so this page stays in view.
// Phones and tablets have no movable windows, so there the link opens as a normal page.
document.addEventListener('click', e => {
  if(e.target.closest('[data-close-window]')){ e.preventDefault(); window.close(); return; }
  const a = e.target.closest('a[data-popup]');
  if(!a || e.ctrlKey || e.metaKey || e.shiftKey || window.matchMedia('(pointer: coarse)').matches) return;
  const w = 500, h = 560;
  const left = Math.max(0, Math.round(window.screenX + window.outerWidth - w - 40)), top = Math.max(0, Math.round(window.screenY + 120));
  const win = window.open(a.href + '&popup=1', a.dataset.popup, `popup,width=${w},height=${h},left=${left},top=${top}`);
  if(win){ e.preventDefault(); win.focus(); }  // if the browser blocks it, the link opens the page instead
});
// New time entry: enter an end time or a total and the other one is worked out from the start time
document.querySelectorAll('form[data-all-times]').forEach(f => {
  const start = f.elements.start_time, end = f.elements.end_time, total = f.elements.total;
  const mins = v => { const [h, m] = v.split(':').map(Number); return h * 60 + m; };
  const pad = n => String(n).padStart(2, '0');
  const parse = v => {  // same formats the app reads: 1:30, 1.5, 2h, 90m; null if it can't be read
    v = v.trim().toLowerCase(); let m;
    if((m = v.match(/^(\d*):(\d*)$/))) return Number(m[1]) * 60 + Number(m[2]);
    if((m = v.match(/^(\d+\.?\d*|\.\d+)(h|m)?$/))) return Math.round(Number(m[1]) * (m[2] === 'm' ? 1 : 60));
    return null;
  };
  let typed = !end.value && total.value ? total : end;  // the one entered by hand; the other follows it
  const sync = () => {
    const t = total.value.trim() ? parse(total.value) : null;
    if(typed === end){
      if(start.value && end.value){ const d = (mins(end.value) - mins(start.value) + 1440) % 1440; total.value = Math.floor(d / 60) + ':' + pad(d % 60); }
      else total.value = '';
    } else if(start.value && t > 0 && t < 1440){ const e = (mins(start.value) + t) % 1440; end.value = pad(Math.floor(e / 60)) + ':' + pad(e % 60); }
    else end.value = '';
    const now = total.value.trim() ? parse(total.value) : 0;
    total.setCustomValidity(!start.value ? '' : !total.value.trim() ? 'Enter an end time or a total time.'
      : now === null ? 'Use h:mm, like 1:30.' : now <= 0 || now >= 1440 ? 'The total must be more than 0:00 and less than 24 hours.' : '');
  };
  f.addEventListener('input', e => {
    if(e.target === end || e.target === total) typed = e.target;
    if(e.target === start || e.target === end || e.target === total) sync();
  });
  sync();
});
