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
