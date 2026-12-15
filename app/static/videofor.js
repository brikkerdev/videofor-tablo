/* Operator workspace. All calculations, including previews, use the backend evaluator. */
function createVideofor({toast, askConfirm, catalog, refreshMetrics, hasDraft, loadConfig, tab, apiKey, pickingSource, stateData, loadState, loadPreview}) {
  const base = '/api/videofor';
  const filters = (indicator_key='') => ({status:'',source:'',indicator_key});
  const empty = () => ({
    page:'metrics', connection:'gateway', metricKey:'', sourceFilter:'', input:null, resetForm:null, sources: [], config: null, options: null,
    error: '', busy: false, editor: null, selected: 0, preview: null, raw: false,
    journal: [], next: null, cursors: [], detail: null, filter: filters(),
    file: null, paths: [], previewError: '', secretVisible: false,
  });
  const vf = Vue.reactive({
    ...empty(),
    tabs: {metrics:'Показатели', sources:'Источники', journal:'Журнал'},
    connections: {gateway:'Табло',receiver:'Видеофор',transfer:'Перенос настроек'},
    statuses: {
      archived:'Архив', applied:'Учтено', pending:'В очереди', duplicate:'Повтор',
      unmapped:'Без правил', incomplete:'Мало данных', missing_count:'Нет значения',
      disabled:'Отключено', stale:'Устарело', filtered:'Условия не совпали',
      invalid:'Ошибка формата', error:'Ошибка подсчёта',
    },
    colors: {applied:'ok', invalid:'bad', error:'bad', missing_count:'bad',
      unmapped:'warn', incomplete:'warn', pending:'warn'},
    actions: {inc:'Прибавить',dec:'Вычесть',set:'Установить'},
    indicator: key => (catalog.value?.indicators || stateData.value?.indicators || []).find(i=>i.key===key)?.display_name || key,
    get chosen() { return vf.resetForm?.rows.filter(i=>i.selected).length || 0; },
    get result() { return vf.input?.result; },
    get repeatWarning() {
      const p=vf.config.parsing;
      if (!p.deduplicate) return 'Проверка повторов отключена. Повторная отправка может изменить значение.';
      try {
        const id=p.id_path.split('.').reduce((data,k)=>data?.[k],parseEvent());
        if (!(typeof id==='string' || Number.isInteger(id)) || !String(id).trim() || String(id).trim().length>256)
          return 'Нет подходящего ID. Повторная отправка может изменить значение.';
      } catch { /* Wait for valid JSON. */ }
      return '';
    },
    time: (value, date=false) => !value ? '—' : new Date(value).toLocaleString('ru-RU',
      date ? {day:'2-digit', month:'2-digit',hour:'2-digit', minute:'2-digit',second:'2-digit'} :
             {hour:'2-digit',minute:'2-digit',second:'2-digit'}),
    json: data => JSON.stringify(data, null, 2),
    get rule() { return vf.editor?.rules[vf.selected]; },
    get indicators() { return (catalog.value?.indicators || []).filter(i=>i.enabled); },
    get fields() { return extract(vf.editor?.sample); },
    get activeSource() { return vf.sources.find(s => s.id === vf.editor?.id); },
  });
  // The same source can have rules for different indicators. Keep its absolute
  // rule positions so editing a single indicator never drops the other rules.
  const current = Vue.computed(()=>{
    const list=catalog.value?.indicators || [];
    return list.find(i=>i.key===vf.metricKey) || list[0];
  });
  const cameraRules = Vue.computed(()=>vf.sources.flatMap(source=>
    source.rules.map((rule,position)=>({source,rule,position}))
      .filter(item=>item.rule.indicator_key===current.value?.key)));
  const bindable = Vue.computed(()=>vf.sources.filter(s=>s.configuration_id && s.event_type));
  const unbound = Vue.computed(()=>vf.sources.filter(s=>!s.rules.length).length);
  const visibleSources = Vue.computed(()=>vf.sources.filter(s=>!vf.sourceFilter || !s.rules.length));
  const mixedCounting = Vue.computed(()=>{
    const active = cameraRules.value.filter(item=>item.rule.enabled);
    return active.some(item=>item.rule.op==='set') && active.some(item=>item.rule.op!=='set');
  });
  function condition(c) {
    if (c.op==='exists' || c.op==='missing') return (c.op==='exists'?'есть ':'нет ')+c.path;
    return c.path + (c.op==='eq'?' = ':' ≠ ') + c.value;
  }
  let revision = 0, journalRequest = 0;
  function extract(obj, prefix='', output=[]) {
    if (!obj || typeof obj !== 'object' || prefix.length>255) return output;
    for (const [k,v] of Object.entries(obj)) {
      if (output.length >= 200) break;
      if (!k || /[.\s]/.test(k) || k === 'box_image_base64') continue;
      const path = prefix + k;
      if (v !== null && typeof v === 'object') extract(v, path + '.', output);
      else output.push({path, value:String(v).slice(0,512), number:/^[0-9]+$/.test(String(v))});
    }
    return output;
  }
  async function api(path, method='GET', data, asText=false) {
    const response = await fetch(path.startsWith('/api/') ? path : base + path, {method, cache:'no-store',
      ...(data === undefined ? {} : {headers:{'Content-Type':'application/json'},
        body:typeof data==='string' ? data : JSON.stringify(data)})});
    if (response.status === 204) return null;
    if (response.ok && asText) return response.text();
    const value = await response.json();
    if (!response.ok) throw new Error(value.message || 'Ошибка HTTP ' + response.status);
    return value;
  }
  async function action(run) {
    if (vf.busy) return;
    vf.busy = true;
    vf.error = '';
    try { await run(); }
    catch (e) { vf.error = e.message; toast('err', e.message); }
    finally { vf.busy = false; }
  }
  function options(c) {
    return {enabled:c.enabled, auth:c.auth, new_key:'', use_env_key:false, parsing:{...c.parsing}};
  }
  async function refresh() {
    if (!apiKey.value) { vf.config=null; vf.sources=[]; return; }
    const rev = ++revision;
    const c = await api('/settings');
    const needSources = tab.value==='metrics' ||
      (tab.value==='connection' && vf.connection==='receiver');
    const info = needSources ? await api('/sources') : null;
    if (rev !== revision) return;
    vf.config = c;
    if (info) vf.sources = info.sources;
    if (!vf.options) vf.options = options(c);
    if (tab.value==='metrics' && vf.page === 'journal' && !vf.detail && !vf.editor && !vf.cursors.length) await journal();
  }
  async function journal() {
    const request = ++journalRequest;
    const {source,...rest}=vf.filter;
    const params = new URLSearchParams(Object.entries(rest).filter(([,v])=>v!==''));
    if (source==='camera' || source==='operator') params.set('submitted_by_operator',source==='operator');
    else if (source) params.set(source==='manual'?'origin':'source_id',source);
    if (vf.cursors.length) params.set('before',vf.cursors.at(-1));
    const page = await api('/api/journal?' + params);
    if (request === journalRequest) {
      vf.journal = page.items.map(r=>({...r,uid:r.origin+'-'+r.id}));
      vf.next = page.next;
    }
  }
  async function leaveEditor() {
    if (vf.editor && vf.dirty() && !await askConfirm({title:'Выйти из редактора?',
      message:'Изменения правил не сохранятся.',confirmLabel:'Выйти'})) return false;
    vf.editor = vf.detail = null;
    pickingSource.value=false;
    vf.error = '';
    return true;
  }
  async function go(page, key='') {
    const back = !!vf.editor && page===vf.page;
    if (!await leaveEditor()) return;
    vf.page = page;
    if (page==='journal' && !back) {
      vf.cursors=[]; vf.filter=filters(key); vf.journal=[]; vf.next=null;
    }
    await start();
    window.scrollTo(0,0);
  }
  async function loadPaths() {
    const sample = vf.sources.find(s=>s.last_id);
    vf.paths = sample ? extract(await api('/journal/' + sample.last_id)) : [];
  }
  function connect(id) {
    vf.connection=id;
    return action(async()=>{ await refresh(); if (id==='receiver') await loadPaths(); });
  }
  function start() {
    return action(async()=>{
      await Promise.all([tab.value==='metrics' ? refreshMetrics() : null, refresh()]);
      if (tab.value==='connection' && vf.connection==='receiver') await loadPaths();
    });
  }
  function nextPage(direction) {
    if (direction === 1) vf.cursors.push(vf.next);
    else if (direction === -1) vf.cursors.pop();
    else vf.cursors = [];
    vf.detail = null;
    return action(journal);
  }
  function insertRule(rules, indicator_key='') {
    // An enabled catch-all must stay last.
    const fallback = rules.findIndex(r=>r.enabled && !r.conditions.length);
    const index = fallback < 0 ? rules.length : fallback;
    rules.splice(index, 0, {enabled:true, name:'', indicator_key, conditions:[], op:'inc', amount:1, value_path:null});
    return index;
  }
  const dirty = () => vf.editor && JSON.stringify(vf.editor.rules) !== vf.editor.initial;
  function edit(source, record, position=0, addFor=null) {
    return action(async () => {
      if (!source) throw new Error('Обновите список источников');
      const id = record?.id || source.last_id;
      const sample = id ? await api('/journal/' + id) : null;
      const rules = JSON.parse(JSON.stringify(source.rules));
      if (!rules.length || addFor) {
        if (rules.length>=64) throw new Error('Для одного источника доступно до 64 правил.');
        position=insertRule(rules,addFor || '');
      }
      vf.editor = {id:source.id, rules, initial:JSON.stringify(rules), sample, record:id,
        replay:false, time:record?.received_at || source.received_at};
      vf.selected = position;
      vf.raw = false;
      vf.preview = null;
      vf.previewError = '';
      vf.detail = null;
      window.scrollTo(0,0);
    });
  }
  function move(delta) {
    const list = vf.editor.rules;
    const target = vf.selected + delta;
    if (target<0 || target>=list.length) return;
    list.splice(target,0,...list.splice(vf.selected,1));
    vf.selected=target;
  }
  function addCondition(field) {
    vf.rule.conditions.push({path:field?.path || '', op:'eq', value:field?.value || ''});
  }
  function validate() {
    const list = vf.editor.rules;
    if (list.some(r=>r.value_path === null && (!Number.isInteger(r.amount) || r.amount < 0 || r.amount > 2147483647)))
      return 'Укажите целое число от 0 до 2147483647.';
    if (list.some(r=>!r.indicator_key)) return 'Выберите показатель для каждого правила.';
    if (list.filter(r=>r.enabled).slice(0,-1).some(r=>!r.conditions.length)) return 'Правило без условий ставьте последним.';
    if (list.some(r=>r.conditions.some(c=>!c.path) || r.value_path==='')) return 'Укажите путь к полю JSON.';
    return '';
  }
  async function check() {
    vf.previewError = validate();
    if (vf.previewError) return;
    await action(async()=>{
      const snapshot = JSON.stringify(vf.editor.rules);
      const result = await api('/sources/' + vf.editor.id + '/preview','POST',
        {rules:vf.editor.rules,record_id:vf.editor.record});
      if (vf.editor && snapshot === JSON.stringify(vf.editor.rules)) vf.preview = result;
    });
  }
  async function saveRules(clear=false) {
    const ed = vf.editor;
    if (!clear && validate()) { vf.previewError=validate(); return; }
    const replay = ed.replay && ed.rules.some(r=>r.enabled);
    if (clear || replay) {
      const ok = await askConfirm(clear ? {title:'Снять все правила?', message:'Новые события этого источника сохранятся без подсчёта.',confirmLabel:'Снять'} :
        {title:'Обработать накопленные события?', message:'Будут обработаны события этого источника без привязки, включая прошлые дни.',
          confirmLabel:'Обработать', danger:true});
      if (!ok) return;
    }
    await action(async()=>{
      const url = '/sources/'+ed.id+'/binding';
      const result = clear ? await api(url,'DELETE') :
        await api(url,'PUT',{rules:ed.rules,include_unmapped:replay});
      vf.editor = null;
      if (vf.page==='metrics' && !clear) vf.metricKey=ed.rules[vf.selected].indicator_key;
      window.scrollTo(0,0);
      toast('ok', clear ? 'Правила сняты' : result.queued ? 'В очереди на обработку · ' + result.queued : 'Правила сохранены');
      await Promise.all([refresh(),refreshMetrics()]);
    });
  }
  function setField(obj, path, value) {
    const parts = path.split('.');
    for (const [i,key] of parts.entries()) {
      if (['__proto__','constructor','prototype'].includes(key) ||
          (Array.isArray(obj) && (!/^\d+$/.test(key) || Number(key)>=obj.length))) {
        throw new Error('Проверьте путь к полю ' + path);
      }
      if (i===parts.length-1) {
        obj[key] = value;
      } else {
        if (!Object.hasOwn(obj,key)) obj[key] = {};
        obj = obj[key];
        if (!obj || typeof obj!=='object') throw new Error('Проверьте путь к полю ' + path);
      }
    }
  }
  function parseEvent() {
    try {
      const obj=JSON.parse(vf.input.text);
      if (obj && typeof obj==='object' && !Array.isArray(obj)) return obj;
    } catch { /* Report the same instruction for all malformed requests. */ }
    throw new Error('Вставьте один JSON-объект события.');
  }
  function renewEvent() {
    const form=vf.input;
    form.result=null;
    form.error='';
    try {
      const data=parseEvent();
      const p=vf.config.parsing;
      const id=crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint8Array(16)),
        b=>b.toString(16).padStart(2,'0')).join('');
      const now=new Date();
      data.id=id;
      data.dt_start=now.toISOString();
      data.ts_start=now.getTime();
      if (p.id_path!=='id') setField(data,p.id_path,id);
      if (p.time_path && !p.use_received_at && !['dt_start','ts_start'].includes(p.time_path))
        setField(data,p.time_path,now.getTime());
      form.text=vf.json(data);
    } catch(e) { form.error=e.message; }
  }
  function example(key) {
    vf.input.text=key ? vf.json(vf.input.examples[key]) : '';
    vf.input.result=null;
    vf.input.error='';
    if (key) renewEvent();
  }
  function compose(record) {
    return action(async()=>{
      const examples=await api('/examples');
      vf.input={examples, key:record?'':'gate-in', text:record || '', result:null, error:''};
      if (!record) example('gate-in');
    });
  }
  async function submit(preview) {
    const form=vf.input;
    await action(async()=>{
      form.error='';
      form.result=null;
      try {
        parseEvent();
        // Send the original text so large numeric IDs survive a paste without JS rounding.
        let result=await api('/submit'+(preview?'?preview=true':''),'POST',form.text);
        for (let i=0; result.status==='pending' && i<24; i++) {
          await new Promise(resolve=>setTimeout(resolve,125));
          result=await api('/journal/'+result.id+'/result');
        }
        form.result={...result,preview};
      } catch(e) { form.error=e.message; return; }
      if (!preview) {
        vf.detail=null;
        if (vf.page==='journal') vf.cursors=[];
        await Promise.all([refresh(),refreshMetrics(),tab.value==='overview'?loadPreview():null]);
      }
    });
  }
  function openReset() {
    const rows=stateData.value.indicators.map(i=>({...i,selected:false}));
    vf.resetForm={rows,error:''};
  }
  function resetCounters() {
    const form=vf.resetForm;
    const expected=Object.fromEntries(form.rows.filter(i=>i.selected).map(i=>[i.key,i.value]));
    return action(async()=>{
      try {
        stateData.value=await api('/api/state/reset','POST',{expected});
        vf.resetForm=null;
        toast('ok','Показатели сброшены · '+Object.keys(expected).length);
        await loadPreview();
      } catch(e) {
        await loadState();
        openReset();
        vf.resetForm.error=e.message;
      }
    });
  }

  function saveSettings() {
    return action(async()=>{
      const body=JSON.parse(JSON.stringify(vf.options));
      if (!body.new_key) delete body.new_key;
      if (!body.parsing.time_path || body.parsing.use_received_at) body.parsing.time_path=null;
      const updated=await api('/settings','PUT',body);
      vf.config=updated;
      vf.options=options(updated);
      vf.secretVisible=false;
      toast('ok','Настройки приёма сохранены');
      await refresh();
    });
  }
  function generate() {
    vf.options.new_key=Array.from(crypto.getRandomValues(new Uint8Array(24)), b=>b.toString(16).padStart(2,'0')).join('');
    vf.secretVisible=true;
  }
  async function copy(value) {
    try { await navigator.clipboard.writeText(value); toast('ok','Скопировано'); }
    catch { toast('err','Выделите значение и скопируйте вручную'); }
  }
  function download() {
    return action(async()=>{
      const data = await api('/configuration');
      const url = URL.createObjectURL(new Blob([vf.json(data)], {type:'application/json'}));
      const a=document.createElement('a');
      a.href=url;
      a.download='tablo-config-v2.json';
      a.click();
      setTimeout(()=>URL.revokeObjectURL(url),2000);
    });
  }
  function prepareFile(e) {
    const file=e.target.files[0];
    e.target.value='';
    vf.file=null;
    if (!file) return;
    return action(async()=>{
      let data;
      try { data=JSON.parse(await file.text()); } catch { throw new Error('В файле ошибка JSON'); }
      const summary=await api('/configuration/validate','POST',data);
      vf.file={name:file.name,data,summary,previous:data.format==='tablo-config-v1' && !!data.event_rules?.length};
    });
  }
  async function applyFile() {
    if (hasDraft.value) { toast('err','Сначала сохраните или сбросьте черновик экрана'); return; }
    if (!await askConfirm({title:'Применить конфигурацию?',confirmLabel:'Применить',
      message:'Обновятся указанные показатели, правила и раскладка рабочего табло. Значения и история останутся на месте.'})) return;
    await action(async()=>{
      await api('/configuration','PUT',vf.file.data);
      vf.file=null;
      vf.options=null;
      await Promise.all([refresh(),refreshMetrics(),loadConfig()]);
      toast('ok','Конфигурация применена');
    });
  }
  Vue.watch(()=>vf.editor?.rules,()=>{vf.preview=null;vf.previewError='';},{deep:true});
  Object.assign(vf,{
    start, connect, leaveEditor, current, cameraRules, mixedCounting, visibleSources, unbound, condition, bindable,
    reset:()=>{revision++;journalRequest++;Object.assign(vf,empty());},
    poll:async()=>{
      if (vf.busy) return;
      try {
        await Promise.all([refresh(),tab.value==='metrics' && !vf.editor ? refreshMetrics() : null]);
      } catch(e) { vf.error=e.message; }
    },
    go, nextPage, dirty, edit, move, addCondition, check, saveRules, copy, generate, saveSettings,
    compose, submit, renewEvent, example, openReset, resetCounters,
    download, prepareFile, applyFile,
    addRule:()=>{vf.selected=insertRule(vf.editor.rules);},
    removeRule:()=>{vf.editor.rules.splice(vf.selected,1);vf.selected=Math.max(0,vf.selected-1);},
    showRecord:r=>action(async()=>{
      if (vf.detail?.uid===r.uid) {vf.detail=null; return;}
      let text='';
      if (r.origin==='videofor') text=await api('/journal/'+r.id+'?pretty=true','GET',undefined,true);
      if (r.origin==='archive') text=vf.json(await api('/api/journal/archive/'+r.id));
      vf.detail={uid:r.uid,text};
    }),
    editRecord:r=>edit(vf.sources.find(s=>s.id===r.source_id),r,
      Math.max(0, (vf.sources.find(s=>s.id===r.source_id)?.rules || []).findIndex(
        rule=>rule.indicator_key===r.indicator_key && rule.name===r.matched_rule?.name))),
    rulesFor:s=>[...new Set(s.rules.map(r=>vf.indicator(r.indicator_key)))].join(', '),
    refresh:start,
  });
  return vf;
}
