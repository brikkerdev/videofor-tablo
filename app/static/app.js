const { createApp, ref, computed, watch, onMounted, onUnmounted, nextTick, TransitionGroup } = Vue;

const API_KEY_LS = 'tablo_api_key';
(() => {
  const orig = window.fetch.bind(window);
  window.fetch = (input, init = {}) => {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.startsWith('/api/')) {
      const k = localStorage.getItem(API_KEY_LS);
      if (k) init = { ...init, headers: { ...(init.headers || {}), 'X-API-Key': k } };
    }
    return orig(input, init);
  };
})();

createApp({
  setup() {
    const UI_KEY    = 'tablo.editor.ui';
    const DRAFT_KEY = 'tablo.editor.draft';
    const LS = {
      get(key) {
        try { const v = localStorage.getItem(key); return v ? JSON.parse(v) : null; }
        catch { return null; }
      },
      set(key, val) {
        try { localStorage.setItem(key, JSON.stringify(val)); } catch {}
      },
      remove(key) {
        try { localStorage.removeItem(key); } catch {}
      },
    };
    const savedUI = LS.get(UI_KEY) || {};

    /* ── theme ── */
    const THEME_LS = 'tablo_theme';
    const initialTheme = (() => {
      const saved = localStorage.getItem(THEME_LS);
      if (saved === 'dark' || saved === 'light') return saved;
      return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    })();
    const theme = ref(initialTheme);
    const applyTheme = (t) => {
      document.documentElement.dataset.theme = t;
      localStorage.setItem(THEME_LS, t);
    };
    applyTheme(theme.value);
    const toggleTheme = () => {
      theme.value = theme.value === 'dark' ? 'light' : 'dark';
      applyTheme(theme.value);
    };

    /* ── state ── */
    const tab        = ref(savedUI.tab ?? 'overview');
    const cfg        = ref(null);
    const stateData  = ref(null);
    const status     = ref(null);
    const pushLog       = ref([]);
    const pushLogFilter = ref('');
    const pushLogPage   = ref(1);
    const pushLogPerPage = 20;
    const _TRIGGER_LABELS = {
      event:   'Событие',
      push:    'Вручную',
      config:  'Настройки',
      adjust:  'Коррекция',
      rollover: 'Смена дня',
      reload:  'Перезагрузка',
      startup: 'Запуск',
    };
    const triggerLabel = (t) => _TRIGGER_LABELS[t] || t || '—';
    const filteredPushLog = computed(() =>
      pushLogFilter.value ? pushLog.value.filter(e => e.trigger === pushLogFilter.value) : pushLog.value
    );
    const pushLogTotalPages = computed(() => Math.max(1, Math.ceil(filteredPushLog.value.length / pushLogPerPage)));
    const pagedPushLog = computed(() => {
      const p = pushLogPage.value;
      return filteredPushLog.value.slice((p - 1) * pushLogPerPage, p * pushLogPerPage);
    });
    const saving     = ref(false);
    const pushing    = ref(false);
    const clearing   = ref(false);
    const adjustStep = ref(savedUI.adjustStep ?? 10);
    const cvs        = ref(null);
    const hasDraft   = ref(false);
    let   baseline   = null;

    const dragIndex     = ref(null);
    const dragOverIndex = ref(null);
    const modalIndex    = ref(null);
    const eventModalOpen = ref(false);
    const catalog        = ref(null);
    const savingEvent    = ref(false);
    const createForm     = ref(null);
    const editForm       = ref(null);
    const bindForm       = ref(null);
    const confirmState   = ref(null);
    const connForm       = ref(null);
    const savingConn     = ref(false);

    /* ── computed: status ── */
    const connDot = computed(() => {
      if (!status.value) return 'dot-grey';
      if (!status.value.reachable) return 'dot-err';
      if (!status.value.connected) return 'dot-warn';
      return 'dot-ok';
    });
    const connLabel = computed(() => {
      if (!status.value) return 'Проверка...';
      if (!status.value.reachable) return 'Нет связи со шлюзом';
      if (!status.value.connected) return 'Шлюз доступен, матрица не подключена';
      return 'Подключено';
    });
    const statusDetail  = computed(() => status.value?.url || '');
    const lastPushLine  = computed(() => {
      const lp = status.value?.last_push;
      if (!lp?.at) return '';
      return lp.ok
        ? `Последняя доставка: OK в ${lp.at}`
        : `Последняя доставка: ОШИБКА в ${lp.at} - ${lp.error}`;
    });
    const deviceLabel = computed(() => {
      const d = cfg.value?.device;
      return d ? `${d.width} × ${d.height} px` : '';
    });

    const linesWithMeta = computed(() => {
      if (!cfg.value) return [];
      const byKey = {};
      (cfg.value.indicators || []).forEach(ind => { byKey[ind.key] = ind; });
      return (cfg.value.board.lines || []).map(ln => ({
        ...ln,
        display_name: byKey[ln.key]?.display_name || ln.key,
      }));
    });

    const modalLine = computed(() => {
      if (modalIndex.value === null) return {};
      return linesWithMeta.value[modalIndex.value] || {};
    });

    /* ── drag & drop ── */
    const onDragStart = (i, e) => {
      dragIndex.value = i;
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = 'move';
        const card = e.target.closest('.line-card');
        if (card) e.dataTransfer.setDragImage(card, 20, 20);
      }
    };
    const onDragOver = (i) => { dragOverIndex.value = i; };
    const onDragEnd  = () => { dragIndex.value = null; dragOverIndex.value = null; };
    const onDrop = (i) => {
      const from = dragIndex.value;
      dragIndex.value = null;
      dragOverIndex.value = null;
      if (from === null || from === i || !cfg.value) return;
      const lines = cfg.value.board.lines;
      const [moved] = lines.splice(from, 1);
      lines.splice(i, 0, moved);
    };

    /* ── line modal ── */
    const openLineModal  = (i) => { modalIndex.value = i; };
    const closeLineModal = () => { modalIndex.value = null; };

    /* ── confirm dialog ── */
    const askConfirm = (opts) => new Promise((resolve) => {
      confirmState.value = {
        title: opts.title || 'Подтверждение',
        message: opts.message || '',
        confirmLabel: opts.confirmLabel || 'Подтвердить',
        danger: opts.danger !== false,
        resolve,
      };
    });
    const _confirmResolve = (val) => {
      const st = confirmState.value;
      confirmState.value = null;
      if (st) st.resolve(val);
    };
    const confirmYes = () => _confirmResolve(true);
    const confirmNo  = () => _confirmResolve(false);

    /* ── indicator constructor ── */
    const slugify  = (s) => (s || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
    const opLabel  = (op) => ({ inc: '+', dec: '−', set: '=' }[op] || op);
    const indStatus = (ind) => (ind.enabled && ind.line_enabled) ? 'displayed' : 'hidden';

    const triggersByIndicator = computed(() => {
      const map = {};
      for (const ev of (catalog.value?.events || []))
        for (const m of ev.mappings)
          (map[m.indicator_key] = map[m.indicator_key] || []).push(
            { event_type: ev.event_type, op: m.op });
      return map;
    });
    const unmappedRequests = computed(() => catalog.value?.unmatched || []);
    const eventTypeList = computed(() =>
      (catalog.value?.events || []).map(e => e.event_type));

    const loadCatalog = async () => {
      try {
        const r = await fetch('/api/event-catalog');
        if (!r.ok) throw new Error(r.status === 401 ? 'неверный API-ключ' : 'HTTP ' + r.status);
        catalog.value = await r.json();
      } catch (e) { toast('err', 'Ошибка каталога: ' + e.message); }
    };
    const openEventModal = async () => {
      eventModalOpen.value = true;
      catalog.value = null;
      createForm.value = null;
      bindForm.value = null;
      await loadCatalog();
    };
    const closeEventModal = () => {
      eventModalOpen.value = false;
      createForm.value = null;
      bindForm.value = null;
    };

    const refreshAll = async () => {
      await loadCatalog();
      if (cfg.value && catalog.value) {
        cfg.value.indicators = catalog.value.indicators
          .filter(ind => ind.enabled)
          .map(({key, display_name}) => ({key, display_name}));
      }
      await loadState();
      if (tab.value === 'overview') await loadPreview();
    };

    const _post = async (url, body) => {
      const r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!r.ok) {
        let msg = 'HTTP ' + r.status;
        try { msg = (await r.json()).message || msg; } catch {}
        throw new Error(msg);
      }
    };

    const openCreate = (ev) => {
      createForm.value = {
        display_name: ev ? ev.event_type : '',
        key: ev ? slugify(ev.event_type) : '',
        kind: 'daily',
        event_type: ev ? ev.event_type : '',
        checkpoint: ev ? (ev.checkpoint || '') : '',
        op: 'inc',
      };
      bindForm.value = null;
      editForm.value = null;
    };
    const newIndicatorCard = ref(null);
    const newIndicatorName = ref(null);
    const editName = ref(null);
    const startNewIndicator = async () => {
      if (!createForm.value) openCreate();
      await nextTick();
      newIndicatorCard.value?.scrollIntoView({behavior: 'smooth', block: 'center'});
      newIndicatorName.value?.focus({preventScroll: true});
    };
    const editIndicator = async ind => {
      openEdit(ind);
      await nextTick();
      const input = Array.isArray(editName.value) ? editName.value[0] : editName.value;
      input?.focus();
      input?.select();
    };
    const submitCreate = async () => {
      const f = createForm.value;
      if (!f || !f.display_name?.trim() || savingEvent.value) return;
      savingEvent.value = true;
      try {
        const randomPart = Array.from(crypto.getRandomValues(new Uint32Array(2)),
          value => value.toString(16).padStart(8, '0')).join('');
        const body = { key: 'indicator_' + randomPart, display_name: f.display_name.trim(), kind: f.kind };
        if (f.event_type) body.rule = { event_type: f.event_type, checkpoint: f.checkpoint || null, op: f.op };
        await _post('/api/indicators', body);
        toast('ok', 'Показатель создан');
        createForm.value = null;
        await refreshAll();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
      finally { savingEvent.value = false; }
    };

    const openEdit = (ind) => {
      editForm.value = {
        key: ind.key,
        display_name: ind.display_name,
        kind: ind.kind,
        sort_order: ind.sort_order,
        enabled: ind.enabled,
      };
      createForm.value = null;
      bindForm.value = null;
    };
    const submitEdit = async () => {
      const f = editForm.value;
      if (!f || !f.display_name?.trim() || savingEvent.value) { toast('err', 'Укажите название'); return; }
      savingEvent.value = true;
      try {
        const r = await fetch('/api/indicators/' + encodeURIComponent(f.key), {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            display_name: f.display_name.trim(),
            kind: f.kind,
            sort_order: Number(f.sort_order),
            enabled: f.enabled,
          }),
        });
        if (!r.ok) {
          let msg = 'HTTP ' + r.status;
          try { msg = (await r.json()).message || msg; } catch {}
          throw new Error(msg);
        }
        toast('ok', 'Показатель изменён');
        editForm.value = null;
        await refreshAll();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
      finally { savingEvent.value = false; }
    };

    const openTrigger = (ind) => {
      bindForm.value = { indicator_key: ind.key, indicator_locked: true,
                         event_type: '', event_locked: false, op: 'inc' };
      createForm.value = null;
      editForm.value = null;
    };
    const openBind = (ev) => {
      bindForm.value = { indicator_key: catalog.value?.indicators[0]?.key || '', indicator_locked: false,
                         event_type: ev.event_type, event_locked: true, checkpoint: ev.checkpoint || '', op: 'inc' };
      createForm.value = null;
      editForm.value = null;
    };
    const unmatchedForm = ref(null);
    const metricValue = key => stateData.value?.indicators?.find(item => item.key === key)?.value ?? '—';
    const ruleText = op => ({inc:'Прибавить значение события', dec:'Вычесть значение события', set:'Установить значение события'}[op] || op);
    const ruleExample = (key, op) => {
      const current = metricValue(key);
      if (current === '—') return 'Результат зависит от текущего значения и поля value в событии.';
      const result = op === 'inc' ? current + 1 : op === 'dec' ? Math.max(0, current - 1) : 1;
      return `Например, при value = 1: ${current} → ${result}`;
    };
    const refreshMetrics = async () => { await Promise.all([loadCatalog(), loadState()]); };
    const openUnmatched = event => {
      unmatchedForm.value = {
        event_type: event.event_type, indicator_key: '', op: 'inc',
      };
      bindForm.value = null;
    };
    const confirmReplacement = async (eventType, indicatorKey) => {
      const existing = (triggersByIndicator.value[indicatorKey] || []).find(rule => rule.event_type === eventType);
      if (!existing) return true;
      return askConfirm({
        title: 'Заменить правило?',
        message: `Для события «${eventType}» уже настроено правило этого показателя. Новое правило заменит его.`,
        confirmLabel: 'Заменить', danger: false,
      });
    };
    const submitUnmatched = async () => {
      const form = unmatchedForm.value;
      if (!form || !form.indicator_key || !await confirmReplacement(form.event_type, form.indicator_key)) return;
      savingEvent.value = true;
      try {
        await _post('/api/event-rules', {
          event_type: form.event_type, indicator_key: form.indicator_key,
          op: form.op,
        });
        const query = new URLSearchParams({event_type: form.event_type});
        const response = await fetch('/api/unmatched-events?' + query, {method:'DELETE'});
        if (!response.ok) throw new Error('Правило сохранено, но запись события не удалена');
        unmatchedForm.value = null;
        await refreshMetrics();
        toast('ok', 'Правило сохранено');
      } catch (error) { toast('err', 'Ошибка: ' + error.message); }
      finally { savingEvent.value = false; }
    };

    const submitBind = async () => {
      const f = bindForm.value;
      if (!f || !f.event_type || !f.indicator_key) { toast('err', 'Укажите показатель и тип события'); return; }
      if (!await confirmReplacement(f.event_type, f.indicator_key)) return;
      savingEvent.value = true;
      try {
        await _post('/api/event-rules', { event_type: f.event_type, indicator_key: f.indicator_key, op: f.op });
        toast('ok', 'Запрос привязан');
        bindForm.value = null;
        await refreshAll();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
      finally { savingEvent.value = false; }
    };

    const detachRule = async (event_type, indicator_key) => {
      if (!await askConfirm({
        title: 'Удалить правило?',
        message: `Событие «${event_type}» больше не будет изменять этот показатель.`,
        confirmLabel: 'Удалить', danger: true,
      })) return;
      try {
        const url = '/api/event-rules?event_type=' + encodeURIComponent(event_type) +
                    '&indicator_key=' + encodeURIComponent(indicator_key);
        const r = await fetch(url, { method: 'DELETE' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        toast('ok', 'Правило отвязано');
        await refreshAll();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
    };

    const deleteIndicator = async (key, name) => {
      const ok = await askConfirm({
        title: 'Удалить показатель',
        message: 'Показатель «' + name + '» будет удалён вместе с его правилами и историей значений. Действие необратимо.',
        confirmLabel: 'Удалить',
        danger: true,
      });
      if (!ok) return;
      try {
        const r = await fetch('/api/indicators/' + encodeURIComponent(key), { method: 'DELETE' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        toast('ok', 'Показатель удалён');
        await refreshAll();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
    };

    const dismissEvent = async (event_type) => {
      try {
        const r = await fetch('/api/event-catalog/' + encodeURIComponent(event_type), { method: 'DELETE' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        await loadCatalog();
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
    };

    const onKeydown = (e) => {
      if (e.key !== 'Escape') return;
      if (confirmState.value) confirmNo();
      else if (modalIndex.value !== null) closeLineModal();
      else if (eventModalOpen.value) closeEventModal();
    };

    /* ── API ── */
    const draftCanvas = ref(null);
    const configFile = ref(null);
    const importError = ref('');
    const previewError = ref('');
    const importing = ref(false);
    const dateFormats = [
      ['%d.%m.%Y', 'ДД.ММ.ГГГГ'],
      ['%d.%m', 'ДД.ММ'],
      ['%Y-%m-%d', 'ГГГГ-ММ-ДД'],
    ];

    const jsonTextarea = ref(null);
    const jsonText = ref('');
    const jsonError = ref('');
    const jsonChecking = ref(false);
    const showJsonPanel = ref(false);
    let jsonEditor = null;
    let jsonTimer = null;
    let jsonRequest = null;
    let syncingEditor = false;
    let editingFromJson = false;

    /* ── visual row constructor ── */
    const fontOptions = [
      'Arial', 'Verdana', 'Tahoma', 'Segoe UI',
      'Times New Roman', 'Georgia', 'DigifaceWide', 'SimHei',
    ];
    const ensureRows = () => {
      if (!cfg.value?.board) return [];
      if (!Array.isArray(cfg.value.board.rows) || !cfg.value.board.rows.length) {
        cfg.value.board.rows = [[]];
      }
      return cfg.value.board.rows;
    };
    const addRow = () => {
      const rows = ensureRows();
      if (rows.length >= 6) return;
      rows.push([{ type: 'text', value: '' }]);
    };
    const removeRow = (ri) => {
      const rows = ensureRows();
      if (rows.length <= 1) return;
      rows.splice(ri, 1);
    };
    const moveRow = (ri, dir) => {
      const rows = ensureRows();
      const target = ri + dir;
      if (target < 0 || target >= rows.length) return;
      const [item] = rows.splice(ri, 1);
      rows.splice(target, 0, item);
    };
    const addRowElement = (ri, type) => {
      const rows = ensureRows();
      const row = rows[ri];
      if (!row || row.length >= 12) return;
      if (type === 'text') {
        row.push({ type: 'text', value: row.length ? '   ' : '' });
      } else if (type === 'value') {
        const firstKey = cfg.value?.indicators?.[0]?.key || '';
        if (!firstKey) { toast('err', 'Нет доступных показателей'); return; }
        row.push({ type: 'value', field: firstKey });
      } else if (type === 'date') {
        row.push({ type: 'date', format: '%d.%m.%Y' });
      }
    };
    const removeRowElement = (ri, ei) => {
      const rows = ensureRows();
      if (!rows[ri]) return;
      rows[ri].splice(ei, 1);
    };

    const _rowIds = new WeakMap();
    let _rowUidSeq = 1;
    const rowKey = (row) => {
      if (!row || typeof row !== 'object') return 0;
      let id = _rowIds.get(row);
      if (!id) { id = _rowUidSeq++; _rowIds.set(row, id); }
      return id;
    };

    const _elIds = new WeakMap();
    let _elUidSeq = 1;
    const elKey = (el) => {
      if (!el || typeof el !== 'object') return 0;
      let id = _elIds.get(el);
      if (!id) { id = _elUidSeq++; _elIds.set(el, id); }
      return id;
    };

    /* ── smooth pointer drag for row cards (live FLIP reorder, no ghost) ── */
    const rowsContainer = ref(null);
    const rowDragIdx = ref(null);
    const rowDragStyle = ref(null);
    let _dragOffsetY = 0;
    let _dragRect = null;
    let _lastSwapAt = 0;

    const startRowPointerDrag = (ri, e) => {
      if (e.button !== 0) return;
      const rowEl = e.currentTarget.closest('.builder-row');
      if (!rowEl) return;
      e.preventDefault();
      const rect = rowEl.getBoundingClientRect();
      _dragRect = rect;
      _dragOffsetY = e.clientY - rect.top;
      rowDragIdx.value = ri;
      rowDragStyle.value = {
        position: 'fixed',
        left: rect.left + 'px',
        top: rect.top + 'px',
        width: rect.width + 'px',
        zIndex: 1500,
        pointerEvents: 'none',
      };
      document.body.style.userSelect = 'none';
      document.body.style.cursor = 'grabbing';
      window.addEventListener('pointermove', onRowPointerMove);
      window.addEventListener('pointerup', onRowPointerUp);
      window.addEventListener('pointercancel', onRowPointerUp);
    };

    const onRowPointerMove = (e) => {
      if (rowDragIdx.value === null || !_dragRect) return;
      const top = e.clientY - _dragOffsetY;
      rowDragStyle.value = {
        ...rowDragStyle.value,
        top: top + 'px',
      };

      const now = performance.now();
      if (now - _lastSwapAt < 90) return;
      const container = rowsContainer.value?.$el || rowsContainer.value;
      if (!container) return;
      const children = Array.from(container.querySelectorAll('.builder-row'));
      const curIdx = rowDragIdx.value;
      const dragMidY = top + _dragRect.height / 2;

      for (let i = 0; i < children.length; i++) {
        if (i === curIdx) continue;
        const r = children[i].getBoundingClientRect();
        const midY = r.top + r.height / 2;
        if ((i < curIdx && dragMidY < midY) || (i > curIdx && dragMidY > midY)) {
          const rows = ensureRows();
          const [moved] = rows.splice(curIdx, 1);
          rows.splice(i, 0, moved);
          rowDragIdx.value = i;
          _lastSwapAt = now;
          break;
        }
      }
    };

    const onRowPointerUp = () => {
      rowDragIdx.value = null;
      rowDragStyle.value = null;
      _dragRect = null;
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
      window.removeEventListener('pointermove', onRowPointerMove);
      window.removeEventListener('pointerup', onRowPointerUp);
      window.removeEventListener('pointercancel', onRowPointerUp);
    };

    /* ── live reorder drag for tokens inside rows ── */
    const elDrag = ref(null);
    const onElDragStart = (ri, ei, e) => {
      e.stopPropagation();
      elDrag.value = { ri, ei };
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', `el:${ri}:${ei}`);
    };
    const onElDragOver = (ri, ei, e) => {
      if (!elDrag.value) return;
      e.preventDefault();
      e.stopPropagation();
      const from = elDrag.value;
      if (from.ri === ri && from.ei === ei) return;
      const rows = ensureRows();
      if (from.ri !== ri && rows[ri].length >= 12) return;
      const [item] = rows[from.ri].splice(from.ei, 1);
      rows[ri].splice(ei, 0, item);
      elDrag.value = { ri, ei };
    };
    const onElDrop = (e) => {
      if (elDrag.value) e.stopPropagation();
      elDrag.value = null;
    };
    const onElDragEnd = () => {
      elDrag.value = null;
    };

    const toggleJsonPanel = async () => {
      showJsonPanel.value = !showJsonPanel.value;
      if (showJsonPanel.value) {
        await nextTick();
        await openJsonEditor();
        if (jsonEditor) jsonEditor.refresh();
      } else if (jsonEditor) {
        jsonEditor.toTextArea();
        jsonEditor = null;
      }
    };

    function publicConfig(board) {
      const config = JSON.parse(JSON.stringify(board));
      delete config.lines;
      delete config.columns;
      return config;
    }

    function showJson(board) {
      jsonText.value = JSON.stringify(publicConfig(board), null, 2);
      jsonError.value = '';
      if (jsonEditor && jsonEditor.getValue() !== jsonText.value) {
        syncingEditor = true;
        jsonEditor.setValue(jsonText.value);
        syncingEditor = false;
      }
    }

    async function validateJson(text, signal) {
      let raw;
      try {
        raw = JSON.parse(text);
      } catch (error) {
        throw new Error('Ошибка синтаксиса JSON: ' + error.message);
      }
      return previewDraft(raw, signal);
    }

    function editorChanged() {
      if (syncingEditor) return;
      jsonText.value = jsonEditor.getValue();
      LS.set('tablo.editor.json', jsonText.value);
      hasDraft.value = true;
      clearTimeout(jsonTimer);
      jsonRequest?.abort();
      jsonRequest = new AbortController();
      const signal = jsonRequest.signal;
      jsonChecking.value = true;
      jsonTimer = setTimeout(async () => {
        try {
          const result = await validateJson(jsonText.value, signal);
          if (signal.aborted) return;
          jsonError.value = '';
          previewError.value = '';
          editingFromJson = true;
          cfg.value.board = result.board;
          await nextTick();
          editingFromJson = false;
          drawCanvas(result, draftCanvas.value);
        } catch (error) {
          if (!signal.aborted) {
            jsonError.value = error.message;
            previewError.value = error.message;
          }
        } finally {
          if (!signal.aborted) jsonChecking.value = false;
        }
      }, 250);
    }

    async function openJsonEditor() {
      await nextTick();
      if (!jsonTextarea.value || jsonEditor) return;
      jsonEditor = CodeMirror.fromTextArea(jsonTextarea.value, {
        mode: {name: 'javascript', json: true},
        lineNumbers: true,
        lineWrapping: false,
        indentUnit: 2,
        tabSize: 2,
        extraKeys: {Tab: cm => cm.replaceSelection('  ')},
      });
      jsonEditor.setValue(jsonText.value);
      jsonEditor.on('change', editorChanged);
      jsonEditor.refresh();
    }

    function formatJson() {
      try {
        const formatted = JSON.stringify(JSON.parse(jsonEditor.getValue()), null, 2);
        jsonEditor.setValue(formatted);
      } catch (error) {
        jsonError.value = 'Ошибка синтаксиса JSON: ' + error.message;
      }
    }

    async function previewDraft(board, signal) {
      const response = await fetch('/api/display/preview', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(board),
        signal,
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.message || 'Ошибка проверки JSON');
      return result;
    }

    async function importConfig(event) {
      const file = event.target.files[0];
      event.target.value = '';
      if (!file) return;
      importing.value = true;
      importError.value = '';
      try {
        let raw;
        try {
          raw = JSON.parse(await file.text());
        } catch {
          throw new Error('Некорректный JSON. Проверьте кавычки, запятые и скобки.');
        }
        const {board} = await previewDraft(raw);
        cfg.value.board = board;
        showJson(board);
        LS.set('tablo.editor.json', jsonText.value);
        toast('ok', 'JSON загружен в черновик');
      } catch (error) {
        importError.value = error.message;
      } finally {
        importing.value = false;
      }
    }

    function downloadConfig() {
      if (baseline === null) return;
      const config = publicConfig(JSON.parse(baseline));
      const data = JSON.stringify(config, null, 2);
      const url = URL.createObjectURL(new Blob([data], {type: 'application/json'}));
      const link = document.createElement('a');
      link.href = url;
      link.download = 'tablo-config.json';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    const loadConfig = async () => {
      try {
        const r = await fetch('/api/display/config');
        if (!r.ok) throw new Error(r.status === 401 ? 'неверный API-ключ' : 'HTTP ' + r.status);
        cfg.value = await r.json();
        baseline = JSON.stringify(cfg.value.board);
        showJson(cfg.value.board);
        const draft = LS.get(DRAFT_KEY);
        if (draft && JSON.stringify(draft) !== baseline) {
          try {
            cfg.value.board = (await previewDraft(draft)).board;
            showJson(cfg.value.board);
            hasDraft.value = JSON.stringify(cfg.value.board) !== baseline;
          } catch {
            LS.remove(DRAFT_KEY);
            toast('err', 'Черновик не удалось восстановить');
          }
          toast('ok', 'Восстановлен черновик несохранённых правок');
        } else {
          LS.remove(DRAFT_KEY);
          hasDraft.value = false;
        }
      } catch (e) { toast('err', 'Ошибка загрузки конфига: ' + e.message); }
    };

    const discardDraft = () => {
      if (!cfg.value || baseline === null) return;
      cfg.value.board = JSON.parse(baseline);
      showJson(cfg.value.board);
      LS.remove('tablo.editor.json');
      importError.value = '';
      LS.remove(DRAFT_KEY);
      hasDraft.value = false;
      toast('ok', 'Черновик сброшен');
    };

    const loadState = async () => {
      try {
        const r = await fetch('/api/state');
        if (!r.ok) return;
        stateData.value = await r.json();
      } catch { /* silent */ }
    };

    const loadStatus = async () => {
      try {
        const r = await fetch('/api/tablo/status');
        if (!r.ok) return;
        status.value = await r.json();
      } catch { /* silent */ }
    };

    const loadPushLog = async () => {
      try {
        const r = await fetch('/api/tablo/push-log');
        if (!r.ok) return;
        pushLog.value = await r.json();
      } catch { /* silent */ }
    };

    const loadPreview = async () => {
      try {
        const r = await fetch('/api/display/preview');
        if (!r.ok) return;
        const p = await r.json();
        await nextTick();
        drawCanvas(p);
      } catch (e) { toast('err', 'Ошибка превью: ' + e.message); }
    };

    const save = async () => {
      if (!cfg.value) return;
      saving.value = true;
      try {
        const {board} = await validateJson(jsonText.value);
        const r = await fetch('/api/display/config', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(board),
        });
        const data = await r.json();
        if (!r.ok) throw new Error(data.message || 'HTTP ' + r.status);
        cfg.value.board = data.board;
        baseline = JSON.stringify(data.board);
        showJson(data.board);
        LS.remove('tablo.editor.json');
        LS.remove(DRAFT_KEY);
        hasDraft.value = false;
        toast('ok', 'Конфигурация сохранена и поставлена в очередь на отправку');
        if (tab.value === 'overview') await loadPreview();
      } catch (e) { toast('err', 'Ошибка сохранения: ' + e.message); }
      finally { saving.value = false; }
    };

    const pushNow = async () => {
      pushing.value = true;
      try {
        const r = await fetch('/api/display/push', { method: 'POST' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        if (status.value) status.value.paused = false;
        toast('ok', 'Табло запущено');
        await loadStatus();
      } catch (e) { toast('err', 'Ошибка запуска: ' + e.message); }
      finally { pushing.value = false; }
    };

    const clearBoard = async () => {
      clearing.value = true;
      try {
        const r = await fetch('/api/display/clear', { method: 'POST' });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        if (status.value) status.value.paused = true;
        toast('ok', 'Табло очищено');
        await loadStatus();
      } catch (e) { toast('err', 'Ошибка очистки: ' + e.message); }
      finally { clearing.value = false; }
    };

    const reconnect = async () => {
      try {
        await fetch('/api/tablo/reconnect', { method: 'POST' });
        await loadStatus();
        toast('ok', 'Команда переподключения отправлена');
      } catch (e) { toast('err', 'Ошибка переподключения: ' + e.message); }
    };

    const apiKey     = ref(localStorage.getItem(API_KEY_LS) || '');
    const authState  = ref('checking');
    const loginError = ref('');
    const loginBusy  = ref(false);
    const showApiKey = ref(false);

    const stopPolling = () => {
      clearInterval(t1); clearInterval(t2); clearInterval(t3);
      t1 = t2 = t3 = null;
    };

    const initApp = async () => {
      stopPolling();
      await Promise.all([loadConfig(), loadState(), loadStatus()]);
      const rawDraft = LS.get('tablo.editor.json');
      if (typeof rawDraft === 'string') jsonText.value = rawDraft;
      if (tab.value === 'settings') {
        await loadCatalog();
        if (showJsonPanel.value) {
          await openJsonEditor();
          if (typeof rawDraft === 'string' && jsonEditor) editorChanged();
        }
      }
      if (tab.value === 'metrics') await refreshMetrics();
      await loadPreview();
      t1 = setInterval(loadState,  10_000);
      t2 = setInterval(loadStatus, 10_000);
      t3 = setInterval(async () => {
        if (tab.value === 'overview') await loadPreview();
      }, 10_000);
    };

    const submitLogin = async () => {
      const v = (apiKey.value || '').trim();
      if (!v) {
        loginError.value = 'Введите API-ключ';
        return;
      }
      loginBusy.value = true;
      loginError.value = '';
      try {
        const r = await fetch('/api/tablo/status', { headers: { 'X-API-Key': v } });
        if (r.status === 401) {
          loginError.value = 'Неверный API-ключ';
          return;
        }
        if (!r.ok) {
          loginError.value = 'Ошибка сервера: HTTP ' + r.status;
          return;
        }
        localStorage.setItem(API_KEY_LS, v);
        apiKey.value = v;
        authState.value = 'ok';
        await initApp();
      } catch (e) {
        loginError.value = 'Нет связи с сервером: ' + e.message;
      } finally {
        loginBusy.value = false;
      }
    };

    const logout = () => {
      stopPolling();
      localStorage.removeItem(API_KEY_LS);
      apiKey.value = '';
      loginError.value = '';
      authState.value = 'required';
    };

    const saveApiKey = async () => {
      const v = (apiKey.value || '').trim();
      if (v) localStorage.setItem(API_KEY_LS, v);
      else localStorage.removeItem(API_KEY_LS);
      toast('ok', 'Ключ сохранён');
      await initApp();
    };

    const openConnForm = async () => {
      try {
        const r = await fetch('/api/tablo/connection');
        if (!r.ok) throw new Error(r.status === 401 ? 'неверный API-ключ' : 'HTTP ' + r.status);
        connForm.value = await r.json();
      } catch (e) { toast('err', 'Ошибка загрузки настроек: ' + e.message); }
    };

    const saveConn = async () => {
      if (!connForm.value) return;
      savingConn.value = true;
      try {
        const r = await fetch('/api/tablo/connection', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(connForm.value),
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        toast('ok', 'Настройки сохранены, переподключение...');
        connForm.value = null;
        setTimeout(() => loadStatus(), 2000);
      } catch (e) { toast('err', 'Ошибка: ' + e.message); }
      finally { savingConn.value = false; }
    };

    /* ── color helpers ── */
    const argbToHex = (argb) => {
      const m = /^0x[0-9a-f]{2}([0-9a-f]{6})$/i.exec(argb || '');
      return m ? '#' + m[1] : '#ffffff';
    };
    const hexToArgb = (hex, current) => {
      const am = /^0x([0-9a-f]{2})/i.exec(current || '');
      const alpha = am ? am[1] : 'ff';
      return '0x' + alpha + hex.replace('#', '').toLowerCase();
    };

    /* ── manual adjust ── */
    const adjust = async (key, delta) => {
      try {
        const r = await fetch('/api/state/adjust', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ key, delta }),
        });
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const data = await r.json();
        if (stateData.value) {
          const ind = stateData.value.indicators.find(i => i.key === key);
          if (ind) ind.value = data.value;
        }
      } catch (e) { toast('err', 'Ошибка корректировки: ' + e.message); }
    };

    const setBrightness = async (val) => {
      try {
        await fetch('/api/tablo/brightness', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ value: val }),
        });
      } catch { /* silent */ }
    };

    /* ── threshold helper ── */
    const setThreshold = (i, field, val) => {
      const ln = cfg.value.board.lines[i];
      if (!ln.threshold) ln.threshold = { value: null, op: '>=', color: '0xffff0000', target: 'line', duration_seconds: 0 };
      if (field === 'value') {
        ln.threshold.value = val === '' ? null : Number(val);
      } else {
        ln.threshold[field] = val;
      }
      if (ln.threshold.value === null) ln.threshold = null;
    };

    /* ── canvas drawing (LED dot-matrix preview) ── */
    function parseArgb(s) {
      const m = /^0x([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})$/.exec(s || '');
      if (!m) return { a: 255, r: 255, g: 255, b: 255, css: '#ffffff' };
      return {
        a: parseInt(m[1], 16),
        r: parseInt(m[2], 16),
        g: parseInt(m[3], 16),
        b: parseInt(m[4], 16),
        css: '#' + m[2] + m[3] + m[4],
      };
    }

    let _ledGridCache = null;
    let _ledGridKey = '';
    let _ledRaster = null;

    function getLedGrid(width, height, pitch) {
      const key = `${width}x${height}x${pitch}`;
      if (_ledGridCache && _ledGridKey === key) return _ledGridCache;
      const g = document.createElement('canvas');
      g.width = width * pitch;
      g.height = height * pitch;
      const gctx = g.getContext('2d');
      gctx.fillStyle = '#07080a';
      gctx.fillRect(0, 0, g.width, g.height);
      const r = pitch * 0.37;
      const half = pitch / 2;
      gctx.fillStyle = '#1b1f24';
      for (let py = 0; py < height; py++) {
        const cy = py * pitch + half;
        for (let px = 0; px < width; px++) {
          const cx = px * pitch + half;
          gctx.beginPath();
          gctx.arc(cx, cy, r, 0, Math.PI * 2);
          gctx.fill();
        }
      }
      _ledGridCache = g;
      _ledGridKey = key;
      return g;
    }

    function drawCanvas(p, c = cvs.value) {
      if (!c) return;
      const { width = 256, height = 96 } = cfg.value?.device || {};
      const pitch = Math.max(2, Math.min(6, Math.floor(1280 / Math.max(64, width))));

      if (!_ledRaster) _ledRaster = document.createElement('canvas');
      if (_ledRaster.width !== width || _ledRaster.height !== height) {
        _ledRaster.width = width;
        _ledRaster.height = height;
      }
      const rctx = _ledRaster.getContext('2d', { willReadFrequently: true });

      c.width = width * pitch;
      c.height = height * pitch;
      const ctx = c.getContext('2d');
      ctx.drawImage(getLedGrid(width, height, pitch), 0, 0);

      const ledR = pitch * 0.38;
      const glowR = pitch * 0.64;
      const half = pitch / 2;

      for (const area of p.areas || []) {
        const { x, y, w, h } = Object.fromEntries(
          ['x', 'y', 'w', 'h'].map(key => [key, Number(area[key])]),
        );
        if (w <= 0 || h <= 0 || !area.msg || !area.msg.trim()) continue;

        rctx.clearRect(0, 0, width, height);
        rctx.textBaseline = 'middle';
        const fontName = area.fontname || 'Arial';
        const fontPx = Math.max(6, Number(area.fontsize) * 1.42);
        rctx.font = `400 ${fontPx}px ${fontName}, sans-serif`;
        const col = parseArgb(area.fontcolor);
        rctx.fillStyle = col.css;
        rctx.globalAlpha = 1;
        rctx.textAlign = 'center';
        rctx.save();
        rctx.beginPath();
        rctx.rect(x, y, w, h);
        rctx.clip();
        rctx.fillText(area.msg, x + w / 2, y + h / 2);
        rctx.restore();

        const data = rctx.getImageData(0, 0, width, height).data;
        const bright = Math.max(0.12, col.a / 255);
        const rr = Math.round(27 + (col.r - 27) * bright);
        const gg = Math.round(31 + (col.g - 31) * bright);
        const bb = Math.round(36 + (col.b - 36) * bright);
        const ledFill = `rgb(${rr},${gg},${bb})`;
        const glowFill = `rgba(${col.r},${col.g},${col.b},${(bright * 0.26).toFixed(2)})`;
        const coreFill = `rgba(255,255,255,${(bright * 0.35).toFixed(2)})`;

        const y0 = Math.max(0, Math.floor(y));
        const y1 = Math.min(height, Math.ceil(y + h));
        const x0 = Math.max(0, Math.floor(x));
        const x1 = Math.min(width, Math.ceil(x + w));

        for (let py = y0; py < y1; py++) {
          const cy = py * pitch + half;
          const rowOff = py * width * 4;
          for (let px = x0; px < x1; px++) {
            const a = data[rowOff + px * 4 + 3];
            // 1-bit hardware threshold: LED is either ON or OFF (matches real 2px stroke width)
            if (a < 118) continue;
            const cx = px * pitch + half;

            if (bright > 0.3) {
              ctx.fillStyle = glowFill;
              ctx.beginPath();
              ctx.arc(cx, cy, glowR, 0, Math.PI * 2);
              ctx.fill();
            }

            ctx.fillStyle = ledFill;
            ctx.beginPath();
            ctx.arc(cx, cy, ledR, 0, Math.PI * 2);
            ctx.fill();

            if (bright > 0.65) {
              ctx.fillStyle = coreFill;
              ctx.beginPath();
              ctx.arc(cx, cy, ledR * 0.45, 0, Math.PI * 2);
              ctx.fill();
            }
          }
        }
      }
    }

    /* ── watchers ── */
    watch(tab, async (val) => {
      if (val === 'overview') {
        await nextTick();
        await loadPreview();
      }
      if (val === 'metrics') await refreshMetrics();
      if (val === 'settings') {
        await loadCatalog();
        if (showJsonPanel.value) await openJsonEditor();
      } else if (jsonEditor) {
        jsonEditor.toTextArea();
        jsonEditor = null;
      }
      if (val === 'connection') {
        await loadPushLog();
      }
    });

    watch(pushLogFilter, () => { pushLogPage.value = 1; });

    watch([tab, adjustStep], () => {
      LS.set(UI_KEY, {
        tab: tab.value,
        adjustStep: adjustStep.value,
      });
    });

    watch(() => cfg.value && cfg.value.board, (board) => {
      if (!board || baseline === null) return;
      if (!editingFromJson) {
        showJson(board);
      }
      if (JSON.stringify(board) === baseline) {
        LS.remove(DRAFT_KEY);
        LS.remove('tablo.editor.json');
        if (!jsonError.value && !jsonChecking.value) hasDraft.value = false;
      } else {
        LS.set(DRAFT_KEY, board);
        if (!editingFromJson) LS.set('tablo.editor.json', jsonText.value);
        hasDraft.value = true;
      }
    }, { deep: true });

    watch(
      () => tab.value === 'settings' && cfg.value?.board,
      (board, _, onCleanup) => {
        if (!board) return;
        const controller = new AbortController();
        const timer = setTimeout(async () => {
          try {
            const result = await previewDraft(board, controller.signal);
            if (controller.signal.aborted) return;
            previewError.value = '';
            drawCanvas(result, draftCanvas.value);
          } catch (error) {
            if (!controller.signal.aborted) previewError.value = error.message;
          }
        }, 200);
        onCleanup(() => {
          clearTimeout(timer);
          controller.abort();
        });
      },
      {deep: true},
    );

    /* ── toasts ── */
    const toasts = ref([]);
    let _tid = 0;
    const toast = (cls, msg, ms = 3500) => {
      const id = ++_tid;
      const icon = cls === 'ok' ? 'check_circle' : 'error';
      toasts.value.push({ id, cls, icon, msg });
      setTimeout(() => {
        const i = toasts.value.findIndex(t => t.id === id);
        if (i !== -1) toasts.value.splice(i, 1);
      }, ms);
    };

    /* ── lifecycle ── */
    let t1, t2, t3;
    onMounted(async () => {
      window.addEventListener('keydown', onKeydown);
      try {
        const r = await fetch('/api/tablo/status');
        if (r.status === 401) {
          authState.value = 'required';
          return;
        }
        authState.value = 'ok';
        await initApp();
      } catch (e) {
        authState.value = 'required';
        loginError.value = 'Нет связи с сервером: ' + e.message;
      }
    });
    onUnmounted(() => {
      stopPolling();
      onRowPointerUp();
      window.removeEventListener('keydown', onKeydown);
    });

    return {
      theme, toggleTheme,
      fontOptions, addRow, removeRow, moveRow, addRowElement, removeRowElement,
      rowKey, elKey, rowsContainer, rowDragIdx, rowDragStyle, startRowPointerDrag,
      elDrag, onElDragStart, onElDragOver, onElDrop, onElDragEnd,
      showJsonPanel, toggleJsonPanel,
      tab, cfg, stateData, status, pushLog, pushLogFilter, filteredPushLog,
      pushLogPage, pushLogPerPage, pushLogTotalPages, pagedPushLog, triggerLabel,
      saving, pushing, clearing, adjustStep, cvs,
      hasDraft, discardDraft,
      dragIndex, dragOverIndex, modalIndex, modalLine,
      onDragStart, onDragOver, onDragEnd, onDrop,
      openLineModal, closeLineModal,
      eventModalOpen, catalog, savingEvent, createForm, editForm, bindForm,
      confirmState, confirmYes, confirmNo,
      opLabel, indStatus, triggersByIndicator, unmappedRequests, eventTypeList,
      metricValue, ruleText, ruleExample, refreshMetrics, unmatchedForm, openUnmatched, submitUnmatched,
      openEventModal, closeEventModal, loadCatalog,
      openCreate, submitCreate, openEdit, submitEdit, openTrigger, openBind, submitBind,
      newIndicatorCard, newIndicatorName, editName, startNewIndicator, editIndicator,
      detachRule, deleteIndicator, dismissEvent,
      connDot, connLabel, statusDetail, lastPushLine, deviceLabel,
      connForm, savingConn, openConnForm, saveConn,
      apiKey, saveApiKey, authState, loginError, loginBusy, showApiKey, submitLogin, logout,
      linesWithMeta,
      loadConfig, loadState, loadStatus, loadPreview, loadPushLog,
      save, pushNow, clearBoard, reconnect,
      draftCanvas, configFile, importError, previewError, importing, dateFormats,
      jsonTextarea, jsonError, jsonChecking, formatJson, importConfig, downloadConfig,
      adjust, setBrightness,
      argbToHex, hexToArgb,
      setThreshold,
      toasts,
    };
  },
}).mount('#q-app');
