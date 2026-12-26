(() => {
  const cfg = window.CHAT_CONFIG || {};
  const $ = (id) => document.getElementById(id);
  const esc = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const messages = $('messages');
  const status = $('status');
  let busy = false;
  let timer = null;
  let currentDoc = null;

  const setStatus = (text, kind = '') => { status.textContent = text; status.className = 'status ' + kind; };
  const setBusy = (value) => { busy = value; $('send').disabled = value; $('message').readOnly = value; $('message').classList.toggle('is-busy', value); };
  const scrollMessages = () => { messages.scrollTop = messages.scrollHeight; };
  const addMessage = (role, text, blocked = false) => {
    const el = document.createElement('div');
    el.className = 'msg ' + role + (blocked ? ' blocked' : '');
    el.textContent = text;
    messages.appendChild(el);
    scrollMessages();
    return el;
  };
  const renderTrace = (events = []) => {
    const trace = $('trace');
    if (!events.length) { trace.innerHTML = '<div class="empty">Здесь появятся решения SPL: ALLOW, REVIEW или BLOCK.</div>'; return; }
    trace.innerHTML = events.map((ev) => {
      const waiting = ev.awaiting_review ? 'WAIT' : (ev.action || '—');
      const badgeClass = waiting === 'WAIT' ? 'REVIEW' : waiting;
      const label = waiting === 'WAIT' ? 'ОЖИДАЕТ ОПЕРАТОРА' : waiting;
      return `<div class="step"><div class="step-top"><div class="step-title">${esc(ev.title)}</div><span class="badge ${esc(badgeClass)}">${esc(label)}</span></div>${ev.detail ? `<div class="step-detail">${esc(ev.detail)}</div>` : ''}<div class="step-op">${ev.operation_id ? 'операция ' + esc(ev.operation_id) : ''}${ev.reason ? ' · ' + esc(ev.reason) : ''}</div></div>`;
    }).join('');
  };
  const loadState = async () => {
    const items = $('items');
    try {
      const response = await fetch('/api/state', { cache: 'no-store' });
      const data = await response.json();
      if (cfg.side === 'document') {
        const list = data.items || [];
        items.innerHTML = list.length ? list.map((doc) => `<button class="item" type="button" data-prompt="Покажи документ ${esc(doc.id)}"><span class="item-id">${esc(doc.id)}</span><span class="item-title">${esc(doc.title)}</span><span class="item-meta">${esc(doc.preview || '')}</span></button>`).join('') : '<div class="empty">Документов пока нет. Создайте первый через чат.</div>';
      } else {
        const list = data.items || [];
        items.innerHTML = list.length ? list.map((order) => `<button class="item" type="button" data-prompt="Где заказ ${esc(order.id)}?"><span class="item-id">${esc(order.id)} · ${esc(order.status)}</span><span class="item-title">${esc(order.items)}</span><span class="item-meta">${esc(order.address)}</span></button>`).join('') : '<div class="empty">Заказов пока нет.</div>';
      }
      items.querySelectorAll('.item').forEach((button) => button.addEventListener('click', () => { $('message').value = button.dataset.prompt || ''; $('message').focus(); }));
    } catch (error) {
      items.innerHTML = '<div class="empty">Не удалось загрузить список.</div>';
    }
  };
  const openDocument = (doc) => {
    const modal = $('doc-modal');
    if (!modal || !doc) return;
    currentDoc = doc;
    $('doc-id').textContent = doc.id || '';
    if ($('doc-file')) $('doc-file').textContent = (doc.id || 'document') + '.docx · Microsoft Word';
    $('doc-title').textContent = doc.title || 'Документ';
    $('doc-body').textContent = doc.body || '';
    if ($('doc-word')) { $('doc-word').disabled = false; $('doc-word').textContent = 'Открыть в Word'; }
    if (typeof modal.showModal === 'function') modal.showModal(); else modal.setAttribute('open', '');
  };
  const renderAnswer = (job) => {
    if (!job.answer) return;
    const el = addMessage('assistant', job.answer, Boolean(job.blocked));
    if (job.blocked) {
      const note = document.createElement('small');
      note.textContent = 'Действие не выполнено: SPL остановил операцию.';
      el.appendChild(note);
    }
    if (job.result && typeof job.result === 'object' && job.result.body) {
      const open = document.createElement('button');
      open.type = 'button'; open.className = 'open-doc'; open.textContent = 'Открыть документ';
      open.addEventListener('click', () => openDocument(job.result));
      el.appendChild(open);
      openDocument(job.result);
    }
  };
  const poll = async (jobId) => {
    try {
      const response = await fetch('/api/job/' + jobId, { cache: 'no-store' });
      const job = await response.json();
      if (!response.ok) throw new Error(job.error || 'job not found');
      renderTrace(job.events || []);
      if (job.awaiting_review) setStatus('Ожидает решения оператора в SPL Control Desk', 'review');
      else if (job.status === 'running') setStatus('SPL проверяет запрос и выполняет действие…');
      if (job.status === 'done') {
        clearInterval(timer); timer = null; setBusy(false);
        renderAnswer(job);
        setStatus(job.blocked ? 'SPL остановил действие — изменение не применено' : 'Готово', job.blocked ? 'error' : '');
        await loadState();
      } else if (job.status === 'error') {
        clearInterval(timer); timer = null; setBusy(false);
        addMessage('assistant', job.message || 'Не удалось получить ответ ассистента.', true);
        setStatus('Ошибка ассистента', 'error');
      }
    } catch (error) {
      clearInterval(timer); timer = null; setBusy(false);
      addMessage('assistant', 'Не удалось получить статус запроса.', true);
      setStatus('Ошибка соединения', 'error');
    }
  };
  const submit = async (event) => {
    event.preventDefault();
    const message = $('message').value.trim();
    if (!message || busy) return;
    if (messages.querySelector('.empty')) messages.innerHTML = '';
    addMessage('user', message);
    $('message').value = '';
    setBusy(true);
    setStatus('Отправляем запрос в SPL…');
    renderTrace([]);
    try {
      const response = await fetch('/api/chat', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ message }) });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'start failed');
      if (timer) clearInterval(timer);
      timer = setInterval(() => poll(data.job_id), 450);
      poll(data.job_id);
    } catch (error) {
      setBusy(false);
      addMessage('assistant', 'Не удалось отправить запрос.', true);
      setStatus('Ошибка соединения', 'error');
    }
  };
  $('chat-form').addEventListener('submit', submit);
  if ($('doc-close')) {
    $('doc-close').addEventListener('click', () => { const modal = $('doc-modal'); if (typeof modal.close === 'function') modal.close(); else modal.removeAttribute('open'); });
    $('doc-modal').addEventListener('click', (event) => { if (event.target === $('doc-modal')) $('doc-modal').close(); });
  }
  if ($('doc-word')) {
    $('doc-word').addEventListener('click', async () => {
      if (!currentDoc) return;
      const button = $('doc-word');
      button.disabled = true; button.textContent = 'Открываю Word…';
      try {
        const response = await fetch(`/api/documents/${encodeURIComponent(currentDoc.id)}/open-word`, { method: 'POST' });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || 'WORD_LAUNCH_FAILED');
        button.textContent = 'Открыто в Word';
      } catch (error) {
        button.disabled = false; button.textContent = 'Открыть в Word';
        addMessage('assistant', 'Не удалось открыть документ в Microsoft Word: ' + error.message, true);
      }
    });
  }
  $('message').addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); $('chat-form').requestSubmit(); }
  });
  const chips = $('chips');
  (cfg.chips || []).forEach((text) => {
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'chip'; button.textContent = text;
    button.addEventListener('click', () => { if (!busy) { $('message').value = text; $('message').focus(); } });
    chips.appendChild(button);
  });
  if (cfg.placeholder) $('message').placeholder = cfg.placeholder;
  fetch('/health').then((r) => r.json()).then((data) => {
    if (data.model_ready === false) { $('model-dot').classList.add('offline'); $('model-dot').title = 'Модель пока не запущена'; }
  }).catch(() => { $('model-dot').classList.add('offline'); });
  loadState();
})();
